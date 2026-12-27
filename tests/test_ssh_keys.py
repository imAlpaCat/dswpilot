"""Unit tests for SSH key discovery, generation, and injection-safe remote scripts."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from dswpilot.errors import SshError
from dswpilot.proxyclient import (
    install_proxyclient,
    parse_official_doc_urls,
    resolve_official_download_url,
)
from dswpilot.ssh_keys import (
    build_remote_install_key_script,
    build_webterminal_paste_command,
    discover_local_keypairs,
    generate_ed25519_keypair,
    validate_public_key_line,
)

SAMPLE_PUB = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl "
    "user@host's $(touch /tmp/should_not_run)"
)


def test_validate_public_key_line_rejects_bad_inputs() -> None:
    key_type, norm, comment = validate_public_key_line(SAMPLE_PUB)
    assert key_type == "ssh-ed25519"
    assert norm == SAMPLE_PUB
    assert "user@host's" in comment

    with pytest.raises(SshError):
        validate_public_key_line("ssh-ed25519 AAAABBBB\nssh-ed25519 CCCCDDDD")
    with pytest.raises(SshError):
        validate_public_key_line("unknown-type AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl")
    with pytest.raises(SshError):
        validate_public_key_line("ssh-ed25519 short")


def test_remote_install_script_is_idempotent_and_injection_safe(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    script = build_remote_install_key_script(SAMPLE_PUB)

    env = dict(os.environ, HOME=str(fake_home))
    r1 = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    r2 = subprocess.run(["bash", "-c", script], env=env, capture_output=True, text=True, check=True)
    assert "DSWPILOT_KEY_OK:ADDED" in r1.stdout
    assert "DSWPILOT_KEY_OK:ALREADY_PRESENT" in r2.stdout

    auth_keys = fake_home / ".ssh" / "authorized_keys"
    assert stat.S_IMODE((fake_home / ".ssh").stat().st_mode) == 0o700
    assert stat.S_IMODE(auth_keys.stat().st_mode) == 0o600
    lines = auth_keys.read_text(encoding="utf-8").splitlines()
    assert lines == [SAMPLE_PUB]
    assert not Path("/tmp/should_not_run").exists()

    # Also verify appending when existing authorized_keys lacks a trailing newline.
    existing_key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB old@host"
    auth_keys.write_text(existing_key, encoding="utf-8")  # intentionally no trailing \n
    subprocess.run(["bash", "-c", script], env=env, check=True)
    assert auth_keys.read_text(encoding="utf-8").splitlines() == [existing_key, SAMPLE_PUB]

    # Also verify WebTerminal one-liner executes cleanly and stays idempotent.
    wt_cmd = build_webterminal_paste_command(SAMPLE_PUB)
    subprocess.run(["bash", "-c", wt_cmd], env=env, check=True)
    assert auth_keys.read_text(encoding="utf-8").splitlines() == [existing_key, SAMPLE_PUB]


def test_install_proxyclient_rejects_plaintext_http() -> None:
    with pytest.raises(SshError, match="http://"):
        install_proxyclient("http://example.com/proxyclient")


def test_parse_and_resolve_official_proxyclient_urls() -> None:
    sample_html = (
        '<a href="https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20221031/sbig/proxyclient">Linux X86 64<span></span>版本</a>'
        '<a href="https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20221031/vcbz/proxyclient">Mac X86 64版本</a>'
        '<a href="https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20250721/yymvxh/proxyclient">MAC_RAM64</a>'
        '<a href="https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20230529/iwcp/proxyclient.exe">Windows X86 64版本</a>'
    )
    parsed = parse_official_doc_urls(sample_html)
    assert parsed["linux/amd64"].endswith("/sbig/proxyclient")
    assert parsed["darwin/amd64"].endswith("/vcbz/proxyclient")
    assert parsed["darwin/arm64"].endswith("/yymvxh/proxyclient")
    assert parsed["windows/amd64"].endswith("/iwcp/proxyclient.exe")

    url, src = resolve_official_download_url("linux/amd64", fetch_doc=False)
    assert url is not None and url.startswith("https://help-static-aliyun-doc.aliyuncs.com/")
    assert src == "builtin"

    missing_url, missing_src = resolve_official_download_url("linux/riscv64", fetch_doc=False)
    assert missing_url is None and missing_src == "unsupported"


@pytest.mark.skipif(shutil.which("ssh-keygen") is None, reason="ssh-keygen not installed")
def test_generate_and_discover_ed25519_keypair(tmp_path: Path) -> None:
    ssh_root = tmp_path / "ssh"
    key_path = ssh_root / "id_ed25519_test"
    kp = generate_ed25519_keypair(key_path, comment="unit-test")

    assert kp.private_key == key_path.resolve()
    assert kp.key_type == "ssh-ed25519"
    assert stat.S_IMODE(kp.private_key.stat().st_mode) == 0o600

    # Refuses to overwrite existing key.
    with pytest.raises(SshError, match="Refusing to overwrite"):
        generate_ed25519_keypair(key_path)

    # Create a broken .pub without private key; discovery should skip it.
    (ssh_root / "orphan.pub").write_text(SAMPLE_PUB + "\n", encoding="utf-8")

    found = discover_local_keypairs(ssh_root)
    assert len(found) == 1
    assert found[0].private_key == kp.private_key
