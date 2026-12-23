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
    profile = args[args.index('--profile') + 1]
    region = args[args.index('--region') + 1]
    mode = os.environ.get('FAKE_MODE')
    if region == os.environ.get('DENIED_REGION'):
        mode = 'denied'
    if mode == 'denied':
        print('AccessDenied: ec2:DescribeInstances', file=sys.stderr)
        sys.exit(254)
    if mode == 'invalid':
        print('{}')
        sys.exit(0)
    rows = [row for row in json.loads(Path(os.environ['FIXTURE']).read_text())
            if row.get('Profile', profile) == profile and row.get('Region', region) == region]
    filters = json.loads(args[args.index('--filters') + 1])
    fields = {'tag:Name': 'Name', 'private-ip-address': 'PrivateIp',
              'vpc-id': 'VpcId', 'instance-state-name': 'State'}
    for item in filters:
        rows = [row for row in rows if any(fnmatch.fnmatchcase(
            row.get(fields[item['Name']]) or '', value) for value in item['Values'])]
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

    unconfigured = dict(current, InstanceId="i-33333333333333333", Name="unconfigured",
                        PrivateIp="10.0.2.42", VpcId="vpc-bbb")
    unnamed = dict(current, InstanceId="i-44444444444444444", Name=None, PrivateIp=None)
    stopped = dict(current, InstanceId="i-55555555555555555", State="stopped")
    records(current, unconfigured, unnamed, stopped)
    result = run("--describe")
    assert result.returncode == 0 and "INSTANCE_ID" in result.stdout, result
    assert all(row["InstanceId"] in result.stdout for row in (current, unconfigured, unnamed)), result
    assert stopped["InstanceId"] not in result.stdout, result
    assert "unconfigured" in result.stdout and "10.0.2.42" in result.stdout and "vpc-bbb" in result.stdout, result
    assert len(calls()) == 1 and calls()[0][:2] == ["ec2", "describe-instances"], calls()
    lookup = calls()[0]
    assert json.loads(lookup[lookup.index('--filters') + 1]) == [
        {"Name": "instance-state-name", "Values": ["running"]}]

    extra_config = base / "scopes.conf"
    extra_config.write_text(config.read_text() + "[bf.other]\ninstance_id = i-123\n"
                            "profile = other-profile\nregion = eu-west-1\n")
    records(current)
    result = run("--describe", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0, result
    assert "other-profile" in result.stdout and "eu-west-1" in result.stdout, result
    assert sorted((call[call.index('--profile') + 1], call[call.index('--region') + 1])
                  for call in calls()) == [("other-profile", "eu-west-1"), ("ssm-login", "us-west-1")]

    # An unconfigured Name can resolve through a host override in another profile/region.
    records(dict(unconfigured, Profile="other-profile", Region="eu-west-1"))
    result = run("--dry-run", "unconfigured", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0 and result.stdout.strip() == (
        "aws ssm start-session --profile other-profile --region eu-west-1 --target "
        + unconfigured["InstanceId"]), result
    assert len(calls()) == 2 and all(call[:2] == ["ec2", "describe-instances"] for call in calls())

    extra_config.write_text("[defaults]\nprofile = ssm-login\nregion = us-west-1\n")
    records(current)
    result = run("--describe", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0 and current["InstanceId"] in result.stdout and len(calls()) == 1, result

    # With only defaults, search all explicit regions and resolve an exact Name.
    extra_config.write_text("[defaults]\nprofile = ssm-login\nregion = us-west-1\n"
                            "regions = us-west-1, us-west-2\n")
    remote = dict(unconfigured, Name="bingo-prod-mail", Region="us-west-2")
    duplicate = dict(remote, InstanceId="i-66666666666666666", Region="us-west-1")
    records(remote, dict(duplicate, State="stopped"), unnamed)
    result = run("--list", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0 and not result.stdout and not calls(), result
    result = run("--dry-run", "bingo-prod-mail", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0 and result.stdout.strip() == (
        "aws ssm start-session --profile ssm-login --region us-west-2 --target "
        + remote["InstanceId"]), result
    assert sorted(call[call.index('--region') + 1] for call in calls()) == ["us-west-1", "us-west-2"]
    for call in calls():
        filters = json.loads(call[call.index('--filters') + 1])
        assert filters == [{"Name": "instance-state-name", "Values": ["running"]},
                           {"Name": "tag:Name", "Values": ["bingo-prod-mail"]}]

    records(remote)
    result = run("bingo-prod-mail", SSM_CONFIG=str(extra_config))
    assert result.returncode == 23 and len(calls()) == 3, result
    assert calls()[-1] == ["ssm", "start-session", "--profile", "ssm-login", "--region", "us-west-2",
                           "--target", remote["InstanceId"]], calls()
    records(remote, duplicate)
    result = run("bingo-prod-mail", SSM_CONFIG=str(extra_config))
    assert result.returncode == 2 and "multiple running" in result.stderr and len(calls()) == 2, result
    assert all(row["InstanceId"] in result.stderr for row in (remote, duplicate)), result
    assert all(region in result.stderr for region in ("us-west-1", "us-west-2")), result
    records(remote)
    result = run("bingo-prod-mail", SSM_CONFIG=str(extra_config), DENIED_REGION="us-west-1")
    assert result.returncode == 2 and "us-west-1" in result.stderr and len(calls()) == 2, result
    records(remote)
    for name in ("missing", "bingo-*"):
        result = run(name, SSM_CONFIG=str(extra_config))
        assert result.returncode == 2 and "no running" in result.stderr, result
    assert all(call[:2] == ["ec2", "describe-instances"] for call in calls())

    # Regions alone are enough for a defaults-only configuration. A matching alias takes precedence.
    extra_config.write_text("[defaults]\nprofile = ssm-login\nregions = us-west-2\n")
    records(remote)
    result = run("--dry-run", "bingo-prod-mail", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0 and remote["InstanceId"] in result.stdout and len(calls()) == 1, result
    extra_config.write_text(extra_config.read_text() + "\n[bingo-prod-mail]\nregion = us-west-1\ninstance_id = i-123\n")
    records(remote)
    result = run("--dry-run", "bingo-prod-mail", SSM_CONFIG=str(extra_config))
    assert result.returncode == 0 and result.stdout.endswith("--target i-123\n") and not calls(), result

    records()
    result = run("--describe")
    assert result.returncode == 0 and "No running EC2 instances" in result.stdout, result
    for mode in ('denied', 'invalid'):
        records(current)
        result = run("--describe", FAKE_MODE=mode)
        assert result.returncode == 2 and len(calls()) == 1, result
    records(current)
    assert run("--describe", "bf.name").returncode == 2
    assert run("--describe", "--list").returncode == 2
    assert not calls()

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

print('PASS: EC2 inventory, direct Name and alias discovery, instance replacement, VPC scope, ambiguity, missing/denied/invalid results, offline listing, validation, and session TTY')
