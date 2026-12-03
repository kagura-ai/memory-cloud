"""Stored conversation turns: the per-context ``store_turns`` setting (#3091).

A context owner can let connected clients store whole conversation turns in a
private context. A turn arrives as a memory of type ``conversation``; where
the setting is on and effective, the write path stamps the row
``source = 'conversation_turn'`` (``models.memory.TURN_SOURCE``), counts it in
a pool of its own (``turn_memory_limit``, ``turns_per_day``) and keeps it out
of the automated passes and of the default lists.

This module holds the setting (turning it on and off, the notice, the
guards), the state the write path reads, and the block clients read. It is
a leaf below ``memory_service``, ``context_service`` and the routes.
"""

from __future__ import annotations

from typing import Any

from utils.logger import get_logger

logger = get_logger(__name__)

#: The version of the notice a caller acknowledges to turn the setting on.
TURN_NOTICE_VERSION = "1"
#: The longest retention period a context can set (days).
TURN_RETENTION_MAX_DAYS = 365
#: Whether the retention job that removes old turns is part of this code.
#: Until it is, the deployment switch cannot take effect (the setting cannot
#: be turned on and no row is ever stamped). Removed when the job ships.
RETENTION_SWEEP_IN_CODE = False


def deployment_enabled() -> bool:
    """Whether this deployment stores conversation turns: the switch
    ``STORE_TURNS_ENABLED`` and the retention job both present."""
    from config.settings import get_settings

    return bool(get_settings().store_turns_enabled) and RETENTION_SWEEP_IN_CODE


def warn_if_switch_ignored(settings: Any) -> None:
    """One startup warning when ``STORE_TURNS_ENABLED`` is set but cannot take
    effect yet (called where the settings are first built)."""
    if getattr(settings, "store_turns_enabled", False) and not RETENTION_SWEEP_IN_CODE:
        logger.warning(
            "store_turns_switch_ignored",
            reason="the retention job for stored turns is not part of this release",
        )
