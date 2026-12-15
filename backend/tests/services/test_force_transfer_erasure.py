"""#3176: what account erasure rewrites on a dual-control force-transfer request.

``force_transfer_changes`` is the per-row rule of
``services.force_transfer_erasure``: the subject's account id in
``target_user_id``, ``initiated_by_user_id`` and ``decided_by_user_id``
becomes its pseudonym, and the address beside an id that names the subject
(``initiated_by_email``, ``decided_by_email``) becomes the address's
pseudonym. Another admin's values, and an address beside another id, stay.
``cancels_request``: a request still pending when its initiator is erased is
cancelled (the four-eyes check could not recognise the initiator behind the
pseudonyms any more, #2767).
"""

from __future__ import annotations

from typing import Any

import pytest

from services.erasure_details import erasure_pseudonym
from services.force_transfer_erasure import (
    FORCE_TRANSFER_ACTOR_COLUMNS,
    FORCE_TRANSFER_EMAIL_COLUMNS,
    FORCE_TRANSFER_ID_COLUMNS,
    cancels_request,
    force_transfer_changes,
    subject_ids,
)

SUB = "google-oauth2|erased-3176"
EMAIL = "erased-3176@example.com"
OTHER = "google-oauth2|other-3176"
OTHER_EMAIL = "other-3176@example.com"


def _row(**values: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "target_user_id": "target-3176",
        "initiated_by_user_id": OTHER,
        "initiated_by_email": OTHER_EMAIL,
        "decided_by_user_id": None,
        "decided_by_email": None,
    }
    row.update(values)
    return row


def test_the_columns() -> None:
    assert [c.key for c in FORCE_TRANSFER_ID_COLUMNS] == [
        "target_user_id",
        "initiated_by_user_id",
        "decided_by_user_id",
    ]
    assert [c.key for c in FORCE_TRANSFER_EMAIL_COLUMNS] == [
        "initiated_by_email",
        "decided_by_email",
    ]
    assert [(i.key, e.key) for i, e in FORCE_TRANSFER_ACTOR_COLUMNS] == [
        ("initiated_by_user_id", "initiated_by_email"),
        ("decided_by_user_id", "decided_by_email"),
    ]


def test_subject_ids_map_the_sub_and_the_pseudonym_to_the_pseudonym() -> None:
    p = erasure_pseudonym(SUB)
    assert subject_ids(SUB) == {SUB: p, p: p}
    assert subject_ids(None, p) == {p: p}
    assert subject_ids(SUB, p) == {SUB: p, p: p}


def test_the_initiator() -> None:
    row = _row(initiated_by_user_id=SUB, initiated_by_email=EMAIL)
    assert force_transfer_changes(row, subject_ids(SUB)) == {
        "initiated_by_user_id": erasure_pseudonym(SUB),
        "initiated_by_email": erasure_pseudonym(EMAIL),
    }


def test_the_decider_leaves_the_initiator() -> None:
    row = _row(decided_by_user_id=SUB, decided_by_email=EMAIL)
    assert force_transfer_changes(row, subject_ids(SUB)) == {
        "decided_by_user_id": erasure_pseudonym(SUB),
        "decided_by_email": erasure_pseudonym(EMAIL),
    }


def test_the_target() -> None:
    row = _row(target_user_id=SUB)
    assert force_transfer_changes(row, subject_ids(SUB)) == {
        "target_user_id": erasure_pseudonym(SUB)
    }


def test_both_admins_and_the_target_at_once() -> None:
    row = _row(
        target_user_id=SUB,
        initiated_by_user_id=SUB,
        initiated_by_email=EMAIL,
        decided_by_user_id=SUB,
        decided_by_email="older-3176@example.com",
    )
    p = erasure_pseudonym(SUB)
    assert force_transfer_changes(row, subject_ids(SUB)) == {
        "target_user_id": p,
        "initiated_by_user_id": p,
        "initiated_by_email": erasure_pseudonym(EMAIL),
        "decided_by_user_id": p,
        # the address the account held when it decided: the id says whose
        "decided_by_email": erasure_pseudonym("older-3176@example.com"),
    }


def test_the_account_id_stored_as_the_address() -> None:
    """``admin.get("email") or admin_id``: a session without an address."""
    row = _row(initiated_by_user_id=SUB, initiated_by_email=SUB)
    p = erasure_pseudonym(SUB)
    assert force_transfer_changes(row, subject_ids(SUB)) == {
        "initiated_by_user_id": p,
        "initiated_by_email": p,
    }


def test_a_hex_account_id_stored_as_the_address_is_not_taken_for_a_pseudonym() -> None:
    sub = "f" * 64
    row = _row(initiated_by_user_id=sub, initiated_by_email=sub)
    p = erasure_pseudonym(sub)
    assert force_transfer_changes(row, subject_ids(sub)) == {
        "initiated_by_user_id": p,
        "initiated_by_email": p,
    }


def test_an_address_beside_the_pseudonym_is_rewritten() -> None:
    """The re-run passes the pseudonym too: a raw address beside it goes."""
    p = erasure_pseudonym(SUB)
    row = _row(initiated_by_user_id=p, initiated_by_email=EMAIL)
    assert force_transfer_changes(row, subject_ids(None, p)) == {
        "initiated_by_email": erasure_pseudonym(EMAIL)
    }


def test_a_row_already_pseudonymized_does_not_change() -> None:
    p = erasure_pseudonym(SUB)
    row = _row(
        target_user_id=p,
        initiated_by_user_id=p,
        initiated_by_email=erasure_pseudonym(EMAIL),
        decided_by_user_id=p,
        decided_by_email=p,
    )
    assert force_transfer_changes(row, subject_ids(SUB)) == {}


def test_a_pending_request_has_no_decider() -> None:
    row = _row(initiated_by_user_id=SUB, initiated_by_email=EMAIL)
    changes = force_transfer_changes(row, subject_ids(SUB))
    assert "decided_by_user_id" not in changes and "decided_by_email" not in changes


@pytest.mark.parametrize(
    "row",
    [
        # another admin's row, also one carrying the subject's former address
        _row(),
        _row(initiated_by_email=EMAIL),
        _row(decided_by_user_id=OTHER, decided_by_email=EMAIL),
        # a service-mode operator principal is never an account
        _row(initiated_by_user_id=f"operator:{EMAIL}", initiated_by_email=f"operator:{EMAIL}"),
    ],
)
def test_rows_of_other_people_stay(row: dict[str, Any]) -> None:
    assert force_transfer_changes(row, subject_ids(SUB)) == {}


def test_the_initiators_pending_request_is_cancelled() -> None:
    p = erasure_pseudonym(SUB)
    pending = _row(initiated_by_user_id=SUB, initiated_by_email=EMAIL, status="pending")
    assert cancels_request(pending, subject_ids(SUB))
    # the re-run and a row the erasure reached already: by the pseudonym
    assert cancels_request({**pending, "initiated_by_user_id": p}, subject_ids(None, p))


@pytest.mark.parametrize(
    "row",
    [
        # decided already
        _row(initiated_by_user_id=SUB, status="approved", decided_by_user_id=OTHER),
        _row(initiated_by_user_id=SUB, status="cancelled", decided_by_user_id=OTHER),
        _row(initiated_by_user_id=SUB, status="superseded", decided_by_user_id=OTHER),
        # the subject is the target, or another admin initiated it
        _row(target_user_id=SUB, status="pending"),
        _row(status="pending"),
        _row(initiated_by_email=EMAIL, status="pending"),
        # a service-mode operator is never an account
        _row(initiated_by_user_id=f"operator:{EMAIL}", status="pending"),
    ],
)
def test_other_requests_are_not_cancelled(row: dict[str, Any]) -> None:
    assert not cancels_request(row, subject_ids(SUB))
