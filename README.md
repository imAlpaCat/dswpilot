# dswpilot

[![CI](https://img.shields.io/badge/CI-pytest%20%7C%20ruff%20%7C%20mypy-blue)](.github/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](#installation)
[![Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)](#architecture)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | [简体中文](README.zh-CN.md)

**Zero-dependency CLI autopilot for Alibaba Cloud PAI-DSW.**

Go from a bare Linux/macOS machine to passwordless `ssh` on your PAI-DSW GPU instances (4090 / A100 / H20, etc.) in one guided command — **no Alibaba Cloud CLI, no heavy SDKs, no VPC/NAT gateway, and no jump host required**.

---

## Why `dswpilot`?

Connecting to Alibaba Cloud PAI-DSW over SSH usually means juggling 5 manual steps: downloading `proxyclient`, entering AccessKeys twice, figuring out RAM permissions and Workspace IDs, manually copying SSH public keys into remote `authorized_keys`, hand-editing `~/.ssh/config`, and constantly re-clicking "Start" when GPUs are busy.

`dswpilot` turns that into a clean, auditable, zero-dependency CLI:

- **Guided one-stop `connect` wizard**: Enter your Alibaba Cloud credentials once -> auto-discover your workspaces & instances -> pick an existing SSH keypair or generate a fresh `ed25519` keypair -> provision the public key onto the remote instance -> optionally add a clean, idempotent `Host` entry to `~/.ssh/config` -> connect immediately.
- **Zero runtime dependencies**: Built purely on the Python 3.10+ standard library, including a built-in Alibaba Cloud OpenAPI V3 (`ACS3-HMAC-SHA256`) signer. Ships as a single `<45 KiB` executable `.pyz` or standard `uv` / `pipx` / `pip` package.
- **Synchronized `0600` credentials**: Automatically syncs the `proxyclient` credential JSON with strict `0600` permissions (fixing official `proxyclient config`'s default `0644`).
- **Automatic ambient-proxy bypass**: Strips `http_proxy` / `https_proxy` / `ALL_PROXY` in `ProxyCommand` by default so Aliyun DSW gateways connect in ~1s instead of stalling on system proxy probes.
- **Unattended GPU auto-queuing (`dswpilot q <instance>`)**: Detached background daemon with exponential backoff on rapid failures, automatic backoff reset after stable queuing, webhook alerts (Feishu / DingTalk / Slack / Discord / custom JSON), and optional `--on-ready` remote hook.
- **Safety by design**: Verifies caller identity via `sts:GetCallerIdentity`, refuses to operate on instances owned by other users, backs up `~/.ssh/config` before editing, and uses fenced managed blocks so your hand-written SSH entries are never touched.

---

## Installation

### Option 1: Standalone single-file executable (recommended for bare servers)

Requires only `python3` (3.10+):

```bash
curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
```

Or download `dswpilot.pyz` directly from GitHub Releases:

```bash
chmod +x dswpilot.pyz
mv dswpilot.pyz ~/.local/bin/dswpilot
```

### Option 2: `uv` / `pipx` / `pip`

```bash
# uv
uv tool install git+https://github.com/imAlpaCat/dswpilot.git

# pipx
pipx install git+https://github.com/imAlpaCat/dswpilot.git

# editable local install
git clone https://github.com/imAlpaCat/dswpilot.git
cd dswpilot
pip install -e .
```

---

## Quick Start

```bash
# Run the interactive setup wizard (account -> instance -> SSH key -> remote key -> ~/.ssh/config)
dswpilot connect
```

What `dswpilot connect` walks you through:

1. **Account & Workspace**: Prompts (hidden) for AccessKey ID & Secret, verifies via `sts:GetCallerIdentity`, lists your PAI workspaces in the selected region, and writes `0600` configs for both `dswpilot` and `proxyclient`.
2. **`proxyclient` check**: Auto-detects an existing `proxyclient` binary or installs it from a local path / direct HTTPS URL into `~/.local/share/dswpilot/bin/proxyclient`.
3. **Instance selection**: Lists your instances with status and GPU spec. If the target is `Stopped`, offers to start it or launch unattended auto-queuing.
4. **SSH keypair & remote public key**: Lets you pick any existing `~/.ssh/*.pub` keypair or generate a new `ed25519` keypair. Tests passwordless SSH; if not accepted yet, guides you through:
   - Pushing the key over an existing SSH key or password (`authorized_keys` idempotently updated with `700`/`600` permissions),
   - Updating via PAI-DSW `UpdateInstance` OpenAPI, or
   - Copying a single injection-safe one-liner into DSW WebTerminal and verifying immediately on Enter.
5. **`~/.ssh/config` integration**: Asks whether to add a managed `Host <alias>` block (with automatic backup to `~/.ssh/config.dswpilot.bak`), then lets you jump straight into `ssh <alias>`.

---

## Command Reference

```bash
# Guided setup & connection
dswpilot connect [target]              # Full interactive onboarding & SSH setup
dswpilot init                          # Configure or update credentials/region/workspace
dswpilot doctor                        # Diagnose Python, SSH, proxyclient, permissions, and API reachability

# Instance operations
dswpilot ls [--all] [--json]           # List instances (with spec and queue status)
dswpilot status <target> [--json]      # Inspect instance details
dswpilot events <target> [-n 20]       # View recent PAI-DSW system events
dswpilot start <target>                # Idempotent StartInstance
dswpilot stop <target>                 # Stop instance (interactive confirmation)
dswpilot ssh <target> [-- <cmd>]       # Direct SSH via proxyclient (even without ~/.ssh/config)

# Unattended background auto-queuing
dswpilot q <target>                    # Shorthand for `dswpilot queue start <target>`
dswpilot q <target> --max-hours 8 --webhook --on-ready "nvidia-smi"
dswpilot q ls [target]                 # View background queue workers
dswpilot q logs <target> -f            # Tail queue logs
dswpilot q cancel <target>             # Stop the queue worker only (never stops the instance)

# SSH config & proxyclient helpers
dswpilot ssh-config list               # List dswpilot-managed entries in ~/.ssh/config
dswpilot ssh-config add <target> [--alias my4090] [-i ~/.ssh/id_ed25519]
dswpilot ssh-config remove <alias>     # Remove a managed block cleanly
dswpilot proxyclient status            # Show detected proxyclient path & version
dswpilot proxyclient install <path-or-url>
dswpilot profiles                      # List saved profiles (use `-p <name>` to switch)
```

---

## Minimal RAM Policy (for RAM Sub-accounts)

If you use an Alibaba Cloud RAM user rather than the root account, ensure it has permissions for PAI-DSW + `paidsw:GetToken` (required by `proxyclient`):

```json
{
  "Version": "1",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "paidsw:GetToken",
        "paidsw:ListInstances",
        "paidsw:GetInstance",
        "paidsw:GetInstanceEvents",
        "paidsw:StartInstance",
        "paidsw:StopInstance",
        "paidsw:UpdateInstance",
        "paiworkspace:ListWorkspaces"
      ],
      "Resource": "*"
    }
  ]
}
```

---

## Architecture

```text
Local Machine (Linux / macOS)
 ├── dswpilot CLI (Python 3.10+ stdlib only)
 │    ├── aliyun_v3.py     ──▶ HTTPS V3 (ACS3-HMAC-SHA256) ──▶ STS / AIWorkspace / PAI-DSW OpenAPI
 │    ├── config.py        ──▶ ~/.config/dswpilot/{config.json, proxyclient.<profile>.json} (0600)
 │    ├── ssh_keys.py      ──▶ ~/.ssh/*.pub discovery, ssh-keygen, remote authorized_keys provisioning
 │    ├── ssh_config.py    ──▶ ~/.ssh/config fenced blocks + backup (0600)
 │    └── queue_engine.py  ──▶ Detached background daemon (~/.local/state/dswpilot/queues/)
 └── OpenSSH + proxyclient ──▶ Direct TLS tunnel ──▶ PAI-DSW Instance :22 (root)
```

---

## Development

```bash
# Run offline unit tests (no Alibaba Cloud credentials needed)
PYTHONPATH=src pytest -v

# Lint & typecheck
ruff check src tests scripts
mypy src

# Build standalone executable (.pyz) + wheel/sdist
python3 scripts/build_pyz.py
python3 -m build
```

## License

[MIT](LICENSE)
