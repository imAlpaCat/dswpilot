"""dswpilot 统一命令行入口（默认中文交互与新手引导）。"""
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
    resolve_official_download_url,
)
from dswpilot.queue_engine import (
    cancel_queue_worker,
    format_duration,
    format_queue_cell,
    list_all_queue_states,
    log_path_for,
    read_queue_state,
    run_worker,
    spawn_background_worker,
)
from dswpilot.remote_ops import (
    build_tunnel_ssh_argv,
    check_local_port_available,
    parse_port_specs,
    probe_instances_gpus_concurrent,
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
from dswpilot.tend_ops import (
    VALID_TEND_MODES,
    build_remote_tend_mode_cmd,
    build_remote_tend_stop_cmd,
    build_remote_tend_up_cmd,
    build_tend_tui_ssh_argv,
    probe_instances_tend_concurrent,
    run_remote_tend_command,
    validate_tend_mirror,
    validate_tend_mode,
)

QUEUE_SUBACTIONS = {"start", "ls", "list", "status", "logs", "cancel", "stop", "_worker"}
AK_CONSOLE_URL = "https://ram.console.aliyun.com/manage/ak"


def normalize_argv(argv: list[str]) -> list[str]:
    """支持 `dswpilot q <实例名>` 简写为 `dswpilot q start <实例名>`。"""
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


def parse_cli_argv(raw_argv: list[str]) -> argparse.Namespace:
    """跨 Python 3.10–3.13 稳定解析命令行参数（含 `ssh ... -- <带选项的远端命令>`）。"""
    normalized = normalize_argv(raw_argv)
    passthrough: list[str] = []
    if "--" in normalized:
        sep = normalized.index("--")
        passthrough = normalized[sep + 1 :]
        normalized = normalized[:sep]

    parser = build_parser()
    args = parser.parse_args(normalized)
    if passthrough:
        if args.command == "ssh":
            args.remote_cmd = [*list(args.remote_cmd or []), *passthrough]
        else:
            parser.error(f"未识别的参数: {' '.join(passthrough)}")
    return args


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dswpilot",
        description=(
            "零外部依赖的阿里云 PAI-DSW 自动驾驶 CLI："
            "一站式 SSH 引导与密钥部署、实例启停控制、无人值守后台自动排队抢卡。"
        ),
    )
    parser.add_argument(
        "-V", "--version", action="version", version=f"dswpilot {__version__}"
    )
    parser.add_argument(
        "-p",
        "--profile",
        default=None,
        help="指定账号配置名（默认读取当前生效 profile 或环境变量 DSWPILOT_PROFILE）",
    )
    sub = parser.add_subparsers(dest="command", required=True, metavar="命令")

    # init / login
    p_init = sub.add_parser(
        "init",
        aliases=["login"],
        help="交互式配置阿里云 AccessKey、地域与 PAI 工作空间",
    )
    p_init.add_argument("--region", default=None, help="直接指定地域 ID（如 cn-beijing）")
    p_init.add_argument("--workspace", default=None, help="直接指定 PAI 工作空间 ID（可选）")
    p_init.add_argument("--proxy", default=None, help="可选：调用阿里云 OpenAPI 时使用的 HTTP(S) 代理")

    # connect
    p_conn = sub.add_parser(
        "connect",
        help="一站式引导向导（支持多选实例）：输账号 → 选实例 → 选/建公私钥 → 远端填公钥 → 加入 ~/.ssh/config",
    )
    p_conn.add_argument(
        "targets",
        nargs="*",
        help="可选：直接指定一个或多个实例名 / InstanceId（留空进入自由多选菜单）",
    )
    p_conn.add_argument("--reauth", action="store_true", help="强制重新输入阿里云账号凭据")
    p_conn.add_argument("--all", action="store_true", help="列出工作空间内全部可见实例（含他人创建）")
    p_conn.add_argument("-i", "--identity", default=None, help="指定已有本地 SSH 私钥路径")
    p_conn.add_argument("--alias", default=None, help="指定写入 ~/.ssh/config 的 Host 别名（仅单选时生效）")
    p_conn.add_argument(
        "--no-ssh",
        action="store_true",
        help="完成配置后不立即进入交互式 SSH 终端",
    )

    # ls
    p_ls = sub.add_parser("ls", aliases=["list"], help="列出名下全部 DSW 实例、规格与排队状态")
    p_ls.add_argument("--all", action="store_true", help="显示工作空间内全部可见实例")
    p_ls.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    # status
    p_status = sub.add_parser("status", help="查看单台实例详细状态")
    p_status.add_argument("target", help="实例名或 InstanceId")
    p_status.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    # events
    p_ev = sub.add_parser("events", help="查看实例最近系统事件（排查排队或启动失败原因）")
    p_ev.add_argument("target", help="实例名或 InstanceId")
    p_ev.add_argument("-n", "--limit", type=int, default=20, help="返回最近 N 条事件（默认 20）")

    # start
    p_start = sub.add_parser("start", help="单次启动实例（幂等，运行中/排队中不重复提交）")
    p_start.add_argument("target", help="实例名或 InstanceId")

    # stop
    p_stop = sub.add_parser("stop", help="停止运行中或排队中的实例（默认二次确认）")
    p_stop.add_argument("target", help="实例名或 InstanceId")
    p_stop.add_argument("--yes", action="store_true", help="跳过交互确认直接停止")

    # ssh
    p_ssh = sub.add_parser("ssh", help="无需配置 ~/.ssh/config 直接通过 proxyclient SSH 登录")
    p_ssh.add_argument("target", help="实例名或 InstanceId")
    p_ssh.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    p_ssh.add_argument("--user", default="root", help="远端登录用户名（默认 root）")
    p_ssh.add_argument("--all", action="store_true", help="允许连接工作空间内共享实例")
    p_ssh.add_argument(
        "remote_cmd",
        nargs="*",
        help="可选远端执行命令（若命令含选项，请先写 `--` 再接命令）",
    )

    # gpu
    p_gpu = sub.add_parser("gpu", help="并发查看所有运行中实例的 GPU 型号、显存占用与利用率")
    p_gpu.add_argument("targets", nargs="*", help="可选：只查指定实例（留空默认查全部 Running 实例）")
    p_gpu.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    p_gpu.add_argument("--user", default="root", help="远端用户名（默认 root）")
    p_gpu.add_argument("--all", action="store_true", help="包含工作空间内全部可见 Running 实例")
    p_gpu.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    # tunnel
    p_tun = sub.add_parser(
        "tunnel",
        aliases=["forward"],
        help="一键端口转发（如 TensorBoard / Jupyter：dswpilot tunnel <实例> 6006 18888:8888）",
    )
    p_tun.add_argument("target", help="实例名或 InstanceId")
    p_tun.add_argument(
        "ports",
        nargs="+",
        help="端口规格：PORT 或 LOCAL_PORT:REMOTE_PORT（可一次写多个，如 6006 18888:8888）",
    )
    p_tun.add_argument("--bind", default="127.0.0.1", help="本地监听地址（默认 127.0.0.1）")
    p_tun.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    p_tun.add_argument("--user", default="root", help="远端用户名（默认 root）")
    p_tun.add_argument("--all", action="store_true", help="允许连接工作空间内共享实例")

    # queue / q
    p_q = sub.add_parser(
        "queue",
        aliases=["q"],
        help="无人值守后台持续自动排队直至 Running（简写: dswpilot q <实例名>）",
    )
    qsub = p_q.add_subparsers(dest="qaction", required=True, metavar="操作")

    q_start = qsub.add_parser("start", help="开启后台持续自动排队")
    q_start.add_argument("target", help="实例名或 InstanceId")
    q_start.add_argument("--interval", type=int, default=60, help="轮询间隔秒数（>=15，默认 60）")
    q_start.add_argument("--max-hours", type=float, default=0.0, help="最大排队小时数（0 表示不限）")
    q_start.add_argument("--webhook", action="store_true", help="就绪/失败/超时时发送 Webhook 通知")
    q_start.add_argument(
        "--webhook-url", default=None, help="指定 Webhook 地址（也可设置环境变量 DSWPILOT_WEBHOOK_URL）"
    )
    q_start.add_argument("--on-ready", default=None, help="可选：实例 Running 后通过 SSH 在远端执行的命令")
    q_start.add_argument(
        "--tend",
        action="store_true",
        help="实例 Running 后自动通过 SSH 拉起远端 tend 防空闲回收保活（tend up --initial-pulse）",
    )
    q_start.add_argument(
        "--tend-mode",
        default=None,
        choices=VALID_TEND_MODES,
        help="配合 --tend 使用：指定 tend 保活模式",
    )
    q_start.add_argument(
        "--tend-install",
        action="store_true",
        help="配合 --tend 使用：若远端尚未安装 tend，先自动安装（支持国内镜像回退）再拉起",
    )
    q_start.add_argument(
        "--tend-mirror",
        default=None,
        help="配合 --tend-install 使用：自定义 GitHub 镜像前缀（如 https://gh-proxy.org/）",
    )
    q_start.add_argument("--fg", action="store_true", help="在前台直接运行（不转入后台守护进程）")

    q_ls = qsub.add_parser("ls", aliases=["list", "status"], help="查看后台排队任务状态")
    q_ls.add_argument("target", nargs="?", help="可选：指定实例名或 InstanceId")

    q_logs = qsub.add_parser("logs", help="查看排队日志")
    q_logs.add_argument("target", help="实例名或 InstanceId")
    q_logs.add_argument("-n", "--lines", type=int, default=50, help="查看最后 N 行（默认 50）")
    q_logs.add_argument("-f", "--follow", action="store_true", help="实时跟踪日志输出")

    q_cancel = qsub.add_parser(
        "cancel", aliases=["stop"], help="取消后台自动排队进程（绝不会停止实例本身）"
    )
    q_cancel.add_argument("target", help="实例名或 InstanceId")

    q_worker = qsub.add_parser("_worker", help=argparse.SUPPRESS)
    q_worker.add_argument("--instance-id", required=True)
    q_worker.add_argument("--owner-uid", required=True)
    q_worker.add_argument("--name", required=True)
    q_worker.add_argument("--interval", type=int, default=60)
    q_worker.add_argument("--max-hours", type=float, default=0.0)
    q_worker.add_argument("--webhook", action="store_true")
    q_worker.add_argument("--webhook-url", default=None)
    q_worker.add_argument("--on-ready", default=None)

    # tend (companion integration with imAlpaCat/tend)
    p_tend = sub.add_parser(
        "tend",
        help="联动 tend（imAlpaCat/tend）远端保活与遥测：一键部署、多机巡检、启停、切模式、直达 TUI",
    )
    tsub = p_tend.add_subparsers(dest="taction", required=True, metavar="操作")

    t_status = tsub.add_parser("status", aliases=["ls"], help="并发查看所有 Running 实例的 tend 保活状态")
    t_status.add_argument("targets", nargs="*", help="可选：只查指定实例（留空默认查全部 Running 实例）")
    t_status.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    t_status.add_argument("--user", default="root", help="远端用户名（默认 root）")
    t_status.add_argument("--all", action="store_true", help="包含工作空间内全部可见 Running 实例")
    t_status.add_argument("--json", action="store_true", help="以 JSON 格式输出")

    t_setup = tsub.add_parser(
        "setup",
        aliases=["install"],
        help="一键在远端 Running 实例安装（如未装）并启动 tend 保活（自动镜像回退）",
    )
    t_setup.add_argument("targets", nargs="*", help="可选：指定实例（留空默认对全部 Running 实例执行）")
    t_setup.add_argument("--mode", default=None, choices=VALID_TEND_MODES, help="指定 tend 保活模式")
    t_setup.add_argument(
        "--no-initial-pulse",
        action="store_true",
        help="启动时不触发首次 initial-pulse（默认触发以同步平台空闲计时）",
    )
    t_setup.add_argument("--mirror", default=None, help="可选：自定义 GitHub 镜像前缀（如 https://gh-proxy.org/）")
    t_setup.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    t_setup.add_argument("--user", default="root", help="远端用户名（默认 root）")
    t_setup.add_argument("--all", action="store_true", help="包含工作空间内全部可见 Running 实例")

    t_up = tsub.add_parser("up", aliases=["start"], help="在远端实例启动 tend 后台保活守护进程")
    t_up.add_argument("targets", nargs="*", help="可选：指定实例（留空默认对全部 Running 实例执行）")
    t_up.add_argument("--mode", default=None, choices=VALID_TEND_MODES, help="指定 tend 保活模式")
    t_up.add_argument("--initial-pulse", action="store_true", help="启动时立即执行一次保活脉冲")
    t_up.add_argument("--install", action="store_true", help="若远端未安装 tend，自动安装后再启动")
    t_up.add_argument("--mirror", default=None, help="配合 --install 使用的 GitHub 镜像前缀")
    t_up.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    t_up.add_argument("--user", default="root", help="远端用户名（默认 root）")
    t_up.add_argument("--all", action="store_true", help="包含工作空间内全部可见 Running 实例")

    t_stop = tsub.add_parser("stop", aliases=["down"], help="停止远端实例上的 tend 保活守护进程")
    t_stop.add_argument("targets", nargs="*", help="可选：指定实例（留空默认对全部 Running 实例执行）")
    t_stop.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    t_stop.add_argument("--user", default="root", help="远端用户名（默认 root）")
    t_stop.add_argument("--all", action="store_true", help="包含工作空间内全部可见 Running 实例")

    t_mode = tsub.add_parser("mode", help="在线切换远端实例的 tend 保活模式")
    t_mode.add_argument("target", help="实例名或 InstanceId")
    t_mode.add_argument("mode", choices=VALID_TEND_MODES, help="目标模式：minimal_cpu | gpu_pulse | notify_only")
    t_mode.add_argument("--temporary", action="store_true", help="仅内存中临时生效，不写入 config.toml")
    t_mode.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    t_mode.add_argument("--user", default="root", help="远端用户名（默认 root）")
    t_mode.add_argument("--all", action="store_true", help="允许操作工作空间内共享实例")

    t_tui = tsub.add_parser("tui", help="分配 PTY 直接打开远端实例的 tend 实时曲线 TUI（按 q 退出后台继续保活）")
    t_tui.add_argument("target", help="实例名或 InstanceId")
    t_tui.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    t_tui.add_argument("--user", default="root", help="远端用户名（默认 root）")
    t_tui.add_argument("--all", action="store_true", help="允许操作工作空间内共享实例")

    # ssh-config
    p_sc = sub.add_parser("ssh-config", help="管理 ~/.ssh/config 中由 dswpilot 托管的条目")
    scsub = p_sc.add_subparsers(dest="scaction", required=True, metavar="操作")
    scsub.add_parser("list", aliases=["ls"], help="查看所有托管 Host 列表")

    sc_add = scsub.add_parser("add", help="添加或更新指定实例的 Host 条目")
    sc_add.add_argument("target", help="实例名或 InstanceId")
    sc_add.add_argument("--alias", default=None, help="自定义 SSH 别名")
    sc_add.add_argument("-i", "--identity", default=None, help="指定 SSH 私钥路径")
    sc_add.add_argument("--user", default="root", help="SSH 用户名（默认 root）")
    sc_add.add_argument("--all", action="store_true", help="允许添加工作空间内共享实例")

    sc_rm = scsub.add_parser("remove", aliases=["rm"], help="移除指定托管 Host（不碰手写配置）")
    sc_rm.add_argument("alias", help="要移除的托管别名")

    # proxyclient
    p_pc = sub.add_parser("proxyclient", help="检测或安装阿里云 PAI-DSW 官方 proxyclient")
    pcsub = p_pc.add_subparsers(dest="pcaction", required=True, metavar="操作")
    pcsub.add_parser("status", help="查看当前检测到的 proxyclient 路径与版本")
    pc_inst = pcsub.add_parser(
        "install", help="自动下载官方 proxyclient（或指定本地文件路径 / HTTPS 链接）"
    )
    pc_inst.add_argument(
        "source",
        nargs="?",
        default=None,
        help="可选：本地二进制文件路径或 HTTPS 下载直链（留空则自动匹配当前平台官方链接）",
    )
    pc_inst.add_argument("--yes", action="store_true", help="跳过确认直接下载官方二进制")

    # profiles
    sub.add_parser("profiles", help="列出全部已保存的账号配置")

    # doctor
    sub.add_parser("doctor", help="环境体检：检查 Python、SSH、proxyclient、凭据权限与网络连通")

    return parser


def _print_accesskey_guide() -> None:
    print(
        "\n  如何获取阿里云 AccessKey（AK / SK）：\n"
        f"    1. 打开阿里云控制台：{AK_CONSOLE_URL}\n"
        "       （或登录阿里云后点击右上角头像 →「AccessKey 管理」）\n"
        "    2. 建议使用 RAM 子账号的 AK/SK；若使用子账号，需主账号授予\n"
        "       paidsw:GetToken、paidsw:ListInstances 等权限（最小策略见 README）。\n"
        "    3. AccessKey Secret 仅在创建时显示一次；下面输入时终端会自动隐藏不回显。\n"
    )


def _interactive_login(
    *,
    profile_name: str | None = None,
    region_arg: str | None = None,
    workspace_arg: str | None = None,
    proxy_arg: str | None = None,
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

    ui.heading(f"第一步：配置阿里云账号（配置名: {name}）")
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


def _download_with_progress(source: str, *, proxy: str) -> tuple[Path, str]:
    on_progress, finish = ui.make_download_progress_callback()
    try:
        return install_proxyclient(source, proxy=proxy, on_progress=on_progress)
    finally:
        finish()


def _ensure_proxyclient_interactive(profile: ProfileConfig, *, step_label: bool = False) -> Path:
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
                dst, ver = _download_with_progress(official_url, proxy=profile.effective_proxy())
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
            dst, ver = _download_with_progress(source, proxy=profile.effective_proxy())
            ui.ok(f"已安装 proxyclient 至 {dst}（{ver}）")
            return dst
        except DswPilotError as exc:
            ui.warn(str(exc))
            if not ui.prompt_confirm("是否重新输入其他路径或链接？", default=True):
                raise


def _select_or_create_keypair_interactive(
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

    ui.heading(f"远端公钥校验与写入（{name}）")
    ui.info("正在测试所选私钥是否已能免密 SSH 登录远端实例...")
    auth_ok, auth_msg = test_key_auth(
        proxyclient_bin=proxyclient_bin,
        region=profile.region,
        instance_id=iid,
        cred_path=cred_path,
        identity_file=keypair.private_key,
    )
    if auth_ok:
        ui.ok("所选私钥已可直接免密 SSH 登录远端实例！")
        return True

    ui.warn(f"远端实例尚未接受该公钥（{auth_msg}）。")
    if not ui.prompt_confirm("是否现在把这把公钥写入远端实例？", default=True):
        return False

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
        choice, _ = ui.prompt_choice("请选择远端写入公钥的方式", methods, default_index=2 if not other_keys else 0)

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
                ui.ok("远端 ~/.ssh/authorized_keys 已更新，正在复测新私钥免密登录...")
                retest_ok, retest_msg = test_key_auth(
                    proxyclient_bin=proxyclient_bin,
                    region=profile.region,
                    instance_id=iid,
                    cred_path=cred_path,
                    identity_file=keypair.private_key,
                )
                if retest_ok:
                    ui.ok("验收通过！现在已可使用所选私钥免密 SSH 登录。")
                    return True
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
                    return True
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
                return True
            ui.warn(f"验收暂未通过：{retest_msg}（请确认命令已在目标实例终端执行成功）")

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
            "`dswpilot connect` 为交互式向导；非交互环境请直接使用 `dswpilot ssh <实例名>`。"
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
            ui.step_heading(1, 5, "阿里云账号检查")
            ui.info(
                f"当前使用配置 {profile.name!r}"
                f"（地域={profile.region}，AK={mask_access_key(profile.access_key_id)}，"
                f"工作空间={profile.workspace_id or '全部'}）"
            )
            if ui.prompt_confirm("是否切换或重新输入阿里云账号？", default=False):
                profile = _interactive_login(profile_name=args.profile)

    cred_path = sync_proxyclient_credentials(profile)
    proxyclient_bin = _ensure_proxyclient_interactive(profile, step_label=True)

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
            f"{ui.pad_right(describe_instance_spec(r), 18)}  "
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

    # Select or generate the SSH keypair once and reuse across all selected instances.
    keypair = _select_or_create_keypair_interactive(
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

    # Batch-offer SSH config integration smoothly; for single instance ask directly as before.
    add_all_to_ssh_config: bool | None = None
    if multi:
        ui.step_heading(5, 5, "远端公钥配置与写入 ~/.ssh/config")
        add_all_to_ssh_config = ui.prompt_confirm(
            f"是否将这 {len(selected_infos)} 台实例全部添加到 {ssh_config_file()}？",
            default=True,
        )

    results: list[dict[str, Any]] = []
    for pos, info in enumerate(selected_infos, start=1):
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        status = str(info.get("Status") or "")

        if multi:
            ui.heading(f"[{pos}/{len(selected_infos)}] 配置实例：{name}（{status} · {iid}）")

        if status != "Running":
            ui.warn(f"实例 {name}（{iid}）当前状态为 {status}，尚未 Running。")
            if status in STOPPED_STATES:
                action_idx, _ = ui.prompt_choice(
                    f"如何处理未运行的实例 {name}？",
                    [
                        "开启后台持续自动排队，直到 Running（GPU 紧张时推荐）",
                        "立即发起单次启动（StartInstance）",
                        "跳过启动，仅继续配置 ~/.ssh/config",
                    ],
                    default_index=0,
                )
                if action_idx == 0:
                    existing_q = read_queue_state(iid)
                    if existing_q and existing_q.get("alive"):
                        ui.info(f"{name} 已在后台自动排队中（{format_queue_cell(existing_q)}）。")
                    else:
                        pid = spawn_background_worker(
                            profile_name=updated_profile.name,
                            instance_id=iid,
                            owner_uid=uid,
                            name=name,
                            interval_secs=60,
                            max_hours=0.0,
                            enable_webhook=False,
                            webhook_url=None,
                            on_ready=None,
                        )
                        ui.ok(f"已开启后台自动排队：{name}（pid={pid}）")
                    ui.info(f"查看实时日志：dswpilot q logs {name} -f")
                elif action_idx == 1:
                    client.start_instance(iid)
                    ui.ok(f"{name} 的 StartInstance 启动请求已受理。")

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
            ui.info(f"{name} 尚未 Running，已跳过实时免密校验。")
            cmd = build_webterminal_paste_command(keypair.public_key_line)
            print(f"\n  待 {name} 进入 Running 后，如尚未写入公钥，可在 WebTerminal 执行：\n    {cmd}\n")

        if not multi:
            ui.step_heading(5, 5, "写入 ~/.ssh/config（可选）")
        chosen_alias: str | None = None
        should_add_ssh = (
            add_all_to_ssh_config
            if add_all_to_ssh_config is not None
            else ui.prompt_confirm(
                f"是否将 {name}（{iid}）添加到 {ssh_config_file()}？", default=True
            )
        )
        if should_add_ssh:
            default_alias = (args.alias if not multi and args.alias else None) or suggest_alias(
                name, iid
            )
            while True:
                raw_alias = ui.prompt_text(
                    f"请输入 {name} 的 SSH 别名（建议全小写）", default=default_alias
                )
                try:
                    candidate = validate_alias(raw_alias)
                except DswPilotError as exc:
                    ui.warn(str(exc))
                    continue
                if has_unmanaged_host(candidate):
                    ui.warn(
                        f"{ssh_config_file()} 中已存在非托管的 `Host {candidate}`。"
                        "OpenSSH 按首次匹配生效，末尾追加同名别名会被前面的配置遮蔽。"
                    )
                    if not ui.prompt_confirm(
                        f"仍要使用别名 {candidate!r} 吗？（选 n 可另起别名）",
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
            verb = "新增" if action == "created" else "更新"
            ui.ok(f"已在 {ssh_config_file()} 中{verb} `Host {chosen_alias}`（权限 0600）")
            if backup and pos == 1:
                ui.info(f"原配置已自动备份至 {backup}")
            if not multi:
                print(f"\n  以后随时可直接连接：\n    ssh {chosen_alias}\n")

        results.append(
            {
                "name": name,
                "iid": iid,
                "status": status,
                "verified": verified,
                "alias": chosen_alias,
            }
        )

    if multi:
        ui.heading("配置完成汇总")
        summary_rows = [
            [
                str(r["name"]),
                ui.format_status(str(r["status"])),
                ui.cyan(f"ssh {r['alias']}") if r["alias"] else ui.dim("(未写入 ~/.ssh/config)"),
                ui.green("免密已验证")
                if r["verified"]
                else (ui.yellow("未验证") if r["status"] == "Running" else ui.dim("待运行")),
            ]
            for r in results
        ]
        print(ui.render_table(["实例名", "状态", "连接命令", "免密状态"], summary_rows))
        print()

    verified_running = [r for r in results if r["status"] == "Running" and r["verified"]]
    if verified_running and ui.prompt_confirm(
        "是否为已就绪的实例安装/开启 tend（防 PAI-DSW 空闲回收保活）？",
        default=False,
    ):
        tend_cmd = build_remote_tend_up_cmd(initial_pulse=True, auto_install=True)
        for r in verified_running:
            ui.info(f"正在 {r['name']} 上检查并拉起 tend...")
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
                last_line = (out_t or "tend running").strip().splitlines()[-1]
                ui.ok(f"{r['name']}：{last_line}")
            else:
                detail = (err_t or out_t or f"exit {rc_t}").strip().splitlines()[-1]
                ui.warn(f"{r['name']} 启动 tend 未成功：{detail}")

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
                    f"{r['name']}  ({'ssh ' + r['alias'] if r['alias'] else r['iid']})"
                    for r in running_results
                ]
                pick, _ = ui.prompt_choice("选择要立即登录的实例", opts, default_index=0)
                _launch_ssh_result(
                    running_results[pick], updated_profile, proxyclient_bin, cred_path, keypair
                )

    return 0


def _launch_ssh_result(
    result: dict[str, Any],
    profile: ProfileConfig,
    proxyclient_bin: Path,
    cred_path: Path,
    keypair: KeyPairInfo,
) -> None:
    alias = result.get("alias")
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
    _exec_binary("ssh", argv)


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

    scope = "全部可见" if args.all else "本人创建"
    ws_label = profile.workspace_id or "全部工作空间"
    print(f"{profile.region} · 工作空间={ws_label} · {scope} · 共 {total} 台\n")
    if not rows:
        print("  （无实例）")
        return 0
    table_rows = [
        [
            str(r.get("InstanceName") or "-"),
            ui.format_status(str(r.get("Status") or "-")),
            describe_instance_spec(r),
            str(r.get("InstanceId") or "-"),
            format_queue_cell(qstates.get(str(r.get("InstanceId") or ""))),
        ]
        for r in rows
    ]
    print(ui.render_table(["实例名", "状态", "规格", "INSTANCE_ID", "后台排队"], table_rows))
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

    print(f"{ui.bold(name)}  {ui.format_status(status)}  {ui.dim(f'({iid})')}")
    print(f"  规格      {describe_instance_spec(info)}")
    print(f"  地域      {profile.region}  工作空间={info.get('WorkspaceId')}")
    if info.get("ReasonCode") or info.get("ReasonMessage"):
        print(f"  原因      {info.get('ReasonCode') or ''} {info.get('ReasonMessage') or ''}".strip())
    if qstate:
        print(f"  后台排队  {format_queue_cell(qstate)}")
        if qstate.get("note"):
            print(f"  最近记录  {qstate['note']}")
    return 0


def cmd_events(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(args.target)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    events = client.get_instance_events(iid, max_events=max(1, args.limit))
    print(f"{name}（{iid}）— 最近 {len(events)} 条系统事件：")
    if not events:
        print("  （暂无事件）")
        return 0
    for ev in events:
        print(f"  - {ev}")
    return 0


def _exec_binary(binary: str, argv: list[str]) -> None:
    try:
        os.execvp(binary, argv)
    except FileNotFoundError as exc:
        raise DswPilotError(f"PATH 中未找到必需命令：{binary}") from exc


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
            raise FatalApiError(f"{name} 正在处理另一条启停请求。") from exc

        info = client.get_instance_verified(iid, uid)
        state = str(info["Status"])
        print(f"{name}  {state}")
        if state in STARTING_STATES | {"Running"}:
            ui.info("实例已在启动/排队或运行中，未重复提交。")
            return 0
        if state not in STOPPED_STATES:
            raise FatalApiError(f"当前状态 {state!r} 不适合启动。")

        client.start_instance(iid)
        ui.ok("StartInstance 请求已受理。")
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
            f"{name} 当前存在后台自动排队任务（{format_queue_cell(qstate)}）。"
            "若不先取消排队，守护进程会在下一轮自动重新提交启动。"
        )
        if args.yes or (
            ui.is_interactive()
            and ui.prompt_confirm("是否先取消后台自动排队再停止实例？", default=True)
        ):
            cancel_queue_worker(iid)
            ui.ok("已取消后台自动排队任务。")
        else:
            raise FatalApiError(f"请先执行 `dswpilot q cancel {name}`，再停止实例。")

    with _instance_lock(iid) as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise FatalApiError(f"{name} 正在处理另一条启停请求。") from exc

        info = client.get_instance_verified(iid, uid)
        state = str(info["Status"])
        print(f"{name}  {state}")
        if state in {"Stopped", "Stopping"}:
            return 0
        if state not in STOPPABLE_STATES:
            raise FatalApiError(f"当前状态 {state!r} 不适合停止。")

        if not args.yes:
            if not ui.is_interactive():
                raise FatalApiError("停止操作需要在交互终端确认（或显式传入 --yes）。")
            ui.warn("停止实例会中断正在运行的任务，临时盘数据可能丢失。")
            typed = input(f"请输入实例名 {name!r} 确认停止，直接回车取消: ").strip()
            if typed != name:
                print("已取消。")
                return 0
            if str(client.get_instance_verified(iid, uid)["Status"]) != state:
                raise FatalApiError("确认期间实例状态发生变化，已中止操作。")

        client.stop_instance(iid)
        ui.ok("StopInstance 请求已受理。")
        after = str(client.get_instance_verified(iid, uid)["Status"])
        print(f"{name}  {after}")
    return 0


def _resolve_identity_for_ops(profile: ProfileConfig, explicit: str | None) -> Path | None:
    if explicit:
        return Path(explicit).expanduser()
    if profile.default_identity_file:
        cand = Path(profile.default_identity_file).expanduser()
        if cand.is_file():
            return cand
    return None


def cmd_gpu(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        raise FatalApiError(
            "未找到 proxyclient，请先运行 `dswpilot proxyclient install` 自动安装。"
        )
    cred_path = sync_proxyclient_credentials(profile)
    client = DswApiClient(profile)
    uid = client.get_caller_identity().user_id

    targets: list[dict[str, Any]] = []
    if args.targets:
        for t in args.targets:
            _, info = client.resolve_instance(t, owner_uid=uid, allow_shared=args.all)
            if info.get("Status") != "Running":
                ui.warn(f"跳过非 Running 实例：{info.get('InstanceName')}（{info.get('Status')}）")
                continue
            targets.append(info)
    else:
        rows, _ = client.list_instances(all_visible=args.all, owner_uid=uid)
        targets = [r for r in rows if r.get("Status") == "Running"]

    if not targets:
        if args.json:
            print(json.dumps({"nodes": [], "total_gpus": 0, "idle_gpus": 0}, ensure_ascii=False, indent=2))
            return 0
        print("当前没有处于 Running 状态的实例。")
        return 0

    key_path = _resolve_identity_for_ops(profile, args.identity)
    if not args.json:
        ui.info(f"正在并发探测 {len(targets)} 台 Running 实例的 GPU 状态...")

    reports = probe_instances_gpus_concurrent(
        targets,
        region=profile.region,
        proxyclient_bin=pc,
        cred_path=cred_path,
        identity_file=key_path,
        user=args.user,
    )

    total_gpus = sum(len(r.gpus) for r in reports)
    idle_gpus = sum(1 for r in reports for g in r.gpus if g.is_idle)

    if args.json:
        print(
            json.dumps(
                {
                    "region": profile.region,
                    "workspace": profile.workspace_id,
                    "total_nodes": len(reports),
                    "total_gpus": total_gpus,
                    "idle_gpus": idle_gpus,
                    "nodes": [r.to_dict() for r in reports],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    table_rows: list[list[str]] = []
    for rep in reports:
        if rep.error:
            table_rows.append([rep.instance_name, "-", "-", "-", "-", ui.yellow(rep.error)])
            continue
        for g in rep.gpus:
            if g.mem_used_mib is not None and g.mem_total_mib:
                pct = int(round(g.mem_used_mib * 100 / g.mem_total_mib))
                mem_str = f"{g.mem_used_mib} / {g.mem_total_mib} MiB ({pct}%)"
            else:
                mem_str = "-"
            util_str = f"{g.util_pct}%" if g.util_pct is not None else "-"
            if g.is_idle:
                badge = ui.green("空闲")
            elif g.mem_total_mib and g.mem_used_mib and g.mem_used_mib / g.mem_total_mib >= 0.85:
                badge = ui.red("高占用")
            else:
                badge = ui.yellow("使用中")
            table_rows.append(
                [rep.instance_name, f"GPU {g.index}", g.name, mem_str, util_str, badge]
            )

    print()
    print(ui.render_table(["实例名", "卡号", "型号", "显存占用", "利用率", "状态"], table_rows))
    print(
        f"\n  汇总：{len(reports)} 台 Running 实例 · 共 {total_gpus} 张 GPU · "
        f"{ui.green(f'{idle_gpus} 张空闲') if idle_gpus else ui.yellow('0 张空闲')}"
    )
    return 0


def cmd_tunnel(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        raise FatalApiError(
            "未找到 proxyclient，请先运行 `dswpilot proxyclient install` 自动安装。"
        )
    forwards = parse_port_specs(args.ports)
    for pf in forwards:
        if not check_local_port_available(args.bind, pf.local_port):
            raise FatalApiError(
                f"本地端口 {args.bind}:{pf.local_port} 已被占用。"
                f"可改用其他本地端口映射，例如：{pf.local_port + 1000}:{pf.remote_port}"
            )

    cred_path = sync_proxyclient_credentials(profile)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(args.target, allow_shared=args.all)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")
    if status != "Running":
        raise FatalApiError(f"{name}（{iid}）当前状态为 {status}，需等待 Running 后才能建立端口转发。")

    key_path = _resolve_identity_for_ops(profile, args.identity)
    argv = build_tunnel_ssh_argv(
        proxyclient_bin=pc,
        region=profile.region,
        instance_id=iid,
        cred_path=cred_path,
        forwards=forwards,
        bind_addr=args.bind,
        identity_file=key_path,
        user=args.user,
    )

    ui.heading(f"建立端口转发（{name} · {iid}）")
    for pf in forwards:
        print(
            f"  {ui.green('●')} {ui.cyan(f'http://{args.bind}:{pf.local_port}')}"
            f"  <──  {name}:127.0.0.1:{pf.remote_port}"
        )
    ui.info("隧道运行中，按 Ctrl+C 停止转发。")
    _exec_binary("ssh", argv)
    return 0


def cmd_ssh(args: argparse.Namespace) -> int:
    profile = load_profile(args.profile)
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        raise FatalApiError(
            "未找到 proxyclient 可执行文件。请先运行 `dswpilot connect` 或 `dswpilot proxyclient install <本地路径或HTTPS链接>`。"
        )
    cred_path = sync_proxyclient_credentials(profile)
    client = DswApiClient(profile)
    _, info = client.resolve_instance(args.target, allow_shared=args.all)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")
    if status != "Running":
        raise FatalApiError(f"{name}（{iid}）当前状态为 {status}，需等待 Running 后才能 SSH 登录。")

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


def _compose_queue_on_ready(args: argparse.Namespace) -> str | None:
    parts: list[str] = []
    if args.tend or args.tend_mode or args.tend_install or args.tend_mirror:
        if args.tend_mode:
            validate_tend_mode(args.tend_mode)
        if args.tend_mirror:
            validate_tend_mirror(args.tend_mirror)
        parts.append(
            build_remote_tend_up_cmd(
                mode=args.tend_mode,
                initial_pulse=True,
                auto_install=bool(args.tend_install),
                mirror=args.tend_mirror,
            )
        )
    if args.on_ready:
        parts.append(str(args.on_ready))
    if not parts:
        return None
    return " && ".join(f"({p})" for p in parts) if len(parts) > 1 else parts[0]


def _resolve_running_targets(
    client: DswApiClient,
    uid: str,
    target_names: list[str],
    *,
    allow_shared: bool,
) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = []
    if target_names:
        for t in target_names:
            _, info = client.resolve_instance(t, owner_uid=uid, allow_shared=allow_shared)
            if info.get("Status") != "Running":
                ui.warn(f"跳过非 Running 实例：{info.get('InstanceName')}（{info.get('Status')}）")
                continue
            targets.append(info)
    else:
        rows, _ = client.list_instances(all_visible=allow_shared, owner_uid=uid)
        targets = [r for r in rows if r.get("Status") == "Running"]
    return targets


def _format_tend_risk(risk: str) -> str:
    upper = risk.upper()
    if upper == "SAFE":
        return ui.green(upper)
    if upper == "WATCH":
        return ui.yellow(upper)
    if upper in ("AT_RISK", "CRITICAL"):
        return ui.red(upper)
    return upper


def cmd_tend(args: argparse.Namespace) -> int:
    action = args.taction
    profile = load_profile(args.profile)
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        raise FatalApiError(
            "未找到 proxyclient，请先运行 `dswpilot proxyclient install` 自动安装。"
        )
    cred_path = sync_proxyclient_credentials(profile)
    client = DswApiClient(profile)
    uid = client.get_caller_identity().user_id
    key_path = _resolve_identity_for_ops(profile, args.identity)

    if action in ("status", "ls"):
        targets = _resolve_running_targets(
            client, uid, list(args.targets or []), allow_shared=args.all
        )
        if not targets:
            if args.json:
                print(json.dumps({"nodes": [], "running_tend": 0}, ensure_ascii=False, indent=2))
                return 0
            print("当前没有处于 Running 状态的实例。")
            return 0
        if not args.json:
            ui.info(f"正在并发巡检 {len(targets)} 台 Running 实例的 tend 保活状态...")
        reports = probe_instances_tend_concurrent(
            targets,
            region=profile.region,
            proxyclient_bin=pc,
            cred_path=cred_path,
            identity_file=key_path,
            user=args.user,
        )
        running_cnt = sum(1 for r in reports if r.running)
        if args.json:
            print(
                json.dumps(
                    {
                        "region": profile.region,
                        "workspace": profile.workspace_id,
                        "total_nodes": len(reports),
                        "running_tend": running_cnt,
                        "nodes": [r.to_dict() for r in reports],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 0

        table_rows: list[list[str]] = []
        for rep in reports:
            if rep.status is None:
                badge = ui.dim("未安装") if not rep.installed else ui.yellow("未运行")
                table_rows.append([rep.instance_name, badge, "-", "-", "-", rep.error])
                continue
            st = rep.status
            idle_desc = f"{format_duration(st.elapsed_secs)} / 剩 {format_duration(st.remaining_secs)}"
            table_rows.append(
                [
                    rep.instance_name,
                    ui.green(st.state) if st.state in ("ACTIVE", "KEEPING_WARM") else ui.yellow(st.state),
                    _format_tend_risk(st.risk_level),
                    st.mode,
                    idle_desc,
                    f"今日 {st.pulses_today} 次（v{st.version}）",
                ]
            )
        print()
        print(ui.render_table(["实例名", "状态", "风险", "模式", "空闲 / 剩余窗口", "脉冲 / 备注"], table_rows))
        print(f"\n  汇总：{len(reports)} 台 Running 实例 · {running_cnt} 台 tend 正在保活")
        return 0

    if action in ("setup", "install", "up", "start"):
        is_setup = action in ("setup", "install")
        auto_install = is_setup or bool(getattr(args, "install", False))
        initial_pulse = (not bool(getattr(args, "no_initial_pulse", False))) if is_setup else bool(getattr(args, "initial_pulse", False))
        mirror = getattr(args, "mirror", None)
        if mirror:
            validate_tend_mirror(mirror)
        targets = _resolve_running_targets(
            client, uid, list(args.targets or []), allow_shared=args.all
        )
        if not targets:
            print("当前没有处于 Running 状态的实例。")
            return 0
        remote_cmd = build_remote_tend_up_cmd(
            mode=args.mode,
            initial_pulse=initial_pulse,
            auto_install=auto_install,
            mirror=mirror,
        )
        failures = 0
        for info in targets:
            iid = str(info["InstanceId"])
            name = str(info.get("InstanceName") or iid)
            ui.info(f"正在 {name} 上{'安装并启动' if auto_install else '启动'} tend...")
            rc, out, err = run_remote_tend_command(
                instance_id=iid,
                region=profile.region,
                proxyclient_bin=pc,
                cred_path=cred_path,
                remote_cmd=remote_cmd,
                identity_file=key_path,
                user=args.user,
                timeout=120 if auto_install else 30,
            )
            if rc == 0:
                summary = (out or "tend started").strip().splitlines()[-1]
                ui.ok(f"{name}：{summary}")
            elif rc == 127:
                failures += 1
                ui.warn(f"{name} 未安装 tend（请运行 `dswpilot tend setup {name}` 或加 `--install`）。")
            else:
                failures += 1
                detail = (err or out or f"exit {rc}").strip().splitlines()[-1]
                ui.warn(f"{name} 失败：{detail}")
        return 1 if failures else 0

    if action in ("stop", "down"):
        targets = _resolve_running_targets(
            client, uid, list(args.targets or []), allow_shared=args.all
        )
        if not targets:
            print("当前没有处于 Running 状态的实例。")
            return 0
        cmd = build_remote_tend_stop_cmd()
        failures = 0
        for info in targets:
            iid = str(info["InstanceId"])
            name = str(info.get("InstanceName") or iid)
            rc, out, err = run_remote_tend_command(
                instance_id=iid,
                region=profile.region,
                proxyclient_bin=pc,
                cred_path=cred_path,
                remote_cmd=cmd,
                identity_file=key_path,
                user=args.user,
                timeout=25,
            )
            if rc == 0:
                ui.ok(f"{name}：已停止 tend 守护进程")
            elif rc == 127:
                ui.info(f"{name} 未安装 tend，跳过。")
            else:
                failures += 1
                detail = (err or out or f"exit {rc}").strip().splitlines()[-1]
                ui.warn(f"{name} 停止失败：{detail}")
        return 1 if failures else 0

    if action == "mode":
        _, info = client.resolve_instance(args.target, owner_uid=uid, allow_shared=args.all)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        if info.get("Status") != "Running":
            raise FatalApiError(f"{name} 当前状态为 {info.get('Status')}，无法切换 tend 模式。")
        cmd = build_remote_tend_mode_cmd(args.mode, temporary=args.temporary)
        rc, out, err = run_remote_tend_command(
            instance_id=iid,
            region=profile.region,
            proxyclient_bin=pc,
            cred_path=cred_path,
            remote_cmd=cmd,
            identity_file=key_path,
            user=args.user,
            timeout=25,
        )
        if rc == 0:
            summary = (out or f"mode -> {args.mode}").strip().splitlines()[-1]
            ui.ok(f"{name}：{summary}")
            return 0
        if rc == 127:
            raise FatalApiError(f"{name} 未安装 tend，请先运行 `dswpilot tend setup {name}`。")
        detail = (err or out or f"exit {rc}").strip().splitlines()[-1]
        raise FatalApiError(f"{name} 切换模式失败：{detail}")

    if action == "tui":
        _, info = client.resolve_instance(args.target, owner_uid=uid, allow_shared=args.all)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        if info.get("Status") != "Running":
            raise FatalApiError(f"{name} 当前状态为 {info.get('Status')}，无法打开 tend TUI。")
        argv = build_tend_tui_ssh_argv(
            proxyclient_bin=pc,
            region=profile.region,
            instance_id=iid,
            cred_path=cred_path,
            identity_file=key_path,
            user=args.user,
        )
        _exec_binary("ssh", argv)
        return 0

    raise FatalApiError(f"未知的 tend 操作：{action}")


def cmd_queue(args: argparse.Namespace) -> int:
    action = args.qaction
    if action == "start":
        if args.interval < 15:
            raise FatalApiError("--interval 至少为 15 秒，避免高频请求阿里云 API。")
        profile = load_profile(args.profile)
        client = DswApiClient(profile)
        uid, info = client.resolve_instance(args.target)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        status = str(info.get("Status") or "")

        if status == "Running":
            ui.ok(f"{name}（{iid}）已在运行（Running），无需排队。")
            return 0
        existing = read_queue_state(iid)
        if existing and existing.get("alive"):
            ui.info(f"{name}（{iid}）已在后台排队中（{format_queue_cell(existing)}）。")
            ui.info(f"查看实时日志：dswpilot q logs {name} -f")
            return 0

        effective_on_ready = _compose_queue_on_ready(args)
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
                on_ready=effective_on_ready,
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
            on_ready=effective_on_ready,
        )
        tend_note = " · 就绪后自动拉起 tend" if (args.tend or args.tend_mode or args.tend_install) else ""
        ui.ok(f"已开启后台自动排队：{name}（{iid}，pid={pid}，当前状态={status}{tend_note}）")
        ui.info(f"查看状态：dswpilot q ls {name}")
        ui.info(f"实时日志：dswpilot q logs {name} -f")
        ui.info(f"取消排队：dswpilot q cancel {name}")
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
                print(f"{name}（{iid}）：暂无排队任务记录（实例实时状态：{info['Status']}）。")
                return 0
            print(f"{name}（{iid}）· 实例实时状态: {info['Status']}")
            print(f"  排队状态  {format_queue_cell(st)} (pid={st.get('pid')})")
            print(f"  尝试次数  {st.get('attempts', 0)} · 轮询间隔={st.get('interval_secs', 60)}s")
            if st.get("note"):
                print(f"  最近记录  {st['note']}")
            print(f"  日志文件  {log_path_for(iid)}")
            return 0

        states = list_all_queue_states()
        if not states:
            print("当前没有任何后台排队任务。可执行 `dswpilot q <实例名>` 开始自动排队。")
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
            print(f"未找到 {name}（{iid}）的排队日志（{lpath}）。")
            return 0
        lines_n = str(max(1, args.lines))
        if args.follow:
            _exec_binary("tail", ["tail", "-n", lines_n, "-f", str(lpath)])
        try:
            res = subprocess.run(["tail", "-n", lines_n, str(lpath)], check=False)
        except FileNotFoundError as exc:
            raise DswPilotError("PATH 中未找到必需命令：tail") from exc
        return res.returncode

    if action in ("cancel", "stop"):
        profile = load_profile(args.profile)
        iid, name = _resolve_target_for_queue_offline(profile, args.target)
        if cancel_queue_worker(iid):
            ui.ok(f"已取消 {name}（{iid}）的后台自动排队（实例本身未被停止）。")
        else:
            ui.info(f"{name}（{iid}）当前没有运行中的后台排队任务。")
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

    raise FatalApiError(f"未知的排队操作：{action}")


def cmd_ssh_config(args: argparse.Namespace) -> int:
    action = args.scaction
    if action in ("list", "ls"):
        entries = list_managed_hosts()
        if not entries:
            print(f"{ssh_config_file()} 中暂无由 dswpilot 托管的条目。")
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
                "未找到 proxyclient，请先运行 `dswpilot proxyclient install <本地路径或HTTPS链接>`。"
            )
        cred_path = sync_proxyclient_credentials(profile)
        client = DswApiClient(profile)
        _, info = client.resolve_instance(args.target, allow_shared=args.all)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        alias = validate_alias(args.alias or suggest_alias(name, iid))
        if has_unmanaged_host(alias):
            ui.warn(
                f"{ssh_config_file()} 中已存在非托管的 `Host {alias}`，OpenSSH 首次匹配优先可能会遮蔽新条目。"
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
        verb = "新增" if op == "created" else "更新"
        ui.ok(f"已在 {ssh_config_file()} 中{verb} `Host {alias}` -> {iid}")
        if backup:
            ui.info(f"原配置已备份至 {backup}")
        return 0

    if action in ("remove", "rm"):
        removed, backup = remove_ssh_host(args.alias)
        if not removed:
            ui.warn(f"{ssh_config_file()} 中未找到由 dswpilot 托管的 `Host {args.alias}`。")
            return 1
        ui.ok(f"已从 {ssh_config_file()} 中移除托管条目 `Host {args.alias}`")
        if backup:
            ui.info(f"原配置已备份至 {backup}")
        return 0

    raise FatalApiError(f"未知的 ssh-config 操作：{action}")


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
            ver = get_proxyclient_version(pc) or "未知版本"
            ui.ok(f"{pc}（{ver}）")
            return 0
        ui.warn(
            f"未找到 proxyclient。托管安装路径为 {managed_proxyclient_path()}（当前平台：{current_platform_label()}）。"
        )
        print(f"  官方文档：{OFFICIAL_DOC_URL}")
        return 1

    if args.pcaction == "install":
        proxy = ""
        if config_exists():
            try:
                proxy = load_profile(args.profile).effective_proxy()
            except DswPilotError:
                proxy = ""
        source = args.source
        if not source:
            plat = current_platform_label()
            official_url, _ = resolve_official_download_url(plat, proxy=proxy)
            if not official_url:
                raise FatalApiError(
                    f"暂未内置 {plat} 平台的官方 proxyclient 直链，请查阅 {OFFICIAL_DOC_URL} "
                    "后手动传入路径或 HTTPS 链接。"
                )
            print(f"平台：{plat}")
            print(f"官方链接：{official_url}")
            print(f"安装路径：{managed_proxyclient_path()}")
            if not args.yes:
                if not ui.is_interactive():
                    raise FatalApiError("非交互终端自动下载官方 proxyclient 请加 `--yes` 参数。")
                if not ui.prompt_confirm("确认从阿里云官方直链下载安装？", default=True):
                    print("已取消。")
                    return 0
            ui.info("正在下载官方 proxyclient（约 14 MB）...")
            source = official_url
        dst, ver = _download_with_progress(source, proxy=proxy)
        ui.ok(f"已安装 proxyclient 至 {dst}（{ver}）")
        return 0

    raise FatalApiError(f"未知的 proxyclient 操作：{args.pcaction}")


def cmd_profiles(_args: argparse.Namespace) -> int:
    current, names = list_profiles()
    if not names:
        print("尚未配置任何账号。请运行 `dswpilot init` 或 `dswpilot connect`。")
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
    ui.heading(f"dswpilot 环境体检（v{__version__} · {current_platform_label()}）")
    issues = 0

    ui.ok(f"Python {sys.version.split()[0]}")
    for tool in ("ssh", "ssh-keygen"):
        found = shutil.which(tool)
        if found:
            ui.ok(f"{tool}: {found}")
        else:
            ui.warn(f"未在 PATH 中找到 {tool}")
            issues += 1

    active_env_proxies = [v for v in ENV_PROXY_VARS if os.environ.get(v)]
    if active_env_proxies:
        ui.info(
            f"检测到环境代理变量（{', '.join(active_env_proxies)}）；"
            "dswpilot 默认会自动绕过它们，保证直连阿里云网关速度。"
        )

    profile: ProfileConfig | None = None
    if config_exists():
        try:
            verify_secret_file(config_file())
            profile = load_profile(args.profile)
            ui.ok(
                f"账号配置正常：profile={profile.name}，地域={profile.region}，"
                f"AK={mask_access_key(profile.access_key_id)}，"
                f"工作空间={profile.workspace_id or '全部'}"
            )
            cred_p = proxyclient_cred_file(profile.name)
            if cred_p.exists():
                verify_secret_file(cred_p)
                ui.ok(f"proxyclient 凭据正常：{cred_p}（权限 0600）")
            else:
                ui.warn(f"缺少 proxyclient 凭据文件（{cred_p}），请运行 `dswpilot init` 或 `connect`。")
                issues += 1
        except DswPilotError as exc:
            ui.warn(f"配置异常：{exc}")
            issues += 1
    else:
        ui.warn(f"尚未配置账号（未找到 {config_file()}），请先运行 `dswpilot init` 或 `dswpilot connect`。")
        issues += 1

    pc = find_proxyclient(profile.proxyclient_path if profile else None)
    if pc:
        ver = get_proxyclient_version(pc) or "未知版本"
        ui.ok(f"proxyclient：{pc}（{ver}）")
    else:
        ui.warn("未检测到 proxyclient，请运行 `dswpilot proxyclient install` 一键下载官方客户端。")
        issues += 1

    region = profile.region if profile else "cn-beijing"
    for label, host in (
        ("阿里云 STS", f"sts.{region}.aliyuncs.com"),
        ("PAI 工作空间 API", f"aiworkspace.{region}.aliyuncs.com"),
        ("PAI-DSW OpenAPI", f"pai-dsw.{region}.aliyuncs.com"),
    ):
        ok_tcp, detail = _tcp_probe(host, 443)
        if ok_tcp:
            ui.ok(f"直连 {label} ({host}:443)：正常（{detail}）")
        else:
            ui.warn(f"直连 {label} ({host}:443)：失败（{detail}）")
            issues += 1

    managed = list_managed_hosts()
    ui.info(f"~/.ssh/config 托管条目数：{len(managed)}（{ssh_config_file()}）")

    if profile:
        try:
            ident = DswApiClient(profile).get_caller_identity()
            ui.ok(f"在线 STS 鉴权通过：{ident.identity_type or 'Account'}（UserId={ident.user_id}）")
        except DswPilotError as exc:
            ui.warn(f"在线 STS 鉴权失败：{exc}")
            issues += 1

    print()
    if issues == 0:
        ui.ok("全部检查通过。")
        return 0
    ui.warn(f"体检完成，共发现 {issues} 项需处理。")
    return 1


def main(raw_argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = parse_cli_argv(list(sys.argv[1:] if raw_argv is None else raw_argv))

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
        if args.command == "gpu":
            return cmd_gpu(args)
        if args.command in ("tunnel", "forward"):
            return cmd_tunnel(args)
        if args.command in ("queue", "q"):
            return cmd_queue(args)
        if args.command == "tend":
            return cmd_tend(args)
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
        print("\n已中断。", file=sys.stderr)
        return 130
    return 0


def entrypoint() -> int:
    return main()
