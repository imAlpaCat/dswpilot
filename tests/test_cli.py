"""End-to-end CLI argument parsing and interactive `connect` workflow tests."""
from __future__ import annotations

import builtins
import json
import shutil
import socket
import stat
from pathlib import Path

import pytest

from dswpilot import cli, config, dsw_api, ssh_config, wizard
from dswpilot.dsw_api import CallerIdentity, WorkspaceInfo
from dswpilot.remote_ops import GpuDevice, GpuNodeReport
from dswpilot.tend_ops import TendNodeReport, TendStatusInfo


def test_normalize_argv_queue_shorthands() -> None:
    assert cli.normalize_argv(["q", "gpu4090"]) == ["q", "start", "gpu4090"]
    assert cli.normalize_argv(["-p", "work", "q", "gpu4090", "--max-hours", "4"]) == [
        "-p",
        "work",
        "q",
        "start",
        "gpu4090",
        "--max-hours",
        "4",
    ]
    assert cli.normalize_argv(["q"]) == ["q", "ls"]
    assert cli.normalize_argv(["q", "ls"]) == ["q", "ls"]
    assert cli.normalize_argv(["q", "cancel", "gpu4090"]) == ["q", "cancel", "gpu4090"]


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")
def test_connect_wizard_end_to_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DSWPILOT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DSWPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DSWPILOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DSWPILOT_SSH_DIR", str(tmp_path / "ssh"))

    # Create a fake executable proxyclient stub.
    fake_pc = tmp_path / "fake_proxyclient"
    fake_pc.write_text("#!/bin/sh\necho 'proxyclient version 1.1.1'\n", encoding="utf-8")
    fake_pc.chmod(0o755)
    monkeypatch.setenv("DSWPILOT_PROXYCLIENT", str(fake_pc))

    # Simulate interactive TTY + scripted user answers.
    monkeypatch.setattr(cli.ui, "is_interactive", lambda: True)
    secrets_iter = iter(["LTAI5tWizardAK1234", "WizardSecretKey5678", ""])
    monkeypatch.setattr(cli.ui, "prompt_secret", lambda _label, allow_empty=False: next(secrets_iter))

    inputs = iter(
        [
            "1",  # Region: cn-beijing
            "1",  # Workspace: ws-1
            "1",  # Instance: GpuNodeA
            "y",  # Generate new ed25519 keypair
            "",   # Default key path
            "",   # Default key comment
            "y",  # Add to ~/.ssh/config
            "",   # Accept suggested lowercase alias `gpunodea`
            "n",  # Skip optional tend setup
        ]
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(inputs))

    # Mock Aliyun API + SSH key auth check.
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_caller_identity",
        lambda self: CallerIdentity("123456789", "123456789", "arn:ram::123", "RAMUser"),
    )
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "list_workspaces",
        lambda self: [WorkspaceInfo("100001", "ml-lab", "ML Lab", "ENABLED")],
    )
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "list_instances",
        lambda self, **kwargs: (
            [
                {
                    "InstanceId": "dsw-test4090abc",
                    "InstanceName": "GpuNodeA",
                    "Status": "Running",
                    "UserId": "123456789",
                    "WorkspaceId": "100001",
                    "RequestedResource": {"GPU": "4", "GPUType": "RTX 4090"},
                }
            ],
            1,
        ),
    )
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_instance_verified",
        lambda self, iid, uid, **kwargs: {
            "InstanceId": iid,
            "InstanceName": "GpuNodeA",
            "Status": "Running",
            "UserId": uid,
            "WorkspaceId": "100001",
        },
    )
    monkeypatch.setattr(wizard, "test_key_auth", lambda **kwargs: (True, "ok"))
    monkeypatch.setattr(
        wizard,
        "probe_instances_tend_concurrent",
        lambda instances, **kwargs: [
            TendNodeReport(
                str(i.get("InstanceName") or i["InstanceId"]),
                str(i["InstanceId"]),
                None,
                installed=False,
                running=False,
                error="未安装",
            )
            for i in instances
        ],
    )

    rc = cli.main(["connect", "--no-ssh"])
    assert rc == 0

    # Verify config, synced proxyclient credentials, generated keypair, and ~/.ssh/config.
    prof = config.load_profile("default")
    assert prof.region == "cn-beijing"
    assert prof.workspace_id == "100001"
    assert Path(prof.default_identity_file).is_file()

    pc_cred = tmp_path / "cfg" / "proxyclient.default.toml"
    assert stat.S_IMODE(pc_cred.stat().st_mode) == 0o600
    assert 'accesskeyid = "LTAI5tWizardAK1234"' in pc_cred.read_text(encoding="utf-8")

    managed = ssh_config.list_managed_hosts(tmp_path / "ssh" / "config")
    assert len(managed) == 1
    assert managed[0]["alias"] == "gpunodea"
    assert managed[0]["host_patterns"] == "GpuNodeA gpunodea"
    assert managed[0]["instance_id"] == "dsw-test4090abc"

    out = capsys.readouterr().out
    assert "ssh GpuNodeA" in out
    assert "ssh gpunodea" in out
    assert "未对远端公钥做任何修改" in out
    assert "https://ram.console.aliyun.com/manage/ak" in out
    assert "WizardSecretKey5678" not in out


def test_ssh_cli_parses_trailing_options() -> None:
    args = cli.parse_cli_argv(
        ["ssh", "mybox", "-i", "/tmp/id_ed25519", "--all", "--", "nvidia-smi", "-L"]
    )
    assert args.target == "mybox"
    assert args.identity == "/tmp/id_ed25519"
    assert args.all is True
    assert args.remote_cmd == ["nvidia-smi", "-L"]


def test_parse_multi_selection_variants() -> None:
    from dswpilot.ui import parse_multi_selection

    assert parse_multi_selection("", 4, [0, 2]) == [0, 2]
    assert parse_multi_selection("all", 3, [0]) == [0, 1, 2]
    assert parse_multi_selection("1,3", 4, [0]) == [0, 2]
    assert parse_multi_selection("2 4", 4, [0]) == [1, 3]
    assert parse_multi_selection("1-3,2", 4, [0]) == [0, 1, 2]
    assert parse_multi_selection("1，3", 4, [0]) == [0, 2]

    with pytest.raises(ValueError):
        parse_multi_selection("5", 3, [0])
    with pytest.raises(ValueError):
        parse_multi_selection("3-1", 3, [0])
    with pytest.raises(ValueError):
        parse_multi_selection("abc", 3, [0])


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")
def test_connect_wizard_multi_select_instances(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DSWPILOT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DSWPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DSWPILOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DSWPILOT_SSH_DIR", str(tmp_path / "ssh"))

    fake_pc = tmp_path / "fake_proxyclient"
    fake_pc.write_text("#!/bin/sh\necho 'proxyclient version 1.1.1'\n", encoding="utf-8")
    fake_pc.chmod(0o755)
    monkeypatch.setenv("DSWPILOT_PROXYCLIENT", str(fake_pc))

    config.save_profile(
        config.ProfileConfig(
            name="default",
            region="cn-beijing",
            access_key_id="LTAI5tMultiAK1234",
            access_key_secret="MultiSecret5678",
            workspace_id="100001",
        )
    )

    monkeypatch.setattr(cli.ui, "is_interactive", lambda: True)
    inputs = iter(
        [
            "n",    # Keep existing profile
            "1,2",  # Multi-select both 4090 instances
            "y",    # Generate new ed25519 keypair once
            "",     # Default key path
            "",     # Default comment
            "y",    # Add all selected instances to ~/.ssh/config
            "",     # Default aliases for node A (`GpuNodeA gpunodea`)
            "",     # Default aliases for node B (`GpuNodeB gpunodeb`)
        ]
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(inputs))

    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_caller_identity",
        lambda self: CallerIdentity("123456789", "123456789", "arn:ram::123", "RAMUser"),
    )
    rows = [
        {
            "InstanceId": "dsw-multi001",
            "InstanceName": "GpuNodeA",
            "Status": "Running",
            "UserId": "123456789",
            "WorkspaceId": "100001",
            "RequestedResource": {"GPU": "4", "GPUType": "RTX 4090"},
        },
        {
            "InstanceId": "dsw-multi002",
            "InstanceName": "GpuNodeB",
            "Status": "Running",
            "UserId": "123456789",
            "WorkspaceId": "100001",
            "RequestedResource": {"GPU": "4", "GPUType": "RTX 4090"},
        },
    ]
    by_id = {r["InstanceId"]: r for r in rows}
    monkeypatch.setattr(dsw_api.DswApiClient, "list_instances", lambda self, **kwargs: (rows, 2))
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_instance_verified",
        lambda self, iid, uid, **kwargs: by_id[iid],
    )
    monkeypatch.setattr(wizard, "test_key_auth", lambda **kwargs: (True, "ok"))
    monkeypatch.setattr(
        wizard,
        "probe_instances_tend_concurrent",
        lambda instances, **kwargs: [
            TendNodeReport(
                str(i.get("InstanceName") or i["InstanceId"]),
                str(i["InstanceId"]),
                TendStatusInfo("0.1.1", "IDLE_WATCH", "SAFE", "minimal_cpu", 60, 28740, 28800, 1, 2),
                installed=True,
                running=True,
            )
            for i in instances
        ],
    )

    assert cli.main(["connect", "--no-ssh"]) == 0

    managed = ssh_config.list_managed_hosts(tmp_path / "ssh" / "config")
    assert [m["alias"] for m in managed] == ["gpunodea", "gpunodeb"]
    assert [m["host_patterns"] for m in managed] == ["GpuNodeA gpunodea", "GpuNodeB gpunodeb"]
    assert [m["instance_id"] for m in managed] == ["dsw-multi001", "dsw-multi002"]

    out = capsys.readouterr().out
    assert "配置完成汇总" in out
    assert "ssh GpuNodeA" in out
    assert "ssh gpunodeb" in out
    assert "所有已就绪实例的 tend 均已在运行，未做改动" in out


def test_queue_tend_composes_on_ready_hook() -> None:
    args = cli.parse_cli_argv(
        ["q", "gpu4090", "--tend", "--tend-mode", "gpu_pulse", "--tend-install", "--on-ready", "echo hi"]
    )
    hook = cli._compose_queue_on_ready(args)
    assert hook is not None
    assert "up --mode gpu_pulse --initial-pulse" in hook
    assert "TEND_GITHUB_MIRROR" in hook
    assert "echo hi" in hook


def _setup_saved_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DSWPILOT_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("DSWPILOT_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("DSWPILOT_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("DSWPILOT_SSH_DIR", str(tmp_path / "ssh"))
    fake_pc = tmp_path / "fake_proxyclient"
    fake_pc.write_text("#!/bin/sh\necho 'proxyclient version 1.1.1'\n", encoding="utf-8")
    fake_pc.chmod(0o755)
    monkeypatch.setenv("DSWPILOT_PROXYCLIENT", str(fake_pc))
    config.save_profile(
        config.ProfileConfig(
            name="default",
            region="cn-beijing",
            access_key_id="LTAI5tCliTest1234",
            access_key_secret="CliSecret5678",
            workspace_id="100001",
        )
    )


def test_gpu_cli_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_saved_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_caller_identity",
        lambda self: CallerIdentity("123456", "123456", "arn:ram::123", "RAMUser"),
    )
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "list_instances",
        lambda self, **kwargs: (
            [{"InstanceId": "dsw-gpu1", "InstanceName": "gpu-a", "Status": "Running"}],
            1,
        ),
    )
    monkeypatch.setattr(
        cli,
        "probe_instances_gpus_concurrent",
        lambda *a, **kw: [
            GpuNodeReport(
                "gpu-a",
                "dsw-gpu1",
                [GpuDevice(0, "NVIDIA GeForce RTX 4090", 0, 46068, 0)],
            )
        ],
    )
    assert cli.main(["gpu", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["total_gpus"] == 1
    assert payload["idle_gpus"] == 1
    assert payload["nodes"][0]["name"] == "gpu-a"


def test_tend_status_cli_json_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_saved_env(tmp_path, monkeypatch)
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_caller_identity",
        lambda self: CallerIdentity("123456", "123456", "arn:ram::123", "RAMUser"),
    )
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "list_instances",
        lambda self, **kwargs: (
            [{"InstanceId": "dsw-gpu1", "InstanceName": "gpu-a", "Status": "Running"}],
            1,
        ),
    )
    monkeypatch.setattr(
        cli,
        "probe_instances_tend_concurrent",
        lambda *a, **kw: [
            TendNodeReport(
                "gpu-a",
                "dsw-gpu1",
                TendStatusInfo("0.1.1", "ACTIVE", "SAFE", "minimal_cpu", 60, 28740, 28800, 1, 3),
                installed=True,
                running=True,
            )
        ],
    )
    assert cli.main(["tend", "status", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["running_tend"] == 1
    assert payload["nodes"][0]["tend"]["risk_level"] == "SAFE"


def test_tunnel_cli_rejects_occupied_local_port(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_saved_env(tmp_path, monkeypatch)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        s.listen(1)
        busy_port = s.getsockname()[1]
        rc = cli.main(["tunnel", "gpu-a", str(busy_port)])
    assert rc == 1
    assert "已被占用" in capsys.readouterr().err


def test_ssh_config_list_and_remove_cli(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("DSWPILOT_SSH_DIR", str(tmp_path / "ssh"))
    monkeypatch.setenv("DSWPILOT_STATE_DIR", str(tmp_path / "state"))

    ssh_config.upsert_ssh_host(
        ssh_config.SshHostEntry(
            alias="gpu-a",
            instance_id="dsw-aaa",
            region="cn-beijing",
            proxyclient_bin=tmp_path / "pc",
            cred_path=tmp_path / "cred.json",
        )
    )
    assert cli.main(["ssh-config", "list"]) == 0
    assert "gpu-a" in capsys.readouterr().out

    assert cli.main(["ssh-config", "remove", "gpu-a"]) == 0
    assert ssh_config.list_managed_hosts() == []


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")
def test_connect_wizard_stopped_queue_reports_pubkey_and_tend_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_saved_env(tmp_path, monkeypatch)
    ssh_dir = tmp_path / "ssh"
    ssh_dir.mkdir(mode=0o700)
    (ssh_dir / "config").write_text(
        "Host GpuBoxA\n    HostName dsw-old000\n    User root\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(cli.ui, "is_interactive", lambda: True)
    inputs = iter(
        [
            "n",  # Keep existing profile
            "1",  # Select stopped instance `GpuBoxA`
            "y",  # Generate new ed25519 keypair
            "",   # Default key path
            "",   # Default comment
            "1",  # Start background auto-queue
            "y",  # Auto-ensure SSH key on Running
            "n",  # No OpenAPI key fallback
            "y",  # Auto-enable tend on Running
            "y",  # Configure ~/.ssh/config
            "",   # Accept default `GpuBoxA gpuboxa`
            "1",  # Replace unmanaged `Host GpuBoxA` per diff
        ]
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(inputs))

    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_caller_identity",
        lambda self: CallerIdentity("123456", "123456", "arn:ram::123", "RAMUser"),
    )
    row = {
        "InstanceId": "dsw-stop001",
        "InstanceName": "GpuBoxA",
        "Status": "Stopped",
        "UserId": "123456",
        "WorkspaceId": "100001",
        "RequestedResource": {"GPU": "4", "GPUType": "RTX 4090"},
    }
    monkeypatch.setattr(dsw_api.DswApiClient, "list_instances", lambda self, **kwargs: ([row], 1))
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_instance_verified",
        lambda self, iid, uid, **kwargs: row,
    )
    spawned: dict[str, object] = {}

    def _fake_spawn(**kwargs: object) -> int:
        spawned.update(kwargs)
        return 4242

    monkeypatch.setattr(wizard, "spawn_background_worker", _fake_spawn)

    assert cli.main(["connect", "--no-ssh"]) == 0
    assert spawned.get("ensure_key_path") is not None
    assert spawned.get("on_ready") is not None
    assert "tend" in str(spawned.get("on_ready_summary") or "")

    out = capsys.readouterr().out
    assert "自动检测/发公钥：是" in out
    assert "自动检测/开 tend：是" in out
    assert "unified diff" in out
    assert "-Host GpuBoxA" in out
    assert "+Host GpuBoxA gpuboxa" in out

    cfg_text = (ssh_dir / "config").read_text(encoding="utf-8")
    assert "Host GpuBoxA gpuboxa" in cfg_text
    assert "dsw-old000" not in cfg_text


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")
def test_connect_wizard_upgrades_existing_queue_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _setup_saved_env(tmp_path, monkeypatch)
    monkeypatch.setattr(cli.ui, "is_interactive", lambda: True)
    inputs = iter(
        [
            "n",  # Keep existing profile
            "1",  # Select already-queuing instance
            "y",  # Generate new ed25519 keypair
            "",   # Default key path
            "",   # Default comment
            "y",  # Upgrade existing queue worker
            "y",  # Enable auto-ensure SSH key
            "n",  # No OpenAPI key fallback
            "y",  # Enable auto-tend
            "n",  # Skip ~/.ssh/config
        ]
    )
    monkeypatch.setattr(builtins, "input", lambda _prompt="": next(inputs))
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_caller_identity",
        lambda self: CallerIdentity("123456", "123456", "arn:ram::123", "RAMUser"),
    )
    row = {
        "InstanceId": "dsw-queue001",
        "InstanceName": "GpuBoxQ",
        "Status": "Queuing",
        "UserId": "123456",
        "WorkspaceId": "100001",
        "RequestedResource": {"GPU": "4", "GPUType": "RTX 4090"},
    }
    monkeypatch.setattr(dsw_api.DswApiClient, "list_instances", lambda self, **kwargs: ([row], 1))
    monkeypatch.setattr(
        dsw_api.DswApiClient,
        "get_instance_verified",
        lambda self, iid, uid, **kwargs: row,
    )
    monkeypatch.setattr(
        wizard,
        "read_queue_state",
        lambda _iid: {
            "alive": True,
            "pid": 1111,
            "attempts": 1,
            "started_at": 1700000000.0,
            "ensure_key": "",
            "on_ready": False,
        },
    )
    cancelled: list[str] = []
    monkeypatch.setattr(wizard, "cancel_queue_worker", lambda iid: cancelled.append(iid) or True)
    spawned: dict[str, object] = {}
    monkeypatch.setattr(wizard, "spawn_background_worker", lambda **kw: spawned.update(kw) or 5555)

    assert cli.main(["connect", "--no-ssh"]) == 0
    assert cancelled == ["dsw-queue001"]
    assert spawned.get("ensure_key_path") is not None
    assert spawned.get("on_ready") is not None
    out = capsys.readouterr().out
    assert "已更新后台自动排队配置（云端排队未中断）" in out
    assert "自动检测/发公钥：是" in out
    assert "自动检测/开 tend：是" in out
