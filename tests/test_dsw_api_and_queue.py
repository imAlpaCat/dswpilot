"""Unit tests for DswApiClient safety boundaries and QueueTracker state machine."""
from __future__ import annotations

import json
from typing import Any

import pytest

from dswpilot.config import ProfileConfig
from dswpilot.dsw_api import (
    DswApiClient,
    describe_instance_spec,
    select_instance_from_rows,
)
from dswpilot.errors import FatalApiError
from dswpilot.queue_engine import (
    BACKOFF_STEPS,
    HEARTBEAT_INTERVAL_SECS,
    QueueTracker,
    build_webhook_payload,
    format_duration,
    redact_url,
    resolve_worker_launch_prefix,
    run_post_ready_ensure_key,
)


def _dummy_profile() -> ProfileConfig:
    return ProfileConfig(
        name="default",
        region="cn-beijing",
        access_key_id="LTAI5tDummyKey",
        access_key_secret="DummySecret",
        workspace_id="100001",
    )


def test_select_instance_priority_and_ambiguity() -> None:
    rows = [
        {"InstanceId": "dsw-111", "InstanceName": "GpuNodeA"},
        {"InstanceId": "dsw-222", "InstanceName": "GpuNodeB"},
        {"InstanceId": "dsw-333", "InstanceName": "dup"},
        {"InstanceId": "dsw-444", "InstanceName": "dup"},
    ]
    assert select_instance_from_rows("dsw-111", rows)["InstanceName"] == "GpuNodeA"
    assert select_instance_from_rows("gpunodea", rows)["InstanceId"] == "dsw-111"
    with pytest.raises(FatalApiError, match="Multiple instances"):
        select_instance_from_rows("dup", rows)
    with pytest.raises(FatalApiError, match="not found"):
        select_instance_from_rows("missing", rows)


def test_owner_and_workspace_verification(monkeypatch: pytest.MonkeyPatch) -> None:
    client = DswApiClient(_dummy_profile())
    monkeypatch.setattr(
        client,
        "get_instance",
        lambda iid: {
            "InstanceId": iid,
            "UserId": "999999",
            "WorkspaceId": "100001",
            "Status": "Running",
        },
    )
    with pytest.raises(FatalApiError, match="not owned"):
        client.get_instance_verified("dsw-111", owner_uid="111111")

    ok_info = client.get_instance_verified("dsw-111", owner_uid="999999")
    assert ok_info["Status"] == "Running"


def test_update_instance_ssh_public_key_preserves_vpc_and_other_forwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = DswApiClient(_dummy_profile())
    captured: dict[str, Any] = {}

    def fake_request(_self: Any, **kwargs: Any) -> dict[str, Any]:
        captured.update(kwargs)
        return {"Success": True, "InstanceId": "dsw-111"}

    monkeypatch.setattr(type(client.v3), "request", fake_request)
    current = {
        "InstanceId": "dsw-111",
        "UserVpc": {
            "VpcId": "vpc-123",
            "VSwitchId": "vsw-456",
            "SecurityGroupId": "sg-789",
            "ForwardInfos": [
                {"Enable": True, "ForwardPort": "8888", "ExternalPort": "8888", "AccessType": ["Intranet"]},
                {
                    "Enable": True,
                    "ForwardPort": "22",
                    "ExternalPort": "1024",
                    "SSHPublicKey": "old",
                    "ConnectInfo": {"Phase": "Ready"},
                },
            ],
        },
    }
    client.update_instance_ssh_public_key("dsw-111", "ssh-ed25519 AAAA_NEW", current_info=current)
    assert captured["method"] == "PUT"
    assert captured["path"] == "/api/v2/instances/dsw-111"
    vpc = captured["json_body"]["UserVpc"]
    assert vpc["VpcId"] == "vpc-123"
    assert vpc["VSwitchId"] == "vsw-456"
    forwards = vpc["ForwardInfos"]
    assert len(forwards) == 2
    assert forwards[0]["AccessType"] == ["Intranet"]
    assert forwards[1]["ForwardPort"] == "22"
    assert forwards[1]["SSHPublicKey"] == "ssh-ed25519 AAAA_NEW"
    assert "ConnectInfo" not in forwards[1]


def test_describe_instance_spec() -> None:
    assert (
        describe_instance_spec({"RequestedResource": {"GPU": "4", "GPUType": "RTX 4090"}})
        == "4x RTX 4090"
    )
    assert (
        describe_instance_spec(
            {"RequestedResource": {"GPU": "4", "GPUType": "GeForce-4090", "CPU": "56", "Memory": "400GB"}}
        )
        == "4x GeForce-4090 (56C/400G)"
    )
    assert (
        describe_instance_spec(
            {"RequestedResource": {"GPU": "4", "CPU": "56", "Memory": "400GB"}}
        )
        == "4 GPU (56C/400G)"
    )
    assert describe_instance_spec({"RequestedResource": {"GPU": "2"}}) == "2 GPU"
    assert describe_instance_spec({"EcsSpec": "ecs.gn7i-c8g1.2xlarge"}) == "ecs.gn7i-c8g1.2xlarge"


def test_queue_tracker_full_lifecycle_and_backoff_escalation() -> None:
    t = QueueTracker(interval_secs=60, max_hours=2.0, started_at=1000.0, last_log_at=1000.0)

    # Attempt 1 -> rapid failure within 120s -> 60s backoff
    act, _, _ = t.decide_on_status("Stopped", 1000.0)
    assert act == "start" and t.attempts == 1
    act, sleep_s, _ = t.decide_on_status("Failed", 1060.0)
    assert act == "wait" and sleep_s == BACKOFF_STEPS[0] and t.rapid_fail_streak == 1

    # After 60s backoff sleep (t=1120), re-submit StartInstance WITHOUT clearing streak
    act, _, _ = t.decide_on_status("Failed", 1120.0)
    assert act == "start" and t.attempts == 2 and t.rapid_fail_streak == 1

    # Attempt 2 fails rapidly -> escalates to 120s
    act, sleep_s, _ = t.decide_on_status("Failed", 1180.0)
    assert act == "wait" and sleep_s == BACKOFF_STEPS[1] and t.rapid_fail_streak == 2

    # Attempt 3 fails rapidly -> escalates to 300s
    act, _, _ = t.decide_on_status("Failed", 1300.0)
    assert act == "start" and t.attempts == 3
    act, sleep_s, _ = t.decide_on_status("Failed", 1360.0)
    assert act == "wait" and sleep_s == BACKOFF_STEPS[2] and t.rapid_fail_streak == 3

    # Attempt 4 fails rapidly -> escalates to 600s
    act, _, _ = t.decide_on_status("Failed", 1660.0)
    assert act == "start" and t.attempts == 4
    act, sleep_s, _ = t.decide_on_status("Failed", 1720.0)
    assert act == "wait" and sleep_s == BACKOFF_STEPS[3] and t.rapid_fail_streak == 4

    # Enters Queuing and stays stable >= 180s -> resets rapid_fail_streak
    act, _, msg = t.decide_on_status("Queuing", 2400.0)
    assert act == "wait" and msg is not None
    act, _, _ = t.decide_on_status("Queuing", 2600.0)
    assert t.rapid_fail_streak == 0

    # Heartbeat after 15 minutes
    act, _, hb = t.decide_on_status("Queuing", 2400.0 + HEARTBEAT_INTERVAL_SECS + 10)
    assert act == "wait" and hb is not None and "Heartbeat" in hb

    # Running -> done
    act, sleep_s, done_msg = t.decide_on_status("Running", 3600.0)
    assert act == "done" and sleep_s == 0 and done_msg is not None

    # Max hours check
    assert t.is_expired(1000.0 + 7200.0) is True
    assert format_duration(3720) == "1h 2m"


def test_resolve_worker_launch_prefix_handles_renamed_zipapp(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    import zipfile

    renamed_zipapp = tmp_path / "dswpilot"
    with zipfile.ZipFile(renamed_zipapp, "w") as zf:
        zf.writestr("__main__.py", "print('ok')\n")
    monkeypatch.setattr(sys, "argv", [str(renamed_zipapp)])
    prefix = resolve_worker_launch_prefix()
    assert prefix == [sys.executable, str(renamed_zipapp.resolve())]


def test_webhook_redaction_and_formats() -> None:
    assert redact_url("https://open.feishu.cn/open-apis/bot/v2/hook/abcdef123456?sign=xyz") == (
        "https://open.feishu.cn/open-apis/bot/v2/hook/***?***"
    )
    feishu = json.loads(
        build_webhook_payload("https://open.feishu.cn/open-apis/bot/v2/hook/abc", "running", "gpu1", "ready")
    )
    assert feishu["msg_type"] == "text"
    ding = json.loads(
        build_webhook_payload("https://oapi.dingtalk.com/robot/send?access_token=abc", "running", "gpu1", "ready")
    )
    assert ding["msgtype"] == "text"


def test_post_ready_ensure_key_detects_existing_and_bootstraps_missing(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from dswpilot import queue_engine
    from dswpilot.ssh_keys import KeyPairInfo

    p = Path(tmp_path)
    monkeypatch.setenv("DSWPILOT_CONFIG_DIR", str(p / "cfg"))
    fake_pc = p / "proxyclient"
    fake_pc.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    fake_pc.chmod(0o755)
    monkeypatch.setenv("DSWPILOT_PROXYCLIENT", str(fake_pc))

    pub_line = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl target@host"
    target_priv = p / "id_target"
    target_pub = p / "id_target.pub"
    target_priv.write_text("PRIVATE", encoding="utf-8")
    target_pub.write_text(pub_line + "\n", encoding="utf-8")

    boot_priv = p / "id_boot"
    boot_pub = p / "id_boot.pub"
    boot_priv.write_text("PRIVATE", encoding="utf-8")
    boot_pub.write_text(pub_line.replace("target@host", "boot@host") + "\n", encoding="utf-8")

    profile = _dummy_profile()
    client = DswApiClient(profile)

    # Case 1: remote already accepts target key -> no modification.
    monkeypatch.setattr(queue_engine, "test_key_auth", lambda **kw: (True, "ok"))
    ok1, msg1 = run_post_ready_ensure_key(profile, client, "dsw-111", "123", target_priv)
    assert ok1 is True
    assert "未做修改" in msg1

    # Case 2: target key denied initially -> auto-pushes via another local bootstrap key -> succeeds.
    auth_calls = {"n": 0}

    def fake_auth(**kw: Any) -> tuple[bool, str]:
        auth_calls["n"] += 1
        if auth_calls["n"] == 1:
            return False, "root@dsw-111: Permission denied (publickey)."
        return True, "ok"

    monkeypatch.setattr(queue_engine, "test_key_auth", fake_auth)
    monkeypatch.setattr(
        queue_engine,
        "discover_local_keypairs",
        lambda: [
            KeyPairInfo(boot_priv.resolve(), boot_pub.resolve(), "ssh-ed25519", pub_line, "boot@host"),
            KeyPairInfo(target_priv.resolve(), target_pub.resolve(), "ssh-ed25519", pub_line, "target@host"),
        ],
    )
    pushed_with: list[Path | None] = []

    def fake_install(**kw: Any) -> tuple[bool, str]:
        pushed_with.append(kw.get("bootstrap_identity_file"))
        return True, "added"

    monkeypatch.setattr(queue_engine, "install_key_via_ssh", fake_install)
    ok2, msg2 = run_post_ready_ensure_key(profile, client, "dsw-111", "123", target_priv)
    assert ok2 is True
    assert "自动无损追加公钥" in msg2
    assert pushed_with == [boot_priv.resolve()]
