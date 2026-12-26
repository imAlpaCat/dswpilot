"""Zero-dependency Alibaba Cloud OpenAPI V3 (ACS3-HMAC-SHA256) HTTPS client.

Implements canonical signing for both ROA (RESTful, e.g. pai-dsw / aiworkspace)
and RPC (e.g. sts) Alibaba Cloud OpenAPI endpoints using only the Python standard library.
"""
from __future__ import annotations

import contextlib
import hashlib
import hmac
import http.client
import json
import secrets
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener

from dswpilot import __version__
from dswpilot.errors import AuthError, FatalApiError, TransientApiError

ALGORITHM = "ACS3-HMAC-SHA256"
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

_AUTH_ERROR_TOKENS = (
    "InvalidAccessKeyId",
    "SignatureDoesNotMatch",
    "Forbidden",
    "AccessDenied",
    "Unauthorized",
    "InvalidSecurityToken",
    "ExpiredToken",
)
_FATAL_ERROR_TOKENS = (
    "NotFound",
    "InstanceNotFound",
    "InvalidParameter",
    "MissingParameter",
    "InvalidStatus",
    "OperationDenied",
)
_TRANSIENT_ERROR_TOKENS = (
    "Throttling",
    "ServiceUnavailable",
    "InternalError",
    "RequestTimeout",
)


def percent_encode(value: str) -> str:
    """RFC 3986 percent-encoding required by Alibaba Cloud V3 signing."""
    return quote(value, safe="-_.~")


def canonicalize_uri(path: str) -> str:
    if not path or path == "/":
        return "/"
    leading = "/" if path.startswith("/") else "/"
    segments = path.lstrip("/").split("/")
    encoded = "/".join(percent_encode(seg) for seg in segments)
    return f"{leading}{encoded}"


def canonicalize_query(params: dict[str, Any] | None) -> str:
    if not params:
        return ""
    pairs: list[tuple[str, str]] = []
    for key, val in params.items():
        if val is None:
            continue
        val_str = ("true" if val else "false") if isinstance(val, bool) else str(val)
        pairs.append((percent_encode(str(key)), percent_encode(val_str)))
    pairs.sort(key=lambda item: (item[0], item[1]))
    return "&".join(f"{k}={v}" for k, v in pairs)


def build_v3_signed_headers(
    *,
    method: str,
    host: str,
    path: str,
    action: str,
    version: str,
    access_key_id: str,
    access_key_secret: str,
    query: dict[str, Any] | None = None,
    body: bytes = b"",
    content_type: str | None = None,
    sts_token: str = "",
    timestamp: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    """Compute signed HTTP headers per Alibaba Cloud ACS3-HMAC-SHA256 specification."""
    http_method = method.upper()
    canonical_uri = canonicalize_uri(path)
    canonical_query = canonicalize_query(query)
    payload_hash = hashlib.sha256(body).hexdigest() if body else EMPTY_SHA256

    x_date = timestamp or datetime.now(tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    x_nonce = nonce or secrets.token_hex(16)

    raw_headers: dict[str, str] = {
        "host": host,
        "x-acs-action": action,
        "x-acs-version": version,
        "x-acs-date": x_date,
        "x-acs-signature-nonce": x_nonce,
        "x-acs-content-sha256": payload_hash,
    }
    if content_type:
        raw_headers["content-type"] = content_type
    if sts_token:
        raw_headers["x-acs-security-token"] = sts_token

    signed_keys = sorted(
        k.lower()
        for k in raw_headers
        if k.lower().startswith("x-acs-") or k.lower() in ("host", "content-type")
    )
    canonical_headers = "".join(f"{k}:{raw_headers[k].strip()}\n" for k in signed_keys)
    signed_headers_str = ";".join(signed_keys)

    canonical_request = "\n".join(
        [
            http_method,
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers_str,
            payload_hash,
        ]
    )
    hashed_canonical = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = f"{ALGORITHM}\n{hashed_canonical}"
    signature = hmac.new(
        access_key_secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    headers = {
        "Host": host,
        "Accept": "application/json",
        "User-Agent": f"dswpilot/{__version__}",
        "x-acs-action": action,
        "x-acs-version": version,
        "x-acs-date": x_date,
        "x-acs-signature-nonce": x_nonce,
        "x-acs-content-sha256": payload_hash,
        "Authorization": (
            f"{ALGORITHM} Credential={access_key_id},"
            f"SignedHeaders={signed_headers_str},Signature={signature}"
        ),
    }
    if content_type:
        headers["Content-Type"] = content_type
    if sts_token:
        headers["x-acs-security-token"] = sts_token
    return headers


def _classify_api_error(action: str, http_status: int, code: str, message: str) -> Exception:
    detail = f"{action} failed"
    if code:
        detail = f"{detail} ({code})"
    elif http_status:
        detail = f"{detail} (HTTP {http_status})"
    if message:
        # Keep error message concise and never dump raw blobs.
        clean = " ".join(message.strip().split())[:220]
        detail = f"{detail}: {clean}"

    if http_status in (401, 403) or any(tok in code for tok in _AUTH_ERROR_TOKENS):
        return AuthError(detail)
    if http_status in (429, 500, 502, 503, 504) or any(tok in code for tok in _TRANSIENT_ERROR_TOKENS):
        return TransientApiError(detail)
    if http_status == 404 or any(tok in code for tok in _FATAL_ERROR_TOKENS):
        return FatalApiError(detail)
    if 400 <= http_status < 500:
        return FatalApiError(detail)
    return TransientApiError(detail)


@dataclass(frozen=True)
class AliyunV3Client:
    access_key_id: str
    access_key_secret: str
    sts_token: str = ""
    proxy: str = ""
    timeout: float = 12.0
    read_retries: int = 1
    retry_delay: float = 1.0

    def _is_safe_to_retry(self, method: str, action: str) -> bool:
        return method.upper() == "GET" or action == "GetCallerIdentity"

    def request(
        self,
        *,
        host: str,
        method: str,
        path: str,
        action: str,
        version: str,
        query: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        attempts = 1 + (self.read_retries if self._is_safe_to_retry(method, action) else 0)
        for attempt in range(attempts):
            try:
                return self._request_once(
                    host=host,
                    method=method,
                    path=path,
                    action=action,
                    version=version,
                    query=query,
                    json_body=json_body,
                )
            except TransientApiError:
                if attempt + 1 >= attempts:
                    raise
                if self.retry_delay > 0:
                    time.sleep(self.retry_delay)
        raise AssertionError("unreachable")  # pragma: no cover

    def _request_once(
        self,
        *,
        host: str,
        method: str,
        path: str,
        action: str,
        version: str,
        query: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body_bytes = b""
        content_type: str | None = None
        if json_body is not None:
            body_bytes = json.dumps(json_body, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
            content_type = "application/json"

        headers = build_v3_signed_headers(
            method=method,
            host=host,
            path=path,
            action=action,
            version=version,
            access_key_id=self.access_key_id,
            access_key_secret=self.access_key_secret,
            query=query,
            body=body_bytes,
            content_type=content_type,
            sts_token=self.sts_token,
        )

        canonical_uri = canonicalize_uri(path)
        canonical_query = canonicalize_query(query)
        url = f"https://{host}{canonical_uri}"
        if canonical_query:
            url = f"{url}?{canonical_query}"

        req = Request(
            url,
            data=body_bytes if json_body is not None else None,
            headers=headers,
            method=method.upper(),
        )

        # Explicitly bypass ambient proxy env vars unless the user configured an explicit proxy.
        proxies = {"https": self.proxy, "http": self.proxy} if self.proxy else {}
        opener = build_opener(ProxyHandler(proxies))

        try:
            with opener.open(req, timeout=self.timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            err_body = ""
            with contextlib.suppress(OSError):
                err_body = exc.read().decode("utf-8", errors="replace")
            code, msg = _extract_error_fields(err_body)
            raise _classify_api_error(action, exc.code, code, msg) from exc
        except TimeoutError as exc:
            raise TransientApiError(f"{action} timed out after {self.timeout:g}s.") from exc
        except (URLError, http.client.HTTPException, ssl.SSLError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise TransientApiError(f"{action} network error: {reason}") from exc

        try:
            parsed = json.loads(raw_text) if raw_text.strip() else {}
        except ValueError as exc:
            raise TransientApiError(f"{action} returned invalid JSON response.") from exc

        if not isinstance(parsed, dict):
            raise TransientApiError(f"{action} returned unexpected response structure.")

        if parsed.get("Success") is False:
            code = str(parsed.get("Code") or "")
            msg = str(parsed.get("Message") or "")
            raise _classify_api_error(action, 200, code, msg)

        return parsed


def _extract_error_fields(raw_body: str) -> tuple[str, str]:
    try:
        parsed = json.loads(raw_body)
    except ValueError:
        return "", ""
    if not isinstance(parsed, dict):
        return "", ""
    code = str(parsed.get("Code") or parsed.get("code") or "")
    msg = str(parsed.get("Message") or parsed.get("message") or "")
    return code, msg
