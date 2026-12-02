"""Offline integration checks for dynamic EC2 instance resolution."""
import json
import os
from pathlib import Path
import pty
import select
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parents[1]

with tempfile.TemporaryDirectory(prefix="ssm-discovery-") as scratch:
    base = Path(scratch)
    fake_bin = base / "bin"
    fake_bin.mkdir()
    fake = fake_bin / "aws"
    fake.write_text('''#!/usr/bin/env python3
import fnmatch, json, os, sys
from pathlib import Path
args = sys.argv[1:]
with open(os.environ['CALL_LOG'], 'a') as log:
    log.write(json.dumps(args) + '\\n')
if args[:2] == ['ec2', 'describe-instances']:
    mode = os.environ.get('FAKE_MODE')
    if mode == 'denied':
        print('AccessDenied: ec2:DescribeInstances', file=sys.stderr)
        sys.exit(254)
    if mode == 'invalid':
        print('{}')
        sys.exit(0)
    rows = json.loads(Path(os.environ['FIXTURE']).read_text())
    filters = json.loads(args[args.index('--filters') + 1])
    fields = {'tag:Name': 'Name', 'private-ip-address': 'PrivateIp',
              'vpc-id': 'VpcId', 'instance-state-name': 'State'}
    for item in filters:
        rows = [row for row in rows if any(fnmatch.fnmatchcase(
            row.get(fields[item['Name']], ''), value) for value in item['Values'])]
    print(json.dumps(rows))
elif args[:2] == ['ssm', 'start-session']:
    print(json.dumps({'args': args, 'tty': [os.isatty(i) for i in range(3)]}))
    sys.exit(23)
else:
    sys.exit(99)
''')
    fake.chmod(0o755)
    config = base / "ssm.conf"
    config.write_text("[defaults]\nprofile = ssm-login\nregion = us-west-1\n"
                      "[bf.name]\nname = stable-server\n"
                      "[bf.ip]\nprivate_ip = 10.0.1.23\n"
                      "[bf.vpc]\nname = stable-server\nvpc_id = vpc-aaa\n")
    fixture = base / "instances.json"
    log = base / "calls.jsonl"
    env = dict(os.environ, PATH=str(fake_bin) + os.pathsep + os.environ["PATH"],
               SSM_CONFIG=str(config), FIXTURE=str(fixture), CALL_LOG=str(log))
    current = dict(InstanceId="i-11111111111111111", Name="stable-server",
                   PrivateIp="10.0.1.23", VpcId="vpc-aaa", State="running")

    def records(*rows):
        fixture.write_text(json.dumps(rows))
        log.write_text("")

    def run(*args, **overrides):
        return subprocess.run([str(ROOT / "ssm"), *args], cwd=base,
                              env=dict(env, **overrides), text=True, capture_output=True)

    def calls():
        return [json.loads(line) for line in log.read_text().splitlines()]

    records(current)
    result = run("--list")
    assert result.stdout == "bf.ip\nbf.name\nbf.vpc\n" and not calls(), result
    for alias in ("bf.name", "bf.ip"):
        result = run("--dry-run", alias)
        assert result.returncode == 0 and current["InstanceId"] in result.stdout, result
    lookup = calls()[0]
    assert lookup[lookup.index('--profile') + 1] == 'ssm-login'
    assert lookup[lookup.index('--region') + 1] == 'us-west-1'
    filters = json.loads(lookup[lookup.index('--filters') + 1])
    assert {"Name": "instance-state-name", "Values": ["running"]} in filters
    assert {"Name": "tag:Name", "Values": ["stable-server"]} in filters
    assert all(call[:2] == ["ec2", "describe-instances"] for call in calls())

    replacement = dict(current, InstanceId="i-22222222222222222")
    records(dict(current, State="terminated"), replacement)
    result = run("--dry-run", "bf.name")
    assert result.returncode == 0 and replacement['InstanceId'] in result.stdout, result

    records(current, dict(replacement, VpcId="vpc-bbb"))
    result = run("bf.name")
    assert result.returncode == 2 and "multiple running" in result.stderr, result
    assert len(calls()) == 1
    result = run("--dry-run", "bf.vpc")
    assert result.returncode == 0 and current['InstanceId'] in result.stdout, result
    result = run("bf.ip")
    assert result.returncode == 2 and "multiple running" in result.stderr, result

    records()
    result = run("bf.name")
    assert result.returncode == 2 and "no running" in result.stderr and len(calls()) == 1, result
    for mode in ('denied', 'invalid'):
        records(current)
        result = run("bf.name", FAKE_MODE=mode)
        assert result.returncode == 2 and len(calls()) == 1, result

    # Wildcard characters in Name tags must not accidentally select another Name.
    config.write_text(config.read_text() + "[bf.literal]\nname = stable-*\n")
    records(current)
    result = run("bf.literal")
    assert result.returncode == 2 and "no running" in result.stderr, result

    invalid = base / "invalid.conf"
    invalid.write_text("[defaults]\nprofile = ssm-login\nregion = us-west-1\n"
                       "[bad]\nname = stable-server\ninstance_id = i-123\n")
    assert run("--list", SSM_CONFIG=str(invalid)).returncode == 2
    invalid.write_text(invalid.read_text().replace("name = stable-server\ninstance_id = i-123", "private_ip = 999.0.0.1"))
    assert run("--list", SSM_CONFIG=str(invalid)).returncode == 2

    # After discovery, the actual session still inherits all terminal descriptors.
    records(replacement)
    master, slave = pty.openpty()
    child = subprocess.Popen([str(ROOT / "ssm"), "bf.name"], cwd=base, env=env,
                             stdin=slave, stdout=slave, stderr=slave)
    os.close(slave)
    data = b""
    try:
        while select.select([master], [], [], 5)[0]:
            try:
                chunk = os.read(master, 65536)
            except OSError:
                break
            if not chunk:
                break
            data += chunk
        assert child.wait(timeout=3) == 23, data
        report = json.loads(data.decode().strip())
        assert report['tty'] == [True, True, True], report
        assert report['args'][-1] == replacement['InstanceId'], report
        assert len(calls()) == 2
    finally:
        os.close(master)
        if child.poll() is None:
            child.kill()
            child.wait()

print('PASS: Name/IP discovery, instance replacement, VPC scope, ambiguity, missing/denied/invalid results, offline listing, validation, and session TTY')
