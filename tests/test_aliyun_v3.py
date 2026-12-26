"""Unit tests for zero-dependency Alibaba Cloud V3 (ACS3-HMAC-SHA256) signing."""
from __future__ import annotations

import hashlib
import hmac

import pytest

from dswpilot.aliyun_v3 import (
    ALGORITHM,
    EMPTY_SHA256,
    _classify_api_error,
    build_v3_signed_headers,
    canonicalize_query,
    canonicalize_uri,
    percent_encode,
)
from dswpilot.errors import AuthError, FatalApiError, TransientApiError


def test_percent_encode_rfc3986() -> None:
    assert percent_encode("hello world/~_.-") == "hello%20world%2F~_.-"
    assert percent_encode("a+b=c&d") == "a%2Bb%3Dc%26d"


def test_canonicalize_uri() -> None:
    assert canonicalize_uri("") == "/"
    assert canonicalize_uri("/") == "/"
    assert canonicalize_uri("/api/v2/instances/dsw-123/start") == "/api/v2/instances/dsw-123/start"
    assert canonicalize_uri("/api/v2/instances/a b") == "/api/v2/instances/a%20b"


def test_canonicalize_query_sorted_and_typed() -> None:
    q = canonicalize_query({"PageSize": 100, "ResourceId": "ALL", "Reverse": True, "Empty": None})
    assert q == "PageSize=100&ResourceId=ALL&Reverse=true"


def test_v3_signature_matches_specification() -> None:
    body = b'{"UserVpc":{"ForwardInfos":[]}}'
    headers = build_v3_signed_headers(
        method="PUT",
        host="pai-dsw.cn-beijing.aliyuncs.com",
        path="/api/v2/instances/dsw-abc123",
        action="UpdateInstance",
        version="2022-01-01",
        access_key_id="LTAI5tTestId",
        access_key_secret="TestSecretKey123",
        query={"Force": False},
        body=body,
        content_type="application/json",
        sts_token="sts-tok",
        timestamp="2026-01-02T03:04:05Z",
        nonce="0123456789abcdef0123456789abcdef",
    )

    body_hash = hashlib.sha256(body).hexdigest()
    assert headers["x-acs-content-sha256"] == body_hash
    assert headers["x-acs-security-token"] == "sts-tok"

    expected_signed = (
        "content-type;host;x-acs-action;x-acs-content-sha256;"
        "x-acs-date;x-acs-security-token;x-acs-signature-nonce;x-acs-version"
    )
    canonical_headers = (
        "content-type:application/json\n"
        "host:pai-dsw.cn-beijing.aliyuncs.com\n"
        "x-acs-action:UpdateInstance\n"
        f"x-acs-content-sha256:{body_hash}\n"
        "x-acs-date:2026-01-02T03:04:05Z\n"
        "x-acs-security-token:sts-tok\n"
        "x-acs-signature-nonce:0123456789abcdef0123456789abcdef\n"
        "x-acs-version:2022-01-01\n"
    )
    canonical_req = "\n".join(
        [
            "PUT",
            "/api/v2/instances/dsw-abc123",
            "Force=false",
            canonical_headers,
            expected_signed,
            body_hash,
        ]
    )
    sts = f"{ALGORITHM}\n{hashlib.sha256(canonical_req.encode('utf-8')).hexdigest()}"
    sig = hmac.new(b"TestSecretKey123", sts.encode("utf-8"), hashlib.sha256).hexdigest()

    assert headers["Authorization"] == (
        f"{ALGORITHM} Credential=LTAI5tTestId,SignedHeaders={expected_signed},Signature={sig}"
    )


def test_v3_empty_body_omits_optional_headers() -> None:
    headers = build_v3_signed_headers(
        method="GET",
        host="pai-dsw.cn-beijing.aliyuncs.com",
        path="/api/v2/instances",
        action="ListInstances",
        version="2022-01-01",
        access_key_id="LTAI5tTestId",
        access_key_secret="TestSecretKey123",
        timestamp="2026-01-02T03:04:05Z",
        nonce="abcdef",
    )
    assert headers["x-acs-content-sha256"] == EMPTY_SHA256
    assert "Content-Type" not in headers
    assert "x-acs-security-token" not in headers


@pytest.mark.parametrize(
    ("status", "code", "expected_cls"),
    [
        (403, "Forbidden.RAM", AuthError),
        (401, "InvalidAccessKeyId.NotFound", AuthError),
        (404, "InstanceNotFound", FatalApiError),
        (400, "InvalidParameter", FatalApiError),
        (429, "Throttling.User", TransientApiError),
        (503, "ServiceUnavailable", TransientApiError),
    ],
)
def test_error_classification(status: int, code: str, expected_cls: type[Exception]) -> None:
    exc = _classify_api_error("ListInstances", status, code, "details")
    assert isinstance(exc, expected_cls)


def test_idempotent_read_retries_once_but_writes_do_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from dswpilot.aliyun_v3 import AliyunV3Client

    client = AliyunV3Client(
        access_key_id="LTAI5tTestId",
        access_key_secret="TestSecret",
        read_retries=1,
        retry_delay=0.0,
    )

    calls = {"count": 0}

    def flaky_once(self: AliyunV3Client, **kwargs: object) -> dict[str, object]:
        calls["count"] += 1
        if calls["count"] == 1:
            raise TransientApiError("timed out")
        return {"Success": True, "UserId": "123"}

    monkeypatch.setattr(AliyunV3Client, "_request_once", flaky_once)

    # Safe read (GetCallerIdentity / GET) retries once and succeeds.
    reply = client.request(
        host="sts.cn-beijing.aliyuncs.com",
        method="POST",
        path="/",
        action="GetCallerIdentity",
        version="2015-04-01",
    )
    assert reply["UserId"] == "123"
    assert calls["count"] == 2

    # Mutating write (StartInstance PUT) must NOT auto-retry.
    calls["count"] = 0
    with pytest.raises(TransientApiError):
        client.request(
            host="pai-dsw.cn-beijing.aliyuncs.com",
            method="PUT",
            path="/api/v2/instances/dsw-111/start",
            action="StartInstance",
            version="2022-01-01",
        )
    assert calls["count"] == 1
