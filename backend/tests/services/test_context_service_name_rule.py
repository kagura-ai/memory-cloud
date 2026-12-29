"""``ContextService.validate_context_name`` is as strict as the CHECK on ``contexts.name``."""

import pytest

from services.context_service import ContextService
from utils.exceptions import ValidationError


@pytest.mark.parametrize("name", ["default", "a", "a-b_c9", "x" * 100])
def test_a_valid_name_passes(name: str) -> None:
    ContextService.validate_context_name(name)


@pytest.mark.parametrize(
    "name",
    # Python's ``$`` also matches before a final newline; the CHECK does not.
    ["", "Notes", "my notes", "a.b", "x" * 101, "notes\n", "\nnotes", "notes\n\n", "a\nb"],
)
def test_an_invalid_name_is_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        ContextService.validate_context_name(name)
