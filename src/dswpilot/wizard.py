"""Interactive onboarding wizards for `dswpilot init` and `dswpilot connect`."""
from __future__ import annotations

import argparse
import os
import time
from pathlib import Path
from typing import Any

from dswpilot import ui
from dswpilot.config import (
    COMMON_REGIONS,
    DEFAULT_PROFILE,
    ProfileConfig,
    config_exists,
    load_profile,
    mask_access_key,
    save_profile,
    sync_proxyclient_credentials,
)
from dswpilot.dsw_api import (
    STOPPED_STATES,
    DswApiClient,
    describe_instance_spec,
)
from dswpilot.errors import ConfigError, DswPilotError, FatalApiError
from dswpilot.paths import (
    managed_proxyclient_path,
    ssh_config_file,
    ssh_dir,
)
from dswpilot.proxyclient import (
    OFFICIAL_DOC_URL,
    build_ssh_argv,
    current_platform_label,
    find_proxyclient,
    get_proxyclient_version,
    install_proxyclient,
    resolve_official_download_url,
)
from dswpilot.queue_engine import (
    cancel_queue_worker,
    format_queue_cell,
    read_queue_state,
    spawn_background_worker,
)
from dswpilot.ssh_config import (
    HostBlockMatch,
    SshHostEntry,
    apply_ssh_config_plan,
    find_matching_hosts,
    parse_aliases_input,
    plan_ssh_host_change,
    suggest_aliases,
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
from dswpilot.tend_ops import (
    build_remote_tend_up_cmd,
    parse_tend_action_output,
    probe_instances_tend_concurrent,
    run_remote_tend_command,
)

AK_CONSOLE_URL = "https://ram.console.aliyun.com/manage/ak"


def exec_binary(binary: str, argv: list[str]) -> None:
    try:
        os.execvp(binary, argv)
    except FileNotFoundError as exc:
        raise DswPilotError(f"PATH 中未找到必需命令：{binary}") from exc


def download_with_progress(source: str, *, proxy: str) -> tuple[Path, str]:
    on_progress, finish = ui.make_download_progress_callback()
    try:
        return install_proxyclient(source, proxy=proxy, on_progress=on_progress)
    finally:
        finish()


def _print_accesskey_guide() -> None:
    print(
        "\n  如何获取阿里云 AccessKey（AK / SK）：\n"
        f"    1. 打开阿里云控制台：{AK_CONSOLE_URL}\n"
        "       （或登录阿里云后点击右上角头像 →「AccessKey 管理」）\n"
        "    2. 建议使用 RAM 子账号的 AK/SK；若使用子账号，需主账号授予\n"
        "       paidsw:GetToken、paidsw:ListInstances 等权限（最小策略见 README）。\n"
        "    3. AccessKey Secret 仅在创建时显示一次；下面输入时终端会自动隐藏不回显。\n"
    )


def interactive_login(
    *,
    profile_name: str | None = None,
    region_arg: str | None = None,
    workspace_arg: str | None = None,
    proxy_arg: str | None = None,
    step_label: bool = False,
) -> ProfileConfig:
    if not ui.is_interactive():
        raise ConfigError("请在交互式终端中运行 `dswpilot init` 配置账号。")

    name = profile_name or DEFAULT_PROFILE
    existing: ProfileConfig | None = None
    if config_exists():
        try:
            existing = load_profile(name)
        except DswPilotError:
            existing = None

    if step_label:
        ui.step_heading(1, 5, f"配置阿里云账号（配置名: {name}）")
    else:
        ui.heading(f"配置阿里云账号（配置名: {name}）")
    if existing:
        ui.info(
            f"检测到已有配置：地域={existing.region}，AK={mask_access_key(existing.access_key_id)}，"
            f"工作空间={existing.workspace_id or '全部'}"
        )

    _print_accesskey_guide()

    ak = ui.prompt_secret("请输入 AccessKey ID（输入不回显）")
    sk = ui.prompt_secret("请输入 AccessKey Secret（输入不回显）")
    sts = ui.prompt_secret("请输入 STS Token（主账号或普通 RAM 子账号直接回车跳过）", allow_empty=True)

    if region_arg:
        region = region_arg.strip()
    else:
        print("\n请选择你的 PAI-DSW 实例所在地域：")
        labels = [f"{code}  （{desc}）" for code, desc in COMMON_REGIONS]
        default_idx = 0
        if existing:
            for i, (code, _) in enumerate(COMMON_REGIONS):
                if code == existing.region:
                    default_idx = i
                    break
        idx, _ = ui.prompt_choice(
            "选择地域",
            labels,
            default_index=default_idx,
            allow_custom="手动输入其他地域 ID",
        )
        if idx == -1:
            region = ui.prompt_text("请输入地域 ID", default=existing.region if existing else "cn-beijing")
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

    ui.info("正在通过阿里云 STS GetCallerIdentity 校验账号身份...")
    ident = client.get_caller_identity()
    ui.ok(f"身份校验通过：类型={ident.identity_type or 'Account'}，UserId={ident.user_id}")

    ws_id = (workspace_arg or "").strip()
    ws_name = ""
    if not ws_id:
        ui.info(f"正在查询地域 {region} 下可见的 PAI 工作空间...")
        try:
            workspaces = client.list_workspaces()
        except DswPilotError as exc:
            ui.warn(f"自动查询工作空间失败（{exc}），你可以手动输入 WorkspaceId 或直接回车查询全部。")
            workspaces = []

        if workspaces:
            print("\n请选择默认 PAI 工作空间：")
            labels = [w.label for w in workspaces]
            default_ws_idx = 0
            if existing and existing.workspace_id:
                for i, w in enumerate(workspaces):
                    if w.workspace_id == existing.workspace_id:
                        default_ws_idx = i
                        break
            idx, _ = ui.prompt_choice(
                "选择工作空间",
                labels,
                default_index=default_ws_idx,
                allow_custom="手动输入 WorkspaceId（或留空以查询全部工作空间）",
            )
            if idx == -1:
                ws_id = ui.prompt_text("WorkspaceId（可选，留空按回车）", allow_empty=True)
            else:
                ws_id = workspaces[idx].workspace_id
                ws_name = workspaces[idx].display_name or workspaces[idx].workspace_name
        else:
            ws_id = ui.prompt_text(
                "请输入 WorkspaceId（可在 PAI 控制台工作空间列表查看，直接回车则查询全部）",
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
    ui.ok(f"已保存账号配置 {name!r} 至 {cfg_path}（权限 0600）")
    ui.ok(f"已自动同步 proxyclient 凭据至 {cred_path}（权限 0600）")
    return final_profile


def ensure_proxyclient_interactive(profile: ProfileConfig, *, step_label: bool = False) -> Path:
    if step_label:
        ui.step_heading(2, 5, "检查 / 安装官方 proxyclient")
    pc = find_proxyclient(profile.proxyclient_path or None)
    if pc:
        ver = get_proxyclient_version(pc) or "未知版本"
        ui.ok(f"已检测到 proxyclient：{pc}（{ver}）")
        return pc

    plat = current_platform_label()
    if not step_label:
        ui.heading("安装阿里云 PAI-DSW 官方 proxyclient")
    ui.warn(f"本机尚未找到 proxyclient 可执行文件（当前平台：{plat}）。")
    if not ui.is_interactive():
        raise FatalApiError(
            "未找到 proxyclient，请先运行 `dswpilot proxyclient install --yes` 自动安装。"
        )

    official_url, _ = resolve_official_download_url(plat, proxy=profile.effective_proxy())
    if official_url:
        print(
            f"\n  已匹配阿里云官方文档（{OFFICIAL_DOC_URL}）中的 {plat} 官方下载直链：\n"
            f"    {official_url}\n"
            f"  将自动下载、校验并安装到：{managed_proxyclient_path()}\n"
        )
        if ui.prompt_confirm("是否确认从阿里云官方直链自动下载安装 proxyclient？", default=True):
            ui.info("正在从阿里云下载官方 proxyclient（约 14 MB）...")
            try:
                dst, ver = download_with_progress(official_url, proxy=profile.effective_proxy())
                ui.ok(f"已安装 proxyclient 至 {dst}（{ver}）")
                return dst
            except DswPilotError as exc:
                ui.warn(f"自动下载失败：{exc}")
    else:
        print(
            f"\n  官方文档暂未提供 {plat} 的预编译直链，请查阅：\n"
            f"    {OFFICIAL_DOC_URL}\n"
        )

    while True:
        source = ui.prompt_text("请粘贴本地 proxyclient 文件路径或自定义 HTTPS 下载链接")
        try:
            dst, ver = download_with_progress(source, proxy=profile.effective_proxy())
            ui.ok(f"已安装 proxyclient 至 {dst}（{ver}）")
            return dst
        except DswPilotError as exc:
            ui.warn(str(exc))
            if not ui.prompt_confirm("是否重新输入其他路径或链接？", default=True):
                raise


def select_or_create_keypair_interactive(
    profile: ProfileConfig,
    explicit_identity: str | None = None,
    *,
    step_label: bool = False,
) -> KeyPairInfo:
    if explicit_identity:
        return load_keypair_from_private(Path(explicit_identity))

    if step_label:
        ui.step_heading(4, 5, "选择或生成 SSH 公私钥")
    else:
        ui.heading("选择或生成 SSH 公私钥")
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
            "选择用于免密登录的 SSH 密钥对",
            labels,
            default_index=default_idx,
            allow_custom="新建一把 ed25519 密钥对，或手动指定其他私钥路径",
        )
        if idx != -1:
            return discovered[idx]

        sub_idx, _ = ui.prompt_choice(
            "请选择操作",
            ["新建一把 ed25519 密钥对（推荐）", "手动输入已有私钥路径"],
            default_index=0,
        )
        if sub_idx == 1:
            raw_path = ui.prompt_text("请输入已有私钥路径（同目录需有对应的 .pub 公钥文件）")
            return load_keypair_from_private(Path(raw_path))
    else:
        ui.info(f"在 {ssh_dir()} 下未发现已有 SSH 密钥对。")
        if not ui.prompt_confirm("是否现在生成一把新的 ed25519 密钥对？", default=True):
            raw_path = ui.prompt_text("请输入已有私钥路径（同目录需有对应的 .pub 公钥文件）")
            return load_keypair_from_private(Path(raw_path))

    default_key_path = ssh_dir() / "id_ed25519_dswpilot"
    suffix = 1
    while default_key_path.exists() or Path(f"{default_key_path}.pub").exists():
        default_key_path = ssh_dir() / f"id_ed25519_dswpilot_{suffix}"
        suffix += 1

    key_path_str = ui.prompt_text("新私钥保存路径", default=str(default_key_path))
    comment = ui.prompt_text("公钥备注（comment）", default=f"dswpilot-{profile.name}")
    kp = generate_ed25519_keypair(Path(key_path_str), comment=comment)
    ui.ok(f"已生成 ed25519 密钥对：{kp.private_key}（权限 0600）")
    return kp


def provision_remote_key_interactive(
    *,
    client: DswApiClient,
    profile: ProfileConfig,
    instance_info: dict[str, Any],
    proxyclient_bin: Path,
    cred_path: Path,
    keypair: KeyPairInfo,
) -> tuple[bool, str]:
    """Verify/provision SSH public key on a running instance.

    Returns (verified, key_status) where key_status is 'already_present' | 'added' | 'skipped'.
    """
    iid = str(instance_info["InstanceId"])
    name = str(instance_info.get("InstanceName") or iid)

    ui.heading(f"远端公钥校验与写入（{name}）")
    ui.info(f"正在检测远端是否已配置公钥（{keypair.public_key.name}）...")
    auth_ok, auth_msg = test_key_auth(
        proxyclient_bin=proxyclient_bin,
        region=profile.region,
        instance_id=iid,
        cred_path=cred_path,
        identity_file=keypair.private_key,
    )
    if auth_ok:
        ui.ok(
            f"已检测到远端存在当前公钥（{keypair.public_key.name}），免密 SSH 登录正常，未对远端公钥做任何修改。"
        )
        return True, "already_present"

    ui.warn(f"远端实例尚未检测到该公钥（{auth_msg}）。")
    if not ui.prompt_confirm("是否现在把这把公钥写入远端实例？", default=True):
        return False, "skipped"

    other_keys = [
        kp for kp in discover_local_keypairs() if kp.private_key != keypair.private_key
    ]

    while True:
        methods = [
            "通过已有 SSH 通道自动写入（用另一把可登的旧私钥，或远端密码登录追加）",
            "通过阿里云 OpenAPI（UpdateInstance）写入公钥（会覆盖控制台原有的单个公钥）",
            "显示单行命令，手动粘贴到 DSW WebTerminal 后回车自动验收（推荐、无需停机）",
            "暂时跳过，稍后自行配置",
        ]
        choice, _ = ui.prompt_choice(
            "请选择远端写入公钥的方式", methods, default_index=2 if not other_keys else 0
        )

        if choice == 0:
            bootstrap_key: Path | None = None
            interactive_auth = True
            if other_keys:
                key_opts = [f"使用本地已有私钥：{kp.label}" for kp in other_keys]
                key_opts.append("使用交互式密码或 ssh-agent 登录")
                kidx, _ = ui.prompt_choice("选择当前可用于登录远端的认证方式", key_opts, default_index=0)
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
                if msg == "already_present":
                    ui.ok("检测到远端 ~/.ssh/authorized_keys 已包含该公钥，未做重复写入，正在复测免密登录...")
                else:
                    ui.ok("已将公钥追加写入远端 ~/.ssh/authorized_keys（幂等写入），正在复测免密登录...")
                retest_ok, retest_msg = test_key_auth(
                    proxyclient_bin=proxyclient_bin,
                    region=profile.region,
                    instance_id=iid,
                    cred_path=cred_path,
                    identity_file=keypair.private_key,
                )
                if retest_ok:
                    status_tag = "already_present" if msg == "already_present" else "added"
                    ui.ok("验收通过！现在已可使用所选私钥免密 SSH 登录。")
                    return True, status_tag
                ui.warn(f"公钥已写入，但复测仍未通过：{retest_msg}")
            else:
                ui.warn(f"SSH 写入未成功：{msg}")

        elif choice == 1:
            ui.warn("注意：UpdateInstance 会覆盖 PAI-DSW 控制台端口 22 上的单个 SSHPublicKey 字段。")
            if not ui.prompt_confirm("确认通过 OpenAPI 更新公钥？", default=True):
                continue
            ui.info("正在调用 PAI-DSW UpdateInstance 接口...")
            try:
                client.update_instance_ssh_public_key(
                    iid, keypair.public_key_line, current_info=instance_info
                )
            except DswPilotError as exc:
                ui.warn(f"OpenAPI UpdateInstance 调用失败：{exc}")
                ui.info(
                    "提示：部分 DSW 实例在 Running 状态下不允许通过 API 热改公钥或子账号缺少权限，"
                    "建议改用选项 [3] 在 WebTerminal 粘贴一行命令（无需停机）。"
                )
            else:
                ui.ok("UpdateInstance 已受理，正在复测免密 SSH...")
                time.sleep(2)
                retest_ok, retest_msg = test_key_auth(
                    proxyclient_bin=proxyclient_bin,
                    region=profile.region,
                    instance_id=iid,
                    cred_path=cred_path,
                    identity_file=keypair.private_key,
                )
                if retest_ok:
                    ui.ok("验收通过！现在已可免密 SSH 登录。")
                    return True, "added"
                ui.warn(f"暂未生效（{retest_msg}）；部分实例通过 API 更新公钥后需重启生效。")

        elif choice == 2:
            cmd = build_webterminal_paste_command(keypair.public_key_line)
            print(
                "\n  请按以下步骤在远端实例写入公钥：\n"
                "    1. 打开阿里云 PAI-DSW 控制台，找到目标实例并点击「打开」进入 WebIDE\n"
                "    2. 打开终端（Terminal），完整复制并运行下面这一行命令：\n\n"
                f"    {cmd}\n"
            )
            input("  在 WebTerminal 执行完毕后，回到这里按回车键自动验收... ")
            retest_ok, retest_msg = test_key_auth(
                proxyclient_bin=proxyclient_bin,
                region=profile.region,
                instance_id=iid,
                cred_path=cred_path,
                identity_file=keypair.private_key,
            )
            if retest_ok:
                ui.ok("验收通过！现在已可使用所选私钥免密 SSH 登录。")
                return True, "added"
            ui.warn(f"验收暂未通过：{retest_msg}（请确认命令已在目标实例终端执行成功）")

        else:
            return False, "skipped"


def _describe_host_matches(matches: tuple[HostBlockMatch, ...]) -> str:
    parts = []
    for m in matches:
        kind = "托管" if m.managed else "已有手写"
        toks = " ".join(m.tokens)
        parts.append(f"第 L{m.start_line}-L{m.end_line} 行（{kind} `Host {toks}`）")
    return "、".join(parts)


def _configure_ssh_host_interactive(
    *,
    name: str,
    iid: str,
    region: str,
    proxyclient_bin: Path,
    cred_path: Path,
    identity_file: Path,
    default_aliases: tuple[str, ...],
    show_backup_note: bool,
) -> tuple[tuple[str, ...], str]:
    """Interactively configure ~/.ssh/config for one instance with case-insensitive diff preview.

    Returns (effective_aliases, change_state) where change_state is
    'created' | 'updated' | 'replaced' | 'unchanged' | 'kept_existing' | 'skipped'.
    """
    cfg_path = ssh_config_file()
    existing_hits = find_matching_hosts(default_aliases, config_path=cfg_path)
    if existing_hits:
        ui.info(f"在 {cfg_path} 中自动检索到同名配置（忽略大小写）：{_describe_host_matches(tuple(existing_hits))}")

    current_default = " ".join(default_aliases)
    while True:
        raw_alias = ui.prompt_text(
            f"请输入 {name} 的 SSH 主机别名（默认同时配置原名与全小写，空格分隔）",
            default=current_default,
        )
        try:
            aliases = parse_aliases_input(raw_alias, include_lowercase=True)
        except DswPilotError as exc:
            ui.warn(str(exc))
            continue

        block_key = aliases[-1].lower()
        entry = SshHostEntry(
            alias=block_key,
            host_aliases=aliases,
            instance_id=iid,
            region=region,
            proxyclient_bin=proxyclient_bin,
            cred_path=cred_path,
            identity_file=identity_file,
        )
        probe_plan = plan_ssh_host_change(entry, replace_unmanaged=False, config_path=cfg_path)

        if probe_plan.unmanaged_matches:
            replace_plan = plan_ssh_host_change(entry, replace_unmanaged=True, config_path=cfg_path)
            ui.warn(
                f"在 {cfg_path} 检测到非托管同名配置（忽略大小写）："
                f"{_describe_host_matches(probe_plan.unmanaged_matches)}。"
            )
            print("\n  计划修改内容（unified diff）：")
            print(ui.render_unified_diff(replace_plan.diff_lines))
            print()
            action_idx, _ = ui.prompt_choice(
                f"如何处理 {name} 在 {cfg_path} 中的同名配置？",
                [
                    "按上述 diff 替换为 dswpilot 托管配置（自动备份原文件，推荐）",
                    "保留原 ~/.ssh/config 不修改（跳过此实例写入）",
                    "另起不冲突的新别名",
                ],
                default_index=0,
            )
            if action_idx == 0:
                op, backup = apply_ssh_config_plan(replace_plan, config_path=cfg_path)
                ui.ok(f"已按 diff 替换 {cfg_path} 中的 `Host {' '.join(aliases)}`（权限 0600）")
                if backup and show_backup_note:
                    ui.info(f"原配置已自动备份至 {backup}")
                return aliases, op
            if action_idx == 1:
                kept = probe_plan.unmanaged_matches[0].tokens
                ui.info(f"已保留 {cfg_path} 原配置（`Host {' '.join(kept)}`），未做修改。")
                return kept, "kept_existing"
            current_default = f"{aliases[0]}-dsw {aliases[-1]}-dsw" if len(aliases) > 1 else f"{aliases[0]}-dsw"
            continue

        if probe_plan.action == "unchanged":
            ui.ok(
                f"检测到 {cfg_path} 中已有完全一致的 `Host {' '.join(aliases)}` 托管配置，未做任何修改。"
            )
            return aliases, "unchanged"

        if probe_plan.action == "updated":
            ui.info(
                f"检测到 {cfg_path} 中已有托管配置（{_describe_host_matches(probe_plan.managed_matches)}），计划更新如下："
            )
            print()
            print(ui.render_unified_diff(probe_plan.diff_lines))
            print()
            if not ui.prompt_confirm("是否按上述 diff 更新 ~/.ssh/config？", default=True):
                ui.info("已保留原托管配置，未做修改。")
                return probe_plan.managed_matches[0].tokens, "kept_existing"

        op, backup = apply_ssh_config_plan(probe_plan, config_path=cfg_path)
        verb = "新增" if op == "created" else "更新"
        ui.ok(f"已在 {cfg_path} 中{verb} `Host {' '.join(aliases)}`（权限 0600）")
        if backup and show_backup_note:
            ui.info(f"原配置已自动备份至 {backup}")
        return aliases, op


def _print_queue_post_ready_notice(
    name: str,
    *,
    auto_key: bool,
    auto_tend: bool,
    api_key_fallback: bool = False,
    already_running_queue: bool = False,
) -> None:
    prefix = "当前排队任务" if already_running_queue else "排上进入 Running 后的自动行为"
    ui.info(f"{prefix}（{name}）：")
    if auto_key:
        fb_note = "；若无可用旧密钥则允许 OpenAPI 兜底写入" if api_key_fallback else ""
        print(
            "    • 自动检测/发公钥：是（排上后自动校验免密，已存在则不改；缺失时自动通过本机其他可用私钥无损追加"
            f"{fb_note}）"
        )
    else:
        print(
            f"    • 自动检测/发公钥：否（若尚未免密，排上后执行 `dswpilot connect {name}` 一键补写）"
        )
    if auto_tend:
        print(
            "    • 自动检测/开 tend：是（排上后自动检测：已运行则幂等跳过，未安装则自动安装并启动）"
        )
    else:
        print(
            f"    • 自动检测/开 tend：否（排上后可手动执行 `dswpilot tend setup {name}` 开启保活）"
        )


def _prompt_and_spawn_queue_worker(
    *,
    profile: ProfileConfig,
    iid: str,
    uid: str,
    name: str,
    keypair: KeyPairInfo,
    replace_existing: bool = False,
) -> tuple[bool, bool]:
    auto_key = ui.prompt_confirm(
        f"{name} 排上进入 Running 后，是否自动检测并补写当前公钥（已存在则不改；缺失时自动用本机其他可用私钥无损追加）？",
        default=True,
    )
    api_key_fallback = False
    if auto_key:
        other_keys = [
            kp for kp in discover_local_keypairs() if kp.private_key != keypair.private_key
        ]
        if not other_keys:
            api_key_fallback = ui.prompt_confirm(
                "本机暂无其他旧私钥可用于 SSH 追加；若远端无此公钥，是否允许通过 OpenAPI 兜底写入（会覆盖控制台单个公钥）？",
                default=False,
            )

    auto_tend = ui.prompt_confirm(
        f"{name} 排上进入 Running 后，是否自动检测并拉起远端 tend 保活（已运行幂等跳过，未安装自动安装）？",
        default=True,
    )
    on_ready_cmd = (
        build_remote_tend_up_cmd(initial_pulse=True, auto_install=True)
        if auto_tend
        else None
    )
    on_ready_desc = (
        "自动检测并拉起 tend（未安装自动安装，已运行幂等跳过）"
        if auto_tend
        else ""
    )

    if replace_existing:
        cancel_queue_worker(iid)

    pid = spawn_background_worker(
        profile_name=profile.name,
        instance_id=iid,
        owner_uid=uid,
        name=name,
        interval_secs=60,
        max_hours=0.0,
        enable_webhook=False,
        webhook_url=None,
        on_ready=on_ready_cmd,
        on_ready_summary=on_ready_desc,
        ensure_key_path=keypair.private_key if auto_key else None,
        allow_api_key_fallback=api_key_fallback,
    )
    verb = "已更新后台自动排队配置（云端排队未中断）" if replace_existing else "已开启后台自动排队"
    ui.ok(f"{verb}：{name}（pid={pid}）")
    _print_queue_post_ready_notice(
        name,
        auto_key=auto_key,
        auto_tend=auto_tend,
        api_key_fallback=api_key_fallback,
    )
    ui.info(f"查看实时日志：dswpilot q logs {name} -f")
    return auto_key, auto_tend


def _launch_ssh_result(
    result: dict[str, Any],
    profile: ProfileConfig,
    proxyclient_bin: Path,
    cred_path: Path,
    keypair: KeyPairInfo,
) -> None:
    alias = result.get("primary_alias")
    argv = (
        ["ssh", str(alias)]
        if alias
        else build_ssh_argv(
            proxyclient_bin=proxyclient_bin,
            region=profile.region,
            instance_id=str(result["iid"]),
            cred_path=cred_path,
            identity_file=keypair.private_key,
        )
    )
    exec_binary("ssh", argv)


def run_connect_wizard(args: argparse.Namespace) -> int:
    if not ui.is_interactive():
        raise DswPilotError(
            "`dswpilot connect` 为交互式向导；非交互环境请直接使用 `dswpilot ssh <实例名>`。"
        )

    if args.reauth or not config_exists():
        profile = interactive_login(profile_name=args.profile, step_label=True)
    else:
        try:
            profile = load_profile(args.profile)
        except ConfigError as exc:
            if "not found" in str(exc).lower():
                profile = interactive_login(profile_name=args.profile, step_label=True)
            else:
                raise
        else:
            ui.step_heading(1, 5, "阿里云账号检查")
            ui.info(
                f"当前使用配置 {profile.name!r}"
                f"（地域={profile.region}，AK={mask_access_key(profile.access_key_id)}，"
                f"工作空间={profile.workspace_id or '全部'}）"
            )
            if ui.prompt_confirm("是否切换或重新输入阿里云账号？", default=False):
                profile = interactive_login(profile_name=args.profile, step_label=True)

    cred_path = sync_proxyclient_credentials(profile)
    proxyclient_bin = ensure_proxyclient_interactive(profile, step_label=True)

    client = DswApiClient(profile)
    uid = client.get_caller_identity().user_id

    selected_infos: list[dict[str, Any]] = []
    if args.targets:
        seen_ids: set[str] = set()
        for target in args.targets:
            _, info = client.resolve_instance(target, owner_uid=uid, allow_shared=args.all)
            iid = str(info["InstanceId"])
            if iid not in seen_ids:
                seen_ids.add(iid)
                selected_infos.append(info)
    else:
        ui.step_heading(3, 5, "选择目标 PAI-DSW 实例（支持自由多选）")
        rows, _ = client.list_instances(all_visible=args.all, owner_uid=uid)
        if not rows:
            raise FatalApiError(
                "当前工作空间下未找到 DSW 实例。可运行 `dswpilot init` 核对地域/工作空间，或加 `--all` 查看共享实例。"
            )
        labels = [
            f"{ui.pad_right(str(r.get('InstanceName') or '-'), 18)}  "
            f"{ui.pad_right(ui.format_status(str(r.get('Status') or '-')), 12)}  "
            f"{ui.pad_right(describe_instance_spec(r), 28)}  "
            f"{ui.dim(str(r.get('InstanceId') or ''))}"
            for r in rows
        ]
        running_indices = [i for i, r in enumerate(rows) if r.get("Status") == "Running"]
        default_indices = running_indices or [0]
        chosen_indices = ui.prompt_multi_choice(
            "请选择要配置的实例", labels, default_indices=default_indices
        )
        for idx in chosen_indices:
            chosen_id = str(rows[idx]["InstanceId"])
            selected_infos.append(
                client.get_instance_verified(chosen_id, uid, enforce_owner=not args.all)
            )

    multi = len(selected_infos) > 1
    if multi:
        names_preview = "、".join(str(i.get("InstanceName") or i["InstanceId"]) for i in selected_infos)
        ui.info(f"已选择 {len(selected_infos)} 台实例：{names_preview}（将共用所选 SSH 密钥逐台完成配置）")
        if args.alias:
            ui.warn("多选模式下已忽略 `--alias`，将为每台实例分别建议并确认别名。")

    keypair = select_or_create_keypair_interactive(
        profile, explicit_identity=args.identity, step_label=True
    )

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

    add_all_to_ssh_config: bool | None = None
    if multi:
        ui.step_heading(5, 5, "远端公钥配置与写入 ~/.ssh/config")
        add_all_to_ssh_config = ui.prompt_confirm(
            f"是否将这 {len(selected_infos)} 台实例全部检查/配置到 {ssh_config_file()}？",
            default=True,
        )

    results: list[dict[str, Any]] = []
    for pos, info in enumerate(selected_infos, start=1):
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        status = str(info.get("Status") or "")

        if multi:
            ui.heading(f"[{pos}/{len(selected_infos)}] 配置实例：{name}（{status} · {iid}）")

        queued_auto_key: bool | None = None
        queued_auto_tend: bool | None = None
        if status != "Running":
            ui.warn(f"实例 {name}（{iid}）当前状态为 {status}，尚未 Running。")
            existing_q = read_queue_state(iid)
            if existing_q and existing_q.get("alive"):
                queued_auto_key = bool(existing_q.get("ensure_key"))
                queued_auto_tend = bool(existing_q.get("on_ready"))
                ui.info(f"{name} 已在后台自动排队中（{format_queue_cell(existing_q)}）。")
                _print_queue_post_ready_notice(
                    name,
                    auto_key=queued_auto_key,
                    auto_tend=queued_auto_tend,
                    api_key_fallback=bool(existing_q.get("api_key_fallback")),
                    already_running_queue=True,
                )
                if not (queued_auto_key and queued_auto_tend):
                    if ui.prompt_confirm(
                        f"是否立即升级 {name} 的排队任务，开启排上后自动检测/补写公钥与拉起 tend（仅平滑重启本地监听，不中断云端排队）？",
                        default=True,
                    ):
                        queued_auto_key, queued_auto_tend = _prompt_and_spawn_queue_worker(
                            profile=updated_profile,
                            iid=iid,
                            uid=uid,
                            name=name,
                            keypair=keypair,
                            replace_existing=True,
                        )
                else:
                    ui.info(f"查看实时日志：dswpilot q logs {name} -f")
            elif status in STOPPED_STATES:
                action_idx, _ = ui.prompt_choice(
                    f"如何处理未运行的实例 {name}？",
                    [
                        "开启后台持续自动排队，并在排上后自动配公钥 + 开 tend（推荐）",
                        "立即发起单次启动（StartInstance）",
                        "跳过启动，仅继续配置 ~/.ssh/config",
                    ],
                    default_index=0,
                )
                if action_idx == 0:
                    queued_auto_key, queued_auto_tend = _prompt_and_spawn_queue_worker(
                        profile=updated_profile,
                        iid=iid,
                        uid=uid,
                        name=name,
                        keypair=keypair,
                        replace_existing=False,
                    )
                elif action_idx == 1:
                    client.start_instance(iid)
                    ui.ok(f"{name} 的 StartInstance 启动请求已受理。")
                    if ui.prompt_confirm(
                        f"是否开启后台监听，待 {name} 进入 Running 后自动检测/补写公钥并拉起 tend？",
                        default=True,
                    ):
                        queued_auto_key, queued_auto_tend = _prompt_and_spawn_queue_worker(
                            profile=updated_profile,
                            iid=iid,
                            uid=uid,
                            name=name,
                            keypair=keypair,
                            replace_existing=False,
                        )
                    else:
                        ui.info(
                            f"提示：待 {name} 进入 Running 后，运行 `dswpilot connect {name}` 即可补做公钥与 tend 检查。"
                        )
                else:
                    ui.info(
                        f"提示：跳过启动后不会自动发公钥或启动 tend；待 {name} 进入 Running 后可运行 `dswpilot connect {name}`。"
                    )
            else:
                if ui.prompt_confirm(
                    f"{name} 正在云端 {status} 中，是否启动后台监听（排上 Running 后自动检测/补写公钥并拉起 tend，遇排队超时自动续排）？",
                    default=True,
                ):
                    queued_auto_key, queued_auto_tend = _prompt_and_spawn_queue_worker(
                        profile=updated_profile,
                        iid=iid,
                        uid=uid,
                        name=name,
                        keypair=keypair,
                        replace_existing=False,
                    )
                else:
                    ui.info(
                        f"提示：未启动后台监听，不会自动发公钥或启动 tend；待进入 Running 后可运行 `dswpilot connect {name}`。"
                    )

        verified = False
        key_status = "pending"
        if status == "Running":
            verified, key_status = provision_remote_key_interactive(
                client=client,
                profile=updated_profile,
                instance_info=info,
                proxyclient_bin=proxyclient_bin,
                cred_path=cred_path,
                keypair=keypair,
            )
        else:
            ui.info(f"{name} 尚未 Running，已跳过实时免密校验。")
            cmd = build_webterminal_paste_command(keypair.public_key_line)
            print(f"\n  待 {name} 进入 Running 后，如尚未写入公钥，可在 WebTerminal 执行：\n    {cmd}\n")

        if not multi:
            ui.step_heading(5, 5, "检查并写入 ~/.ssh/config（可选）")

        chosen_aliases: tuple[str, ...] = ()
        ssh_cfg_state = "skipped"
        should_add_ssh = (
            add_all_to_ssh_config
            if add_all_to_ssh_config is not None
            else ui.prompt_confirm(
                f"是否检查/配置 {name}（{iid}）到 {ssh_config_file()}？", default=True
            )
        )
        if should_add_ssh:
            if not multi and args.alias:
                default_aliases = parse_aliases_input(args.alias, include_lowercase=True)
            else:
                default_aliases = suggest_aliases(name, iid)

            chosen_aliases, ssh_cfg_state = _configure_ssh_host_interactive(
                name=name,
                iid=iid,
                region=updated_profile.region,
                proxyclient_bin=proxyclient_bin,
                cred_path=cred_path,
                identity_file=keypair.private_key,
                default_aliases=default_aliases,
                show_backup_note=(pos == 1),
            )
            if not multi and chosen_aliases:
                cmds_preview = "  或  ".join(f"ssh {a}" for a in chosen_aliases)
                print(f"\n  以后随时可直接连接：\n    {cmds_preview}\n")

        primary_alias = chosen_aliases[-1] if chosen_aliases else None
        results.append(
            {
                "name": name,
                "iid": iid,
                "status": status,
                "verified": verified,
                "key_status": key_status,
                "aliases": chosen_aliases,
                "primary_alias": primary_alias,
                "ssh_cfg_state": ssh_cfg_state,
                "queued_auto_key": queued_auto_key,
                "queued_auto_tend": queued_auto_tend,
                "info": info,
            }
        )

    # Check & optionally set up `tend` idempotently on verified Running instances.
    verified_running = [r for r in results if r["status"] == "Running" and r["verified"]]
    if verified_running:
        ui.heading("远端 tend 保活检测（防 PAI-DSW 空闲回收）")
        ui.info(f"正在检测 {len(verified_running)} 台已免密实例的 tend 状态...")
        tend_reports = probe_instances_tend_concurrent(
            [r["info"] for r in verified_running],
            region=updated_profile.region,
            proxyclient_bin=proxyclient_bin,
            cred_path=cred_path,
            identity_file=keypair.private_key,
        )
        need_tend: list[tuple[dict[str, Any], bool]] = []
        for r, rep in zip(verified_running, tend_reports, strict=True):
            if rep.running and rep.status is not None:
                st = rep.status
                ver_str = f"，v{st.version}" if st.version else ""
                ui.ok(
                    f"{r['name']}：已检测到远端 tend 正在运行（状态={st.state}，模式={st.mode}{ver_str}），未做任何修改。"
                )
                r["tend_state"] = f"已运行（{st.mode}，未改动）"
            elif rep.installed:
                ui.info(f"{r['name']}：已检测到远端安装了 tend，但守护进程当前未运行。")
                r["tend_state"] = "已安装未运行"
                need_tend.append((r, False))
            else:
                ui.info(f"{r['name']}：远端尚未安装 tend。")
                r["tend_state"] = "未安装"
                need_tend.append((r, True))

        if not need_tend:
            ui.ok("所有已就绪实例的 tend 均已在运行，未做改动。")
        else:
            need_names = "、".join(r["name"] for r, _ in need_tend)
            if ui.prompt_confirm(
                f"是否为尚未开启 tend 的实例（{need_names}）安装/启动 tend 保活？",
                default=False,
            ):
                tend_cmd = build_remote_tend_up_cmd(initial_pulse=True, auto_install=True)
                for r, needs_install in need_tend:
                    verb = "安装并启动" if needs_install else "启动"
                    ui.info(f"正在 {r['name']} 上{verb} tend...")
                    rc_t, out_t, err_t = run_remote_tend_command(
                        instance_id=str(r["iid"]),
                        region=updated_profile.region,
                        proxyclient_bin=proxyclient_bin,
                        cred_path=cred_path,
                        remote_cmd=tend_cmd,
                        identity_file=keypair.private_key,
                        timeout=120,
                    )
                    if rc_t == 0:
                        act = parse_tend_action_output(out_t)
                        ui.ok(f"{r['name']}：{act.describe()}")
                        r["tend_state"] = (
                            "已运行（未改动）"
                            if act.daemon_state == "already_running"
                            else ("新安装并启动" if act.install_state == "installed" else "本次已启动")
                        )
                    else:
                        detail = (err_t or out_t or f"exit {rc_t}").strip().splitlines()[-1]
                        ui.warn(f"{r['name']} 启动 tend 未成功：{detail}")
                        r["tend_state"] = "启动失败"

    if multi:
        ui.heading("配置完成汇总")
        summary_rows = []
        for r in results:
            aliases_t: tuple[str, ...] = r["aliases"]
            if aliases_t:
                conn_cell = ui.cyan(" / ".join(f"ssh {a}" for a in aliases_t))
            else:
                conn_cell = ui.dim("(未写入 ~/.ssh/config)")

            if r["key_status"] == "already_present":
                key_cell = ui.green("远端已有公钥（未改动）")
            elif r["key_status"] == "added":
                key_cell = ui.green("免密已验证（本次写入）")
            elif r["status"] == "Running":
                key_cell = ui.yellow("未验证")
            else:
                q_key = r.get("queued_auto_key")
                q_tend = r.get("queued_auto_tend")
                if q_key is not None or q_tend is not None:
                    q_bits = []
                    if q_key:
                        q_bits.append("排上查/发公钥")
                    if q_tend:
                        q_bits.append("排上开tend")
                    q_desc = "+".join(q_bits) if q_bits else "仅排队"
                    key_cell = ui.cyan(f"排队中（{q_desc}）")
                else:
                    key_cell = ui.dim("待运行")

            tend_cell = str(r.get("tend_state") or "-")
            summary_rows.append(
                [
                    str(r["name"]),
                    ui.format_status(str(r["status"])),
                    conn_cell,
                    key_cell,
                    tend_cell,
                ]
            )
        print(ui.render_table(["实例名", "状态", "连接命令", "公钥 / 排队", "tend 保活"], summary_rows))
        print()

    running_results = [r for r in results if r["status"] == "Running"]
    if running_results and not args.no_ssh:
        if len(running_results) == 1:
            target_r = running_results[0]
            if ui.prompt_confirm(
                f"是否现在直接打开 {target_r['name']} 的 SSH 终端？",
                default=bool(target_r["verified"]),
            ):
                _launch_ssh_result(target_r, updated_profile, proxyclient_bin, cred_path, keypair)
        else:
            if ui.prompt_confirm("是否现在直接打开其中一台 Running 实例的 SSH 终端？", default=False):
                opts = [
                    f"{r['name']}  ({'ssh ' + r['primary_alias'] if r['primary_alias'] else r['iid']})"
                    for r in running_results
                ]
                pick, _ = ui.prompt_choice("选择要立即登录的实例", opts, default_index=0)
                _launch_ssh_result(
                    running_results[pick], updated_profile, proxyclient_bin, cred_path, keypair
                )

    return 0
