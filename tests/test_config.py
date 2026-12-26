"""Unit tests for profile storage and synchronized 0600 proxyclient credentials."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from dswpilot.config import (
    ProfileConfig,
    list_profiles,
    load_profile,
    mask_access_key,
    save_profile,
)
from dswpilot.errors import ConfigError


def test_save_and_load_profile_with_proxyclient_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DSWPILOT_CONFIG_DIR", str(tmp_path / "cfg"))
    prof = ProfileConfig(
        name="work",
        region="cn-beijing",
        access_key_id="LTAI5tExampleKey1234",
        access_key_secret="SuperSecretValue5678",
        workspace_id="123456",
        workspace_name="gpu-team",
    )
    cfg_path, cred_path = save_profile(prof)

    assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
    assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600

    # Verify official Aliyun proxyclient TOML schema (`proxyclient connect` parses TOML).
    pc_text = cred_path.read_text(encoding="utf-8")
    assert cred_path.name == "proxyclient.work.toml"
    assert 'accesskeyid = "LTAI5tExampleKey1234"' in pc_text
    assert 'accesskeysecret = "SuperSecretValue5678"' in pc_text
    assert 'regionid = "cn-beijing"' in pc_text
    assert 'ststoken = ""' in pc_text

    loaded = load_profile()
    assert loaded == prof
    current, names = list_profiles()
    assert current == "work"
    assert names == ["work"]


def test_insecure_permissions_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("DSWPILOT_CONFIG_DIR", str(tmp_path / "cfg"))
    prof = ProfileConfig(
        name="default",
        region="cn-shanghai",
        access_key_id="LTAI5tExampleKey1234",
        access_key_secret="SuperSecretValue5678",
    )
    cfg_path, _ = save_profile(prof)
    os.chmod(cfg_path, 0o644)
    with pytest.raises(ConfigError, match="Insecure permissions"):
        load_profile()


def test_mask_access_key() -> None:
    assert mask_access_key("LTAI5tABCDEF1234") == "LTAI****1234"
    assert mask_access_key("short") == "*****"
