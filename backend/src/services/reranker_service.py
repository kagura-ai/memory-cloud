"""Reranker service with multi-provider support.

Issue #105: Add multiple reranker options (Voyage AI, Cohere).
Issue #70: Add Ollama as local reranker provider.
Issue #1160: Renamed the local reranker provider key ollama → self_hosted and
normalized its transport to the OpenAI-compatible ``/v1/completions`` endpoint
(served by both Ollama and vLLM), so any self-hosted OpenAI-compatible backend
can drive prompt-based reranking.

Architecture:
- RerankerProvider: Abstract base class for reranker providers
- VoyageReranker: Voyage AI implementation (rerank-3-lite default)
- CohereReranker: Cohere implementation (rerank-v5.0-fast default)
- SelfHostedReranker: Self-hosted OpenAI-compatible reranker (registers under
  the "self_hosted" provider key; no API key needed for keyless backends)
- VLLMReranker: Local true cross-encoder via an OpenAI/Jina-style /v1/rerank
  endpoint (vLLM/TEI/Infinity); selected when settings.rerank_base_url is set.
  Issue #2020: wraps query/documents in the Qwen3-Reranker prompt template
  when the served model is a Qwen3 reranker (RERANK_PROMPT_FORMAT)
  Issue #2033: SelfHostedReranker asks a Qwen3 reranker the same template on
  Ollama's /api/generate and scores the yes/no logprobs; a rerank whose scores
  carry no ranking raises RerankNotDiscriminatingError (fail open)
- RerankerService: Factory pattern to select active provider from DB
"""

from __future__ import annotations

import asyncio
import math
import re
from abc import ABC, abstractmethod
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any
from uuid import UUID

import httpx
from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from config.constants import RERANK_PROMPT_FORMATS, RERANKER_PROVIDER_MODELS
from config.plan_tiers import has_feature
from models.auth import Context, ExternalAPIKey, Workspace
from repositories.config_repository import ContextSearchConfigRepository
from utils.content_chunks import rerank_document
from utils.encryption import get_encryptor
from utils.exceptions import CohereError, VoyageError
from utils.logger import get_logger
from utils.prompt_text import neutralise_control_tokens
from utils.url_redact import redact_generic_url

if TYPE_CHECKING:
    from config.settings import Settings
    from models.config import ContextSearchConfig

logger = get_logger(__name__)

# Provider constants (must match external_keys.py for API-key providers)
RERANKER_PROVIDERS = {"cohere", "voyage"}

# Time limit of one Voyage or Cohere rerank call, in seconds: given to the
# provider's async client as its request timeout and enforced around the call,
# so a call that does not answer fails like any other provider error and the
# recall falls back to the un-reranked results (well before the MCP recall
# tool's own 60-second timeout).
RERANK_PROVIDER_TIMEOUT_SECONDS = 15.0


def _provider_status(exc: BaseException, attribute: str) -> int | None:
    """The HTTP status a provider error carries in ``attribute``, if any."""
    status = getattr(exc, attribute, None)
    return status if isinstance(status, int) and not isinstance(status, bool) else None


# Hard-floor default self-hosted (Ollama-engine) reranker model. This is an
# Ollama-registry model id, so a pure-vLLM self-hosted stack MUST override it
# via settings.self_hosted_rerank_model (env SELF_HOSTED_RERANK_MODEL) — the
# ops-level default that normally supplies this value; this constant is only
# the fallback when that setting is explicitly blanked. Keep the two in sync.
DEFAULT_SELF_HOSTED_RERANK_MODEL = "dengcao/Qwen3-Reranker-8B:Q5_K_M"

# Built-in fallback model name served behind settings.rerank_base_url
# (e.g. vLLM `--served-model-name`). The ops-level default is
# settings.rerank_model (env RERANK_MODEL, same default value); this constant
# is the hard floor used when RERANK_MODEL is explicitly blanked. Keep the two
# literals in sync.
DEFAULT_VLLM_RERANK_MODEL = "qwen3-reranker-0.6b"

# Qwen3-Reranker prompt template (#2020). The model is trained on this exact
# chat layout; fed raw text, its yes/no logit barely separates relevant from
# irrelevant documents and rerank does worse than no rerank. Split the way the
# model card and vLLM's qwen3_reranker example build a score / rerank request:
# the query carries the system prefix + instruction + query, every document
# carries the document + the assistant suffix, and the server concatenates them.
QWEN3_RERANK_PREFIX = (
    "<|im_start|>system\nJudge whether the Document meets the requirements based on "
    'the Query and the Instruct provided. Note that the answer can only be "yes" or '
    '"no".<|im_end|>\n<|im_start|>user\n'
)
QWEN3_RERANK_SUFFIX = "<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n"
# The model card's default task instruction, used when RERANK_INSTRUCTION
# (settings.rerank_instruction) is empty — the only copy of this literal.
DEFAULT_QWEN3_RERANK_INSTRUCTION = (
    "Given a web search query, retrieve relevant passages that answer the query"
)

# Memory text and the query are neutralised with the shared #2020 helper
# (utils.prompt_text): every Qwen3 added-token spelling is broken before it
# enters a template, so stored text cannot close the Document slot.


class RerankNotDiscriminatingError(RuntimeError):
    """A rerank whose scores carry no ranking (#2033).

    Every output was unparseable or failed, or every candidate scored 0 (the
    measured all-"0" of a Qwen3 reranker behind the generic score prompt).
    Writing those scores over hybrid_score would erase the hybrid order's
    signal, so the call raises and SearchService fails open
    (``rerank_failed_open``) to the un-reranked results.
    """


class RerankGenerateUnsupportedError(RuntimeError):
    """SELF_HOSTED_BASE_URL serves no Ollama ``/api/generate`` (HTTP 404, #2033).

    The qwen3 format of SelfHostedReranker needs Ollama's native API; a vLLM
    backend 404s it. Raised for the whole call (one clear failure, logged once
    per process as ``self_hosted_rerank_generate_unsupported``) instead of
    every document failing on its own.
    """


# self_hosted_rerank_generate_unsupported is logged once per process.
_GENERATE_UNSUPPORTED_WARNED = False

# self_hosted_reranker_not_configured is logged once per process.
_SELF_HOSTED_NOT_CONFIGURED_WARNED = False

# Share of documents SelfHostedReranker may leave unscored (failed or
# unparseable) before the call fails open (#2033). Up to it, unscored
# documents keep their hybrid order after the scored ones, with a score
# floored under the lowest scored one (#2084); above it, they would make up too much of the "ranking".
SELF_HOSTED_RERANK_MAX_UNSCORED_RATIO = 0.2

# Key RerankerService stamps (True) on a candidate the provider could not
# score (#2062). The later bounded re-sorts in MemoryService (reinforce,
# graph boost) keep it after every scored candidate; its hybrid_score is
# floored under the lowest scored one (#2084, _floor_unscored_scores).
RERANK_UNSCORED_KEY = "_rerank_unscored"


# Character budgets for the qwen3 format (#2020 gate2, #2062). The whole
# prompt — prefix + instruction + query + document + suffix — must fit the
# reranker's context. vLLM rejects a longer input (--max-model-len; the rerank
# fails open). A server that truncates it instead loses part of the template:
# an Ollama runner over num_ctx keeps the head and the tail, so the
# instruction or the query can go; one that cuts from the right loses the
# suffix (<|im_end|> + the assistant turn + the empty think block). Either way
# the yes/no score is meaningless. So both the query and the document body are
# cut here, before the template is put together.
#
# The document gets 2000 characters: a whole memory summary (capped at 500)
# and most of its context summary — the generic score prompt
# (SelfHostedReranker raw) scores only doc[:500]. The query gets 1000: recall
# accepts up to 8000, far more than a relevance judgement uses. That raw prompt
# cuts the query to the same 1000. Common text,
# CJK included, takes about one token per character or fewer, so the two
# budgets plus the ~80-token template stay near 3100 tokens: under a
# 4096-token --max-model-len or Ollama num_ctx, with headroom for a longer
# RERANK_INSTRUCTION and for rare characters that take several tokens. The
# budgets count characters, not tokens: text made mostly of multi-token
# characters (emoji, rare CJK), an instruction of many hundred characters or
# a context set below 4096 tokens can still be exceeded.
QWEN3_RERANK_MAX_DOC_CHARS = 2000
QWEN3_RERANK_MAX_QUERY_CHARS = 1000


def _qwen3_query_part(query: str, instruction: str) -> str:
    """System prefix + instruction + truncated, neutralised query (the template's head)."""
    # Stored memories and the caller's query are untrusted: neutralise the
    # tokenizer's control tokens before they enter the template. Cut first,
    # as for the document, so a split token ("<|im_") is no token at all.
    safe_query = neutralise_control_tokens(query, QWEN3_RERANK_MAX_QUERY_CHARS)
    return f"{QWEN3_RERANK_PREFIX}<Instruct>: {instruction}\n<Query>: {safe_query}\n"


def _qwen3_document_part(doc: str) -> str:
    """Truncated, neutralised document + assistant suffix (the template's tail)."""
    # Truncate the body (not the formatted string) so the suffix survives;
    # cutting first also means a split token ("<|im_") is no token at all.
    body = neutralise_control_tokens(doc, QWEN3_RERANK_MAX_DOC_CHARS)
    return f"<Document>: {body}{QWEN3_RERANK_SUFFIX}"


def _resolve_rerank_format(prompt_format: str, model: str) -> str:
    """``auto`` -> ``qwen3`` for a Qwen3 reranker model name, else ``raw``.

    Raises:
        ValueError: If prompt_format is not one of auto, qwen3, raw.
    """
    if prompt_format not in RERANK_PROMPT_FORMATS:
        raise ValueError(
            f"prompt_format must be one of {sorted(RERANK_PROMPT_FORMATS)}, got {prompt_format!r}"
        )
    if prompt_format == "auto":
        return "qwen3" if _is_qwen3_reranker(model) else "raw"
    return prompt_format


# How many alternatives Ollama returns for the first generated token (#2033).
# "yes"/"no" and their case/space variants sit at the top for a working Qwen3
# reranker; 20 is the OpenAI-compatible maximum.
SELF_HOSTED_QWEN3_TOP_LOGPROBS = 20


def _is_ollama_model_error(response: httpx.Response) -> bool:
    """Whether a 404 is Ollama's ``{"error": "model '…' not found"}`` (vs. no route)."""
    try:
        body = response.json()
    except Exception:  # noqa: BLE001 — a non-JSON 404 is no Ollama model error
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, str) and "model" in error.lower()


def _qwen3_yes_probability(payload: Any) -> float | None:
    """P(yes) / (P(yes) + P(no)) from an Ollama /api/generate reply (#2033).

    Reads the first generated token's ``top_logprobs`` (plus the token itself)
    and sums the probability of every spelling of "yes" and of "no"
    (case-insensitive, surrounding whitespace ignored: the 8B GGUF puts most
    of its mass on " no" / " No"). The ratio is the model card's score. A
    missing word counts as probability 0.

    Returns:
        The score in [0, 1], or ``None`` when the reply carries no logprobs
        (Ollama < 0.12.11 ignores the field) or neither word is among the
        alternatives (a model that does not answer yes/no).
    """
    if not isinstance(payload, dict):
        return None
    logprobs = payload.get("logprobs")
    if not isinstance(logprobs, list) or not logprobs or not isinstance(logprobs[0], dict):
        return None
    first = logprobs[0]
    candidates = [first, *(first.get("top_logprobs") or [])]
    by_token: dict[str, float] = {}
    for c in candidates:
        if not isinstance(c, dict):
            continue
        token, lp = c.get("token"), c.get("logprob")
        if isinstance(token, str) and isinstance(lp, int | float) and not isinstance(lp, bool):
            by_token.setdefault(token, float(lp))
    p_yes = sum(math.exp(lp) for t, lp in by_token.items() if t.strip().lower() == "yes")
    p_no = sum(math.exp(lp) for t, lp in by_token.items() if t.strip().lower() == "no")
    if p_yes + p_no <= 0.0:
        return None
    return p_yes / (p_yes + p_no)


# Calibration smoke check (#2020): with the qwen3 format, one relevant and one
# irrelevant document must separate by at least this much, else
# rerank_model_uncalibrated. Templated Qwen3-Reranker-0.6B scores the pair
# ~0.997 / ~0.000; the same model on raw text ~0.980 / ~0.866. For raw the score
# scale is unknown (TEI/Infinity may return logits), so scores are only logged.
RERANK_CALIBRATION_MIN_MARGIN = 0.5
_CALIBRATION_QUERY = "What is the capital of France?"
_CALIBRATION_RELEVANT = "Paris is the capital of France."
_CALIBRATION_IRRELEVANT = "Bananas are yellow fruit."
# Waits before the 2nd/3rd attempt: the reranker container may still be loading
# the model when the API boots.
_CALIBRATION_RETRY_DELAYS: tuple[float, ...] = (10.0, 30.0)


def _is_qwen3_reranker(model: str) -> bool:
    """Whether a served model name names a Qwen3 reranker (case-insensitive)."""
    return "qwen3-reranker" in model.lower().replace("_", "-")


# Default model names of the REMOTE reranker providers (Voyage, Cohere). A
# per-context reranker_model still carrying one of these is a stale default left
# over from a previous remote provider — on the self-hosted / vLLM path it must
# be re-resolved to the local model, not sent verbatim. Single source shared by
# both resolution branches below.
REMOTE_RERANKER_DEFAULT_MODELS = frozenset(
    model for models in RERANKER_PROVIDER_MODELS.values() for model in models
)

# The model each REMOTE provider gets when a context leaves reranker_model
# empty: the first of its list. The voyage one equals the ORM column default
# (models/config.py) and is what `search_config_defaults` writes when the
# deployment sets no DEFAULT_RERANKER_MODEL.
_REMOTE_PROVIDER_DEFAULT_MODELS = {
    provider: models[0] for provider, models in RERANKER_PROVIDER_MODELS.items()
}

# Cohere models called through the v1 rerank endpoint, as before; later models
# are documented for the v2 endpoint.
_COHERE_V1_MODELS = frozenset({"rerank-multilingual-v3.0", "rerank-english-v3.0"})


def default_reranker_model_for(provider: str, settings: Settings | None = None) -> str:
    """Default model for ``provider`` when no explicit reranker_model is set (#1572).

    Single source for every default-writing site (context creation,
    ``create_or_get``, ``reset_to_default``, the MCP ``update_search_config``
    fallbacks, ``/system/info``) and for ``_get_reranker_model``'s runtime
    fallback, so the provider/model pairing cannot drift between them.

    Args:
        provider: ``voyage`` | ``cohere`` | ``self_hosted``.
        settings: Settings to read the self-hosted model from. Loaded lazily
            when omitted so remote-provider lookups never touch settings.

    Returns:
        The model name to send to that provider. For ``self_hosted`` it is
        ``RERANK_MODEL`` when ``RERANK_BASE_URL`` is set (batched /v1/rerank),
        else ``SELF_HOSTED_RERANK_MODEL`` (prompt scoring); the built-in
        constants are the floor when either is explicitly blanked.
    """
    if provider == "self_hosted":
        if settings is None:
            from config.settings import get_settings

            settings = get_settings()
        if settings.rerank_base_url:
            return settings.rerank_model or DEFAULT_VLLM_RERANK_MODEL
        return settings.self_hosted_rerank_model or DEFAULT_SELF_HOSTED_RERANK_MODEL
    return _REMOTE_PROVIDER_DEFAULT_MODELS.get(provider, _REMOTE_PROVIDER_DEFAULT_MODELS["voyage"])


def _reranker_key_query(column: Any, workspace_id: UUID, context_id: UUID | None) -> Select[Any]:
    """The one reranker key a recall uses: ``column`` of the enabled Voyage AI or
    Cohere key of the workspace, one scoped to ``context_id`` first.

    Shared by the recall (:meth:`RerankerService.get_active_provider`) and by
    what the search-config response reports (:func:`reported_key_reranker`).
    """
    scope = ExternalAPIKey.context_id.is_(None)
    if context_id is not None:
        scope = or_(ExternalAPIKey.context_id == context_id, scope)
    return (
        select(column)
        .where(
            ExternalAPIKey.workspace_id == workspace_id,
            ExternalAPIKey.provider.in_(RERANKER_PROVIDERS),
            ExternalAPIKey.enabled.is_(True),
            scope,
        )
        .order_by(ExternalAPIKey.context_id.desc().nulls_last())
        .limit(1)
    )


async def reported_key_reranker(
    db: AsyncSession, context_id: UUID, config: ContextSearchConfig
) -> tuple[str | None, str | None]:
    """What the search-config response says about external reranking (#3393).

    Returns:
        ``(external_reranker_provider, reranker_key_provider)``. The second is
        the provider of the stored key a recall of the context can use. The
        first is that provider when recalls that rerank send to it now: the
        context reranks, not with the self-hosted reranker, and the plan
        includes reranking. Both None when the deployment does not rerank or
        does not use stored reranker keys, and, with one warning, when the read
        failed (it runs in a savepoint; the caller's change is committed).
    """
    from config.settings import get_settings
    from services.byok_resolution import stored_key_kind_resolved

    settings = get_settings()
    if not (settings.enable_reranking and stored_key_kind_resolved(settings, "reranker")):
        return None, None
    try:
        async with db.begin_nested():
            row = (
                await db.execute(
                    select(Workspace.id, Workspace.plan_name)
                    .join(Context, Context.workspace_id == Workspace.id)
                    .where(Context.id == context_id)
                )
            ).one_or_none()
            if row is None:
                return None, None
            key_provider = (
                await db.execute(_reranker_key_query(ExternalAPIKey.provider, row.id, context_id))
            ).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001 — informational fields only
        logger.warning(
            "key_reranker_state_load_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        return None, None
    in_use = (
        config.use_rerank
        and config.reranker_provider != "self_hosted"
        and has_feature(row.plan_name, "reranking")
    )
    return (key_provider if in_use else None), key_provider


async def external_reranker_in_use(db: AsyncSession, context_id: UUID) -> str | None:
    """The external reranker of :func:`reported_key_reranker`, from the context alone.

    For readers of the context who may not read its search config. None for a
    context without a stored config, and when the read failed.
    """
    from models.config import ContextSearchConfig

    try:
        async with db.begin_nested():
            config = (
                await db.execute(
                    select(ContextSearchConfig).where(ContextSearchConfig.context_id == context_id)
                )
            ).scalar_one_or_none()
    except Exception as e:  # noqa: BLE001 — an informational field only
        logger.warning(
            "key_reranker_state_load_failed",
            context_id=str(context_id),
            error_class=type(e).__name__,
        )
        return None
    if config is None or not config.use_rerank:
        return None
    return (await reported_key_reranker(db, context_id, config))[0]


def _bearer_headers(api_key: str | None) -> dict[str, str] | None:
    """Authorization header for a self-hosted OpenAI-compatible backend behind
    auth (vLLM --api-key etc.), or ``None`` for a keyless backend (Ollama)."""
    return {"Authorization": f"Bearer {api_key}"} if api_key else None


class RerankerProvider(ABC):
    """Abstract base class for reranker providers.

    All reranker implementations must inherit from this class
    and implement the rerank() method.
    """

    provider_name: str

    @abstractmethod
    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> list[dict[str, Any]]:
        """Rerank documents by relevance to query.

        Args:
            query: Search query
            documents: List of document texts to rerank
            top_n: Number of top results to return

        Returns:
            List of dicts with 'index' and 'relevance_score' keys,
            sorted by relevance (descending)
        """
        pass


class VoyageReranker(RerankerProvider):
    """Voyage AI reranker implementation.

    Uses the rerank-3-lite model by default.
    API Reference: https://docs.voyageai.com/docs/reranker

    Issue #105: Voyage AI integration for cost reduction.
    """

    provider_name = "voyage"

    def __init__(self, api_key: str, model: str = "rerank-3-lite"):
        """Initialize Voyage reranker.

        Args:
            api_key: Voyage AI API key
            model: Model name (default: rerank-3-lite)
        """
        self.api_key = api_key
        self.model = model

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> list[dict[str, Any]]:
        """Rerank using Voyage AI API.

        Uses the async client, so no thread waits on the request, with
        ``RERANK_PROVIDER_TIMEOUT_SECONDS`` as its limit. A failure logs
        ``voyage_rerank_failed`` with the error class and HTTP status only
        (the provider's message can carry the response body).

        Args:
            query: Search query
            documents: Documents to rerank
            top_n: Number of results

        Returns:
            Reranked results with index and relevance_score

        Raises:
            VoyageError: If API call fails
            ValueError: If top_n <= 0
        """
        # Input validation
        if not documents:
            return []
        if top_n <= 0:
            raise ValueError("top_n must be positive")

        try:
            import voyageai  # type: ignore[reportMissingImports]

            client = voyageai.AsyncClient(  # pyright: ignore[reportPrivateImportUsage]
                api_key=self.api_key, timeout=RERANK_PROVIDER_TIMEOUT_SECONDS
            )
            async with asyncio.timeout(RERANK_PROVIDER_TIMEOUT_SECONDS):
                response = await client.rerank(
                    query=query,
                    documents=documents,
                    model=self.model,
                    top_k=top_n,
                )

            return [
                {"index": r.index, "relevance_score": r.relevance_score} for r in response.results
            ]
        except ValueError:
            raise
        except Exception as e:
            # No str(e): voyageai puts the API's error detail (and for some
            # statuses the raw response body and headers) into its message.
            logger.error(
                "voyage_rerank_failed",
                error_class=type(e).__name__,
                status_code=_provider_status(e, "http_status"),
                model=self.model,
                query_length=len(query),
                doc_count=len(documents),
            )
            raise VoyageError(f"Reranking failed for model {self.model}") from e


class CohereReranker(RerankerProvider):
    """Cohere reranker implementation.

    Uses the rerank-v5.0-fast model by default.
    API Reference: https://docs.cohere.com/reference/rerank
    """

    provider_name = "cohere"

    def __init__(self, api_key: str, model: str = "rerank-v5.0-fast"):
        """Initialize Cohere reranker.

        Args:
            api_key: Cohere API key
            model: Model name (default: rerank-v5.0-fast)
        """
        self.api_key = api_key
        self.model = model

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> list[dict[str, Any]]:
        """Rerank using Cohere API.

        ``RERANK_PROVIDER_TIMEOUT_SECONDS`` is the call's limit. A failure
        logs ``cohere_rerank_failed`` with the error class and HTTP status
        only (the client's error message prints the response body).

        Args:
            query: Search query
            documents: Documents to rerank
            top_n: Number of results

        Returns:
            Reranked results with index and relevance_score

        Raises:
            CohereError: If API call fails
            ValueError: If top_n <= 0
        """
        # Input validation
        if not documents:
            return []
        if top_n <= 0:
            raise ValueError("top_n must be positive")

        try:
            import cohere

            client_class = (
                cohere.AsyncClient if self.model in _COHERE_V1_MODELS else cohere.AsyncClientV2
            )
            client = client_class(self.api_key, timeout=RERANK_PROVIDER_TIMEOUT_SECONDS)

            async with asyncio.timeout(RERANK_PROVIDER_TIMEOUT_SECONDS):
                response = await client.rerank(
                    model=self.model,
                    query=query,
                    documents=documents,
                    top_n=top_n,
                )

            return [
                {"index": r.index, "relevance_score": r.relevance_score} for r in response.results
            ]
        except ValueError:
            raise
        except Exception as e:
            logger.error(
                "cohere_rerank_failed",
                error_class=type(e).__name__,
                status_code=_provider_status(e, "status_code"),
                model=self.model,
                query_length=len(query),
                doc_count=len(documents),
            )
            raise CohereError(f"Reranking failed for model {self.model}") from e


class SelfHostedReranker(RerankerProvider):
    """Self-hosted reranker scoring each document with a local LLM (Issue #70).

    Two request formats (``prompt_format``, RERANK_PROMPT_FORMAT, #2033):

    - ``qwen3`` (``auto`` for a Qwen3 reranker model name — the default
      model is one): the #2020 Qwen3-Reranker template is sent to Ollama's
      native ``/api/generate`` with ``raw`` (no Modelfile chat template on
      top) and ``logprobs``; the score is P(yes) / (P(yes) + P(no)) of the
      first generated token. Needs Ollama 0.12.11+; vLLM does not serve
      ``/api/generate`` (use RERANK_BASE_URL there).
    - ``raw``: the generic "Score the relevance ... Score: " prompt on the
      OpenAI-compatible ``/v1/completions`` (Ollama and vLLM), the number in
      the reply parsed as the score — for general instruction models. A
      Qwen3 reranker answers it with "0" or "!!!!!" (measured, #2033).

    Memory text and the query are run through the Qwen3 control-token
    neutraliser in both formats, and the query is cut to
    ``QWEN3_RERANK_MAX_QUERY_CHARS`` in both. A call whose scores carry no ranking —
    every output unparseable, or every document scored the same — raises
    (``RerankNotDiscriminatingError``) so recall fails open instead of
    overwriting every hybrid_score with one value.

    No API key required for keyless backends; an optional bearer token
    supports backends started with ``--api-key`` (e.g. vLLM). Registers under
    the "self_hosted" provider key (Issue #1160).
    """

    provider_name = "self_hosted"

    def __init__(
        self,
        base_url: str,
        model: str = DEFAULT_SELF_HOSTED_RERANK_MODEL,
        api_key: str | None = None,
        prompt_format: str = "auto",
        instruction: str | None = None,
    ):
        """Initialize the self-hosted reranker.

        Args:
            base_url: Backend base URL (e.g. http://localhost:11434 for
                Ollama, http://localhost:8000 for vLLM)
            model: Model name for reranking
            api_key: Optional bearer token for backends that require one
                (e.g. vLLM launched with ``--api-key``)
            prompt_format: ``auto`` | ``qwen3`` | ``raw`` (RERANK_PROMPT_FORMAT).
                ``auto`` resolves to ``qwen3`` when ``model`` names a Qwen3
                reranker, else ``raw`` (#2033).
            instruction: Qwen3 ``<Instruct>`` text (RERANK_INSTRUCTION); blank
                or ``None`` = the model card default.

        Raises:
            ValueError: If prompt_format is not one of auto, qwen3, raw.
        """
        self.base_url = base_url.rstrip("/")
        # Log/exception-safe form: SELF_HOSTED_BASE_URL may carry user:pass@.
        self.safe_base_url = redact_generic_url(self.base_url)
        self.model = model
        self.api_key = api_key or None
        self.prompt_format = _resolve_rerank_format(prompt_format, model)
        self.instruction = (instruction or "").strip() or DEFAULT_QWEN3_RERANK_INSTRUCTION

    async def _score_one(self, client: httpx.AsyncClient, query: str, doc: str) -> float | None:
        """Score one document; ``None`` when the reply holds no usable score.

        Raises:
            httpx.HTTPError: If the backend call fails.
            Exception: If the reply body has an unexpected shape.
        """
        headers = _bearer_headers(self.api_key)
        if self.prompt_format == "qwen3":
            resp = await client.post(
                f"{self.base_url}/api/generate",
                json={
                    "model": self.model,
                    "prompt": _qwen3_query_part(query, self.instruction)
                    + _qwen3_document_part(doc),
                    "raw": True,
                    "stream": False,
                    "logprobs": True,
                    "top_logprobs": SELF_HOSTED_QWEN3_TOP_LOGPROBS,
                    "options": {"num_predict": 1, "temperature": 0},
                },
                headers=headers,
            )
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404 and not _is_ollama_model_error(exc.response):
                    raise RerankGenerateUnsupportedError(
                        f"self_hosted rerank: {self.safe_base_url}/api/generate returned 404 — "
                        "the backend has no Ollama native API (vLLM?). The qwen3 format "
                        "needs Ollama >= 0.12.11; for vLLM set RERANK_BASE_URL (/v1/rerank)"
                    ) from exc
                raise
            return _qwen3_yes_probability(resp.json())

        # Cut before neutralising, as in the qwen3 parts (#2062).
        safe_query = neutralise_control_tokens(query, QWEN3_RERANK_MAX_QUERY_CHARS)
        safe_doc = neutralise_control_tokens(doc, 500)
        resp = await client.post(
            f"{self.base_url}/v1/completions",
            json={
                "model": self.model,
                "prompt": (
                    "Score the relevance of the document to the query "
                    "on a scale of 0 to 1.\n\n"
                    f"Query: {safe_query}\n"
                    f"Document: {safe_doc}\n\n"
                    "Score: "
                ),
                "max_tokens": 5,
                "temperature": 0,
                "stop": ["\n"],
            },
            headers=headers,
        )
        resp.raise_for_status()
        return _try_parse_relevance_score(resp.json()["choices"][0]["text"])

    async def score_documents(
        self, query: str, documents: list[str]
    ) -> list[float | None | Exception]:
        """Score every document; no fail-safe applied (the calibration check reads this).

        Returns:
            One entry per document, in order: the score, ``None`` for an
            unparseable reply, or the exception the request raised (logged
            as ``self_hosted_rerank_score_failed``, except
            ``RerankGenerateUnsupportedError``, which ``rerank`` reports once).
        """
        async with httpx.AsyncClient(timeout=30.0) as client:
            semaphore = asyncio.Semaphore(5)  # Limit concurrent backend requests

            async def score_doc(idx: int, doc: str) -> float | None | Exception:
                async with semaphore:
                    try:
                        return await self._score_one(client, query, doc)
                    except RerankGenerateUnsupportedError as e:
                        return e
                    except Exception as e:  # noqa: BLE001 — one doc never fails the call
                        # No str(e): httpx messages embed the request URL, which
                        # may carry SELF_HOSTED_BASE_URL credentials.
                        logger.warning(
                            "self_hosted_rerank_score_failed",
                            index=idx,
                            error_class=type(e).__name__,
                            status_code=(
                                e.response.status_code
                                if isinstance(e, httpx.HTTPStatusError)
                                else None
                            ),
                            endpoint=self.safe_base_url,
                        )
                        return e

            return list(await asyncio.gather(*(score_doc(i, d) for i, d in enumerate(documents))))

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> list[dict[str, Any]]:
        """Rerank by scoring each document individually.

        Args:
            query: Search query
            documents: Documents to rerank
            top_n: Number of results

        Returns:
            Reranked results with index and relevance_score

        Raises:
            ValueError: If top_n is non-positive.
            RerankGenerateUnsupportedError: If the backend 404s /api/generate
                (qwen3 format on a non-Ollama backend).
            RuntimeError: If every document scoring failed (backend down).
            RerankNotDiscriminatingError: If more than
                ``SELF_HOSTED_RERANK_MAX_UNSCORED_RATIO`` of the documents are
                unscored (failed or unparseable).

        Returns are sorted by score; an unscored document comes last with
        ``relevance_score`` ``None``.
        """
        if not documents:
            return []
        if top_n <= 0:
            raise ValueError("top_n must be positive")

        outcomes = await self.score_documents(query, documents)
        n = len(documents)
        unsupported = next(
            (o for o in outcomes if isinstance(o, RerankGenerateUnsupportedError)), None
        )
        if unsupported is not None:
            global _GENERATE_UNSUPPORTED_WARNED
            if not _GENERATE_UNSUPPORTED_WARNED:
                _GENERATE_UNSUPPORTED_WARNED = True
                logger.warning(
                    "self_hosted_rerank_generate_unsupported",
                    model=self.model,
                    endpoint=self.safe_base_url,
                    hint="set RERANK_BASE_URL for vLLM /v1/rerank",
                )
            raise unsupported
        failed = sum(1 for o in outcomes if isinstance(o, Exception))
        unparseable = sum(1 for o in outcomes if o is None)
        unscored = failed + unparseable
        if unscored:
            # Once per call with the counts — not one line per document.
            rerank_format = self.prompt_format
            logger.warning(
                "self_hosted_rerank_unscored",
                model=self.model,
                rerank_format=rerank_format,
                unparseable_count=unparseable,
                failed_count=failed,
                doc_count=n,
            )

        # When EVERY scoring failed the backend is down (or 404s the model)
        # and an all-zero list would be returned in arbitrary order as if it
        # were a ranking — raise instead so SearchService fails open to the
        # un-reranked hybrid results and emits rerank_failed_open (#1572).
        if failed == n:
            raise RuntimeError(
                f"self_hosted rerank backend unavailable: all {n} "
                f"document scorings failed (model={self.model})"
            )
        # Too many unscored documents (e.g. 9 of 10 timing out on the 8B model)
        # and the "ranking" is mostly the unscored tail: fail open (#2033).
        if unscored / n > SELF_HOSTED_RERANK_MAX_UNSCORED_RATIO:
            raise RerankNotDiscriminatingError(
                f"self_hosted rerank left {unscored} of {n} documents unscored "
                f"({unparseable} unparseable, {failed} failed; max ratio "
                f"{SELF_HOSTED_RERANK_MAX_UNSCORED_RATIO}) (model={self.model}, "
                f"format={self.prompt_format})"
            )
        # Scored documents by score, then the unscored ones with
        # relevance_score None in input (= hybrid) order: RerankerService keeps
        # those after the scored ones, in hybrid order (stamped
        # RERANK_UNSCORED_KEY so the later re-sorts keep them there, #2062),
        # rather than ranking them by a 0.0 that would sink them below scored
        # ones; their score is then scaled under the lowest scored one
        # (#2084). Whether the scores rank at all is RerankerService's shared
        # guard.
        scored = sorted(
            (
                {"index": i, "relevance_score": o}
                for i, o in enumerate(outcomes)
                if isinstance(o, float)
            ),
            key=lambda x: x["relevance_score"],
            reverse=True,
        )
        tail = [
            {"index": i, "relevance_score": None}
            for i, o in enumerate(outcomes)
            if not isinstance(o, float)
        ]

        logger.debug(
            "self_hosted_rerank_completed",
            model=self.model,
            doc_count=n,
            top_n=top_n,
        )

        return (scored + tail)[:top_n]


class VLLMReranker(RerankerProvider):
    """True cross-encoder reranker via an OpenAI/Jina-style /v1/rerank endpoint.

    One batched HTTP call scores all documents — unlike SelfHostedReranker's
    per-document /v1/completions prompt scoring. Served by vLLM (``--runner
    pooling`` sequence-classification), HF TEI, or Infinity. Selected by
    setting ``settings.rerank_base_url``; the context config stays
    ``reranker_provider="self_hosted"`` — the context declares "local rerank
    on", the deployment decides how it is served (kagura-memory-eval GB10 rig).
    """

    provider_name = "vllm"

    def __init__(
        self,
        base_url: str,
        model: str = DEFAULT_VLLM_RERANK_MODEL,
        api_key: str | None = None,
        prompt_format: str = "auto",
        instruction: str | None = None,
    ):
        """Initialize the /v1/rerank client.

        Args:
            base_url: Endpoint base URL (e.g. http://gpu:8002); /v1/rerank is appended.
            model: Served model name on the rerank endpoint.
            api_key: Optional bearer token (RERANK_API_KEY) for a /v1/rerank
                endpoint served behind auth (e.g. vLLM --api-key). Without it,
                every request to a secured endpoint 401s and rerank silently
                falls back to unranked results.
            prompt_format: ``auto`` | ``qwen3`` | ``raw`` (RERANK_PROMPT_FORMAT).
                ``auto`` resolves to ``qwen3`` when ``model`` names a Qwen3
                reranker, else ``raw`` (#2020).
            instruction: Qwen3 ``<Instruct>`` text (RERANK_INSTRUCTION); blank
                or ``None`` = the model card default.

        Raises:
            ValueError: If prompt_format is not one of auto, qwen3, raw.
        """
        self.prompt_format = _resolve_rerank_format(prompt_format, model)
        self.base_url = base_url.rstrip("/")
        # Log/exception-safe form: RERANK_BASE_URL may carry user:pass@.
        self.safe_base_url = redact_generic_url(self.base_url)
        self.model = model
        self.api_key = api_key
        self.instruction = (instruction or "").strip() or DEFAULT_QWEN3_RERANK_INSTRUCTION

    def _format(self, query: str, documents: list[str]) -> tuple[str, list[str]]:
        """Apply the resolved prompt format to the query and documents."""
        if self.prompt_format != "qwen3":
            return query, documents
        formatted_query = _qwen3_query_part(query, self.instruction)
        formatted_docs = [_qwen3_document_part(doc) for doc in documents]
        return formatted_query, formatted_docs

    async def rerank(
        self,
        query: str,
        documents: list[str],
        top_n: int,
    ) -> list[dict[str, Any]]:
        """Rerank all documents with one batched /v1/rerank request.

        Args:
            query: Search query
            documents: Documents to rerank
            top_n: Number of results

        Returns:
            Reranked results with index and relevance_score (descending)

        Raises:
            ValueError: If top_n is non-positive or the /v1/rerank response has an unexpected shape
            httpx.HTTPError: If the rerank endpoint call fails
        """
        if not documents:
            return []
        if top_n <= 0:
            raise ValueError("top_n must be positive")

        # Clamp to the candidate count: some OpenAI/Jina-style rerank servers
        # reject top_n > len(documents) with a 4xx. Mirrors the Ollama path,
        # which never asks for more results than it has documents.
        effective_top_n = min(top_n, len(documents))

        headers = _bearer_headers(self.api_key)
        sent_query, sent_documents = self._format(query, documents)

        # v0.42 review #31: a per-call AsyncClient is deliberate here, not a
        # cached one. Rerank runs at most one HTTP request per call, so the
        # client-setup cost is negligible against the network round-trip, and a
        # module-level shared client would bind to a single event loop — fine in
        # the app but a cross-loop failure/flake source in tests and worker
        # forks. The connection-reuse win does not justify that fragility.
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{self.base_url}/v1/rerank",
                json={
                    "model": self.model,
                    "query": sent_query,
                    "documents": sent_documents,
                    # Every score, not the top_n cut: RerankerService's shared
                    # no-signal guard needs the full list (#2033).
                    "top_n": len(documents),
                },
                headers=headers,
            )
            resp.raise_for_status()
            payload = resp.json()
            # Validate the OpenAI/Jina-style shape before indexing so an
            # unexpected body (proxy error page, different schema) fails with a
            # clear message instead of an opaque KeyError/TypeError.
            results = payload.get("results") if isinstance(payload, dict) else None
            if not isinstance(results, list):
                keys = list(payload)[:5] if isinstance(payload, dict) else None
                raise ValueError(
                    f"Unexpected /v1/rerank response from {self.safe_base_url}: "
                    f"expected a 'results' list, got {type(payload).__name__}"
                    + (f" with keys {keys}" if keys is not None else "")
                )

        # Validate each item's shape too — a list whose elements lack
        # 'index'/'relevance_score' (or have a non-numeric score, or an index
        # that isn't an in-range int) would otherwise raise an opaque
        # KeyError/TypeError/IndexError downstream (RerankerService does
        # ``candidates[idx]``), losing the clear diagnostics added for the
        # top-level shape check. Coerce + bounds-check the index here.
        scored: list[dict[str, Any]] = []
        n = len(documents)
        for i, r in enumerate(results):
            if not isinstance(r, dict) or "index" not in r or "relevance_score" not in r:
                raise ValueError(
                    f"Unexpected /v1/rerank result item {i} from {self.safe_base_url}: "
                    "expected an object with 'index' and 'relevance_score'"
                )
            # index must be an int (reject bool, which is an int subclass) in
            # [0, len(documents)) so the downstream candidates[idx] is safe.
            idx = r["index"]
            if isinstance(idx, bool) or not isinstance(idx, int) or not (0 <= idx < n):
                raise ValueError(
                    f"Unexpected /v1/rerank result item {i} from {self.safe_base_url}: "
                    f"'index' must be an int in [0, {n}), got {idx!r}"
                )
            try:
                score = float(r["relevance_score"])
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"Unexpected /v1/rerank result item {i} from {self.safe_base_url}: "
                    f"'relevance_score' is not a number ({r.get('relevance_score')!r})"
                ) from exc
            scored.append({"index": idx, "relevance_score": score})
        scored.sort(key=lambda x: x["relevance_score"], reverse=True)

        logger.debug(
            "vllm_rerank_completed",
            model=self.model,
            prompt_format=self.prompt_format,
            doc_count=len(documents),
            top_n=effective_top_n,
        )

        return scored[:effective_top_n]


def should_run_rerank_calibration(settings: Settings) -> bool:
    """Whether the startup calibration check has anything to check (#2020, #2033).

    Only when the deployment has not switched reranking off
    (ENABLE_RERANKING) — the same deployment-level gate SearchService applies
    before any rerank — and a local rerank path is in play: a /v1/rerank
    endpoint (RERANK_BASE_URL), or, without one, a deployment whose new
    contexts default to the self-hosted reranker with reranking on
    (DEFAULT_RERANKER_PROVIDER=self_hosted and DEFAULT_USE_RERANK=true,
    scored by SelfHostedReranker on SELF_HOSTED_BASE_URL) — without
    DEFAULT_USE_RERANK the check would load an 8B model at boot for nothing. SELF_HOSTED_BASE_URL alone does not count: it also
    serves self-hosted embeddings, and pinging a reranker model nobody uses
    would make Ollama load it. The RERANK_BASE_URL path keeps #2020's gate:
    whether a context reranks is per-context config (``use_rerank``), so
    DEFAULT_USE_RERANK, which only seeds new contexts, does not gate it there.
    """
    if not settings.enable_reranking:
        return False
    if settings.rerank_base_url:
        return True
    return (
        getattr(settings, "default_reranker_provider", None) == "self_hosted"
        and getattr(settings, "default_use_rerank", False) is True
    )


def _is_transient_rerank_error(exc: BaseException) -> bool:
    """Connect / timeout / HTTP 5xx: worth retrying while the reranker boots."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError)


def _log_calibration_failed(reranker: VLLMReranker | SelfHostedReranker, **fields: Any) -> None:
    """WARNING for a calibration check that produced no verdict (redacted URL)."""
    # A format name, not prompt text (the #1720 log-redaction test keys on names).
    rerank_format = reranker.prompt_format
    logger.warning(
        "rerank_calibration_check_failed",
        provider=reranker.provider_name,
        model=reranker.model,
        rerank_format=rerank_format,
        endpoint=reranker.safe_base_url,
        **fields,
    )


def _calibration_reranker(settings: Settings) -> VLLMReranker | SelfHostedReranker:
    """The reranker recalls use under these settings, built from the ops-level model."""
    if settings.rerank_base_url:
        return VLLMReranker(
            base_url=settings.rerank_base_url,
            model=settings.rerank_model or DEFAULT_VLLM_RERANK_MODEL,
            api_key=settings.rerank_api_key or None,
            prompt_format=settings.rerank_prompt_format,
            instruction=settings.rerank_instruction,
        )
    return SelfHostedReranker(
        base_url=settings.self_hosted_base_url,
        model=settings.self_hosted_rerank_model or DEFAULT_SELF_HOSTED_RERANK_MODEL,
        api_key=settings.self_hosted_api_key or None,
        prompt_format=settings.rerank_prompt_format,
        instruction=settings.rerank_instruction,
    )


async def _calibration_scores(
    reranker: VLLMReranker | SelfHostedReranker,
) -> tuple[dict[int, float], int]:
    """Score the calibration pair: ``({index: score}, unparseable_count)``.

    SelfHostedReranker is read through ``score_documents`` (no fail-safe): an
    unparseable or identical pair is the uncalibrated signal itself, not a
    failed check. An unparseable output counts as 0.0.

    Raises:
        Exception: A transient request error on ANY document (retried by the
            caller), or the first error when every document failed.
    """
    docs = [_CALIBRATION_RELEVANT, _CALIBRATION_IRRELEVANT]
    if isinstance(reranker, VLLMReranker):
        results = await reranker.rerank(_CALIBRATION_QUERY, docs, top_n=2)
        return {r["index"]: r["relevance_score"] for r in results}, 0
    outcomes = await reranker.score_documents(_CALIBRATION_QUERY, docs)
    by_index: dict[int, float] = {}
    unparseable = 0
    errors: list[Exception] = []
    for i, o in enumerate(outcomes):
        if isinstance(o, Exception):
            if _is_transient_rerank_error(o):
                raise o
            errors.append(o)
        elif o is None:
            unparseable += 1
            by_index[i] = 0.0
        else:
            by_index[i] = o
    if errors and not by_index:
        raise errors[0]
    return by_index, unparseable


async def run_rerank_calibration_check(
    settings: Settings | None = None,
    retry_delays: tuple[float, ...] = _CALIBRATION_RETRY_DELAYS,
) -> dict[str, Any] | None:
    """Smoke-check that the local reranker separates relevant from irrelevant (#2020, #2033).

    Scores one relevant and one irrelevant document for a fixed query through
    the reranker recalls use — ``VLLMReranker`` when RERANK_BASE_URL is set,
    else ``SelfHostedReranker`` on SELF_HOSTED_BASE_URL — with the same prompt
    format and the ops-level model (``RERANK_MODEL`` / ``SELF_HOSTED_RERANK_MODEL``;
    a per-context ``reranker_model`` override is not checked). A gap below
    ``RERANK_CALIBRATION_MIN_MARGIN`` logs ``rerank_model_uncalibrated`` at
    WARNING. That applies to the /v1/rerank qwen3 format (a template applied
    twice, a model that is not a Qwen3 reranker) and to both self-hosted
    formats, whose scores are always in [0, 1] (an all-"0" or unparseable
    score prompt, an Ollama without logprobs). With /v1/rerank raw the score
    scale is unknown, so the scores are only logged
    (``rerank_calibration_observed``, info).

    Run once per process as a background task at startup, never on the recall
    path. Fail-soft: transient errors (connect, timeout, HTTP 5xx) are retried
    after each ``retry_delays`` entry; a permanent one (HTTP 4xx, a malformed
    body) or the last failure logs ``rerank_calibration_check_failed`` at
    WARNING and gives up. Nothing raises.

    Args:
        settings: Settings to read RERANK_* / SELF_HOSTED_* from; loaded when omitted.
        retry_delays: Seconds to wait before each retry after a transient failure.

    Returns:
        ``{"calibrated", "relevant_score", "irrelevant_score", "margin"}`` —
        ``calibrated`` is ``None`` for the /v1/rerank raw format — or ``None``
        when the check does not apply (see ``should_run_rerank_calibration``)
        or failed.
    """
    if settings is None:
        from config.settings import get_settings

        settings = get_settings()
    if not should_run_rerank_calibration(settings):
        return None
    reranker = _calibration_reranker(settings)

    delays = list(retry_delays)
    while True:
        try:
            by_index, unparseable = await _calibration_scores(reranker)
            break
        except Exception as exc:  # noqa: BLE001 — best-effort startup check
            if delays and _is_transient_rerank_error(exc):
                await asyncio.sleep(delays.pop(0))
                continue
            # No str(exc): httpx messages and the shape errors embed the
            # request URL, which may carry RERANK_BASE_URL credentials.
            # RerankGenerateUnsupportedError wraps the 404 it was raised from.
            http_exc = exc if isinstance(exc, httpx.HTTPStatusError) else exc.__cause__
            _log_calibration_failed(
                reranker,
                error_class=type(exc).__name__,
                status_code=(
                    http_exc.response.status_code
                    if isinstance(http_exc, httpx.HTTPStatusError)
                    else None
                ),
            )
            return None

    if set(by_index) != {0, 1}:
        # A missing score is not a 0.0 score: one result could otherwise
        # pass as "calibrated".
        _log_calibration_failed(
            reranker, error_class="IncompleteResults", result_count=len(by_index)
        )
        return None
    relevant = by_index[0]
    irrelevant = by_index[1]
    margin = relevant - irrelevant
    fields: dict[str, Any] = {
        "provider": reranker.provider_name,
        "model": reranker.model,
        "prompt_format": reranker.prompt_format,
        "relevant_score": round(relevant, 4),
        "irrelevant_score": round(irrelevant, 4),
        "margin": round(margin, 4),
    }
    if unparseable:
        fields["unparseable_count"] = unparseable
    calibrated: bool | None
    if isinstance(reranker, VLLMReranker) and reranker.prompt_format != "qwen3":
        calibrated = None
        logger.info("rerank_calibration_observed", **fields)
    else:
        calibrated = margin >= RERANK_CALIBRATION_MIN_MARGIN
        fields["min_margin"] = RERANK_CALIBRATION_MIN_MARGIN
        if calibrated:
            logger.info("rerank_model_calibrated", **fields)
        else:
            logger.warning("rerank_model_uncalibrated", **fields)
    return {
        "calibrated": calibrated,
        "relevant_score": relevant,
        "irrelevant_score": irrelevant,
        "margin": margin,
    }


def _try_parse_relevance_score(text: str) -> float | None:
    """Parse a relevance score from model output.

    Handles formats: "0.8", "0.8/1", "80%", "0", "1", etc.

    Returns:
        Float between 0.0 and 1.0, or ``None`` when the text holds no number
        (#2033: an unparseable reply is not a zero score)
    """
    text = text.strip()
    if not text:
        return None

    # Try percentage anywhere: "80%" -> 0.8
    pct_match = re.search(r"(\d+(?:\.\d+)?)\s*%", text)
    if pct_match:
        return min(float(pct_match.group(1)) / 100.0, 1.0)

    # Try fraction anywhere: "0.8/1" -> 0.8
    frac_match = re.search(r"(\d+(?:\.\d+)?)\s*/\s*(\d+(?:\.\d+)?)", text)
    if frac_match:
        num, den = float(frac_match.group(1)), float(frac_match.group(2))
        return min(num / den, 1.0) if den > 0 else 0.0

    # Try plain number anywhere (clamp to 0.0-1.0)
    num_match = re.search(r"(\d+(?:\.\d+)?)", text)
    if num_match:
        return min(float(num_match.group(1)), 1.0)

    return None


def _floor_unscored_scores(unscored: list[dict[str, Any]], floor: float) -> None:
    """Put unscored candidates' hybrid_score on the rerank scale (#2084).

    A candidate the reranker could not score keeps only its hybrid score,
    which is on another scale than the scored ones' relevance. Every reader
    (recall ``score``, co-activation, keyword-only confidence, re-sort bases,
    supersede fold) reads ``hybrid_score``, so it is rewritten here, once:
    scaled proportionally under ``floor`` (the lowest scored relevance), so
    the top unscored row ties with it at most and the hybrid ratios among
    the unscored rows are kept. Like the readers, a row without
    ``hybrid_score`` (semantic or keyword search) is scaled from its
    ``score``; a missing or negative value counts as 0, and when none is
    positive every unscored row reports 0.0. Mutates the candidates in place.
    """
    hybrids = []
    for c in unscored:
        base = c.get("hybrid_score")
        if base is None:
            base = c.get("score")
        hybrids.append(max(float(base or 0.0), 0.0))
    top = max(hybrids)
    for candidate, hybrid in zip(unscored, hybrids, strict=True):
        # hybrid / top first, so the top row is floor exactly; min() guards
        # any other rounding above floor.
        candidate["hybrid_score"] = min(floor, floor * (hybrid / top)) if top > 0 else 0.0


class RerankerService:
    """Service for dynamic reranker provider selection.

    Issue #105: Factory pattern to select active provider based on
    enabled ExternalAPIKey configuration.

    Usage:
        reranker_service = RerankerService(db)
        results = await reranker_service.rerank(
            query="search query",
            candidates=search_results,
            user_id="user123",
            k=10,
            context_id="context-uuid"
        )
    """

    def __init__(self, db: AsyncSession):
        """Initialize reranker service.

        Args:
            db: Database session
        """
        self.db = db

    async def get_active_provider(
        self,
        user_id: str,
        context_id: str | None = None,
        workspace_id: str | None = None,  # NEW: Workspace ID (Issue #146)
        context_ids: Sequence[str] | None = None,
    ) -> RerankerProvider | None:
        """Get the active reranker provider for the current workspace context.

        Queries ExternalAPIKey for the enabled reranker key. Issue #105's
        cross-provider exclusivity (one of Cohere / Voyage per workspace) is
        enforced at runtime by validate_reranker_exclusivity call sites in
        external_keys.py (create / toggle). The a99 migration has a matching
        pre-flight check, but that check only runs once during upgrade — it
        is a legacy-data safeguard, not a runtime enforcement mechanism.

        Issue #385: key resolution is workspace-keyed. When workspace_id is
        omitted, the reranker is treated as not configured (returns None) —
        there is no user-scoped or global fallback tier anymore.

        Priority within a workspace: context-scoped > workspace-scoped.

        Args:
            user_id: Caller's user ID — logged for audit, NOT used as a filter (#385).
            context_id: Optional context UUID (context-scoped keys take priority).
            workspace_id: Workspace UUID; when omitted returns None.
            context_ids: Every context of a recall over several, ``context_id``
                first. A key-based provider is then returned only when each of
                them reranks with one (:meth:`_key_serves_every_context`,
                #3393). The self-hosted reranker follows ``context_id`` alone.

        Returns:
            RerankerProvider instance, or None if no reranker key configured
            or the key does not serve every context of ``context_ids``. Also
            None for a context that stores ``self_hosted`` on a deployment
            without such a reranker: the workspace's key is not used instead,
            the context did not choose its provider.
        """
        from uuid import UUID

        # Issue #70: Check context config first — self_hosted takes priority (no API key needed)
        if context_id:
            from config.settings import get_settings
            from models.config import ContextSearchConfig

            ctx_result = await self.db.execute(
                select(ContextSearchConfig).where(
                    ContextSearchConfig.context_id == UUID(context_id)
                )
            )
            ctx_config = ctx_result.scalar_one_or_none()
            if (
                ctx_config
                and ctx_config.reranker_provider == "self_hosted"
                and ctx_config.use_rerank
            ):
                settings = get_settings()
                if not settings.self_hosted_reranker_configured:
                    global _SELF_HOSTED_NOT_CONFIGURED_WARNED
                    if not _SELF_HOSTED_NOT_CONFIGURED_WARNED:
                        _SELF_HOSTED_NOT_CONFIGURED_WARNED = True
                        logger.warning(
                            "self_hosted_reranker_not_configured",
                            hint=(
                                "A context stores the self_hosted reranker and is not reranked: "
                                "set RERANK_BASE_URL, or SELF_HOSTED_RERANK_MODEL if "
                                "SELF_HOSTED_BASE_URL serves a reranker."
                            ),
                        )
                    logger.debug(
                        "no_reranker_configured",
                        user_id=user_id,
                        context_id=context_id,
                        reason="self_hosted_reranker_not_configured",
                    )
                    return None
                # Avoid non-local default models left over from a previous
                # remote provider (Voyage / Cohere) — otherwise a stale remote
                # default model name would be sent to the local reranker.
                non_self_hosted_defaults = REMOTE_RERANKER_DEFAULT_MODELS
                model = ctx_config.reranker_model
                if settings.rerank_base_url:
                    # Ops-level override: a true cross-encoder is served behind an
                    # OpenAI/Jina-style /v1/rerank endpoint. One batched call
                    # replaces per-doc prompt scoring; context config unchanged.
                    # Model resolution: an explicit, non-stale per-context
                    # reranker_model wins; otherwise fall back to the ops-level
                    # RERANK_MODEL (settings.rerank_model), then the built-in
                    # default (guards an explicitly-blanked RERANK_MODEL).
                    #
                    # "Stale" on the /v1/rerank endpoint also includes a
                    # self-hosted /v1/completions default model — an
                    # Ollama-registry id (the constant default or a configured
                    # SELF_HOSTED_RERANK_MODEL) that the vLLM/TEI rerank endpoint
                    # does not serve. The UI persists that id explicitly, so
                    # without re-resolving it the endpoint 404s and rerank
                    # silently dies for exactly the contexts this path targets.
                    vllm_stale_models = non_self_hosted_defaults | {
                        DEFAULT_SELF_HOSTED_RERANK_MODEL,
                        settings.self_hosted_rerank_model,
                    }
                    if not model or model in vllm_stale_models:
                        model = settings.rerank_model or DEFAULT_VLLM_RERANK_MODEL
                    logger.debug("using_vllm_reranker", user_id=user_id, model=model)
                    return VLLMReranker(
                        base_url=settings.rerank_base_url,
                        model=model,
                        api_key=settings.rerank_api_key or None,
                        prompt_format=settings.rerank_prompt_format,
                        instruction=settings.rerank_instruction,
                    )
                # Prompt-scoring path on SELF_HOSTED_BASE_URL. Re-resolve only a
                # stale REMOTE-provider default to the configurable self-hosted
                # default (SELF_HOSTED_RERANK_MODEL) — which a pure-vLLM stack
                # must override away from the Ollama-registry id so scoring does
                # not 404 to all-zero relevance.
                if not model or model in non_self_hosted_defaults:
                    model = settings.self_hosted_rerank_model or DEFAULT_SELF_HOSTED_RERANK_MODEL
                logger.debug("using_self_hosted_reranker", user_id=user_id, model=model)
                return SelfHostedReranker(
                    base_url=settings.self_hosted_base_url,
                    model=model,
                    api_key=settings.self_hosted_api_key or None,
                    prompt_format=settings.rerank_prompt_format,
                    instruction=settings.rerank_instruction,
                )

        # API-key providers (Voyage, Cohere).
        # Issue #385: workspace-keyed lookup; user_id is for audit, not a filter.
        # Without a workspace context the reranker is treated as not configured —
        # API-key reranker rows live in the external_api_keys table which is now
        # workspace-scoped (NOT NULL), so a no-workspace caller has nothing to find.
        if not workspace_id:
            logger.debug("no_reranker_configured", user_id=user_id, reason="no_workspace_context")
            return None

        # #1569: RESOLVE_STORED_BYOK_KEYS=false — the API-key rerankers exist
        # only as external_api_keys rows, so there is nothing left to resolve.
        from services.byok_resolution import stored_byok_keys_disabled

        if stored_byok_keys_disabled("reranker"):
            logger.debug(
                "no_reranker_configured", user_id=user_id, reason="stored_byok_keys_disabled"
            )
            return None

        result = await self.db.execute(
            _reranker_key_query(
                ExternalAPIKey,
                UUID(workspace_id) if isinstance(workspace_id, str) else workspace_id,
                UUID(context_id) if isinstance(context_id, str) else context_id,
            )
        )
        api_key_entry = result.scalar_one_or_none()

        if not api_key_entry:
            logger.debug("no_reranker_configured", user_id=user_id, context_id=context_id)
            return None

        provider_name = str(api_key_entry.provider)
        if (
            context_ids
            and len(context_ids) > 1
            and not await self._key_serves_every_context(
                provider_name, [UUID(str(cid)) for cid in context_ids], api_key_entry.workspace_id
            )
        ):
            logger.debug(
                "no_reranker_configured",
                user_id=user_id,
                context_id=context_id,
                reason="not_every_context_reranks_with_a_key",
            )
            return None

        # Decrypt API key
        encryptor = get_encryptor()
        api_key = encryptor.decrypt(str(api_key_entry.encrypted_value))

        # Load project search config for model selection (Issue #130)
        model_name = await self._get_reranker_model(context_id, provider_name)

        # Return appropriate provider with dynamic model
        if provider_name == "voyage":
            logger.debug("using_voyage_reranker", user_id=user_id, model=model_name)
            return VoyageReranker(api_key, model=model_name)
        elif provider_name == "cohere":
            logger.debug("using_cohere_reranker", user_id=user_id, model=model_name)
            return CohereReranker(api_key, model=model_name)

        logger.warning("unknown_reranker_provider", provider=provider_name)
        return None

    async def _key_serves_every_context(
        self, provider: str, context_ids: Sequence[UUID], workspace_id: UUID
    ) -> bool:
        """Whether each context would send its own recalls to ``provider`` (#3393).

        That is: its stored settings have reranking on and not with the
        self-hosted reranker, and the key it can use is one of ``provider``. A
        context without stored settings does not count as reranking.
        """
        from models.config import ContextSearchConfig

        wanted = set(context_ids)
        reranking = (
            await self.db.execute(
                select(ContextSearchConfig.context_id).where(
                    ContextSearchConfig.context_id.in_(wanted),
                    ContextSearchConfig.use_rerank.is_(True),
                    ContextSearchConfig.reranker_provider.is_distinct_from("self_hosted"),
                )
            )
        ).scalars()
        if set(reranking) != wanted:
            return False
        for context_id in wanted:
            usable = await self.db.execute(
                _reranker_key_query(ExternalAPIKey.provider, workspace_id, context_id)
            )
            if usable.scalar_one_or_none() != provider:
                return False
        return True

    async def rerank(
        self,
        query: str,
        candidates: list[dict],
        user_id: str,
        k: int,
        context_id: str | None = None,
        workspace_id: str | None = None,  # NEW: Workspace ID (Issue #146)
        outcome: dict[str, Any] | None = None,
        context_ids: Sequence[str] | None = None,
    ) -> list[dict]:
        """Rerank search results using active provider.

        Args:
            query: Search query
            candidates: Candidate results with a 'payload'; the text scored
                for each is ``rerank_document`` (no payload key is required).
            user_id: User ID
            k: Number of top results to return
            context_id: Optional context ID (Issue #82)
            workspace_id: Optional workspace ID (Issue #146)
            outcome: Optional out-parameter; ``outcome["scored"]`` says whether
                a provider actually scored the candidates (#1989). ``False``
                when there was nothing to score or no active provider, in
                which case the candidates come back untouched.
            context_ids: Every context the candidates come from, for a recall
                over several (see :meth:`get_active_provider`).

        Returns:
            Reranked results or original candidates if no reranker available
        """
        if outcome is not None:
            outcome["scored"] = False
        if not candidates:
            return candidates

        provider = await self.get_active_provider(
            user_id, context_id, workspace_id, context_ids=context_ids
        )

        if not provider:
            return candidates

        # Prepare documents for reranking
        # #2015: plus the matched chunk's text when a content chunk found it.
        documents = [rerank_document(c) for c in candidates]

        # Every candidate is scored (the cut to k comes after) so the shared
        # no-signal guard below sees the whole list, for every provider (#2033).
        n = len(candidates)
        results = await provider.rerank(query, documents, n)

        if outcome is not None:
            outcome["scored"] = True
        # The guard judges only a list that covers every candidate. A provider
        # that returns fewer results than candidates is not judged (and only
        # its returned results are mapped below).
        if n >= 2 and len(results) == n:
            # A relevance_score of None is a document the provider could not
            # score (self_hosted, #2033); the verdict is on the scored ones.
            # Exact equality on purpose: a near-flat tolerance is to be
            # decided from eval numbers (kagura-memory-eval N7-R), not guessed.
            scores = {r["relevance_score"] for r in results if r["relevance_score"] is not None}
            if scores == {0.0}:
                # The measured Qwen3-on-Ollama case: raise so SearchService
                # fails open (rerank_failed_open) and the hybrid scores stay.
                raise RerankNotDiscriminatingError(
                    f"{provider.provider_name} rerank scored all {n} candidates 0"
                )
            if len(scores) == 1:
                # Identical non-zero scores: a legitimate tie is possible on a
                # small list (two relevant docs at 1, duplicate memories), so
                # not a failure — but no ranking either. Keep the hybrid order
                # and scores rather than overwrite them with one constant.
                logger.info("rerank_no_signal", provider=provider.provider_name, doc_count=n)
                return candidates[:k]

        # Map reranked results back to candidates: scored ones in score order,
        # then unscored ones (None) in their hybrid order. They are stamped
        # RERANK_UNSCORED_KEY so the later re-sorts (reinforce, graph boost)
        # keep them after every scored candidate (#2062).
        reranked = []
        unscored_idx: list[int] = []
        for result in results:
            candidate = candidates[result["index"]]
            if result["relevance_score"] is None:
                candidate[RERANK_UNSCORED_KEY] = True
                unscored_idx.append(result["index"])
                continue
            candidate["rerank_score"] = result["relevance_score"]
            candidate["hybrid_score"] = result["relevance_score"]  # Override hybrid score
            reranked.append(candidate)
        unscored = [candidates[i] for i in sorted(unscored_idx)]
        if reranked and unscored:
            _floor_unscored_scores(unscored, min(c["rerank_score"] for c in reranked))
        reranked = (reranked + unscored)[:k]

        logger.debug(
            "reranking_completed",
            provider=provider.provider_name,
            input_count=len(candidates),
            output_count=len(reranked),
        )

        return reranked

    async def _get_reranker_model(self, context_id: str | None, provider_name: str) -> str:
        """Get reranker model name from context configuration.

        Issue #130: Dynamic model selection based on context settings.

        Args:
            context_id: Context ID (string format)
            provider_name: Reranker provider name ('voyage' or 'cohere')

        Returns:
            Model name string (provider-specific)
        """
        if not context_id:
            model = default_reranker_model_for(provider_name)
            logger.debug(
                "reranker_model_default",
                provider=provider_name,
                model=model,
                reason="no_context_id",
            )
            return model

        # Load config from database
        try:
            repo = ContextSearchConfigRepository(self.db)
            config = await repo.create_or_get(UUID(context_id))

            model = config.reranker_model or default_reranker_model_for(provider_name)
            # The key decides the provider. A model of the other provider's list
            # would only be refused there: use the key's provider's default.
            if config.reranker_provider != provider_name:
                if model in REMOTE_RERANKER_DEFAULT_MODELS - set(
                    RERANKER_PROVIDER_MODELS.get(provider_name, ())
                ):
                    model = default_reranker_model_for(provider_name)
                logger.warning(
                    "reranker_provider_mismatch",
                    context_id=context_id,
                    config_provider=config.reranker_provider,
                    active_provider=provider_name,
                    model=model,
                )

            logger.debug(
                "reranker_model_loaded",
                context_id=context_id,
                provider=provider_name,
                model=model,
            )
            return model

        except Exception as e:
            model = default_reranker_model_for(provider_name)
            logger.warning(
                "reranker_model_load_failed",
                context_id=context_id,
                provider=provider_name,
                error=str(e),
                fallback_model=model,
            )
            return model
