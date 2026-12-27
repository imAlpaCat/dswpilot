<div align="center">

# dswpilot

**零外部依赖的阿里云 PAI-DSW 命令行控制与 SSH 自动驾驶工具**

[![CI](https://img.shields.io/github/actions/workflow/status/imAlpaCat/dswpilot/ci.yml?branch=main&style=flat-square&label=CI)](https://github.com/imAlpaCat/dswpilot/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/imAlpaCat/dswpilot?style=flat-square&color=0ea5e9)](https://github.com/imAlpaCat/dswpilot/releases)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square)](#安装)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-0-22c55e?style=flat-square)](#架构与安全)
[![License: MIT](https://img.shields.io/badge/license-MIT-eab308?style=flat-square)](LICENSE)

[安装](#安装) · [快速开始](#快速开始) · [常用工作流](#常用工作流) · [联动 tend](#联动-tend实例内防回收保活) · [命令速查](#命令速查) · [FAQ](#常见问题)

**简体中文** | [English](README.en.md)

</div>

<p align="center">
  <img src="docs/demo.svg" alt="dswpilot 终端交互与巡检预览" width="880"/>
</p>

`dswpilot` 仅依赖 Python 3.10+ 标准库，打包为单个约 **74 KiB** 的可执行 `.pyz` 文件。无需安装 `aliyun` CLI、无需笨重 SDK、无需配置 VPC / NAT / EIP 或跳板机，在一台刚开出来的裸开发机上，通过一条 `dswpilot connect` 即可完成账号校验、官方 `proxyclient` 安装、多实例自由选择、SSH 密钥幂等部署、双大小写 `~/.ssh/config` 冲突 diff 托管，并内置多机 GPU 巡检、端口转发、无人值守自动排队（含排上自动补公钥/开保活）及 [`tend`](https://github.com/imAlpaCat/tend) 幂等联动。

> [!NOTE]
> 完整支持 **Linux** 与 **macOS**（Python 3.10+）。Windows 用户推荐在 **WSL2** 中使用。

---

## 为什么做 `dswpilot`？

| 痛点场景 | 传统手动流程 | 使用 `dswpilot` |
|---|---|---|
| **环境与依赖** | 安装 `aliyun` CLI 或几十个 Python SDK 依赖 | **0 第三方依赖**，单个 `74 KiB` `.pyz` 文件裸机直接运行 |
| **凭据与权限** | AccessKey 需在 API 与 `proxyclient` 重复填写；官方 `proxyclient config` 默认生成 `0644` 权限文件 | 登录一次自动同步 API 配置与 `proxyclient` TOML 凭据，严格原子落盘 **`0600`** |
| **建连速度** | 开发机存在 `http_proxy` / `https_proxy` 时，官方 `proxyclient` 触发代理探测，建连拖慢至 7–8s | `ProxyCommand` 默认 `env -u ...` 绕过环境代理，阿里云网关 **~1s 直连** |
| **多台 4090 配置** | 逐台查 `InstanceId`、手写 `~/.ssh/config`、逐台贴公钥、踩 OpenSSH `Host` 大小写坑 | 方向键 + 空格多选、自动配**原名+全小写**别名、忽略大小写查重并展示彩色 **unified diff**、远端公钥与 `tend` 均幂等检测并明示无改动 |
| **GPU 紧张抢卡** | 控制台反复手点启动，排队超时或夜里中断无人值守 | `dswpilot q <实例>` 独立守护进程 + `flock` 探活 + 指数退避 + 支持 `--update` 不中断云端排队热更新配置 |
| **抢到卡后零值守交付** | 半夜排上卡后还要手动配公钥、开保活，空置数小时被 PAI-DSW 自动停机 | `dswpilot q <实例> --ensure-key --tend --tend-install` 排上后自动校验/无损追加公钥并幂等拉起 [`tend`](https://github.com/imAlpaCat/tend) 保活 |

---

## 安装

### 方式一：单文件独立下载（推荐，最适合裸机与集群开发机）

目标机仅需 `python3`（3.10+）：

```bash
curl -fsSL https://raw.githubusercontent.com/imAlpaCat/dswpilot/main/scripts/install.sh | bash
```

或从 [GitHub Releases](https://github.com/imAlpaCat/dswpilot/releases/latest) 直接下载 `dswpilot.pyz`：

```bash
chmod +x dswpilot.pyz
mv dswpilot.pyz ~/.local/bin/dswpilot
```

> [!TIP]
> **国内裸机无法直连 GitHub 时**：可在本地下载 `dswpilot.pyz` 后 `scp` 至目标机 `~/.local/bin/dswpilot`，或在执行 `install.sh` 时指定镜像前缀（如 `DSWPILOT_GH_PROXY=https://gh-proxy.org/`）。`dswpilot` 运行本身直连阿里云，不需要代理。

### 方式二：`uv` / `pipx` / `pip`

```bash
uv tool install git+https://github.com/imAlpaCat/dswpilot.git
# 或
pipx install git+https://github.com/imAlpaCat/dswpilot.git
# 或从源码安装
git clone https://github.com/imAlpaCat/dswpilot.git && cd dswpilot && pip install -e .
```

---

## 快速开始

运行交互式 5 步向导：

```bash
dswpilot connect
```

1. **账号与工作空间**：终端会提示 [AccessKey 管理入口](https://ram.console.aliyun.com/manage/ak)，隐藏输入 AK/SK 后通过 `sts:GetCallerIdentity` 校验身份，并自动拉取所在地域的 PAI 工作空间列表。
2. **自动获取 `proxyclient`**：按当前架构匹配[阿里云官方文档](https://help.aliyun.com/zh/pai/connect-to-a-dsw-instance-over-ssh)中的官方下载直链，回车确认即自动下载（含进度条）、校验二进制并赋权。
3. **自由单选 / 多选实例**：交互终端下用 `↑/↓` 移动、`Space` 勾选、`a` 全选、`Enter` 确认（非 TTY 或设 `DSWPILOT_PLAIN_UI=1` 时自动降级为 `1,2` / `1-3` / `all` 编号输入）。
4. **公私钥与远端幂等检测**：扫描 `~/.ssh/*.pub` 复用已有密钥或新建 `ed25519` 密钥对；先检测远端是否已存在该公钥（若已存在则明示「未做任何修改」）；缺失时提供三级写入方案（已有 SSH 通道无损追加 / `UpdateInstance` OpenAPI / WebTerminal 单行命令粘贴 + 回车验收）。若实例未运行，可就地开启或热升级后台排队，自动预约排上后的公钥校验与 `tend` 保活。
5. **`~/.ssh/config` 查重、diff 与托管**：默认同时配置**原名与全小写别名**（如 `Host GpuBoxA gpuboxa`），自动忽略大小写检索已有配置并展示彩色 **unified diff**（支持按 diff 替换为托管块、保留原配置或另起别名，修改前自动备份至 `~/.ssh/config.dswpilot.bak`），之后原名和小写均可直接连接：

```bash
ssh GpuBoxA   # 或 ssh gpuboxa
```

`scp`、`rsync` 与 VS Code / Cursor Remote-SSH 均可直接使用该别名。

---

## 常用工作流

### 1. 一屏巡检多机 GPU 与端口转发

```bash
# 并发查询所有 Running 实例的 nvidia-smi（支持 --json 接入脚本）
dswpilot gpu

# 同时转发远端 6006 (TensorBoard) 和 8888 (Jupyter -> 本地 18888)，自动检测本地端口冲突
dswpilot tunnel gpu4090-a 6006 18888:8888
```

### 2. 无人值守后台抢卡（含排上自动配公钥、开 `tend` 与热升级）

```bash
# 后台持续自动排队直至 Running；排到后自动校验/无损追加公钥、幂等拉起 tend 并发送通知
export DSWPILOT_WEBHOOK_URL="https://open.feishu.cn/open-apis/bot/v2/hook/..."
dswpilot q gpu4090-a --max-hours 8 --ensure-key --tend --tend-install --webhook

# 已在排队中？用 --update 平滑重启本地监听进程补上排上动作（绝不中断云端排队）
dswpilot q gpu4090-a --ensure-key --tend --tend-install --update

# 查看排队状态、实时日志，或只停排队脚本（绝不误停实例本身）
dswpilot q ls
dswpilot q logs gpu4090-a -f
dswpilot q cancel gpu4090-a
```

### 3. 多账号与 `~/.ssh/config` 维护

```bash
dswpilot profiles                           # 查看已保存账号配置
dswpilot -p team-b ls                       # 临时切换 profile 查询
dswpilot ssh-config list                    # 列出由 dswpilot 托管的 Host（含双大小写别名）
dswpilot ssh-config add gpu4090-a           # 自动查重并展示 diff（非交互覆盖加 --replace）
dswpilot ssh-config remove gpu4090-a        # 忽略大小写干净移除托管块，不触碰手写配置
dswpilot doctor                             # 全面体检 Python / SSH / proxyclient / 权限 / 网络
```

---

## 联动 `tend`：实例内防回收保活

[`tend`](https://github.com/imAlpaCat/tend) 是同作者开源的 2.2 MiB 单二进制 Rust 守护进程，专注于容器内无 `systemd` 的 cgroup/NVML 精准遥测与零干扰 yield-first 保活。两者完全正交、松耦合配合：

```text
  本地开发机                                      云端 PAI-DSW 4090 容器
┌───────────────────────────┐                   ┌───────────────────────────┐
│ dswpilot（外部控制平面）   │  OpenAPI / V3     │                           │
│  · 自动排队抢卡 (q)        │ ─────────────────▶│ 阿里云 PAI-DSW 平台        │
│  · SSH / 公钥 / 端口转发   │                   │                           │
│  · 多机显存与保活巡检      │  proxyclient SSH  │  tend（内部保活平面）      │
│    (gpu / tend status)    │ ─────────────────▶│   · cgroup + NVML 遥测    │
│                           │                   │   · yield-first 保活脉冲  │
└───────────────────────────┘                   └───────────────────────────┘
```

```bash
# 一键在远端安装（自动国内镜像回退）并启动 tend up --initial-pulse
dswpilot tend setup gpu4090-a gpu4090-b

# 并发查看所有 Running 实例的保活状态、风险等级、剩余空闲窗口与今日脉冲数
dswpilot tend status

# 在线切换保活模式，或直接分配 PTY 打开远端 tend 实时 Braille 曲线 TUI（按 q 退出后台继续运行）
dswpilot tend mode gpu4090-a gpu_pulse
dswpilot tend tui gpu4090-a
```

---

## 命令速查

| 命令 | 说明 |
|---|---|
| `dswpilot connect [实例...]` | 一站式交互引导（支持方向键 + 空格多选实例） |
| `dswpilot init` / `login` | 交互配置或更新阿里云 AccessKey、地域与工作空间 |
| `dswpilot doctor` | 体检 Python、SSH、`proxyclient`、凭据权限与阿里云连通性 |
| `dswpilot ls [--all] [--json]` | 列出实例、硬件规格与后台排队状态 |
| `dswpilot status <实例>` | 查看单台实例详情与失败原因 |
| `dswpilot events <实例> [-n 20]` | 查看实例最近系统事件 |
| `dswpilot start <实例>` / `stop <实例>` | 幂等启动 / 二次确认停止实例 |
| `dswpilot ssh <实例> [-- <命令>]` | 无需写 `~/.ssh/config` 直接经 `proxyclient` 登录或执行命令 |
| `dswpilot gpu [实例...] [--json]` | 并发检查多台 Running 实例的 GPU 型号、显存占用与利用率 |
| `dswpilot tunnel <实例> <端口...>` | 一键本地端口转发（`6006` 或 `16006:6006`） |
| `dswpilot q <实例>` / `q ls` / `q logs -f` / `q cancel` | 无人值守后台自动排队（支持 `--ensure-key`、`--tend`、`--webhook`、`--update`） |
| `dswpilot tend setup \| status \| up \| stop \| mode \| tui` | 远端 `tend` 幂等部署、多机巡检、控制与 TUI 直连 |
| `dswpilot ssh-config list \| add [--replace] \| remove` | 幂等管理 `~/.ssh/config` 托管区块（双大小写别名 + 忽略大小写 diff 查重） |
| `dswpilot proxyclient status \| install [源]` | 检测或确认自动下载官方 `proxyclient` |
| `dswpilot profiles` | 列出已保存账号配置（全局 `-p <name>` 切换） |

---

## 进阶配置与排障

<details>
<summary><strong>阿里云 RAM 子账号最小权限策略（JSON）</strong></summary>

在 [RAM 控制台](https://ram.console.aliyun.com/policies) 创建自定义策略并授权给子账号（其中 `paidsw:GetToken` 为 `proxyclient` 建连必需）：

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
<summary><strong>环境变量速查表</strong></summary>

| 环境变量 | 作用 |
|---|---|
| `DSWPILOT_PROFILE` | 默认使用的账号 profile 名称 |
| `DSWPILOT_PROXY` | 显式指定调用阿里云 OpenAPI 时使用的 HTTP(S) 代理（默认直连） |
| `DSWPILOT_PROXYCLIENT` | 覆盖 `proxyclient` 二进制路径 |
| `DSWPILOT_WEBHOOK_URL` | 后台自动排队通知的 Webhook 地址（飞书 / 钉钉 / Slack / Discord / JSON） |
| `DSWPILOT_PLAIN_UI=1` | 禁用方向键交互菜单，强制使用纯文本编号输入 |
| `NO_COLOR=1` | 禁用终端 ANSI 彩色输出 |
| `DSWPILOT_GH_PROXY` | `install.sh` 使用的 GitHub 下载加速前缀 |
| `DSWPILOT_CONFIG_DIR` / `DATA_DIR` / `STATE_DIR` / `SSH_DIR` | 覆写默认 XDG 与 `~/.ssh` 目录（便于测试或隔离环境） |

</details>

<details>
<summary><strong>常见问题（FAQ）</strong></summary>

- **Q：执行 `ssh <别名>` 提示 `Could not resolve hostname`？**  
  OpenSSH 的 `Host` 严格区分大小写。`dswpilot` 默认会同时写入原名与全小写别名（如 `Host MyBox mybox`），并忽略大小写检测冲突；请用 `dswpilot ssh-config list` 核对当前托管的别名。
- **Q：建连很慢（7–8 秒）或打印 `[proxy.Provider.readSystemEnvProxy]`？**  
  当前终端设置了 `http_proxy` / `https_proxy` 环境变量。通过 `dswpilot` 生成的 `~/.ssh/config` 已内置 `env -u ...` 自动绕过；若是此前手写的配置，可运行 `dswpilot ssh-config add <实例>` 刷新。
- **Q：`proxyclient` 报 `Forbidden` 或 `Get access token failed`？**  
  检查 AK/SK 与实例所在 Region 是否一致；若为 RAM 子账号，请确认主账号已授予 `paidsw:GetToken` 权限。
- **Q：只读命令偶尔遇到网络抖动超时？**  
  `v0.3.0+` 已为安全幂等的只读接口（`GET` 与 `sts:GetCallerIdentity`）内置自动重试；写操作默认不盲目重试。

</details>

<details>
<summary><strong>架构与文件布局</strong></summary>

```text
src/dswpilot/
 ├── aliyun_v3.py      # 纯标准库阿里云 OpenAPI V3 (ACS3-HMAC-SHA256) 签名与自动重试
 ├── dsw_api.py        # STS / AIWorkspace / PAI-DSW 封装与 owner 隔离校验
 ├── config.py         # 多 profile 原子存储 + 同步生成 0600 proxyclient.<profile>.toml
 ├── proxyclient.py    # 官方下载链接自动匹配、进度条下载、ProxyCommand 构造
 ├── ssh_keys.py       # 本地密钥扫描/生成、Base64 防注入远端 authorized_keys 写入
 ├── ssh_config.py     # ~/.ssh/config 自动备份与标记块幂等更新
 ├── queue_engine.py   # 原生守护进程、flock 探活、指数退避与 Webhook
 ├── remote_ops.py     # 并发 nvidia-smi 巡检 (`gpu`) 与端口冲突预检转发 (`tunnel`)
 ├── tend_ops.py       # imAlpaCat/tend 远端安装、状态巡检、控制与 TUI 联动
 ├── ui.py             # termios/tty 方向键与空格多选菜单、CJK 宽字符表格与进度条
 ├── wizard.py         # `init` / `connect` 5 步交互式引导向导
 └── cli.py            # 统一命令行调度入口
```

本地状态遵循 XDG 规范：
- 凭据配置：`~/.config/dswpilot/`（`0700` 目录，`0600` 文件）
- 托管二进制：`~/.local/share/dswpilot/bin/proxyclient`
- 排队日志与锁：`~/.local/state/dswpilot/queues/`

</details>

---

## 架构与安全

- **最小权限与身份隔离**：所有实例变更操作前均经 `sts:GetCallerIdentity` 校验归属，拒绝误操作他人实例。
- **凭据零泄漏**：AK/SK 隐藏输入，原子写入 `0600` 权限，加载前强校验文件类型、所有者与权限位；Webhook 地址经子进程环境变量传递，不暴露在 `ps aux`；`proxyclient` 下载拒绝明文 `http://`。
- **零侵入编辑**：修改 `~/.ssh/config` 前先创建 `0600` 备份，仅维护 `# >>> dswpilot managed: ... >>>` 围栏块，保留用户手写配置与软链。

详见 [SECURITY.md](SECURITY.md)。

---

## 本地开发

```bash
PYTHONPATH=src pytest -v          # 运行全部 60 项离线单元测试（含真实 PTY 与 POSIX sh 幂等测试）
ruff check src tests scripts      # 代码规范检查
mypy src                          # 静态类型检查
python3 scripts/build_pyz.py      # 构建单文件 dist/dswpilot.pyz
```

## 文档与协议

[CHANGELOG](CHANGELOG.md) · [SECURITY](SECURITY.md) · [CONTRIBUTING](CONTRIBUTING.md) · [MIT License](LICENSE)
