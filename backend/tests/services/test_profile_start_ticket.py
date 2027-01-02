"""The start ticket of a host profile (#3401): its record, its cookie, one use."""

from __future__ import annotations

import ast
import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import fakeredis.aioredis
import pytest
from fastapi import Response

from auth.roles import account_stamp
from config.settings import get_settings
from services import profile_start
from services.password_account_service import credential_fingerprint
from services.profile_start import (
    StartTicket,
    clear_start_cookie,
    issue_start_ticket,
    read_start_ticket,
    set_start_cookie,
    take_start_ticket,
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth.test_session_store_ratchet import _READERS
from utils.datetime import utcnow
from utils.hashing import sha256_hex

SRC = Path(__file__).resolve().parents[2] / "src"
KEYS = {
    "user_id",
    "account_stamp",
    "host_profile",
    "amr",
    "method",
    "identity_proven_at",
    "expires_at",
    "return_to",
}
#: The one key whose value may be null.
REQUIRED = KEYS - {"return_to"}
VALUE = "A" * 43


def _account(**fields: Any) -> Any:
    return SimpleNamespace(
        **{
            "id": 1,
            "user_id": "u-1",
            "email": "person@example.test",
            "password_hash": "$2b$12$not-a-real-hash",
            "mfa_generation": "generation-1",
            "totp_enabled": True,
            "role": "user",
            "provider_auto_link_blocked_at": None,
            **fields,
        }
    )


class Store(SimpleNamespace):
    """The asyncio client's fake and the commands sent to it."""

    async def record(self) -> dict[str, Any]:
        (key,) = await self.redis.keys("*")
        return json.loads(await self.redis.get(key))


@pytest.fixture
def store(monkeypatch) -> Store:
    use_profiles(monkeypatch, replace(SECOND, self_start=True), LISTED)
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    built = Store(redis=redis, sent=[])
    real = redis.execute_command

    def execute(*args: Any, **options: Any) -> Any:
        built.sent.append(str(args[0]).upper())
        return real(*args, **options)

    monkeypatch.setattr(redis, "execute_command", execute, raising=False)
    monkeypatch.setattr(profile_start, "get_redis_client", lambda: redis)
    return built


async def _issue(**fields: Any) -> str:
    return await issue_start_ticket(
        _account(**fields), amr="pwd+mfa", method="password_totp", host_profile="second"
    )


@pytest.mark.asyncio
async def test_issuing_writes_one_record_for_ten_minutes(store) -> None:
    value = await _issue()

    assert store.sent == ["SET"]
    assert await store.redis.keys("*") == [f"profile_start:{sha256_hex(value)}"]
    assert 590 < await store.redis.ttl(f"profile_start:{sha256_hex(value)}") <= 600
    assert len(value) == 43
    assert value != await _issue()


@pytest.mark.asyncio
async def test_the_record_holds_these_keys_and_nothing_else(store) -> None:
    account = _account()
    value = await _issue()

    record = await store.record()

    assert set(record) == KEYS
    assert {key: record[key] for key in KEYS - {"identity_proven_at", "expires_at"}} == {
        "user_id": "u-1",
        "account_stamp": account_stamp(account),
        "host_profile": "second",
        "amr": "pwd+mfa",
        "method": "password_totp",
        "return_to": None,
    }
    secrets = {
        account.email,
        account.password_hash,
        account.mfa_generation,
        credential_fingerprint(account.password_hash, account.mfa_generation),
        value,
    }
    assert not secrets & {str(stored) for stored in record.values()}
    proven, expires = (
        datetime.fromisoformat(record[key]) for key in ("identity_proven_at", "expires_at")
    )
    assert proven.tzinfo is None
    assert abs(utcnow() - proven) < timedelta(seconds=30)
    assert expires - proven == timedelta(seconds=600)


def test_no_attribute_is_named_like_a_reader_of_the_session_store() -> None:
    sources = [SRC / "services" / "profile_start.py", SRC / "api" / "routes" / "profile_start.py"]
    for source in sources:
        if not source.exists():
            continue
        named = {
            node.attr
            for node in ast.walk(ast.parse(source.read_text(encoding="utf-8")))
            if isinstance(node, ast.Attribute)
        }
        assert not named & set(_READERS), source.name


@pytest.mark.asyncio
async def test_reading_consumes_nothing(store) -> None:
    value = await _issue()
    key = f"profile_start:{sha256_hex(value)}"
    stored, ttl = await store.redis.get(key), await store.redis.ttl(key)
    store.sent.clear()

    first, second = await read_start_ticket(value), await read_start_ticket(value)

    assert store.sent == ["GET", "GET"]
    assert first == second
    assert isinstance(first, StartTicket)
    assert (first.user_id, first.host_profile, first.amr, first.method) == (
        "u-1",
        "second",
        "pwd+mfa",
        "password_totp",
    )
    assert await store.redis.get(key) == stored
    assert ttl - 2 <= await store.redis.ttl(key) <= ttl


@pytest.mark.asyncio
async def test_the_target_is_kept_as_it_was_given(store) -> None:
    target = "https://second.example.org/notes?state=a%2Bb%26c&x=\u65e5"
    value = await issue_start_ticket(
        _account(), amr="pwd", method="password", host_profile="second", return_to=target
    )

    assert store.sent == ["SET"]
    read = await read_start_ticket(value)
    assert read is not None and read.return_to == target
    assert await take_start_ticket(value) == read


@pytest.mark.asyncio
async def test_a_ticket_is_taken_once(store) -> None:
    value = await _issue()
    read = await read_start_ticket(value)
    store.sent.clear()

    assert await take_start_ticket(value) == read
    assert store.sent == ["GETDEL"]
    assert await store.redis.keys("*") == []
    assert await take_start_ticket(value) is None
    assert await read_start_ticket(value) is None

    other = await _issue()
    taken = await asyncio.gather(take_start_ticket(other), take_start_ticket(other))
    assert len([ticket for ticket in taken if ticket is not None]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [read_start_ticket, take_start_ticket])
@pytest.mark.parametrize(
    ("value", "commands"),
    [
        (None, 0),
        ("", 0),
        ("A" * 42, 0),
        ("A" * 44, 0),
        ("A" * 42 + "*", 0),
        ("A" * 43 + "\n", 0),
        ("\u0430" * 43, 0),
        (VALUE, 1),
    ],
)
async def test_a_value_that_is_no_ticket(store, reader, value, commands) -> None:
    assert await reader(value) is None
    assert len(store.sent) == commands


def _record(**changed: Any) -> dict[str, Any]:
    now = utcnow()
    return {
        "user_id": "u-1",
        "account_stamp": "stamp",
        "host_profile": "second",
        "amr": "pwd",
        "method": "password",
        "identity_proven_at": now.isoformat(),
        "expires_at": (now + timedelta(seconds=600)).isoformat(),
        "return_to": None,
        **changed,
    }


NO_RECORDS: dict[str, Any] = {
    "not JSON": "{",
    "a list": json.dumps(["u-1"]),
    "a string": json.dumps("u-1"),
    **{
        f"without {key}": json.dumps({k: v for k, v in _record().items() if k != key})
        for key in sorted(KEYS)
    },
    **{f"empty {key}": json.dumps(_record(**{key: ""})) for key in sorted(KEYS)},
    **{f"{key} is a number": json.dumps(_record(**{key: 5})) for key in sorted(KEYS)},
    **{f"{key} is null": json.dumps(_record(**{key: None})) for key in sorted(REQUIRED)},
    "one more key": json.dumps(_record(email="person@example.test")),
    "another amr": json.dumps(_record(amr="passkey")),
    "another method": json.dumps(_record(method="passkey")),
    "a time that is none": json.dumps(_record(identity_proven_at="yesterday")),
    "a time with an offset": json.dumps(_record(expires_at="2999-01-01T00:00:00+00:00")),
    "the default profile": json.dumps(_record(host_profile="default")),
    "expired": json.dumps(_record(expires_at=(utcnow() - timedelta(seconds=1)).isoformat())),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", [read_start_ticket, take_start_ticket])
@pytest.mark.parametrize("name", NO_RECORDS)
async def test_a_stored_value_that_is_no_record(store, reader, name) -> None:
    key = f"profile_start:{sha256_hex(VALUE)}"
    await store.redis.set(key, json.dumps(_record()))
    assert await read_start_ticket(VALUE) is not None

    await store.redis.set(key, NO_RECORDS[name])

    assert await reader(VALUE) is None


@pytest.mark.asyncio
async def test_an_expired_record_is_gone(store, monkeypatch) -> None:
    value = await _issue()
    key = f"profile_start:{sha256_hex(value)}"

    # The record outlives its time only when Redis has not dropped it yet.
    later = utcnow() + timedelta(seconds=601)
    with monkeypatch.context() as patched:
        patched.setattr(profile_start, "utcnow", lambda: later)
        assert await read_start_ticket(value) is None
    assert await read_start_ticket(value) is not None

    await store.redis.pexpire(key, 1)
    await asyncio.sleep(0.02)
    assert await read_start_ticket(value) is None
    assert await take_start_ticket(value) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("host_profile", ["default", "listed", "unknown"])
async def test_no_ticket_for_the_default_or_a_listed_profile(store, host_profile) -> None:
    with pytest.raises(ValueError):
        await issue_start_ticket(
            _account(), amr="pwd", method="password", host_profile=host_profile
        )
    assert store.sent == []


def _cookie(response: Response) -> tuple[str, dict[str, str]]:
    """The one cookie of ``response``: ``name=value`` and its attributes."""
    (header,) = response.headers.getlist("set-cookie")
    pair, *attributes = header.split("; ")
    parsed = (attribute.partition("=") for attribute in attributes)
    return pair, {name.lower(): value for name, _, value in parsed}


@pytest.mark.parametrize("environment", ["development", "production"])
def test_the_cookie(monkeypatch, environment) -> None:
    monkeypatch.setattr(get_settings(), "environment", environment)
    secure = {"secure": ""} if environment == "production" else {}
    response = Response()

    set_start_cookie(response, VALUE)

    pair, attributes = _cookie(response)
    assert pair == f"kagura_profile_start={VALUE}"
    # No Domain: the cookie belongs to the host that set it.
    assert attributes == {
        "httponly": "",
        "max-age": "600",
        "path": "/api/v1/auth/profile-start",
        "samesite": "lax",
        **secure,
    }

    response = Response()
    clear_start_cookie(response)
    pair, attributes = _cookie(response)
    assert pair == 'kagura_profile_start=""'
    assert attributes.pop("expires")
    assert attributes == {
        "httponly": "",
        "max-age": "0",
        "path": "/api/v1/auth/profile-start",
        "samesite": "lax",
        **secure,
    }
