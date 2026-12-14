"""Sign-in rows and their coalescing (#3164).

The writers of ``services.sign_in_records``: one row per success, one row per
account (or keyed identifier) per window for failures however many there
are, a capped number of anonymous rows, rejected credentials only when the
operator turns them on, and no raw identifier, credential or address in any
row. The ``sign_in_sink`` fixture (tests/conftest.py) keeps the rows in
memory; the last tests write them to PostgreSQL.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from config.settings import get_settings
from models.auth import AuditLog
from services import sign_in_records as sir
from services.audit_log_catalog import (
    AUDIT_ACTIONS,
    CREDENTIAL_REJECTED_ACTION,
    OAUTH_TOKEN_ISSUED_ACTION,
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
    actions_of,
)
from utils.hashing import hmac_sha256_hex

IP = "198.51.100.7"


def _request(ua: str = "pytest-agent/1.0") -> SimpleNamespace:
    return SimpleNamespace(client=SimpleNamespace(host=IP), headers={"user-agent": ua})


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1_800_000_000.0}
    monkeypatch.setattr(sir, "_now", lambda: now["t"])
    return now


def _texts(row: AuditLog) -> str:
    return repr((row.user_id, row.user_email, row.resource, row.user_metadata, row.new_value_hash))


def test_catalog_answers_the_sign_in_category():
    assert actions_of(["sign_in"]) == {
        SIGN_IN_SUCCEEDED_ACTION,
        SIGN_IN_FAILED_ACTION,
        SIGN_IN_LOCKED_ACTION,
        OAUTH_TOKEN_ISSUED_ACTION,
        CREDENTIAL_REJECTED_ACTION,
    }
    # No value column is answered: anonymous rows hold a keyed hash there.
    assert not any(AUDIT_ACTIONS[a].plain_values for a in actions_of(["sign_in"]))


async def test_success_writes_one_row_with_request_metadata(sign_in_sink):
    long_ua = "x" * 2000
    await sir.record_success(_request(long_ua), user_id="u-1", method="password", held=True)

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_SUCCEEDED_ACTION
    assert row.user_id == "u-1"
    assert row.user_email == sir.SELF_SERVICE_EMAIL
    assert row.resource == "sign_in:password"
    assert row.user_metadata == {"method": "password", "held": True}
    assert row.ip_address == IP
    assert row.user_agent == "x" * sir.USER_AGENT_MAX_CHARS


async def test_n_failures_in_a_window_write_one_row(sign_in_sink, clock):
    for _ in range(50):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", user_id="u-1"
        )
        clock["t"] += 1

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_FAILED_ACTION
    assert row.user_id == "u-1"
    # Exact up to 16, then at powers of two: 2..16 and 32.
    assert len(sign_in_sink.updates) == 16
    assert row.user_metadata["count"] == 32
    assert row.user_metadata["method"] == "password"
    assert row.user_metadata["reason"] == "invalid_credentials"
    assert row.user_metadata["window_start"].endswith("Z")


async def test_few_failures_count_exactly(sign_in_sink, clock):
    for _ in range(5):
        await sir.record_failure(
            _request(), method="password_totp", reason="invalid_code", user_id="u"
        )
    (row,) = sign_in_sink.rows
    assert row.user_metadata["count"] == 5


async def test_a_new_window_starts_a_new_row(sign_in_sink, clock):
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u"
    )
    clock["t"] += sir.WINDOW_SECONDS
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u"
    )
    assert len(sign_in_sink.of(SIGN_IN_FAILED_ACTION)) == 2


async def test_each_account_and_method_has_its_own_row(sign_in_sink, clock):
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="a"
    )
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="b"
    )
    await sir.record_failure(_request(), method="password_totp", reason="invalid_code", user_id="a")
    assert len(sign_in_sink.rows) == 3


async def test_unknown_identifier_is_stored_as_a_keyed_hash(sign_in_sink, clock):
    for typed in ("Someone@Example.org", " someone@example.org"):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", identifier=typed
        )

    (row,) = sign_in_sink.rows
    assert row.user_id == sir.ANONYMOUS_ACTOR
    assert row.user_metadata["count"] == 2
    key = get_settings().audit_hmac_key
    assert row.new_value_hash == hmac_sha256_hex("sign-in-identifier:someone@example.org", key)
    # Not the unkeyed digest of the address, nor the address.
    assert "someone" not in _texts(row).lower()
    assert "example.org" not in repr(sign_in_sink.redis)


async def test_identifier_is_ignored_when_the_account_is_known(sign_in_sink, clock):
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u", identifier="x@y.z"
    )
    assert sign_in_sink.rows[0].new_value_hash is None


async def test_anonymous_rows_are_capped_per_window(sign_in_sink, clock, monkeypatch):
    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 2)
    for n in range(5):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", identifier=f"id-{n}"
        )
    # The same capped identifier again counts in the shared row.
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", identifier="id-4"
    )

    hashed = [r for r in sign_in_sink.rows if r.new_value_hash]
    shared = [r for r in sign_in_sink.rows if r.user_metadata.get("overflow")]
    assert len(hashed) == 2
    assert len(shared) == 1
    assert shared[0].new_value_hash is None
    assert shared[0].user_metadata["count"] == 4


async def test_anonymous_failures_without_identifier_share_a_row(sign_in_sink, clock):
    for _ in range(3):
        await sir.record_failure(_request(), method="google", reason="cancelled")
    await sir.record_failure(_request(), method="google", reason="oauth_expired")
    rows = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert [r.user_metadata["count"] for r in rows] == [3, 1]
    assert all(r.user_id == sir.ANONYMOUS_ACTOR for r in rows)


async def test_lockout_writes_one_row(sign_in_sink, clock):
    await sir.record_lockout(_request(), method="password", user_id="u")
    (row,) = sign_in_sink.rows
    assert (row.action, row.user_id, row.user_metadata) == (
        SIGN_IN_LOCKED_ACTION,
        "u",
        {"method": "password"},
    )


async def test_anonymous_lockout_past_the_cap_is_not_written(sign_in_sink, clock, monkeypatch):
    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 0)
    await sir.record_lockout(_request(), method="password", identifier="who")
    assert sign_in_sink.rows == []


async def test_a_failed_write_does_not_raise(sign_in_sink, monkeypatch):
    async def boom(row):
        raise RuntimeError("database down")

    async def redis_down(key):
        raise ConnectionError("redis down")

    monkeypatch.setattr(sir, "_insert", boom)
    await sir.record_success(_request(), user_id="u", method="passkey")
    await sir.record_lockout(_request(), method="passkey", user_id="u")
    monkeypatch.setattr(sir, "_incr", redis_down)
    await sir.record_failure(_request(), method="passkey", reason="invalid_passkey", user_id="u")


async def test_rejected_credentials_are_off_by_default(sign_in_sink):
    assert get_settings().audit_rejected_credentials is False
    await sir.record_rejected_credential(
        _request(), kind="api_key", credential="kagura_secret", surface="rest"
    )
    assert sign_in_sink.rows == []


async def test_rejected_credentials_when_on_are_coalesced_and_hashed(
    sign_in_sink, clock, monkeypatch
):
    monkeypatch.setattr(get_settings(), "audit_rejected_credentials", True)
    for _ in range(3):
        await sir.record_rejected_credential(
            _request(), kind="api_key", credential="kagura_abcdef0123456789secret", surface="rest"
        )
    await sir.record_rejected_credential(None, kind="oauth_bearer", credential="tok", surface="mcp")

    first, second = sign_in_sink.rows
    assert first.action == CREDENTIAL_REJECTED_ACTION
    assert first.resource == "credential:api_key"
    assert first.user_metadata["surface"] == "rest"
    assert first.user_metadata["count"] == 3
    assert first.new_value_hash == sir.credential_hash("kagura_abcdef0123456789secret")
    assert "kagura_" not in _texts(first)
    assert second.ip_address is None and second.user_agent is None
    assert second.user_metadata["method"] == "oauth_bearer"


def test_token_issued_row():
    row = sir.token_issued_row(
        user_id="u",
        client_id="client-1",
        grant_type="urn:ietf:params:oauth:grant-type:device_code",
        request=_request(),
    )
    assert row.action == OAUTH_TOKEN_ISSUED_ACTION
    assert row.user_metadata == {"client_id": "client-1", "grant_type": "device_code"}
    assert row.ip_address == IP
    assert sir.grant_type_of("authorization_code") == "authorization_code"
    assert sir.grant_type_of("password") is None


async def _account(db, user_id: str) -> None:
    from models.auth import User

    db.add(User(user_id=user_id, email=f"{user_id}@example.com", name="u", role="user"))
    await db.flush()


async def test_rows_and_count_raises_in_postgres(sign_in_records_db, clock):
    db = sign_in_records_db
    await _account(db, "u-db")
    for _ in range(4):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", user_id="u-db"
        )

    rows = (await db.execute(select(AuditLog).where(AuditLog.user_id == "u-db"))).scalars().all()
    assert len(rows) == 1
    await db.refresh(rows[0])
    assert rows[0].user_metadata["count"] == 4

    # A late, lower count never lowers the stored one.
    await sir._update_count(db, rows[0].id, {"method": "password", "count": 2}, 2)
    await db.refresh(rows[0])
    assert rows[0].user_metadata["count"] == 4


async def test_each_action_has_its_own_anonymous_cap(sign_in_sink, clock, monkeypatch):
    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 1)
    monkeypatch.setattr(get_settings(), "audit_rejected_credentials", True)
    for n in range(3):
        await sir.record_rejected_credential(
            _request(), kind="api_key", credential=f"bad-{n}", surface="rest"
        )
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", identifier="someone"
    )
    (failed,) = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert failed.new_value_hash == sir.identifier_hash("someone")


# --- concurrent failures and failed inserts ----------------------------------------------


def _held_insert(sign_in_sink, monkeypatch):
    """``_insert`` that waits for ``release`` (an insert in flight)."""
    import asyncio

    release = asyncio.Event()
    stored = sir._insert  # the sink's

    async def insert(row):
        await release.wait()
        return await stored(row)

    monkeypatch.setattr(sir, "_insert", insert)
    return release


async def test_failures_racing_the_first_insert_are_counted(sign_in_sink, clock, monkeypatch):
    import asyncio

    release = _held_insert(sign_in_sink, monkeypatch)
    attempts = [
        asyncio.create_task(
            sir.record_failure(
                _request(), method="password", reason="invalid_credentials", user_id="u-par"
            )
        )
        for _ in range(5)
    ]
    # Attempts 2-5 run while the first one's insert is in flight.
    for _ in range(10):
        await asyncio.sleep(0)
    assert sign_in_sink.rows == []
    release.set()
    await asyncio.gather(*attempts)

    (row,) = sign_in_sink.rows
    assert row.user_metadata["count"] == 5
    assert row.user_metadata["method"] == "password"


async def test_the_shared_overflow_row_counts_racing_attempts(sign_in_sink, clock, monkeypatch):
    import asyncio

    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 0)
    release = _held_insert(sign_in_sink, monkeypatch)
    attempts = [
        asyncio.create_task(
            sir.record_failure(
                _request(), method="password", reason="invalid_credentials", identifier=f"n-{n}"
            )
        )
        for n in range(4)
    ]
    for _ in range(10):
        await asyncio.sleep(0)
    release.set()
    await asyncio.gather(*attempts)

    (row,) = sign_in_sink.rows
    assert row.user_metadata["overflow"] is True
    assert row.user_metadata["count"] == 4


async def test_a_failed_first_insert_leaves_the_row_to_the_next_failure(
    sign_in_sink, clock, monkeypatch
):
    stored = sir._insert
    calls = {"n": 0}

    async def flaky(row):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pool timeout")
        return await stored(row)

    monkeypatch.setattr(sir, "_insert", flaky)
    for _ in range(5):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", user_id="u-lost"
        )

    (row,) = sign_in_sink.rows
    # The lost first attempt is in the count of the row the second one inserted.
    assert row.user_metadata["count"] == 5


# --- off the request path ----------------------------------------------------------------


async def test_writes_run_after_the_call_returns(sign_in_sink, monkeypatch):
    monkeypatch.setattr(sir, "_schedule", sir._run_later)

    await sir.record_success(_request(), user_id="u-later", method="password")
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u-later"
    )
    # Nothing was written while the caller waited.
    assert sign_in_sink.rows == []

    await sir.stop_writes(timeout=5)
    assert sorted(sign_in_sink.actions()) == [SIGN_IN_FAILED_ACTION, SIGN_IN_SUCCEEDED_ACTION]
    # The request's address and agent were read before the write.
    assert {row.ip_address for row in sign_in_sink.rows} == {IP}
    assert not sir._pending


async def test_writes_past_the_waiting_cap_are_dropped(sign_in_sink, monkeypatch):
    monkeypatch.setattr(sir, "_schedule", sir._run_later)
    monkeypatch.setattr(sir, "MAX_PENDING_WRITES", 1)

    await sir.record_success(_request(), user_id="a", method="password")
    await sir.record_success(_request(), user_id="b", method="password")
    await sir.stop_writes(timeout=5)

    assert [row.user_id for row in sign_in_sink.rows] == ["a"]


async def test_stop_writes_cancels_what_does_not_finish(sign_in_sink, monkeypatch):
    import asyncio

    monkeypatch.setattr(sir, "_schedule", sir._run_later)
    _held_insert(sign_in_sink, monkeypatch)  # never released

    await sir.record_success(_request(), user_id="stuck", method="password")
    await sir.stop_writes(timeout=0.05)
    await asyncio.sleep(0)  # the done callbacks

    assert sign_in_sink.rows == []
    assert not sir._pending


async def test_the_real_redis_seams_claim_once(sign_in_sink, clock, monkeypatch):
    import fakeredis.aioredis as fakeaioredis

    import db.redis as redis_mod

    monkeypatch.setattr(redis_mod, "_redis_client", fakeaioredis.FakeRedis(decode_responses=True))
    for name in ("_incr", "_incr_by", "_take", "_get", "_set", "_claim", "_release"):
        monkeypatch.setattr(sir, name, sign_in_sink.real[name])

    for _ in range(3):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", user_id="u-redis"
        )

    (row,) = sign_in_sink.rows
    assert row.user_metadata["count"] == 3
    assert await sir._claim("sign_in_audit:test:claim") is True
    assert await sir._claim("sign_in_audit:test:claim") is False
    await sir._release("sign_in_audit:test:claim")
    assert await sir._claim("sign_in_audit:test:claim") is True


async def test_a_provider_link_success_names_the_provider(sign_in_sink):
    await sir.record_success(
        _request(), user_id="u", method="provider_link_confirm", provider="github"
    )
    (row,) = sign_in_sink.rows
    assert row.resource == "sign_in:provider_link_confirm"
    assert row.user_metadata == {"method": "provider_link_confirm", "provider": "github"}


async def test_the_real_redis_seams_move_a_capped_identifier(sign_in_sink, clock, monkeypatch):
    import fakeredis.aioredis as fakeaioredis

    import db.redis as redis_mod

    fake = fakeaioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(redis_mod, "_redis_client", fake)
    for name in ("_incr", "_incr_by", "_take", "_get", "_set", "_claim", "_release"):
        monkeypatch.setattr(sir, name, sign_in_sink.real[name])
    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 0)

    for _ in range(3):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", identifier="capped"
        )

    (row,) = sign_in_sink.rows
    assert row.user_metadata["overflow"] is True
    assert row.user_metadata["count"] == 3
    # The identifier's counter was taken (GETDEL), not left behind.
    assert not [k for k in await fake.keys("*") if ":h:" in k and not k.endswith(":row")]


# --- the attempt's own time (review of #3182) ---------------------------------------------


def _queued(monkeypatch) -> list:
    """``_schedule`` that keeps the jobs, to run them later."""
    jobs: list = []

    async def keep(job):
        jobs.append(job)

    monkeypatch.setattr(sir, "_schedule", keep)
    return jobs


async def test_a_queued_failure_counts_in_the_window_of_its_attempt(
    sign_in_sink, clock, monkeypatch
):
    jobs = _queued(monkeypatch)
    window_end = (int(clock["t"]) // sir.WINDOW_SECONDS + 1) * sir.WINDOW_SECONDS
    clock["t"] = window_end - 1
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u-edge"
    )
    clock["t"] = window_end + 1
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u-edge"
    )
    # Both writes run late, in the next window.
    clock["t"] = window_end + 30
    for job in jobs:
        await job()

    before, after = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert before.user_metadata["window_start"] == sir._iso(window_end - sir.WINDOW_SECONDS)
    assert before.user_metadata["last_at"] == sir._iso(window_end - 1)
    assert before.user_metadata["count"] == 1
    assert after.user_metadata["window_start"] == sir._iso(window_end)
    assert after.user_metadata["last_at"] == sir._iso(window_end + 1)


async def test_a_queued_anonymous_lockout_takes_the_cap_of_its_window(
    sign_in_sink, clock, monkeypatch
):
    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 1)
    jobs = _queued(monkeypatch)
    window = int(clock["t"]) // sir.WINDOW_SECONDS
    await sir.record_lockout(_request(), method="password", identifier="a")
    clock["t"] += sir.WINDOW_SECONDS
    for job in jobs:
        await job()

    assert len(sign_in_sink.rows) == 1
    assert (
        sign_in_sink.redis[f"sign_in_audit:anonymous_rows:{SIGN_IN_LOCKED_ACTION}:{window}"] == "1"
    )


# --- the anonymous cap before any per-identifier key (review of #3182) --------------------


async def test_past_the_cap_new_identifiers_make_no_redis_keys(sign_in_sink, clock, monkeypatch):
    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 1)
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", identifier="first"
    )
    keys_before = set(sign_in_sink.redis)

    for n in range(50):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", identifier=f"flood-{n}"
        )

    new_keys = set(sign_in_sink.redis) - keys_before
    # Only the shared row's counter and row key: none per identifier.
    assert all(f":{sir._OVERFLOW}:" in key for key in new_keys), new_keys
    assert len(new_keys) == 2
    (shared,) = [r for r in sign_in_sink.rows if r.user_metadata.get("overflow")]
    assert shared.user_metadata["count"] == 32  # 50, written at the powers of two
    assert int(sign_in_sink.redis[next(k for k in new_keys if not k.endswith(":row"))]) == 50


async def test_racing_attempts_of_an_identifier_that_meets_the_cap_all_count(
    sign_in_sink, clock, monkeypatch
):
    import asyncio

    monkeypatch.setattr(sir, "ANONYMOUS_ROWS_PER_WINDOW", 0)
    release = asyncio.Event()
    allowed = sir._anonymous_row_allowed

    async def slow_cap(action, window):
        await release.wait()
        return await allowed(action, window)

    monkeypatch.setattr(sir, "_anonymous_row_allowed", slow_cap)
    attempts = [
        asyncio.create_task(
            sir.record_failure(
                _request(), method="password", reason="invalid_credentials", identifier="racer"
            )
        )
        for _ in range(5)
    ]
    # The first claims the identifier's row; the other four find its claim.
    for _ in range(10):
        await asyncio.sleep(0)
    assert sign_in_sink.rows == []
    release.set()
    await asyncio.gather(*attempts)
    # Later attempts of the identifier find its overflow mark.
    for _ in range(2):
        await sir.record_failure(
            _request(), method="password", reason="invalid_credentials", identifier="racer"
        )

    (row,) = sign_in_sink.rows
    assert row.user_metadata["overflow"] is True
    assert row.new_value_hash is None
    assert row.user_metadata["count"] == 7


def test_a_raise_by_several_is_written_when_it_passes_a_power_of_two():
    assert sir._counted(17, 2)  # 16 is in (15, 17]
    assert sir._counted(33, 2)  # 32
    assert not sir._counted(35, 2)
    assert sir._counted(64, 1)
    assert not sir._counted(63, 1)


# --- the account's row and its erasure (review of #3182) -----------------------------------


async def test_an_account_row_is_not_written_once_the_account_is_gone(sign_in_records_db, clock):
    db = sign_in_records_db
    await sir.record_success(_request(), user_id="u-gone", method="password")
    await sir.record_failure(
        _request(), method="password", reason="invalid_credentials", user_id="u-gone"
    )
    await sir.record_lockout(_request(), method="password", user_id="u-gone")

    rows = (await db.execute(select(AuditLog).where(AuditLog.user_id == "u-gone"))).scalars()
    assert list(rows) == []
