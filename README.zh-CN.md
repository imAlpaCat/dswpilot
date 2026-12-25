# dswpilot

[![CI](https://img.shields.io/badge/CI-pytest%20%7C%20ruff%20%7C%20mypy-blue)](.github/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab)](#安装方式)
[![Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)](#架构一览)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

[English](README.md) | [简体中文](README.zh-CN.md)

**零外部依赖的阿里云 PAI-DSW 自动驾驶 CLI 工具。**

在一台刚开出来的裸 Linux / macOS 开发机上，用一条命令完成：**输入账号 → 自动发现工作空间与 4090/GPU 实例 → 选择或生成 SSH 公私钥 → 远端写入公钥 → 询问并幂等写入 `~/.ssh/config` → 直接 `ssh` 连接**，同时内置无人值守后台自动排队抢卡。

无需安装 `aliyun` CLI、无需笨重 SDK、无需 VPC 内网打通或购买公网 NAT/EIP、无需跳板机。

---

## 核心特性

- **一站式 `connect` 交互向导**：
  - 隐藏输入阿里云 AccessKey（支持主账号 / RAM 子账号 / STS），自动校验身份并拉取 PAI 工作空间；
  - 交互选择目标实例（显示名称、状态、GPU 规格与实例 ID）；若实例未开机，可直接一键启动或转入后台自动排队；
  - 扫描 `~/.ssh/*.pub` 选择现有公私钥，或一键生成全新 `ed25519` 密钥对；
  - 自动检测免密连通性；未配置公钥时提供**三级远端写入方案**（已有 SSH 通道热追加 / PAI-DSW `UpdateInstance` OpenAPI / WebTerminal 单行命令粘贴 + 回车自动验收）；
  - 询问是否加入 `~/.ssh/config`，自动备份原文件、用标记块幂等更新，不破坏任何手写配置。
- **真正零第三方依赖 + 独立单文件下载**：
  - 仅依赖 Python 3.10+ 标准库，内置阿里云 OpenAPI V3 签名（`ACS3-HMAC-SHA256`）；
  - 打包为单个 `<45 KiB` 可执行 `.pyz` 文件，裸机 `curl | bash` 或直接下载赋权即可运行；也支持 `uv` / `pipx` / `pip`。
- **细节与安全拉满**：
  - 一次登录自动同步写入 `dswpilot` 与官方 `proxyclient` 两份 `0600` 凭据（修复官方 `proxyclient config` 默认写出 `0644` 的权限隐患）；
  - `ProxyCommand` 默认使用 `env -u http_proxy ...` 屏蔽系统代理环境变量，避免阿里云网关建连被代理探测拖慢到 7–8 秒；
  - 默认建议全小写 SSH 别名，避免 OpenSSH `Host` 区分大小写导致的 `Could not resolve hostname` 踩坑；
  - 每次操作通过 `sts:GetCallerIdentity` 校验归属，绝不误操作他人实例。
- **无人值守后台自动排队（`dswpilot q <实例名>`）**：
  - 原生独立守护进程 + `flock` 文件锁，无需依赖外部进程管理器；
  - 遇平台排队超时自动重排、连续快速失败自动指数退避（`1m → 2m → 5m → 10m`）、稳定排队 3 分钟后自动重置退避；
  - 支持飞书 / 钉钉 / Slack / Discord / 自定义 Webhook 通知，以及实例就绪后 `--on-ready "<cmd>"` 远端自动钩子。

---

## 安装方式

### 方式一：单文件独立下载（最适合裸机 / 集群开发机）

目标机仅需 `python3`（3.10+）：

```bash
curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
```

或从 GitHub Releases 直接下载 `dswpilot.pyz`：

```bash
chmod +x dswpilot.pyz
mv dswpilot.pyz ~/.local/bin/dswpilot
```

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

交互向导会自动引导你完成：
1. 输入阿里云 AccessKey ID / Secret（终端隐藏不回显）、选择地域与 PAI 工作空间；
2. 检测或安装阿里云官方 `proxyclient`（若本机尚未下载，按提示贴入本地路径或官网下载链接即可自动安装并校验版本）；
3. 编号选择目标 4090 / GPU 实例；
4. 选择已有公私钥或新建 `ed25519` 密钥对，并自动测试/完成远端公钥写入；
5. 确认是否写入 `~/.ssh/config` 与自定义别名（例如 `gpu4090-a`），完成后随时直接 `ssh gpu4090-a`、`scp`、`rsync` 或 VS Code Remote-SSH 连接！

---

## 常用命令速查

```bash
# 交互式配置与环境体检
dswpilot connect [实例名或ID]          # 一站式引导：账号 → 实例 → 公私钥 → 远端公钥 → ~/.ssh/config
dswpilot init                          # 单独配置或更新账号/地域/工作空间
dswpilot doctor                        # 体检 Python、SSH、proxyclient、凭据权限与网络直连

# 实例查询与启停
dswpilot ls [--all] [--json]           # 查看本人名下全部实例、规格与排队状态
dswpilot status <实例名> [--json]      # 查看单台实例详情
dswpilot events <实例名> [-n 20]       # 查看平台系统事件（定位启动/排队失败原因）
dswpilot start <实例名>                # 单次启动（幂等）
dswpilot stop <实例名>                 # 交互确认后停止实例
dswpilot ssh <实例名> [-- <远端命令>]  # 无需写 ~/.ssh/config 也可直接 SSH

# 后台持续自动排队
dswpilot q <实例名>                    # 简写，等价于 dswpilot queue start <实例名>
dswpilot q <实例名> --max-hours 8 --webhook --on-ready "nvidia-smi"
dswpilot q ls [实例名]                 # 查看所有后台排队任务
dswpilot q logs <实例名> -f            # 实时跟踪排队日志
dswpilot q cancel <实例名>             # 仅停掉排队守护进程，绝不停掉实例本身

# ~/.ssh/config 与 proxyclient 管理
dswpilot ssh-config list               # 查看由 dswpilot 托管的 Host 列表
dswpilot ssh-config add <实例名> [--alias gpu4090] [-i ~/.ssh/id_ed25519]
dswpilot ssh-config remove <别名>      # 安全移除托管块（不影响手写配置）
dswpilot proxyclient status            # 查看检测到的 proxyclient 路径与版本
dswpilot proxyclient install <本地路径或URL>
dswpilot profiles                      # 查看全部已保存账号配置（`-p <name>` 切换）
```

---

## RAM 子账号最小权限策略

如果使用阿里云 RAM 子账号，请由主账号授予以下权限（其中 `paidsw:GetToken` 为官方 `proxyclient` 建连必需）：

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
 │    ├── config.py        ──▶ ~/.config/dswpilot/{config.json, proxyclient.<profile>.json} (0600)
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

## 开源协议

[MIT](LICENSE)
