"""Structured exception hierarchy for dswpilot."""
from __future__ import annotations


class DswPilotError(Exception):
    """Base error for all expected user-facing failures."""


class ConfigError(DswPilotError):
    """Missing, malformed, or insecure local configuration."""


class AuthError(DswPilotError):
    """Invalid credentials or insufficient Alibaba Cloud RAM permissions."""


class TransientApiError(DswPilotError):
    """Retryable network, timeout, throttling, or 5xx API error."""


class FatalApiError(DswPilotError):
    """Non-retryable API, validation, ownership, or state error."""


class SshError(DswPilotError):
    """SSH key, proxyclient, remote provisioning, or ssh_config failure."""
