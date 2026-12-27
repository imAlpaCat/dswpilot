"""Unit tests for idempotent ~/.ssh/config management."""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from dswpilot.errors import SshError
from dswpilot.ssh_config import (
    SshHostEntry,
    apply_ssh_config_plan,
    find_matching_hosts,
    has_unmanaged_host,
    list_managed_hosts,
    parse_aliases_input,
    plan_ssh_host_change,
    remove_ssh_host,
    suggest_alias,
    suggest_aliases,
    upsert_ssh_host,
    validate_alias,
)


def _sample_entry(tmp_path: Path, alias: str = "gpu4090-a", iid: str = "dsw-aaa111") -> SshHostEntry:
    return SshHostEntry(
        alias=alias,
        instance_id=iid,
        region="cn-beijing",
        proxyclient_bin=tmp_path / "proxyclient",
        cred_path=tmp_path / "proxyclient.default.json",
        identity_file=tmp_path / "id_ed25519",
        known_hosts=tmp_path / "known_hosts",
    )


def test_upsert_preserves_user_blocks_and_is_idempotent(tmp_path: Path) -> None:
    cfg = tmp_path / "ssh" / "config"
    cfg.parent.mkdir(mode=0o700)
    cfg.write_text("Host bastion\n    HostName 10.0.0.1\n    User alice\n", encoding="utf-8")

    entry1 = _sample_entry(tmp_path, alias="gpu4090-a", iid="dsw-aaa111")
    action1, backup1 = upsert_ssh_host(entry1, config_path=cfg)
    assert action1 == "created"
    assert backup1 is not None and backup1.is_file()
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600
    assert stat.S_IMODE(backup1.stat().st_mode) == 0o600

    # Update same alias with a new instance ID — should replace in place, not duplicate.
    entry2 = _sample_entry(tmp_path, alias="gpu4090-a", iid="dsw-bbb222")
    action2, _ = upsert_ssh_host(entry2, config_path=cfg)
    assert action2 == "updated"

    text = cfg.read_text(encoding="utf-8")
    assert "Host bastion" in text
    assert text.count("# >>> dswpilot managed: gpu4090-a >>>") == 1
    assert "HostName dsw-bbb222" in text
    assert "dsw-aaa111" not in text
    assert "env -u http_proxy -u https_proxy" in text

    managed = list_managed_hosts(cfg)
    assert len(managed) == 1
    assert managed[0]["alias"] == "gpu4090-a"
    assert managed[0]["instance_id"] == "dsw-bbb222"
    assert managed[0]["region"] == "cn-beijing"


def test_remove_keeps_other_entries_intact(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.write_text("Host dev\n    HostName 1.2.3.4\n", encoding="utf-8")
    upsert_ssh_host(_sample_entry(tmp_path, "node1", "dsw-111"), config_path=cfg)
    upsert_ssh_host(_sample_entry(tmp_path, "node2", "dsw-222"), config_path=cfg)

    removed, _ = remove_ssh_host("node1", config_path=cfg)
    assert removed is True
    assert [m["alias"] for m in list_managed_hosts(cfg)] == ["node2"]
    assert "Host dev" in cfg.read_text(encoding="utf-8")


def test_unmanaged_conflict_and_alias_validation(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.write_text("Host mybox other\n    HostName 1.2.3.4\n", encoding="utf-8")
    assert has_unmanaged_host("mybox", cfg) is True
    assert has_unmanaged_host("fresh", cfg) is False

    upsert_ssh_host(_sample_entry(tmp_path, "managed1", "dsw-111"), config_path=cfg)
    assert has_unmanaged_host("managed1", cfg) is False

    assert suggest_alias("MyGPU 4090!", "dsw-abc") == "mygpu-4090"
    with pytest.raises(SshError):
        validate_alias("bad host*")
    with pytest.raises(SshError):
        validate_alias("bad\nHost evil")


def test_ssh_config_handles_spaces_percent_and_host_equals(tmp_path: Path) -> None:
    cfg = tmp_path / "config"
    cfg.write_text("Host=existing\n    HostName 10.0.0.2\n", encoding="utf-8")
    assert has_unmanaged_host("existing", cfg) is True

    spaced_dir = tmp_path / "dir with space %100"
    spaced_dir.mkdir()
    entry = SshHostEntry(
        alias="gpu-space",
        instance_id="dsw-space123",
        region="cn-beijing",
        proxyclient_bin=spaced_dir / "proxyclient",
        cred_path=spaced_dir / "cred.json",
        identity_file=spaced_dir / "id_ed25519",
        known_hosts=spaced_dir / "known_hosts",
    )
    action, _ = upsert_ssh_host(entry, config_path=cfg)
    assert action == "created"
    # Identical re-run is a true no-op (`unchanged`).
    action2, backup2 = upsert_ssh_host(entry, config_path=cfg)
    assert action2 == "unchanged"
    assert backup2 is None
    # Updating instance_id replaces in place with unusual paths intact.
    entry_v2 = SshHostEntry(
        alias="gpu-space",
        instance_id="dsw-space456",
        region="cn-beijing",
        proxyclient_bin=spaced_dir / "proxyclient",
        cred_path=spaced_dir / "cred.json",
        identity_file=spaced_dir / "id_ed25519",
        known_hosts=spaced_dir / "known_hosts",
    )
    action3, _ = upsert_ssh_host(entry_v2, config_path=cfg)
    assert action3 == "updated"
    text = cfg.read_text(encoding="utf-8")
    assert "%%100" in text
    assert 'IdentityFile "' in text
    assert "dsw-space456" in text

    with pytest.raises(SshError):
        upsert_ssh_host(
            SshHostEntry(
                alias="baduser",
                instance_id="dsw-abc123",
                region="cn-beijing",
                proxyclient_bin=tmp_path / "pc",
                cred_path=tmp_path / "cred.json",
                user="root\nProxyCommand evil",
            ),
            config_path=cfg,
        )


def test_dual_aliases_case_insensitive_conflict_and_diff_replace(tmp_path: Path) -> None:
    assert suggest_aliases("GpuBoxA", "dsw-111") == ("GpuBoxA", "gpuboxa")
    assert suggest_aliases("gpu-a", "dsw-111") == ("gpu-a",)
    assert suggest_aliases("MyGPU 4090!", "dsw-abc") == ("MyGPU-4090", "mygpu-4090")
    assert parse_aliases_input("FooBar", include_lowercase=True) == ("FooBar", "foobar")
    assert parse_aliases_input("GpuBoxA gpuboxa", include_lowercase=True) == ("GpuBoxA", "gpuboxa")

    cfg = tmp_path / "config"
    cfg.write_text(
        "Host bastion\n"
        "    HostName 10.0.0.1\n\n"
        "Host GpuBoxA\n"
        "    HostName dsw-old111\n"
        "    User root\n\n"
        "Host GpuBoxB otherbox\n"
        "    HostName dsw-old222\n"
        "    User root\n",
        encoding="utf-8",
    )

    # Case-insensitive match detects `Host GpuBoxA` when searching for `gpuboxa`.
    assert has_unmanaged_host("gpuboxa", cfg) is True
    hits = find_matching_hosts(["gpuboxa"], config_path=cfg)
    assert len(hits) == 1
    assert hits[0].managed is False
    assert hits[0].tokens == ("GpuBoxA",)
    assert hits[0].start_line == 4

    entry = SshHostEntry(
        alias="gpuboxa",
        host_aliases=("GpuBoxA", "gpuboxa"),
        instance_id="dsw-new111",
        region="cn-beijing",
        proxyclient_bin=tmp_path / "proxyclient",
        cred_path=tmp_path / "proxyclient.default.toml",
        identity_file=tmp_path / "id_ed25519",
        known_hosts=tmp_path / "known_hosts",
    )
    plan = plan_ssh_host_change(entry, replace_unmanaged=True, config_path=cfg)
    assert plan.action == "replaced"
    assert len(plan.unmanaged_matches) == 1
    diff_text = "\n".join(plan.diff_lines)
    assert "-Host GpuBoxA" in diff_text
    assert "+Host GpuBoxA gpuboxa" in diff_text
    assert "+    HostName dsw-new111" in diff_text

    op, backup = apply_ssh_config_plan(plan, config_path=cfg)
    assert op == "replaced"
    assert backup is not None and backup.is_file()
    new_text = cfg.read_text(encoding="utf-8")
    assert "Host bastion" in new_text
    assert "Host GpuBoxA gpuboxa" in new_text
    assert "dsw-old111" not in new_text

    # Replacing a host from a multi-host unmanaged block preserves the sibling host (`otherbox`).
    entry2 = SshHostEntry(
        alias="gpuboxb",
        host_aliases=("GpuBoxB", "gpuboxb"),
        instance_id="dsw-new222",
        region="cn-beijing",
        proxyclient_bin=tmp_path / "proxyclient",
        cred_path=tmp_path / "proxyclient.default.toml",
        identity_file=tmp_path / "id_ed25519",
        known_hosts=tmp_path / "known_hosts",
    )
    plan2 = plan_ssh_host_change(entry2, replace_unmanaged=True, config_path=cfg)
    assert plan2.action == "replaced"
    apply_ssh_config_plan(plan2, config_path=cfg)
    final_text = cfg.read_text(encoding="utf-8")
    assert "Host otherbox\n" in final_text
    assert "Host GpuBoxB gpuboxb\n" in final_text

    # Case-insensitive removal by original-case alias removes the managed block.
    removed, _ = remove_ssh_host("GpuBoxA", config_path=cfg)
    assert removed is True
    assert [m["alias"] for m in list_managed_hosts(cfg)] == ["gpuboxb"]
