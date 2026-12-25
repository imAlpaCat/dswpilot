"""Unit tests for idempotent ~/.ssh/config management."""
from __future__ import annotations

import stat
from pathlib import Path

import pytest

from dswpilot.errors import SshError
from dswpilot.ssh_config import (
    SshHostEntry,
    has_unmanaged_host,
    list_managed_hosts,
    remove_ssh_host,
    suggest_alias,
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
    # Second update exercises lambda-based re.sub even with unusual paths.
    action2, _ = upsert_ssh_host(entry, config_path=cfg)
    assert action2 == "updated"
    text = cfg.read_text(encoding="utf-8")
    assert "%%100" in text
    assert 'IdentityFile "' in text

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
