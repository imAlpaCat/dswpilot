<div align="center">

# dswpilot

**Zero-dependency CLI autopilot for Alibaba Cloud PAI-DSW**

[![CI](https://img.shields.io/github/actions/workflow/status/imAlpaCat/dswpilot/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/imAlpaCat/dswpilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/imAlpaCat/dswpilot?style=flat-square&color=0ea5e9)](https://github.com/imAlpaCat/dswpilot/releases)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square)](#installation)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0-22c55e?style=flat-square)](#security)
[![License: MIT](https://img.shields.io/badge/license-MIT-eab308?style=flat-square)](LICENSE)

[Installation](#installation) · [Quick Start](#quick-start) · [Workflows](#workflows) · [tend Integration](#companion-integration-with-tend) · [Commands](#command-reference) · [FAQ](#faq)

[简体中文](README.md) | **English**

</div>

<p align="center">
  <img src="docs/demo.svg" alt="dswpilot CLI terminal preview" width="880"/>
</p>

Built purely on the Python 3.10+ standard library and distributed as a single **~74 KiB** executable `.pyz`, `dswpilot` turns a bare Linux/macOS machine into a ready-to-use PAI-DSW control plane — **no `aliyun` CLI, no heavy SDKs, no VPC/NAT/EIP setup, and no jump host**. One `dswpilot connect` walks through credentials, official `proxyclient` download, multi-instance selection, idempotent SSH key & `tend` checks, and case-insensitive diff-previewed `~/.ssh/config` management, paired with concurrent GPU inspection, port forwarding, and unattended auto-queuing with post-ready auto-provisioning.

> [!NOTE]
> Supports **Linux** and **macOS** (Python 3.10+). On Windows, **WSL2** is recommended.

---

## Why `dswpilot`?

| Friction Point | Manual PAI-DSW Workflow | With `dswpilot` |
|---|---|---|
| **Runtime footprint** | Install `aliyun` CLI or heavy SDK dependency trees | **0 runtime dependencies**; single `74 KiB` `.pyz` runs directly on bare servers |
| **Credential hygiene** | Enter AccessKeys twice; official `proxyclient config` writes `0644` files | Single login syncs both API config and `proxyclient` TOML credentials atomically with **`0600`** |
| **Connection latency** | Ambient `http_proxy`/`https_proxy` causes `proxyclient` to stall 7–8s on proxy probes | `ProxyCommand` strips ambient proxy env vars (`env -u ...`) for **~1s direct** gateway handshakes |
| **Multi-node SSH setup** | Look up Instance IDs, hand-edit `~/.ssh/config`, paste keys per node, hit `Host` case mismatches | Arrow-key + Space multi-select, **dual original + lowercase** aliases, case-insensitive conflict detection with colored **unified diff**, and explicit no-op reporting for existing keys & `tend` |
| **Busy GPU queues** | Repeatedly click Start in the console when queues time out | Detached daemon (`dswpilot q`) with `flock` liveness checks, exponential backoff, and live `--update` config upgrades without interrupting cloud queuing |
| **Zero-touch post-queue ready** | Overnight queued GPU boots without your key or idle guard and gets reclaimed | `dswpilot q <name> --ensure-key --tend --tend-install` verifies/appends SSH key and launches [`tend`](https://github.com/imAlpaCat/tend) idempotently on `Running` |

---

## Installation

### Option 1: Standalone single-file executable (recommended for bare servers)

Requires only `python3` (3.10+):

```bash
curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
```

Or download `dswpilot.pyz` directly from [GitHub Releases](https://github.com/imAlpaCat/dswpilot/releases/latest):

```bash
chmod +x dswpilot.pyz
mv dswpilot.pyz ~/.local/bin/dswpilot
```

> [!TIP]
> Behind restricted GitHub networks, copy `dswpilot.pyz` via `scp` to `~/.local/bin/dswpilot` or set `DSWPILOT_GH_PROXY` when invoking `install.sh`. Runtime traffic talks directly to Alibaba Cloud endpoints without needing a proxy.

### Option 2: `uv` / `pipx` / `pip`

```bash
uv tool install git+https://github.com/imAlpaCat/dswpilot.git
# or
pipx install git+https://github.com/imAlpaCat/dswpilot.git
# or from source
git clone https://github.com/imAlpaCat/dswpilot.git && cd dswpilot && pip install -e .
```

---

## Quick Start

Launch the guided 5-step wizard:

```bash
dswpilot connect
```

1. **Credentials & Workspace**: Prompts (hidden) for AccessKey ID/Secret with a direct link to the [Alibaba Cloud RAM AK console](https://ram.console.aliyun.com/manage/ak), verifies identity via `sts:GetCallerIdentity`, and discovers PAI workspaces automatically.
2. **Official `proxyclient`**: Resolves the matching platform binary from [Alibaba Cloud's SSH docs](https://help.aliyun.com/zh/pai/connect-to-a-dsw-instance-over-ssh), downloads with a live progress bar upon confirmation, validates the executable header, and verifies `proxyclient -v`.
3. **Multi-instance selection**: Interactive `↑/↓` navigation, `Space` checkboxes, `a` toggle-all, `Enter` confirm (gracefully falls back to numbered `1,2` / `1-3` / `all` input on non-TTY terminals or `DSWPILOT_PLAIN_UI=1`).
4. **Idempotent SSH key & `tend` checks**: Reuse any `~/.ssh/*.pub` keypair or generate a fresh `ed25519` key. Explicitly reports when the remote instance already has the key (no-op); otherwise offers 3 provisioning paths (non-destructive SSH append, `UpdateInstance` OpenAPI, or WebTerminal one-liner with instant verification). Running nodes are also probed for `tend` before prompting so already-active nodes are never disrupted. For stopped/queuing nodes, you can start or hot-upgrade background queuing with post-ready auto-key and auto-`tend`.
5. **`~/.ssh/config` conflict diff & dual-case aliases**: Configures both **original-case and lowercase** aliases (e.g. `Host GpuBoxA gpuboxa`), scans `~/.ssh/config` case-insensitively, renders a colored **unified diff**, and lets you replace with a managed block (backed up at `0600`), keep existing config, or pick new aliases:

```bash
ssh GpuBoxA   # or ssh gpuboxa
```

Works seamlessly with `scp`, `rsync`, and VS Code / Cursor Remote-SSH.

---

## Workflows

### 1. Multi-node GPU overview & port forwarding

```bash
# Concurrent nvidia-smi overview across all Running instances (supports --json)
dswpilot gpu

# Forward remote 6006 (TensorBoard) and 8888 (Jupyter -> local 18888) with port conflict pre-checks
dswpilot tunnel gpu4090-a 6006 18888:8888
```

### 2. Unattended auto-queuing with post-ready auto-key, `tend` & live upgrades

```bash
export DSWPILOT_WEBHOOK_URL="https://hooks.slack.com/services/..."
dswpilot q gpu4090-a --max-hours 8 --ensure-key --tend --tend-install --webhook

# Already queuing? Smoothly reload the local watcher with new hooks without disrupting the cloud queue
dswpilot q gpu4090-a --ensure-key --tend --tend-install --update

dswpilot q ls
dswpilot q logs gpu4090-a -f
dswpilot q cancel gpu4090-a     # stops the queue worker only; never stops the instance
```

### 3. Multi-profile & `~/.ssh/config` hygiene

```bash
dswpilot profiles
dswpilot -p team-b ls
dswpilot ssh-config list
dswpilot ssh-config add gpu4090-a        # shows case-insensitive diff; pass --replace in scripts
dswpilot ssh-config remove gpu4090-a     # case-insensitive removal of managed block only
dswpilot doctor
```

---

## Companion Integration with `tend`

[`tend`](https://github.com/imAlpaCat/tend) is a 2.2 MiB single-binary Rust daemon providing container-accurate cgroup/NVML telemetry and yield-first keep-warm protection without `systemd`. Both tools remain completely decoupled while fitting together cleanly:

```text
  Local Workstation                               Cloud PAI-DSW Container
┌────────────────────────────┐                  ┌───────────────────────────┐
│ dswpilot (Control Plane)   │  OpenAPI V3      │                           │
│  · Auto-queuing (q)        │ ────────────────▶│ Alibaba Cloud PAI-DSW     │
│  · SSH / keys / tunnels    │                  │                           │
│  · Fleet GPU & tend views  │ proxyclient SSH  │  tend (In-Container Guard)│
│    (gpu / tend status)     │ ────────────────▶│   · cgroup + NVML metrics │
│                            │                  │   · yield-first pulses    │
└────────────────────────────┘                  └───────────────────────────┘
```

```bash
# Install remotely (direct GitHub with automatic mirror fallback) & run `tend up --initial-pulse`
dswpilot tend setup gpu4090-a gpu4090-b

# Concurrent fleet overview: state, risk level, idle/remaining window, and daily pulses
dswpilot tend status

# Switch guard mode live or attach directly to the remote Braille TUI (`q` detaches safely)
dswpilot tend mode gpu4090-a gpu_pulse
dswpilot tend tui gpu4090-a
```

---

## Command Reference

| Command | Description |
|---|---|
| `dswpilot connect [targets...]` | Interactive 5-step onboarding wizard (supports multi-select) |
| `dswpilot init` / `login` | Configure or update AccessKey, region, and workspace |
| `dswpilot doctor` | Diagnose Python, SSH, `proxyclient`, permissions, and API reachability |
| `dswpilot ls [--all] [--json]` | List instances with hardware spec and queue status |
| `dswpilot status <target>` | Inspect single-instance state and failure reasons |
| `dswpilot events <target> [-n 20]` | View recent PAI-DSW platform events |
| `dswpilot start <target>` / `stop <target>` | Idempotent start / confirmed stop |
| `dswpilot ssh <target> [-- <cmd>]` | Direct SSH via `proxyclient` (no `~/.ssh/config` required) |
| `dswpilot gpu [targets...] [--json]` | Concurrent `nvidia-smi` summary across Running instances |
| `dswpilot tunnel <target> <ports...>` | Local SSH port forwarding (`6006` or `16006:6006`) |
| `dswpilot q <target>` / `q ls` / `q logs -f` / `q cancel` | Detached auto-queue daemon (`--ensure-key`, `--tend`, `--webhook`, `--update`) |
| `dswpilot tend setup \| status \| up \| stop \| mode \| tui` | Idempotent remote `tend` deployment, fleet monitoring, control, and TUI |
| `dswpilot ssh-config list \| add [--replace] \| remove` | Idempotent `~/.ssh/config` management (dual-case aliases + case-insensitive diff) |
| `dswpilot proxyclient status \| install [src]` | Detect or download official `proxyclient` binary |
| `dswpilot profiles` | List saved profiles (switch globally with `-p <name>`) |

---

## Configuration & Troubleshooting

<details>
<summary><strong>Minimal RAM Policy for Sub-accounts (JSON)</strong></summary>

Attach this policy to your RAM user (`paidsw:GetToken` is required by `proxyclient`):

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

</details>

<details>
<summary><strong>Environment Variables</strong></summary>

| Variable | Purpose |
|---|---|
| `DSWPILOT_PROFILE` | Default profile name |
| `DSWPILOT_PROXY` | Explicit HTTP(S) proxy for Alibaba Cloud OpenAPI calls (default: direct) |
| `DSWPILOT_PROXYCLIENT` | Override path to `proxyclient` executable |
| `DSWPILOT_WEBHOOK_URL` | Webhook URL for queue notifications (Feishu / DingTalk / Slack / Discord / JSON) |
| `DSWPILOT_PLAIN_UI=1` | Disable raw-key menus and fall back to numbered prompts |
| `NO_COLOR=1` | Disable ANSI terminal colors |
| `DSWPILOT_GH_PROXY` | Optional GitHub mirror prefix for `scripts/install.sh` |
| `DSWPILOT_CONFIG_DIR` / `DATA_DIR` / `STATE_DIR` / `SSH_DIR` | Override default XDG / `~/.ssh` directories |

</details>

<details>
<summary><strong>FAQ</strong></summary>

- **Why does `ssh <alias>` say `Could not resolve hostname`?**  
  OpenSSH `Host` matching is case-sensitive. `dswpilot` writes both original-case and lowercase aliases by default (e.g. `Host MyBox mybox`) and checks for case-insensitive conflicts; verify exact aliases via `dswpilot ssh-config list`.
- **Why does manual `proxyclient` take 7–8s or print `[proxy.Provider.readSystemEnvProxy]`?**  
  Ambient `http_proxy`/`https_proxy` variables trigger proxy probing. Entries managed by `dswpilot` strip those variables automatically via `env -u ...`.
- **Why did `proxyclient` fail with `Forbidden` / `Get access token failed`?**  
  Check that your AccessKey and Region match the instance, and that RAM sub-accounts have `paidsw:GetToken`.

</details>

<details>
<summary><strong>Architecture & XDG Layout</strong></summary>

```text
src/dswpilot/
 ├── aliyun_v3.py      # Zero-dependency ACS3-HMAC-SHA256 V3 signer + safe read retries
 ├── dsw_api.py        # STS / AIWorkspace / PAI-DSW client with owner isolation
 ├── config.py         # Multi-profile atomic store + synchronized 0600 proxyclient.<profile>.toml
 ├── proxyclient.py    # Official URL resolution, progress download, ProxyCommand builder
 ├── ssh_keys.py       # Keypair discovery/generation + injection-safe remote authorized_keys
 ├── ssh_config.py     # Backed-up, fenced ~/.ssh/config management
 ├── queue_engine.py   # Detached daemon, flock liveness checks, backoff, webhooks
 ├── remote_ops.py     # Concurrent nvidia-smi overview (`gpu`) & port forwarding (`tunnel`)
 ├── tend_ops.py       # Companion imAlpaCat/tend installer, status parser, control & TUI
 ├── ui.py             # Raw-key arrow/checkbox menus, CJK-aware tables, progress bar
 ├── wizard.py         # Interactive 5-step `init` / `connect` onboarding wizards
 └── cli.py            # Unified CLI dispatcher
```

Local state follows XDG conventions:
- Credentials: `~/.config/dswpilot/` (`0700` dir, `0600` files)
- Managed binary: `~/.local/share/dswpilot/bin/proxyclient`
- Queue logs & locks: `~/.local/state/dswpilot/queues/`

</details>

---

## Security

- **Owner isolation**: Mutating operations verify identity via `sts:GetCallerIdentity` and refuse to operate on instances owned by another user.
- **Strict permissions (`0600`)**: Credentials and synchronized `proxyclient` TOML files are written atomically (`0600`) and verified on load; webhook secrets are passed via child environment variables instead of CLI arguments; `proxyclient` downloads refuse plaintext `http://`.
- **Non-destructive SSH edits**: Always backs up `~/.ssh/config` (`0600`) before touching only fenced managed blocks.

See [SECURITY.md](SECURITY.md) for details.

---

## Development

```bash
PYTHONPATH=src pytest -v          # Run all 60 offline unit, PTY & POSIX sh tests
ruff check src tests scripts      # Lint
mypy src                          # Typecheck
python3 scripts/build_pyz.py      # Build standalone dist/dswpilot.pyz
```

## Documentation & License

[CHANGELOG](CHANGELOG.md) · [SECURITY](SECURITY.md) · [CONTRIBUTING](CONTRIBUTING.md) · [MIT License](LICENSE)
