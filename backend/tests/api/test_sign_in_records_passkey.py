"""Sign-in rows of the passkey sign-in and the passkey second step (#3164).

With the software authenticator of ``test_passkeys``: a passkey sign-in
writes one ``sign_in_succeeded`` row; refused assertions write one coalesced
``sign_in_failed`` row per window for the account, and the assertion that
spends the account's passkey counter one ``sign_in_locked`` row. A credential
no account has is stored only as a keyed hash. The second step of a password
sign-in records ``password_passkey`` the same way, on the shared budget.
"""

from __future__ import annotations

import pytest

from api.routes import passkeys as pk
from services import sign_in_records as sir
from services.audit_log_catalog import (
    SIGN_IN_FAILED_ACTION,
    SIGN_IN_LOCKED_ACTION,
    SIGN_IN_SUCCEEDED_ACTION,
)
from tests.api.test_mfa_passkey_step import (  # noqa: F401  (fixtures)
    finish,
    password_account,
    pending,
    snapshot,
    step,
)
from tests.api.test_passkeys import (  # noqa: F401  (fixtures)
    Authenticator,
    attempts,
    ceremony,
    enrolled,
    sign_in,
)
from utils.exceptions import MemoryCloudException, RateLimitError

MAX = pk.auth._MAX_LOGIN_ATTEMPTS


@pytest.mark.asyncio
async def test_a_passkey_sign_in_writes_one_success_row(
    db_session,
    ceremony,  # noqa: F811
    attempts,  # noqa: F811
    sign_in_sink,
):
    owner = await enrolled(db_session, ceremony)

    await sign_in(db_session, owner, ceremony, count=2)

    (row,) = sign_in_sink.rows
    assert (row.action, row.user_id, row.user_metadata) == (
        SIGN_IN_SUCCEEDED_ACTION,
        owner.user_id,
        {"method": "passkey"},
    )
    assert row.ip_address == "127.0.0.1"


@pytest.mark.asyncio
async def test_refused_assertions_coalesce_and_the_spending_one_locks(
    db_session,
    ceremony,  # noqa: F811
    attempts,  # noqa: F811
    sign_in_sink,
):
    owner = await enrolled(db_session, ceremony)
    for _ in range(pk._SIGN_IN_ATTEMPTS):
        with pytest.raises(MemoryCloudException, match="Invalid passkey"):
            await sign_in(db_session, owner, ceremony, count=1)
    with pytest.raises(RateLimitError):
        await sign_in(db_session, owner, ceremony, count=2)

    (failed,) = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert failed.user_id == owner.user_id
    assert failed.user_metadata["method"] == "passkey"
    assert failed.user_metadata["reason"] == "invalid_passkey"
    assert failed.user_metadata["count"] == pk._SIGN_IN_ATTEMPTS
    (locked,) = sign_in_sink.of(SIGN_IN_LOCKED_ACTION)
    assert locked.user_id == owner.user_id
    assert sign_in_sink.of(SIGN_IN_SUCCEEDED_ACTION) == []


@pytest.mark.asyncio
async def test_an_unknown_credential_is_stored_as_a_keyed_hash(
    db_session,
    ceremony,  # noqa: F811
    attempts,  # noqa: F811
    sign_in_sink,
):
    owner = await enrolled(db_session, ceremony)
    stranger = Authenticator()  # a key nobody registered

    with pytest.raises(MemoryCloudException, match="Invalid passkey"):
        await sign_in(db_session, owner, stranger, count=1)

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_FAILED_ACTION
    assert row.user_id == sir.ANONYMOUS_ACTOR
    assert row.new_value_hash == sir.identifier_hash(stranger.credential_id.hex())
    assert stranger.credential_id.hex() not in repr(row.user_metadata)


@pytest.mark.asyncio
async def test_the_passkey_second_step_records_success(
    db_session,
    step,  # noqa: F811
    sign_in_sink,
):
    owner = snapshot(await password_account(db_session, step.device))
    token = pending(step.redis, owner)

    await finish(db_session, owner, step.device, token, count=2)

    (row,) = sign_in_sink.rows
    assert row.action == SIGN_IN_SUCCEEDED_ACTION
    assert row.user_metadata == {"method": "password_passkey"}


@pytest.mark.asyncio
async def test_refused_second_steps_coalesce_and_the_spending_one_locks(
    db_session,
    step,  # noqa: F811
    sign_in_sink,
):
    owner = snapshot(await password_account(db_session, step.device))
    for n in range(MAX):
        token = pending(step.redis, owner, token=f"tok-{n}")
        with pytest.raises(MemoryCloudException):
            await finish(db_session, owner, step.device, token, count=1)

    (failed,) = sign_in_sink.of(SIGN_IN_FAILED_ACTION)
    assert failed.user_metadata["method"] == "password_passkey"
    assert failed.user_metadata["reason"] == "invalid_passkey"
    assert failed.user_metadata["count"] == MAX
    (locked,) = sign_in_sink.of(SIGN_IN_LOCKED_ACTION)
    assert locked.user_metadata == {"method": "password_passkey"}
