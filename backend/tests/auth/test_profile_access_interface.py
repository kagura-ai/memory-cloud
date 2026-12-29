"""The shared interface of the host profile access decision (#3388).

What the sign-in paths, the request paths and e-mail sign-up build on: the two
answers of a decision that does not allow, and the failure reason a refusal is
recorded under. No test here opens a database.
"""

from __future__ import annotations

import inspect

import pytest
import structlog
from fastapi import FastAPI
from fastapi.testclient import TestClient

from auth.sign_in_policy import policy_unavailable_error
from services.audit_envelope import CLOSED_VALUE_KEYS
from services.audit_log_catalog import SIGN_IN_FAILED_ACTION
from services.sign_in_records import FAILURE_REASONS
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    MemoryCloudException,
)

ANSWERS = [HostProfileAccessRefusedError, HostProfileAccessUnavailableError]


# --- the two answers ---------------------------------------------------------------


def test_the_refusal_is_one_fixed_answer():
    error = HostProfileAccessRefusedError()
    assert (error.status_code, error.error_code, error.message, error.details, error.log_level) == (
        403,
        "AUTH-315",
        "This sign-in is not available here.",
        {},
        "info",
    )


def test_the_unavailable_answer_is_the_sign_in_policys():
    error, policys = HostProfileAccessUnavailableError(), policy_unavailable_error()
    assert (error.status_code, error.error_code) == (503, "AUTH-304")
    assert (error.status_code, error.error_code, error.message) == (
        policys.status_code,
        policys.error_code,
        policys.message,
    )
    assert error.log_level == "error"
    assert error.details == {}


@pytest.mark.parametrize("answer", ANSWERS)
def test_neither_takes_an_argument(answer):
    """Nothing about the request can reach the body."""
    assert list(inspect.signature(answer).parameters) == []
    with pytest.raises(TypeError):
        answer("u-1")
    with pytest.raises(TypeError):
        answer(user_id="u-1")


@pytest.mark.parametrize("answer", ANSWERS)
def test_the_wire_answers(answer):
    from api.main import memory_cloud_exception_handler

    app = FastAPI()
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]

    @app.get("/probe")
    async def _probe() -> None:
        raise answer()

    expected = answer()
    with structlog.testing.capture_logs() as logs:
        response = TestClient(app).get("/probe")
    assert response.status_code == expected.status_code
    assert response.json() == {
        "error": expected.error_code,
        "message": expected.message,
        "details": {},
    }
    (line,) = [entry for entry in logs if entry["event"] == "exception_occurred"]
    assert line["log_level"] == expected.log_level


# --- the failure reason ------------------------------------------------------------


def test_the_failure_reason_of_a_refusal():
    assert "profile_not_allowed" in FAILURE_REASONS
    assert FAILURE_REASONS[-1] == "other"
    assert len(FAILURE_REASONS) == len(set(FAILURE_REASONS))
    assert "profile_not_allowed" in CLOSED_VALUE_KEYS[SIGN_IN_FAILED_ACTION]["reason"]
