"""Local SSH key discovery, generation, and safe remote authorized_keys provisioning."""
from __future__ import annotations

import base64
import os
import re
import shlex
import subprocess
from dataclasses import dataclass
from pathlib import Path

from dswpilot.errors import SshError
from dswpilot.paths import ssh_dir
from dswpilot.proxyclient import build_ssh_argv

_VALID_KEY_TYPES = (
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
)
_B64_RE = re.compile(r"^[A-Za-z0-9+/=]+$")


@dataclass(frozen=True)
class KeyPairInfo:
    private_key: Path
    public_key: Path
    key_type: str
    public_key_line: str
    comment: str

    @property
    def label(self) -> str:
        name = self.private_key.name
        suffix = f" ({self.comment})" if self.comment else ""
        return f"{name} [{self.key_type}]{suffix}"


def validate_public_key_line(raw: str) -> tuple[str, str, str]:
    """Validate and normalize a single OpenSSH public key line.

    Returns (key_type, normalized_line, comment).
    """
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if len(lines) != 1:
        raise SshError("Public key must contain exactly one non-empty line.")
    line = lines[0]
    parts = line.split(None, 2)
    if len(parts) < 2:
        raise SshError("Malformed OpenSSH public key (expected '<type> <base64> [comment]').")
    key_type, key_blob = parts[0], parts[1]
    comment = parts[2].strip() if len(parts) == 3 else ""
    if key_type not in _VALID_KEY_TYPES:
        raise SshError(f"Unsupported SSH public key type: {key_type}")
    if len(key_blob) < 32 or not _B64_RE.fullmatch(key_blob):
        raise SshError("Malformed base64 payload in SSH public key.")
    normalized = f"{key_type} {key_blob}" + (f" {comment}" if comment else "")
    return key_type, normalized, comment


def load_keypair_from_private(private_key_path: Path) -> KeyPairInfo:
    priv = private_key_path.expanduser()
    pub = Path(f"{priv}.pub")
    if not priv.is_file():
        raise SshError(f"Private key not found: {priv}")
    if not pub.is_file():
        raise SshError(f"Matching public key not found: {pub}")
    key_type, line, comment = validate_public_key_line(pub.read_text(encoding="utf-8"))
    return KeyPairInfo(
        private_key=priv.resolve(),
        public_key=pub.resolve(),
        key_type=key_type,
        public_key_line=line,
        comment=comment,
    )


def discover_local_keypairs(base_dir: Path | None = None) -> list[KeyPairInfo]:
    """Find valid SSH keypairs (matching private + .pub) in ~/.ssh and one nested level."""
    root = (base_dir or ssh_dir()).expanduser()
    if not root.is_dir():
        return []

    pub_files: list[Path] = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return []

    for entry in entries:
        if entry.is_file() and entry.name.endswith(".pub"):
            pub_files.append(entry)
        elif entry.is_dir():
            try:
                for nested in sorted(entry.iterdir()):
                    if nested.is_file() and nested.name.endswith(".pub"):
                        pub_files.append(nested)
            except OSError:
                continue

    keypairs: list[KeyPairInfo] = []
    for pub in pub_files:
        priv = pub.with_suffix("")
        if not priv.is_file():
            continue
        try:
            key_type, line, comment = validate_public_key_line(pub.read_text(encoding="utf-8"))
        except (OSError, SshError):
            continue
        keypairs.append(
            KeyPairInfo(
                private_key=priv.resolve(),
                public_key=pub.resolve(),
                key_type=key_type,
                public_key_line=line,
                comment=comment,
            )
        )
    return keypairs


def generate_ed25519_keypair(
    private_key_path: Path,
    *,
    comment: str = "dswpilot",
    passphrase: str = "",
) -> KeyPairInfo:
    """Create a fresh ed25519 keypair without overwriting existing files."""
    priv = private_key_path.expanduser()
    pub = Path(f"{priv}.pub")
    if priv.exists() or pub.exists():
        raise SshError(f"Refusing to overwrite existing key files at {priv}")
    priv.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(priv.parent, 0o700)

    res = subprocess.run(
        ["ssh-keygen", "-t", "ed25519", "-C", comment, "-N", passphrase, "-f", str(priv)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0:
        err = (res.stderr or res.stdout).strip()
        raise SshError(f"ssh-keygen failed: {err}")
    os.chmod(priv, 0o600)
    os.chmod(pub, 0o644)
    return load_keypair_from_private(priv)


def build_remote_install_key_script(public_key_line: str) -> str:
    """Build a shell-injection-safe remote command to idempotently add a public key."""
    _, normalized, _ = validate_public_key_line(public_key_line)
    b64 = base64.b64encode(normalized.encode("utf-8")).decode("ascii")
    return (
        "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
        f"KEY=$(printf '%s' {shlex.quote(b64)} | base64 -d) && "
        "touch ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys && "
        'if grep -qxF -- "$KEY" ~/.ssh/authorized_keys; then '
        "echo DSWPILOT_KEY_OK:ALREADY_PRESENT; "
        "else "
        '[ ! -s ~/.ssh/authorized_keys ] || [ "$(tail -c1 ~/.ssh/authorized_keys | wc -l)" -eq 1 ] || printf "\\n" >> ~/.ssh/authorized_keys; '
        'printf \'%s\\n\' "$KEY" >> ~/.ssh/authorized_keys && echo DSWPILOT_KEY_OK:ADDED; '
        "fi"
    )


def build_webterminal_paste_command(public_key_line: str) -> str:
    """Build a concise, human-readable one-liner for pasting into PAI-DSW WebTerminal."""
    _, normalized, _ = validate_public_key_line(public_key_line)
    quoted = shlex.quote(normalized)
    return (
        f"mkdir -p ~/.ssh && chmod 700 ~/.ssh && touch ~/.ssh/authorized_keys && "
        f"chmod 600 ~/.ssh/authorized_keys && "
        f"(grep -qxF -- {quoted} ~/.ssh/authorized_keys || "
        f"{{ [ ! -s ~/.ssh/authorized_keys ] || [ \"$(tail -c1 ~/.ssh/authorized_keys | wc -l)\" -eq 1 ] || printf '\\n' >> ~/.ssh/authorized_keys; "
        f"printf '%s\\n' {quoted} >> ~/.ssh/authorized_keys; }})"
    )


def test_key_auth(
    *,
    proxyclient_bin: Path,
    region: str,
    instance_id: str,
    cred_path: Path,
    identity_file: Path,
    user: str = "root",
    timeout: int = 20,
) -> tuple[bool, str]:
    """Test whether non-interactive public-key SSH succeeds against the target instance."""
    argv = build_ssh_argv(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        identity_file=identity_file,
        user=user,
        batch=True,
        strict_host_key="accept-new",
        connect_timeout=min(15, timeout),
        remote_cmd="echo DSWPILOT_AUTH_OK",
    )
    try:
        res = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return False, f"SSH authentication test timed out after {timeout}s."
    except OSError as exc:
        return False, f"Failed to execute ssh: {exc}"

    if res.returncode == 0 and "DSWPILOT_AUTH_OK" in res.stdout:
        return True, "ok"
    detail = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
    first_line = detail.splitlines()[-1] if detail else f"exit code {res.returncode}"
    return False, first_line


def install_key_via_ssh(
    *,
    proxyclient_bin: Path,
    region: str,
    instance_id: str,
    cred_path: Path,
    public_key_line: str,
    bootstrap_identity_file: Path | None = None,
    user: str = "root",
    interactive: bool = True,
) -> tuple[bool, str]:
    """Push a public key to remote ~/.ssh/authorized_keys over an existing SSH auth path.

    If `bootstrap_identity_file` is provided, uses that existing key non-interactively;
    otherwise allows interactive SSH authentication (e.g. password or ssh-agent).
    """
    script = build_remote_install_key_script(public_key_line)
    argv = build_ssh_argv(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        identity_file=bootstrap_identity_file,
        user=user,
        batch=not interactive,
        strict_host_key="accept-new",
        remote_cmd=script,
    )
    try:
        if interactive:
            res_i = subprocess.run(argv, check=False)
            if res_i.returncode == 0:
                return True, "updated"
            return False, f"SSH key push exited with status {res_i.returncode}."
        res_b = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if res_b.returncode == 0 and "DSWPILOT_KEY_OK:ALREADY_PRESENT" in res_b.stdout:
            return True, "already_present"
        if res_b.returncode == 0 and (
            "DSWPILOT_KEY_OK:ADDED" in res_b.stdout or "DSWPILOT_KEY_OK" in res_b.stdout
        ):
            return True, "added"
        msg = (res_b.stderr or res_b.stdout or f"exit code {res_b.returncode}").strip()
        return False, msg.splitlines()[-1] if msg else f"exit code {res_b.returncode}"
    except subprocess.TimeoutExpired:
        return False, "Remote key installation timed out."
    except OSError as exc:
        return False, f"Failed to run ssh: {exc}"
