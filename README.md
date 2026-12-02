# ssm

Connect to a configured EC2 instance with a normal AWS SSM shell session.
Requires Python 3.8+, AWS CLI, Session Manager plugin, and an authenticated AWS profile.
No Python packages, SSH server, or SSH tunnel permissions are needed.
Name/IP selectors additionally require `ec2:DescribeInstances` permission.

```sh
ssm --list
ssm --dry-run bf.develop
ssm bf.develop
```

Configuration is selected in this order:

1. `SSM_CONFIG` if set (an explicit path, with no fallback if invalid).
2. The nearest `ssm.conf` in the current directory or a parent directory.
3. `~/.ssm/ssm.conf` for user-wide aliases.
4. `ssm.conf` beside the script.

The selected file replaces the fallback configuration; files are not merged.
Copy `ssm.conf` into a repository and commit it to maintain project-specific aliases.

```ini
[defaults]
profile = ssm-login
region = us-west-1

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

`--list` and Tab completion read only local configuration. `--dry-run` never
starts a session, but Name/IP targets still require a read-only EC2 lookup to
print the current instance ID. Fixed instance IDs need no lookup.

The program uses exec, preserving the terminal, signals, and AWS's exit status.
It never captures or interprets the remote shell's output.

## Installation

Copy `ssm`, `ssm.conf`, and `_ssm` into `~/scripts/bin/`. Make `ssm` executable.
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
