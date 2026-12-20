"""#3245 job 2: ``services.lane_questions`` without a database.

The fixed question text per language, and the answers that never reach the
database: without ``confirmed_by_user`` (``unconfirmed``) and with the
deployment switch off (``not_open``). The database behaviour (the order, the
open cap, expiry, the answer rules, ``busy``, atomicity, ``no_room``, firm
against relayed, a repeat) is in
tests/integration/test_3245_lane_questions_db.py.
"""

from __future__ import annotations

from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from config.settings import get_settings
from services import lane_questions as lq


def test_the_question_is_a_fixed_sentence_per_language() -> None:
    assert lq.question_text("en") == lq.QUESTION_TEXT["en"]
    assert lq.question_text("ja") == lq.QUESTION_TEXT["ja"]
    # Any other value, or none: English.
    assert lq.question_text("fr") == lq.QUESTION_TEXT["en"]
    assert lq.question_text(None) == lq.QUESTION_TEXT["en"]
    # Never model-written: the item text is one of these constants.
    assert set(lq.QUESTION_TEXT) == {"en", "ja"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("confirmed", "enabled", "status"),
    [(False, True, "unconfirmed"), (False, False, "unconfirmed"), (True, False, "not_open")],
)
async def test_answers_that_never_reach_the_database(
    monkeypatch, confirmed: bool, enabled: bool, status: str
) -> None:
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", enabled)
    db = MagicMock()
    a, b = uuid4(), uuid4()
    result = await lq.answer(
        db,
        user_id="u-1",
        context_id=uuid4(),
        answers=[lq.Answer(a, "yes"), lq.Answer(b, "no"), lq.Answer(a, "no")],
        confirmed_by_user=confirmed,
        via="mcp",
    )
    # One item per memory (the first answer), no statement, no commit.
    assert result.items == [
        {"memory_id": str(a), "answer": "yes", "status": status},
        {"memory_id": str(b), "answer": "no", "status": status},
    ]
    assert db.mock_calls == []


@pytest.mark.asyncio
async def test_read_open_reads_nothing_with_the_deployment_switch_off(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
    db = MagicMock()
    assert await lq.read_open(db, user_id="u-1", context_id=uuid4()) == []
    assert await lq.open_count(db, user_id="u-1", context_id=uuid4()) == 0
    assert db.mock_calls == []
