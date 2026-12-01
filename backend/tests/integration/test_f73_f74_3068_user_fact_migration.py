"""Migration round-trip for f73_3068_llm_log_user_fact and f74_3068_user_fact_mark (#3068).

1. f73 widens ``valid_llm_call_log_caller`` with ``'user_fact_mark'`` (appended,
   validated); its downgrade restores the previous CHECK validated when no such
   row exists, and keeps a ``user_fact_mark`` row (append-only ledger) with the
   restored CHECK ``NOT VALID``; the next upgrade validates it again.
2. f74 adds the nullable ``memories.user_fact`` / ``user_fact_digest`` columns
   and its downgrade drops them; both re-run.

The ledger row is deleted at the end: a leftover ``llm_call_log`` row would show
up in the all-workspace cost aggregation tests that share the database.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text

from tests.integration.test_alembic_migrations import (
    _downgrade_to,
    _reset_alembic_state,
    _sync_engine,
    _upgrade_to,
)

PRIOR = "f71_3020_supersede_apply_switch"
F73 = "f73_3068_llm_log_user_fact"
F74 = "f74_3068_user_fact_mark"


def _caller_check(conn) -> str:
    return conn.execute(
        text(
            "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
            "WHERE conname = 'valid_llm_call_log_caller'"
        )
    ).scalar_one()


def _validated(conn) -> bool:
    return conn.execute(
        text("SELECT convalidated FROM pg_constraint WHERE conname = 'valid_llm_call_log_caller'")
    ).scalar_one()


def _columns(conn) -> dict[str, tuple[str, str, str | None]]:
    rows = conn.execute(
        text(
            "SELECT column_name, data_type, is_nullable, column_default "
            "FROM information_schema.columns WHERE table_name = 'memories' "
            "AND column_name IN ('user_fact', 'user_fact_digest')"
        )
    ).all()
    return {r[0]: (r[1], r[2], r[3]) for r in rows}


def test_f73_f74_round_trip() -> None:
    _reset_alembic_state()
    engine = _sync_engine()
    ledger_user = f"f73-migration-test-{uuid.uuid4().hex[:8]}"
    try:
        _upgrade_to(PRIOR)
        with engine.connect() as conn:
            assert "'user_fact_mark'" not in _caller_check(conn)
            assert _columns(conn) == {}

        _upgrade_to(F74)
        with engine.connect() as conn:
            check = _caller_check(conn)
            assert check.index("'supersede_verify'") < check.index("'user_fact_mark'")
            assert _validated(conn) is True
            assert _columns(conn) == {
                "user_fact": ("boolean", "YES", None),
                "user_fact_digest": ("character varying", "YES", None),
            }

        _downgrade_to(F73)
        with engine.connect() as conn:
            assert _columns(conn) == {}
            assert "'user_fact_mark'" in _caller_check(conn)

        _downgrade_to(PRIOR)
        with engine.connect() as conn:
            assert "'user_fact_mark'" not in _caller_check(conn)
            assert _validated(conn) is True

        _upgrade_to(F74)
        with engine.connect() as conn:
            conn.execute(
                text(
                    "INSERT INTO llm_call_log "
                    "(occurred_at, user_id, workspace_id, context_id, caller, call_type, "
                    "provider, model, input_tokens, output_tokens) "
                    "VALUES (now(), :uid, :ws, :ctx, 'user_fact_mark', 'completion', "
                    "'openai', 'gpt-5-nano', 10, 5)"
                ),
                {"uid": ledger_user, "ws": str(uuid.uuid4()), "ctx": str(uuid.uuid4())},
            )
            conn.commit()

        _downgrade_to(PRIOR)
        with engine.connect() as conn:
            kept = conn.execute(
                text("SELECT count(*) FROM llm_call_log WHERE user_id = :u"), {"u": ledger_user}
            ).scalar_one()
            assert kept == 1, "downgrade must keep ledger rows"
            assert "'user_fact_mark'" not in _caller_check(conn)
            assert _validated(conn) is False
            assert _columns(conn) == {}

        _upgrade_to(F74)
        with engine.connect() as conn:
            assert "'user_fact_mark'" in _caller_check(conn)
            assert _validated(conn) is True
            assert set(_columns(conn)) == {"user_fact", "user_fact_digest"}
    finally:
        try:
            _upgrade_to("head")
            with engine.connect() as conn:
                conn.execute(
                    text("DELETE FROM llm_call_log WHERE user_id = :u"), {"u": ledger_user}
                )
                conn.commit()
        finally:
            engine.dispose()
