"""#3149: hybrid weights a recall/search request carries for itself.

``semantic_weight`` / ``bm25_weight`` on a request rank that one response with
the weighted fusion of the two legs, whatever the context's stored weights and
fusion are. Nothing is written: the context's config (and a sync feed's lock on
it) stays as it is.

One rule for every surface (REST recall, share-key recall, public search, MCP
recall, public MCP recall): both or neither, each a number from 0 to 1, the
two summing to 1 within ``WEIGHT_SUM_TOLERANCE``, and only with the hybrid
search mode (an omitted mode counts as hybrid).
"""

from __future__ import annotations

import math
from typing import Any

# The pair is the caller's own numbers, so the tolerance is float rounding only.
WEIGHT_SUM_TOLERANCE = 1e-6

# The fusion a request with weights runs. ``rrf`` would ignore the weights.
REQUEST_WEIGHTS_FUSION = "weighted"


def validate_hybrid_weights(
    semantic_weight: Any, bm25_weight: Any, search_mode: Any
) -> tuple[float, float] | None:
    """Check a request's weight pair; ``None`` when it carries neither.

    Args:
        semantic_weight: The request's ``semantic_weight`` (``None`` when absent).
        bm25_weight: The request's ``bm25_weight`` (``None`` when absent).
        search_mode: The request's ``search_mode``; ``None`` (omitted) counts
            as hybrid.

    Returns:
        ``(semantic_weight, bm25_weight)`` as floats, or ``None``.

    Raises:
        ValueError: A half pair, a value that is not a number from 0 to 1, a
            pair not summing to 1, or weights with a non-hybrid search mode.
    """
    if semantic_weight is None and bm25_weight is None:
        return None
    if semantic_weight is None or bm25_weight is None:
        raise ValueError("semantic_weight and bm25_weight go together: send both or neither.")
    for name, value in (("semantic_weight", semantic_weight), ("bm25_weight", bm25_weight)):
        if (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not math.isfinite(value)
            or not 0.0 <= value <= 1.0
        ):
            raise ValueError(f"{name} must be a number from 0 to 1.")
    if abs(semantic_weight + bm25_weight - 1.0) > WEIGHT_SUM_TOLERANCE:
        raise ValueError("semantic_weight and bm25_weight must sum to 1.")
    if search_mode is not None and search_mode != "hybrid":
        raise ValueError("semantic_weight and bm25_weight need search_mode 'hybrid'.")
    return float(semantic_weight), float(bm25_weight)
