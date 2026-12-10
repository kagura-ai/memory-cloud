"""#3147: get_usage lists the stored-turn pool by the same rule as the plan
route and /system/info (``turn_store.storage_available_for_plan``)."""

import inspect

from mcp_server.tools import usage


def test_get_usage_reads_storage_available() -> None:
    # The import is local to the handler, so check the handler's source.
    src = inspect.getsource(usage.handle_get_usage)
    assert "from services.turn_store import storage_available_for_plan" in src
    assert "deployment_enabled" not in src


def test_pool_hidden_when_turns_are_not_stored_and_none_held() -> None:
    assert usage._turn_memories(0, 1000, False) == {}


def test_pool_listed_when_turns_are_held_even_if_storage_is_off() -> None:
    assert usage._turn_memories(10, 1000, False) == {
        "turn_memories": {"used": 10, "limit": 1000, "percentage": 1.0}
    }


def test_pool_listed_when_turns_are_stored() -> None:
    assert usage._turn_memories(0, 1000, True) == {
        "turn_memories": {"used": 0, "limit": 1000, "percentage": 0}
    }
