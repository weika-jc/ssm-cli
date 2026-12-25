"""Offline integration checks; never invokes the real AWS CLI."""
import json
import os
from pathlib import Path
import pty
import select
import shlex
import subprocess
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "ssm"


def drain(fd, seconds=1):
    result = b""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        ready, _, _ = select.select([fd], [], [], max(0, deadline - time.monotonic()))
        if not ready:
            break
        try:
            chunk = os.read(fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        result += chunk
    return result


with tempfile.TemporaryDirectory(prefix="ssm-verify-") as scratch:
    base = Path(scratch)
    env = dict(os.environ)
    env.pop("SSM_CONFIG", None)
    isolated_home = base / "home"
    isolated_home.mkdir()
    env["HOME"] = str(isolated_home)

    def run(*args, cwd=base, extra=None):
        return subprocess.run([str(SCRIPT), *args], cwd=cwd,
                              env=dict(env, **(extra or {})), capture_output=True, text=True)

    result = run("--list")
    assert result.returncode == 0 and result.stdout == "bf.develop\n", result
    result = run("--dry-run", "bf.develop")
    expected = ["ssm", "start-session", "--profile", "ssm-login", "--region",
                "us-west-1", "--target", "i-0123456789abcdef0"]
    assert result.returncode == 0 and result.stdout.strip() == "aws " + " ".join(expected), result
    for spec, target in [("15432:10.0.2.42:5432", "10.0.2.42"),
                         ("15432:db.internal:5432", "db.internal"),
                         ("15432:5432", None)]:
        result = run("--dry-run", "bf.develop", "-L", spec)
        command = shlex.split(result.stdout)
        document = "AWS-StartPortForwardingSession"
        params = {"localPortNumber": ["15432"], "portNumber": ["5432"]}
        if target:
            document += "ToRemoteHost"
            params["host"] = [target]
        assert result.returncode == 0 and command[:-1] == [
            "aws", *expected, "--document-name", document, "--parameters"], result
        assert json.loads(command[-1]) == params, result
    for spec in ("0:80", "80:65536", "80::80", "80:10.0.0.999:80", "80:a b:80", "80"):
        assert run("--dry-run", "-L", spec, "bf.develop").returncode == 2, spec
    assert run("--dry-run", "-L", "80:80", "-L", "81:81", "bf.develop").returncode == 2
    assert run("--list", "-L", "80:80").returncode == 2
    assert run().returncode == 2
    assert run("--list", "bf.develop").returncode == 2
    assert run("--list", extra={"SSM_CONFIG": str(base / "missing.conf")}).returncode == 2

    user_config = isolated_home / ".ssm" / "ssm.conf"
    user_config.parent.mkdir()
    user_config.write_text("[defaults]\nprofile = user-profile\nregion = us-west-2\n"
                           "[user.dev]\ninstance_id = i-0123456789abcdef0\n")
    result = run("--list")
    assert result.returncode == 0 and result.stdout == "user.dev\n", result
    result = run("--dry-run", "user.dev")
    assert "--profile user-profile --region us-west-2" in result.stdout, result

    repo = base / "repo"
    nested = repo / "src" / "nested"
    nested.mkdir(parents=True)
    config = repo / "ssm.conf"
    config.write_text("[defaults]\nprofile = project\nregion = us-east-1\n"
                      "[project.dev]\ninstance_id = i-0123456789abcdef0\n"
                      "region = eu-west-1\n")
    result = run("--list", cwd=nested)
    assert result.stdout == "project.dev\n", result
    result = run("--dry-run", "project.dev", cwd=nested)
    assert "--profile project --region eu-west-1" in result.stdout, result
    result = run("--list", cwd=nested, extra={"SSM_CONFIG": str(ROOT / "ssm.conf")})
    assert result.stdout == "bf.develop\n", result
    config.write_text("[bad]\ninstance_id = i-123\n")
    assert run("--list", cwd=nested).returncode == 2
    user_config.write_text("[broken]\ninstance_id = i-123\n")
    assert run("--list").returncode == 2
    user_config.unlink()
    assert run("--list").stdout == "bf.develop\n"

    fake_bin = base / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "aws"
    fake.write_text("#!/usr/bin/env python3\nimport json, os, sys\n"
                    "print(json.dumps({'args': sys.argv[1:], 'tty': [os.isatty(i) for i in range(3)]}))\n"
                    "sys.exit(23)\n")
    fake.chmod(0o755)
    test_env = dict(env, PATH=str(fake_bin) + os.pathsep + env["PATH"])
    result = run("-L", "15432:10.0.2.42:5432", "bf.develop", extra=test_env)
    assert result.returncode == 23, result
    command = json.loads(result.stdout)["args"]
    assert command[:-1] == expected + [
        "--document-name", "AWS-StartPortForwardingSessionToRemoteHost", "--parameters"]
    assert json.loads(command[-1]) == {
        "localPortNumber": ["15432"], "host": ["10.0.2.42"], "portNumber": ["5432"]}
    master, slave = pty.openpty()
    child = subprocess.Popen([str(SCRIPT), "bf.develop"], cwd=base, env=test_env,
                             stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    try:
        data = drain(master, 3).decode()
        assert child.wait(timeout=3) == 23
        report = json.loads(data.strip())
        assert report == {"args": expected, "tty": [True, True, True]}, report
    finally:
        os.close(master)
        if child.poll() is None:
            child.kill()
            child.wait()

    # Exercise actual Tab completion in an isolated interactive zsh.
    master, slave = pty.openpty()
    shell_env = dict(env, PATH=str(ROOT) + os.pathsep + env["PATH"], TERM="xterm")
    child = subprocess.Popen(["/bin/zsh", "-fi"], cwd=base, env=shell_env,
                             stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    try:
        drain(master, 0.3)
        setup = ("fpath=(" + str(ROOT) + " $fpath); autoload -Uz compinit; "
                 "compinit -D; bindkey -e; PS1='READY> '; print SETUP_DONE\n")
        os.write(master, setup.encode())
        data = drain(master, 3)
        assert b"SETUP_DONE" in data and b"compinit:" not in data, data
        os.write(master, b"ssm bf.d\t")
        data = drain(master, 1)
        # ZLE may redraw only the added suffix (evelop), rather than the whole line.
        assert b"evelop" in data, data
    finally:
        os.close(master)
        if child.poll() is None:
            child.kill()
            child.wait()

print("PASS: config selection, overrides, validation, exact AWS arguments, inherited TTY, exit status, and real zsh Tab completion")
