"""Deployment-level switches for the stored BYOK keys (#1569, #3393).

``ENABLE_BYOK=false`` (#1167) only blocks *provisioning*; keys stored before
the flip keep being resolved by the LLM, embedding and reranker services.
``RESOLVE_STORED_BYOK_KEYS=false`` is the opt-in hardening that makes those
three services skip their ``external_api_keys`` lookups and resolve the
platform env/settings credential only — "BYOK off" then means off.

``BYOK_KEY_KINDS`` (#3393) names the kinds of keys the deployment accepts and
resolves: a service whose kind is not named skips its lookup the same way, and
the external-key routes refuse a provider none of whose kinds is named.

The three services call :func:`stored_byok_keys_disabled` right before their
lookup so the switches are checked in one place and logged once per process.
"""

from __future__ import annotations

from typing import Literal

from config.constants import BYOK_KEY_KINDS
from config.settings import Settings, get_settings
from utils.exceptions import KeyKindNotAcceptedError
from utils.logger import get_logger

logger = get_logger(__name__)

ByokKeyKind = Literal["llm", "embedding", "reranker"]

# What a stored key of each provider is used for. An OpenAI key serves the
# language models and the embeddings. A provider that is not listed here is
# stored but read by no service; it is accepted only while every kind is.
PROVIDER_KEY_KINDS: dict[str, frozenset[str]] = {
    "openai": frozenset({"llm", "embedding"}),
    "anthropic": frozenset({"llm"}),
    "gemini": frozenset({"llm"}),
    "self_hosted": frozenset({"llm"}),
    "ollama_cloud": frozenset({"llm"}),
    "voyage": frozenset({"reranker"}),
    "cohere": frozenset({"reranker"}),
}

# Log a switch the first time it actually skips a lookup, then stay quiet:
# one line per call would flood a deployment that runs this on every request.
_disabled_logged: set[str] = set()


def stored_key_kind_resolved(settings: Settings, kind: ByokKeyKind) -> bool:
    """Whether a stored key of ``kind`` is used on this deployment."""
    return settings.resolve_stored_byok_keys and kind in settings.byok_key_kind_set


def stored_byok_keys_disabled(kind: ByokKeyKind) -> bool:
    """True when this deployment must ignore the stored keys of ``kind``.

    False with the default settings. Emits ``byok_key_resolution_disabled``
    once per process and kind the first time it returns True.
    """
    settings = get_settings()
    if stored_key_kind_resolved(settings, kind):
        return False
    if kind not in _disabled_logged:
        _disabled_logged.add(kind)
        logger.info(
            "byok_key_resolution_disabled",
            kind=kind,
            hint=(
                "RESOLVE_STORED_BYOK_KEYS=false or a BYOK_KEY_KINDS without this kind: "
                "its external_api_keys rows are ignored and the platform credential is used"
            ),
        )
    return True


def accepted_key_kinds(settings: Settings) -> list[str]:
    """The kinds of keys a workspace may store now, in canonical order."""
    if not settings.enable_byok:
        return []
    return [kind for kind in BYOK_KEY_KINDS if kind in settings.byok_key_kind_set]


def reranker_keys_offered(settings: Settings) -> bool:
    """Whether a workspace may store a reranker key here and recalls use it."""
    return settings.enable_reranking and "reranker" in accepted_key_kinds(settings)


def refuse_unaccepted_key_kind(provider: str) -> None:
    """Refuse to store or enable a key whose kind the deployment does not accept.

    Asks ``BYOK_KEY_KINDS`` only; ``ENABLE_BYOK`` has its own gate.

    Raises:
        KeyKindNotAcceptedError: 403 ``BYOK-001``.
    """
    accepted = get_settings().byok_key_kind_set
    kinds = PROVIDER_KEY_KINDS.get(provider, frozenset(BYOK_KEY_KINDS))
    if provider in PROVIDER_KEY_KINDS:
        if kinds & accepted:
            return
    elif kinds <= accepted:
        return
    raise KeyKindNotAcceptedError(
        provider=provider, accepted_kinds=[kind for kind in BYOK_KEY_KINDS if kind in accepted]
    )
