"""The notice a workspace owner confirms before a reranker key is used (#3393).

With a stored Voyage AI or Cohere key, a recall that reranks sends the search
query and the text of the candidate memories to that provider. A request that
stores or enables such a key therefore names the version of the provider's
notice the owner was shown; :func:`record_notice` writes it down in the same
transaction as the change.

The notice text itself is shown by the client. Raise a provider's version here
whenever its text changes in substance: a client that still shows the previous
text is refused (``BYOK-002``, ``reason: outdated``).
"""

from __future__ import annotations

from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from models.reranker_key_notice import RerankerKeyNotice
from utils.exceptions import RerankerKeyNoticeRequiredError
from utils.logger import get_logger

logger = get_logger(__name__)

# The current notice of each provider. A version names its provider, so the
# confirmation of one provider's notice never passes for the other's.
VOYAGE_NOTICE_VERSION = "voyage-2026-12-31"
COHERE_NOTICE_VERSION = "cohere-2026-12-31"
RERANKER_NOTICE_VERSIONS: dict[str, str] = {
    "voyage": VOYAGE_NOTICE_VERSION,
    "cohere": COHERE_NOTICE_VERSION,
}


def require_notice(provider: str, acknowledged_version: str | None) -> str | None:
    """The notice version to record for a key of ``provider``.

    Args:
        provider: The key's provider.
        acknowledged_version: What the request confirms.

    Returns:
        The provider's current version, or None for a provider without a notice
        (the acknowledgement is then ignored).

    Raises:
        RerankerKeyNoticeRequiredError: 422 ``BYOK-002``, nothing or another
            version was confirmed.
    """
    current = RERANKER_NOTICE_VERSIONS.get(provider)
    if current is None or acknowledged_version == current:
        return current
    raise RerankerKeyNoticeRequiredError(
        provider=provider,
        notice_version=current,
        reason="outdated" if acknowledged_version else "missing",
    )


async def record_notice(
    db: AsyncSession,
    *,
    user_id: str,
    workspace_id: UUID,
    context_id: UUID | None,
    provider: str,
    version: str,
) -> None:
    """Write the acknowledgement; the caller commits it with its change.

    Call it before the key row is written: the insert locks the account's row
    first, as an account erasure does before it deletes the account's keys.
    """
    db.add(
        RerankerKeyNotice(
            user_id=user_id,
            workspace_id=workspace_id,
            context_id=context_id,
            provider=provider,
            notice_version=version,
        )
    )
    await db.flush()
    logger.info(
        "reranker_key_notice_acknowledged",
        user_id=user_id,
        workspace_id=str(workspace_id),
        context_id=str(context_id) if context_id else None,
        provider=provider,
        notice_version=version,
    )
