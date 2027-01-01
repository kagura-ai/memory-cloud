"""Settings that really accept an enabled host profile, for tests (#3421).

``serve_profiles`` goes through ``Settings`` and its validators. A test that
only needs a profile uses ``tests.auth._host_profiles.use_profiles``.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

import config.settings
from config.settings import Settings, get_settings

_FIELDS = ("host_profiles", "host_profiles_allow_enabled", "environment", "audit_hmac_key")


def serve_profiles(monkeypatch, *entries: dict[str, Any]) -> Settings:
    """Start settings with ``entries`` and make ``get_settings()`` answer them.

    The served object is a copy of the one in use with the four fields of the
    condition, so what earlier fixtures patched stays. A copy, because setting
    ``environment`` on the shared object would mark it as set for later tests.
    """
    with monkeypatch.context() as env:
        env.setenv("HOST_PROFILES", json.dumps(list(entries)))
        env.setenv("HOST_PROFILES_ALLOW_ENABLED", "true")
        env.setenv("ENVIRONMENT", "staging")
        env.setenv("AUDIT_HMAC_KEY", secrets.token_hex(32))
        started = Settings(_env_file=None)
    served = get_settings().model_copy(update={name: getattr(started, name) for name in _FIELDS})
    monkeypatch.setattr(config.settings, "_settings", served)
    return served
