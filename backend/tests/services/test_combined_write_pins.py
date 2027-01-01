"""The request digest of a combined write, pinned (#3416).

A receipt lives as long as its memory, so a stored digest is compared with the
retries of every later release. The three requests cover the fields a combined
write may carry; the literals were computed before the receipts got a caller
scope.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from models.schemas import RememberRequest
from services.memory_service import _combined_write_hash, _validate_combined_write

CTX = UUID("00000000-0000-4000-8000-000000000001")
OBS: list[dict[str, Any]] = [
    {"metric": "weight", "value": 70.5, "unit": "kg", "measured_at": "2026-03-10T08:00:00Z"}
]


@pytest.mark.parametrize(
    ("over", "tags_normalize", "dedupe", "pinned"),
    [
        (
            {"observations": OBS},
            False,
            "suggest",
            "ba9d04ddf155142abe0038686c4bd22e21cd55416ec85d96e43a5c62d47f65bb",
        ),
        (
            {
                "observations": [*OBS, {"metric": "sets", "value": 5}],
                "tags": ["b", "a"],
                "importance": 0.8,
                "context_summary": "After the run.",
                "observed_at": "2026-03-10",
                "details": {"device": "scale"},
                "context": {"context_id": str(CTX)},
            },
            True,
            "check",
            "3bd5a215fdaadb73770c2db0a100391b33dda4e00a1ed3961adac639c5d2b89c",
        ),
        (
            {
                "observations": [{"metric": "m", "value": 1}] * 50,
                "delivery_mode": "always",
                "supersedes": "00000000-0000-4000-8000-000000000002",
                "source_uri": "https://example.org/a",
                "source_type": "url",
            },
            False,
            "off",
            "181a208d0612eea57629cbd7b00474e45db648a37259aba766698ba6ec7b5fdd",
        ),
    ],
    ids=["plain", "with-options", "fifty-observations"],
)
def test_the_digest_of_a_combined_write_is_pinned(
    over: dict[str, Any], tags_normalize: bool, dedupe: str, pinned: str
) -> None:
    request = RememberRequest(
        summary="Morning weigh-in after the long run.",
        content="c",
        type="note",
        idempotency_key="k-1",
        **over,
    )
    _key, observations = _validate_combined_write(request)
    assert (
        _combined_write_hash(
            request,
            observations,
            context_id=CTX,
            tags_normalize=tags_normalize,
            dedupe=dedupe,
        )
        == pinned
    )
