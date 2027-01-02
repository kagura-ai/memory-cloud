"""Pydantic schemas for API request/response validation.

Based on Issue #1 - API specifications.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    StrictBool,
    ValidationError,
    field_validator,
    model_serializer,
    model_validator,
)

from auth.admission import AdmittedVia, InviteIssuer
from auth.connector_keys import reject_reserved_key_name
from auth.workspace_roles import ContextRole, WorkspaceRole
from config.constants import MAX_OBSERVATIONS_PER_MEMORY, RERANKER_PROVIDER_MODELS
from models.api_base import TZAwareBaseModel
from utils.hybrid_weights import validate_hybrid_weights
from utils.public_id import PublicIdPrefix, public_id_pattern
from utils.query_bounds import NO_NUL_PATTERN
from utils.tag_groups import TAG_GROUPS_KEY
from utils.user_facts_arm import (
    USER_FACTS_LANE_CHARS_MAX,
    USER_FACTS_LANE_CHARS_MIN,
    USER_FACTS_LANE_ROWS_MAX,
    USER_FACTS_LANE_ROWS_MIN,
)
from utils.user_prefs import LOCALE_PATTERN

logger = logging.getLogger(__name__)

# Summary-length guidance, named so the write-time lint (#1502) can advise the
# caller on exactly the thresholds this schema already logs about, rather than
# restating literals that would drift apart.
# #1743: tags come back on every recall / reference / get_cluster item, so a
# write may carry at most this many, each at most this long. Enforced on new
# remember / update_memory writes only — stored rows are never rejected on read.
MEMORY_TAGS_MAX_COUNT = 50
MEMORY_TAG_MAX_CHARS = 100


def _check_memory_tags(tags: list[str] | None) -> list[str] | None:
    """Validate a remember / update_memory ``tags`` list against the #1743 caps."""
    if tags is None:
        return tags
    if len(tags) > MEMORY_TAGS_MAX_COUNT:
        raise ValueError(f"at most {MEMORY_TAGS_MAX_COUNT} tags (got {len(tags)})")
    for idx, tag in enumerate(tags):
        if len(tag) > MEMORY_TAG_MAX_CHARS:
            raise ValueError(
                f"tag at index {idx} exceeds {MEMORY_TAG_MAX_CHARS} characters (got {len(tag)})"
            )
    return tags


# ``PATCH /api/v1/memory/{id}`` keeps caps of its own (#439, older than #1743).
PATCH_TAGS_MAX_COUNT = 100
PATCH_TAG_MAX_CHARS = 64


def _check_patch_tag_chars(tags: list[str]) -> list[str]:
    """Cap each PATCH tag at PATCH_TAG_MAX_CHARS characters."""
    for idx, tag in enumerate(tags):
        if len(tag) > PATCH_TAG_MAX_CHARS:
            raise ValueError(
                f"tag at index {idx} exceeds {PATCH_TAG_MAX_CHARS} chars "
                f"(got {len(tag)}): '{tag[:32]}…'"
            )
    return tags


def check_tag_count(tags: list[str], max_count: int) -> list[str]:
    """Cap the length of the list ``add_tags`` / ``remove_tags`` produce (#2585).

    The count cap only: the per-tag length cap applies to the tags a call adds
    (the ``add_tags`` validators), so a stored tag longer than this surface
    allows, written through the other one, never blocks an edit that leaves it
    alone. The message matches the ``tags`` caps' own.
    """
    if len(tags) > max_count:
        raise ValueError(f"at most {max_count} tags (got {len(tags)})")
    return tags


SUMMARY_SHORT_THRESHOLD = 50
# #3227: the floor for a summary that is mostly kana / CJK ideographs, in the
# write lint's weighted count (each such character counts as two): about 20
# characters, the length at which a Japanese sentence already names its subject
# and outcome ("牧場の柵を、おととい直した" plus a qualifier).
SUMMARY_SHORT_THRESHOLD_CJK = 40
SUMMARY_LONG_THRESHOLD = 400
# The hard cap on ``summary``. MCP ``remember`` / ``remember_batch`` cut a longer
# summary to it at a sentence boundary (``summary_truncated``) instead of refusing.
SUMMARY_MAX_LENGTH = 500
SUMMARY_MIN_LENGTH = 10

# ============================================================================
# OAuth2 Token Introspection (RFC 7662, Issue #157)
# ============================================================================


class TokenIntrospectionResponse(BaseModel):
    """OAuth 2.0 Token Introspection Response (RFC 7662).

    Issue #157: Type-safe response model for /introspect endpoint.

    Attributes:
        active: Whether token is active
        client_id: Client identifier (if active)
        scope: Granted scopes (if active)
        exp: Expiration timestamp (if active)
        iat: Issued-at timestamp (if active)
        token_type: Token type (if active)
        aud: Audience/Resource (RFC 8707, if present)
    """

    active: bool
    client_id: str | None = None
    scope: str | None = None
    exp: int | None = None
    iat: int | None = None
    token_type: str | None = None
    aud: str | None = None  # RFC 8707 audience claim


# ============================================================================
# Memory API Schemas
# ============================================================================


class ObservationItem(BaseModel):
    """One numeric observation stored with a new memory (#3345).

    The value rules (metric and unit length, a finite number) are
    ``services.measurement_service.validate_observation``'s, the same for every
    write path. A field not listed here is refused rather than dropped.
    """

    model_config = ConfigDict(extra="forbid")

    metric: str = Field(description="Series name, max 64 characters")
    value: float = Field(description="A finite number")
    unit: str | None = Field(default=None, description="Unit, max 32 characters")
    measured_at: datetime | None = Field(
        default=None,
        description="ISO 8601 observation time; naive = UTC. Default: when the memory is stored",
    )

    @field_validator("value", mode="before")
    @classmethod
    def _no_boolean(cls, v: Any) -> Any:
        """``true`` would be read as 1.0."""
        if isinstance(v, bool):
            raise ValueError("'value' must be a number")
        return v

    @field_validator("measured_at", mode="before")
    @classmethod
    def _iso_only(cls, v: Any) -> Any:
        """An ISO 8601 string, read as ``record_measurement`` reads it: a number
        would be taken as a Unix time."""
        if v is None or isinstance(v, datetime):
            return v
        if not isinstance(v, str):
            raise ValueError("'measured_at' must be an ISO 8601 datetime string")
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00"))
        except ValueError:
            raise ValueError(f"'measured_at' is not a valid ISO 8601 datetime: {v!r}") from None


class RememberRequest(BaseModel):
    """Request schema for remember() API.

    Example:
        {
            "summary": "認証エラー修正。JWTトークン有効期限チェック追加。",
            "context_summary": "ユーザーからログイン失敗の報告があり...",
            "content": "auth.pyのverify_token関数にexpired_atの検証を追加",
            "details": {"code_diff": "...", "test_results": "..."},
            "type": "code",
            "importance": 0.8,
            "tags": ["python", "authentication"],
            "context": {"context_id": "my-context", "file_path": "auth.py"}
        }
    """

    # Layer 1: 検索用サマリー (必須)
    summary: str = Field(
        ...,
        min_length=SUMMARY_MIN_LENGTH,
        max_length=SUMMARY_MAX_LENGTH,
        description="検索用サマリー",
    )

    # Layer 2: 文脈説明 (推奨)
    context_summary: str | None = Field(default=None, max_length=2000, description="背景・文脈説明")

    # Layer 3: 完全詳細
    content: str = Field(..., min_length=1, description="基本内容")
    details: dict | None = Field(default=None, description="完全詳細（JSONB）")

    # メタデータ
    type: str = Field(..., min_length=1, max_length=50, description="メモリタイプ")
    importance: float = Field(default=0.5, ge=0.0, le=1.0, description="重要度 (0.0-1.0)")
    tags: list[str] = Field(default_factory=list, description="タグ")
    context: dict | None = Field(default=None, description="コンテキスト情報")
    private_workspace_id: UUID | None = Field(
        default=None,
        description="Require the caller's own private context in this selected workspace at commit time.",
    )

    # Issue #886: orthogonal delivery attribute (NOT a memory type). 'always'
    # pins the memory to persistent on write (deterministic always-load); the
    # default 'on_recall' is the legacy probabilistic-only behavior. The Literal
    # set is pinned to models.memory._ALL_DELIVERY_MODES by a cross-module drift
    # test. 'on_trigger' is realized via Time Memory (type='time').
    delivery_mode: Literal["always", "on_recall", "on_trigger"] = Field(
        default="on_recall",
        description="Delivery mode: always (pin, load every turn) | on_recall (default) | on_trigger",
    )

    # Issue #213: Origin tracking for external integration
    source_uri: str | None = Field(
        default=None,
        max_length=2048,
        description="Origin URI: file://, http(s)://, vault://, obsidian://",
    )
    source_type: Literal["file", "url", "vault", "api", "manual"] | None = Field(
        default=None, description="Origin type"
    )

    # Issue #215: Explicit links (declared_link edges)
    linked_memory_ids: list[UUID] | None = Field(
        default=None,
        description="Explicit links to existing memories (creates declared_link edges)",
    )
    linked_source_uris: list[str] | None = Field(
        default=None,
        description="Explicit links by source_uri (resolved at remember time, unresolved silently skipped)",
    )
    # #1208: fact succession — this new memory supersedes an existing one.
    # Creates a supersedes edge (src=new, dst=old, origin='declared'); the old
    # memory is shadowed out of default recall but never deleted (reachable
    # via include_superseded / explore; deleting the edge restores it fully).
    supersedes: UUID | None = Field(
        default=None,
        description="Memory ID this new memory supersedes (old one is shadowed, not deleted)",
    )
    # #2330: when the fact held / the event happened (ISO 8601 date or
    # datetime). Sugar for details.observed_at: MemoryService folds it into
    # details first thing (a disagreeing details.observed_at is a ValueError
    # there, so every write tool reports the conflict as validation_error)
    # and reads details only from then on.
    observed_at: str | None = Field(
        default=None,
        max_length=40,
        description="When the fact held or the event happened (ISO 8601 date or datetime); "
        "stored as details.observed_at",
    )
    # #3345: a memory and its observations in one transaction. The service
    # checks what the two fields require of each other.
    observations: list[ObservationItem] | None = Field(
        default=None,
        min_length=1,
        max_length=MAX_OBSERVATIONS_PER_MEMORY,
        description="1-50 numeric observations stored with this memory, all or nothing. "
        "Needs idempotency_key. Not for type 'conversation'.",
    )
    idempotency_key: str | None = Field(
        default=None,
        min_length=1,
        max_length=128,
        pattern=r"^[A-Za-z0-9._:-]+$",
        description="Required with observations and only accepted with them: 1-128 characters "
        "of A-Z a-z 0-9 . _ : -, scoped to the caller and the context. The same key with the "
        "same request returns the ids of the first write; with another request it is a 409.",
    )

    @field_validator("tags")
    @classmethod
    def _cap_tags(cls, v: list[str]) -> list[str]:
        """#1743: at most MEMORY_TAGS_MAX_COUNT tags of MEMORY_TAG_MAX_CHARS each."""
        return _check_memory_tags(v) or []

    @field_validator("summary")
    @classmethod
    def validate_summary_length(cls, v: str) -> str:
        """Validate summary length and warn if approaching maximum.

        Optimal summary length: 100-250 characters
        Warning threshold: 400 characters (80% of max 500)
        Maximum: 500 characters (enforced by Field constraint)
        """
        length = len(v)

        if length > SUMMARY_LONG_THRESHOLD:
            logger.warning(
                f"Summary length ({length} chars) exceeds recommended 250 chars. "
                f"Consider splitting into multiple semantic memories for better search quality. "
                "See docs: https://github.com/kagura-ai/memory-cloud/blob/main/"
                "docs/chunking-guide.md"
            )
        elif length < SUMMARY_SHORT_THRESHOLD:
            logger.info(
                f"Summary length ({length} chars) is quite short. "
                f"Consider adding more context for better semantic matching (optimal: 100-250 chars)."
            )

        return v


class PersistenceInfo(BaseModel):
    """What a write's ``scope`` means for durability.

    ``scope="working"`` reads as "not saved yet", which is wrong: the row is
    committed before the write returns. This block says what the scope actually
    implies, so a caller does not have to guess whether a memory survives until
    consolidation promotes it.

    A memory is kept until its owner or writer deletes it: no pass
    archives or deletes it for age or disuse. Removal is an explicit forget()
    or, where a deployment enables it, near-duplicate merge — pinned memories
    (``delivery_mode='always'``) are exempt from that.
    """

    scope: Literal["working", "persistent"]
    committed: bool = Field(
        default=True,
        description=(
            "The memory row is committed to PostgreSQL before this response is "
            "returned. Always true — scope does not gate durability."
        ),
    )
    promotes_via: str | None = Field(
        default=None,
        description=(
            "The maintenance pass that can promote this memory to "
            "scope='persistent' on this deployment: 'sleep_consolidation', "
            "'legacy_consolidation', or null when the memory is already "
            "persistent or no consolidation pass is enabled here."
        ),
    )
    consolidation_archive_min_age_days: int | None = Field(
        default=None,
        description=(
            "Always null: consolidation archives no memory, so there is no age "
            "floor. Kept so the block keeps its shape; a memory is kept until "
            "it is deleted (an explicit forget(), or near-duplicate merge where "
            "enabled, which skips pinned memories)."
        ),
    )
    detail: str = Field(description="One-line summary of the above for the calling agent.")


class WriteLintHint(BaseModel):
    """One advisory recall-ability hint about a just-written memory.

    Advisory only: the memory is already stored, and hints never affect the
    write. They exist because recall quality depends on how the summary and
    tags were written, and nothing else tells the writer at the time.

    ``tag_near_duplicate`` compares against a per-context tag vocabulary that
    the server caches for up to two minutes (#1512). Tags written through this
    API are reflected immediately; a tag removed by forget() or an update may
    still be cited for up to that window.

    ``supersede_sibling`` (#3210) is about the memory a ``supersedes`` write
    replaced: one entry per memory that still reads as current for it (a
    paraphrase whose supersede suggestion names it, another memory that
    also supersedes it, or the memory its own suggestion names), with its id
    in ``subject`` and the head of its summary in ``summary``. Nothing is
    changed for them.
    """

    code: str = Field(
        description=(
            "Stable machine-readable hint id: summary_short, summary_long, "
            "summary_narrative, no_tags, tag_near_duplicate, tag_normalized, "
            "event_date_mismatch, user_fact_type, supersede_sibling, "
            "observed_at_no_offset, supersedes_shorter, event_unresolved, "
            "content_long."
        )
    )
    hint: str = Field(description="What to do differently, in a few sentences at most.")
    subject: str | None = Field(
        default=None,
        description="The specific value the hint is about (e.g. the tag), when applicable.",
    )
    replacement: str | None = Field(
        default=None,
        description=(
            "tag_normalized only: the stored spelling that replaced ``subject`` "
            "(remember(tags_normalize=true), #1853)."
        ),
    )
    summary: str | None = Field(
        default=None,
        description=(
            "supersede_sibling only: the head of ``subject``'s summary, so the "
            "caller can tell which memory is meant (#3210)."
        ),
    )


class RememberResponse(BaseModel):
    """Response schema for remember() API."""

    status: str = "success"
    memory_id: UUID
    scope: str
    # #2043: a new memory starts at version 1 — the value to pass as
    # update_memory's expected_version.
    version: int = 1
    # Issue #1505: durability transparency. Derived from ``scope`` at
    # construction time by ``services.persistence.persistence_info``.
    persistence: PersistenceInfo | None = None
    # Issue #1502: advisory write-time recall-ability hints. Empty (and omitted
    # from the MCP response) when the write looks fine — presence is the signal.
    lint: list[WriteLintHint] = Field(default_factory=list)
    # #2689: the stored details.observed_at (None when unset), handed to the
    # MCP write responses, which echo it with its weekday. ``exclude=True``:
    # REST /remember serialises this model, and its response stays as it was.
    observed_at: str | None = Field(default=None, exclude=True)
    # The stored event dates (details.event_start / event_end, resolved from
    # details.event_phrase) and the phrase itself, for the MCP write responses:
    # the dates with their weekday, or event_unresolved when the phrase did not
    # resolve. Excluded from REST like observed_at.
    event_start: str | None = Field(default=None, exclude=True)
    event_end: str | None = Field(default=None, exclude=True)
    event_phrase: str | None = Field(default=None, exclude=True)
    # #3345: a write with observations.
    measurement_ids: list[UUID] = Field(
        default_factory=list,
        description="Ids of the observations stored with the memory, in request order",
    )
    replayed: bool = Field(
        default=False,
        description="True when idempotency_key named an earlier identical request: the ids are "
        "that write's and nothing was written now",
    )


class RecallRequest(BaseModel):
    """Request schema for recall() API (Hybrid Search).

    Example:
        {
            "query": "認証エラーの解決方法",
            "k": 5,
            "use_rerank": false,
            "filters": {
                "context_id": "my-context",
                "scope": "persistent",
                "type": "code"
            }
        }
    """

    # #1212 gate2/CSO: bounded so oversized payloads 422 at the schema instead
    # of reaching the embedding call / BM25 / classifier. 8000 chars leaves
    # ample room for HyDE-style hypothetical-answer queries.
    query: str = Field(..., min_length=1, max_length=8000, description="検索クエリ")
    k: int = Field(default=5, ge=1, le=100, description="返却結果数")
    # #1572: None means "caller did not specify" — SearchService then follows the
    # context's search config (use_rerank). An explicit False forces off; an
    # explicit True still requires the context to allow it (#130 AND gate).
    use_rerank: bool | None = Field(
        default=None,
        description=(
            "Reranking (Voyage/Cohere BYOK, or self_hosted). Omit to follow the "
            "context's search config; set false to force off."
        ),
    )
    filters: dict | None = Field(
        default=None,
        description=(
            "オプショナルフィルタ. `tag_groups`, an array of arrays of tags, combines tag "
            'conditions: `[["A","B"],["C"]]` is (A or B) and C. Not together with `tags`, '
            "`tags_match` or `tags_normalize`."
        ),
    )
    # #1212: None means "caller did not specify". MemoryService.recall resolves
    # it to "hybrid" — or, when the context opts into routing_mode='active', to
    # the query-router's lane. An explicitly passed search_mode ALWAYS wins.
    search_mode: str | None = Field(
        default=None,
        pattern="^(hybrid|semantic|keyword)$",
        description=(
            "Search mode: hybrid (default when omitted), semantic (vector only), "
            "keyword (BM25 only). Omit to allow query-intent routing on contexts "
            "with routing_mode='active' (#1212)."
        ),
    )
    include_explore_hints: bool = Field(
        default=False,
        description="Include up to 3 explore_hints in response suggesting good seeds for explore()",
    )
    # #1208: shadowed (superseded) memories are demoted out of results by
    # default; true returns them annotated with superseded_by for audit.
    # #2123: true also turns off folding, so judge-verified older versions
    # come back as their own rows instead of under the newest one's ``folded``.
    include_superseded: bool = Field(
        default=False,
        description=(
            "Include the earlier states a supersedes link hides (each with "
            "superseded_by, the later memory that updates it) and return folded "
            "older versions as their own rows"
        ),
    )
    # #2124: the top ``full`` results carry their content (each cut at 1,500
    # characters), so an agent can answer without a reference() round trip.
    # None → none here (REST and internal callers); the MCP recall tool sends 3
    # when its caller omits it. Never more than ``k``. Strict: a bool or a
    # numeric string is refused, as the MCP handler refuses it.
    full: int | None = Field(
        default=None,
        ge=0,
        le=100,
        strict=True,
        description=(
            "How many of the top results carry content, each cut at 1,500 "
            "characters (content_truncated / content_next_offset when cut). "
            "Omit or 0 for summaries only."
        ),
    )
    # #3004: "date" returns the same rows oldest first, each with ``date`` /
    # ``date_source``; the search itself is unchanged. "relevance" (default)
    # is the response as before.
    order: Literal["relevance", "date"] = Field(
        default="relevance",
        description=(
            "relevance (default) or date: the same results oldest first, each with "
            "date (YYYY-MM-DD) and date_source (event, observed or created). With "
            "date, include_superseded defaults to true."
        ),
    )

    # #3149: this request's own hybrid weights. Both or neither; they rank this
    # response only (weighted fusion, whatever the context's fusion) and write
    # nothing, so a sync-locked context accepts them too.
    semantic_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        strict=True,
        allow_inf_nan=False,
        description=(
            "Semantic weight for this request only (0-1, with bm25_weight, the two "
            "summing to 1). Ranks this response with weighted fusion in place of the "
            "context's weights and fusion; hybrid search_mode only. Omit both to "
            "follow the context's search config."
        ),
    )
    bm25_weight: float | None = Field(
        default=None,
        ge=0.0,
        le=1.0,
        strict=True,
        allow_inf_nan=False,
        description="Keyword (BM25) weight for this request only; see semantic_weight.",
    )

    @model_validator(mode="before")
    @classmethod
    def _tag_groups_is_a_filter(cls, data: Any) -> Any:
        """Other unknown keys are ignored; this one would leave the search unfiltered."""
        if isinstance(data, dict) and TAG_GROUPS_KEY in data:
            raise ValueError("tag_groups is not a field of the request; use filters.tag_groups")
        return data

    @model_validator(mode="after")
    def _date_order_includes_superseded(self) -> "RecallRequest":
        """#3004: a change history needs the older rows; an explicit value wins."""
        if self.order == "date" and "include_superseded" not in self.model_fields_set:
            self.include_superseded = True
        return self

    @model_validator(mode="after")
    def _check_hybrid_weights(self) -> "RecallRequest":
        """#3149: both or neither, summing to 1, hybrid search_mode only."""
        validate_hybrid_weights(self.semantic_weight, self.bm25_weight, self.search_mode)
        return self

    @property
    def hybrid_weights(self) -> tuple[float, float] | None:
        """#3149: ``(semantic_weight, bm25_weight)`` when the request carries them."""
        if self.semantic_weight is None or self.bm25_weight is None:
            return None
        return self.semantic_weight, self.bm25_weight


class SupersedeAcceptance(TZAwareBaseModel):
    """#2427: whether the caller may accept a supersede suggestion.

    The server's answer, from the rule the accept path enforces: write access
    to the context, both memories the caller's own (#1803/#2313), a candidate
    not written after the memory carrying it (#2308), and no different
    declared edge on the pair (#2518). ``reason`` is set only when ``allowed``
    is false: ``not_writable`` (no write access to the context, an agent
    binding that does not grant the write included), ``not_owner`` (either
    memory, or both, is not the caller's own; which one is never said),
    ``newer_candidate`` (the candidate was written after this memory),
    ``edge_exists`` (a different declared edge already links the pair: keep it
    and dismiss the suggestion, or replace it with
    ``create_edge(overwrite=true)``), ``target_superseded`` (#3210: another
    memory already supersedes the candidate, so accepting would make a second
    current version; the candidate's ``target_superseded_by`` names the
    current one when the caller may see it). The write path still checks on
    its own.
    """

    allowed: bool
    reason: (
        Literal["not_writable", "not_owner", "newer_candidate", "target_superseded", "edge_exists"]
        | None
    ) = None


class SupersedeCandidate(TZAwareBaseModel):
    """#1403: a near-duplicate the memory likely supersedes (a suggestion — never
    an auto-created edge).

    Detected at ingest by the k-NN seeding (top-1 neighbor at cosine >=
    _SUPERSEDE_SUGGEST_THRESHOLD) and stored on the new memory. Surfaced —
    liveness-guarded — on recall()/reference() so a client can offer a
    confirm→create_edge(edge_type="supersedes") action. It disappears on its own
    once the target is deleted (self-healing) or the suggestion is accepted (the
    stored key is cleared when the matching supersedes edge is created). The
    #1208 over-supersede prevention is preserved: the edge is only ever created
    on explicit user/agent confirmation, never by this suggestion.
    """

    memory_id: UUID
    summary: str
    similarity: float
    detected_at: datetime | None = None
    # #2016: True when the deployment's judge (SUPERSEDE_VERIFY_MODE=llm)
    # confirmed, at or above its confidence floor, that this memory replaces
    # the candidate — the signal a client may auto-accept on. Absent (None)
    # when unverified; a candidate judged a parallel fact is not surfaced.
    # Both hold only while the verdict is about both memories' current texts
    # (#2059): after an edit of either, the candidate surfaces unverified.
    verified: bool | None = None
    # #2427: whether the caller may accept this suggestion. Set on reference(),
    # the PATCH reply and, #2508, recall rows; absent (None) where it was not
    # evaluated (a failed evaluation, a share-key read).
    acceptance: SupersedeAcceptance | None = None
    # #3210: the current memory (head of the chain) that already replaced this
    # candidate, when another memory supersedes it and the caller may see that
    # one. A bare id, like ``superseded_by``; but ``superseded_by`` names a
    # row's direct newest superseder and this the chain's head, so the two can
    # differ on one page. Absent (None) when the candidate is current, the
    # head is not visible to the caller, or acceptance was not evaluated, and
    # when the head is this very memory (``already_current`` instead).
    target_superseded_by: UUID | None = None
    # #3210: True when the memory carrying the suggestion heads the chain
    # that already replaced the candidate: it is the current version, so there
    # is nothing to compare and the suggestion can be ignored (or dismissed);
    # the accept is still refused (``target_superseded``). Absent otherwise.
    already_current: bool | None = None


class FoldedVersions(TZAwareBaseModel):
    """#2123: older versions of one fact folded under the newest one in recall.

    A version is folded only when the deployment's judge verified the pair
    (``supersede_candidate.verified``) and both memories were in the same
    recall's candidate pool; ``include_superseded=true`` turns folding off.
    """

    # The number of folded versions. Equal to len(memory_ids) today; kept
    # separate so the id list may be capped later without a shape change.
    count: int
    # Folded memory ids, newest first.
    memory_ids: list[UUID]


# #3217: the next step a marked row carries (absent on every other row).
# #3228: which one to keep and how to undo it; the sentence on which to keep
# names no tool, so the google view keeps it.
ALSO_CURRENT_HINT = (
    "Also current for a fact this memory replaced. Keep what holds now: "
    "later observed_at, else created_at (own_date vs dates); equal: the text decides. "
    "Stale: create_edge(source_id=<kept>, target_id=<stale>, edge_type='supersedes'); "
    "delete_edge undoes it. Both right: a 'related_to' edge ends this mark."
)


class AlsoCurrent(BaseModel):
    """#3217: other memories that also read as current for a fact this one replaced.

    Each named memory heads its own chain of superseders, as this row does,
    from a memory both replace. Only memories the caller may see are named, at
    most five, newest first. A declared ``related_to`` edge between the two
    (or a dismissal naming the other) says both are right and ends the mark.
    """

    memory_ids: list[UUID]
    # #3228: per id, in the same order, its observed_at as stored, else its
    # created_at (UTC); compared with this row's to tell which one holds now.
    dates: list[str] | None = None
    # This row's date, read the same way: a minimal row has no created_at, so
    # without it a row lacking observed_at has nothing to compare.
    own_date: str | None = None
    hint: str = ALSO_CURRENT_HINT


class MemoryResponse(TZAwareBaseModel):
    """Response schema for single memory."""

    memory_id: UUID
    summary: str
    context_summary: str | None
    type: str
    importance: float
    scope: str
    created_at: datetime
    # Issue #1047: per-memory recency/staleness cue for the agent consumer.
    # ``updated_at`` is the last real change (None if never edited since create),
    # so an agent can self-assess whether a fact may be stale without extra calls.
    updated_at: datetime | None = None
    # #2330: when the fact held (details.observed_at: a date or a UTC datetime).
    observed_at: str | None = None
    # The event's own days (details.event_start / event_end, YYYY-MM-DD); the
    # MCP rows carry them with event_weekday. Excluded from REST, whose rows
    # stay as they were.
    event_start: str | None = Field(default=None, exclude=True)
    event_end: str | None = Field(default=None, exclude=True)
    # #3288: who wrote it and by which path, when it is not the caller's own
    # manual write (``services.memory_origin``). Set by the MCP recall tool and
    # the agent bootstrap only; the REST /memory rows stay as they were.
    origin: Literal["connector", "turns", "agent", "member", "sleep", "unknown"] | None = Field(
        default=None, exclude=True
    )
    # #3372: how many measurements the memory carries that the caller can read
    # (``services.measurement_service``). Set by the MCP recall tool only; the
    # REST recall rows and the agent bootstrap stay as they were. The REST list
    # has its own item model (#3376).
    measurement_count: int | None = Field(default=None, exclude=True)
    client: str
    tags: list[str]
    context: dict | None
    score: float | None = Field(None, description="検索スコア（recall時のみ）")
    source_uri: str | None = None
    # Issue #887: response models must allow 'connector' (the server-stamped
    # value on connector-ingested memories); recall/reference of a connector
    # memory would otherwise raise a Pydantic ValidationError. The *request*
    # schema (RememberRequest) intentionally omits it — the forge guard.
    source_type: Literal["file", "url", "vault", "api", "manual", "connector"] | None = None
    # #1208: fact-succession annotations. superseded_by is set when the
    # memory is shadowed AND include_superseded=true opted it back into the
    # results (default recall filters shadowed memories out entirely), and,
    # #3020, on the older memory of a link Sleep applied, which default recall
    # keeps (``models.memory.supersedes_edge_hides``).
    # contradicts lists memories linked by a contradicts edge (either
    # direction) — contradiction never hides, it annotates both sides.
    superseded_by: UUID | None = Field(
        default=None,
        description=(
            "The later memory that updates this one; this row is an earlier state "
            "and may still matter"
        ),
    )
    contradicts: list[UUID] = Field(default_factory=list)
    # #1403: liveness-guarded supersede suggestion (top-1 near-duplicate detected
    # at ingest). None unless this memory has a still-actionable candidate.
    supersede_candidate: SupersedeCandidate | None = None
    # #2123: judge-verified older versions of this fact that recall folded
    # under this (newest) row. None unless something was folded.
    folded: FoldedVersions | None = None
    # #3217: recall only — the other heads of a fact this memory replaced.
    # Absent from the body when unset (``_omit_unset_date`` below).
    also_current: AlsoCurrent | None = None
    # #2043: the memory's version (update_memory's expected_version).
    version: int | None = None
    # #2124: recall only, on the top ``full`` results — the memory's content,
    # cut at 1,500 characters. When cut, content_truncated is True and
    # content_next_offset is reference()'s content_offset for the rest.
    # None on every other result and on every other surface.
    content: str | None = None
    content_truncated: bool | None = None
    content_next_offset: int | None = None
    # #3004: set only by recall with order="date": the row's day (YYYY-MM-DD,
    # UTC) and where it came from. Absent from every body otherwise, explore's
    # included, which serializes this model without exclude_none
    # (``_omit_unset_date`` below).
    date: str | None = Field(
        default=None,
        description="recall with order='date' only: the row's day (YYYY-MM-DD; an event day as stored, the others UTC).",
    )
    date_source: Literal["event", "observed", "created"] | None = Field(
        default=None,
        description=(
            "recall with order='date' only: event (event_start), observed "
            "(observed_at) or created (created_at)."
        ),
    )

    # No return annotation on purpose: an annotated wrap serializer replaces
    # the model's JSON schema with that annotation in the OpenAPI document.
    @model_serializer(mode="wrap")
    def _omit_unset_date(self, handler: SerializerFunctionWrapHandler):
        """#3004: leave ``date`` / ``date_source`` (#3217: and ``also_current``)
        out of the body when unset."""
        payload = handler(self)
        if isinstance(payload, dict):
            if self.date is None:
                payload.pop("date", None)
            if self.date_source is None:
                payload.pop("date_source", None)
            if self.also_current is None:
                payload.pop("also_current", None)
        return payload

    class Config:
        from_attributes = True


class PinnedMemoryItem(TZAwareBaseModel):
    """A single always-load memory (Issue #886).

    Deliberately L1 + L2 only (summary + context_summary) — the deterministic
    always-load path injects these into the agent's context every turn, so the
    full L3 ``content`` is intentionally omitted and fetched on demand via
    ``reference(memory_id)``. No ``score`` field: this path is unranked.
    """

    memory_id: UUID
    summary: str
    context_summary: str | None
    type: str
    importance: float
    delivery_mode: str
    created_at: datetime

    class Config:
        from_attributes = True


class LoadPinnedRequest(BaseModel):
    """Request for the deterministic always-load read path (Issue #886).

    ``context_id`` selects which context's always-load set to return (the set
    is per-context). ``cap`` optionally overrides ``settings.pinned_load_cap``.
    """

    context_id: str | None = Field(
        default=None, description="Context UUID whose pinned memories to load"
    )
    cap: int | None = Field(
        default=None, ge=1, le=1000, description="Optional override for the max returned (bounded)"
    )


class LoadPinnedResponse(BaseModel):
    """Response for the deterministic always-load read path (Issue #886).

    ``memories`` is the complete, unranked, ordered set up to ``cap``. When the
    context holds more pinned memories than ``cap``, ``truncated`` is true and
    ``total_available`` reports the real count — the set is never silently cut.
    """

    status: str = "success"
    memories: list[PinnedMemoryItem]
    total_available: int
    truncated: bool
    cap: int


class GuardrailItem(TZAwareBaseModel):
    """One served guardrail-set entry (``load_guardrails``; docs/mcp-tools.md § Tool guardrails).

    One shape for both lists. ``summary`` (L1) is the text a client hook
    injects; ``context_summary`` (L2) is present on pinned items only and is
    ``None`` on tool-triggered items — the hook never injects it, and a
    rate-limit-exempt read with ``cap`` up to 1000 must not ship L2 text no
    consumer reads. Never L3 ``content``, never ``details`` beyond the
    normalized ``tool_trigger`` object (``None`` on pinned items). Provenance:
    ``source_type`` and ``authored_by_caller`` (``row.user_id == caller``, no
    id exposure) let a client label a foreign-authored guardrail.
    ``updated_at`` falls back to ``created_at`` (nullable column).
    """

    memory_id: UUID
    summary: str
    context_summary: str | None = None
    type: str
    importance: float
    delivery_mode: str
    tool_trigger: dict[str, Any] | None = None
    source_type: str
    authored_by_caller: bool
    created_at: datetime
    updated_at: datetime


class GuardrailIndexItem(TZAwareBaseModel):
    """One pointer row of ``load_guardrails``' index lane (#2334).

    The whole live trusted set of a small context, newest first: ``summary``
    is the 80-character head (``summary_cut`` when text was dropped — the full
    text is one ``reference(memory_id)`` away). ``authored_by_caller`` is the
    guardrail lanes' provenance flag, so a hook can label a foreign-authored
    row. ``updated_at`` falls back to ``created_at``. Kept flat so a later timestamp (e.g. an observation time)
    is one more optional field.
    """

    memory_id: UUID
    summary: str
    summary_cut: bool = False
    type: str
    authored_by_caller: bool
    updated_at: datetime


class LoadGuardrailsRequest(BaseModel):
    """Request for the deterministic guardrail-set read (``POST /memory/guardrails``).

    ``cap`` bounds the tool-triggered list only (``settings.guardrail_load_cap``
    default); the pinned list is bounded by ``settings.pinned_load_cap`` so a
    large pinned set can never crowd guardrails out of a capped response.
    """

    context_id: str | None = Field(
        default=None, description="Context UUID whose guardrail set to load"
    )
    cap: int | None = Field(
        default=None,
        ge=1,
        le=1000,
        description="Optional override for the max tool-triggered memories returned (bounded)",
    )


class LoadGuardrailsResponse(BaseModel):
    """Response for the deterministic guardrail-set read (docs/mcp-tools.md § Tool guardrails).

    Two independently capped lanes: ``pinned`` (``delivery_mode='always'``,
    trusted tier, ``pinned_load_cap``) and ``tool_triggered``
    (``details.tool_trigger`` present, trusted tier, ``cap``). A memory that is
    both appears in both lists (clients dedupe by ``memory_id``). Each list is
    in the canonical order ``importance DESC, created_at ASC, id ASC``.

    ``total_available`` / ``truncated`` / ``cap`` keep the single top-level
    meaning (sum / either-lane / the tool-triggered cap); the per-lane fields
    say which protection is incomplete. ``format`` is the shared cache/payload
    format version (additive fields never bump it); ``version`` is the
    per-credential hash of the served entries, opaque to clients.
    """

    status: str = "success"
    format: int
    version: str
    pinned: list[GuardrailItem]
    tool_triggered: list[GuardrailItem]
    total_available: int
    truncated: bool
    cap: int
    pinned_cap: int
    pinned_total_available: int
    pinned_truncated: bool
    tool_triggered_total_available: int
    tool_triggered_truncated: bool
    # #2334: the index lane — every live trusted memory when the context holds
    # at most ``settings.session_index_max_memories``; ``index_total_available``
    # is its row count after the binding filter. Both ``None`` above the cap
    # (no count is run) and when the setting is 0. Not part of ``version``.
    index: list[GuardrailIndexItem] | None = None
    index_total_available: int | None = None
    index_truncated: bool = False


class RelatedTagItem(TZAwareBaseModel):
    """Related tag with count, sample summary, and last-used timestamp.

    Used by ``recall.related_tags`` (Issue #104 — populates ``sample_summary``)
    and ``list_tags`` (Issue #614 — populates ``last_used_at``). The shared
    schema means clients can unify their "tag info" type across both surfaces.
    Inherits ``TZAwareBaseModel`` so the optional ``last_used_at`` serializes
    with an explicit UTC ``Z`` suffix when populated.
    """

    tag: str
    count: int
    sample_summary: str | None = None
    last_used_at: datetime | None = None


class ExploreHint(BaseModel):
    """Hint suggesting a memory as a good seed for explore().

    Issue #216: Opt-in field to bridge recall → explore discovery.
    """

    memory_id: UUID
    reason: Literal["top_result", "high_centrality", "unexplored_neighbor"]


class RecallConfidence(BaseModel):
    """Issue #1047/#1052: a signal distinguishing "relevant results found" from
    "likely nothing relevant" (so an agent can stop probing / go external instead
    of trusting a weak hit), WITHOUT changing ranking.

    ``level`` is driven by **absolute semantic match strength**, made robust to
    embedding-model scale via ``prominence`` (#1052):

    - ``top_score`` — the RAW semantic cosine of the best hit (absolute match
      strength in [0, 1]). High ⇒ something closely matches the query.
    - ``prominence`` — ``(top_score - mean_background_cosine) /
      mean_background_cosine`` over the candidate pool. A *ratio*, so it is
      invariant to the overall cosine scale a given embedding model produces
      (text-embedding-3-small and qwen3-embedding sit at different absolute
      cosines, but a real match is proportionally far above its background in
      both). ``level`` thresholds on this; a near-duplicate ``top_score`` floors
      ``level`` to at least ``moderate``.

    How an agent should use it (it is a TRIAGE hint, not a correctness verdict):

    - ``none`` / ``low`` → likely nothing relevant; prefer an external source over
      forcing an answer out of these results. This is the high-value signal and is
      reliable without a reranker.
    - ``high`` / ``moderate`` → relevant memory is likely present; READ the returned
      summaries and judge from their content. ``level`` measures *topical match
      strength*, so a closely-related "near-miss" (an adjacent topic) can also read
      ``high`` — it does NOT guarantee the exact fact you asked for is stored. The
      returned content is the source of truth; ``level`` only says whether it is
      worth reading. Distinguishing near-miss from an exact match needs a
      cross-encoder (pass ``use_rerank=true``); plain bi-encoder cosine cannot.

    Why this supersedes the original #1047 z-score approach: that bucketed on
    ``relative_margin`` (background std-devs), but max-normalization in the hybrid
    merge erases absolute strength, and dividing by a flat off-topic tail's tiny
    std *inflated* the margin — so irrelevant queries scored ``high`` (benchmarked).
    ``relative_margin`` is retained for transparency but is NO LONGER the basis for
    ``level``; note it reads high even for off-topic queries.

    ``prominence`` / ``relative_margin`` are None for keyword-only searches (no
    semantic cosines) and single-candidate pools; there ``level`` falls back to the
    original z-score separation heuristic.
    """

    level: Literal["high", "moderate", "low", "none"]
    top_score: float | None = Field(
        None,
        description=(
            "Raw semantic cosine of the best hit (absolute match strength, 0-1). "
            "On keyword-only searches this is the normalized hybrid top instead."
        ),
    )
    prominence: float | None = Field(
        None,
        description=(
            "(top_score - mean_background_cosine) / mean_background_cosine — a "
            "model-scale-invariant match prominence and the primary basis for "
            "level. None when <2 candidates or keyword-only."
        ),
    )
    relative_margin: float | None = Field(
        None,
        description=(
            "Separation of the top hit from the candidate-pool background, in "
            "background std-devs. Informational only — it inflates on flat "
            "off-topic tails and is not used for level. None when <2 candidates."
        ),
    )
    result_count: int
    rationale: str


class RecallHybridWeights(BaseModel):
    """#3149: the weights and fusion a recall with per-request weights used."""

    semantic_weight: float
    bm25_weight: float
    fusion: Literal["weighted"] = "weighted"


class TopicBundleItem(BaseModel):
    """One memory of a topic bundle in a recall (#3245): ids and its current summary head."""

    memory_id: str = Field(description="The member memory's id")
    date: str = Field(description="Its day (YYYY-MM-DD): event day, observed day, else created")
    type: str = Field(description="Its memory type")
    summary: str = Field(description="The first 200 characters of its current summary")
    superseded_by: str | None = Field(
        default=None, description="The memory that supersedes it; absent when none"
    )
    on_page: bool | None = Field(
        default=None, description="True when it is also in results; absent otherwise"
    )

    # No return annotation on purpose: see MemoryResponse._omit_unset_date.
    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler):
        """Leave the two optional keys out when unset."""
        payload = handler(self)
        if isinstance(payload, dict):
            for key in ("superseded_by", "on_page"):
                if payload.get(key) is None:
                    payload.pop(key, None)
        return payload


class TopicBundle(BaseModel):
    """A topic bundle Sleep built (#3245, experimental): derived, not a memory.

    Rendered from the live member rows: items in date order with their memory
    ids and current summaries, at most 2,000 characters (the oldest items are
    dropped first, ``truncated``).
    """

    bundle_id: str = Field(description="The bundle's id")
    type: Literal["topic_bundle"] = Field(description="Always 'topic_bundle': not a memory")
    derived: bool = Field(description="Always true: built by Sleep from the listed memories")
    form: Literal["timeline", "qa"] = Field(description="The bundle form")
    built_at: str | None = Field(default=None, description="When Sleep last wrote it (UTC)")
    items: list[TopicBundleItem] = Field(description="The members, oldest first")
    total_items: int = Field(description="Members in the bundle, shown or not")
    truncated: bool | None = Field(
        default=None, description="True when the oldest items were left out; absent otherwise"
    )

    # No return annotation on purpose: see MemoryResponse._omit_unset_date.
    @model_serializer(mode="wrap")
    def _omit_unset(self, handler: SerializerFunctionWrapHandler):
        """Leave ``truncated`` out when unset."""
        payload = handler(self)
        if isinstance(payload, dict) and payload.get("truncated") is None:
            payload.pop("truncated", None)
        return payload


class RecallResponse(BaseModel):
    """Response schema for recall() API.

    Issue #104: Added related_tags to help LLMs understand tag context.
    Issue #216: Added explore_hints for graph discovery bridging.
    Issue #1047: Added confidence (relevance/staleness signal) — additive.
    """

    results: list[MemoryResponse]
    related_tags: list[RelatedTagItem] = []
    explore_hints: list[ExploreHint] | None = None
    # Issue #1503: near-duplicate tags that DO exist in this context, populated
    # only when a tag filter returned nothing — the signal that separates
    # "spelled differently" from "not stored". Absent otherwise.
    tag_suggestions: dict[str, list[str]] | None = Field(
        default=None,
        description=(
            "Tags present in this context that resemble the ones filtered on, "
            "keyed by the requested tag. Present only when a tag filter matched "
            "no memories. Advisory: the filter itself was not widened."
        ),
    )
    # Issue #1047: top-level relevance confidence. None on legacy/explore paths
    # that don't compute it; recall() always populates it (incl. "none" on empty).
    confidence: RecallConfidence | None = None
    # #1515: set only when the semantic arm was unavailable and a hybrid recall,
    # or a semantic lane the query router chose because the caller named no
    # search_mode (#2960), was served from BM25 alone. Absent on the happy path
    # (both recall routes use response_model_exclude_none=True), so this is
    # additive for existing clients. It matters because keyword-only hits
    # carry no raw cosine, which puts ``confidence`` on a different basis than
    # usual — a caller that thresholds on confidence needs to know that
    # happened.
    degraded: bool | None = Field(
        default=None,
        description=(
            "True when this result set was produced without the semantic search "
            "arm. Absent when the search ran normally."
        ),
    )
    degraded_reason: str | None = Field(
        default=None,
        description=(
            "Why the search degraded: 'embedding_unavailable' (the embedding "
            "provider failed or the self-hosted inference server could not be "
            "reached) or 'vector_search_unavailable' (the vector store failed). "
            "Absent when the search ran normally."
        ),
    )
    # #1306: internal hand-off from MemoryService to the authorized bootstrap
    # composer.  ``exclude=True`` is a defense-in-depth boundary: the ordinary
    # /memory/recall and share-key surfaces never serialize candidate identities
    # outside their returned top-k.  Bootstrap copies only the documented,
    # identity-only evaluation metadata when that mode was explicitly requested.
    selection_evidence: dict[str, Any] | None = Field(default=None, exclude=True)
    # #2754: one line pointing at the MCP ``list`` tool for a tag the candidate
    # pool holds more of than the page shows. Set only for the MCP recall tool
    # (the one caller passing ``list_hint`` to ``MemoryService.recall``), which
    # copies it into its hand-built envelope; ``exclude=True`` keeps it out of
    # every REST body and of the OpenAPI schema, since REST has no ``list``.
    hint: str | None = Field(
        default=None,
        exclude=True,
        description="MCP recall tool only: the optional pointer at list().",
    )
    # #3004: "date" when the rows were returned oldest first; absent otherwise
    # (``_omit_unset_order`` below; both recall routes also use exclude_none).
    order: Literal["date"] | None = Field(
        default=None,
        description="'date' when the results are oldest first (order='date'); absent otherwise.",
    )
    # #3014: the user facts lane's rows. Present (possibly empty) when the
    # lane ran, absent otherwise (both recall routes use exclude_none).
    user_facts: list[MemoryResponse] | None = Field(
        default=None,
        description=(
            "Up to the context's row cap (two by default) of memories about the user that "
            "are not in results, with dates "
            "(and content when full is 1 or more), from the context's user facts lane: "
            "'fact' memories and, where the deployment enables the user-fact mark, the "
            "caller's own memories the server judged to be about the user, whatever their "
            "type. Present (possibly empty) when the lane ran; absent when it is off or "
            "skipped."
        ),
    )

    # #3245: one topic bundle Sleep built (experimental, off by default);
    # absent unless the context turns bundles on and a page row is a member.
    topic_bundles: list[TopicBundle] | None = Field(
        default=None,
        description=(
            "At most one topic bundle (experimental, off by default): memories Sleep "
            "grouped with a memory in results, as derived references with their current "
            "summaries in date order, at most 2,000 characters. Absent when none."
        ),
    )

    # #3149: present only when the request carried semantic_weight /
    # bm25_weight; a recall without them answers as before.
    hybrid_weights: RecallHybridWeights | None = Field(
        default=None,
        description=(
            "The request's semantic_weight / bm25_weight and the fusion used with "
            "them (always weighted). Present only when the request carried weights."
        ),
    )

    # No return annotation on purpose: see MemoryResponse._omit_unset_date.
    @model_serializer(mode="wrap")
    def _omit_unset_order(self, handler: SerializerFunctionWrapHandler):
        """#3004 / #3149: leave ``order`` / ``hybrid_weights`` out when unset."""
        payload = handler(self)
        if isinstance(payload, dict) and self.order is None:
            payload.pop("order", None)
        # #3149: likewise ``hybrid_weights``, so a recall without weights
        # serializes exactly as before.
        if isinstance(payload, dict) and self.hybrid_weights is None:
            payload.pop("hybrid_weights", None)
        # #3245: likewise ``topic_bundles``.
        if isinstance(payload, dict) and self.topic_bundles is None:
            payload.pop("topic_bundles", None)
        return payload


class ReferenceRequest(BaseModel):
    """Request schema for reference() API."""

    memory_id: UUID
    # #2043: read an earlier version, rebuilt from the revision log. Omitted
    # (or the current version): the memory as it is.
    version: int | None = Field(default=None, ge=1)
    # #2518: false reads without recording access stats (access_count, the
    # #1046 adoption signal reference_count, last_used_at) — a client's own
    # re-read, not an adoption. The access check and audit run either way.
    record_access: bool = True


class LinkedMemoryRef(TZAwareBaseModel):
    """A single declared_link reference surfaced in ReferenceResponse.

    Issue #440: outgoing_links / incoming_links items. Edge invariant
    (`_validate_edge_context_invariant`) guarantees both endpoints share
    the same (workspace_id, context_id) as the source memory, so a
    workspace-scoped permission check on the source covers these too.
    The bulk re-scope in MemoryService.reference() is defense-in-depth
    against soft-deleted or invariant-violating rows.
    """

    memory_id: UUID
    summary: str
    type: str | None = None
    importance: float
    weight: float
    created_at: datetime


class ReferenceResponse(TZAwareBaseModel):
    """Response schema for reference() API (full details)."""

    memory_id: UUID
    summary: str
    context_summary: str | None
    content: str
    details: dict | None
    type: str
    # Issue #434: scope and updated_at let the dialog render correctly when
    # the caller has only a memory_id (deep-link path), without round-tripping
    # through `GET /memory/list` to discover them.
    scope: Literal["working", "persistent"]
    importance: float
    tags: list[str]
    context: dict | None
    created_at: datetime
    updated_at: datetime
    # #2330: when the fact held (details.observed_at: a date or a UTC
    # datetime); None when the details carry none. A historical version shows
    # its own value.
    observed_at: str | None = None
    # The event's own days at that version (details.event_start / event_end);
    # the MCP reference carries them with event_weekday, REST stays as it was.
    event_start: str | None = Field(default=None, exclude=True)
    event_end: str | None = Field(default=None, exclude=True)
    # #3033: why the current version is not searchable yet, from the row's
    # embedding state (None once it is indexed, and on a historical read):
    # 'indexing' (waiting or in progress), 'retrying' (failed, the sweep
    # retries it), 'failed' (nothing retries it on its own). The MCP reference
    # carries it as ``search_index``; REST stays as it was.
    index_state: Literal["indexing", "retrying", "failed"] | None = Field(
        default=None, exclude=True
    )
    # #2043: the version read here — the expected_version of an edit based on it.
    version: int
    # #2043: true when ``version`` is an earlier version (reference with
    # ``version``): the versioned fields are rebuilt from the revision log,
    # current_version is the live one, and the links / supersede_candidate
    # (which describe the memory now) are left empty. unavailable_fields
    # names fields whose value at that version account erasure removed.
    historical: bool = False
    current_version: int | None = None
    unavailable_fields: list[str] | None = None
    # #2389: field -> how many of its top-level keys account erasure removed
    # from the value at that version (the value shows the rest; ``{}`` when it
    # took them all). Only ``details``; None when nothing is missing.
    partially_unavailable_fields: dict[str, int] | None = None
    client: str
    # Optional origin metadata (Issue #215). Surfaced so the detail UI can
    # show where a memory came from (vault://, file://, https://, etc.).
    # Use the same Literal as MemoryResponse / RememberRequest so the OpenAPI
    # contract stays consistent and unexpected values can't leak to the UI.
    source_uri: str | None = None
    # Issue #887: response models must allow 'connector' (the server-stamped
    # value on connector-ingested memories); recall/reference of a connector
    # memory would otherwise raise a Pydantic ValidationError. The *request*
    # schema (RememberRequest) intentionally omits it — the forge guard.
    source_type: Literal["file", "url", "vault", "api", "manual", "connector"] | None = None
    # #3346: the client registration that created the memory, as an opaque
    # reference; the last writer can be another one.
    source_ref: str = Field(
        default="unknown",
        description="Opaque reference of the client that created the memory (`msrc_…`), or "
        "`unknown`. Edits do not change it.",
    )
    # Issue #440: declared_link references for the dialog "References" section.
    # Naming: outgoing_has_more / incoming_has_more matches MemoryListResponse.has_more
    # (codebase precedent for capped collections); the issue body's `*_truncated`
    # suggestion is intentionally overridden for consistency.
    outgoing_links: list[LinkedMemoryRef] = Field(default_factory=list)
    outgoing_has_more: bool = False
    incoming_links: list[LinkedMemoryRef] = Field(default_factory=list)
    incoming_has_more: bool = False
    # #1403: liveness-guarded supersede suggestion (from the server-only
    # supersede_candidate column, never the client-writable details blob).
    supersede_candidate: SupersedeCandidate | None = None


class MemoryRevisionItem(TZAwareBaseModel):
    """One event of a memory's revision log (#2043).

    No member identity: ``by_you`` says whether the caller (or an account
    linked to them) wrote it; ``agent_id`` / ``session_id`` show only on the
    caller's own events.
    """

    version: int
    kind: Literal["created", "updated", "forgotten", "restored"]
    at: datetime
    # The fields an ``updated`` event changed; empty for the other kinds, and
    # on an ``updated`` event whose before/after version the caller may not
    # read (``reference`` answers not-found for it, #2169).
    changed_fields: list[str]
    # #3245: ``sleep`` when Sleep's lane picker retyped the row or put its
    # old type back.
    writer: Literal["api", "rollback", "erasure", "sleep"]
    by_you: bool
    agent_id: str | None = None
    session_id: str | None = None
    # The keyset position of this event (its revision id) — the next_cursor
    # of a page cut right after it. Not serialized.
    _cursor: str = PrivateAttr(default="")


class MemoryRevisionsResponse(TZAwareBaseModel):
    """A page of a memory's revision log, newest first (#2043)."""

    memory_id: UUID
    current_version: int
    revisions: list[MemoryRevisionItem]
    has_more: bool
    next_cursor: str | None = None


class ExportedSearchConfig(BaseModel):
    """Per-context search configuration in a portability export (Issue #950).

    #1207: reinforce settings are exported so an explicit opt-out survives the
    portability boundary — without them, re-creating an exported context would
    silently pick up the new default-on. Defaults mirror the current ORM
    defaults so pre-#1207 export documents (which lack these keys) still parse.
    """

    semantic_weight: float
    bm25_weight: float
    fetch_factor: int
    use_rerank: bool
    reranker_provider: str | None
    reranker_model: str | None
    embedding_model: str
    embedding_dimensions: int
    reinforce_enabled: bool = True
    reinforce_max_boost: float = 0.15
    reinforce_require_host_arbitration: bool = False
    # #1212: default keeps pre-routing exports parseable.
    routing_mode: str = "off"
    # #2980: default keeps older exports parseable.
    fusion: str = "auto"
    # #2015: default keeps older exports parseable.
    content_chunks_enabled: bool = False
    # #3014: default keeps older exports parseable.
    user_facts_lane: bool = False
    # #3095: default keeps older exports parseable.
    user_fact_mark: str = "auto"
    # #3245: optional, so older exports parse (null: the lane as released).
    user_facts_lane_rows: int | None = Field(
        default=None, ge=USER_FACTS_LANE_ROWS_MIN, le=USER_FACTS_LANE_ROWS_MAX
    )
    user_facts_lane_chars: int | None = Field(
        default=None, ge=USER_FACTS_LANE_CHARS_MIN, le=USER_FACTS_LANE_CHARS_MAX
    )


class ExportedMemory(TZAwareBaseModel):
    """A single memory in a portability export (Issue #950).

    Excludes regenerable fields (vector / embedding status), DB-computed
    columns, internal owner/workspace identifiers, and soft-delete state —
    only the user-meaningful, portable fields are emitted. ``details`` is
    included verbatim; note it may carry references (e.g. external blob
    pointers) that will not resolve outside this deployment.
    """

    id: UUID
    summary: str
    context_summary: str | None
    content: str
    details: dict | None
    type: str
    importance: float
    confidence: float
    tags: list[str]
    context: dict | None
    scope: str
    delivery_mode: str
    created_at: datetime
    updated_at: datetime | None
    source_uri: str | None = None
    source_type: str | None = None


class ExportedContextMeta(TZAwareBaseModel):
    """Context metadata block in a portability export (Issue #950)."""

    id: UUID
    name: str
    display_name: str | None
    description: str | None
    summary: str | None
    usage_guide: str | None
    is_private: bool
    is_public: bool
    created_at: datetime
    updated_at: datetime | None


class ContextExportResponse(TZAwareBaseModel):
    """GDPR Art.20-supporting context portability export (Issue #950).

    A point-in-time JSON snapshot of a context the caller can read: its
    metadata, search configuration, and every memory visible to the caller
    (private context -> creator-only; shared -> all members) — the same
    visibility model as ``GET /memory/list``. Vectors, neural edges, and
    sessions are intentionally omitted: they are regenerated / re-learned on
    re-import. This is a context-scoped *portability* export (anti-lock-in),
    not a per-user Art.20 subject-access request — a created_by-filtered,
    cross-context personal-data export is a separate follow-up.
    """

    format_version: str = "1.0"
    exported_at: datetime
    context: ExportedContextMeta
    search_config: ExportedSearchConfig | None
    memory_count: int
    memories: list[ExportedMemory]


class ForgetRequest(BaseModel):
    """Request schema for forget() API."""

    memory_id: UUID | None = Field(default=None, description="削除するメモリID")
    # #1212: bounded to match RecallRequest.query — forget-by-query builds an
    # internal RecallRequest, so an unbounded query here would surface as an
    # unhandled 500 deep inside the service instead of a 422 at the schema.
    query: str | None = Field(default=None, max_length=8000, description="削除する検索クエリ")
    k: int = Field(default=10, ge=1, le=100, description="削除する結果数（query指定時）")


class ForgetResponse(BaseModel):
    """Response schema for forget() API."""

    status: str = "success"
    deleted_count: int
    memory_ids: list[UUID]


class RestoreMemoryResponse(BaseModel):
    """Response of ``restore_memory`` / ``POST /memory/{id}/restore`` (#3216).

    ``restored`` is false when the memory was not deleted (nothing changed).
    ``edges_restored`` is always false: the graph edges the delete removed
    stay removed, ``note`` says what that means for supersedes links.
    """

    status: str = "success"
    restored: bool
    memory_id: UUID
    context_id: UUID | None
    version: int
    embedding_status: str
    edges_restored: bool = False
    note: str


def encode_forget_bulk_cursor(created_at: datetime, memory_id: UUID) -> str:
    """Opaque resume point for ``forget-bulk`` (#1941): the last deleted row."""
    import base64

    raw = f"{created_at.isoformat()}|{memory_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_forget_bulk_cursor(cursor: str) -> tuple[datetime, UUID]:
    """Inverse of :func:`encode_forget_bulk_cursor`; ``ValueError`` when malformed."""
    import base64
    import binascii

    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        stamp, memory_id = base64.urlsafe_b64decode(padded).decode().split("|", 1)
        created_at = datetime.fromisoformat(stamp)
        return created_at.replace(tzinfo=None), UUID(memory_id)
    except (ValueError, binascii.Error, UnicodeDecodeError) as exc:
        raise ValueError("invalid cursor") from exc


class ForgetBulkRequest(BaseModel):
    """Request schema for ``POST /memory/forget-bulk`` (#1941).

    Deletes every live memory in ONE context matching ALL the given filters.
    At least one filter, or an explicit ``all: true``, is required so an empty
    body can never wipe a context. ``dry_run`` defaults to true: the caller
    sees the count before anything is deleted.
    """

    context_id: UUID = Field(..., description="The context to delete from")
    created_before: datetime | None = Field(
        None, description="Only memories created before this instant (exclusive)"
    )
    created_after: datetime | None = Field(
        None, description="Only memories created at or after this instant (inclusive)"
    )
    type: str | None = Field(None, max_length=50, description="Only memories of this type")
    tags: list[str] | None = Field(None, description="Only memories carrying ANY of these tags")
    all: bool = Field(False, description="Match every memory in the context (no filter)")
    dry_run: bool = Field(True, description="Count the matches without deleting")
    cursor: str | None = Field(
        None,
        max_length=200,
        description=(
            "Resume point: the previous response's next_cursor, so rows this caller "
            "may not delete are not rescanned. Ignored on a dry run."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def _no_tag_groups(cls, data: Any) -> Any:
        """Other unknown keys are ignored; this one would leave the delete too wide."""
        if isinstance(data, dict) and TAG_GROUPS_KEY in data:
            raise ValueError("forget-bulk does not take tag_groups; nothing was deleted")
        return data

    @field_validator("cursor")
    @classmethod
    def _valid_cursor(cls, v: str | None) -> str | None:
        if v is not None:
            decode_forget_bulk_cursor(v)
        return v

    @field_validator("tags")
    @classmethod
    def _cap_tags(cls, v: list[str] | None) -> list[str] | None:
        """The remember / update_memory caps (#1743): no tag a write could store."""
        return _check_memory_tags(v)

    @field_validator("created_before", "created_after")
    @classmethod
    def _naive_utc(cls, value: datetime | None) -> datetime | None:
        """``memories.created_at`` is naive UTC; normalise an aware bound to it."""
        if value is None or value.tzinfo is None:
            return value
        return value.astimezone(UTC).replace(tzinfo=None)

    @model_validator(mode="after")
    def _require_a_filter(self) -> "ForgetBulkRequest":
        has_filter = any(
            v is not None and v != []
            for v in (self.created_before, self.created_after, self.type, self.tags)
        )
        if not has_filter and not self.all:
            raise ValueError(
                "Give at least one filter (created_before, created_after, type, tags) "
                "or all=true to match every memory in the context."
            )
        if (
            self.created_before is not None
            and self.created_after is not None
            and self.created_after >= self.created_before
        ):
            raise ValueError("created_after must be earlier than created_before")
        return self


class ForgetBulkResponse(BaseModel):
    """Response schema for ``POST /memory/forget-bulk`` (#1941).

    ``matched`` (the full count) on a dry run; ``deleted``, ``remaining`` and
    ``next_cursor`` otherwise — one request deletes at most 2,000 memories;
    ``remaining: true`` means matching memories are left: repeat the request
    with ``cursor: next_cursor``.
    """

    status: str = "success"
    dry_run: bool
    matched: int | None = None
    deleted: int | None = None
    remaining: bool | None = None
    next_cursor: str | None = None


def _reject_bool_version(v: Any) -> Any:
    """#2043: ``true`` is not version 1 (pydantic's lax int would take it)."""
    if isinstance(v, bool):
        raise ValueError("expected_version must be an integer")
    return v


# #2043: a memory version argument (>= 1). Lax like every other integer
# argument (an MCP client's "3" is 3), but a boolean is refused.
VersionNumber = Annotated[int, Field(ge=1), BeforeValidator(_reject_bool_version)]


# The request fields that edit the memory itself (``_update_apply_fields`` writes
# them onto the row; add_tags / remove_tags / details_patch through tags and
# details). A dismissal-only update (#1504) keeps the timestamp when none is
# set, and an acceptance (#2308) refuses to share a call with any of them;
# adding a field to that method means adding it here.
UPDATE_MEMORY_EDIT_FIELDS: tuple[str, ...] = (
    "summary",
    "context_summary",
    "content",
    "details",
    "details_patch",
    "type",
    "importance",
    "tags",
    "add_tags",
    "remove_tags",
    "context",
    "delivery_mode",
    "observed_at",
)

# #2585: the in-place partial edits of the stored tags / details.
PARTIAL_EDIT_FIELDS: tuple[str, ...] = ("add_tags", "remove_tags", "details_patch")

# #2600: the PatchMemoryRequest fields that write nothing onto the memory's
# own fields: a precondition and the supersede actions. Every other field the
# body carries is an edit (``PatchMemoryRequest.edit_fields``).
PATCH_MEMORY_NON_EDIT_FIELDS: frozenset[str] = frozenset(
    {"expected_version", "accept_supersede_candidate", "dismiss_supersede_candidate"}
)


def _reject_partial_edit_conflicts(
    has_tags: bool, has_tag_edits: bool, has_details: bool, has_details_patch: bool
) -> None:
    """#2585: a call replaces a field or edits it, not both."""
    if has_tags and has_tag_edits:
        raise ValueError(
            "tags replaces the stored list and add_tags / remove_tags edit it; "
            "give one or the other."
        )
    if has_details and has_details_patch:
        raise ValueError(
            "details replaces the stored details and details_patch merges into them; "
            "give one or the other."
        )


class UpdateMemoryRequest(BaseModel):
    """Request schema for update_memory() API.

    Two modes:
    - In-place update: provide memory_id (preserves ID, graph edges, created_at)
    - Upsert by external_id: provide external_id (forget + remember internally)
    """

    # Identifier (exactly one required)
    memory_id: UUID | None = Field(None, description="Memory UUID for in-place update")
    external_id: str | None = Field(
        None, max_length=255, description="External resource ID for upsert lookup"
    )

    # Updatable fields (all optional for in-place, summary/content/type required for upsert)
    summary: str | None = Field(
        None,
        min_length=SUMMARY_MIN_LENGTH,
        max_length=SUMMARY_MAX_LENGTH,
        description="Updated summary",
    )
    context_summary: str | None = Field(
        None, max_length=2000, description="Updated context summary"
    )
    content: str | None = Field(None, min_length=1, description="Updated content")
    details: dict | None = Field(None, description="Updated details (JSONB)")
    type: str | None = Field(None, min_length=1, max_length=50, description="Updated type")
    importance: float | None = Field(None, ge=0.0, le=1.0, description="Updated importance")
    tags: list[str] | None = Field(None, description="Updated tags")
    # #2585: edit the stored tags / details instead of replacing them, so a
    # status flip is one call that touches nothing else. Resolved against the
    # locked row (``MemoryService._resolve_partial_edits``): removals first,
    # then each new tag appended once; a null details_patch value deletes the
    # key. The tag count cap applies to the resulting list and the length cap
    # to add_tags; the details go through the wholesale path's validators.
    add_tags: list[str] | None = Field(None, description="Tags to add to the stored list")
    remove_tags: list[str] | None = Field(
        None, description="Tags to remove from the stored list (absent ones are ignored)"
    )
    details_patch: dict | None = Field(
        None, description="Shallow merge into the stored details; a null value deletes the key"
    )
    context: dict | None = Field(None, description="Updated context metadata")
    # #2330 D7: sugar for details.observed_at. Without ``details`` it edits
    # only the event time of the stored details (a details edit: versioned).
    # None = unchanged; clear it by resending details without the key.
    observed_at: str | None = Field(
        None, max_length=40, description="Updated event time (ISO 8601 date or datetime)"
    )

    @field_validator("tags", "add_tags")
    @classmethod
    def _cap_tags(cls, v: list[str] | None) -> list[str] | None:
        """#1743: at most MEMORY_TAGS_MAX_COUNT tags of MEMORY_TAG_MAX_CHARS each.

        add_tags takes the caps too (#2585); the count cap is checked again
        on the list it produces once it is resolved against the stored one.
        """
        return _check_memory_tags(v)

    # Issue #886: change delivery_mode in place. Setting 'always' pins the
    # memory to persistent (like remember's pin-on-write); setting 'on_recall'
    # unpins it (the memory stays persistent — delivery_mode controls loading,
    # not lifecycle). None leaves it unchanged.
    delivery_mode: Literal["always", "on_recall", "on_trigger"] | None = Field(
        None, description="Updated delivery mode (always pins to persistent; on_recall unpins)"
    )
    # Issue #1504: the rejection half of the supersede-suggestion lifecycle.
    # Acceptance clears the stored suggestion at edge-creation time; without
    # this, judging a suggestion WRONG left it resurfacing on every recall and
    # reference forever, with a wrong accept or a deletion as the only escapes.
    dismiss_supersede_candidate: bool = Field(
        default=False,
        description=(
            "Reject the currently-suggested supersede candidate for this memory. "
            "The pair is tombstoned so it stops surfacing; neither memory is "
            "deleted, and detection resumes if the similarity later changes "
            "materially. In-place mode only."
        ),
    )
    # #2308: the acceptance half for a client that does not list create_edge
    # (a ?tools= allowlist; core lists it since #2353). A graph action only: the supersedes edge is
    # written and the suggestion cleared through create_edge's own path.
    accept_supersede_candidate: bool = Field(
        default=False,
        description=(
            "Accept the currently-suggested supersede candidate for this memory: "
            "a declared supersedes edge from this memory to the candidate, which "
            "leaves default recall. In-place mode only, with no field edits."
        ),
    )
    # #2043: optimistic concurrency. The edit applies only while the memory is
    # still at this version; otherwise nothing is written and the caller gets
    # version_conflict with the current version. None = last writer wins.
    expected_version: VersionNumber | None = Field(
        None,
        description=(
            "Apply the edit only if the memory is still at this version "
            "(version_conflict otherwise, nothing written). In-place mode only."
        ),
    )

    @model_validator(mode="after")
    def validate_identifier_and_required_fields(self) -> "UpdateMemoryRequest":
        has_memory_id = self.memory_id is not None
        has_external_id = self.external_id is not None

        if not has_memory_id and not has_external_id:
            raise ValueError("Either memory_id or external_id must be provided")
        if has_memory_id and has_external_id:
            raise ValueError("Provide either memory_id or external_id, not both")

        # #1504: the upsert path replaces the memory (new id, fresh detection),
        # so there is no stored suggestion for it to dismiss. Reject rather than
        # silently ignore — a caller passing this on the wrong mode has a
        # mistaken model of what the flag does.
        if has_external_id and self.dismiss_supersede_candidate:
            raise ValueError(
                "dismiss_supersede_candidate requires memory_id (in-place mode); "
                "an external_id upsert replaces the memory and its suggestion."
            )
        # #2308: same reason as the dismissal — an upsert has no suggestion.
        if has_external_id and self.accept_supersede_candidate:
            raise ValueError(
                "accept_supersede_candidate requires memory_id (in-place mode); "
                "an external_id upsert replaces the memory and its suggestion."
            )
        if self.accept_supersede_candidate and self.dismiss_supersede_candidate:
            raise ValueError(
                "accept_supersede_candidate and dismiss_supersede_candidate cannot "
                "both be true: accept the suggestion or reject it."
            )
        # #2308: accepting is a graph action. An edit in the same call would
        # re-embed and version the memory it marks as superseding (and could
        # move the very similarity the suggestion rests on), so it goes in a
        # separate call.
        if self.accept_supersede_candidate:
            edits = [name for name in UPDATE_MEMORY_EDIT_FIELDS if getattr(self, name) is not None]
            if edits:
                raise ValueError(
                    "accept_supersede_candidate cannot be combined with field edits "
                    f"({', '.join(edits)}); send the edit in a separate update_memory call."
                )
        # #2043: the upsert replaces the row under a new memory_id (forget +
        # remember), so there is no version to compare — refuse rather than
        # silently write without the check the caller asked for.
        if has_external_id and self.expected_version is not None:
            raise ValueError(
                "expected_version requires memory_id (in-place mode); an external_id "
                "upsert replaces the memory under a new id."
            )
        # #2585: the upsert writes a new row from the request alone, so there
        # is no stored list or details to edit.
        if has_external_id and any(getattr(self, name) is not None for name in PARTIAL_EDIT_FIELDS):
            raise ValueError(
                "add_tags, remove_tags and details_patch require memory_id (in-place "
                "mode); use tags / details with external_id."
            )
        _reject_partial_edit_conflicts(
            has_tags=self.tags is not None,
            has_tag_edits=self.add_tags is not None or self.remove_tags is not None,
            has_details=self.details is not None,
            has_details_patch=self.details_patch is not None,
        )

        # For upsert-by-external_id mode, enforce required fields
        if has_external_id:
            missing = [
                name
                for name, value in (
                    ("summary", self.summary),
                    ("content", self.content),
                    ("type", self.type),
                )
                if not value or (isinstance(value, str) and not value.strip())
            ]
            if missing:
                raise ValueError(
                    "summary, content, and type are required and must be non-empty "
                    "when using external_id for upsert"
                )

        return self


class UpdateMemoryResponse(BaseModel):
    """Response schema for update_memory() API."""

    status: str = "success"
    memory_id: UUID
    operation: str  # "updated" | "created" | "replaced"
    re_embedded: bool
    scope: str
    # #2043: the version after this call (1 for an upsert's new row; unchanged
    # when the call changed no versioned field).
    version: int
    # Issue #1505: same durability transparency as RememberResponse — an upsert
    # that lands as "created" starts a fresh working-scope lifecycle.
    persistence: PersistenceInfo | None = None
    # Issue #1504: the candidate this call rejected, echoed back so the caller
    # can confirm WHICH pairing was tombstoned. None when nothing was dismissed
    # (including a dismissal that found no live suggestion — see the service).
    supersede_candidate_dismissed: UUID | None = None
    # Issue #2308: the memory an accepted suggestion named, now the target of
    # this memory's supersedes edge. None when the call accepted nothing.
    superseded_memory_id: UUID | None = None
    # Issue #1502: an edit can degrade recall-ability just as a fresh write can,
    # so the same advisory hints apply here.
    lint: list[WriteLintHint] = Field(default_factory=list)
    # #2689: the memory's stored details.observed_at after the call (None when
    # unset), as on RememberResponse.
    observed_at: str | None = Field(default=None, exclude=True)
    # The event dates after the call, as on RememberResponse.
    event_start: str | None = Field(default=None, exclude=True)
    event_end: str | None = Field(default=None, exclude=True)
    event_phrase: str | None = Field(default=None, exclude=True)
    # #3237: the edited memory's own context (in-place form only; None for an
    # upsert, which writes into the call's context).
    context_id: UUID | None = Field(default=None, exclude=True)


class PatchMemoryRequest(BaseModel):
    """Request schema for ``PATCH /api/v1/memory/{memory_id}`` (Issue #439).

    UUID-addressed partial update. ``memory_id`` is the URL path param, not a
    body field — there is intentionally no ``external_id`` upsert mode here
    (use the existing ``update_memory`` MCP tool for that).

    All fields are optional. Only fields explicitly provided are updated;
    omitted fields preserve their current value. ``tags`` follows replace-all
    semantics (an empty list clears tags; a non-empty list replaces the
    whole list); ``add_tags`` / ``remove_tags`` and ``details_patch`` edit the
    stored list and details instead (#2585, see ``UpdateMemoryRequest``).
    ``scope`` and ``context_id`` are intentionally excluded — they have
    orthogonal lifecycles handled by separate operations.
    ``accept_supersede_candidate`` / ``dismiss_supersede_candidate`` (#2600)
    are update_memory's flags with its rules: the web dialog's accept runs
    the same path, so the edge is kept under the carrier's author.
    """

    summary: str | None = Field(None, min_length=SUMMARY_MIN_LENGTH, max_length=SUMMARY_MAX_LENGTH)
    content: str | None = Field(None, min_length=1)
    type: str | None = Field(None, min_length=1, max_length=50)
    importance: float | None = Field(None, ge=0.0, le=1.0)
    # `max_length=100` caps the tag array length; per-tag string length is
    # capped via `_validate_tag_strings` below. Tags-only patches skip the
    # MAX_CONTENT_SIZE guard (simplify deferred it to summary/content/details
    # paths only), so without these caps an authenticated workspace member
    # could either send 1M tags OR 100 tags of 1MB each to bloat the row's
    # PG ARRAY column. Both surfaces are now closed.
    tags: list[str] | None = Field(None, max_length=PATCH_TAGS_MAX_COUNT)
    # #2585: add_tags takes both caps; the list add_tags / remove_tags produce
    # takes the count cap once it is resolved (``check_tag_count``).
    add_tags: list[str] | None = Field(
        None,
        max_length=PATCH_TAGS_MAX_COUNT,
        description=(
            "Tags to append to the stored list (each once, in order; not with tags). "
            "Applied after remove_tags."
        ),
    )
    remove_tags: list[str] | None = Field(
        None,
        description=(
            "Tags to remove from the stored list; one that is not there is ignored (not with tags)."
        ),
    )
    details: dict | None = None
    details_patch: dict | None = Field(
        None,
        description=(
            "Shallow merge into the stored details (a NULL column merges into {}); a "
            "null value deletes the key (not with details)."
        ),
    )
    # #2330 D7: sugar for details.observed_at (see UpdateMemoryRequest).
    # None = unchanged.
    observed_at: str | None = Field(None, max_length=40)
    # #2043: apply the patch only while the memory is at this version (409
    # version_conflict otherwise, nothing written). Omitted = last writer wins.
    expected_version: VersionNumber | None = None
    # #2600: update_memory's supersede flags (#1504 / #2308), so the web
    # dialog's accept writes the edge where the MCP accept does: under the
    # carrier's author, the account detection looks the pair's edge up under.
    # Strict booleans: the accept writes a shadowing edge, so a string or a
    # number is refused rather than coerced (the MCP tool's accept rule).
    dismiss_supersede_candidate: StrictBool = Field(
        default=False,
        description=(
            "Reject the memory's current supersede_candidate (the pair is tombstoned; "
            "neither memory is deleted). May share the patch with field edits."
        ),
    )
    accept_supersede_candidate: StrictBool = Field(
        default=False,
        description=(
            "Accept the memory's current supersede_candidate: a declared supersedes "
            "edge from this memory to the candidate. No field edits in the same patch."
        ),
    )

    @field_validator("tags", "add_tags")
    @classmethod
    def _validate_tag_strings(cls, v: list[str] | None) -> list[str] | None:
        """Cap per-tag string length at 64 chars (Copilot loop 3 finding)."""
        if v is None:
            return v
        return _check_patch_tag_chars(v)

    def edit_fields(self) -> set[str]:
        """The fields this patch writes onto the memory (presence, not value).

        ``expected_version`` is a precondition and the two supersede flags a
        graph / suggestion action, not field edits; ``observed_at: null``
        means "unchanged". The empty-patch rule, the accept's no-edit rule
        (#2600) and the service's dismissal-only check read this one set.
        """
        fields = self.model_fields_set - PATCH_MEMORY_NON_EDIT_FIELDS
        if self.observed_at is None:
            fields = fields - {"observed_at"}
        return fields

    @model_validator(mode="after")
    def _at_least_one_field(self) -> "PatchMemoryRequest":
        # `model_fields_set` is a name-only set; cheap. The previous
        # `model_dump(exclude_unset=True)` form deep-serialized the full
        # request (including `details` JSON) just to check emptiness — the
        # service layer already prefers `model_fields_set` for the same
        # reason, so the validator is now consistent with it.
        fields = self.edit_fields()
        # #2600: a supersede flag set to true is a complete patch on its own
        # (a false one does nothing, so it is not).
        if not fields and not (self.accept_supersede_candidate or self.dismiss_supersede_candidate):
            raise ValueError("PATCH request must include at least one field to update")
        # #2600: update_memory's rules (UpdateMemoryRequest), on presence.
        if self.accept_supersede_candidate and self.dismiss_supersede_candidate:
            raise ValueError(
                "accept_supersede_candidate and dismiss_supersede_candidate cannot "
                "both be true: accept the suggestion or reject it."
            )
        if self.accept_supersede_candidate and fields:
            raise ValueError(
                "accept_supersede_candidate cannot be combined with field edits "
                f"({', '.join(sorted(fields))}); send the edit in a separate PATCH."
            )
        # Reject explicit `null` for fields that either map to NOT NULL DB
        # columns (`summary`/`content`/`type`/`importance`) — would 500 with a
        # PG integrity error — or would otherwise duplicate semantics with
        # field omission (`tags`: omit = preserve, `[]` = clear, `null` is
        # ambiguous). `details: null` is the only legitimate explicit-null
        # value (clears the JSONB column).
        non_nullable = ("summary", "content", "type", "importance", "tags", *PARTIAL_EDIT_FIELDS)
        invalid_null = [
            f for f in non_nullable if f in self.model_fields_set and getattr(self, f) is None
        ]
        if invalid_null:
            raise ValueError(
                "PATCH request fields must not be null when provided: " + ", ".join(invalid_null)
            )
        # #2585: presence, not value — `{"details": null}` replaces too.
        _reject_partial_edit_conflicts(
            has_tags="tags" in self.model_fields_set,
            has_tag_edits=bool({"add_tags", "remove_tags"} & self.model_fields_set),
            has_details="details" in self.model_fields_set,
            has_details_patch="details_patch" in self.model_fields_set,
        )
        return self


class ExploreRequest(BaseModel):
    """Request schema for explore() API.

    Example:
        {
            "memory_id": "uuid",
            "depth": 2,
            "relation_types": ["neural_association"],
            "min_weight": 0.05
        }
    """

    memory_id: UUID = Field(..., description="起点メモリID")
    depth: int = Field(2, ge=1, le=5, description="最大ホップ数")
    relation_types: list[str] | None = Field(None, description="フィルタするリレーションタイプ")
    min_weight: float = Field(0.05, ge=0.0, le=3.0, description="最小重み閾値（典型値: 0.02-0.05）")


class RelatedMemoryResponse(BaseModel):
    """Response schema for related memory in explore() API."""

    memory_id: UUID
    summary: str
    context_summary: str | None
    type: str
    activation: float = Field(..., description="活性化強度 (0.0-1.0)")
    hop: int = Field(..., description="起点からのホップ数")
    weight: float = Field(..., description="エッジ重み")
    path: list[UUID] = Field(..., description="起点からのパス")


class ExploreResponse(BaseModel):
    """Response schema for explore() API.

    Returns:
        seed_memory: 起点メモリ
        related_memories: 関連メモリーリスト
        metadata: 探索メタデータ
    """

    seed_memory: MemoryResponse
    related_memories: list[RelatedMemoryResponse]
    metadata: dict = Field(
        default_factory=dict,
        description="探索統計（total_activated, returned, etc.）",
    )


class MemoryStatsResponse(BaseModel):
    """Memory statistics response schema (Issue #84).

    Used by both MCP get_stats tool and REST API /memory/stats endpoint.
    """

    total_count: int = Field(..., description="Total number of memories (excluding deleted)")
    working_count: int = Field(..., description="Number of working scope memories")
    persistent_count: int = Field(..., description="Number of persistent scope memories")
    by_type: dict[str, int] = Field(
        default_factory=dict, description="Memory count breakdown by type"
    )
    by_importance: dict[str, int] = Field(
        default_factory=dict, description="Memory count breakdown by importance level"
    )
    recent_activity: int = Field(
        0, description="Recent memories count (time window varies: 24h for REST, 7d for MCP)"
    )


# ============================================================================
# Authentication Schemas
# ============================================================================


class UserResponse(BaseModel):
    """Response schema for user info."""

    email: str
    user_id: str
    name: str | None
    picture: str | None
    role: str
    timezone: str = "UTC"  # Issue #175: User timezone

    class Config:
        from_attributes = True


class UserProfileResponse(TZAwareBaseModel):
    """Response schema for user profile.

    Issue #175: User timezone settings
    Issue #221: i18n support (locale)
    Issue #514: Expose auth_method + auth_provider for sign-in-method display
    Issue #1813: no integer ``id`` — the user is identified by ``user_id``
    """

    user_id: str
    email: str
    name: str | None
    picture: str | None
    timezone: str
    locale: str
    role: str
    current_workspace_id: UUID | None
    # Issue #246: current_context_id removed (context always explicit)
    created_at: datetime
    last_login_at: datetime | None
    # Issue #514: enum-shaped — DB CHECK constraint pins
    # auth_method ∈ {oauth, password} (models/auth.py:124) and
    # auth_provider ∈ {google, github, NULL} (filled in by OAuth callback).
    # Tightening the schema layer to Literal catches accidental bad values
    # before they leave the API contract.
    auth_method: Literal["oauth", "password"]
    auth_provider: Literal["google", "github"] | None = None

    class Config:
        from_attributes = True


class UpdateUserProfileRequest(BaseModel):
    """Request schema for updating user profile.

    Issue #175: User timezone settings
    Issue #221: i18n support (locale)
    """

    name: str | None = None
    timezone: str | None = Field(
        None, description="IANA timezone (e.g., Asia/Tokyo, America/New_York)"
    )
    locale: str | None = Field(None, pattern=LOCALE_PATTERN, description="UI language (en, ja)")


# NOTE (#991): the dead APIKeyCreate / APIKeyResponse / APIKeyCreateResponse
# schemas that used to live here were removed. They had zero callers — the live
# API-key request/response models are defined in api/routes/api_keys.py — and
# their duplicate class names produced ambiguous OpenAPI component names. The
# `MemberAPIKeyResponse` below is a distinct, live model and is unaffected.
# (#1616): the equally dead ExternalAPIKeyCreate / ExternalAPIKeyResponse went
# the same way — the live models are ExternalKeyCreate / ExternalKeyResponse in
# api/routes/external_keys.py.


# ============================================================================
# Context Search Config Schemas (Issue #130 → #160)
# ============================================================================


class ContextSearchConfigResponse(TZAwareBaseModel):
    """Response schema for context search configuration.

    Issue #130: Context-scoped Search & Reranker Settings
    Issue #146: Added immutable embedding configuration fields
    Issue #160: Renamed from Project to Context
    """

    context_id: UUID
    semantic_weight: float = Field(
        ..., ge=0.0, le=1.0, description="Semantic search weight (0.0-1.0)"
    )
    bm25_weight: float = Field(
        ..., ge=0.0, le=1.0, description="BM25 keyword search weight (0.0-1.0)"
    )
    fetch_factor: int = Field(..., ge=1, le=10, description="Candidate retrieval multiplier (1-10)")
    use_rerank: bool = Field(..., description="Enable/disable reranking")
    reranker_provider: str = Field(..., description="Reranker provider (voyage/cohere)")
    reranker_model: str = Field(..., description="Provider-specific model name")
    # Issue #3393: server-computed; provider names only, never key material.
    external_reranker_provider: Literal["voyage", "cohere"] | None = Field(
        default=None,
        description=(
            "The external provider that recalls of this context which rerank send the search "
            "query and the text of the candidate memories to now; null when they send to none "
            "(reranking off, not in the plan, self-hosted, or no usable key), or when it could "
            "not be read. A recall over several contexts is sent only when reranking with "
            "the key is on in all of them"
        ),
    )
    reranker_key_provider: Literal["voyage", "cohere"] | None = Field(
        default=None,
        description=(
            "Provider of the stored reranker key this context can use, whether or not it "
            "reranks now; null without one or where the deployment does not use reranker keys"
        ),
    )
    embedding_model: str = Field(..., description="Embedding model (immutable)")
    embedding_dimensions: int = Field(..., description="Vector dimensions (immutable)")
    # Issue #1048: surfaced so GET reflects what update_search_config set.
    # Issue #1207: default aligned with the ORM default (new contexts start ON);
    # inert in practice — from_attributes always populates from the row.
    reinforce_enabled: bool = Field(
        default=True, description="Bounded adoption+feedback recall re-rank enabled"
    )
    reinforce_max_boost: float = Field(
        default=0.15, description="Bound on the reinforce adjustment (factor in [1-b, 1+b])"
    )
    # Issue #1065: forge-resistant mode — only host-arbitrated feedback moves ranking.
    reinforce_require_host_arbitration: bool = Field(
        default=False, description="Count only host-arbitrated (provenance='host') feedback"
    )
    # Issue #1212: query-intent router experiment gate.
    routing_mode: str = Field(
        default="off",
        description="Query-intent router: off | log_only (telemetry only) | active (opt-in)",
    )
    # Issue #2980: the stored fusion choice and, server-computed, the one used.
    fusion: Literal["auto", "rrf", "weighted"] = Field(
        default="auto",
        description=(
            "How a hybrid search fuses its semantic and keyword legs: auto (weighted "
            "when the weights differ from 0.6 / 0.4, else the deployment's "
            "HYBRID_FUSION), rrf, or weighted"
        ),
    )
    fusion_effective: Literal["weighted", "rrf", "keyword_floor"] = Field(
        default="weighted",
        description=(
            "The fusion a hybrid search of this context uses now: fusion resolved "
            "against the weights and the deployment's HYBRID_FUSION"
        ),
    )
    # Issue #3014: the user facts lane switch.
    user_facts_lane: bool = Field(
        default=False,
        description=(
            "When true, a recall of this context also returns up to the context's row cap "
            "(two by default) of its memories about the user under user_facts: 'fact' "
            "memories and, where the "
            "deployment enables the user-fact mark, the caller's own memories the server "
            "judged to be about the user (their text is sent to the deployment's judge "
            "model)"
        ),
    )
    # Issue #3095: the stored user-fact mark setting.
    user_fact_mark: Literal["auto", "off"] = Field(
        default="auto",
        description=(
            "The context's user-fact mark setting: auto (the mark runs while "
            "user_facts_lane is on, where the deployment and the plan run it) or off "
            "(the text of this context's memories is not sent to the judge model for "
            "the mark and the lane returns 'fact' memories only). "
            "user_fact_mark_state says what applies now"
        ),
    )
    # Issue #3245: the caps of the user facts lane (null: as released).
    user_facts_lane_rows: int | None = Field(
        default=None,
        description=(
            "Rows the user facts lane returns per recall (1-20); null is the default, two"
        ),
    )
    user_facts_lane_chars: int | None = Field(
        default=None,
        description=(
            "Characters of memory text (summary plus the content it ships) the user "
            "facts lane returns per recall (500-20000); a row that would pass it "
            "ships without content, or the list stops there. Null is no cap"
        ),
    )
    # Issue #3245: experimental Sleep job 1.
    sleep_lane_picker: bool = Field(
        default=False,
        description=(
            "Experimental: Sleep selects memories for the user facts lane (retypes "
            "them to 'fact', within the lane's caps). Off by default; whether it runs "
            "is in sleep_jobs_state"
        ),
    )
    # Issue #3245: experimental Sleep job 2.
    sleep_lane_questions: bool = Field(
        default=False,
        description=(
            "Experimental: Sleep asks the user about memories it is unsure belong in "
            "the user facts lane; a yes retypes the memory to 'fact' within the lane's "
            "caps. Off by default; whether it runs is in sleep_jobs_state"
        ),
    )
    # Issue #3245: experimental Sleep job 3 (off by default).
    sleep_topic_bundles: Literal["off", "timeline", "qa"] = Field(
        default="off",
        description=(
            "Experimental: Sleep groups this context's memories into topic bundles "
            "(timeline) that a recall returns beside a matching memory; off by default. "
            "sleep_jobs_state says whether it takes effect"
        ),
    )
    # Issue #2015: content chunk vectors opt-in.
    content_chunks_enabled: bool = Field(
        default=False, description="Embed long content as chunk vectors for dense retrieval"
    )
    # Issue #2015 (D7): computed by the server for the UI; the PUT stays the
    # authority (it re-checks the permission and the store).
    content_chunks_can_change: bool = Field(
        default=False,
        description=(
            "Whether the caller may change content_chunks_enabled: the context "
            "owner or a workspace owner/admin, and, to turn it on, a vector store "
            "that keeps chunk vectors and (where gated by plan) the plan's feature "
            "and a free slot under its cap (#2103). Turning it off is always allowed"
        ),
    )
    content_chunks_supported: bool = Field(
        default=True,
        description="Whether the vector store keeps content chunk vectors (false on LanceDB)",
    )
    embedding_provider: str | None = Field(
        default=None,
        description=(
            "Provider of the context's embedding model (openai / self_hosted): "
            "where memory content goes when content_chunks_enabled is on"
        ),
    )
    content_chunks_backfill_pending: int = Field(
        default=0,
        description=(
            "Long memories (1,500+ characters) still waiting for their chunk "
            "vectors, e.g. the existing memories queued when the flag was turned "
            "on; 0 while it is off"
        ),
    )
    # Issue #2103 / #2080: server-computed. content_chunks_enabled stays the
    # STORED value (a client echoing an effective false back would turn the
    # flag off and purge the chunks); these say whether it is acted on.
    content_chunks_effective: bool = Field(
        default=False,
        description=(
            "Whether the context's content chunk vectors are read and written: "
            "content_chunks_enabled on, a vector store that keeps them, and, where "
            "the deployment gates them by plan (CONTENT_CHUNKS_REQUIRE_PLAN), a plan "
            "with the content_chunks feature on which this context is among the "
            "earliest-enabled max_content_chunk_contexts. An inactive context keeps "
            "the chunk vectors of unchanged memories; memories written or edited "
            "meanwhile get chunks only on their next edit or re-embed (nothing is "
            "re-queued when it becomes active again)"
        ),
    )
    content_chunks_limit: int | None = Field(
        default=None,
        description=(
            "The workspace plan's max_content_chunk_contexts (0 without the "
            "content_chunks feature); null when the deployment does not gate "
            "content chunks by plan"
        ),
    )
    content_chunks_in_use: int = Field(
        default=0,
        description=(
            "Live contexts of the workspace with content_chunks_enabled on, this "
            "one included when it is on"
        ),
    )
    content_chunks_disabled_reason: Literal["permission", "unsupported", "plan", "cap"] | None = (
        Field(
            default=None,
            description=(
                "Why the toggle cannot be turned on (flag off) or why the chunks are "
                "inactive (flag on): unsupported (LanceDB), plan (the plan lacks "
                "content_chunks), cap (max_content_chunk_contexts reached), or "
                "permission (nothing else blocks, but only the context owner or a "
                "workspace owner/admin may change it); null when nothing blocks"
            ),
        )
    )
    # Issue #3245: computed by the server for the UI with the PUT's own check
    # (check_lane_settings_change, as for a job switch); the PUT stays the
    # authority.
    lane_settings_can_change: bool = Field(
        default=False,
        description=(
            "Whether a PUT that changes user_facts_lane_rows, user_facts_lane_chars "
            "or an experimental Sleep job switch (sleep_lane_picker, "
            "sleep_lane_questions, sleep_topic_bundles) would be accepted for this "
            "caller: the context owner or a workspace owner/admin, with the person's "
            "own credential. Otherwise such a PUT answers 403 AUTH-101: reason "
            "lane_settings_owner_only, or own_credential_required for a job switch "
            "sent with an agent-bound, delegated or connector key (the two caps need "
            "the owner rule only, so this flag is the stricter of the two rules)"
        ),
    )
    # Issue #3076: computed by the server, independent of user_facts_lane.
    user_fact_mark_state: Literal["off", "on", "plan", "context_off"] | None = Field(
        default=None,
        description=(
            "What applies to the user-fact mark for this context: off (the deployment "
            "does not run the mark), on (memories of this context "
            "are judged while user_facts_lane is on, subject to the daily cap and a "
            "configured judge model), plan (the deployment runs the mark as a plan "
            "feature, USER_FACT_MARK_REQUIRE_PLAN, and the workspace's current plan does "
            "not include it: the lane returns 'fact' memories only and no memory text is "
            "sent to the judge model), context_off (the mark is available and this "
            "context's user_fact_mark is off: no memory text of this context is sent to "
            "the judge model for the mark and the lane returns 'fact' memories only); "
            "null when it could not be determined"
        ),
    )
    # Issue #3245: computed by the server, one value per experimental job switch.
    sleep_jobs_state: dict[str, str] | None = Field(
        default=None,
        description=(
            "Why each experimental Sleep job switch (sleep_lane_picker, "
            "sleep_lane_questions, sleep_topic_bundles) does or does not take effect, "
            "keyed by the switch: "
            "off (the switch is off), deployment_off (SLEEP_EXPERIMENTAL_JOBS_ENABLED is "
            "off), sleep_off (a Sleep run would not reach the job: sleep_mode is not "
            "full, Sleep is suspended by the plan or the workspace, or the context is "
            "sync-managed), lane_off (user_facts_lane is off), not_private (the context "
            "is not private to its creator, or a live share key reads it), not_writable "
            "(the creator cannot write there) — these three for the lane picker and the "
            "questions only — "
            "or on; null when it could not be determined"
        ),
    )
    created_at: datetime
    updated_at: datetime

    class Config:
        from_attributes = True


class ContextSearchConfigUpdate(BaseModel):
    """Request schema for updating context search configuration.

    Issue #160: Renamed from ProjectSearchConfigUpdate to ContextSearchConfigUpdate
    """

    semantic_weight: float = Field(..., ge=0.0, le=1.0, description="Semantic search weight")
    bm25_weight: float = Field(..., ge=0.0, le=1.0, description="BM25 keyword search weight")
    fetch_factor: int = Field(..., ge=1, le=10, description="Candidate retrieval multiplier")
    use_rerank: bool = Field(..., description="Enable/disable reranking")
    reranker_provider: str = Field(
        ..., description="Reranker provider: 'voyage', 'cohere', or 'self_hosted'"
    )
    reranker_model: str = Field(..., description="Provider-specific model name")
    # Issue #1048: optional (default-preserving) so existing REST callers that omit
    # them are unaffected; the MCP handler always round-trips current values.
    # Issue #1207: the repository applies model_dump(exclude_unset=True), so these
    # defaults are never written on partial updates — an omitted field can never
    # flip an explicit opt-out. Default aligned with the new ORM default anyway
    # to avoid confusion (pinned by tests/test_reinforce_default_on.py).
    reinforce_enabled: bool = Field(
        default=True,
        description="Enable the bounded adoption+feedback recall re-rank",
    )
    reinforce_max_boost: float = Field(
        default=0.15,
        ge=0.0,
        le=0.5,
        description="Bound on the reinforce adjustment (factor stays in [1-b, 1+b])",
    )
    reinforce_require_host_arbitration: bool = Field(
        default=False,
        description="Forge-resistant mode — only host-arbitrated feedback "
        "(provenance='host') moves ranking; an untrusted agent's self-feedback is ignored",
    )
    # Issue #1212: optional (default-preserving via exclude_unset in the repo)
    # so existing REST callers that omit it are unaffected.
    routing_mode: str = Field(
        default="off",
        pattern="^(off|log_only|active)$",
        description="Query-intent router: off | log_only (stamp telemetry, zero "
        "ranking change) | active (routed lane used only when search_mode is omitted)",
    )
    # Issue #2980: optional (default-preserving via exclude_unset in the repo).
    fusion: Literal["auto", "rrf", "weighted"] = Field(
        default="auto",
        description="How a hybrid search fuses its semantic and keyword legs. auto "
        "(default, for conversation and work history as for documents): weighted "
        "when semantic_weight / bm25_weight differ from 0.6 / 0.4, else the "
        "deployment's HYBRID_FUSION. rrf (reciprocal rank fusion, the weights "
        "unused) or weighted pins the context to that fusion whatever the "
        "deployment uses",
    )
    # Issue #3014: optional (default-preserving via exclude_unset in the repo).
    user_facts_lane: bool = Field(
        default=False,
        description="User facts lane: when true, a recall of this context (MCP recall, "
        "POST /api/v1/memory/recall) also runs one fixed search over the context's "
        "'fact' memories about the user and returns up to the context's row cap (two by "
        "default) that are not already in results under user_facts. Where the deployment enables the user-fact mark, "
        "the lane also reads the caller's own memories the server judged to be about "
        "the user, whatever their type; to judge them, the text of this context's "
        "memories is sent to the deployment's judge model. Skipped when the recall "
        "filters by type, uses order='date', spans several contexts or degraded. Off "
        "by default",
    )
    # Issue #3095: optional (default-preserving via exclude_unset in the repo).
    user_fact_mark: Literal["auto", "off"] = Field(
        default="auto",
        description="User-fact mark for this context: auto (default) or off. With off, "
        "the text of this context's memories is not sent to the judge model for the mark "
        "and the user facts lane returns 'fact' memories only; marks already stored are "
        "kept and not read. With auto the mark runs while user_facts_lane is on, where "
        "the deployment and the plan run it. Changing it takes the context owner or a "
        "workspace owner/admin (403 for an editor); sending the stored value is a no-op",
    )
    # Issue #3245: optional (default-preserving via exclude_unset in the repo);
    # an explicit null clears the cap.
    user_facts_lane_rows: int | None = Field(
        default=None,
        ge=USER_FACTS_LANE_ROWS_MIN,
        le=USER_FACTS_LANE_ROWS_MAX,
        description="Rows the user facts lane returns per recall, 1-20. Omitted: unchanged; "
        "null: the default, two. Changing it takes the context owner or a workspace "
        "owner/admin (403 for an editor); sending the stored value is a no-op; a reset "
        "keeps it",
    )
    user_facts_lane_chars: int | None = Field(
        default=None,
        ge=USER_FACTS_LANE_CHARS_MIN,
        le=USER_FACTS_LANE_CHARS_MAX,
        description="Characters of memory text (summary plus the content it ships) the user "
        "facts lane returns per recall, 500-20000: rows are taken in rank order, a row "
        "that would pass the cap ships without its content when its summary still fits, "
        "otherwise the list stops there. Omitted: unchanged; null: no cap. Changing it "
        "takes the context owner or a workspace owner/admin (403 for an editor); sending "
        "the stored value is a no-op; a reset keeps it",
    )
    # Issue #3245: optional (default-preserving via exclude_unset in the repo).
    sleep_lane_picker: bool = Field(
        default=False,
        description="Experimental: Sleep selects memories for the user facts lane and "
        "retypes them to 'fact' (text unchanged) within the lane's caps; to judge them, "
        "the summary and the start of the content of this context's memories are sent "
        "to the Sleep model. Runs only where the deployment enables the experimental "
        "jobs, in a private context with no live share key and the lane on "
        "(sleep_jobs_state says why not). Changing it takes the context owner or a "
        "workspace owner/admin with the person's own credential (403 for an editor, or "
        "for an agent-bound, delegated or connector key); a reset keeps it",
    )
    # Issue #3245: optional (default-preserving via exclude_unset in the repo).
    sleep_lane_questions: bool = Field(
        default=False,
        description="Experimental: Sleep asks the user, at a session start (bootstrap) and "
        "through the lane_questions tool or GET /lane-questions, about memories whose "
        "judgement is unsure (and, while sleep_lane_picker is off, about the likely ones "
        "too); a yes retypes the memory to 'fact' within the lane's caps, a no is never "
        "asked again. Works with or without sleep_lane_picker; to judge, the summary and "
        "the start of the content of this context's memories are sent to the Sleep "
        "model. Runs only where the deployment enables the experimental jobs, in a "
        "private context with no live share key and the lane on (sleep_jobs_state says "
        "why not). Changing it takes the context owner or a workspace owner/admin with "
        "the person's own credential (403 for an editor, or for an agent-bound, "
        "delegated or connector key); a reset keeps it",
    )
    # Issue #3245: optional (default-preserving via exclude_unset in the repo).
    sleep_topic_bundles: Literal["off", "timeline"] = Field(
        default="off",
        description="Experimental Sleep job: 'timeline' lets Sleep group this context's "
        "memories into topic bundles by vector similarity (no model call) and lets a "
        "recall return one beside a matching memory, to the memories' author only; "
        "'off' (default) builds none. Runs only where the deployment sets "
        "SLEEP_EXPERIMENTAL_JOBS_ENABLED. Omitted: unchanged. Changing it takes the "
        "context owner or a workspace owner/admin (403 for an editor) with the person's own "
        "credential (403 own_credential_required for an agent-bound, delegated or connector "
        "key); sending the stored value is a no-op; a reset keeps it",
    )
    # Issue #2015: optional (default-preserving via exclude_unset in the repo).
    content_chunks_enabled: bool = Field(
        default=False,
        description="Embed long content (>= 1500 chars) as chunk vectors so dense "
        "retrieval sees the body, not only the summary. Turning it on also "
        "queues the context's existing long memories for chunking (drained in "
        "the background; see content_chunks_backfill_pending); turning it off "
        "deletes the chunks. "
        "When on, memory content (not only summaries) is sent to the embedding "
        "and rerank providers. Changing it takes the context owner or a "
        "workspace owner/admin (403 for an editor); sending the stored value is "
        "a no-op. Needs the Qdrant vector store: turning it on with LanceDB is "
        "refused (422)",
    )

    @model_validator(mode="after")
    def validate_weights_sum(self) -> "ContextSearchConfigUpdate":
        """Validate that weights sum to 1.0 (with tolerance)."""
        semantic = self.semantic_weight
        bm25 = self.bm25_weight

        if abs(semantic + bm25 - 1.0) >= 0.01:
            raise ValueError(f"Weights must sum to 1.0 (got {semantic + bm25:.2f})")
        return self

    @field_validator("reranker_model")
    @classmethod
    def validate_model_provider_match(cls, v: str, info) -> str:
        """Validate that model matches provider."""
        provider = info.data.get("reranker_provider")

        # Self-hosted backends accept any model name (user-configured)
        if provider == "self_hosted":
            return v

        valid_models = list(RERANKER_PROVIDER_MODELS.get(provider or "", ()))
        if provider and v not in valid_models:
            raise ValueError(
                f"Invalid model '{v}' for provider '{provider}'. Valid models: {valid_models}"
            )
        return v

    class Config:
        validate_assignment = True


# ============================================================================
# System Admin Management Schemas (Issue #166)
# ============================================================================


class UserWithAdminFlag(TZAwareBaseModel):
    """User model with system admin flags for admin management.

    Issue #166: System Admin vs Workspace Admin RBAC separation.
    Issue #1813: no integer ``id`` — address users by ``user_id``.
    """

    email: str
    user_id: str
    name: str | None
    picture: str | None
    role: str  # 'admin' or 'user'
    is_initial_admin: bool
    created_at: datetime
    last_login_at: datetime | None
    memory_count: int
    is_active: bool

    model_config = {"from_attributes": True}


class SystemAdminListResponse(BaseModel):
    """Response for listing system administrators.

    Issue #166: System Admin management API.
    Issue #1813: ``initial_admin_id`` (integer PK) dropped — each entry's
    ``is_initial_admin`` flag marks the protected initial admin.
    """

    admins: list[UserWithAdminFlag]
    total: int


class PromoteToSystemAdminRequest(BaseModel):
    """Request to promote user to system admin.

    Issue #166: System Admin promotion.
    """

    user_id: str = Field(..., pattern=NO_NUL_PATTERN, description="OAuth2 user_id to promote")


class PromoteToSystemAdminResponse(BaseModel):
    """Response for system admin promotion.

    Issue #166: System Admin promotion result.
    """

    success: bool
    user: UserWithAdminFlag
    message: str


# ============================================================================
# User Management Extension Schemas (Issue #164)
# ============================================================================


class UserWorkspaceInfo(TZAwareBaseModel):
    """Workspace membership info for a user.

    Issue #164: User Management拡張.
    Issue #276: Slug removed.
    """

    workspace_id: str
    workspace_name: str
    role: str  # owner/admin/member/viewer
    is_primary: bool  # Matches user.current_workspace_id
    joined_at: datetime | None
    plan_name: str  # Workspace's current plan tier

    class Config:
        from_attributes = True


class UserAccessibleContext(TZAwareBaseModel):
    """Context accessible to user.

    Issue #164: User detail - accessible contexts.
    """

    context_id: str
    context_name: str
    workspace_id: str
    workspace_name: str
    # #699: workspace owner/admin without ContextMember are reported with their
    # workspace role; explicit ContextMember rows use ContextRole.
    role: WorkspaceRole | ContextRole
    last_used_at: datetime | None

    class Config:
        from_attributes = True


class OwnedWorkspaceInfo(BaseModel):
    """Single owned workspace row for the admin workspace_summary block (#676).

    Distinct from ``UserWorkspaceInfo`` (#164): that shape carries the user's
    *membership* role (owner/admin/member/viewer) across all workspaces they
    can see. ``OwnedWorkspaceInfo`` is the projection used by the admin slot
    bonus UI — owned workspaces only (Workspace.owner_user_id), no role/
    joined_at fields, since the admin lens does not care about membership
    role when counting against the per-user cap. Both kinds of workspace are
    listed, each with its ``kind`` (#3383).
    """

    id: str
    name: str
    plan_name: str  # Workspace's current plan tier (free/basic/pro/promax)
    # #3383: "profile" for a workspace that belongs to a host profile,
    # "standard" otherwise. Only standard ones count in ``owned_count``.
    kind: Literal["standard", "profile"] = "standard"


class WorkspaceSummary(BaseModel):
    """Per-user workspace capacity summary for admin user detail (#676).

    Mirrors the fields surfaced in the "Workspace Capacity" admin UI section:
    base_cap (always 1 today, sourced from ``plan_resolver.BASE_CAP`` so the
    frontend does not hardcode), the configurable bonus, the tier grant of
    the highest owned tier (#1550: ``cap = base_cap + workspace_slot_bonus +
    tier_grant``), the effective cap, and the list of currently-owned
    workspaces. ``is_at_cap`` is precomputed so the badge variant in the UI
    does not have to recompute the comparison. The count, the cap and
    ``is_at_cap`` are about standard workspaces only (#3383).
    """

    owned_count: int
    workspace_slot_bonus: int
    base_cap: int
    tier_grant: int  # Issue #1550
    tier: str  # Issue #1550: plan key the grant comes from (free/basic/pro/promax)
    cap: int
    is_at_cap: bool
    owned_workspaces: list[OwnedWorkspaceInfo]
    # #3383: how many of ``owned_workspaces`` belong to a host profile. They
    # are listed but take no slot: ``owned_count`` is
    # ``len(owned_workspaces) - profile_workspaces``.
    profile_workspaces: int = 0


class AdmissionInvitedBy(BaseModel):
    """The inviter of a user-minted beta invite, read live (#2803)."""

    user_id: str
    email: str


class AdmissionInfo(BaseModel):
    """How an account was admitted, for the admin user detail (#2803).

    ``via`` is written once when the account is created. For a beta invite,
    ``invite_issuer`` (``admin`` / ``user``, the inviter's role then) and
    ``invite_id`` are recorded too; ``invited_by`` names the inviter of a
    user-minted invite, read live: null for an admin-minted invite and once
    the inviter's account is gone. The invite's label is never shown.
    """

    via: AdmittedVia
    invite_issuer: InviteIssuer | None
    invite_id: str | None
    invited_by: AdmissionInvitedBy | None


class UserDetailResponse(BaseModel):
    """Comprehensive user detail response.

    Issue #164: User detail page.
    Issue #676: Adds ``workspace_summary`` for the admin slot-bonus UI.
    Issue #2803: Adds ``admission``.
    """

    user: dict  # Basic user info
    workspaces: list[UserWorkspaceInfo]
    accessible_contexts: list[UserAccessibleContext]
    stats: dict  # Usage statistics
    admission: AdmissionInfo  # #2803
    workspace_summary: WorkspaceSummary | None = None  # #676

    class Config:
        from_attributes = True


class UpdateWorkspaceSlotBonusRequest(BaseModel):
    """Body for PATCH /admin/users/{user_id}/workspace_slot_bonus (#676).

    ``delta`` is the signed increment to apply atomically. The ±1M bound is a
    sanity limit (frontend only sends ±1; the cap protects against admin
    typos and against INT32 overflow on `workspace_slot_bonus + delta`).
    ``reason`` is required only when the resulting cap would fall below the
    user's current owned_count (a destructive admin operation); otherwise it
    may be ``None``. The 500-char cap matches the audit_log payload budget.
    """

    delta: int = Field(
        ...,
        ge=-1_000_000,
        le=1_000_000,
        description="Signed increment (±1M sanity bound; frontend uses ±1).",
    )
    reason: str | None = Field(
        None,
        max_length=500,
        description="Free-form reason (required for destructive over-cap ops).",
    )


class UpdateWorkspaceSlotBonusResponse(BaseModel):
    """Response for PATCH /admin/users/{user_id}/workspace_slot_bonus (#676).

    Returns enough state for the frontend to update its local view without a
    refetch round-trip: the bonus before/after, plus the recomputed cap
    summary. ``reason`` is echoed back so the optimistic UI can include it in
    the success toast.
    """

    before_value: int
    after_value: int
    owned_count: int
    base_cap: int
    cap: int
    is_at_cap: bool
    reason: str | None


# ============================================================================
# Workspace Invitation Schemas (Issue #165)
# ============================================================================


class WorkspaceInvitationCreate(BaseModel):
    """Create workspace invitation request.

    Issue #165: Team Collaboration - Workspace Invitation System

    Note: Email is required and must match the Google account used for OAuth login.
    """

    email: str = Field(
        ...,
        description="Email address (must match Google OAuth account)",
        max_length=255,
        pattern=r"^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$",
    )
    role: WorkspaceRole = Field(
        WorkspaceRole.MEMBER,
        description="Role to assign upon acceptance (owner is not invitable — #1166)",
    )
    expires_in_days: int | None = Field(
        None,
        ge=1,
        le=365,
        description="Days until expiration (7/30/90/365 or null=never)",
    )
    # #1693: typed as UUIDs so an entry that is not one is a canonical 422
    # (VAL-001) at the request boundary instead of a 500 from an unguarded
    # ``UUID(...)`` in the route. Every spelling ``uuid.UUID`` accepts
    # (uppercase, braced, dashless, urn:uuid:) parses to the same id.
    allowed_context_ids: list[UUID] | None = Field(
        None,
        description="Context IDs to allow (required for member/viewer, minimum 1)",
    )

    @field_validator("role")
    @classmethod
    def _reject_owner_role(cls, v: WorkspaceRole) -> WorkspaceRole:
        """Issue #1166: invitations must never grant the owner role.

        The sanctioned owner-change path is the ownership transfer flow;
        rejecting here surfaces a 422 before any route/service code runs
        (the service re-checks as defense in depth for non-HTTP callers).
        """
        if v == WorkspaceRole.OWNER:
            raise ValueError(
                "role=owner invitations are not supported; use the ownership transfer flow instead"
            )
        return v


class WorkspaceInvitationResponse(TZAwareBaseModel):
    """Workspace invitation response.

    Issue #165: Team Collaboration - Workspace Invitation System
    """

    id: str = Field(..., pattern=public_id_pattern(PublicIdPrefix.INVITATION))  # #1008: winv_...
    workspace_id: UUID
    # Issue #1164: token / invitation_url are bearer join-credentials. They are
    # populated in the POST create response and in session-principal list
    # responses, but OMITTED (None) for programmatic (API-key) list responses so
    # CI logs never become a workspace-join credential dump.
    token: str | None
    email: str | None
    role: str
    invited_by: str
    expires_at: datetime | None
    accepted_at: datetime | None
    accepted_by: str | None
    created_at: datetime
    invitation_url: str | None  # Full URL to accept invitation (None when omitted)
    is_expired: bool
    is_accepted: bool
    allowed_context_ids: list[str] | None = Field(
        None,
        description="Allowed context IDs for member/viewer roles (Migration 042)",
    )

    class Config:
        from_attributes = True


class AcceptInvitationRequest(BaseModel):
    """Accept invitation request.

    Issue #165: Team Collaboration - Workspace Invitation System
    """

    token: str = Field(..., min_length=20, description="Invitation token")


class AcceptInvitationResponse(BaseModel):
    """Accept invitation response.

    Issue #165: Team Collaboration - Workspace Invitation System
    """

    success: bool
    workspace: dict  # WorkspaceResponse
    member: dict  # WorkspaceMemberResponse


# ============================================================================
# Workspace OpenAI Key Status (Issue #181)
# ============================================================================


class OpenAIKeyStatusResponse(BaseModel):
    """OpenAI API key status for workspace.

    Issue #181: OpenAI API key guidance in context creation.
    """

    has_key: bool = Field(..., description="Whether workspace has OpenAI API key")
    can_configure: bool = Field(..., description="Whether current user can configure keys")
    external_keys_url: str = Field(..., description="URL to external keys configuration page")
    # #1495: `has_key` answers "does this workspace own a key", which is NOT the
    # same question as "can this workspace embed". The server falls back to a
    # platform OPENAI_API_KEY, so a workspace with no key of its own can be
    # perfectly healthy — and a UI keying warnings off has_key tells it, falsely,
    # that it is broken and must go buy an API key.
    #
    # Defaults to False so an older client that ignores the field, or a server
    # response predating it, degrades to today's behaviour rather than silently
    # claiming availability it has not checked.
    embedding_available: bool = Field(
        default=False,
        description=(
            "Whether embeddings can actually be generated for this workspace — "
            "own key OR the platform credential. Use this for availability "
            "warnings; use has_key only to describe the workspace's own keys."
        ),
    )


# ============================================================================
# Pending Invitations (Issue #179)
# ============================================================================


class PendingInvitationItem(TZAwareBaseModel):
    """Pending invitation item for current user.

    Issue #179: In-app invitation notifications.
    """

    id: str = Field(..., pattern=public_id_pattern(PublicIdPrefix.INVITATION))  # #1008: winv_...
    workspace_id: str
    workspace_name: str
    plan_blocked: bool = Field(
        default=False, description="The workspace plan currently prevents accepting this invitation"
    )
    role: str
    invited_by: str
    expires_at: datetime | None
    created_at: datetime
    token: str
    invitation_url: str

    class Config:
        from_attributes = True


class PendingInvitationsResponse(BaseModel):
    """Response for pending invitations query.

    Issue #179: In-app invitation notifications.
    """

    pending_invitations: list[PendingInvitationItem]
    count: int


# ============================================================================
# Member Credentials (Migration 034)
# ============================================================================


class MemberAPIKeyResponse(BaseModel):
    """Response for member's API key (Zero-knowledge model).

    Migration 034: Member-scoped credentials.
    Issue #626: Optional public-context binding.
    """

    id: str = Field(..., pattern=public_id_pattern(PublicIdPrefix.API_KEY))  # #1008: akey_...
    name: str
    key_prefix: str
    plaintext_key: str | None  # Only if visible + owner
    is_visible: bool
    visibility_expires_at: str | None
    created_at: str
    last_used_at: str | None = None  # Issue #943: "Last used" column
    revoked_at: str | None
    # Issue #1165: owner-provisioned keys REQUIRE expires_days, so the resulting
    # expiry must be observable (it was write-only before v0.42). None = never
    # expires (session self-mint).
    expires_at: str | None = None
    bound_context_id: str | None = None  # Issue #626: public attribution
    # #2188: the key's MCP default context (#2129), as on ``APIKeyResponse``.
    # The name is read as the VIEWER: null when unset or when the viewer
    # cannot read that context.
    default_context_id: str | None = None
    default_context_name: str | None = None
    # #2188: set when the key is bound to an agent (it then cannot carry a
    # default context — the agent's default binding applies).
    agent_id: str | None = None
    # #2299: set when the key is a connector's shared key
    # (``api_keys.connector_id``, #1952). The UI classifies connector keys by
    # this link, not by the ``connector:`` display name.
    connector_id: str | None = None
    # The key was issued by an account other than its holder (a workspace
    # owner provisioned it): it acts as the holder but never reaches the
    # holder's private contexts. The holder can still revoke it.
    issued_by_other: bool = False


class MemberOAuthAppResponse(BaseModel):
    """Response for member's OAuth app (Zero-knowledge model).

    Migration 034: Member-scoped credentials.
    """

    client_id: str
    client_name: str
    plaintext_secret: str | None  # Only if visible + owner
    is_visible: bool
    visibility_expires_at: str | None
    created_at: str
    redirect_uris: list[str]
    scope: str


class MemberCredentialsResponse(BaseModel):
    """Response for member credentials (API Keys).

    Migration 034: Member-scoped credentials.
    Note: OAuth Apps managed via /oauth/clients API.
    """

    api_keys: list[MemberAPIKeyResponse]  # Multiple API keys support
    target_user_role: str  # Target user's workspace role (for permission checks)


class CreateAPIKeyRequest(BaseModel):
    """Request for creating a new API key.

    Issue #626: ``bound_context_id`` makes this a public-bound key that is
    attributed to one ``is_public=true`` context (immutable binding —
    revoke and re-create to change). Mutually exclusive with the
    workspace-scoping derived from the URL: when supplied, the key is
    stored with ``workspace_id=NULL``.
    """

    # APIKey.name is String(100)
    name: str = Field(..., min_length=1, max_length=100, pattern=NO_NUL_PATTERN)
    auto_hide_minutes: int = 10  # Auto-hide after 10 minutes (default)
    bound_context_id: str | None = None  # Issue #626

    # #1944: the ``connector:{id}`` prefix is reserved for connector keys (#1952).
    _name_not_reserved = field_validator("name")(reject_reserved_key_name)

    @field_validator("auto_hide_minutes")
    @classmethod
    def _hide_time_is_a_time(cls, value: int) -> int:
        """Refuse a delay whose hide time falls outside the calendar (years 1 to 9999)."""
        try:
            _ = datetime.now(UTC) + timedelta(minutes=value)
        except OverflowError:
            raise ValueError("auto_hide_minutes is out of range") from None
        return value

    # Issue #1165: owner-provisioned mints REQUIRE an expiry (the route enforces
    # 400 if omitted for the programmatic path); session self-mint leaves it None
    # (unchanged — no expiry, as today). 1–3650 days mirrors /api/v1/config/api-keys.
    expires_days: int | None = Field(default=None, ge=1, le=3650)
    # Issue #1275 (RFC-0002 P0-2): bind the minted key to a registered agent.
    # Owner-provisioned path only (the route rejects it on session self-mint);
    # the agent must belong to the same workspace and be active (mint-time
    # gates in APIKeyManager.create_key). Mutually exclusive with
    # bound_context_id.
    agent_id: UUID | None = None
    # #2188: the key's MCP default context (#2129). Session self-mint only:
    # it must be readable by the caller in the key's workspace scope (404
    # otherwise) and cannot go with ``bound_context_id`` (422). The
    # owner-provisioned path rejects it (400).
    default_context_id: UUID | None = None


class RegenerateAPIKeyResponse(BaseModel):
    """Response for API key regeneration.

    Migration 034: the key's owner gets the new plaintext key (shown once).
    A workspace owner or admin acting on another member's key revokes it and
    gets no key: ``status`` is ``revoked``, ``key`` is null, and ``key_id`` /
    ``key_prefix`` name the revoked key. The member issues a new key.
    """

    status: Literal["regenerated", "revoked"] = Field(
        "regenerated",
        description=(
            "regenerated: the caller's own key was replaced and `key` holds the new "
            "secret. revoked: another member's key was revoked; no key is returned "
            "and the member issues a new one."
        ),
    )
    key: str | None = Field(None, description="The new key (shown once); null when revoked")
    key_prefix: str
    key_id: str = Field(..., pattern=public_id_pattern(PublicIdPrefix.API_KEY))  # #1008: akey_...


class RegenerateOAuthSecretResponse(BaseModel):
    """Response for OAuth client secret regeneration.

    Migration 034: the app's owner gets the new plaintext secret (shown once).
    A workspace owner or admin acting on another member's app revokes its
    secret and gets none: ``status`` is ``revoked`` and ``client_secret`` is
    null. The member issues a new secret.
    """

    status: Literal["regenerated", "revoked"] = Field(
        "regenerated",
        description=(
            "regenerated: the caller's own secret was replaced and `client_secret` "
            "holds it. revoked: another member's secret stopped working; no secret "
            "is returned and the member issues a new one."
        ),
    )
    client_secret: str | None = Field(
        None, description="The new secret (shown once); null when revoked"
    )
    client_id: str


# ============================================================================
# Resource Ingest API Schemas (Issue #238)
# ============================================================================


class ResourceEventRequest(BaseModel):
    """Request schema for resource event ingestion.

    Issue #238: Resource-driven incremental indexing.

    Example:
        {
            "op": "upsert",
            "doc_id": "PROD-12345",
            "version": 3,
            "payload": {
                "product_name": "ワイヤレスイヤホン",
                "price": 5980,
                "category": "オーディオ"
            },
            "idempotency_key": "unique-client-key-123"
        }
    """

    op: str = Field(
        ..., pattern=r"^(upsert|delete)$", description="Operation: 'upsert' or 'delete'"
    )
    doc_id: str = Field(
        ..., min_length=1, max_length=255, description="Document ID (stable across versions)"
    )
    version: int | None = Field(
        None,
        ge=1,
        description="Document version (NULL for delete-all-versions, >=1 for specific version)",
    )  # Issue #262
    payload: dict | None = Field(None, description="Document payload (NULL for delete)")
    idempotency_key: str | None = Field(
        None, min_length=1, max_length=255, description="Optional idempotency key for deduplication"
    )
    event_metadata: dict = Field(
        default_factory=dict, description="Additional metadata (source, tenant, etc.)"
    )
    importance: float | None = Field(
        None, ge=0.0, le=1.0, description="Memory importance score (0.0-1.0, default 0.6)"
    )  # Issue #262

    @model_validator(mode="after")
    def validate_payload_for_operation(self):
        """Validate payload and version based on operation type."""
        if self.op == "upsert":
            if not self.payload:
                # Code quality: Improved error message with context
                raise ValueError(
                    f"payload is required for upsert operation (doc_id={self.doc_id}, "
                    f"version={self.version}, current_payload={self.payload})"
                )
            # P0-3: Fix - use 'is None' instead of 'not self.version' to allow version=0
            if self.version is None:
                # Code quality: Improved error message with context
                raise ValueError(
                    f"version is required for upsert operation (doc_id={self.doc_id}, "
                    f"current_version={self.version})"
                )
        if self.op == "delete" and self.payload:
            # Code quality: Improved error message with context
            raise ValueError(
                f"payload must be null for delete operation (doc_id={self.doc_id}, "
                f"current_payload_keys={list(self.payload.keys()) if self.payload else None})"
            )
        return self


class ResourceEventBatchRequest(BaseModel):
    """Request schema for batch resource event ingestion.

    Issue #238: Batch upsert/delete for efficiency.

    Example:
        {
            "events": [
                {"op": "upsert", "doc_id": "PROD-1", "version": 1, "payload": {...}},
                {"op": "upsert", "doc_id": "PROD-2", "version": 1, "payload": {...}},
                {"op": "delete", "doc_id": "PROD-999", "version": 5}
            ]
        }
    """

    events: list[ResourceEventRequest] = Field(
        ..., min_length=1, max_length=100, description="Events (max 100)"
    )


class ResourceEventResponse(BaseModel):
    """Response schema for resource event ingestion."""

    status: str = "success"
    event_id: int = Field(..., description="Created event ID")
    queued: bool = Field(True, description="Whether indexing is queued")
    # Bugfix: Allow None for unknown estimation
    estimated_indexing_time_seconds: int | None = Field(
        None, description="Estimated time until indexed (seconds, None if unknown)"
    )


class ResourceEventBatchResponse(BaseModel):
    """Response schema for batch resource event ingestion."""

    status: str = "success"
    created_count: int = Field(..., description="Number of events created")
    failed_count: int = Field(0, description="Number of events that failed")
    event_ids: list[int] = Field(default_factory=list, description="Created event IDs")
    errors: list[dict] = Field(default_factory=list, description="Error details for failed events")


class PiiGuardrailConfig(BaseModel):
    """Connector PII-scrubbing config consumed by the ai-worker pre-compile stage.

    Issue #866 (F6-d follow-up). memory-cloud stores this opaquely as JSONB on
    ``workspace_connectors.pii_guardrail_config`` but validates the shape at the
    provision path so a malformed config (typo'd/unknown key, missing detectors)
    is rejected loudly instead of silently accepted — a Fail-Secure guardrail.
    The agreed schema is the contract in ``docs/pii-guardrail-consumption-contract.md``.

    ``extra="forbid"`` is deliberate: this is *request* validation, so an unknown
    key (e.g. ``detector`` vs ``detectors``) must fail rather than be ignored
    (silently-ignore would be fail-open). This is the opposite default from
    response models, which use ``extra="ignore"`` for forward-compat.
    """

    model_config = ConfigDict(extra="forbid")

    enabled: bool = Field(..., description="Master switch for worker-side scrubbing.")
    detectors: list[str] = Field(
        default_factory=list,
        description="Presidio-style recognizer names; non-empty required when enabled=true.",
    )
    redaction: Literal["mask", "hash", "remove"] = Field(
        "mask", description="How a matched span is rewritten."
    )
    locale: str = Field("en", description="Recognizer locale (e.g. en / ja).")
    fail_closed: bool = Field(
        True, description="On detection error: true=drop event, false=ingest with warning."
    )

    @field_validator("locale")
    @classmethod
    def _locale_not_blank(cls, v: str) -> str:
        # An explicitly blank locale overrides the "en" default with an unusable
        # recognizer locale. Reject it (the default is not run through this
        # validator, so omitting locale still yields "en").
        if not v or not v.strip():
            raise ValueError("locale must not be blank")
        return v

    @model_validator(mode="after")
    def _require_detectors_when_enabled(self) -> "PiiGuardrailConfig":
        if self.enabled:
            if not self.detectors:
                raise ValueError("detectors must be non-empty when enabled=true")
            if any(not d or not d.strip() for d in self.detectors):
                raise ValueError("detectors must not contain blank entries when enabled=true")
        return self


def validate_pii_guardrail_config(raw: dict | None) -> dict | None:
    """Validate a raw ``pii_guardrail_config`` against :class:`PiiGuardrailConfig`.

    Shared by both provision call-sites (REST ``POST /workspace-connectors`` and the
    MCP ``setup_connector`` tool) so the documented schema has a single enforcement
    point. ``None`` (unconfigured) is accepted and passed through unchanged — the
    worker enforces fail-closed at ingest per the null asymmetry in the contract doc.

    Returns the normalized config dict (defaults materialized) ready for JSONB
    storage, or ``None``.

    Raises:
        ValueError: if ``raw`` is not a valid config. The message lists only field
            locations and reasons — never the offending input values
            (``include_input=False``), so a malformed config cannot echo sensitive
            content back to the caller.
    """
    if raw is None:
        return None
    try:
        return PiiGuardrailConfig.model_validate(raw).model_dump()
    except ValidationError as e:
        parts = []
        for err in e.errors(include_input=False):
            loc = ".".join(str(p) for p in err["loc"])
            # Model-level (@model_validator) errors carry an empty loc; render just
            # the message rather than a dangling "<empty>: msg" prefix.
            parts.append(f"{loc}: {err['msg']}" if loc else err["msg"])
        raise ValueError(f"invalid pii_guardrail_config — {'; '.join(parts)}") from e


# ---------------------------------------------------------------------------
# #3091: the store_turns setting (GET / PUT /api/v1/contexts/{id}/store-turns)
# ---------------------------------------------------------------------------


class StoreTurnsResponse(TZAwareBaseModel):
    """A context's ``store_turns`` setting and what a caller can do with it."""

    enabled: bool = Field(description="The stored setting.")
    send: bool = Field(description="Enabled and effective: a client sends turns now.")
    reason: Literal["off", "deployment", "plan"] | None = Field(
        default=None, description="Why send is false."
    )
    type: str = Field(description="The memory type a client sends a turn as.")
    retention_days: int = Field(description="The effective retention period in days.")
    turn_retention_days: int | None = Field(
        default=None, description="The context's own retention period (null: the default)."
    )
    retention_default_days: int = Field(description="The deployment's default retention period.")
    tombstone_grace_days: int = Field(
        description="Days a removed turn stays restorable before it is erased."
    )
    changed_at: datetime | None = Field(default=None, description="When the setting last changed.")
    changed_by: str | None = Field(default=None, description="Who changed the setting last.")
    turn_count: int = Field(description="Live stored turns in the context.")
    unjudged_count: int = Field(
        description="Of those, stored turns the user-fact mark has not judged yet."
    )
    unjudged_hold_days: int = Field(
        description=(
            "Days past the retention period a turn the mark has not judged yet is kept "
            "where the mark runs for the context (0: removed at the period)."
        )
    )
    can_change: bool = Field(description="Whether this caller could turn it on now.")
    disabled_reason: (
        Literal[
            "permission",
            "deployment",
            "not_private",
            "share_key",
            "plan",
            "mark_off",
            "web_session",
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "Why can_change is false. web_session: this caller may, but only from a web "
            "session (an API key or OAuth access token cannot turn it on)."
        ),
    )
    can_turn_off: bool = Field(
        default=False,
        description=(
            "Whether this caller could turn it off (always for the person whose private "
            "context it is; also while the workspace is over its capacity)."
        ),
    )
    notice: str = Field(description="The notice to show before turning it on.")
    notice_version: str = Field(description="The version to send back as ack.")
    also_changed: list[str] = Field(
        default_factory=list,
        description="Other settings the PUT changed (user_facts_lane when it turned it on).",
    )


class StoreTurnsUpdate(BaseModel):
    """``PUT /api/v1/contexts/{id}/store-turns``. At least one of ``enabled`` /
    ``turn_retention_days``; ``turn_retention_days`` sent as null resets it."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool | None = Field(default=None, description="Turn the setting on or off.")
    ack: str | None = Field(
        default=None,
        max_length=16,
        description=(
            "The notice_version of the notice shown (required to turn it on, which needs a "
            "web session)."
        ),
    )
    turn_retention_days: int | None = Field(
        default=None,
        ge=1,
        le=365,
        description="The context's retention period in days; null resets it to the default.",
    )

    @model_validator(mode="after")
    def _something_to_change(self) -> "StoreTurnsUpdate":
        if not ({"enabled", "turn_retention_days"} & self.model_fields_set) or (
            "enabled" in self.model_fields_set
            and self.enabled is None
            and "turn_retention_days" not in self.model_fields_set
        ):
            raise ValueError("Send enabled, turn_retention_days or both.")
        return self
