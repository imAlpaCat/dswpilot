"""Aliyun PAI-DSW official proxyclient discovery, installation, and SSH command builder."""
from __future__ import annotations

import http.client
import os
import platform
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from dswpilot import __version__
from dswpilot.errors import SshError
from dswpilot.paths import known_hosts_file, managed_proxyclient_path, ssh_dir

ENV_PROXY_VARS: tuple[str, ...] = (
    "http_proxy",
    "https_proxy",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "all_proxy",
)

OFFICIAL_DOC_URL = "https://help.aliyun.com/zh/pai/connect-to-a-dsw-instance-over-ssh"

# Official download links extracted from Alibaba Cloud's PAI-DSW SSH documentation.
OFFICIAL_DOWNLOAD_URLS: dict[str, str] = {
    "linux/amd64": (
        "https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20221031/sbig/proxyclient"
    ),
    "darwin/amd64": (
        "https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20221031/vcbz/proxyclient"
    ),
    "darwin/arm64": (
        "https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20250721/yymvxh/proxyclient"
    ),
    "windows/amd64": (
        "https://help-static-aliyun-doc.aliyuncs.com/file-manage-files/zh-CN/20230529/iwcp/proxyclient.exe"
    ),
}

_DOC_LINK_RE = re.compile(
    r'href=\\?"(https://help-static-aliyun-doc\.aliyuncs\.com/[^"\'\\<>]+proxyclient(?:\.exe)?)\\?"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)

_BINARY_MAGICS = (
    b"\x7fELF",  # Linux ELF
    b"\xfe\xed\xfa\xce",  # Mach-O 32
    b"\xfe\xed\xfa\xcf",  # Mach-O 64
    b"\xce\xfa\xed\xfe",  # Mach-O 32 LE
    b"\xcf\xfa\xed\xfe",  # Mach-O 64 LE
    b"\xca\xfe\xba\xbe",  # Mach-O Universal
    b"MZ",  # Windows PE
)


def current_platform_label() -> str:
    sys_name = platform.system().lower()
    arch = platform.machine().lower()
    arch_map = {"x86_64": "amd64", "amd64": "amd64", "arm64": "arm64", "aarch64": "arm64"}
    return f"{sys_name}/{arch_map.get(arch, arch)}"


def parse_official_doc_urls(html: str) -> dict[str, str]:
    """Parse platform -> official HTTPS proxyclient URL mappings from Aliyun doc HTML."""
    found: dict[str, str] = {}
    for match in _DOC_LINK_RE.finditer(html):
        url = match.group(1)
        label = re.sub(r"<[^>]+>", " ", match.group(2))
        label = re.sub(r"\s+", " ", label).strip().lower()
        if "linux" in label and ("x86" in label or "64" in label or "amd64" in label):
            found.setdefault("linux/amd64", url)
        elif "mac" in label and ("arm" in label or "ram64" in label or "apple" in label):
            found.setdefault("darwin/arm64", url)
        elif "mac" in label and ("x86" in label or "intel" in label or "64" in label):
            found.setdefault("darwin/amd64", url)
        elif "windows" in label or url.endswith(".exe"):
            found.setdefault("windows/amd64", url)
    return found


def resolve_official_download_url(
    platform_label: str | None = None,
    *,
    proxy: str = "",
    fetch_doc: bool = True,
) -> tuple[str | None, str]:
    """Resolve official Aliyun proxyclient URL for the current platform.

    Tries live doc parsing first (short timeout) and falls back cleanly to verified
    built-in URLs from `OFFICIAL_DOC_URL`. Returns (url_or_none, source_label).
    """
    plat = platform_label or current_platform_label()
    if fetch_doc:
        proxies = {"https": proxy, "http": proxy} if proxy else {}
        opener = build_opener(ProxyHandler(proxies))
        req = Request(
            OFFICIAL_DOC_URL,
            headers={"User-Agent": f"dswpilot/{__version__}"},
        )
        try:
            with opener.open(req, timeout=5) as resp:
                html = resp.read(512 * 1024).decode("utf-8", errors="replace")
            parsed = parse_official_doc_urls(html)
            if plat in parsed:
                return parsed[plat], "live-doc"
        except (URLError, http.client.HTTPException, OSError):
            pass

    fallback = OFFICIAL_DOWNLOAD_URLS.get(plat)
    if fallback:
        return fallback, "builtin"
    return None, "unsupported"


def get_proxyclient_version(binary: Path) -> str | None:
    if not binary.is_file() or not os.access(binary, os.X_OK):
        return None
    try:
        res = subprocess.run(
            [str(binary), "-v"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    output = (res.stdout or res.stderr or "").strip()
    if res.returncode == 0 and output:
        return output.splitlines()[0].strip()
    return None


def find_proxyclient(preferred: str | Path | None = None) -> Path | None:
    """Locate an executable `proxyclient` binary across managed and standard locations."""
    candidates: list[Path] = []
    if preferred:
        candidates.append(Path(preferred).expanduser())
    env_override = (os.environ.get("DSWPILOT_PROXYCLIENT") or "").strip()
    if env_override:
        candidates.append(Path(env_override).expanduser())

    candidates.append(managed_proxyclient_path())

    which_hit = shutil.which("proxyclient")
    if which_hit:
        candidates.append(Path(which_hit))

    home = Path.home()
    ssh_root = ssh_dir()
    candidates.extend(
        [
            home / "proxyclient",
            home / ".local" / "bin" / "proxyclient",
            ssh_root / "proxyclient",
        ]
    )

    # Also check one level below ~/.ssh/*/proxyclient (e.g. ~/.ssh/dsw/proxyclient).
    if ssh_root.is_dir():
        try:
            for sub in sorted(ssh_root.iterdir()):
                if sub.is_dir():
                    cand = sub / "proxyclient"
                    if cand.is_file():
                        candidates.append(cand)
        except OSError:
            pass

    seen: set[Path] = set()
    for cand in candidates:
        resolved = cand.resolve() if cand.exists() else cand
        if resolved in seen:
            continue
        seen.add(resolved)
        if resolved.is_file() and os.access(resolved, os.X_OK):
            return resolved
    return None


def _validate_binary_file(path: Path) -> None:
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError as exc:
        raise SshError(f"Cannot read proxyclient binary at {path}: {exc}") from exc
    if len(head) < 4:
        raise SshError(f"Downloaded file {path} is too small to be a valid proxyclient binary.")
    if not any(head.startswith(magic) for magic in _BINARY_MAGICS):
        raise SshError(
            f"File {path} does not look like a compiled executable (got header {head[:8]!r}). "
            "Make sure the download URL points directly to the binary, not an HTML page."
        )


def install_proxyclient(
    source: str,
    *,
    proxy: str = "",
    on_progress: Callable[[int, int | None], None] | None = None,
) -> tuple[Path, str]:
    """Install `proxyclient` from a local file path or HTTPS URL into managed storage."""
    dst = managed_proxyclient_path()
    dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)

    fd, tmp_name = tempfile.mkstemp(prefix=".proxyclient.", dir=dst.parent)
    tmp_path = Path(tmp_name)
    os.close(fd)

    try:
        if source.startswith("http://"):
            raise SshError(
                "Refusing insecure http:// download for executable binary; use https:// or a local file path."
            )
        if source.startswith("https://"):
            proxies = {"https": proxy, "http": proxy} if proxy else {}
            opener = build_opener(ProxyHandler(proxies))
            req = Request(source, headers={"User-Agent": f"dswpilot/{__version__}"})
            try:
                with opener.open(req, timeout=120) as resp, tmp_path.open("wb") as out:
                    raw_len = resp.headers.get("Content-Length")
                    total = int(raw_len) if raw_len and raw_len.isdigit() else None
                    downloaded = 0
                    if on_progress:
                        on_progress(0, total)
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        out.write(chunk)
                        downloaded += len(chunk)
                        if on_progress:
                            on_progress(downloaded, total)
            except (URLError, http.client.HTTPException, OSError) as exc:
                raise SshError(f"Failed to download proxyclient from {source}: {exc}") from exc
        else:
            src_path = Path(source).expanduser()
            if not src_path.is_file():
                raise SshError(f"Local proxyclient file not found: {src_path}")
            shutil.copy2(src_path, tmp_path)

        _validate_binary_file(tmp_path)
        os.chmod(tmp_path, 0o755)
        version = get_proxyclient_version(tmp_path)
        if not version:
            raise SshError(
                f"Installed binary failed `proxyclient -v` check on {current_platform_label()}. "
                "Verify you downloaded the build matching your OS and CPU architecture."
            )
        os.replace(tmp_path, dst)
        os.chmod(dst, 0o755)
        return dst, version
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


_SAFE_TOKEN_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def _escape_ssh_percent(text: str) -> str:
    """Escape literal `%` as `%%` to prevent unintended OpenSSH token expansion."""
    return text.replace("%", "%%")


def _validate_ssh_path(path: Path) -> str:
    resolved = str(path.expanduser().resolve())
    if any(ch in resolved for ch in ("\n", "\r", "\0", '"')):
        raise SshError(f"Unsafe characters in path for OpenSSH config: {resolved!r}")
    return resolved


def _quote_ssh_option_value(value: str) -> str:
    if any(ch.isspace() for ch in value):
        return f'"{value}"'
    return value


def build_proxy_command(
    *,
    proxyclient_bin: Path,
    region: str,
    instance_id: str,
    cred_path: Path,
    bypass_env_proxy: bool = True,
) -> str:
    """Build an OpenSSH ProxyCommand string for Aliyun PAI-DSW proxyclient.

    By default strips ambient HTTP(S)/ALL_PROXY env vars because Aliyun DSW gateways
    are directly reachable and ambient proxies trigger multi-second probe delays.
    """
    if not _SAFE_TOKEN_RE.fullmatch(region):
        raise SshError(f"Invalid region token for ProxyCommand: {region!r}")
    if not _SAFE_TOKEN_RE.fullmatch(instance_id):
        raise SshError(f"Invalid instance ID token for ProxyCommand: {instance_id!r}")
    bin_str = _validate_ssh_path(proxyclient_bin)
    cred_str = _validate_ssh_path(cred_path)

    parts: list[str] = []
    if bypass_env_proxy:
        parts.append("env")
        for var in ENV_PROXY_VARS:
            parts.extend(["-u", var])
    parts.extend(
        [
            bin_str,
            "connect",
            "-r",
            region,
            "-i",
            instance_id,
            "-c",
            cred_str,
        ]
    )
    return _escape_ssh_percent(" ".join(shlex.quote(p) for p in parts))


def build_ssh_argv(
    *,
    proxyclient_bin: Path,
    region: str,
    instance_id: str,
    cred_path: Path,
    identity_file: Path | None = None,
    user: str = "root",
    batch: bool = False,
    strict_host_key: str = "accept-new",
    connect_timeout: int = 15,
    bypass_env_proxy: bool = True,
    remote_cmd: str | None = None,
    known_hosts: Path | None = None,
) -> list[str]:
    """Construct a complete `ssh` argv list using proxyclient without requiring ~/.ssh/config."""
    if not _SAFE_TOKEN_RE.fullmatch(user):
        raise SshError(f"Invalid SSH user: {user!r}")
    kh = known_hosts or known_hosts_file()
    kh.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    kh_str = _quote_ssh_option_value(_escape_ssh_percent(_validate_ssh_path(kh)))
    proxy_cmd = build_proxy_command(
        proxyclient_bin=proxyclient_bin,
        region=region,
        instance_id=instance_id,
        cred_path=cred_path,
        bypass_env_proxy=bypass_env_proxy,
    )
    argv = [
        "ssh",
        "-o",
        "UpdateHostKeys=no",
        "-o",
        f"ConnectTimeout={connect_timeout}",
        "-o",
        "ServerAliveInterval=30",
        "-o",
        "ServerAliveCountMax=3",
        "-o",
        f"HostKeyAlias={instance_id}",
        "-o",
        f"UserKnownHostsFile={kh_str}",
        "-o",
        f"StrictHostKeyChecking={strict_host_key}",
        "-o",
        f"ProxyCommand={proxy_cmd}",
        "-l",
        user,
    ]
    if batch:
        argv.extend(["-o", "BatchMode=yes"])
    if identity_file is not None:
        id_str = _validate_ssh_path(identity_file)
        argv.extend(["-i", id_str, "-o", "IdentitiesOnly=yes"])
    argv.extend(["--", instance_id])
    if remote_cmd:
        argv.append(remote_cmd)
    return argv
