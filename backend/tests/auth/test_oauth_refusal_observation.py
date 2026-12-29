"""Refusal counts of the OAuth usage counters (#3361).

The shape test, the refusal table, its report and the two hooks of
``auth.oauth_usage_observation``, without a database. The request paths are
in ``test_oauth_refusal_counters_rest.py`` and
``tests/mcp_server/test_oauth_refusal_counters_mcp.py``.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest
import structlog

from auth import oauth_usage_observation as obs
from auth import oidc_bearer
from auth.oauth_usage_observation import (
    CLIENT_CLASSES,
    REFUSAL_REASONS,
    ROUTE_FAMILIES,
    ClientFacts,
    OAuthUsageObserver,
    has_identity_token_shape,
    observe_oauth_refusal,
    observe_wrong_namespace_bearer,
)
from tests.auth.test_oauth_usage_observation import _facts, _observer, _Sessions, _usage

_SHAPED = "kmc_oidc_at_" + "A" * 43


@pytest.fixture(autouse=True)
def _no_process_observer(monkeypatch):
    monkeypatch.setattr(obs, "_observer", None)


def _refusals(logs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in logs if entry["event"] == "oauth_bearer_refusal"]


# ---------------------------------------------------------------------------
# Shape
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("token", "expected"),
    [
        (_SHAPED, True),
        (_SHAPED[:-1], False),
        (_SHAPED + "A", False),
        ("kmc_oidc_rt_" + "A" * 43, False),
        ("kmc_sync_at_" + "A" * 43, False),
        ("KMC_OIDC_AT_" + "A" * 43, False),
        ("kagura_" + "A" * 48, False),
        ("A" * 43, False),
        ("A" * 55, False),
        ("", False),
        (None, False),
        (55, False),
        (_SHAPED.encode(), False),
    ],
)
def test_identity_token_shape(token, expected):
    assert has_identity_token_shape(token) is expected


def test_the_shape_is_the_one_the_identity_routes_accept():
    """Prefix and length follow the tokens the identity provider issues."""
    issued = "kmc_oidc_at_" + secrets.token_urlsafe(32)
    assert oidc_bearer._TOKEN.fullmatch(issued)
    assert has_identity_token_shape(issued)
    built = obs.IDENTITY_ACCESS_TOKEN_PREFIX + "a" * (
        obs.IDENTITY_ACCESS_TOKEN_LENGTH - len(obs.IDENTITY_ACCESS_TOKEN_PREFIX)
    )
    assert oidc_bearer._TOKEN.fullmatch(built)


# ---------------------------------------------------------------------------
# Counter
# ---------------------------------------------------------------------------


def test_refusals_are_counted_per_key_and_apart_from_accepted_requests():
    observer = _observer()
    observer.record_refusal("mcp", "audience_mismatch", "c-1")
    observer.record_refusal("mcp", "audience_mismatch", "c-1")
    observer.record_refusal("mcp", "audience_mismatch", None)
    observer.record_refusal("rest", "wrong_namespace", None)

    assert observer._refusals == {
        ("mcp", "audience_mismatch", "c-1"): 2,
        ("mcp", "audience_mismatch", None): 1,
        ("rest", "wrong_namespace", None): 1,
    }
    assert observer.pending_refusals() == 4
    assert observer.pending() == 0


def test_an_unknown_family_or_reason_is_ignored():
    observer = _observer()
    observer.record_refusal("/api/v1/memories", "audience_mismatch", "c-1")
    observer.record_refusal("mcp", "expired", "c-1")
    observer.record_refusal(None, None, None)
    assert observer.pending_refusals() == 0


async def test_a_full_table_counts_into_the_overflow_bucket():
    observer = _observer(_Sessions([_facts(client_id="c-0", provider="claude")]), max_keys=1)
    observer.record_refusal("mcp", "audience_mismatch", "c-0")
    observer.record_refusal("mcp", "audience_mismatch", "c-0")
    for index in range(50):
        observer.record_refusal("mcp", "audience_mismatch", f"new-{index}")
    observer.record_refusal("rest", "wrong_namespace", None)

    assert len(observer._refusals) == 1
    assert observer._refusal_overflow == {
        ("mcp", "audience_mismatch"): 50,
        ("rest", "wrong_namespace"): 1,
    }
    assert observer.pending_refusals() == 53

    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert {(e["reason"], e.get("client_class"), e["count"]) for e in _refusals(logs)} == {
        ("audience_mismatch", "dcr_builtin", 2),
        ("audience_mismatch", "overflow", 50),
        # No client class, in the overflow bucket either.
        ("wrong_namespace", None, 1),
    }
    assert observer.pending_refusals() == 0


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


async def test_flush_emits_one_event_per_family_reason_and_client_class():
    sessions = _Sessions(
        [
            _facts(client_id="accepted", provider="claude"),
            _facts(client_id="refused-1", provider="claude"),
            _facts(client_id="refused-2", provider="chatgpt"),
        ]
    )
    observer = _observer(sessions)
    observer.record("mcp", "accepted", None, "memory:read")
    observer.record_refusal("mcp", "audience_mismatch", "refused-1")
    observer.record_refusal("mcp", "audience_mismatch", "refused-2")
    observer.record_refusal("mcp", "audience_mismatch", "gone")
    for _ in range(3):
        observer.record_refusal("mcp", "wrong_namespace", None)
    observer.record_refusal("rest", "wrong_namespace", None)

    with structlog.testing.capture_logs() as logs:
        await observer.flush()

    for event in logs:
        assert isinstance(event.pop("window_seconds"), int)
    base = {"event": "oauth_bearer_refusal", "log_level": "info"}
    mismatch = {**base, "route_family": "mcp", "reason": "audience_mismatch"}
    namespace = {**base, "reason": "wrong_namespace"}
    assert _refusals(logs) == [
        {**mismatch, "client_class": "dcr_builtin", "count": 2},
        {**mismatch, "client_class": "unknown", "count": 1},
        {**namespace, "route_family": "mcp", "count": 3},
        {**namespace, "route_family": "rest", "count": 1},
    ]
    # The ids of accepted and refused requests are resolved together, once.
    assert (sessions.opened, sessions.statements) == (1, 1)
    assert observer.pending_refusals() == 0


async def test_accepted_events_do_not_change_with_refusals_in_the_window():
    async def usage(with_refusals: bool) -> list[dict[str, Any]]:
        observer = _observer(_Sessions([_facts(client_id="c-1", provider="claude")]))
        observer.record("rest", "c-1", None, "memory:read")
        observer.record("mcp", "gone", None, None)
        if with_refusals:
            observer.record_refusal("mcp", "audience_mismatch", "c-1")
            observer.record_refusal("rest", "wrong_namespace", None)
        with structlog.testing.capture_logs() as logs:
            await observer.flush()
        return _usage(logs)

    assert await usage(True) == await usage(False)


async def test_a_window_of_wrong_namespace_refusals_opens_no_session():
    sessions = _Sessions()
    observer = _observer(sessions)
    observer.record_refusal("rest", "wrong_namespace", None)
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert [e["count"] for e in _refusals(logs)] == [1]
    assert _usage(logs) == []
    assert sessions.opened == 0


async def test_a_failed_window_reports_its_refusals_once():
    sessions = _Sessions([_facts(client_id="c-1", provider="claude")])
    sessions.fail = RuntimeError("database is down")
    observer = _observer(sessions, max_keys=1)
    observer.record("mcp", "c-1", None, "memory:read")
    observer.record_refusal("mcp", "audience_mismatch", "c-1")
    observer.record_refusal("mcp", "audience_mismatch", "c-2")

    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert logs == [
        {
            "event": "oauth_bearer_usage_flush_failed",
            "log_level": "warning",
            "error_type": "RuntimeError",
            "dropped": 1,
            "dropped_refusals": 2,
        }
    ]
    assert observer.pending_refusals() == 0

    sessions.fail = None
    observer.record_refusal("mcp", "audience_mismatch", "c-1")
    with structlog.testing.capture_logs() as logs:
        await observer.flush()
    assert [(e["client_class"], e["count"]) for e in _refusals(logs)] == [("dcr_builtin", 1)]


# ---------------------------------------------------------------------------
# Hooks
# ---------------------------------------------------------------------------


def test_hooks_are_no_ops_while_the_observation_is_off():
    assert observe_oauth_refusal("mcp", "audience_mismatch", "c-1") is None
    assert observe_wrong_namespace_bearer("rest", _SHAPED) is None


def test_hooks_count_the_two_refusals(monkeypatch):
    observer = _observer()
    monkeypatch.setattr(obs, "_observer", observer)
    observe_oauth_refusal("mcp", "audience_mismatch", "c-1")
    observe_wrong_namespace_bearer("rest", _SHAPED)
    observe_wrong_namespace_bearer("mcp", _SHAPED)
    # Not the shape of an identity token: any other unknown token.
    observe_wrong_namespace_bearer("mcp", "A" * 43)
    observe_wrong_namespace_bearer("mcp", None)
    assert observer._refusals == {
        ("mcp", "audience_mismatch", "c-1"): 1,
        ("rest", "wrong_namespace", None): 1,
        ("mcp", "wrong_namespace", None): 1,
    }


@pytest.mark.parametrize("target", ["record_refusal", "has_identity_token_shape", "observer"])
def test_hooks_never_raise(monkeypatch, target):
    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("observation failed")

    observer = _observer()
    monkeypatch.setattr(obs, "_observer", observer if target != "observer" else object())
    if target == "record_refusal":
        monkeypatch.setattr(OAuthUsageObserver, "record_refusal", boom)
    elif target == "has_identity_token_shape":
        monkeypatch.setattr(obs, "has_identity_token_shape", boom)
    assert observe_wrong_namespace_bearer("rest", _SHAPED) is None
    assert observer.pending_refusals() == 0
    assert observe_oauth_refusal("mcp", "audience_mismatch", "c-1") is None


# ---------------------------------------------------------------------------
# What is emitted
# ---------------------------------------------------------------------------


async def test_no_input_value_reaches_an_event_and_the_series_are_bounded(monkeypatch):
    client_id = "SENTINEL-client-id-44"
    token = "kmc_oidc_at_" + "SENTINEL-token-9f2c".ljust(43, "x")
    values = [client_id, token, "/api/v1/SENTINEL-path", "https://sentinel.example/aud"]
    sessions = _Sessions(
        [
            ClientFacts(
                client_id=client_id,
                provider="claude",
                owner_id="SENTINEL-owner",
                token_endpoint_auth_method="client_secret_post",
            )
        ]
    )
    observer = _observer(sessions, max_keys=6)
    monkeypatch.setattr(obs, "_observer", observer)
    with structlog.testing.capture_logs() as logs:
        for family in (*ROUTE_FAMILIES, *values):
            observe_wrong_namespace_bearer(family, token)
            for reason in (*REFUSAL_REASONS, *values):
                for client in (*values, None):
                    observe_oauth_refusal(family, reason, client)
        await observer.flush()
        # A failing window is logged too.
        sessions.fail = RuntimeError(f"{client_id} {token}")
        observe_oauth_refusal("mcp", "audience_mismatch", client_id)
        await observer.flush()

    events = _refusals(logs)
    assert events
    assert any(e["event"] == "oauth_bearer_usage_flush_failed" for e in logs)
    assert "sentinel" not in json.dumps(logs, default=str).lower()
    series = set()
    for event in events:
        assert set(event) <= {
            "event",
            "log_level",
            "route_family",
            "reason",
            "client_class",
            "count",
            "window_seconds",
        }
        assert event["route_family"] in ROUTE_FAMILIES
        assert event["reason"] in REFUSAL_REASONS
        assert event.get("client_class") in {None, *CLIENT_CLASSES, "overflow"}
        series.add((event["route_family"], event["reason"], event.get("client_class")))
    # One event per series, and no more series than the closed enums allow.
    assert len(series) == len(events)
    assert len(series) <= len(ROUTE_FAMILIES) * len(REFUSAL_REASONS) * (len(CLIENT_CLASSES) + 1)
