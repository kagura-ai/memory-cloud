"""Data retention policies for Kagura Memory Cloud.

Defines the operation history retention, the bounds of the audit trail
retention settings (#3166) and the Working → Persistent
promotion rule. A memory, working or persistent, is kept until its owner or
writer deletes it (#3021): no age-based clean-up of working memories exists.
There is no per-plan retention here (plan tiers live in
``config.plan_tiers``).

Issue #2 - Phase 1: データ保持期間要件定義
"""

# ============================================================================
# Workspace operation history retention (#2739)
# ============================================================================

# Every entitled workspace keeps its operation history for the base number of
# days, ``OPERATION_HISTORY_RETENTION_DAYS`` (#3166; this default when unset).
# The ``history_retention_days`` add-on
# (``Workspace.addon_history_retention_days_bonus``) adds to it. The read API
# hides older rows and the daily purge deletes them.
DEFAULT_OPERATION_HISTORY_RETENTION_DAYS = 90
# Upper bound of the add-on bonus (about ten years), checked by the billing push
# and the admin quota endpoint and applied again when the retention is computed,
# so a sum of several add-on rows cannot exceed it either.
OPERATION_HISTORY_MAX_RETENTION_BONUS_DAYS = 3650

# Bounds of the retention settings (#3166). Each minimum is one day above the
# window the append-only triggers hard-code (operation history: rows newer than
# 29 days of a live workspace; ``audit_logs``: rows newer than 89 days), so no
# configured purge reaches a row the database refuses to delete. ``audit_logs``
# also stays above the sync prune's 90 days. 0 keeps every ``audit_logs`` row.
OPERATION_HISTORY_MIN_RETENTION_DAYS = 30
AUDIT_LOG_MIN_RETENTION_DAYS = 90
AUDIT_TRAIL_MAX_RETENTION_DAYS = 36500


def operation_history_base_days() -> int:
    """The configured base retention of operation history (#3166).

    Returns:
        ``OPERATION_HISTORY_RETENTION_DAYS`` (default 90).
    """
    from config.settings import get_settings

    return get_settings().operation_history_retention_days


def operation_history_retention_days(bonus_days: int | None) -> int:
    """Effective operation history retention: the base plus the add-on bonus.

    Args:
        bonus_days: ``Workspace.addon_history_retention_days_bonus``; ``None``
            (a workspace row that no longer exists) reads as no bonus.

    Returns:
        Days, at least the base (``operation_history_base_days``).
    """
    bonus = min(max(bonus_days or 0, 0), OPERATION_HISTORY_MAX_RETENTION_BONUS_DAYS)
    return operation_history_base_days() + bonus


# ============================================================================
# Working → Persistent 自動移行条件
# ============================================================================


def should_promote_to_persistent(
    access_count: int,
    age_days: int,
    importance: float,
    accessed_by_clients: list[str],
) -> bool:
    """Working → Persistent 移行判定.

    Issue #1 specification:
    - access_count >= 3
    - age_days >= 7
    - importance >= 0.7
    - len(set(accessed_by_clients)) >= 2

    Args:
        access_count: アクセス回数
        age_days: 作成からの日数
        importance: 重要度 (0.0-1.0)
        accessed_by_clients: アクセスしたクライアント一覧

    Returns:
        True if should promote

    Example:
        >>> should_promote_to_persistent(5, 10, 0.8, ["claude", "gpt"])
        True
    """
    # アクセス回数が多い
    if access_count >= 3:
        return True

    # 作成から7日経過
    if age_days >= 7:
        return True

    # 重要度が高い
    if importance >= 0.7:
        return True

    # 複数のクライアントからアクセス
    if len(set(accessed_by_clients)) >= 2:
        return True

    return False
