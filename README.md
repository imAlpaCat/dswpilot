# dswpilot

[![CI](https://github.com/imAlpaCat/dswpilot/actions/workflows/ci.yml/badge.svg)](https://github.com/imAlpaCat/dswpilot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](#安装方式)
[![Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)](#架构一览)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[简体中文](README.md) | [English](README.en.md)

**零外部依赖的阿里云 PAI-DSW 自动驾驶 CLI 工具。**

在一台刚开出来的裸 Linux / macOS 开发机上，用一条命令走完保姆级向导：  
**输入阿里云账号 → 自动发现工作空间与 4090 / GPU 实例 → 选择或生成 SSH 公私钥 → 远端写入公钥 → 询问并幂等写入 `~/.ssh/config` → 直接 `ssh` 连接**，同时内置多机显存巡检（`dswpilot gpu`）、一键端口转发（`dswpilot tunnel`）与无人值守后台自动排队抢卡。

无需安装 `aliyun` CLI、无需笨重 SDK、无需 VPC 内网打通或购买公网 NAT/EIP、无需跳板机。

<p align="center">
  <img src="docs/demo.svg" alt="dswpilot 终端演示" width="840"/>
</p>

> **平台支持**：完整支持 **Linux** 与 **macOS**（需要 Python 3.10+）；Windows 用户推荐在 **WSL2** 中使用。

---

## 核心特性

- **一站式 `connect` 中文引导向导（零依赖大厂终端手感）**：
  - 交互终端下支持 **↑/↓ 方向键移动、Space 空格多选、`a` 一键全选、Enter 确认**（非 TTY 或设置 `DSWPILOT_PLAIN_UI=1` 时自动降级为编号输入）；
  - 内置 5 步向导进度头、中英文宽字符精准对齐表格、状态语义色标与 `proxyclient` 实时下载进度条；
  - 内置获取指引，隐藏输入阿里云 AccessKey（支持主账号 / RAM 子账号 / STS），自动校验身份并拉取 PAI 工作空间；
  - 交互自由单选 / 多选目标实例（显示名称、状态、GPU 规格与实例 ID）；若实例未开机，可直接一键启动或转入后台自动排队；
  - 扫描 `~/.ssh/*.pub` 选择现有公私钥，或一键生成全新 `ed25519` 密钥对；
  - 自动检测免密连通性；未配置公钥时提供**三级远端写入方案**（已有 SSH 通道热追加 / PAI-DSW `UpdateInstance` OpenAPI / WebTerminal 单行命令粘贴 + 回车自动验收）；
  - 询问是否加入 `~/.ssh/config`，自动备份原文件、用标记块幂等更新，不破坏任何手写配置。
- **真正零第三方依赖 + 独立单文件下载**：
  - 仅依赖 Python 3.10+ 标准库，内置阿里云 OpenAPI V3 签名（`ACS3-HMAC-SHA256`）；
  - 打包为单个约 `45 KiB` 的可执行 `.pyz` 文件，裸机 `curl | bash` 或直接下载赋权即可运行；也支持 `uv` / `pipx` / `pip`。
- **细节与安全拉满**：
  - 一次登录自动同步写入 `dswpilot` 与官方 `proxyclient` 两份 `0600` 凭据（修复官方 `proxyclient config` 默认写出 `0644` 的权限隐患）；
  - `ProxyCommand` 默认使用 `env -u http_proxy ...` 屏蔽系统代理环境变量，避免阿里云网关建连被代理探测拖慢到 7–8 秒；
  - 默认建议全小写 SSH 别名，避免 OpenSSH `Host` 区分大小写导致的 `Could not resolve hostname` 踩坑；
  - 每次操作通过 `sts:GetCallerIdentity` 校验归属，绝不误操作他人实例。
- **多卡日常运维利器**：
  - `dswpilot gpu`：并发 SSH 检查全部运行中实例的 `nvidia-smi`，一屏汇总每张卡的型号、显存占用、利用率与空闲总数；
  - `dswpilot tunnel <实例> 6006 18888:8888`：一键端口转发，自动检测本地端口冲突，访问 TensorBoard / Jupyter / WebUI 不用背 `ssh -N -L`。
- **一等联动 [`tend`](https://github.com/imAlpaCat/tend) 防空闲回收保活（可选）**：
  - 打通“**抢卡（`dswpilot q --tend`）→ 免密建连（`dswpilot connect`）→ 远端自动装/起保活（`dswpilot tend setup`）→ 多机一屏巡检（`dswpilot tend status`）**”全生命周期闭环；
  - 支持国内 DSW 容器自动镜像回退安装 `tend`、远程切换 `minimal_cpu`/`gpu_pulse` 模式、以及 `dswpilot tend tui <实例>` 一键直达远端实时曲线 TUI。
- **无人值守后台自动排队（`dswpilot q <实例名>`）**：
  - 原生独立守护进程 + `flock` 文件锁探活，无需依赖 `tmux` 或外部进程管理器；
  - 遇平台排队超时自动重排、连续快速失败自动指数退避（`1m → 2m → 5m → 10m`）、稳定排队 3 分钟后自动重置退避；
  - 支持飞书 / 钉钉 / Slack / Discord / 自定义 Webhook 通知（经环境变量传参防 `ps` 泄漏），以及实例就绪后 `--on-ready "<cmd>"` 远端自动钩子。

---

## 安装方式

### 方式一：单文件独立下载（推荐，最适合裸机 / 集群开发机）

目标机仅需系统自带 `python3`（3.10+）：

```bash
curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
```

或直接从 [GitHub Releases](https://github.com/imAlpaCat/dswpilot/releases) 下载 `dswpilot.pyz`：

```bash
chmod +x dswpilot.pyz
mv dswpilot.pyz ~/.local/bin/dswpilot
```

> **提示**：若目标服务器无法直连 GitHub，可在本地下载 `dswpilot.pyz` 后直接 `scp` 到服务器 `~/.local/bin/dswpilot`，或在执行 `install.sh` 前设置代理 / `DSWPILOT_GH_PROXY` 环境变量。`dswpilot` 运行本身直连阿里云，不需要翻墙代理。

### 方式二：使用 `uv` / `pipx` / `pip`

```bash
# uv
uv tool install git+https://github.com/imAlpaCat/dswpilot.git

# pipx
pipx install git+https://github.com/imAlpaCat/dswpilot.git

# 从源码安装
git clone https://github.com/imAlpaCat/dswpilot.git
cd dswpilot
pip install -e .
```

---

## 1 分钟快速上手

```bash
dswpilot connect
```

命令行会一步步引导你完成全部配置：

1. **输入阿里云账号（AK / SK）**：终端会给出获取入口（`https://ram.console.aliyun.com/manage/ak`），隐藏输入后自动校验身份、选择地域并拉取你的 PAI 工作空间；
2. **自动获取/安装 `proxyclient`**：如本机尚未安装，自动按系统架构匹配[阿里云官方文档](https://help.aliyun.com/zh/pai/connect-to-a-dsw-instance-over-ssh)中的官方下载直链，你只需按回车确认即可自动下载、校验并安装；
3. **自由单选 / 多选 GPU 实例**：支持按编号单选或多选（如 `1,2`、`1-3`、`all`，默认选中所有运行中实例），一次性配好多台 4090；已停止的实例可直接一键开启后台自动排队；
4. **选择/新建公私钥 & 远端填写公钥**：列出 `~/.ssh/*.pub` 供选择或一键新建 `ed25519` 密钥对；如远端尚未接受该公钥，支持通过已有 SSH 热写、OpenAPI 更新或 WebTerminal 单行命令粘贴并立即自动验收；
5. **写入 `~/.ssh/config` 并直连**：询问是否加入 `~/.ssh/config`（例如别名 `gpu4090-a`），完成后随时直接：
   ```bash
   ssh gpu4090-a
   ```
   也自动支持 `scp`、`rsync`、`ssh -L` 端口转发与 VS Code / Cursor Remote-SSH。

---

## 常用命令速查

```bash
# 交互式配置与环境体检
dswpilot connect [实例1 实例2 ...]     # 一站式引导（支持自由多选）：账号 → 实例 → 公私钥 → 远端公钥 → ~/.ssh/config
dswpilot init                          # 单独配置或更新账号/地域/工作空间
dswpilot doctor                        # 体检 Python、SSH、proxyclient、凭据权限与网络直连

# 实例查询与启停
dswpilot ls [--all] [--json]           # 查看本人名下全部实例、规格与排队状态
dswpilot status <实例名> [--json]      # 查看单台实例详情
dswpilot events <实例名> [-n 20]       # 查看平台系统事件（定位启动/排队失败原因）
dswpilot start <实例名>                # 单次启动（幂等）
dswpilot stop <实例名>                 # 交互确认后停止实例
dswpilot ssh <实例名> [-- <远端命令>]  # 无需写 ~/.ssh/config 也可直接 SSH
dswpilot gpu [实例1 实例2] [--json]    # 并发查看所有 Running 实例的 GPU 型号、显存与利用率
dswpilot tunnel <实例名> 6006 18888:8888  # 一键本地端口转发（支持同时转发多个端口）

# 后台持续自动排队
dswpilot q <实例名>                    # 简写，等价于 dswpilot queue start <实例名>
dswpilot q <实例名> --tend --tend-install --webhook  # 排到 Running 后自动安装并拉起 tend 保活 + 通知
dswpilot q <实例名> --max-hours 8 --on-ready "nvidia-smi"
dswpilot q ls [实例名]                 # 查看所有后台排队任务
dswpilot q logs <实例名> -f            # 实时跟踪排队日志
dswpilot q cancel <实例名>             # 仅停掉排队守护进程，绝不停掉实例本身

# 联动 tend（imAlpaCat/tend）远端保活与遥测
dswpilot tend setup [实例1 实例2]      # 一键远端安装（自动国内镜像回退）并启动 tend up --initial-pulse
dswpilot tend status [实例...] [--json] # 并发巡检所有 Running 实例的保活状态、风险等级与剩余空闲窗口
dswpilot tend up / stop [实例...]      # 远端启停 tend 守护进程
dswpilot tend mode <实例> gpu_pulse    # 在线切换保活模式（minimal_cpu | gpu_pulse | notify_only）
dswpilot tend tui <实例>               # 分配 PTY 直接打开远端 tend 实时曲线 TUI（按 q 退出后台继续保活）

# ~/.ssh/config 与 proxyclient 管理
dswpilot ssh-config list               # 查看由 dswpilot 托管的 Host 列表
dswpilot ssh-config add <实例名> [--alias gpu4090] [-i ~/.ssh/id_ed25519]
dswpilot ssh-config remove <别名>      # 安全移除托管块（不影响手写配置）
dswpilot proxyclient status            # 查看检测到的 proxyclient 路径与版本
dswpilot proxyclient install           # 自动匹配当前平台官方直链，确认后一键下载安装
dswpilot proxyclient install <路径或URL> # 也可手动指定本地文件或自定义 HTTPS 链接
dswpilot profiles                      # 查看全部已保存账号配置（`-p <name>` 切换）
```

---

## 准备工作：获取 AccessKey 与 RAM 最小权限策略

- **AccessKey 获取地址**：登录阿里云控制台 → [AccessKey 管理](https://ram.console.aliyun.com/manage/ak)（右上角头像 → AccessKey 管理）。
- **RAM 子账号最小权限策略**（主账号在 RAM 控制台创建自定义策略并授权给子账号；其中 `paidsw:GetToken` 是官方 `proxyclient` 建连必需权限）：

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

## 架构一览

```text
本地机器 / 裸开发机 (Linux / macOS)
 ├── dswpilot CLI（纯 Python 3.10+ 标准库，零外部依赖）
 │    ├── aliyun_v3.py     ──▶ HTTPS V3 签名 ──▶ STS / AIWorkspace / PAI-DSW OpenAPI
 │    ├── config.py        ──▶ ~/.config/dswpilot/{config.json, proxyclient.<profile>.toml} (0600)
 │    ├── ssh_keys.py      ──▶ 扫描/生成公私钥 + 远端 authorized_keys 三级部署
 │    ├── ssh_config.py    ──▶ ~/.ssh/config 标记块幂等维护 + 自动备份 (0600)
 │    └── queue_engine.py  ──▶ 原生后台守护进程 (~/.local/state/dswpilot/queues/)
 └── OpenSSH + proxyclient ──▶ 公网直连加密隧道 ──▶ PAI-DSW 实例 :22 (root)
```

---

## 本地开发与构建

```bash
# 运行全部离线单元测试（无需真实阿里云凭据）
PYTHONPATH=src pytest -v

# 代码风格与静态类型检查
ruff check src tests scripts
mypy src

# 构建单文件独立可执行包 (.pyz) 与 wheel/sdist
python3 scripts/build_pyz.py
python3 -m build
```

## 文档与协议

- 变更记录：[CHANGELOG.md](CHANGELOG.md)
- 安全策略：[SECURITY.md](SECURITY.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
- 开源协议：[MIT](LICENSE)
