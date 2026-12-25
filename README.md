# ssm-cli

Use `ssm` to open an AWS Systems Manager shell and `ssm-cp` to copy files
through that same type of session. Both commands accept host aliases and EC2 Name tags.

Requires Python 3.8+, AWS CLI, Session Manager plugin, and an authenticated AWS profile.
No Python packages, SSH server, or SSH tunnel permissions are needed.
EC2 Name discovery, Name/IP selectors and `--describe` additionally require
`ec2:DescribeInstances` permission.

```sh
ssm --list
ssm --describe
ssm --dry-run bf.develop
ssm bf.develop
ssm bingo-prod-mail
ssm --dry-run bingo-prod-mail
```

Configuration is selected in this order:

1. `SSM_CONFIG` if set (an explicit path, with no fallback if invalid).
2. The nearest `ssm.conf` in the current directory or a parent directory.
3. `~/.ssm/ssm.conf` for user-wide aliases.
4. `ssm.conf` beside the script.

The selected file replaces the fallback configuration; files are not merged.
The included `ssm.conf` contains example values. Replace the example instance ID
in your own configuration. To use your personal aliases from this checkout,
set `export SSM_CONFIG="$HOME/.ssm/ssm.conf"` because the checkout has its own config.

```ini
[defaults]
profile = ssm-login
region = us-west-1
# Optional additional regions for EC2 Name discovery and --describe:
regions = us-west-1, us-west-2

[bf.develop]
instance_id = i-0123456789abcdef0

# A host can override the defaults:
# [bf.other]
# instance_id = i-0123456789abcdef0
# profile = another-profile
# region = us-east-1

# Track replacement instances by their literal EC2 Name tag:
# [bf.stable]
# name = actual-ec2-name-tag
# vpc_id = vpc-0123456789abcdef0

# Or by the instance's primary private IPv4 address:
# [bf.by-ip]
# private_ip = 10.0.1.23
```

Each host specifies exactly one of `instance_id`, `name`, or `private_ip`.
Aliases (section names) and EC2 Name tags are independent.
For Name/IP hosts, every connection looks up the current running instance using
the configured profile and region. No instance IDs are cached. Zero or multiple
matches produce an error without starting a session. Optional `vpc_id` scopes
Name/IP lookups.
Name matches are literal and case-sensitive. Rolling deployments with two running
instances sharing the same Name require a more specific selector.

If a host argument has no configured alias, `ssm` searches for its exact EC2
Name tag across the distinct profile/region pairs from the defaults and all
host aliases. The optional comma-separated `regions` setting in `[defaults]`
adds search regions under the default profile, so direct Name discovery works
even with no local host aliases. The `region` setting provides the default
region for configured aliases. An existing alias always takes precedence.
The search queries up to four scopes concurrently. It starts a session only
when exactly one instance matches and all scope queries succeed. Use a
configured alias to disambiguate a Name shared by multiple instances.

`--list` and Tab completion read only local configuration. `--dry-run` never
starts a session, but direct Name discovery and Name/IP targets require a
read-only EC2 lookup to print the current instance ID and region.
Fixed instance IDs need no lookup.

`--describe` queries EC2 for all running instances in each distinct profile and
region pair used by direct Name discovery, including instances with
no local alias. It prints the profile, region, Name tag, instance ID, primary
private IP and VPC ID. EC2 running state alone does not establish SSM connectivity.

`ssm` uses exec, preserving the terminal, signals, and AWS's exit status.
It never captures or interprets the remote shell's output.

## Forward a TCP port

Use `ssm -L LOCAL_PORT:HOST:REMOTE_PORT alias` to reach a service from the
managed instance. For example, connect your local client to `localhost:15432`
while the following session is running. The instance connects to `10.0.2.42:5432`.

```sh
ssm -L 15432:10.0.2.42:5432 bf.develop
ssm --dry-run -L 15432:db.internal:5432 bf.develop
ssm -L 8080:80 bf.develop
```

The target can be an IPv4 address or a hostname resolved by the instance.
Omit the host to forward to the instance itself, as in the last example.
Use one `-L` per session, before or after the alias or EC2 Name. Press Ctrl+C
to stop forwarding.

The session requires permission to use the corresponding AWS session document.
Forwarding to another host uses `AWS-StartPortForwardingSessionToRemoteHost`
and requires SSM Agent 3.1.1374.0 or later on the instance. Forwarding to
the instance uses `AWS-StartPortForwardingSession` and requires 2.3.672.0 or later.

## Copy files

`ssm-cp` launches the adjacent `ssm` executable once per command. It uses a
local Unix terminal and runs a temporary Python 3 helper on the remote Linux
host. Only the Python standard library is needed on each end.

```sh
ssm-cp ./report.csv bf.develop:/tmp/
ssm-cp bf.develop:/tmp/report.csv ./download.csv
ssm-cp -R --exclude node_modules --exclude .git ./app bf.develop:/tmp/
ssm-cp ./a.csv ./b.log bf.develop:/tmp/
ssm-cp bf.develop:/tmp/a.csv bf.develop:/tmp/b.log ./
```

Use `alias:/absolute/path` on the remote side. Multiple sources must have
distinct basenames and share one destination directory that already exists.
Downloads must all come from one host. Each item is verified and published
separately. A failure stops the batch and leaves completed items in place.
An EC2 Name such as `bingo-prod-mail:/tmp/report.csv` works with the same discovery logic.

- `--compress auto` samples regular files and skips ineffective compression.
  Use `on` to force zlib or `off` to send plain files and uncompressed tar.
  Directory transfers use tar.gz by default. Upload preparation overlaps
  connection setup and can prepare the next item during a transfer.
- `-R` copies directories. Repeat `--exclude NAME` to skip exact basenames
  at any depth. Only safe relative links to regular files inside the tree
  are preserved. Special files are rejected.
- `--force` allows atomic file replacement. Directory copies never merge
  into or replace an existing target directory.
- `--progress` and `--no-progress` control progress on stderr.
  `--timeout SECONDS` sets the response timeout (default 60).
- The printed SHA256 covers the original file or, for directories, the
  transferred archive. Session audit logs may capture encoded file contents.

## Installation

Keep both executables in the same directory. From the checkout, run:

```sh
mkdir -p "$HOME/scripts/bin"
install -m 755 ssm ssm-cp "$HOME/scripts/bin/"
install -m 644 _ssm "$HOME/scripts/bin/"
```

If you need a user config, copy the example to `~/.ssm/ssm.conf` and edit it.
The install commands above leave your configuration unchanged.

Ensure `~/scripts/bin` is in PATH. Add this before your completion initialization
(before loading Zinit, Oh My Zsh, or calling compinit):

```zsh
fpath=("$HOME/scripts/bin" $fpath)
```

New interactive zsh shells will discover `_ssm`. To enable it in an existing
shell whose completion system is already initialized:

```zsh
fpath=("$HOME/scripts/bin" $fpath)
autoload -Uz _ssm
compdef _ssm ssm
```

Host completion calls only `ssm --list`; it does not contact AWS. Partial names,
including dotted aliases such as `bf.develop`, are completed by zsh.

## Offline tests

Run from the checkout on a Unix system with Bash and zsh. The shell checks
use a fake AWS CLI. Copy tests use a local shell in a pseudo-terminal.

```sh
python3 work/verify.py
python3 work/verify_discovery.py
python3 -m unittest discover -s tests -v
```
