# Changelog

All notable changes to `dswpilot` are documented in this file.

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and [Semantic Versioning](https://semver.org/).

## [0.5.0] - 2026-12-27

### Added
- **Dual-case SSH host aliases**: `connect` and `ssh-config add` now configure both original-case and lowercase aliases (e.g. `Host MyBox mybox`) in one managed block, with case-insensitive removal in `ssh-config remove`.
- **Case-insensitive `~/.ssh/config` conflict detection & colored unified diff**: automatically detects existing managed or hand-written `Host` blocks (ignoring case), prints a colorized unified diff, and lets users replace safely (preserving sibling hosts in multi-host blocks and creating `0600` backups), keep existing config, or choose a new alias (`--replace` for non-interactive `ssh-config add`).
- **Post-queue auto-provisioning & live queue upgrades**:
  - `dswpilot q <target> --ensure-key [--api-key-fallback]` automatically verifies SSH key access on `Running`, reports no-op when already present, or non-destructively appends the key via another local bootstrap key.
  - `dswpilot q <target> --update` (and interactive prompts in `dswpilot connect`) smoothly reloads an active local queue watcher to enable post-ready auto-key and auto-`tend` without interrupting cloud queuing.
- **Explicit idempotent status reporting**:
  - Remote SSH key verification/installation explicitly distinguishes already-present (no-op) vs newly added.
  - `tend` setup/up/stop and `connect` pre-probing are fully idempotent (recognizing `tend` exit code `3` when stopped, skipping redundant pulses when already running, and clearly reporting what changed vs stayed untouched).
- **Consistent hardware spec summary**: `dswpilot ls` and `connect` now consistently display CPU and memory alongside GPU info (e.g. `4x GeForce-4090 (56C/400G)` / `4 GPU (56C/400G)`).

### Changed
- Extracted interactive onboarding wizards (`init` / `connect`) from `cli.py` into dedicated `wizard.py` and deduplicated SSH/proxyclient setup context.

## [0.4.0] - 2026-12-26

### Added
- First-class companion integration with [`tend`](https://github.com/imAlpaCat/tend) (remote keep-warm & container telemetry without `systemd`):
  - `dswpilot tend setup [targets...]`: remotely install `tend` (direct GitHub with automatic China mirror fallback) and launch `tend up --initial-pulse`.
  - `dswpilot tend status [targets...] [--json]`: concurrent multi-node `tend` health, risk level, remaining idle window, and pulse count overview.
  - `dswpilot tend up / stop / mode / tui`: full remote lifecycle control and one-command PTY attachment to `tend`'s live Braille TUI.
  - `dswpilot q <target> --tend [--tend-mode ...] [--tend-install]`: automatically launch (and optionally install) `tend` on the remote instance the moment background queuing reaches `Running`.
  - Optional post-verification `tend` keep-warm prompt in `dswpilot connect`.

## [0.3.1] - 2026-12-26

### Fixed
- Fixed `proxyclient connect` TOML credential parsing bug: `proxyclient connect -c <file>` always parses credentials as TOML regardless of extension. Switched synchronized credentials to `proxyclient.<profile>.toml` (`0600`) and automatically migrate existing legacy `.json` credential files in-place.
- Made `test_raw_multi_menu_in_real_pty` wait deterministically for initial menu rendering before sending keystrokes.

## [0.3.0] - 2026-12-26

### Added
- `dswpilot gpu`: concurrent multi-node `nvidia-smi` inspection across all Running instances with memory/utilization summary and `--json` output.
- `dswpilot tunnel` (alias `forward`): one-command SSH port forwarding (`6006` or `16006:6006`) with local port conflict pre-checks and clear local URLs.
- Automatic single retry on transient network/timeout errors for safe idempotent read API calls (`GET` & `sts:GetCallerIdentity`), with tighter `12s` per-request timeout.
- Project community docs: `CHANGELOG.md`, `SECURITY.md`, GitHub Issue templates, terminal preview (`docs/demo.svg`), and optional `DSWPILOT_GH_PROXY` support in `scripts/install.sh`.

## [0.2.0] - 2026-12-26

### Added
- Zero-dependency interactive terminal UI upgrade using `termios` + `tty`: arrow-key single choice, Space checkbox multi-select, `a` toggle-all, and automatic clean cursor restoration (`DSWPILOT_PLAIN_UI=1` fallback supported).
- CJK East-Asian display width and ANSI-aware table rendering (`unicodedata`).
- Semantic status badges (`Running`, `Queuing`, `Failed`, `Stopped`), 5-step wizard headers, and real-time download progress bar for `proxyclient`.

## [0.1.3] - 2026-12-25

### Added
- Flexible multi-instance selection in `dswpilot connect` (`1,2`, `1-3`, `all`, or multiple CLI targets) with shared SSH key setup, batch `~/.ssh/config` integration, and final summary table.

## [0.1.2] - 2026-12-25

### Added
- Automatic official `proxyclient` download URL resolution from Alibaba Cloud documentation (`https://help.aliyun.com/zh/pai/connect-to-a-dsw-instance-over-ssh`) with user confirmation and zero-argument `dswpilot proxyclient install`.

## [0.1.1] - 2026-12-25

### Changed
- Switched default README and CLI interface to Simplified Chinese with step-by-step onboarding guides for AccessKey creation, `proxyclient` installation, and WebTerminal key provisioning.
- Fixed Python 3.10/3.11 `argparse` compatibility when passing `-- <remote-cmd>` with trailing options in `dswpilot ssh`.

## [0.1.0] - 2026-12-25

### Added
- Initial zero-dependency open-source release with built-in Alibaba Cloud V3 (`ACS3-HMAC-SHA256`) signing, `0600` credential sync, guided `connect` wizard, idempotent `~/.ssh/config` management, unattended background auto-queuing, and standalone `.pyz` distribution.
