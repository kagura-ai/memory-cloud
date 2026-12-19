"""Names shared by the user facts lane and the stores that filter for it (#3068).

The lane (``services.user_facts_lane``) reads two kinds of rows: those typed
``fact`` (as released in #3014) and, where the deployment enables the
server-side mark (``services.user_fact_mark``), rows the server judged to state
something about the user, delivered only to their author and the author's
linked accounts. The second arm travels to the store builders as the internal
recall filter key :data:`USER_FACTS_ARM_FILTER_KEY`, whose value is the sorted
list of those author ids. The vector point carries :data:`USER_FACT_PAYLOAD_KEY`
``true`` only while the row's mark is valid.
"""

from __future__ import annotations

from typing import Any

# The memory type the lane reads for every reader of the context.
USER_FACTS_TYPE = "fact"
# The types the server-side mark never judges (lowercased): ``fact`` rows are in
# the lane by their type, ``time`` rows are scheduled reminders. Read by
# ``services.user_fact_mark`` and by ``services.memory_counts.lane_size``.
MARK_SKIPPED_TYPES: frozenset[str] = frozenset({USER_FACTS_TYPE, "time"})
# Internal recall filter key, set only by ``user_facts_lane.lane_filters`` in
# place of ``type``; recall strips a caller's.
USER_FACTS_ARM_FILTER_KEY = "_user_facts_arm"
# The vector payload key of a valid mark (absent otherwise; ``false`` after a
# revert). Indexed as a bool (``db.qdrant.LATE_PAYLOAD_INDEXES``).
USER_FACT_PAYLOAD_KEY = "user_fact"
# #3245: the ranges of a context's lane caps (``context_search_configs``
# ``user_facts_lane_rows`` / ``user_facts_lane_chars``; NULL keeps the lane as
# released). Here, in a leaf module, so the schemas and the model share them.
USER_FACTS_LANE_ROWS_MIN = 1
USER_FACTS_LANE_ROWS_MAX = 20
USER_FACTS_LANE_CHARS_MIN = 500
USER_FACTS_LANE_CHARS_MAX = 20_000


def arm_author_ids(filters: Any) -> list[str] | None:
    """The author ids of the marked arm in ``filters``, or ``None``.

    ``None`` when the key is absent. A malformed value (not a non-empty list of
    non-empty strings) yields ``[]``: the store builders then read the ``fact``
    arm only, so a broken value never widens a search.
    """
    if not isinstance(filters, dict) or USER_FACTS_ARM_FILTER_KEY not in filters:
        return None
    raw = filters[USER_FACTS_ARM_FILTER_KEY]
    if not isinstance(raw, (list, tuple)) or not raw:
        return []
    if not all(isinstance(author, str) and author for author in raw):
        return []
    return sorted(set(raw))
