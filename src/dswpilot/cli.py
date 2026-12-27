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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from dswpilot import __version__, ui
from dswpilot.config import (
    ProfileConfig,
    config_exists,
    list_profiles,
    load_profile,
    mask_access_key,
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
from dswpilot.errors import DswPilotError, FatalApiError
from dswpilot.paths import (
    config_file,
    locks_dir,
    managed_proxyclient_path,
    proxyclient_cred_file,
    ssh_config_file,
)
from dswpilot.proxyclient import (
    ENV_PROXY_VARS,
    OFFICIAL_DOC_URL,
    build_ssh_argv,
    current_platform_label,
    find_proxyclient,
    get_proxyclient_version,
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
    apply_ssh_config_plan,
    list_managed_hosts,
    parse_aliases_input,
    plan_ssh_host_change,
    remove_ssh_host,
    suggest_aliases,
)
from dswpilot.tend_ops import (
    VALID_TEND_MODES,
    build_remote_tend_mode_cmd,
    build_remote_tend_stop_cmd,
    build_remote_tend_up_cmd,
    build_tend_tui_ssh_argv,
    parse_tend_action_output,
    probe_instances_tend_concurrent,
    run_remote_tend_command,
    validate_tend_mirror,
    validate_tend_mode,
)
from dswpilot.wizard import (
    download_with_progress,
    exec_binary,
    interactive_login,
    run_connect_wizard,
)

QUEUE_SUBACTIONS = {"start", "ls", "list", "status", "logs", "cancel", "stop", "_worker"}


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
        "--ensure-key",
        action="store_true",
        help="实例 Running 后自动校验免密；缺失时自动通过本机其他可用私钥无损追加公钥",
    )
    q_start.add_argument(
        "--api-key-fallback",
        action="store_true",
        help="配合 --ensure-key 使用：无可用引导私钥时允许通过 OpenAPI 兜底写入公钥",
    )
    q_start.add_argument("-i", "--identity", default=None, help="指定 --ensure-key / --tend 使用的 SSH 私钥路径")
    q_start.add_argument(
        "--tend",
        action="store_true",
        help="实例 Running 后自动通过 SSH 拉起远端 tend 防空闲回收保活（幂等）",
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
    q_start.add_argument(
        "--update",
        action="store_true",
        help="若该实例已有后台排队进程，平滑重启本地监听以应用新配置（不中断云端排队）",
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
    q_worker.add_argument("--on-ready-summary", default="")
    q_worker.add_argument("--ensure-key", default=None)
    q_worker.add_argument("--api-key-fallback", action="store_true")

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

    sc_add = scsub.add_parser("add", help="添加或更新指定实例的 Host 条目（默认同时配置原名与全小写）")
    sc_add.add_argument("target", help="实例名或 InstanceId")
    sc_add.add_argument("--alias", default=None, help="自定义 SSH 别名（支持空格分隔多个）")
    sc_add.add_argument(
        "--replace",
        action="store_true",
        help="若 ~/.ssh/config 中存在非托管同名 Host（忽略大小写），直接按 diff 替换为托管块",
    )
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


def cmd_init(args: argparse.Namespace) -> int:
    interactive_login(
        profile_name=args.profile,
        region_arg=args.region,
        workspace_arg=args.workspace,
        proxy_arg=args.proxy,
        step_label=False,
    )
    return 0


def cmd_connect(args: argparse.Namespace) -> int:
    return run_connect_wizard(args)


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


@dataclass(frozen=True)
class _SshContext:
    profile: ProfileConfig
    proxyclient_bin: Path
    cred_path: Path
    client: DswApiClient
    identity_file: Path | None


def _load_ssh_context(profile_name: str | None, explicit_identity: str | None) -> _SshContext:
    profile = load_profile(profile_name)
    pc = find_proxyclient(profile.proxyclient_path or None)
    if not pc:
        raise FatalApiError(
            "未找到 proxyclient，请先运行 `dswpilot proxyclient install` 自动安装。"
        )
    cred_path = sync_proxyclient_credentials(profile)
    key_path: Path | None = None
    if explicit_identity:
        key_path = Path(explicit_identity).expanduser()
    elif profile.default_identity_file:
        cand = Path(profile.default_identity_file).expanduser()
        if cand.is_file():
            key_path = cand
    return _SshContext(
        profile=profile,
        proxyclient_bin=pc,
        cred_path=cred_path,
        client=DswApiClient(profile),
        identity_file=key_path,
    )


def cmd_gpu(args: argparse.Namespace) -> int:
    ctx = _load_ssh_context(args.profile, args.identity)
    uid = ctx.client.get_caller_identity().user_id
    targets = _resolve_running_targets(
        ctx.client, uid, list(args.targets or []), allow_shared=args.all
    )

    if not targets:
        if args.json:
            print(json.dumps({"nodes": [], "total_gpus": 0, "idle_gpus": 0}, ensure_ascii=False, indent=2))
            return 0
        print("当前没有处于 Running 状态的实例。")
        return 0

    if not args.json:
        ui.info(f"正在并发探测 {len(targets)} 台 Running 实例的 GPU 状态...")

    reports = probe_instances_gpus_concurrent(
        targets,
        region=ctx.profile.region,
        proxyclient_bin=ctx.proxyclient_bin,
        cred_path=ctx.cred_path,
        identity_file=ctx.identity_file,
        user=args.user,
    )

    total_gpus = sum(len(r.gpus) for r in reports)
    idle_gpus = sum(1 for r in reports for g in r.gpus if g.is_idle)

    if args.json:
        print(
            json.dumps(
                {
                    "region": ctx.profile.region,
                    "workspace": ctx.profile.workspace_id,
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
    forwards = parse_port_specs(args.ports)
    for pf in forwards:
        if not check_local_port_available(args.bind, pf.local_port):
            raise FatalApiError(
                f"本地端口 {args.bind}:{pf.local_port} 已被占用。"
                f"可改用其他本地端口映射，例如：{pf.local_port + 1000}:{pf.remote_port}"
            )

    ctx = _load_ssh_context(args.profile, args.identity)
    _, info = ctx.client.resolve_instance(args.target, allow_shared=args.all)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")
    if status != "Running":
        raise FatalApiError(f"{name}（{iid}）当前状态为 {status}，需等待 Running 后才能建立端口转发。")

    argv = build_tunnel_ssh_argv(
        proxyclient_bin=ctx.proxyclient_bin,
        region=ctx.profile.region,
        instance_id=iid,
        cred_path=ctx.cred_path,
        forwards=forwards,
        bind_addr=args.bind,
        identity_file=ctx.identity_file,
        user=args.user,
    )

    ui.heading(f"建立端口转发（{name} · {iid}）")
    for pf in forwards:
        print(
            f"  {ui.green('●')} {ui.cyan(f'http://{args.bind}:{pf.local_port}')}"
            f"  <──  {name}:127.0.0.1:{pf.remote_port}"
        )
    ui.info("隧道运行中，按 Ctrl+C 停止转发。")
    exec_binary("ssh", argv)
    return 0


def cmd_ssh(args: argparse.Namespace) -> int:
    ctx = _load_ssh_context(args.profile, args.identity)
    _, info = ctx.client.resolve_instance(args.target, allow_shared=args.all)
    iid = str(info["InstanceId"])
    name = str(info.get("InstanceName") or iid)
    status = str(info.get("Status") or "")
    if status != "Running":
        raise FatalApiError(f"{name}（{iid}）当前状态为 {status}，需等待 Running 后才能 SSH 登录。")

    remote_parts = list(args.remote_cmd or [])
    remote_cmd = " ".join(remote_parts) if remote_parts else None

    argv = build_ssh_argv(
        proxyclient_bin=ctx.proxyclient_bin,
        region=ctx.profile.region,
        instance_id=iid,
        cred_path=ctx.cred_path,
        identity_file=ctx.identity_file,
        user=args.user,
        remote_cmd=remote_cmd,
    )
    exec_binary("ssh", argv)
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


def _describe_queue_on_ready(args: argparse.Namespace) -> str:
    bits: list[str] = []
    if args.tend or args.tend_mode or args.tend_install or args.tend_mirror:
        mode_s = f"，模式={args.tend_mode}" if args.tend_mode else ""
        inst_s = "未安装自动安装，" if args.tend_install else "仅启动已安装，"
        bits.append(f"自动拉起 tend（{inst_s}已运行幂等跳过{mode_s}）")
    if args.on_ready:
        bits.append("自定义 --on-ready 命令")
    return "；".join(bits)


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
    ctx = _load_ssh_context(args.profile, args.identity)
    profile, pc, cred_path, client, key_path = (
        ctx.profile,
        ctx.proxyclient_bin,
        ctx.cred_path,
        ctx.client,
        ctx.identity_file,
    )
    uid = client.get_caller_identity().user_id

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
                act = parse_tend_action_output(out)
                ui.ok(f"{name}：{act.describe()}")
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
            elif rc == 3:
                ui.info(f"{name}：tend 守护进程原本未运行，未做改动。")
            elif rc == 127:
                ui.info(f"{name}：未安装 tend，未做改动。")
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
        exec_binary("ssh", argv)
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
        replacing = False
        if existing and existing.get("alive"):
            if args.update:
                cancel_queue_worker(iid)
                replacing = True
            else:
                ui.info(f"{name}（{iid}）已在后台排队中（{format_queue_cell(existing)}）。")
                ui.info(f"查看实时日志：dswpilot q logs {name} -f（如需更新排上参数可加 `--update`）")
                return 0

        ensure_key_path: Path | None = None
        if args.ensure_key or args.api_key_fallback:
            raw_key = args.identity or profile.default_identity_file
            if not raw_key:
                raise FatalApiError(
                    "启用 `--ensure-key` 需要指定 SSH 私钥（请传 `-i <私钥路径>` 或先运行 `dswpilot connect` 保存默认私钥）。"
                )
            ensure_key_path = Path(raw_key).expanduser()

        effective_on_ready = _compose_queue_on_ready(args)
        on_ready_summary = _describe_queue_on_ready(args)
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
                on_ready_summary=on_ready_summary,
                ensure_key_path=ensure_key_path,
                allow_api_key_fallback=bool(args.api_key_fallback),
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
            on_ready_summary=on_ready_summary,
            ensure_key_path=ensure_key_path,
            allow_api_key_fallback=bool(args.api_key_fallback),
        )
        has_tend = bool(args.tend or args.tend_mode or args.tend_install or args.tend_mirror)
        verb = "已更新后台自动排队（云端排队未中断）" if replacing else "已开启后台自动排队"
        ui.ok(f"{verb}：{name}（{iid}，pid={pid}，当前状态={status}）")
        key_note = (
            f"自动检测/发公钥=是（{ensure_key_path.name}）"
            if ensure_key_path is not None
            else "自动检测/发公钥=否（可加 `--ensure-key` 开启）"
        )
        tend_note = (
            f"自动开 tend=是（{on_ready_summary}）"
            if has_tend
            else "自动开 tend=否（可加 `--tend --tend-install` 开启）"
        )
        ui.info(f"排上后自动行为：{key_note}；{tend_note}")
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
            ek = str(st.get("ensure_key") or "")
            key_desc = f"自动检测/发公钥=是（{Path(ek).name}）" if ek else "自动检测/发公钥=否"
            on_ready_desc = str(
                st.get("on_ready_summary")
                or ("已配置 on-ready 回调" if st.get("on_ready") else "自动开 tend=否")
            )
            print(f"  排上动作  {key_desc} · {on_ready_desc}")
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
            exec_binary("tail", ["tail", "-n", lines_n, "-f", str(lpath)])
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
            on_ready_summary=args.on_ready_summary,
            ensure_key_path=args.ensure_key,
            allow_api_key_fallback=bool(args.api_key_fallback),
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
            [
                e.get("host_patterns") or e["alias"],
                e["instance_id"],
                e["region"],
                e["identity_file"] or "-",
            ]
            for e in entries
        ]
        print(ui.render_table(["HOST", "INSTANCE_ID", "REGION", "IDENTITY_FILE"], rows))
        return 0

    if action == "add":
        ctx = _load_ssh_context(args.profile, args.identity)
        _, info = ctx.client.resolve_instance(args.target, allow_shared=args.all)
        iid = str(info["InstanceId"])
        name = str(info.get("InstanceName") or iid)
        aliases = (
            parse_aliases_input(args.alias, include_lowercase=True)
            if args.alias
            else suggest_aliases(name, iid)
        )
        entry = SshHostEntry(
            alias=aliases[-1].lower(),
            host_aliases=aliases,
            instance_id=iid,
            region=ctx.profile.region,
            proxyclient_bin=ctx.proxyclient_bin,
            cred_path=ctx.cred_path,
            identity_file=ctx.identity_file,
            user=args.user,
        )
        cfg_path = ssh_config_file()
        plan = plan_ssh_host_change(entry, replace_unmanaged=bool(args.replace), config_path=cfg_path)
        if plan.unmanaged_matches and not args.replace:
            replace_plan = plan_ssh_host_change(entry, replace_unmanaged=True, config_path=cfg_path)
            hit_desc = "、".join(
                f"第 L{m.start_line}-L{m.end_line} 行 `Host {' '.join(m.tokens)}`"
                for m in plan.unmanaged_matches
            )
            ui.warn(f"{cfg_path} 中检测到非托管同名配置（忽略大小写）：{hit_desc}")
            print("\n  若替换为托管块，预计修改（unified diff）：")
            print(ui.render_unified_diff(replace_plan.diff_lines))
            print()
            if ui.is_interactive():
                if ui.prompt_confirm("是否按上述 diff 替换为 dswpilot 托管配置？", default=True):
                    plan = replace_plan
                else:
                    ui.info("已保留原 ~/.ssh/config，未做修改。")
                    return 0
            else:
                raise FatalApiError(
                    "检测到非托管同名 Host，为防止配置遮蔽已中止写入；确认按上述 diff 替换请加 `--replace`。"
                )

        if plan.action == "unchanged":
            ui.ok(f"{cfg_path} 中的 `Host {' '.join(aliases)}` 已是最新配置，未做任何修改。")
            return 0

        if plan.diff_lines:
            print(ui.render_unified_diff(plan.diff_lines))

        op, backup = apply_ssh_config_plan(plan, config_path=cfg_path)
        verbs = {"created": "新增", "updated": "更新", "replaced": "替换"}
        ui.ok(f"已在 {cfg_path} 中{verbs.get(op, op)} `Host {' '.join(aliases)}` -> {iid}")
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
        dst, ver = download_with_progress(source, proxy=proxy)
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
