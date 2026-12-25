"""Unified CLI entrypoint for dswpilot."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, TextIO

from dswpilot import __version__, ui
from dswpilot.config import (
    COMMON_REGIONS,
    DEFAULT_PROFILE,
    ProfileConfig,
    config_exists,
    list_profiles,
    load_profile,
    mask_access_key,
    save_profile,
    sync_proxyclient_credentials,
    verify_secret_file,
)
from dswpilot.dsw_api import (
    STARTING_STATES,
    STOPPABLE_STATES,
    STOPPED_STATES,
    DswApiClient,
    describe_instance_spec,
)
from dswpilot.errors import ConfigError, DswPilotError, FatalApiError
from dswpilot.paths import (
    config_file,
    locks_dir,
    managed_proxyclient_path,
    proxyclient_cred_file,
    ssh_config_file,
    ssh_dir,
)
from dswpilot.proxyclient import (
    ENV_PROXY_VARS,
    OFFICIAL_DOC_URL,
    build_ssh_argv,
    current_platform_label,
    find_proxyclient,
    get_proxyclient_version,
    install_proxyclient,
)
from dswpilot.queue_engine import (
    cancel_queue_worker,
    format_queue_cell,
    list_all_queue_states,
    log_path_for,
    read_queue_state,
    run_worker,
    spawn_background_worker,
)
from dswpilot.ssh_config import (
    SshHostEntry,
    has_unmanaged_host,
    list_managed_hosts,
    remove_ssh_host,
    suggest_alias,
    upsert_ssh_host,
    validate_alias,
)
from dswpilot.ssh_keys import (
    KeyPairInfo,
    build_webterminal_paste_command,
    discover_local_keypairs,
    generate_ed25519_keypair,
    install_key_via_ssh,
    load_keypair_from_private,
    test_key_auth,
)

QUEUE_SUBACTIONS = {"start", "ls", "list", "status", "logs", "cancel", "stop", "_worker"}


def normalize_argv(argv: list[str]) -> list[str]:
    """Allow concise `dswpilot q <target>` as shorthand for `dswpilot q start <target>`."""
    out = list(argv)
    idx = 0
    while idx < len(out) and out[idx].startswith("-"):
        if out[idx] in ("-p", "--profile") and idx + 1 < len(out):
            idx += 2
        else:
            idx += 1
    if idx >= len(out):
        return out
    cmd = out[idx]
    if cmd not in ("queue", "q"):
        return out
    if idx + 1 >= len(out):
        return [*out[: idx + 1], "ls"]
    nxt = out[idx + 1]
    if nxt.startswith("-") or nxt in QUEUE_SUBACTIONS:
        return out
    return [*out[: idx + 1], "start", *out[idx + 1 :]]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dswpilot",
        description=(
            "Zero-dependency CLI autopilot for Alibaba Cloud PAI-DSW: "
            "interactive SSH & key setup, instance control, and unattended GPU auto-queuing."
        ),
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"dswpilot {__version__}"
    )
    parser.add_argument(
        "-p",
        "--profile",
        default=None,
        help="Profile name to use (default: active profile or DSWPILOT_PROFILE).",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="command")

    # init / login
    p_init = sub.add_parser(
        "init",
        aliases=["login"],
        help="Configure Alibaba Cloud credentials, region, and workspace interactively",
    )
    p_init.add_argument("--region", default=None, help="Region ID (e.g. cn-beijing)")
    p_init.add_argument("--workspace", default=None, help="PAI Workspace ID (optional)")
    p_init.add_argument("--proxy", default=None, help="Optional HTTP(S) proxy URL for OpenAPI")

    # connect (flagship interactive wizard)
    p_conn = sub.add_parser(
        "connect",
        help="Guided setup: account -> instance -> SSH keypair -> remote public key -> ~/.ssh/config",
    )
    p_conn.add_argument("target", nargs="?", default=None, help="Optional instance name or InstanceId")
    p_conn.add_argument("--reauth", action="store_true", help="Re-enter Alibaba Cloud credentials first")
    p_conn.add_argument("--all", action="store_true", help="Include all visible instances in workspace")
    p_conn.add_argument("-i", "--identity", default=None, help="Use a specific local SSH private key")
    p_conn.add_argument("--alias", default=None, help="Preferred ~/.ssh/config Host alias")
    p_conn.add_argument(
        "--no-ssh",
        action="store_true",
        help="Finish configuration without launching an interactive SSH session at the end",
    )

    # ls
    p_ls = sub.add_parser("ls", aliases=["list"], help="List your DSW instances and queue status")
    p_ls.add_argument("--all", action="store_true", help="Show all visible instances in workspace")
    p_ls.add_argument("--json", action="store_true", help="Output JSON")

    # status
    p_status = sub.add_parser("status", help="Inspect a single instance")
    p_status.add_argument("target", help="Instance name or InstanceId")
    p_status.add_argument("--json", action="store_true", help="Output JSON")

    # events
    p_ev = sub.add_parser("events", help="View recent system events for an instance")
    p_ev.add_argument("target", help="Instance name or InstanceId")
    p_ev.add_argument("-n", "--limit", type=int, default=20, help="Number of events (default 20)")

    # start
    p_start = sub.add_parser("start", help="Start a stopped/failed instance (idempotent)")
    p_start.add_argument("target", help="Instance name or InstanceId")

    # stop
    p_stop = sub.add_parser("stop", help="Stop a running or queuing instance (with confirmation)")
    p_stop.add_argument("target", help="Instance name or InstanceId")
    p_stop.add_argument("--yes", action="store_true", help="Skip interactive confirmation")

    # ssh
    p_ssh = sub.add_parser("ssh", help="Connect directly to a Running instance via proxyclient")
    p_ssh.add_argument("target", help="Instance name or InstanceId")
    p_ssh.add_argument("-i", "--identity", default=None, help="SSH private key path")
    p_ssh.add_argument("--user", default="root", help="Remote SSH user (default: root)")
    p_ssh.add_argument("--all", action="store_true", help="Allow connecting to shared workspace instances")
    p_ssh.add_argument(
        "remote_cmd",
        nargs="*",
        help="Optional remote command (use `--` before commands containing flags)",
    )

    # queue / q
    p_q = sub.add_parser(
        "queue",
        aliases=["q"],
        help="Unattended background auto-queuing until Running (shorthand: dswpilot q <target>)",
    )
    qsub = p_q.add_subparsers(dest="qaction", required=True, metavar="action")

    q_start = qsub.add_parser("start", help="Start background auto-queue worker")
    q_start.add_argument("target", help="Instance name or InstanceId")
    q_start.add_argument("--interval", type=int, default=60, help="Poll interval seconds (>=15, default 60)")
    q_start.add_argument("--max-hours", type=float, default=0.0, help="Max queue hours (0 = unlimited)")
    q_start.add_argument("--webhook", action="store_true", help="Send webhook on Running/failure/timeout")
    q_start.add_argument("--webhook-url", default=None, help="Explicit webhook URL (or use DSWPILOT_WEBHOOK_URL)")
    q_start.add_argument("--on-ready", default=None, help="Optional remote command to run over SSH once Running")
    q_start.add_argument("--fg", action="store_true", help="Run in foreground instead of background daemon")

    q_ls = qsub.add_parser("ls", aliases=["list", "status"], help="Show queue worker status")
    q_ls.add_argument("target", nargs="?", help="Optional instance name or InstanceId")

    q_logs = qsub.add_parser("logs", help="View queue worker logs")
    q_logs.add_argument("target", help="Instance name or InstanceId")
    q_logs.add_argument("-n", "--lines", type=int, default=50, help="Tail last N lines (default 50)")
    q_logs.add_argument("-f", "--follow", action="store_true", help="Follow log output")

    q_cancel = qsub.add_parser(
        "cancel", aliases=["stop"], help="Stop background queue worker (never stops the instance)"
    )
    q_cancel.add_argument("target", help="Instance name or InstanceId")

    q_worker = qsub.add_parser("_worker", help=argparse.SUPPRESS)
    q_worker.add_argument("--instance-id", required=True)
    q_worker.add_argument("--owner-uid", required=True)
    q_worker.add_argument("--name", required=True)
    q_worker.add_argument("--interval", type=int, default=60)
    q_worker.add_argument("--max-hours", type=float, default=0.0)
    q_worker.add_argument("--webhook", action="store_true")
    q_worker.add_argument("--webhook-url", default=None)
    q_worker.add_argument("--on-ready", default=None)

    # ssh-config
    p_sc = sub.add_parser("ssh-config", help="Manage dswpilot entries in ~/.ssh/config")
    scsub = p_sc.add_subparsers(dest="scaction", required=True, metavar="action")
    scsub.add_parser("list", aliases=["ls"], help="List dswpilot-managed Host entries")

    sc_add = scsub.add_parser("add", help="Add or update a Host entry for a DSW instance")
    sc_add.add_argument("target", help="Instance name or InstanceId")
    sc_add.add_argument("--alias", default=None, help="Custom Host alias")
    sc_add.add_argument("-i", "--identity", default=None, help="SSH private key path")
    sc_add.add_argument("--user", default="root", help="SSH user (default: root)")
    sc_add.add_argument("--all", action="store_true", help="Allow shared workspace instances")

    sc_rm = scsub.add_parser("remove", aliases=["rm"], help="Remove a dswpilot-managed Host entry")
    sc_rm.add_argument("alias", help="Managed Host alias to remove")

    # proxyclient
    p_pc = sub.add_parser("proxyclient", help="Check or install Aliyun PAI-DSW proxyclient")
    pcsub = p_pc.add_subparsers(dest="pcaction", required=True, metavar="action")
    pcsub.add_parser("status", help="Show detected proxyclient path and version")
    pc_inst = pcsub.add_parser("install", help="Install proxyclient from a local path or HTTPS URL")
    pc_inst.add_argument("source", help="Local binary path or direct HTTPS download URL")

    # profiles
    sub.add_parser("profiles", help="List saved profiles")

    # doctor
    sub.add_parser("doctor", help="Diagnose local environment, credentials, proxyclient, and connectivity")

    return parser


def _interactive_login(
    *,
    profile_name: str | None = None,
    region_arg: str | None = None,
    workspace_arg: str | None = None,
    proxy_arg: str | None = None,
) -> ProfileConfig:
    if not ui.is_interactive():
        raise ConfigError("Interactive terminal required for `dswpilot init`.")

    name = profile_name or DEFAULT_PROFILE
    existing: ProfileConfig | None = None
    if config_exists():
        try:
            existing = load_profile(name)
        except DswPilotError:
            existing = None

    ui.heading(f"Alibaba Cloud Account Setup (profile: {name})")
    if existing:
        ui.info(
            f"Existing profile found: region={existing.region}, "
            f"AK={mask_access_key(existing.access_key_id)}, "
            f"workspace={existing.workspace_id or '(all)'}"
        )

    ak = ui.prompt_secret("AccessKey ID (hidden)")
    sk = ui.prompt_secret("AccessKey Secret (hidden)")
    sts = ui.prompt_secret("STS Token (optional, press Enter to skip)", allow_empty=True)

    if region_arg:
        region = region_arg.strip()
    else:
        print("\nSelect PAI-DSW region:")
        labels = [f"{code}  ({desc})" for code, desc in COMMON_REGIONS]
        default_idx = 0
        if existing:
            for i, (code, _) in enumerate(COMMON_REGIONS):
                if code == existing.region:
                    default_idx = i
                    break
        idx, _ = ui.prompt_choice(
            "Region",
            labels,
            default_index=default_idx,
            allow_custom="Enter another region ID manually",
        )
        if idx == -1:
            region = ui.prompt_text("Custom Region ID", default=existing.region if existing else "cn-beijing")
        else:
            region = COMMON_REGIONS[idx][0]

    proxy = proxy_arg if proxy_arg is not None else (existing.proxy if existing else "")

    temp_profile = ProfileConfig(
        name=name,
        region=region,
        access_key_id=ak,
        access_key_secret=sk,
        sts_token=sts,
        proxy=proxy,
        default_identity_file=existing.default_identity_file if existing else "",
        proxyclient_path=existing.proxyclient_path if existing else "",
    )
    client = DswApiClient(temp_profile)

    ui.info("Verifying credentials via Alibaba Cloud STS GetCallerIdentity...")
    ident = client.get_caller_identity()
    ui.ok(f"Authenticated: type={ident.identity_type or 'Account'}, user_id={ident.user_id}")

    ws_id = (workspace_arg or "").strip()
    ws_name = ""
    if not ws_id:
        ui.info(f"Discovering PAI workspaces in {region}...")
        try:
            workspaces = client.list_workspaces()
        except DswPilotError as exc:
            ui.warn(f"Could not auto-list workspaces ({exc}); enter WorkspaceId manually or leave blank.")
            workspaces = []

        if workspaces:
            print("\nSelect default PAI workspace:")
            labels = [w.label for w in workspaces]
            default_ws_idx = 0
            if existing and existing.workspace_id:
                for i, w in enumerate(workspaces):
                    if w.workspace_id == existing.workspace_id:
                        default_ws_idx = i
                        break
            idx, _ = ui.prompt_choice(
                "Workspace",
                labels,
                default_index=default_ws_idx,
                allow_custom="Enter WorkspaceId manually (or leave blank for all workspaces)",
            )
            if idx == -1:
                ws_id = ui.prompt_text("WorkspaceId (optional)", allow_empty=True)
            else:
                ws_id = workspaces[idx].workspace_id
                ws_name = workspaces[idx].display_name or workspaces[idx].workspace_name
        else:
            ws_id = ui.prompt_text(
                "WorkspaceId (press Enter to search across all workspaces)",
                default=existing.workspace_id if existing else "",
                allow_empty=True,
            )

    final_profile = ProfileConfig(
        name=name,
        region=region,
        access_key_id=ak,
        access_key_secret=sk,
        workspace_id=ws_id,
        workspace_name=ws_name,
        sts_token=sts,
        proxy=proxy,
        default_identity_file=existing.default_identity_file if existing else "",
        proxyclient_path=existing.proxyclient_path if existing else "",
    )
    cfg_path, cred_path = save_profile(final_profile, set_current=True)
    ui.ok(f"Saved profile {name!r} to {cfg_path} (0600)")
    ui.ok(f"Synced proxyclient credentials to {cred_path} (0600)")
    return final_profile


def _ensure_proxyclient_interactive(profile: ProfileConfig) -> Path:
    pc = find_proxyclient(profile.proxyclient_path or None)
    if pc:
        ver = get_proxyclient_version(pc) or "unknown"
        ui.ok(f"Found proxyclient: {pc} ({ver})")
        return pc

    ui.heading("Install Aliyun PAI-DSW proxyclient")
    ui.warn(f"proxyclient binary not found on this machine ({current_platform_label()}).")
    print(
        "  Download the official binary for your OS/arch from your PAI-DSW console\n"
        "  (Instance -> Remote Connection -> ProxyClient) or docs:\n"
        f"    {OFFICIAL_DOC_URL}\n"
    )
    if not ui.is_interactive():
        raise FatalApiError(
            "proxyclient not found. Install it with `dswpilot proxyclient install <path-or-url>`."
        )

    while True:
        source = ui.prompt_text(
            "Paste local path to proxyclient binary or direct HTTPS download URL"
        )
        try:
            dst, ver = install_proxyclient(source, proxy=profile.effective_proxy())
            ui.ok(f"Installed proxyclient to {dst} ({ver})")
            return dst
        except DswPilotError as exc:
            ui.warn(str(exc))
            if not ui.prompt_confirm("Try another path or URL?", default=True):
                raise


def _select_or_create_keypair_interactive(
    profile: ProfileConfig,
    explicit_identity: str | None = None,
) -> KeyPairInfo:
    if explicit_identity:
        return load_keypair_from_private(Path(explicit_identity))

    ui.heading("Select SSH Keypair")
    discovered = discover_local_keypairs()
    default_idx = 0
    if profile.default_identity_file:
        target_priv = Path(profile.default_identity_file).expanduser().resolve()
        for i, kp in enumerate(discovered):
            if kp.private_key == target_priv:
                default_idx = i
                break

    if discovered:
        labels = [f"{kp.label}  ({kp.private_key})" for kp in discovered]
        idx, _ = ui.prompt_choice(
            "SSH keypair",
            labels,
            default_index=default_idx,
            allow_custom="Generate a new ed25519 keypair or enter a custom key path",
        )
        if idx != -1:
            return discovered[idx]

        sub_idx, _ = ui.prompt_choice(
            "Action",
            ["Generate a new ed25519 keypair", "Enter an existing private key path"],
            default_index=0,
        )
        if sub_idx == 1:
            raw_path = ui.prompt_text("Path to existing private key (with matching .pub)")
            return load_keypair_from_private(Path(raw_path))
    else:
        ui.info(f"No existing SSH keypairs found in {ssh_dir()}.")
        if not ui.prompt_confirm("Generate a new ed25519 keypair now?", default=True):
            raw_path = ui.prompt_text("Path to existing private key (with matching .pub)")
            return load_keypair_from_private(Path(raw_path))

    default_key_path = ssh_dir() / "id_ed25519_dswpilot"
    suffix = 1
    while default_key_path.exists() or Path(f"{default_key_path}.pub").exists():
        default_key_path = ssh_dir() / f"id_ed25519_dswpilot_{suffix}"
        suffix += 1

    key_path_str = ui.prompt_text("Save new private key to", default=str(default_key_path))
    comment = ui.prompt_text("Key comment", default=f"dswpilot-{profile.name}")
    kp = generate_ed25519_keypair(Path(key_path_str), comment=comment)
    ui.ok(f"Generated ed25519 keypair: {kp.private_key}")
    return kp


def _provision_remote_key_interactive(
    *,
    client: DswApiClient,
    profile: ProfileConfig,
    instance_info: dict[str, Any],
    proxyclient_bin: Path,
    cred_path: Path,
    keypair: KeyPairInfo,
) -> bool:
    iid = str(instance_info["InstanceId"])
    name = str(instance_info.get("InstanceName") or iid)

    ui.heading(f"Remote Public Key Verification ({name})")
    ui.info("Testing passwordless SSH with selected key...")
    auth_ok, auth_msg = test_key_auth(
        proxyclient_bin=proxyclient_bin,
        region=profile.region,
        instance_id=iid,
        cred_path=cred_path,
        identity_file=keypair.private_key,
    )
    if auth_ok:
        ui.ok("Passwordless SSH already works with this keypair.")
        return True

    ui.warn(f"Selected key is not yet accepted by remote instance ({auth_msg}).")
    if not ui.prompt_confirm("Install this public key onto the remote instance now?", default=True):
        return False

    other_keys = [
        kp for kp in discover_local_keypairs() if kp.private_key != keypair.private_key
    ]

    while True:
        methods = [
            "Push via SSH (use another working local key or remote password)",
            "Update via Alibaba Cloud PAI-DSW OpenAPI (UpdateInstance)",
            "Show one-line command to paste into DSW WebTerminal, then verify",
            "Skip remote key setup for now",
        ]
        choice, _ = ui.prompt_choice("Choose provisioning method", methods, default_index=0)

        if choice == 0:
            bootstrap_key: Path | None = None
            interactive_auth = True
            if other_keys:
                key_opts = [f"Use existing key: {kp.label}" for kp in other_keys]
                key_opts.append("Use interactive SSH password / ssh-agent")
                kidx, _ = ui.prompt_choice("Bootstrap SSH auth", key_opts, default_index=0)
                if kidx < len(other_keys):
                    bootstrap_key = other_keys[kidx].private_key
                    interactive_auth = False
            ok_flag, msg = install_key_via_ssh(
                proxyclient_bin=proxyclient_bin,
                region=profile.region,
                instance_id=iid,
                cred_path=cred_path,
                public_key_line=keypair.public_key_line,
                bootstrap_identity_file=bootstrap_key,
                interactive=interactive_auth,
            )
            if ok_flag:
                ui.ok(msg)
                retest_ok, retest_msg = test_key_auth(
                    proxyclient_bin=proxyclient_bin,
                    region=profile.region,
                    instance_id=iid,
                    cred_path=cred_path,
                    identity_file=keypair.private_key,
                )
                if retest_ok:
                    ui.ok("Verified: passwordless SSH now succeeds with the selected key!")
                    return True
                ui.warn(f"Key pushed, but verification failed: {retest_msg}")
            else:
                ui.warn(f"SSH key push did not succeed: {msg}")

        elif choice == 1:
            ui.warn(
                "Note: UpdateInstance replaces the console's single SSHPublicKey field on port 22."
            )
            if not ui.prompt_confirm("Continue updating SSHPublicKey via OpenAPI?", default=True):
                continue
            ui.info("Calling PAI-DSW UpdateInstance to register SSHPublicKey...")
            try:
                client.update_instance_ssh_public_key(
                    iid, keypair.public_key_line, current_info=instance_info
                )
            except DswPilotError as exc:
                ui.warn(f"OpenAPI UpdateInstance failed: {exc}")
                ui.info(
                    "Note: Some PAI-DSW instances only allow API SSHPublicKey updates when Stopped "
                    "or require extra RAM permissions. You can use the WebTerminal option below without stopping."
                )
            else:
                ui.ok("UpdateInstance accepted. Re-testing SSH...")
                time.sleep(2)
                retest_ok, retest_msg = test_key_auth(
                    proxyclient_bin=proxyclient_bin,
                    region=profile.region,
                    instance_id=iid,
                    cred_path=cred_path,
                    identity_file=keypair.private_key,
                )
                if retest_ok:
                    ui.ok("Verified: passwordless SSH now succeeds!")
                    return True
                ui.warn(f"SSH not ready yet ({retest_msg}); API updates may take effect on next restart.")

        elif choice == 2:
            cmd = build_webterminal_paste_command(keypair.public_key_line)
            print("\n  Run this one-liner inside the DSW instance WebTerminal:\n")
            print(f"    {cmd}\n")
            input("  Press Enter after running it in WebTerminal to verify SSH... ")
            retest_ok, retest_msg = test_key_auth(
                proxyclient_bin=proxyclient_bin,
                region=profile.region,
                instance_id=iid,
                cred_path=cred_path,
                identity_file=keypair.private_key,
            )
            if retest_ok:
                ui.ok("Verified: passwordless SSH now succeeds!")
                return True
            ui.warn(f"Verification still failing: {retest_msg}")

        else:
            return False


def cmd_init(args: argparse.Namespace) -> int:
    _interactive_login(
        profile_name=args.profile,
        region_arg=args.region,
        workspace_arg=args.workspace,
        proxy_arg=args.proxy,
    )
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    if not ui.is_interactive():
        raise DswPilotError(
            "`dswpilot connect` is an interactive wizard. For non-interactive SSH use `dswpilot ssh <target>`."
        )

    if args.reauth or not config_exists():
        profile = _interactive_login(profile_name=args.profile)
    else:
        try:
            profile = load_profile(args.profile)
        except ConfigError as exc:
            if "not found" in str(exc).lower():
                profile = _interactive_login(profile_name=args.profile)
            else:
                raise
        else:
            ui.info(
                f"Using profile {profile.name!r} "
                f"(region={profile.region}, AK={mask_access_key(profile.access_key_id)}, "
                f"workspace={profile.workspace_id or 'all'})"
            )
            if ui.prompt_confirm("Switch or re-enter Alibaba Cloud account?", default=False):
                profile = _interactive_login(profile_name=args.profile)

    cred_path = sync_proxyclient_credentials(profile)
    proxyclient_bin = _ensure_proxyclient_interactive(profile)

    client = DswApiClient(profile)
    uid = client.get_caller_identity().user_id

    if args.target:
        _, info = client.resolve_instance(args.target, owner_uid=uid, allow_shared=args.all)
    else:
        ui.heading("Select DSW Instance")
        rows, _ = client.list_instances(all_visible=args.all, owner_uid=uid)
        if not rows:
            raise FatalApiError(
                "No DSW instances found in this workspace. "
                "Check your region/workspace (`dswpilot init`) or try `--all`."
            )
        labels = [
            f"{str(r.get('InstanceName') or '-'):<18}  "
            f"{str(r.get('Status') or '-'):<10}  "
            f"{describe_instance_spec(r):<18}  "
            f"{str(r.get('InstanceId') or '')}"
            for r in rows
        ]
        # Default to first Running instance if available.
        default_idx = next(
            (i for i, r in enumerate(rows) if r.get("Status") == "Running"),
            0,
        )
        idx, _ = ui.prompt_choice("Target instance", labels, default_index=default_idx)
        chosen_id = str(rows[idx]["InstanceId"])
        info = client.get_instance_verified(chosen_id, uid, enforce_owner=not args.all)

    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")

    if status != "Running":
        ui.warn(f"Instance {name} ({iid}) is currently {status}, not Running.")
        if status in STOPPED_STATES:
            action_idx, _ = ui.prompt_choice(
                "How would you like to proceed?",
                [
                    "Start background auto-queue until Running (recommended for busy GPUs)",
                    "Submit a single StartInstance request now",
                    "Continue configuring SSH keys & ~/.ssh/config anyway (skip live test)",
                ],
                default_index=0,
            )
            if action_idx == 0:
                existing_q = read_queue_state(iid)
                if existing_q and existing_q.get("alive"):
                    ui.info(
                        f"{name} already has an active background queue worker ({format_queue_cell(existing_q)})."
                    )
                else:
                    pid = spawn_background_worker(
                        profile_name=profile.name,
                        instance_id=iid,
                        owner_uid=uid,
                        name=name,
                        interval_secs=60,
                        max_hours=0.0,
                        enable_webhook=False,
                        webhook_url=None,
                        on_ready=None,
                    )
                    ui.ok(f"Started background auto-queue for {name} (pid={pid}).")
                ui.info(f"Track logs: dswpilot q logs {name} -f")
                if not ui.prompt_confirm("Pre-configure SSH key & ~/.ssh/config now?", default=True):
                    return 0
            elif action_idx == 1:
                client.start_instance(iid)
                ui.ok("StartInstance accepted.")
                if not ui.prompt_confirm("Pre-configure SSH key & ~/.ssh/config now?", default=True):
                    return 0

    keypair = _select_or_create_keypair_interactive(profile, explicit_identity=args.identity)

    # Persist discovered proxyclient path and preferred key in profile for smooth reuse.
    updated_profile = ProfileConfig(
        name=profile.name,
        region=profile.region,
        access_key_id=profile.access_key_id,
        access_key_secret=profile.access_key_secret,
        workspace_id=profile.workspace_id,
        workspace_name=profile.workspace_name,
        sts_token=profile.sts_token,
        proxy=profile.proxy,
        default_identity_file=str(keypair.private_key),
        proxyclient_path=str(proxyclient_bin),
    )
    save_profile(updated_profile, set_current=False)

    verified = False
    if status == "Running":
        verified = _provision_remote_key_interactive(
            client=client,
            profile=updated_profile,
            instance_info=info,
            proxyclient_bin=proxyclient_bin,
            cred_path=cred_path,
            keypair=keypair,
        )
    else:
        ui.info("Instance is not Running yet; skipping live SSH key check.")
        cmd = build_webterminal_paste_command(keypair.public_key_line)
        print(f"\n  Once {name} is Running, if needed, run this in WebTerminal:\n    {cmd}\n")

    ui.heading("SSH Config Integration (~/.ssh/config)")
    chosen_alias: str | None = None
    if ui.prompt_confirm(f"Add {name} ({iid}) to {ssh_config_file()}?", default=True):
        default_alias = args.alias or suggest_alias(name, iid)
        while True:
            raw_alias = ui.prompt_text(
                "SSH Host alias (lowercase recommended)", default=default_alias
            )
            try:
                candidate = validate_alias(raw_alias)
            except DswPilotError as exc:
                ui.warn(str(exc))
                continue
            if has_unmanaged_host(candidate):
                ui.warn(
                    f"An unmanaged `Host {candidate}` entry already exists in {ssh_config_file()}. "
                    "OpenSSH uses first-match-wins, so an appended entry with the same alias would be shadowed."
                )
                if not ui.prompt_confirm(
                    f"Use alias {candidate!r} anyway? (Choose 'n' to pick a distinct alias)",
                    default=False,
                ):
                    default_alias = f"{candidate}-dsw"
                    continue
            chosen_alias = candidate
            break

        action, backup = upsert_ssh_host(
            SshHostEntry(
                alias=chosen_alias,
                instance_id=iid,
                region=updated_profile.region,
                proxyclient_bin=proxyclient_bin,
                cred_path=cred_path,
                identity_file=keypair.private_key,
            )
        )
        ui.ok(f"{action.capitalize()} `Host {chosen_alias}` in {ssh_config_file()} (0600)")
        if backup:
            ui.info(f"Previous config backed up to {backup}")
        print(f"\n  Connect anytime with:\n    ssh {chosen_alias}\n")

    if (
        status == "Running"
        and not args.no_ssh
        and ui.prompt_confirm(f"Open an SSH session to {name} now?", default=verified)
    ):
        argv = (
            ["ssh", chosen_alias]
            if chosen_alias
            else build_ssh_argv(
                proxyclient_bin=proxyclient_bin,
                region=updated_profile.region,
                instance_id=iid,
                cred_path=cred_path,
                identity_file=keypair.private_key,
            )
        )
        _exec_binary("ssh", argv)

    return 0


def cmd_ls(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    client = DswApiClient(profile)
    rows, total = client.list_instances(all_visible=args.all)
    qstates = list_all_queue_states()

    if args.json:
        payload = {
            "profile": profile.name,
            "region": profile.region,
            "workspace": profile.workspace_id,
            "total": total,
            "instances": [
                {
                    "instance_id": r.get("InstanceId"),
                    "name": r.get("InstanceName"),
                    "status": r.get("Status"),
                    "spec": describe_instance_spec(r),
                    "queue": qstates.get(str(r.get("InstanceId") or "")),
                }
                for r in rows
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    scope = "all visible" if args.all else "owned by me"
    ws_label = profile.workspace_id or "all workspaces"
    print(f"{profile.region} · workspace={ws_label} · {scope} · {total} total\n")
    if not rows:
        print("  (no instances)")
        return 0
    table_rows = [
        [
            str(r.get("InstanceName") or "-"),
            str(r.get("Status") or "-"),
            describe_instance_spec(r),
            str(r.get("InstanceId") or "-"),
            format_queue_cell(qstates.get(str(r.get("InstanceId") or ""))),
        ]
        for r in rows
    ]
    print(ui.render_table(["NAME", "STATUS", "SPEC", "INSTANCE_ID", "QUEUE"], table_rows))
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(args.target)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")
    qstate = read_queue_state(iid)

    if args.json:
        print(
            json.dumps(
                {
                    "name": name,
                    "instance_id": iid,
                    "status": status,
                    "spec": describe_instance_spec(info),
                    "region": profile.region,
                    "workspace": info.get("WorkspaceId"),
                    "reason_code": info.get("ReasonCode"),
                    "reason_message": info.get("ReasonMessage"),
                    "queue": qstate,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print(f"{name}  {status}  ({iid})")
    print(f"  spec      {describe_instance_spec(info)}")
    print(f"  region    {profile.region}  workspace={info.get('WorkspaceId')}")
    if info.get("ReasonCode") or info.get("ReasonMessage"):
        print(f"  reason    {info.get('ReasonCode') or ''} {info.get('ReasonMessage') or ''}".strip())
    if qstate:
        print(f"  queue     {format_queue_cell(qstate)}")
        if qstate.get("note"):
            print(f"  note      {qstate['note']}")
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(args.target)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    events = client.get_instance_events(iid, max_events=max(1, args.limit))
    print(f"{name} ({iid}) — recent {len(events)} event(s):")
    if not events:
        print("  (no events)")
        return 0
    for ev in events:
        print(f"  - {ev}")
    return 0


def _exec_binary(binary: str, argv: list[str]) -> None:
    try:
        os.execvp(binary, argv)
    except FileNotFoundError as exc:
        raise DswPilotError(f"Required command not found in PATH: {binary}") from exc


def _instance_lock(instance_id: str) -> TextIO:
    ldir = locks_dir()
    ldir.mkdir(mode=0o700, parents=True, exist_ok=True)
    return (ldir / f"{instance_id}.lock").open("a", encoding="utf-8")


def cmd_start(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    client = DswApiClient(profile)
    uid, info = client.resolve_instance(args.target)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)

    with _instance_lock(iid) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FatalApiError(f"Another operation is already running for {name}.") from exc

        info = client.get_instance_verified(iid, uid)
        state = str(info["Status"])
        print(f"{name}  {state}")
        if state in STARTING_STATES | {"Running"}:
            ui.info("Instance is already starting or running; no duplicate request sent.")
            return 0
        if state not in STOPPED_STATES:
            raise FatalApiError(f"Instance in state {state!r} cannot be started.")

        client.start_instance(iid)
        ui.ok("StartInstance accepted.")
        after = str(client.get_instance_verified(iid, uid)["Status"])
        print(f"{name}  {after}")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    client = DswApiClient(profile)
    uid, info = client.resolve_instance(args.target)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)

    qstate = read_queue_state(iid)
    if qstate and qstate.get("alive"):
        ui.warn(
            f"{name} has an active auto-queue worker ({format_queue_cell(qstate)}). "
            "Stopping without cancelling will cause it to re-queue."
        )
        if args.yes or (
            ui.is_interactive()
            and ui.prompt_confirm("Cancel background auto-queue first?", default=True)
        ):
            cancel_queue_worker(iid)
            ui.ok("Cancelled background auto-queue worker.")
        else:
            raise FatalApiError(f"Run `dswpilot q cancel {name}` before stopping the instance.")

    with _instance_lock(iid) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FatalApiError(f"Another operation is already running for {name}.") from exc

        info = client.get_instance_verified(iid, uid)
        state = str(info["Status"])
        print(f"{name}  {state}")
        if state in {"Stopped", "Stopping"}:
            return 0
        if state not in STOPPABLE_STATES:
            raise FatalApiError(f"Instance in state {state!r} cannot be stopped.")

        if not args.yes:
            if not ui.is_interactive():
                raise FatalApiError("Interactive confirmation required (or pass --yes).")
            ui.warn("Stopping interrupts running workloads and may discard ephemeral disk data.")
            typed = input(f"Type instance name {name!r} to confirm stop (Enter to cancel): ").strip()
            if typed != name:
                print("Cancelled.")
                return 0
            if str(client.get_instance_verified(iid, uid)["Status"]) != state:
                raise FatalApiError("Instance status changed during confirmation; aborted.")

        client.stop_instance(iid)
        ui.ok("StopInstance accepted.")
        after = str(client.get_instance_verified(iid, uid)["Status"])
        print(f"{name}  {after}")
    return 0


def cmd_ssh(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        raise FatalApiError(
            "proxyclient binary not found. Run `dswpilot connect` or `dswpilot proxyclient install <path-or-url>`."
        )
    cred_path = sync_proxyclient_credentials(profile)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(args.target, allow_shared=args.all)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")
    if status != "Running":
        raise FatalApiError(f"{name} ({iid}) is {status}; cannot SSH until Running.")

    key_path: Path | None = None
    if args.identity:
        key_path = Path(args.identity).expanduser()
    elif profile.default_identity_file:
        cand = Path(profile.default_identity_file).expanduser()
        if cand.is_file():
            key_path = cand

    remote_parts = list(args.remote_cmd or [])
    if remote_parts and remote_parts[0] == "--":
        remote_parts = remote_parts[1:]
    remote_cmd = " ".join(remote_parts) if remote_parts else None

    argv = build_ssh_argv(
        proxyclient_bin=pc,
        region=profile.region,
        instance_id=iid,
        cred_path=cred_path,
        identity_file=key_path,
        user=args.user,
        remote_cmd=remote_cmd,
    )
    _exec_binary("ssh", argv)
    return 0


def _resolve_target_for_queue_offline(profile: ProfileConfig, target: str) -> tuple[str, str]:
    states = list_all_queue_states()
    if target in states:
        return target, str(states[target].get("name") or target)
    matched = [
        (iid, st)
        for iid, st in states.items()
        if str(st.get("name") or "").lower() == target.lower()
    ]
    if len(matched) == 1:
        return matched[0][0], str(matched[0][1].get("name") or target)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(target)
    return str(info["InstanceId"]), str(info.get("InstanceName") or info["InstanceId"])


def cmd_queue(args: argparse.Namespace) -> int:
    action = args.qaction
    if action == "start":
        if args.interval < 15:
            raise FatalApiError("--interval must be at least 15 seconds.")
        profile = load_profile(args.profile)
        client = DswApiClient(profile)
        uid, info = client.resolve_instance(args.target)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        status = str(info.get("Status") or "")

        if status == "Running":
            ui.ok(f"{name} ({iid}) is already Running.")
            return 0
        existing = read_queue_state(iid)
        if existing and existing.get("alive"):
            ui.info(f"{name} ({iid}) already has an active queue worker ({format_queue_cell(existing)}).")
            ui.info(f"Tail logs: dswpilot q logs {name} -f")
            return 0

        if args.fg:
            return run_worker(
                profile,
                iid,
                uid,
                name,
                interval_secs=args.interval,
                max_hours=args.max_hours,
                enable_webhook=args.webhook or bool(args.webhook_url),
                webhook_url=args.webhook_url,
                on_ready=args.on_ready,
            )

        pid = spawn_background_worker(
            profile_name=profile.name,
            instance_id=iid,
            owner_uid=uid,
            name=name,
            interval_secs=args.interval,
            max_hours=args.max_hours,
            enable_webhook=args.webhook or bool(args.webhook_url),
            webhook_url=args.webhook_url,
            on_ready=args.on_ready,
        )
        ui.ok(f"Started background auto-queue: {name} ({iid}, pid={pid}, current={status})")
        ui.info(f"Status: dswpilot q ls {name}")
        ui.info(f"Logs:   dswpilot q logs {name} -f")
        ui.info(f"Cancel: dswpilot q cancel {name}")
        return 0

    if action in ("ls", "list", "status"):
        if args.target:
            profile = load_profile(args.profile)
            client = DswApiClient(profile)
            _, info = client.resolve_instance(args.target)
            iid = str(info["InstanceId"])
            name = str(info.get("InstanceName") or iid)
            st = read_queue_state(iid)
            if not st:
                print(f"{name} ({iid}): no queue worker record (live status: {info['Status']}).")
                return 0
            print(f"{name} ({iid}) · live status: {info['Status']}")
            print(f"  queue     {format_queue_cell(st)} (pid={st.get('pid')})")
            print(f"  attempts  {st.get('attempts', 0)} · interval={st.get('interval_secs', 60)}s")
            if st.get("note"):
                print(f"  note      {st['note']}")
            print(f"  log       {log_path_for(iid)}")
            return 0

        states = list_all_queue_states()
        if not states:
            print("No background queue workers found. Start one with `dswpilot q <instance>`.")
            return 0
        ordered = sorted(states.items(), key=lambda kv: not kv[1].get("alive", False))
        table_rows = [
            [
                str(st.get("name") or "-"),
                iid,
                format_queue_cell(st),
                str(st.get("last_status") or "-"),
            ]
            for iid, st in ordered
        ]
        print(ui.render_table(["NAME", "INSTANCE_ID", "QUEUE", "LAST_STATUS"], table_rows))
        return 0

    if action == "logs":
        profile = load_profile(args.profile)
        iid, name = _resolve_target_for_queue_offline(profile, args.target)
        lpath = log_path_for(iid)
        if not lpath.is_file():
            print(f"No queue log file found for {name} ({iid}) at {lpath}.")
            return 0
        lines_n = str(max(1, args.lines))
        if args.follow:
            _exec_binary("tail", ["tail", "-n", lines_n, "-f", str(lpath)])
        try:
            res = subprocess.run(["tail", "-n", lines_n, str(lpath)], check=False)
        except FileNotFoundError as exc:
            raise DswPilotError("Required command not found in PATH: tail") from exc
        return res.returncode

    if action in ("cancel", "stop"):
        profile = load_profile(args.profile)
        iid, name = _resolve_target_for_queue_offline(profile, args.target)
        if cancel_queue_worker(iid):
            ui.ok(f"Cancelled background queue worker for {name} ({iid}); instance was NOT stopped.")
        else:
            ui.info(f"No active queue worker for {name} ({iid}).")
        return 0

    if action == "_worker":
        profile = load_profile(args.profile)
        return run_worker(
            profile,
            args.instance_id,
            args.owner_uid,
            args.name,
            interval_secs=args.interval,
            max_hours=args.max_hours,
            enable_webhook=args.webhook or bool(args.webhook_url),
            webhook_url=args.webhook_url,
            on_ready=args.on_ready,
        )

    raise FatalApiError(f"Unknown queue action: {action}")


def cmd_ssh_config(args: argparse.Namespace) -> int:
    action = args.scaction
    if action in ("list", "ls"):
        entries = list_managed_hosts()
        if not entries:
            print(f"No dswpilot-managed entries in {ssh_config_file()}.")
            return 0
        rows = [
            [e["alias"], e["instance_id"], e["region"], e["identity_file"] or "-"]
            for e in entries
        ]
        print(ui.render_table(["ALIAS", "INSTANCE_ID", "REGION", "IDENTITY_FILE"], rows))
        return 0

    if action == "add":
        profile = load_profile(args.profile)
        pc = find_proxyclient(profile.proxyclient_path or None)
        if not pc:
            raise FatalApiError(
                "proxyclient binary not found. Install it first via `dswpilot proxyclient install <path-or-url>`."
            )
        cred_path = sync_proxyclient_credentials(profile)
        client = DswApiClient(profile)
        _, info = client.resolve_instance(args.target, allow_shared=args.all)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        alias = validate_alias(args.alias or suggest_alias(name, iid))
        if has_unmanaged_host(alias):
            ui.warn(
                f"An unmanaged `Host {alias}` already exists in {ssh_config_file()} and may shadow this entry."
            )
        key_path = (
            Path(args.identity).expanduser()
            if args.identity
            else (
                Path(profile.default_identity_file).expanduser()
                if profile.default_identity_file
                else None
            )
        )
        op, backup = upsert_ssh_host(
            SshHostEntry(
                alias=alias,
                instance_id=iid,
                region=profile.region,
                proxyclient_bin=pc,
                cred_path=cred_path,
                identity_file=key_path,
                user=args.user,
            )
        )
        ui.ok(f"{op.capitalize()} `Host {alias}` -> {iid} in {ssh_config_file()}")
        if backup:
            ui.info(f"Backup written to {backup}")
        return 0

    if action in ("remove", "rm"):
        removed, backup = remove_ssh_host(args.alias)
        if not removed:
            ui.warn(f"No dswpilot-managed `Host {args.alias}` found in {ssh_config_file()}.")
            return 1
        ui.ok(f"Removed managed `Host {args.alias}` from {ssh_config_file()}")
        if backup:
            ui.info(f"Backup written to {backup}")
        return 0

    raise FatalApiError(f"Unknown ssh-config action: {action}")


def cmd_proxyclient(args: argparse.Namespace) -> int:
    if args.pcaction == "status":
        preferred: str | None = None
        if config_exists():
            try:
                preferred = load_profile(args.profile).proxyclient_path or None
            except DswPilotError:
                preferred = None
        pc = find_proxyclient(preferred)
        if pc:
            ver = get_proxyclient_version(pc) or "unknown"
            ui.ok(f"{pc} ({ver})")
            return 0
        ui.warn(
            f"proxyclient not found. Managed path is {managed_proxyclient_path()} "
            f"(platform: {current_platform_label()})."
        )
        print(f"  Docs: {OFFICIAL_DOC_URL}")
        return 1

    if args.pcaction == "install":
        proxy = ""
        if config_exists():
            try:
                proxy = load_profile(args.profile).effective_proxy()
            except DswPilotError:
                proxy = ""
        dst, ver = install_proxyclient(args.source, proxy=proxy)
        ui.ok(f"Installed proxyclient to {dst} ({ver})")
        return 0

    raise FatalApiError(f"Unknown proxyclient action: {args.pcaction}")


def cmd_profiles(_args: argparse.Namespace) -> int:
    current, names = list_profiles()
    if not names:
        print("No profiles configured. Run `dswpilot init`.")
        return 0
    for name in names:
        marker = "*" if name == current else " "
        print(f"  {marker} {name}")
    return 0


def _tcp_probe(host: str, port: int, timeout: float = 4.0) -> tuple[bool, str]:
    t0 = time.monotonic()
    try:
        with socket.create_connection((host, port), timeout=timeout):
            elapsed = (time.monotonic() - t0) * 1000
            return True, f"{elapsed:.0f}ms"
    except OSError as exc:
        return False, str(exc)


def cmd_doctor(args: argparse.Namespace) -> int:
    ui.heading(f"dswpilot doctor (v{__version__} · {current_platform_label()})")
    issues = 0

    ui.ok(f"Python {sys.version.split()[0]}")
    for tool in ("ssh", "ssh-keygen"):
        found = shutil.which(tool)
        if found:
            ui.ok(f"{tool}: {found}")
        else:
            ui.warn(f"{tool}: not found in PATH")
            issues += 1

    active_env_proxies = [v for v in ENV_PROXY_VARS if os.environ.get(v)]
    if active_env_proxies:
        ui.info(
            f"Ambient proxy env vars detected ({', '.join(active_env_proxies)}). "
            "dswpilot automatically bypasses them for Aliyun API & proxyclient direct connections."
        )

    profile: ProfileConfig | None = None
    if config_exists():
        try:
            verify_secret_file(config_file())
            profile = load_profile(args.profile)
            ui.ok(
                f"Config OK: profile={profile.name}, region={profile.region}, "
                f"AK={mask_access_key(profile.access_key_id)}, "
                f"workspace={profile.workspace_id or '(all)'}"
            )
            cred_p = proxyclient_cred_file(profile.name)
            if cred_p.exists():
                verify_secret_file(cred_p)
                ui.ok(f"proxyclient credentials OK: {cred_p} (0600)")
            else:
                ui.warn(f"proxyclient credentials missing at {cred_p}; run `dswpilot init` or `connect`.")
                issues += 1
        except DswPilotError as exc:
            ui.warn(f"Config issue: {exc}")
            issues += 1
    else:
        ui.warn(f"Not configured yet ({config_file()} missing). Run `dswpilot init` or `dswpilot connect`.")
        issues += 1

    pc = find_proxyclient(profile.proxyclient_path if profile else None)
    if pc:
        ver = get_proxyclient_version(pc) or "unknown"
        ui.ok(f"proxyclient: {pc} ({ver})")
    else:
        ui.warn("proxyclient: not found. Run `dswpilot proxyclient install <path-or-url>`.")
        issues += 1

    region = profile.region if profile else "cn-beijing"
    for label, host in (
        ("Alibaba Cloud STS", f"sts.{region}.aliyuncs.com"),
        ("PAI AIWorkspace", f"aiworkspace.{region}.aliyuncs.com"),
        ("PAI-DSW OpenAPI", f"pai-dsw.{region}.aliyuncs.com"),
    ):
        ok_tcp, detail = _tcp_probe(host, 443)
        if ok_tcp:
            ui.ok(f"Direct TCP {label} ({host}:443): reachable ({detail})")
        else:
            ui.warn(f"Direct TCP {label} ({host}:443): failed ({detail})")
            issues += 1

    managed = list_managed_hosts()
    ui.info(f"Managed ~/.ssh/config entries: {len(managed)} ({ssh_config_file()})")

    if profile:
        try:
            ident = DswApiClient(profile).get_caller_identity()
            ui.ok(f"Live STS auth OK: {ident.identity_type or 'Account'} ({ident.user_id})")
        except DswPilotError as exc:
            ui.warn(f"Live STS auth failed: {exc}")
            issues += 1

    print()
    if issues == 0:
        ui.ok("All checks passed.")
        return 0
    ui.warn(f"Completed with {issues} warning(s).")
    return 1


def main(raw_argv: list[str] | None = None) -> int:
    os.umask(0o077)
    argv = normalize_argv(list(sys.argv[1:] if raw_argv is None else raw_argv))
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command in ("init", "login"):
            return cmd_init(args)
        if args.command == "connect":
            return cmd_connect(args)
        if args.command in ("ls", "list"):
            return cmd_ls(args)
        if args.command == "status":
            return cmd_status(args)
        if args.command == "events":
            return cmd_events(args)
        if args.command == "start":
            return cmd_start(args)
        if args.command == "stop":
            return cmd_stop(args)
        if args.command == "ssh":
            return cmd_ssh(args)
        if args.command in ("queue", "q"):
            return cmd_queue(args)
        if args.command == "ssh-config":
            return cmd_ssh_config(args)
        if args.command == "proxyclient":
            return cmd_proxyclient(args)
        if args.command == "profiles":
            return cmd_profiles(args)
        if args.command == "doctor":
            return cmd_doctor(args)
    except DswPilotError as exc:
        ui.err(str(exc))
        return 1
    except (EOFError, KeyboardInterrupt):
        print("\nInterrupted.", file=sys.stderr)
        return 130
    return 0


def entrypoint() -> int:
    return main()
