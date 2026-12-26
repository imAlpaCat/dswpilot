# dswpilot

[![CI](https://github.com/imAlpaCat/dswpilot/actions/workflows/ci.yml/badge.svg)](https://github.com/imAlpaCat/dswpilot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](#installation)
[![Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)](#architecture)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[简体中文](README.md) | [English](README.en.md)

**Zero-dependency CLI autopilot for Alibaba Cloud PAI-DSW.**

Go from a bare Linux/macOS machine to passwordless `ssh` on your PAI-DSW GPU instances (4090 / A100 / H20, etc.) in one guided command — **no Alibaba Cloud CLI, no heavy SDKs, no VPC/NAT gateway, and no jump host required**.

<p align="center">
  <img src="docs/demo.svg" alt="dswpilot CLI preview" width="840"/>
</p>

> **Supported platforms**: Linux and macOS (Python 3.10+). On Windows, WSL2 is recommended.

---

## Highlights

- **Guided one-stop `connect` wizard**: Enter Alibaba Cloud credentials once (with built-in console links) -> auto-discover workspaces & instances -> pick an existing SSH keypair or generate a fresh `ed25519` keypair -> provision the public key onto the remote instance -> optionally add a clean, idempotent `Host` entry to `~/.ssh/config` -> connect immediately.
- **Zero runtime dependencies**: Built purely on the Python 3.10+ standard library with a built-in Alibaba Cloud OpenAPI V3 (`ACS3-HMAC-SHA256`) signer. Ships as a single `~45 KiB` executable `.pyz` or standard `uv` / `pipx` / `pip` package.
- **Synchronized `0600` credentials**: Automatically syncs the `proxyclient` credential JSON with strict `0600` permissions (hardening official `proxyclient config`'s default `0644`).
- **Automatic ambient-proxy bypass**: Strips `http_proxy` / `https_proxy` / `ALL_PROXY` in `ProxyCommand` by default so Aliyun DSW gateways connect in ~1s instead of stalling on system proxy probes.
- **Companion [`tend`](https://github.com/imAlpaCat/tend) keep-warm integration (optional)**: One-command remote install & startup (`dswpilot tend setup`, with automatic China mirror fallback), concurrent multi-node status table (`dswpilot tend status`), instant PTY TUI attach (`dswpilot tend tui <target>`), and seamless `dswpilot q <target> --tend` post-queue keep-warm protection.
- **Unattended GPU auto-queuing (`dswpilot q <instance>`)**: Detached background daemon with `flock`-backed liveness detection, exponential backoff on rapid failures, webhook notifications (Feishu / DingTalk / Slack / Discord / JSON), and optional `--on-ready` remote hook.

---

## Installation

### Option 1: Standalone single-file executable (recommended for bare servers)

Requires only `python3` (3.10+):

```bash
curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
```

Or download `dswpilot.pyz` directly from [GitHub Releases](https://github.com/imAlpaCat/dswpilot/releases):

```bash
chmod +x dswpilot.pyz
mv dswpilot.pyz ~/.local/bin/dswpilot
```

### Option 2: `uv` / `pipx` / `pip`

```bash
uv tool install git+https://github.com/imAlpaCat/dswpilot.git
# or
pipx install git+https://github.com/imAlpaCat/dswpilot.git
```

---

## Quick Start

```bash
dswpilot connect
```

## Command Reference

```bash
dswpilot connect [target]              # Full interactive onboarding & SSH setup
dswpilot init                          # Configure or update credentials/region/workspace
dswpilot doctor                        # Diagnose Python, SSH, proxyclient, permissions, and connectivity
dswpilot ls [--all] [--json]           # List instances with spec & queue status
dswpilot status <target> [--json]      # Inspect instance details
dswpilot events <target> [-n 20]       # View recent PAI-DSW system events
dswpilot start <target>                # Idempotent StartInstance
dswpilot stop <target>                 # Stop instance (interactive confirmation)
dswpilot ssh <target> [-- <cmd>]       # Direct SSH via proxyclient
dswpilot gpu [targets...] [--json]     # Concurrent nvidia-smi overview across Running instances
dswpilot tunnel <target> 6006 18888:8888  # One-command SSH port forwarding with conflict check
dswpilot q <target> --tend --tend-install  # Auto-queue + launch tend keep-warm once Running
dswpilot q ls | logs -f | cancel       # Manage background queue workers
dswpilot tend setup [targets...]       # Install & start tend remotely (auto mirror fallback)
dswpilot tend status [targets...]      # Concurrent multi-node tend keep-warm & risk overview
dswpilot tend up|stop|mode|tui         # Remote tend control & live Braille TUI attachment
dswpilot ssh-config list|add|remove    # Manage dswpilot entries in ~/.ssh/config
dswpilot proxyclient status|install    # Manage official proxyclient binary
dswpilot profiles                      # List saved profiles (`-p <name>` to switch)
```

## Minimal RAM Policy

Create or copy your AccessKey at <https://ram.console.aliyun.com/manage/ak>. For RAM sub-accounts, attach:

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

## License

[MIT](LICENSE)
