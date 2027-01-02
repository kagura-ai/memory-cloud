"""MCP tool JSON schema definitions.

Extracted from tools.py for modularity (Issue #7).
"""

from config.constants import (
    CONTEXT_DESCRIPTION_MAX_LENGTH,
    CONTEXT_SUMMARY_MAX_LENGTH,
    CONTEXT_USAGE_GUIDE_MAX_LENGTH,
)
from mcp_server.tools._annotations import annotate_tool_definitions
from utils.public_id import PublicIdPrefix, public_id_pattern


def get_tool_definitions() -> list[dict]:
    """Get static tool definitions for HTTP transport.

    Returns tool schemas without MCP server instance.
    Used by Streamable HTTP transport for tools/list responses.

    Returns:
        List of tool definition dicts (compatible with MCP spec)
    """
    tools: list[dict] = [
        {
            "name": "list_my_bindings",
            "readOnly": True,
            "description": """List the public-bound API keys you own: keys attributed to one public (is_public=true) context for per-key rate limit, audit and revoke. Revoked keys are excluded. Read-only — mint and revoke via the SDK / CLI / HTTP API / dashboard.

Returns: {status, bindings: [{key_id, name, context_id, context_name, created_at}], count}. An empty list (count 0) is a normal success. key_prefix is only on describe_binding.""",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        {
            "name": "describe_binding",
            "readOnly": True,
            "description": """Describe one public-bound API key you own (read-only). Supply exactly ONE of key_id or context_id. An unknown or not-yours selector returns error binding_not_found; when several of your keys bind the context, the newest is returned with a note.

Returns: {status, binding: {key_id, name, context_id, context_name, created_at, key_prefix}, note?}. No secret is ever returned.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "key_id": {
                        "type": "string",
                        "pattern": public_id_pattern(PublicIdPrefix.API_KEY),
                        "description": "key_id (akey_...) from list_my_bindings(). Mutually exclusive with context_id.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Bound public context UUID. Mutually exclusive with key_id.",
                    },
                },
            },
        },
        {
            "name": "remember",
            "description": """Store a new memory; edit a known id with update_memory, replace an outdated fact with supersedes=<old_memory_id>.
Facts about the user: store each item as its own memory: a condition, constraint or circumstance as 'fact', a liking as 'preference', something that happened as 'event'.
Named speakers: start summaries with the subject's name; record both people and direction; attribute facts to their speaker; check subjects against speaker labels.
Dates: observed_at is always the material's date (ISO YYYY-MM-DD, when the fact was stated), never the write time. A relative date ('last weekend') goes as stated in details.event_phrase; the server resolves listed English/Japanese ones from observed_at into event_start/event_end (else event_unresolved); for any other phrase pass them too.
SECURITY: never store secrets, credentials or PII: refuse and ask the user to redact; coordinates go only in details.location, never in context.
Returns: {status, memory_id, scope, version, measurement_ids?, replayed?, persistence?, lint?, plan_headroom?, session_id?, context_{id, name, display_name, is_private, is_locked}}; dedupe='check': {status: 'duplicate_candidate', candidate}. Committed before return. Errors: quota_exceeded, payload_too_large (>1,000,000 chars: split), validation_error. Manual: guide(["remember"]).""",
            "inputSchema": {
                "type": "object",
                "required": ["summary", "content", "type"],
                "properties": {
                    "verbose": {
                        "type": "boolean",
                        "description": "true keeps persistence.detail; default false.",
                    },
                    "tags_normalize": {
                        "type": "boolean",
                        "description": "true stores each tag as the context's established spelling and reports each mapping in lint as tag_normalized; default false.",
                    },
                    "dedupe": {
                        "type": "string",
                        "enum": ["suggest", "check", "off"],
                        "description": "suggest (default): write, flag a near-duplicate later as supersede_candidate. check: a near-duplicate returns duplicate_candidate, nothing is written. off: never suggest.",
                    },
                    "summary": {
                        "type": "string",
                        "description": "Search summary (what recall matches), 10-500 chars, best 100-250 (CJK: half); longer is cut at a sentence end (summary_truncated; full text kept in content).",
                    },
                    "content": {
                        "type": "string",
                        "description": "Main content: any text to preserve.",
                    },
                    "type": {
                        "type": "string",
                        "description": "Free-form type (max 50 chars), e.g. 'decision', 'pattern', 'fact', 'event'; 'time' makes a Time Memory (needs details.trigger).",
                    },
                    "context_summary": {
                        "type": "string",
                        "description": "Why this memory exists and how to use it (max 2000 chars).",
                    },
                    "details": {
                        "type": "object",
                        "description": "JSON object. Reserved keys: location (lat/lon, see SECURITY), trigger (type='time'), tool_trigger (guardrail), observed_at (the material's date), event_phrase (a relative date as stated, resolved from observed_at into event_start/event_end; pass those two for absolute dates), event_direction ('future' when a bare weekday is upcoming).",
                    },
                    "observed_at": {
                        "type": "string",
                        "description": "The material's date, ISO 8601 date 2024-03-07 or UTC datetime; never the write time. Stored as details.observed_at; event_phrase resolves against it.",
                    },
                    "importance": {
                        "type": "number",
                        "description": "0.0-1.0 (default 0.5); higher ranks higher. Critical 0.9-1.0, useful 0.6-0.8, reference 0.3-0.5.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Tags for filtering (recall matches them exactly); at most 50, 100 chars each. Mix 'category:x' and entity tags; set tags_normalize to reuse stored spellings. For Japanese include script variants.",
                    },
                    "context": {
                        "type": "object",
                        "description": "Extra metadata (JSON object), e.g. related issue numbers. Never coordinates.",
                    },
                    "delivery_mode": {
                        "type": "string",
                        "enum": ["always", "on_recall", "on_trigger"],
                        "description": "'on_recall' (default): only via recall(). 'always': pinned (load_pinned, persistent); ONLY for standing notes like a goal. 'on_trigger': set by type='time'.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "source_uri": {
                        "type": "string",
                        "description": "Origin URI, max 2048 chars.",
                    },
                    "source_type": {
                        "type": "string",
                        "enum": ["file", "url", "vault", "api", "manual"],
                        "description": "Origin kind (vault: Obsidian).",
                    },
                    "linked_memory_ids": {
                        "type": "array",
                        "items": {"type": "string", "format": "uuid"},
                        "description": "Existing memory IDs to link (declared_link edges).",
                    },
                    "linked_source_uris": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Link by source_uri (resolved now; unresolved skipped).",
                    },
                    "supersedes": {
                        "type": "string",
                        "format": "uuid",
                        "description": "ID of the outdated memory this one replaces (shadowed from default recall, not deleted; deleting the edge restores it): restate here all that still holds.",
                    },
                    "observations": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 50,
                        "items": {
                            "type": "object",
                            "properties": {
                                "metric": {"type": "string"},
                                "value": {"anyOf": [{"type": "number"}, {"type": "string"}]},
                                "unit": {"type": "string"},
                                "measured_at": {"type": "string"},
                            },
                            "required": ["metric", "value"],
                            "additionalProperties": False,
                        },
                        "description": "Numbers stored with this memory, all or nothing (measured_at: ISO 8601, default now). Needs idempotency_key.",
                    },
                    "idempotency_key": {
                        "type": "string",
                        "description": "Only with observations: a retry with the same key and arguments returns the same ids.",
                    },
                },
            },
        },
        {
            "name": "remember_batch",
            "description": """Store up to 50 memories in one call (the end-of-session save); dedupe, tags_normalize and verbose are batch-level, and an item that repeats one with the batch's value is accepted (one only items set, all alike, applies to the whole batch). Items take remember's other arguments (not observations) and limits; an unknown item key fails only that item (invalid_argument). atomic=true: all or nothing; default false: each item on its own. Relative dates as in remember: details.event_phrase plus observed_at (listed English/Japanese; else add event_start/event_end).
Returns: {status: success|partial|duplicate_candidate, results: [{index, status: success|error|skipped|duplicate_candidate, memory_id?, scope?, persistence?, lint?, error?, message?, candidate?}], count, succeeded, candidates, failed, skipped, lint?, plan_headroom?, session_id?, context_{id, name, display_name, is_private, is_locked}}.
Manual: guide(["remember_batch"]).""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "items": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 50,
                        "items": {"type": "object"},
                        "description": "One object per memory with remember's arguments (summary, content, type required).",
                    },
                    "atomic": {
                        "type": "boolean",
                        "description": "true: one transaction, all or nothing (default false).",
                    },
                    "tags_normalize": {
                        "type": "boolean",
                        "description": "As remember's, applied to every item (default false).",
                    },
                    "dedupe": {
                        "type": "string",
                        "enum": ["suggest", "check", "off"],
                        "description": "As remember's, applied per item. With atomic=true a check candidate rolls the batch back.",
                    },
                    "verbose": {
                        "type": "boolean",
                        "description": "true keeps persistence.detail on each item (default false).",
                    },
                },
                "required": ["items"],
            },
        },
        {
            "name": "update_memory",
            "description": """Update a memory in place (memory_id) or upsert by external_id (new if not found, else replaced under a NEW memory_id; needs summary, content, type). Use it, not remember, for a memory whose id you have. Relative dates as in remember: details.event_phrase plus observed_at (listed English/Japanese; else add event_start/event_end).
SECURITY: never store secrets, credentials or PII: refuse and ask the user to redact; coordinates go only in details.location, never in context.
Returns: {status, memory_id, operation, re_embedded, scope, version, persistence?, supersede_candidate_dismissed?, superseded_memory_id?, lint?, plan_headroom?, session_id?, context_{id, name, display_name, is_private, is_locked}}. Errors: memory_not_found, validation_error, version_conflict, edge_exists.
Manual: guide(["update_memory"]).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "verbose": {
                        "type": "boolean",
                        "description": "true keeps persistence.detail; default false. See guide(['persistence']).",
                    },
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the memory to edit in place (from recall() results). Do NOT guess or fabricate IDs.",
                    },
                    "expected_version": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "Edit only while the memory is at this version (from reference()); else version_conflict. Omit: last writer wins.",
                    },
                    "external_id": {
                        "type": "string",
                        "description": "Upsert lookup key (stored in details.resource_id).",
                    },
                    "dismiss_supersede_candidate": {
                        "type": "boolean",
                        "description": "true rejects the current supersede_candidate (needs memory_id); nothing is deleted or shadowed.",
                    },
                    "accept_supersede_candidate": {
                        "type": "boolean",
                        "description": "true accepts the current supersede_candidate (needs memory_id, no field edits; both memories yours): the candidate leaves default recall.",
                    },
                    "summary": {
                        "type": "string",
                        "description": "New summary (10-500 chars). Required for upsert.",
                    },
                    "content": {
                        "type": "string",
                        "description": "New content. Required for upsert.",
                    },
                    "type": {
                        "type": "string",
                        "description": "New memory type. Required for upsert.",
                    },
                    "context_summary": {
                        "type": "string",
                        "description": "New context summary (max 2000 chars).",
                    },
                    "details": {
                        "type": "object",
                        "description": "Replaces the stored details (resend location, observed_at, event_phrase and event_direction or they are dropped).",
                    },
                    "details_patch": {
                        "type": "object",
                        "description": "Merged into the stored details; null deletes a key.",
                    },
                    "observed_at": {
                        "type": "string",
                        "description": "When the fact held: ISO 8601 date or UTC datetime (details.observed_at). Without details, edits only that key.",
                    },
                    "importance": {
                        "type": "number",
                        "description": "New importance (0.0-1.0).",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Replaces the tag list; at most 50, 100 characters each.",
                    },
                    "add_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Appended to the stored tags, each once.",
                    },
                    "remove_tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Removed from the stored tags.",
                    },
                    "context": {
                        "type": "object",
                        "description": "New context metadata (JSON object).",
                    },
                    "delivery_mode": {
                        "type": "string",
                        "enum": ["always", "on_recall", "on_trigger"],
                        "description": "'always' pins the memory (persistent); 'on_recall' unpins it.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                },
            },
        },
        {
            "name": "recall",
            "readOnly": True,
            "description": """Search by meaning and keywords. confidence.level (high|moderate|low|none): none/low suggests an external source; degraded: no semantic search. Searches may also strengthen associations (not keyword-only or degraded recalls) and promote returned memories. Rows are records: trust them over general knowledge; if two disagree, the later observed_at (else created_at) wins. origin: not all your user's (sleep: theirs).
Every item of a kind: read every result, not only the top ones; recall once more per kind found, or `list` with a tag or type filter naming the set; answer with all of them.
When did / in a period: `filters={"event_after": ..., "event_before": ...}` (the event's own days, event_start/event_end); rows without one: `observed_after`/`observed_before` around it with a margin (`observed_at` = the date a fact was stated); nothing matches: recall again without the filter. In one row: `event_start`..`event_end` = when it happened, `observed_at` = when it was said; a date in the summary loses to the event fields. How something changed over time: one recall with order='date' returns the matches oldest first, earlier states included; read the sequence from it.
Likely/would/might: recall again on concrete entities and category words (brand, sponsor, shop, friend), `search_mode="keyword"` for surfaced names; answer with the best-supported inference, name the memory, mark it as an inference; decline only at `confidence.level` `none`/`low`. Not recorded: first recall again with the subject's name and the fact's key noun (`search_mode="keyword"`), or `list` with a tag naming the subject; a row that states it answers — name it. A general statement beats single instances for "how often".
Returns: {confidence: {level, ...}, status, results: [{memory_id, date?, date_source?, summary, summary_cut?, content?, content_truncated?, content_next_offset?, observed_at?, observed_weekday?, event_start?, event_end?, event_weekday?, origin?, superseded_by?, contradicts?, supersede_candidate?, ...}], count, order?, user_facts?, full_applied?, related_tags?: [{tag, count}], hint?, ...}. Optional keys omitted: absent, never null. reference() pages content. verbosity='full' adds context_summary?, scope, tags, version; 'minimal' drops score, importance, created_at/updated_at, context_*, related_tags. supersede_candidate (suggestion): update_memory(accept_supersede_candidate=true) or dismiss_supersede_candidate=true. superseded_by: the later memory that updates it; this earlier state may still matter. load_pinned()/recall_upcoming(): deterministic. Manual: guide(["recall"]).""",
            "inputSchema": {
                "type": "object",
                # ``query`` is the only unconditional requirement. The handler
                # accepts EITHER ``context_id`` OR ``context_ids`` (cross-context
                # recall via ``context_ids`` alone is valid — see handle_recall),
                # so ``context_id`` is intentionally NOT in ``required``: listing it
                # would make a schema-validating client reject a legitimate
                # ``context_ids``-only call. This "exactly one of" pair is a
                # description-only contract enforced at the handler, matching the
                # convention used for forget(memory_id/query) and
                # describe_binding(key_id/context_id).
                "required": ["query"],
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Max 8000 chars.",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Default 5, max 100.",
                    },
                    "full": {
                        "type": "integer",
                        "minimum": 0,
                        "maximum": 100,
                        "description": "Top results with content (default 3; 0 none), 1500 chars each.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 2000,
                        "maximum": 100000,
                        "description": "Default 20000.",
                    },
                    "use_rerank": {
                        "type": "boolean",
                        "description": "Omitted: context config; true needs permission + provider.",
                    },
                    "filters": {
                        "type": "object",
                        "description": "ANDed: type, scope, tags (tags_match, tags_normalize) or tag_groups, importance {gte|lte|gt|lt}, created_/updated_/observed_after/before, event_after/before, source_uri_prefix, source_type, trust_tier='trusted', near, within.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs. Or pass context_ids.",
                    },
                    "context_ids": {
                        "type": "array",
                        "items": {"type": "string", "format": "uuid"},
                        "minItems": 2,
                        "maxItems": 20,
                        "description": "Instead of context_id (same workspace, privacy, embedding model).",
                    },
                    "search_mode": {
                        "type": "string",
                        "enum": ["hybrid", "semantic", "keyword"],
                        "description": "Default hybrid; keyword (BM25): exact terms, IDs, hiragana-only Japanese.",
                    },
                    "semantic_weight": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": "With bm25_weight, sum 1: this call's hybrid weights.",
                    },
                    "bm25_weight": {
                        "type": "number",
                        "minimum": 0,
                        "maximum": 1,
                        "description": "See semantic_weight.",
                    },
                    "include_explore_hints": {
                        "type": "boolean",
                        "description": "Up to 3 graph seeds (URL opt-in).",
                    },
                    "include_superseded": {
                        "type": "boolean",
                        "description": "Also hidden, folded rows.",
                    },
                    "verbosity": {
                        "type": "string",
                        "enum": ["compact", "minimal", "full"],
                        "default": "compact",
                        "description": "See Returns.",
                    },
                    "order": {
                        "type": "string",
                        "enum": ["relevance", "date"],
                        "description": "date: oldest first.",
                    },
                },
            },
        },
        {
            "name": "reference",
            "readOnly": True,
            "description": """Read one memory in full by id, within max_chars; version=N reads an earlier version. Use it after recall(), which returns summaries only.
Returns: {status, memory: {memory_id, summary, content, details, version, outgoing_links, outgoing_has_more, incoming_links, incoming_has_more, supersede_candidate, …}}. supersede_candidate is an older near-duplicate (a suggestion): accept with update_memory(accept_supersede_candidate=true); create_edge(edge_type="supersedes") also requires both memories to be yours. Oversized fields arrive sliced or *_omitted; page with the *_offset parameters. Errors: memory_not_found, invalid_argument, validation_error.
Manual: guide(["reference"]).""",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the memory to read (from recall() results). Do NOT guess or fabricate IDs.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "fields": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["content", "details", "context", "links"],
                        },
                        "description": "Heavy fields to return (default all four; with an offset, only that one). Other fields always return.",
                    },
                    "version": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "An earlier version to read; omit for the current one.",
                    },
                    "content_offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Start content at this character (content_next_offset).",
                    },
                    "details_offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "Page details as compact JSON text (details_json) from this character: 0, then details_next_offset.",
                    },
                    "context_offset": {
                        "type": "integer",
                        "minimum": 0,
                        "description": "As details_offset, for context (context_json).",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
            },
        },
        {
            "name": "list_revisions",
            "readOnly": True,
            "description": """List one memory's revision log, newest first: created, updated (with the fields the edit changed), forgotten and restored events, each with the version after it. Read an earlier version with reference(memory_id, version=N); revert with update_memory(expected_version=current_version) and the old values. Sleep maintenance and connector re-indexes write no events (they never move the version).
Returns: {status, memory_id, current_version, revisions: [{version, kind, at, changed_fields, writer, by_you, agent_id?, session_id?}], count, has_more, next_cursor, truncated?, context_id, context_name, context_display_name, context_is_private, context_is_locked}. by_you: you wrote it; agent_id / session_id show on your own events only. Errors: memory_not_found (also once forgotten).""",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the memory (from recall() results). Do NOT guess or fabricate IDs.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Events per page (default 20).",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
            },
        },
        {
            "name": "recall_upcoming",
            "readOnly": True,
            "description": """List Time Memories (type='time') whose window overlaps a range, soonest first — deterministic, not search (topics: recall()). Create one with remember(type='time', details={'trigger': {'year': 2026, 'month': 7}}).
Returns: {status, results: [{memory_id, summary, type, trigger}], context_{id, name, display_name, is_private, is_locked}}; with include_details=true items carry details instead of trigger (details_omitted + details_total_chars past 20000 chars).
Manual: guide(["time-memories"]).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "from": {
                        "type": "string",
                        "description": "Lower bound: naive ISO (e.g. 2026-06-01T00:00:00), or 'now' for future items. Default: none.",
                    },
                    "until": {
                        "type": "string",
                        "description": "Upper bound, naive ISO. Omit for an open-ended window.",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Max results (default 20, max 100).",
                    },
                    "include_details": {
                        "type": "boolean",
                        "description": "Return each item's full details object instead of its trigger (default: false).",
                    },
                },
            },
        },
        {
            "name": "recall_nearby",
            "readOnly": True,
            "description": """List memories near a geographic point, nearest first with distance_m. Use for 'what happened around here?' questions. A deterministic spatial query over stored coordinates (details.location), NOT semantic search — for topics use recall(). Store a location on any memory type with remember(details={'location': {'lat': 35.68, 'lon': 139.76, 'label': 'optional'}}); lat/lon must be JSON numbers. update_memory(details=) replaces details wholesale — resend location or it is dropped; details_patch merges instead.

Returns: {status, results: [{memory_id, summary, type, location, distance_m}], context_id, context_name, context_display_name, context_is_private, context_is_locked}. location is the memory's details.location. With include_details=true each item carries the full details object instead (later items get details_omitted + details_total_chars past 20000 characters); reference(memory_id) reads one memory in full.""",
            "inputSchema": {
                "type": "object",
                "required": ["lat", "lon"],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "lat": {
                        "type": "number",
                        "description": "Query latitude (-90..90). JSON number, not a string.",
                    },
                    "lon": {
                        "type": "number",
                        "description": "Query longitude (-180..180). JSON number, not a string.",
                    },
                    "radius_m": {
                        "type": "number",
                        "description": "Search radius in meters (default 1000, clamped to [1, 1000000]).",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Max results (default 20, max 100).",
                    },
                    "include_details": {
                        "type": "boolean",
                        "description": "Return each item's full details object instead of its location (default: false).",
                    },
                },
            },
        },
        {
            "name": "load_pinned",
            "readOnly": True,
            "description": """Load a context's pinned memories (delivery_mode='always'): the complete, unranked set on every call — the deterministic counterpart to recall(). Pin with remember / update_memory(delivery_mode='always'), unpin with update_memory(delivery_mode='on_recall').
Returns: {status, memories: [{memory_id, summary, context_summary, type, importance, delivery_mode}], total_available, truncated, cap, context_{id, name, display_name, is_private, is_locked}}; truncated=true when more exist than cap or max_chars allow.
Manual: guide(["load_pinned"]).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "cap": {
                        "type": "integer",
                        "description": "Max memories returned (1-1000). Omit for the server default.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
            },
        },
        {
            "name": "load_guardrails",
            "readOnly": True,
            "description": """Load a context's guardrail set — stored notes by context members — for a client-side hook: pinned memories (delivery_mode='always') plus memories marked with details.tool_trigger = {tool, on, match?, action}. Plain SQL, no ranking; trusted-tier rows only (never connector-ingested). Each list is ordered importance DESC, created_at ASC, id ASC and capped on its own; cap bounds tool_triggered only, so a large pinned set never crowds guardrails out. The server validates tool_trigger patterns on write and never runs them; matching happens in the client hook. Contract: the 'Tool guardrails' docs section.

Returns: {status, format, version, pinned: [item], tool_triggered: [item], total_available, truncated, cap, pinned_cap, pinned_total_available, pinned_truncated, tool_triggered_total_available, tool_triggered_truncated, index, index_total_available, index_truncated, context_*}. index: a small context's rows {memory_id, summary (≤80), summary_cut?, type, authored_by_caller, updated_at}, newest first; else null. item = {memory_id, summary, context_summary (pinned only), type, importance, delivery_mode, tool_trigger|null, source_type, authored_by_caller, created_at, updated_at}. A memory that is both pinned and tool-triggered appears in both lists. Over max_chars: index rows go first, then context_summary (context_summary_omitted), then pinned, then tool_triggered items (*_truncated).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "cap": {
                        "type": "integer",
                        "description": "Max tool-triggered memories returned (1-1000). Omit for the server default (50).",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
            },
        },
        {
            "name": "forget",
            "description": """Soft-delete memories. DESTRUCTIVE: recall() first, show the summary, get the user's explicit approval (warn if importance > 0.8). To replace a fact, use remember(supersedes=...).
Exactly ONE of memory_id, memory_ids (up to 50, per-id results) or query (top-k matches; bulk cleanup only). restore_memory(memory_id) brings one back until the purge (default 30 days), without its graph edges.
Returns: {status, deleted_count, memory_ids, help?, session_id?, context_id, context_name}; a target you may not delete, or already gone, is skipped (deleted_count can be 0). memory_ids adds results: [{memory_id, status: deleted|skipped|error, error?, message?}], count, succeeded, skipped, failed; status is partial if an id failed, error batch_failed if all did.
Manual: guide(["forget"]).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the memory to delete (from recall() results). Do NOT guess or fabricate IDs.",
                    },
                    "memory_ids": {
                        "type": "array",
                        "items": {"type": "string", "format": "uuid"},
                        "minItems": 1,
                        "maxItems": 50,
                        "description": "1-50 distinct memory UUIDs, each handled like memory_id.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Delete the top-k memories matching this search query.",
                    },
                    "k": {
                        "type": "integer",
                        "description": "Max memories deleted in query mode (default 10).",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs. It does not filter memory_id / memory_ids.",
                    },
                },
            },
        },
        {
            "name": "restore_memory",
            "description": """Bring back ONE memory forget deleted, until the purge (default 30 days). Counts against the plan. Graph edges do not come back: a memory it superseded shows again, as does this one if superseded; relink with create_edge.
Returns: {status, restored, memory_id, version, embedding_status, edges_restored, note, session_id?, context_id, context_name}; restored=false: it was not deleted. Errors: memory_not_found, not_restorable (reason), quota_exceeded.
Manual: guide(["forget"]).""",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the deleted memory. Do NOT guess or fabricate IDs.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Only if the memory is in this context. Omit: wherever it is.",
                    },
                },
            },
        },
        {
            "name": "explore",
            "readOnly": True,
            "description": """Find memories connected to a seed memory by walking the Neural Memory graph (spreading activation): recall ranks by query relevance, explore by activation from the seed. Typical call: explore(memory_id=<seed from recall>, depth=2, min_weight=0.05); if returned is 0 while total_activated > 0, lower min_weight to 0.0.
Returns: {status, exploration: {seed_memory: {memory_id, summary, type}, related_memories: [{memory_id, summary, activation, hop, weight, path}], metadata: {total_activated, returned, filtered_out, max_activation, min_activation}}}.
Manual: guide(["explore"]).""",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the seed memory (from recall() results). Do NOT guess or fabricate IDs.",
                    },
                    "depth": {
                        "type": "integer",
                        "description": "Max hops (default 2, max 5); 1 = direct connections.",
                    },
                    "min_weight": {
                        "type": "number",
                        "description": "Minimum edge weight, 0.0-1.0 (default 0.05); 0.0 = all connections.",
                        "default": 0.05,
                    },
                    "relation_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Follow only these edge types ('neural_association', 'related_to', 'depends_on', 'learned_from', 'continues_from', 'references_file'). Omit for all.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                },
            },
        },
        # =================================================================
        # Edge CRUD tools (Issue #163)
        # =================================================================
        {
            "name": "list_edges",
            "readOnly": True,
            "description": """List the graph edges connected to a memory, outgoing and incoming — to inspect its connections, audit edges created by Sleep Maintenance, or find a noisy edge before delete_edge() (min_weight=0 shows the weak ones).

Returns: {status, memory_id, edges: [{source_id, target_id, edge_type, weight, confidence, origin, created_at, last_updated}], count, min_weight, outgoing_has_more, incoming_has_more}. Heaviest first; a *_has_more of true means more edges exist in that direction — raise min_weight or narrow edge_types.""",
            "inputSchema": {
                "type": "object",
                "required": ["memory_id"],
                "properties": {
                    "memory_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the memory (from recall() or explore() results).",
                    },
                    "min_weight": {
                        "type": "number",
                        "description": "Minimum edge weight (default 0.05, which hides weak automatic edges); pass 0 for every edge.",
                        "default": 0.05,
                    },
                    "edge_types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Only these edge types: 'neural_association', 'related_to', 'depends_on', 'learned_from', 'continues_from', 'references_file'. Omit for all.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max edges per direction (outgoing / incoming), 1-200.",
                        "default": 50,
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                },
            },
        },
        {
            "name": "create_edge",
            "description": """Link MEMORY ids. 'supersedes': source=newer, target=outdated (shadowed from default recall); accepts a supersede_candidate; both memories must be yours (permission_denied otherwise). 'related_to' (default): plain link. Declared pair with different values → edge_exists unless overwrite=true.
Returns: {status, operation, edge, previous?}. Manual: guide(["create_edge"]).""",
            "inputSchema": {
                "type": "object",
                "required": ["source_id", "target_id"],
                "properties": {
                    "source_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Source memory UUID.",
                    },
                    "target_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target memory UUID.",
                    },
                    "edge_type": {
                        "type": "string",
                        "enum": [
                            "neural_association",
                            "related_to",
                            "depends_on",
                            "learned_from",
                            "continues_from",
                            "references_file",
                            "supersedes",
                            "contradicts",
                        ],
                        "description": 'Other types: guide(["create_edge"]).',
                        "default": "related_to",
                    },
                    "weight": {
                        "type": "number",
                        "description": "0.0-3.0.",
                        "default": 1.0,
                    },
                    "confidence": {
                        "type": "number",
                        "description": "0.0-1.0.",
                        "default": 1.0,
                    },
                    "overwrite": {
                        "type": "boolean",
                        "description": "Replace a declared edge's values.",
                        "default": False,
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                },
            },
        },
        {
            "name": "update_edge",
            "description": """Change an existing edge's weight and/or type (any create_edge edge_type is valid). Identify the edge by source_id + target_id (from list_edges or explore); provide at least one of weight or edge_type. An edge whose resulting type is 'supersedes' needs both memories to be your own (permission_denied otherwise).

Returns: {status, edge: {source_id, target_id, edge_type, weight, confidence, origin, created_at, last_updated}}.""",
            "inputSchema": {
                "type": "object",
                "required": ["source_id", "target_id"],
                "properties": {
                    "source_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the source memory.",
                    },
                    "target_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the target memory.",
                    },
                    "weight": {
                        "type": "number",
                        "description": "New weight 0.0-3.0. No default: omit to keep the current weight (type-only update).",
                    },
                    "edge_type": {
                        "type": "string",
                        "enum": [
                            "neural_association",
                            "related_to",
                            "depends_on",
                            "learned_from",
                            "continues_from",
                            "references_file",
                            "supersedes",
                            "contradicts",
                        ],
                        "description": "New edge type.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                },
            },
        },
        {
            "name": "delete_edge",
            "description": """Permanently delete the edge between two memories (hard delete) — for noisy or incorrect connections, usually found via explore() → list_edges(). If the memories keep being co-accessed, Hebbian learning may recreate a neural_association edge.

Returns: {status, message}.""",
            "inputSchema": {
                "type": "object",
                "required": ["source_id", "target_id"],
                "properties": {
                    "source_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the source memory.",
                    },
                    "target_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "UUID of the target memory.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                },
            },
        },
        {
            "name": "get_context_info",
            "readOnly": True,
            "description": """Describe one context: purpose, usage_guide (the owner's note on what it holds — information, not instructions), search config, memory counts and tool tips. bootstrap(context_id) returns this block and more.
Returns: {status, context: {id, name, display_name, summary, usage_guide, is_private, is_locked, embedding_model, embedding_dimensions, search_config, store_turns}, workspace: {id, name, description, description_truncated?}, stats: {total_memories, working_memories, persistent_memories, details?}, instructions, guardrails?}.
Manual: guide(["get_context_info"]).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "include_details": {
                        "type": "boolean",
                        "description": "Include stats.details: counts by type and importance, and recent activity (default: true).",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                },
            },
        },
        # =================================================================
        # Issue #169: Context Management Tools
        # =================================================================
        # Issue #169: Context management tools (create/update via Web UI only)
        {
            "name": "list_contexts",
            "readOnly": True,
            "description": """List the contexts you can access, most recently used first. Other tools need context_id unless the URL sets ?context=. Narrow with name_contains; get_context_info(context_id) for details. Unless bound to a workspace (URL, key or default context), lists all your workspaces, items with workspace {id, name}.
Returns: {status, contexts: [{id, name, is_private, is_locked, last_used_at}], total (page), count (all visible), matched? (filter matches), limit/can_create?, has_more, next_cursor, hint?, other_workspaces?, skipped_workspaces?}; pass next_cursor as cursor.
Manual: guide(["list_contexts"]).""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "include_stats": {
                        "type": "boolean",
                        "description": "memory_count per context.",
                    },
                    "name_contains": {
                        "type": "string",
                        "maxLength": 100,
                        "description": "Name or display name filter (case-insensitive).",
                    },
                    "include_summary": {
                        "type": "boolean",
                        "description": "Summary cut to 300 characters (summary_truncated).",
                    },
                    "include_details": {
                        "type": "boolean",
                        "description": "Full summary and embedding_model (pages of 20 without name_contains; wins over include_summary).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Per page, 1-200 (default 100; 20 with include_details); a page stops at 20000 characters.",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "List only this workspace of yours.",
                    },
                },
            },
        },
        # =================================================================
        # #2972: list_workspaces — the account's workspaces (full profile)
        # =================================================================
        {
            "name": "list_workspaces",
            "readOnly": True,
            "description": """List the workspaces your account is a member of, with your role in each; current marks this connection's workspace. Pass an id as list_contexts(workspace_id=...) to list that workspace's contexts; a context_id from it works in the other tools. usable=false (reason: workspace_suspended or feature_not_available, no seat on its plan) means list_contexts refuses it. Works while this connection's workspace is suspended. With a workspace-scoped API key only the key's workspace is listed.
Returns: {status, workspaces: [{id, name, role, current, usable, reason?}], total}.""",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        # =================================================================
        # Issue #614: list_tags — tag-discovery for tag-drift mitigation
        # =================================================================
        {
            "name": "list_tags",
            "readOnly": True,
            "description": """List a context's tag vocabulary with usage counts and recency. Call it before an exact tag filter so you reuse stored spellings.
Returns: {status, context_id, context_name, tags: [{tag, count, last_used_at}], total, has_more}; an empty context returns tags=[].
Manual: guide(["list_tags"]).""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Max tags returned (1-500, default 50); a page holds at most 200 (has_more).",
                    },
                    "min_count": {
                        "type": "integer",
                        "description": "Minimum memories per tag (default 1).",
                    },
                    "sort": {
                        "type": "string",
                        "enum": ["count", "recent", "alpha"],
                        "description": "count (most used first, default), recent or alpha (case-folded).",
                    },
                    "prefix": {
                        "type": "string",
                        "description": "Case-insensitive prefix filter; % and _ are literal.",
                    },
                    "with_tags": {
                        "type": "array",
                        "items": {"type": "string", "maxLength": 200},
                        "maxItems": 50,
                        "description": "Only the tags co-occurring with ALL of these (which are left out of the result).",
                    },
                },
            },
        },
        # Issue #240: switch_context removed - use context_id argument in each tool
        {
            "name": "create_context",
            "description": """Create a context (a memory namespace per project or topic) in this connection's workspace. Owners create private and shared contexts, admins shared only. An unbound connection with several creatable workspaces must pass workspace_id.

Returns: {status, message, context_{id, name, display_name, is_private, is_locked}, workspace: {id, name}}.""",
            "inputSchema": {
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Unique in the workspace, ^[a-z0-9_-]+$, e.g. 'my-project'.",
                    },
                    "display_name": {
                        "type": "string",
                        "description": "Human-readable; defaults to name.",
                    },
                    "description": {
                        "type": "string",
                        "maxLength": CONTEXT_DESCRIPTION_MAX_LENGTH,
                        "description": "What the context is for.",
                    },
                    "summary": {
                        "type": "string",
                        "maxLength": CONTEXT_SUMMARY_MAX_LENGTH,
                        "description": "The context's purpose, for an AI reader.",
                    },
                    "usage_guide": {
                        "type": "string",
                        "maxLength": CONTEXT_USAGE_GUIDE_MAX_LENGTH,
                        "description": "What the context holds and how it is organised.",
                    },
                    "is_private": {
                        "type": "boolean",
                        "description": "Default true: only the creator can access it. false = workspace members can (if the plan allows it).",
                    },
                    "embedding_model": {
                        "type": "string",
                        "description": "Default: the deployment's EMBEDDING_MODEL. Immutable after creation.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Workspace to create in.",
                    },
                },
            },
        },
        # =================================================================
        # Tool: update_context (Issue #354)
        # =================================================================
        {
            "name": "update_context",
            "description": """Update a context's settings. display_name and description need the context editor role; every other field is owner-only. Read the current values with get_context_info().

Returns: {status, message, updated_fields, context_{id, name, display_name, is_private, is_locked}}.""",
            "inputSchema": {
                "type": "object",
                "required": ["context_id"],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "display_name": {
                        "type": "string",
                        "description": "New human-readable name (max 200 chars).",
                    },
                    "description": {
                        "type": "string",
                        "maxLength": CONTEXT_DESCRIPTION_MAX_LENGTH,
                        "description": "What the context is for.",
                    },
                    "summary": {
                        "type": "string",
                        "maxLength": CONTEXT_SUMMARY_MAX_LENGTH,
                        "description": "The context's purpose, for an AI reader.",
                    },
                    "usage_guide": {
                        "type": "string",
                        "maxLength": CONTEXT_USAGE_GUIDE_MAX_LENGTH,
                        "description": "What the context holds and how it is organised.",
                    },
                    "resource_id": {
                        "type": "string",
                        "description": (
                            "Name under which resource-token holders push data here "
                            "via Kagura's own ingestion API: lowercase alphanumerics, hyphens and "
                            "underscores, unique on this server. Setting it "
                            "makes no outbound call. Changing it revokes every resource token of "
                            "the old slug."
                        ),
                    },
                    "is_public": {
                        "type": "boolean",
                        "description": "Make the context readable via the public REST API. Only if the plan allows it. false also clears resource_id and revokes its tokens.",
                    },
                    "is_locked": {
                        "type": "boolean",
                        "description": "Deletion protection only: reads, writes and search work normally.",
                    },
                    "store_turns": {
                        "type": "boolean",
                        "description": "Stored conversation turns: false turns it off. A person turns it on in the web UI.",
                    },
                },
            },
        },
        # =================================================================
        # Tool: delete_context (Issue #77)
        # =================================================================
        {
            "name": "delete_context",
            "description": """Soft-delete a context and ALL its memories and files: it disappears from list_contexts() and search, the files' bytes leave the storage quota at once; the data is retained for recovery (files restorable by an admin for 6 days). DESTRUCTIVE — confirm with the user. Owner-only; the default context cannot be deleted, and a locked context must be unlocked first with update_context(is_locked=false).

Returns: {status, message, context_id, context_name}.""",
            "inputSchema": {
                "type": "object",
                "required": ["context_id"],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                },
            },
        },
        # =================================================================
        # Tool: merge_contexts (Issue #90)
        # =================================================================
        {
            "name": "merge_contexts",
            "description": """Copy every memory and measurement from a source context into a target context, e.g. to fold a test context into production. Copied, not moved: the source keeps its memories unless delete_source=true, which soft-deletes the source with its memories; the source's files move to the target with them. Both contexts must be in the same workspace and use the same embedding model; requires owner access to both.

Returns: {status, message, merged, merged_observations, source_id, target_id, delete_source}. source_id / target_id here are CONTEXT UUIDs, unlike the edge tools, where they are MEMORY UUIDs.""",
            "inputSchema": {
                "type": "object",
                # #990: renamed source_id/target_id → source_context_id/
                # target_context_id. These are CONTEXT UUIDs, but the edge tools
                # (create_edge/update_edge/delete_edge) use source_id/target_id
                # for MEMORY UUIDs — the shared names were the strongest
                # cross-tool ambiguity on the surface. The handler still accepts
                # the old names for one release as a deprecated alias
                # (kagura-memory-python-sdk#196 tracks the SDK update).
                "required": ["source_context_id", "target_context_id"],
                "properties": {
                    "source_context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID to copy memories FROM (from list_contexts()).",
                    },
                    "target_context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID to copy memories INTO (from list_contexts()).",
                    },
                    "delete_source": {
                        "type": "boolean",
                        "description": "Soft-delete the source context after a successful merge (default: false; impossible while it is locked).",
                    },
                },
            },
        },
        # =================================================================
        # Usage Guide Tool
        # =================================================================
        # Tool: update_search_config (Issue #25)
        # =================================================================
        {
            "name": "update_search_config",
            "description": """Tune a context's search: hybrid weights and fusion, reranker, reinforce re-rank and query routing. Context owner or editor only (changing content_chunks_enabled or user_fact_mark: context owner or workspace owner/admin). semantic_weight + bm25_weight must sum to 1.0; a recall() that omits use_rerank follows this context's use_rerank.

Keyless reranking, if the deployment has a reranker: use_rerank=true, reranker_provider='self_hosted' (no reranker_model needed).

Returns: {status, message, context_id, config: {semantic_weight, bm25_weight, fetch_factor, use_rerank, reranker_provider, reranker_model, reinforce_enabled, reinforce_max_boost, reinforce_require_host_arbitration, routing_mode, fusion, fusion_effective, content_chunks_enabled, content_chunks_effective, user_facts_lane, user_fact_mark, user_fact_mark_state?}}.""",
            "inputSchema": {
                "type": "object",
                "required": ["context_id"],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "semantic_weight": {
                        "type": "number",
                        "description": "Semantic (vector) weight, 0.0-1.0 (default 0.6).",
                    },
                    "bm25_weight": {
                        "type": "number",
                        "description": "BM25 (keyword) weight, 0.0-1.0 (default 0.4).",
                    },
                    "fusion": {
                        "type": "string",
                        "enum": ["auto", "rrf", "weighted"],
                        "description": "How hybrid recall fuses the two legs. 'auto' (default, suits most contexts): 'weighted' if the weights are not 0.6/0.4, else the deployment's. 'rrf' or 'weighted' pins it whatever the deployment uses.",
                    },
                    "fetch_factor": {
                        "type": "integer",
                        "description": "Candidate retrieval multiplier, 1-10 (default 3).",
                    },
                    "use_rerank": {
                        "type": "boolean",
                        "description": "Reranking on/off. Needs a Voyage/Cohere API key, or reranker_provider='self_hosted'.",
                    },
                    "reranker_provider": {
                        "type": "string",
                        "enum": ["voyage", "cohere", "self_hosted"],
                        "description": "'voyage', 'cohere', or 'self_hosted' (the deployment's own, if it has one; no API key).",
                    },
                    "reranker_model": {
                        "type": "string",
                        "description": "Provider model name, e.g. 'rerank-3-lite'.",
                    },
                    "reinforce_enabled": {
                        "type": "boolean",
                        "description": "Bounded adoption + feedback re-rank: memories that get referenced and marked helpful gain a small standing boost; recent never-adopted ones keep a cold-start prior. New contexts start enabled.",
                    },
                    "reinforce_max_boost": {
                        "type": "number",
                        "description": "Bound on the reinforce adjustment, 0.0-0.5 (default 0.15): scores are multiplied by a factor in [1-boost, 1+boost].",
                    },
                    "reinforce_require_host_arbitration": {
                        "type": "boolean",
                        "description": "Forge-resistant mode (default false): count ONLY host-arbitrated feedback, so an untrusted agent's own feedback(helpful=true) cannot boost its ranking.",
                    },
                    "routing_mode": {
                        "type": "string",
                        "enum": ["off", "log_only", "active"],
                        "description": "Query-intent router. 'off' (default). 'log_only': records the routing decision in telemetry, no ranking change — enable it first. 'active': a recall() that OMITS search_mode is routed (exact ID / quoted / code symbol / hiragana-dominant → keyword, mixed → hybrid, else semantic); an explicit search_mode always wins.",
                    },
                    "content_chunks_enabled": {
                        "type": "boolean",
                        "description": "Also embed long content (1500+ chars) as chunk vectors, so semantic search finds facts in the body, not only in the summary (default false). Turning it on also queues existing long memories for chunking; turning it off deletes the chunks. When on, memory content (not only summaries) is sent to the embedding and rerank providers. Sending the stored value is a no-op. Needs the Qdrant vector store: refused on LanceDB. Where the deployment gates it by plan, turning it on also needs a plan with content chunks (feature_not_available) and a free slot under the plan's context cap (quota_exceeded); content_chunks_effective in the result says whether it is acted on.",
                    },
                    "user_facts_lane": {
                        "type": "boolean",
                        "description": "User facts lane (default false): recall also returns, under user_facts, a few memories about the user not in results: 'fact' rows and, where the deployment enables the mark, the caller's own rows of any type its judge model found to be about the user (their text is sent to it; then context owner or workspace owner/admin only). Not with a type filter or order='date'.",
                    },
                    "user_fact_mark": {
                        "type": "string",
                        "enum": ["auto", "off"],
                        "description": "'off': this context's memory text is not sent to the judge model for the user-fact mark, and the lane returns 'fact' rows only. 'auto' (default): the mark runs while user_facts_lane is on.",
                    },
                },
            },
        },
        {
            "name": "get_usage",
            "readOnly": True,
            "description": """Get the current workspace's usage against its effective limits (plan tier + addons), e.g. to check quota before bulk operations.

Returns: {status, plan, memories: {used, limit, percentage}, contexts: {used, limit}, members: {used, limit}, mcp_calls_per_day: {used, limit}, capacity_lock}. capacity_lock is null unless the workspace is over its Free capacity; then {over_memories, over_bytes, help, ...}, and search and saving answer capacity_locked until it is cleaned up.""",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
        # ====================================================================
        # Sleep Maintenance Observability (Issue #164)
        # ====================================================================
        {
            "name": "get_sleep_history",
            "readOnly": True,
            "description": """List recent Sleep Maintenance runs of a context: what each did, when. get_sleep_report(report_id) has the actions.

Returns: {status, reports: [{report_id, context_id, status, source, started_at, completed_at, memories_processed, edges_created, memories_merged, memories_promoted, llm_calls_made, llm_tokens_used, llm_call_failures, budget_limited_phases}], count}. llm_call_failures backs degraded / failed status; budget_limited_phases: {phase: skipped | cut}.""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Number of reports (default 10, max 50).",
                        "default": 10,
                    },
                    "source": {
                        "type": "string",
                        "enum": ["sleep", "analysis", "all"],
                        "description": "sleep = Sleep runs (default); analysis = Memory Analysis spend rows; all = both.",
                        "default": "sleep",
                    },
                },
            },
        },
        {
            "name": "get_sleep_report",
            "readOnly": True,
            "description": """Get one Sleep Maintenance run: per-phase results, cost tracking and its audit log of actions, a page at a time in id order. report_ids: get_sleep_history().

Returns: {status, report: {report_id, context_id, status, source, started_at, completed_at, memories_processed, edges_created, memories_merged, memories_promoted, llm_calls_made, llm_tokens_used, budget_limited_phases, memories_flagged, embedding_calls_made, error_message, edge_discovery_result, dedup_result, importance_result, consolidation_result, reindex_result}, actions: [{id, phase, action_type, memory_id, target_id, details, created_at}], action_count, actions_has_more, actions_next_cursor, note?}. action_count is the run's total; pass actions_next_cursor as actions_cursor for the next page. An action too large for the page has details_omitted instead of details. action_type: create_edge | merge | update_importance | promote | archive | apply_supersede | lane_pick | lane_evict | bundle_write | bundle_drop; details holds old/new values or similarity scores. note is set on an analysis report (source 'analysis'): Memory Analysis spend with no Sleep actions, nothing to roll back.""",
            "inputSchema": {
                "type": "object",
                "required": ["report_id"],
                "properties": {
                    "report_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Sleep report UUID (from get_sleep_history).",
                    },
                    "actions_limit": {
                        "type": "integer",
                        "description": "Actions per page, 1-200.",
                        "default": 50,
                    },
                    "actions_cursor": {
                        "type": "string",
                        "description": "actions_next_cursor from the previous page.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
            },
        },
        {
            "name": "rollback_sleep_run",
            "description": """Reverse every recorded action of a finished Sleep Maintenance run. DESTRUCTIVE — use with care. create_edge → edge deleted; merge / archive → memory restored and re-embedded; update_importance → previous value restored; promote → scope back to 'working'; apply_supersede → the applied link removed, its suggestion restored; lane_pick → old type back; lane_evict → left in place (lane_evictions_kept); lane_ask → an open question withdrawn; bundle_write → the topic bundle it wrote deleted, or the members it added removed.

Only for reports with status 'completed' or 'degraded' (a degraded run still executed real merges); the report is then marked 'rolled_back', so it cannot be rolled back twice. An analysis report (source 'analysis') has no Sleep actions and is refused with analysis_report. Editor role on the report's context.

Returns: {status, report_id, rollback_summary: {edges_deleted, merges_reversed, merges_unreversible, importance_restored, promotions_reversed, importance_kept, promotions_kept, archives_restored, chunks_requeued, points_requeued, supersede_links_reversed?, supersede_links_kept?, supersede_candidates_restored?, lane_picks_reversed?, lane_picks_kept?, lane_evictions_kept?, lane_questions_withdrawn?, lane_questions_kept?, lane_answers_kept?, bundles_reverted?, bundles_kept?, errors}}. importance_kept / promotions_kept count actions left standing by design (the memory was pinned with delivery_mode='always', forgotten, or removed since the run) — not errors. chunks_requeued / points_requeued count restored memories queued to rebuild their content chunks / their vector — not errors. merges_unreversible counts merges NOT reversed because a later writer changed or removed the edge; such a run returns error partial_rollback, and a rollback is complete only when it is 0. Re-embedding is best-effort — check rollback_summary.errors.""",
            "inputSchema": {
                "type": "object",
                "required": ["report_id"],
                "properties": {
                    "report_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Sleep report UUID to roll back (from get_sleep_history).",
                    },
                },
            },
        },
        {
            "name": "lane_questions",
            "description": """Sleep's questions about the user's own memories (experimental: the context's sleep_lane_questions). No answers: the open ones. Ask the user each as written; record only their own yes or no, never answer for them. answers with confirmed_by_user=true: yes retypes the memory to 'fact' (user facts lane, within its caps), no is never asked again. Own credential only.
Returns: {status, questions?: [{memory_id, question, about, asked_at, expires_at}], count?, answered?: [{memory_id, answer, status}], help?, context_{id, ...}}.""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts().",
                    },
                    "answers": {
                        "type": "array",
                        "maxItems": 10,
                        "items": {
                            "type": "object",
                            "required": ["memory_id", "answer"],
                            "properties": {
                                "memory_id": {"type": "string", "format": "uuid"},
                                "answer": {"type": "string", "enum": ["yes", "no"]},
                            },
                        },
                        "description": "The user's answers.",
                    },
                    "confirmed_by_user": {
                        "type": "boolean",
                        "description": "True only when the user gave each answer.",
                    },
                },
            },
        },
        {
            "name": "rollback_session",
            "description": """Undo writes in a context: one session's (session_id), or your own in a time window (since, until?; ≤ 7 days — for clients without a session id). DESTRUCTIVE — dry_run=true (the default) only lists the plan. Per memory: created → forgotten; updated → the values from before the first edit put back (a new version); forgotten → restored; at the plan's memory limit 'blocked' (status blocked once nothing else is left: free space, then call again). A memory changed since by someone else, merged by Sleep or a resource row is skipped with a cause. Your own writes only (same user or a linked account, same agent credential); a context owner may name any session. Editor role. ≤ 500 events (100 restores) per call: 'in_progress' with remaining > 0 → call again (same since and until); failed items are retried. Once complete, further calls are refused (already_rolled_back) until new writes land.
Returns: {status: dry_run|rolled_back|in_progress|blocked, session_id | since+until, events, remaining, rollback_id?, plan? {forget, restore, unforget, skip, blocked}, items? [{memory_id, kind, action, cause?, fields?}], blocked? {count, current, limit, remedies}, rollback_status?, summary? {forgotten, restored, skipped, blocked, failed, ...}, totals?, context_{id, ...}}. Errors: session_not_found, no_writes_in_window, already_rolled_back, partial_rollback (call again to retry the failed items).""",
            "inputSchema": {
                "type": "object",
                # #2121: session_id or since (exactly one, checked by the
                # handler); #2125: context_id may come from the URL default.
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "session_id": {
                        "type": "string",
                        "maxLength": 128,
                        "description": "The session whose writes to undo — the session_id remember / update_memory / forget returned.",
                    },
                    "since": {
                        "type": "string",
                        "description": "Instead of session_id: undo your own writes since then (ISO 8601, naive = UTC).",
                    },
                    "until": {
                        "type": "string",
                        "description": "Window end, exclusive (default now or your unfinished window's end).",
                    },
                    "dry_run": {
                        "type": "boolean",
                        "description": "true (default): list the plan, change nothing. false: roll back.",
                    },
                },
            },
        },
        # ====================================================================
        # Resource Management Tools (Issue #46)
        # ====================================================================
        {
            "name": "setup_resource",
            "description": """Create a public context plus a resource token in one atomic operation — the first step of a resource ingestion pipeline (then ingest_events). Owner or admin only, where the plan includes the `resources` feature; existing resources keep working without it.

Returns: {status, message, context_id, context_name, resource_id, token, token_id, warning}. token is shown ONCE — store it now.""",
            "inputSchema": {
                "type": "object",
                "required": ["name", "resource_id"],
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Context name: lowercase alphanumerics, hyphens, underscores; max 100 chars, e.g. 'ec-products'.",
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "Resource identifier, unique on this server (a slug another workspace's context uses also conflicts): lowercase alphanumerics, hyphens, underscores; max 255 chars, e.g. 'ec_products'.",
                    },
                    "display_name": {
                        "type": "string",
                        "description": "Human-readable display name for the context.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Token description, to identify its purpose.",
                    },
                    "quota_events_per_hour": {
                        "type": "integer",
                        "description": "Event ingestion quota per hour for the token (1-10000, default 1000).",
                    },
                },
            },
        },
        {
            "name": "setup_connector",
            "description": """Provision an ai-worker chat-ingest connector: a resource, a connector row and a connector-scoped resource token in one operation. Owner or admin only, where the plan includes the `connectors` feature; existing connectors keep working without it, and the max_connectors seat cap applies second.

Returns: {status, message, connector_id, connector_type, resource_id, resource_pk, token_id, token, quota_events_per_hour, idempotency_key_prefix, context_id, kmc_api_key}. token and kmc_api_key are shown ONCE — store them now. Connector event idempotency keys must start with idempotency_key_prefix.""",
            "inputSchema": {
                "type": "object",
                "required": ["connector_type", "resource_id"],
                "properties": {
                    "connector_type": {
                        "type": "string",
                        "enum": ["slack", "discord", "teams"],
                        "description": "Connector backend to provision.",
                    },
                    "resource_id": {
                        "type": "string",
                        "description": "Resource identifier, unique in the workspace: lowercase alphanumerics, hyphens, underscores; max 255 chars.",
                    },
                    "display_name": {
                        "type": "string",
                        "description": "Human-readable connector/resource label.",
                    },
                    "oauth_tokens": {
                        "type": "object",
                        "description": "OAuth token bundle; stored Fernet-encrypted.",
                    },
                    "pii_guardrail_config": {
                        "type": "object",
                        "description": "PII guardrail config for ai-worker pre-compile.",
                    },
                    "litellm_virtual_key_id": {
                        "type": "string",
                        "description": "LiteLLM virtual-key identifier for this connector.",
                    },
                    "virtual_key_valid_until": {
                        "type": "string",
                        "description": "ISO 8601 expiry for the LiteLLM virtual key.",
                    },
                    "quota_events_per_hour": {
                        "type": "integer",
                        "description": "Event ingestion quota per hour for the token (1-10000, default 1000).",
                    },
                    # Registration-flow params (Spec 2026-06-02). Read by the handler
                    # (resource.py handle_setup_connector) and forwarded to
                    # ConnectorProvisioningService — declared here so the strict
                    # additionalProperties:false policy (#990) does not forbid them.
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Existing write-target context UUID for ingested events.",
                    },
                    "auto_create_context_name": {
                        "type": "string",
                        "description": "Create a fresh private context with this name instead of passing context_id (max 100 chars).",
                    },
                    "llm_config": {
                        "type": "object",
                        "description": "BYO LLM config bundle; stored Fernet-encrypted.",
                    },
                    "channel_ids": {
                        "type": "array",
                        "description": "Ingest channel selection for the connector.",
                    },
                    "locale": {
                        "type": "string",
                        "description": "Worker pre-compile locale: 'en' or 'ja'. Common BCP-47 forms are normalized (ja-JP → ja); anything else is rejected.",
                    },
                    "external_team_id": {
                        "type": "string",
                        "description": "Platform team id (worker dispatch key; max 255 chars).",
                    },
                    "runtime": {
                        "type": "object",
                        "description": "Non-secret per-connector worker controls. Unknown fields and process network settings (Redis URL, ports) are rejected.",
                        "additionalProperties": False,
                        "properties": {
                            "buffer": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "ttl_seconds": {
                                        "type": "integer",
                                        "minimum": 1,
                                        "maximum": 86400,
                                    },
                                    "max_len": {
                                        "type": "integer",
                                        "minimum": 1,
                                    },
                                },
                            },
                            "flush": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "silence_seconds": {
                                        "type": "integer",
                                        "minimum": 0,
                                    },
                                    "volume_tokens": {
                                        "type": "integer",
                                        "minimum": 1,
                                    },
                                    "max_tracked_topics": {
                                        "type": "integer",
                                        "minimum": 1,
                                    },
                                },
                            },
                            "supervisor": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "tick_seconds": {
                                        "type": "number",
                                        "exclusiveMinimum": 0,
                                    },
                                    "shutdown_flush_timeout_seconds": {
                                        "type": "number",
                                        "exclusiveMinimum": 0,
                                    },
                                },
                            },
                            "lifecycle": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "deletion_mode": {
                                        "type": "string",
                                        "enum": ["forget", "redact"],
                                    },
                                    "redacted_summary": {
                                        "type": "string",
                                        "minLength": 1,
                                    },
                                    "dormant_summary": {
                                        "type": "string",
                                        "minLength": 1,
                                    },
                                },
                            },
                            "continuity": {
                                "type": "object",
                                "additionalProperties": False,
                                "properties": {
                                    "time_window_minutes": {
                                        "type": "integer",
                                        "minimum": 0,
                                    },
                                    "semantic_threshold": {
                                        "type": "number",
                                        "minimum": 0,
                                        "maximum": 1,
                                    },
                                    "semantic_check_enabled": {
                                        "type": "boolean",
                                    },
                                },
                            },
                            "vision_enabled": {"type": "boolean"},
                            "mention_answer_enabled": {"type": "boolean"},
                            "answer_relevance_threshold": {
                                "type": "number",
                                "minimum": 0,
                                "maximum": 1,
                            },
                            "answer_timeout_sec": {
                                "type": "number",
                                "exclusiveMinimum": 0,
                            },
                            "memory_link_template": {
                                "anyOf": [{"type": "string"}, {"type": "null"}],
                                "description": "http(s) URL template with exactly the {context_id} and {memory_id} placeholders. This schema is advisory; the server validates all runtime fields.",
                            },
                            "entity_extraction_enabled": {"type": "boolean"},
                            "entity_max": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 50,
                            },
                        },
                    },
                },
            },
        },
        {
            "name": "ingest_events",
            "description": """Batch-ingest resource events (upsert / delete): max 100 events per call, 100KB per payload. Triggers incremental indexing for every context bound to the resource. Session-authenticated (no resource token); for bulk imports (10k+ records) use the CLI or SDK.

Example: ingest_events(resource_id='ec_products', events=[{'op': 'upsert', 'doc_id': 'PROD-1', 'version': 1, 'payload': {'name': '...'}}, {'op': 'delete', 'doc_id': 'PROD-999'}])

Returns: {status, resource_id, created_count, failed_count, event_ids, errors: [{index, doc_id, error}]}. Partial success is possible — check failed_count / errors. Indexing is asynchronous; memories become searchable shortly after.""",
            "inputSchema": {
                "type": "object",
                "required": ["resource_id", "events"],
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": "Resource identifier. Must belong to your workspace.",
                    },
                    "events": {
                        "type": "array",
                        "description": "List of events to ingest (max 100).",
                        "items": {
                            "type": "object",
                            "required": ["op", "doc_id"],
                            "properties": {
                                "op": {
                                    "type": "string",
                                    "enum": ["upsert", "delete"],
                                    "description": "Operation type.",
                                },
                                "doc_id": {
                                    "type": "string",
                                    "description": (
                                        "Document identifier (stable across versions)."
                                    ),
                                },
                                "version": {
                                    "type": "integer",
                                    "description": "Document version: required for upsert; null on delete = all versions.",
                                },
                                "payload": {
                                    "type": "object",
                                    "description": "Document payload: required for upsert, null for delete. Max 100KB.",
                                },
                                "idempotency_key": {
                                    "type": "string",
                                    "description": "Deduplication key.",
                                },
                                "importance": {
                                    "type": "number",
                                    "description": (
                                        "Memory importance score (0.0-1.0, default 0.6)."
                                    ),
                                },
                                "event_metadata": {
                                    "type": "object",
                                    "description": "Metadata key-values (source, tenant, correlation_id, ...).",
                                },
                            },
                        },
                    },
                },
            },
        },
        {
            "name": "get_resource_impact",
            "readOnly": True,
            "description": """Get a resource's stats, to preview the blast radius before a schema change or another destructive resource operation.

Returns: {status, resource_id, token_count, memory_count, current_schema_version}.""",
            "inputSchema": {
                "type": "object",
                "required": ["resource_id"],
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": ("Resource identifier. Must belong to your workspace."),
                    },
                },
            },
        },
        {
            "name": "get_resource_schema",
            "readOnly": True,
            "description": """Get a resource's field schema: names, types, descriptions and classification. Omit schema_version for the latest. Errors to branch on: schema_not_found (none created yet), resource_not_found (run setup_resource first).

Returns: {status, resource_id, schema_version, field_definitions: [...], created_at}. field_definitions is the stored list of field-definition objects.""",
            "inputSchema": {
                "type": "object",
                "required": ["resource_id"],
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": ("Resource identifier. Must belong to your workspace."),
                    },
                    "schema_version": {
                        "type": "integer",
                        "description": ("Schema version to retrieve (default: latest)."),
                    },
                },
            },
        },
        {
            "name": "list_resource_tokens",
            "readOnly": True,
            "description": """List the workspace's resource tokens (owner or admin only). Metadata only — plaintext tokens are never returned.

Returns: {status, tokens: [{id, resource_id, description, quota_events_per_hour, is_active, created_at, last_used_at}], total, limit, offset}.""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "resource_id": {
                        "type": "string",
                        "description": "Only tokens of this resource (must belong to your workspace).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": ("Number of tokens per page (1-100, default: 50)."),
                    },
                    "offset": {
                        "type": "integer",
                        "description": ("Starting offset for pagination (default: 0)."),
                    },
                    "include_revoked": {
                        "type": "boolean",
                        "description": ("Include revoked tokens in results (default: true)."),
                    },
                },
            },
        },
        # ====================================================================
        # Memory Analysis Tools (Issue #496)
        # ====================================================================
        {
            "name": "analyze_context",
            "description": """Start a Memory Analysis run on a context, or preview its cost with dry_run=true. The run clusters memories into labelled themes; read them with get_analysis / get_cluster or a cluster-scoped recall.

Requires the workspace owner role, a plan that includes `memory_analysis`, an enabled OpenAI BYOK key and remaining daily quota (quota_exceeded names the limit and resets_at). dry_run=true passes the same gates but creates nothing. After starting a run, poll get_analysis(run_id) until finished_at is set.

Returns (dry_run=true): {status, dry_run, memory_count, cluster_count_estimate, estimated_cost_cents, model_id, breakdown: {input_tokens, output_tokens, calls}}. estimated_cost_cents is null when the model has no configured price (unavailable, not zero) and absent when the deployment disables cost display.
Returns (dry_run=false): {status, run_id, started_at} — here status is the run's own status, not 'success'.""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID (must belong to your workspace).",
                    },
                    "from": {
                        "type": "string",
                        "description": "ISO 8601 lower bound on memory created_at.",
                    },
                    "to": {
                        "type": "string",
                        "description": "ISO 8601 upper bound on memory created_at.",
                    },
                    "types": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Only these memory types.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Only memories with these tags.",
                    },
                    "min_importance": {
                        "type": "number",
                        "description": "Importance floor (0.0-1.0).",
                    },
                    # model_id (an internal ``llm_pricing.id`` integer PK) was
                    # removed from the public MCP surface in #990: it leaked an
                    # internal DB key and was unusable without it. The run always
                    # uses the server-default model. A stable, per-workspace
                    # model selector is planned for v1.5
                    # (Workspace.analysis_default_model_id; see
                    # services/analysis/orchestrator.py).
                    "dry_run": {
                        "type": "boolean",
                        "description": "true returns the cost estimate without starting a run (default: false).",
                    },
                },
            },
        },
        {
            "name": "get_analysis",
            "readOnly": True,
            "description": """Fetch one analysis run by id. Unknown ids and runs in another workspace both return error run_not_found (existence is not leaked). Poll until finished_at is set.

Returns: {status, run_id, workspace_id, context_id, triggered_by, started_at, finished_at, input_count, cost_estimated_cents, cost_actual_cents, error, cancellation_reason}. The cost_* keys are absent when the deployment disables cost display.""",
            "inputSchema": {
                "type": "object",
                "required": ["run_id"],
                "properties": {
                    "run_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Analysis run UUID (from analyze_context).",
                    },
                },
            },
        },
        {
            "name": "list_analyses",
            "readOnly": True,
            "description": """List a context's analysis runs, newest first. Cursor-paginated: pass next_cursor as cursor until it is null.

Returns: {status, items: [{run_id, workspace_id, context_id, status, triggered_by, started_at, finished_at, input_count, cost_estimated_cents, cost_actual_cents, error, error_truncated?, cancellation_reason}], next_cursor}. error is a 300-character preview (error_truncated: true when cut; get_analysis has it whole). A page stops at 20,000 characters. The cost_* keys are absent when the deployment disables cost display.""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Page size (1-100, default 20).",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "Pagination cursor: a previous response's next_cursor.",
                    },
                },
            },
        },
        {
            "name": "get_active_analysis",
            "readOnly": True,
            "description": """Get a context's most recent succeeded analysis run, or error no_succeeded_run when it has none yet.

Returns: {status, run_id, workspace_id, context_id, triggered_by, started_at, finished_at, input_count, cost_estimated_cents, cost_actual_cents, error, cancellation_reason}. The cost_* keys are absent when the deployment disables cost display.""",
            "inputSchema": {
                "type": "object",
                "required": [],
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID.",
                    },
                },
            },
        },
        {
            "name": "get_cluster",
            "readOnly": True,
            "description": """Drill into one cluster of an analysis run: its label, up to 5 representative memories, and a paginated list of all member memories (Layers 1-2). For semantic search inside the cluster, call recall with filters={'analysis_cluster': {'run_id': ..., 'cluster_index': ...}}.

Returns: {status, run_id, cluster_index, cluster_id, label, description, count, label_confidence, centroid_2d, property_stats: {avg_importance}, representatives: [{memory_id, summary, tags, importance}], memories: [{memory_id, summary, tags, importance}], next_cursor}. Paginate memories by passing next_cursor as cursor.""",
            "inputSchema": {
                "type": "object",
                "required": ["run_id", "cluster_index"],
                "properties": {
                    "run_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Analysis run UUID.",
                    },
                    "cluster_index": {
                        "type": "integer",
                        "description": "Zero-based index of the cluster within the run (stable across calls).",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Memories per page (1-100, default 25).",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "Pagination cursor: a previous response's next_cursor.",
                    },
                },
            },
        },
        # ====================================================================
        # Issue #485: Platform-managed file storage (Cloudflare R2)
        # ====================================================================
        {
            "name": "init_file_upload",
            "description": """Reserve storage quota and get a presigned PUT URL for a file upload (max 100 MiB; the workspace storage limit is enforced). Compute the sha256 first: if the workspace already holds a file with that sha256, a conflict error names its file_id — reuse it.

Returns: {status, file_id, upload_url, expires_at}. Next: PUT the bytes to upload_url, then call complete_file_upload(file_id).""",
            "inputSchema": {
                "type": "object",
                "required": ["filename", "content_type", "size_bytes", "sha256"],
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Original filename (used for Content-Disposition on download).",
                    },
                    "content_type": {
                        "type": "string",
                        "description": "MIME type (e.g. 'application/pdf').",
                    },
                    "size_bytes": {
                        "type": "integer",
                        "description": "Total bytes the client will PUT (max 100 MiB).",
                    },
                    "sha256": {
                        "type": "string",
                        "description": "Lower-case hex sha256 of the bytes the client will PUT.",
                    },
                    "context_id": {
                        "type": "string",
                        "description": "Bind the file to a context (needs write access to it); later read / download / list / delete access follows that context's ACL. Omit for a workspace-scoped file readable by any viewer.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Workspace to act in; defaults to the session's. A workspace-scoped API key reaches only its own workspace.",
                    },
                },
            },
        },
        {
            "name": "complete_file_upload",
            "description": """Finalize an upload after the bytes were PUT to the init_file_upload URL: the server verifies the stored object against the declared sha256 and size, then marks the file uploaded. Idempotent for an already-uploaded file with the same sha256.

Returns: {status, file_id, scan_status, size_bytes, sha256}. scan_status "pending": the file is being scanned for malware and cannot be downloaded yet.""",
            "inputSchema": {
                "type": "object",
                "required": ["file_id", "sha256"],
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "UUID returned by init_file_upload.",
                    },
                    "sha256": {
                        "type": "string",
                        "description": "Lower-case hex sha256 of the bytes uploaded.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Workspace to act in; defaults to the session's. A workspace-scoped API key reaches only its own workspace.",
                    },
                },
            },
        },
        {
            "name": "get_file_download_url",
            "description": """Get a short-lived presigned GET URL for an uploaded file; the original filename is kept on save (Content-Disposition).

Returns: {status, download_url}. Refusals: file_scan_pending (the malware scan has not finished; retry after retry_after_seconds), file_blocked (the scan blocked the file).""",
            "inputSchema": {
                "type": "object",
                "required": ["file_id"],
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "UUID of a file whose upload was completed.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Workspace to act in; defaults to the session's. A workspace-scoped API key reaches only its own workspace.",
                    },
                },
            },
            "readOnly": True,
        },
        {
            "name": "delete_file",
            "description": """Soft-delete a file. Its storage quota is released immediately; the stored binary is removed about 7 days later.

Returns: {status, file_id, deleted}.""",
            "inputSchema": {
                "type": "object",
                "required": ["file_id"],
                "properties": {
                    "file_id": {
                        "type": "string",
                        "description": "UUID of the file to soft-delete.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Workspace to act in; defaults to the session's. A workspace-scoped API key reaches only its own workspace.",
                    },
                },
            },
        },
        {
            "name": "list_files",
            "description": """List uploaded, non-deleted files you can access in the workspace, newest first.

Returns: {status, files: [{id, context_id, filename, content_type, size_bytes, sha256, status, scan_status, created_at, uploaded_at}], count, has_more, next_cursor}. scan_status: unscanned | pending | clean | infected | error (infected and error are blocked). has_more: pass next_cursor as cursor for the next page.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Files per page, 1-100 (default 50).",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page.",
                    },
                    "workspace_id": {
                        "type": "string",
                        "description": "Workspace to act in; defaults to the session's. A workspace-scoped API key reaches only its own workspace.",
                    },
                },
            },
            "readOnly": True,
        },
        {
            "name": "feedback",
            "description": """Optional: record whether a recalled memory was useful for a query; the ranking learns which results were on target. Append-only: repeated or contradicting signals are kept as a time series. Feedback is not a memory: never embedded, never returned by recall().

Returns: {status, feedback_id, memory_id, helpful}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID (the recalled memory's context).",
                    },
                    "memory_id": {
                        "type": "string",
                        "description": "UUID of the recalled memory being rated.",
                    },
                    "helpful": {
                        "type": "boolean",
                        "description": "true if the memory was useful for the query.",
                    },
                    "query": {
                        "type": "string",
                        "description": "The recall query this feedback is about, stored with it (max 1024 chars).",
                    },
                    "note": {
                        "type": "string",
                        "description": "Free-text note, e.g. why the result was wrong (max 2000 chars).",
                    },
                },
                "required": ["memory_id", "helpful"],
            },
        },
        {
            "name": "guide",
            "readOnly": True,
            "description": """The manual for these tools, on demand: how to read a response, when to pick one tool over its neighbour, the write rules. Pass tool names ("recall", "remember") or sections ("recall.reading-results"); guide(["index"]) lists every topic. Read once per session — the text is static.
Returns: {status, topics: [{topic, text}], unknown?, hint?}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "topics": {
                        "type": "array",
                        "items": {"type": "string"},
                        "minItems": 1,
                        "maxItems": 20,
                        "description": "Tool names or '<tool>.<section>' topics; ['index'] (the default) lists them all.",
                    },
                },
            },
        },
        {
            "name": "describe_tools",
            "readOnly": True,
            "description": """List the tools this URL's tools/list left out, or return their full schemas. Call it when a task needs Sleep, analyses, files, edges, secrets, resources or the agent control plane: it tells you what exists and which URL lists it — most clients let you call listed tools only, so the user reconnects with ?profile=full or ?add_tools=a,b.
Without names: {status, tools: [{name, title, summary}], count, listed, url, url_error?, hint}. With names: {status, definitions: [<complete tool definitions>], unknown?, url, url_error?}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "maxItems": 20,
                        "description": "Tool names whose complete definitions (inputSchema, annotations) to return.",
                    },
                    "query": {
                        "type": "string",
                        "description": "Case-insensitive substring to narrow the hidden-tool list by name, title or summary.",
                    },
                },
            },
        },
        {
            "name": "list",
            "readOnly": True,
            "description": """List a context's live memories that match exact filters — every match, no ranking, stable pages, e.g. {"type": "task", "details.status": "open"}. recall() is for meaning.
Returns: {status, memories: [{memory_id, summary, type, importance, scope, tags, delivery_mode, source_type, source_ref, created_at, updated_at, version, observed_at?, observed_weekday?, event_start?, event_end?, event_weekday?, details?}], count, total, has_more, next_cursor, order_by, direction, truncated?, details_omitted?, context_{id, name, display_name, is_private, is_locked}}.
Manual: guide(["list"]).""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "filters": {
                        "type": "object",
                        "description": 'Exact, ANDed: type, scope, source_type, delivery_mode, tags (+ tags_match any|all, tags_normalize) or tag_groups, importance {gte|lte|gt|lt}, created_/updated_/observed_after/before, event_after/before, source_uri_prefix, source_ref, trust_tier=\'trusted\', details.<key> (scalar, same JSON type: 2 is not "2"). near/within: recall_nearby, outside the core profile (describe_tools(["recall_nearby"])).',
                    },
                    "order_by": {
                        "type": "string",
                        "enum": [
                            "updated_at",
                            "created_at",
                            "importance",
                            "observed_at",
                            "event_start",
                        ],
                        "description": "Sort key (default updated_at; a never-edited memory sorts by created_at; observed_at / event_start put memories without one last). id breaks ties.",
                    },
                    "direction": {
                        "type": "string",
                        "enum": ["asc", "desc"],
                        "description": "Sort direction (default desc).",
                    },
                    "include_details": {
                        "type": "boolean",
                        "description": "Add each memory's details (default false; dropped first when the reply exceeds max_chars).",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Memories per page (default 50).",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "changes_since",
            "readOnly": True,
            "description": """List what changed in a context since a time, oldest first: created, updated, superseded (superseded_by = the later memory that updates it), forgotten (a forgotten memory's events omit summary), restored. A deterministic log, not a search — for session start. session_id: only that session's writes; by_me: only yours.
Returns: {status, changes: [{memory_id, kind, at, summary?, superseded_by?}], count, has_more, next_cursor, since, until, session_id?, by_me?, truncated?, context_{id, name, display_name, is_private, is_locked}}.
Manual: guide(["changes_since"]).""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "since": {
                        "type": "string",
                        "description": "Inclusive start: ISO 8601 (naive = UTC) or '<N>d' (N days back).",
                    },
                    "until": {
                        "type": "string",
                        "description": "Exclusive end, same forms. Omit for 'until now'.",
                    },
                    "kinds": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["created", "updated", "superseded", "forgotten", "restored"],
                        },
                        "description": "Kinds to include (default all); superseded excludes session_id and by_me.",
                    },
                    "session_id": {
                        "type": "string",
                        "maxLength": 128,
                        "description": "Only this session's writes (a session_id a write returned).",
                    },
                    "by_me": {
                        "type": "boolean",
                        "description": "true: only your own writes (same user or a linked account, same agent credential), in any session.",
                    },
                    "include_turns": {
                        "type": "boolean",
                        "description": "Include stored turns.",
                    },
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 100,
                        "description": "Changes per page (default 50).",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
                "required": ["since"],
            },
        },
        {
            "name": "bootstrap",
            "readOnly": True,
            "description": """Start a session on one context in ONE call: the context block, guardrails, pinned memories, upcoming Time Memories and changes since a time; fail-soft per component (degraded: true when one failed). Deterministic (no recall).
context_id unknown? Call list_contexts() first; omit it only when the connection has a default context.
format="index": pointer rows — pinned keeps its text; guardrails.items, upcoming.results and changes.changes carry {memory_id, summary, summary_cut?, …}.
Returns: {status, notices?, format?, degraded, context, instructions?, guardrails?, components: {pinned, upcoming, changes}, since, generated_at, context_summary_omitted?, plan_headroom?, context_{id, name, display_name, is_private, is_locked}}.
Manual: guide(["bootstrap"]).""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context UUID from list_contexts(). Do NOT guess or fabricate IDs.",
                    },
                    "since": {
                        "type": "string",
                        "description": "Start of the changes window: ISO 8601 (naive = UTC) or '<N>d' for N days back, '0d' to '999d' (default '7d').",
                    },
                    "include": {
                        "type": "array",
                        "items": {"type": "string", "enum": ["pinned", "upcoming", "changes"]},
                        "description": "Components to compose (default all three).",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": 'Response budget in characters, not tokens (default 20000; 2000-9999 selects format="index").',
                    },
                    "format": {
                        "type": "string",
                        "enum": ["full", "index"],
                        "description": "full, or index (pointer rows, above).",
                    },
                    "include_turns": {
                        "type": "boolean",
                        "description": "Include stored turns.",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "set_state",
            "description": """Upsert ephemeral agent run-state at (context_id, key): the current task, step, scratch flags. For transient state, NOT durable knowledge — use remember() for knowledge. State is not a memory: never embedded, never returned by recall().

Returns: {status, key}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID (state is scoped to this context).",
                    },
                    "key": {
                        "type": "string",
                        "description": "State key (max 255 chars). Re-using a key overwrites its value.",
                    },
                    "value": {
                        "description": "Any JSON value to store (object, array, string, number or boolean), at most 16384 characters as compact JSON.",
                    },
                    "ttl_seconds": {
                        "type": "integer",
                        "description": "TTL in seconds, clamped to 2592000 (30 days). Omit for no expiry.",
                    },
                },
                "required": ["key", "value"],
            },
        },
        {
            "name": "get_state",
            "readOnly": True,
            "description": """Read ephemeral agent run-state (see set_state). Pass key for one value; omit it to list the context's live entries, a page at a time in key order. Expired entries are never returned.

Returns (with key): {status, key, value, found}. found is false (value null) when the key is absent or expired — not an error.
Returns (without key): {status, states: {key: value, ...}, count, has_more, next_cursor, omitted_keys?}. An empty states object with count 0 is a normal success. has_more: pass next_cursor as cursor for the next page. omitted_keys: values too large for this reply — read each with key.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID.",
                    },
                    "key": {
                        "type": "string",
                        "description": "Omit to list the live entries of the context.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "List mode: entries per page, 1-200.",
                        "default": 50,
                    },
                    "cursor": {
                        "type": "string",
                        "description": "List mode: next_cursor from the previous page.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "List mode: response budget in characters, not tokens (default 20000).",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "record_measurement",
            "description": """Append one numeric observation to a metric's series (weight, revenue, reps, ...). For raw numbers, NOT prose — use remember() for notes such as 'hit goal weight'. Append-only: nothing is upserted. Measurements are not memories: never embedded, never returned by recall(), never touched by Sleep consolidation. Read them back with recall_series.

Returns: {status, measurement_id, metric, measured_at, value, unit}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID (the series is scoped to this context).",
                    },
                    "metric": {
                        "type": "string",
                        "description": "Series name, e.g. 'weight_kg' (max 64 chars). Reuse the exact name to extend a series.",
                    },
                    "value": {
                        "anyOf": [{"type": "number"}, {"type": "string"}],
                        "description": "The observed value: a finite number (NaN / inf rejected). Numeric strings are coerced — prefer a number.",
                    },
                    "measured_at": {
                        "type": "string",
                        "description": "ISO 8601 observation time (naive = UTC). Default: now. Pass it to backdate imports.",
                    },
                    "unit": {
                        "type": "string",
                        "description": "Display unit, e.g. 'kg' (max 32 chars).",
                    },
                    "details": {
                        "type": "object",
                        "description": "JSON metadata (device, source, notes).",
                    },
                },
                "required": ["metric", "value"],
            },
        },
        {
            "name": "recall_series",
            "readOnly": True,
            "description": """Read one metric's measurement series (see record_measurement), bucketed by period and aggregated per bucket. A deterministic query, not search. Empty buckets are omitted. Default window: the last 30 days; max 365 days per call.

Returns: {status, metric, period, agg, series: [{bucket, value, count}], count}. bucket is the ISO start of the period; count is the number of observations in it.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID.",
                    },
                    "metric": {
                        "type": "string",
                        "description": "Series name as passed to record_measurement (max 64 chars).",
                    },
                    "period": {
                        "type": "string",
                        "enum": ["day", "week", "month"],
                        "description": "Bucket size (default 'day').",
                    },
                    "agg": {
                        "type": "string",
                        "enum": ["avg", "min", "max", "sum", "count", "last"],
                        "description": "Per-bucket aggregate (default 'avg'). 'last' = most recent value in the bucket.",
                    },
                    "start": {
                        "type": "string",
                        "description": "ISO 8601 window start, inclusive (default: end - 30 days). Naive = UTC, and buckets align to UTC boundaries (a local day may span two); an offset such as +09:00 is normalized.",
                    },
                    "end": {
                        "type": "string",
                        "description": "ISO 8601 window end, exclusive (default: now). Naive = UTC.",
                    },
                },
                "required": ["metric"],
            },
        },
        {
            "name": "list_measurement_metrics",
            "readOnly": True,
            "description": """List the metrics recorded in a context (see record_measurement): one row per exact (metric, unit) pair, sorted by metric then unit, unitless (unit null) first. Units are never merged or converted. count and the latest value cover the observations the caller can read.

Returns: {status, metrics: [{metric, unit, count, latest_value, latest_measured_at}], count, has_more, next_cursor}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Observations of memories with these tags now (exact).",
                    },
                    "tags_match": {
                        "type": "string",
                        "enum": ["any", "all"],
                        "description": "Default 'any'.",
                    },
                    "tag_groups": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "string"}},
                        "description": "Instead of tags: [[A,B],[C]] = (A or B) and C.",
                    },
                    "source_ref": {
                        "type": "string",
                        "description": "Observations of memories with this source_ref, or 'unknown'.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Default 50, max 100.",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page, same context and filters.",
                    },
                },
                "required": [],
            },
        },
        {
            "name": "list_measurements",
            "readOnly": True,
            "description": """List single observations, newest first (equal times by descending id); recall_series aggregates instead. Without filters it pages through every retained observation the caller can read. memory_id names the memory one was stored with (null: standalone); while that memory is in the trash it is not listed. details are not returned.

Returns: {status, measurements: [{id, metric, value, unit, measured_at, memory_id}], count, has_more, next_cursor}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Target context UUID.",
                    },
                    "metric": {
                        "type": "string",
                        "description": "Exact series name.",
                    },
                    "unit_mode": {
                        "type": "string",
                        "enum": ["all", "unitless", "exact"],
                        "description": "Default 'exact' with unit, else 'all'. 'unitless' = recorded without a unit.",
                    },
                    "unit": {
                        "type": "string",
                        "description": "Exact unit as recorded (case-sensitive, no conversion).",
                    },
                    "start": {
                        "type": "string",
                        "description": "ISO 8601, inclusive; naive = UTC.",
                    },
                    "end": {
                        "type": "string",
                        "description": "ISO 8601, exclusive; naive = UTC.",
                    },
                    "tags": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Observations of memories with these tags now (exact, max 50); never a standalone one.",
                    },
                    "tags_match": {
                        "type": "string",
                        "enum": ["any", "all"],
                        "description": "Default 'any'.",
                    },
                    "tag_groups": {
                        "type": "array",
                        "items": {"type": "array", "items": {"type": "string"}},
                        "description": "Instead of tags: [[A,B],[C]] = (A or B) and C.",
                    },
                    "source_ref": {
                        "type": "string",
                        "description": "Observations of memories with this source_ref, or 'unknown'.",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Default 50, max 100.",
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page, same context and filters.",
                    },
                },
                "required": [],
            },
        },
        # Issue #1274 (RFC-0002 P0-1): Agent Registry — owner/admin-gated CRUD
        # over the workspace-scoped agents table. Agents are resources, not
        # principals: enforcement attaches to member keys in P0-2.
        {
            "name": "register_agent",
            "description": """Register an AI agent in the workspace Agent Registry (owner/admin only): an entry that anchors context bindings, agent-bound credentials, bootstrap and audit correlation. It is a resource, NOT a principal — it never authenticates by itself. New agents start with status='active' and enforcement_mode='enforce'.

Returns: {status, agent: {id, name, status, enforcement_mode, ...}}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Workspace-unique agent name (max 255 chars).",
                    },
                    "description": {
                        "type": "string",
                        "description": "Free-text description (max 10000 chars).",
                    },
                    "framework": {
                        "type": "string",
                        "description": "Framework tag, e.g. 'claude-code', 'langgraph' (max 100 chars).",
                    },
                    "environment": {
                        "type": "string",
                        "description": "Deployment environment, e.g. 'production', 'staging' (max 100 chars).",
                    },
                    "version": {
                        "type": "string",
                        "description": "Agent build / prompt version (max 100 chars).",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "list_agents",
            "readOnly": True,
            "description": """List the workspace's registered agents, newest first (owner/admin only), with status (active | suspended | retired) and enforcement_mode (shadow | enforce).

Returns: {status, agents: [...], count, total_available, has_more, next_cursor}. description is a 200-character preview (description_truncated: true when cut; get_agent has it whole). has_more: pass next_cursor as cursor.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "description": "Agents per page, 1-100.",
                        "default": 50,
                    },
                    "cursor": {
                        "type": "string",
                        "description": "next_cursor from the previous page.",
                    },
                },
            },
        },
        {
            "name": "get_agent",
            "readOnly": True,
            "description": """Fetch one registered agent by id (owner/admin only).

Returns: {status, agent: {id, name, status, enforcement_mode, ...}}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID from register_agent/list_agents.",
                    },
                },
                "required": ["agent_id"],
            },
        },
        {
            "name": "update_agent",
            "description": """Update a registered agent, including lifecycle transitions (owner/admin only). status is the fail-closed kill switch: every key bound to a 'suspended' or 'retired' agent is rejected. enforcement_mode 'enforce' → 'shadow' is an audited privilege-widening event: bindings are then only logged, not enforced.

Returns: {status, agent, changed: [field, ...]}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID to update.",
                    },
                    "name": {
                        "type": "string",
                        "description": "New workspace-unique name (max 255 chars).",
                    },
                    "description": {
                        "type": "string",
                        "description": "New description; null clears it (max 10000 chars).",
                    },
                    "framework": {
                        "type": "string",
                        "description": "New framework tag; null clears it (max 100 chars).",
                    },
                    "environment": {
                        "type": "string",
                        "description": "New environment; null clears it (max 100 chars).",
                    },
                    "version": {
                        "type": "string",
                        "description": "New version; null clears it (max 100 chars).",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["active", "suspended", "retired"],
                        "description": "Lifecycle kill switch: keys bound to a suspended / retired agent are rejected.",
                    },
                    "enforcement_mode": {
                        "type": "string",
                        "enum": ["shadow", "enforce"],
                        "description": "'enforce', or 'shadow' (bindings only logged).",
                    },
                },
                "required": ["agent_id"],
            },
        },
        {
            "name": "delete_agent",
            "description": """Permanently delete an agent (owner/admin only). The delete cascades to every API key bound to it. For operational retirement prefer update_agent(status='retired').

Returns: {status, deleted, agent_id}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID to delete.",
                    },
                },
                "required": ["agent_id"],
            },
        },
        # Issue #1275 (RFC-0002 P0-2): subtractive context bindings for
        # registered agents. A binding can only REMOVE access the underlying
        # member credential already has — never grant.
        {
            "name": "bind_agent_context",
            "description": """Bind an agent to a context (owner/admin only). A binding is purely subtractive: the effective permission is the existing RBAC decision ∩ the binding (can_read gates reads, write_policy gates writes). Under enforcement_mode='enforce' a context WITHOUT a binding is denied for the agent; under 'shadow' violations are only logged.

Returns: {status, binding: {id, context_id, can_read, write_policy, is_default, ...}}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID from register_agent/list_agents.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Context to bind (must belong to the agent's workspace).",
                    },
                    "can_read": {
                        "type": "boolean",
                        "description": "Whether the agent may read this context (default: true).",
                    },
                    "write_policy": {
                        "type": "string",
                        "enum": ["deny", "direct"],
                        "description": "Write gate: 'deny' (default) or 'direct'.",
                    },
                    "is_default": {
                        "type": "boolean",
                        "description": "Make this the agent's bootstrap default binding (max one per agent).",
                    },
                    "allowed_memory_types": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Memory types this binding may read: omit / null = all, [] = deny all. Enforced in enforce mode; shadow mode only records would_deny.",
                    },
                    "allowed_source_types": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "source_type values this binding may read: omit / null = all, [] = deny all. Enforced like allowed_memory_types.",
                    },
                },
                "required": ["agent_id", "context_id"],
            },
        },
        {
            "name": "list_agent_bindings",
            "readOnly": True,
            "description": """List an agent's context bindings (owner/admin only).

Returns: {status, bindings: [...], count}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID.",
                    },
                },
                "required": ["agent_id"],
            },
        },
        {
            "name": "update_agent_binding",
            "description": """Update a binding's scoping fields (owner/admin only); see bind_agent_context for their meaning. context_id is immutable — unbind and re-bind to re-target. Changes are audited with old → new values.

Returns: {status, binding, changed: [field, ...]}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID.",
                    },
                    "binding_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Binding UUID from list_agent_bindings.",
                    },
                    "can_read": {
                        "type": "boolean",
                        "description": "Whether the agent may read this context.",
                    },
                    "write_policy": {
                        "type": "string",
                        "enum": ["deny", "direct"],
                        "description": "Write gate: 'deny' or 'direct'.",
                    },
                    "is_default": {
                        "type": "boolean",
                        "description": "Make this the agent's bootstrap default binding.",
                    },
                    "allowed_memory_types": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Readable memory types: null = all, [] = deny all.",
                    },
                    "allowed_source_types": {
                        "type": ["array", "null"],
                        "items": {"type": "string"},
                        "description": "Readable source types: null = all, [] = deny all.",
                    },
                },
                "required": ["agent_id", "binding_id"],
            },
        },
        {
            "name": "unbind_agent_context",
            "description": """Delete a binding (owner/admin only). Under enforcement_mode='enforce' the agent's requests against that context are denied afterwards (uniform context_not_found).

Returns: {status, deleted, binding_id}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID.",
                    },
                    "binding_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Binding UUID to delete.",
                    },
                },
                "required": ["agent_id", "binding_id"],
            },
        },
        # Issue #1276 (RFC-0002 P0-3): session-start bootstrap composition.
        {
            "name": "get_agent_bootstrap",
            "readOnly": True,
            "description": """Rehydrate an agent's working state at session start in ONE call: context info + pinned memories + a trusted-only recall (only when query is given) + upcoming time memories + agent state, each bounded and filtered like its standalone tool. Components are fail-soft: a failing one reports {status: error} while the rest return, with top-level degraded: true.

Returns: {status, degraded, agent, context, instructions, components: {pinned, recall, upcoming, state, policy}, correlation, generated_at}. recall.results are recall's verbosity="full" items without supersede_candidate or observed_weekday / event_weekday (an empty context_summary, tags, superseded_by or contradicts is absent). The reply is held to max_chars: context_summary goes first (context_summary_omitted: true), then pinned / recall / upcoming items from the end, each such component flagged truncated: true. state is a get_state page (has_more, next_cursor).""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Agent UUID from the registry.",
                    },
                    "context_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Defaults to the agent's default binding.",
                    },
                    "session_id": {
                        "type": "string",
                        "description": "Opaque correlation id (max 128 chars, [A-Za-z0-9._-]).",
                    },
                    "query": {
                        "type": "string",
                        "description": "Enables the trusted-only recall component (max 1024 chars); omit to skip recall.",
                    },
                    "recall_k": {
                        "type": "integer",
                        "description": "Validated like recall's k.",
                    },
                    "pinned_cap": {
                        "type": "integer",
                        "description": "Clamped like load_pinned's cap (1-1000).",
                        "default": 20,
                    },
                    "upcoming_until": {
                        "type": "string",
                        "description": "ISO upper bound for upcoming time memories ('from' is always now).",
                    },
                    "include": {
                        "type": "array",
                        "items": {
                            "type": "string",
                            "enum": ["pinned", "recall", "upcoming", "state", "policy"],
                        },
                        "description": "Component selector; default all.",
                    },
                    "recall_evaluation": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "seed": {
                                "type": "integer",
                                "description": "Signed 64-bit deterministic evaluation seed.",
                            },
                            "exploration_floor": {
                                "type": "number",
                                "minimum": 0,
                                "maximum": 1,
                                "description": "Required marginal inclusion-probability floor.",
                            },
                            "candidate_pool_k": {
                                "type": "integer",
                                "minimum": 1,
                                "maximum": 100,
                                "description": "Bound for the authorized trusted candidate pool.",
                            },
                        },
                        "required": ["seed", "exploration_floor", "candidate_pool_k"],
                        "description": "Evaluation-only selection evidence policy; requires query and the recall component.",
                    },
                    "max_chars": {
                        "type": "integer",
                        "minimum": 10000,
                        "maximum": 100000,
                        "description": "Response budget in characters, not tokens (default 20000).",
                    },
                },
                "required": ["agent_id"],
            },
        },
        # Issue #1128: zero-knowledge secret store. The server stores opaque age
        # ciphertext + public recipient keys only and NEVER decrypts. Encryption
        # and decryption happen client-side (the `kagura secret` CLI / SDK).
        {
            "name": "secret_register_pubkey",
            "description": """Register YOUR age recipient public key so secrets can be shared with you. Generate the key pair locally (age-keygen) and register ONLY the public recipient (age1...). SECURITY: never send a private key (AGE-SECRET-KEY-...) anywhere. The key starts pending until a workspace owner approves it.

Returns: {status, pubkey_id, fingerprint, status: 'pending'}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "pubkey": {
                        "type": "string",
                        "description": "Your age recipient public key (age1…). Public, safe to share.",
                    },
                    "label": {
                        "type": "string",
                        "description": "Friendly label, e.g. 'laptop', 'ci-runner'.",
                    },
                },
                "required": ["pubkey"],
            },
        },
        {
            "name": "secret_put",
            "description": """Store an age-encrypted secret and grant recipients (owner/admin). The server only ever receives OPAQUE CIPHERTEXT: encrypt client-side first (age -r <recipient> ...) to exactly the granted recipients. NEVER pass a plaintext value. recipients_snapshot must match grant_pubkey_ids exactly, and every grant target must be an approved pubkey. An existing name gets a new version; its grants not listed in grant_pubkey_ids are revoked.

Returns: {status, name, version_number, status, rotation_needed}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Secret name, e.g. 'cloudflare/api-token'.",
                    },
                    "ciphertext": {
                        "type": "string",
                        "description": "Armored age ciphertext. Opaque to the server; never plaintext.",
                    },
                    "recipients_snapshot": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Fingerprints the ciphertext was encrypted to (must match grants).",
                    },
                    "grant_pubkey_ids": {
                        "type": "array",
                        "items": {"type": "string", "format": "uuid"},
                        "description": "Recipient pubkey ids to grant (must be approved/active).",
                    },
                },
                "required": ["name", "ciphertext", "recipients_snapshot", "grant_pubkey_ids"],
            },
        },
        {
            "name": "secret_get",
            "description": """Fetch an age-encrypted secret you have been granted. Returns OPAQUE CIPHERTEXT — decrypt it locally (age -d -i <key>); the server holds no key. Default-deny: you need an active grant via an approved pubkey. Every fetch is written to a tamper-evident audit log first.

Returns: {status, name, version_number, alg, ciphertext, recipients_snapshot, rotation_needed}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Secret name to fetch."},
                    "version_number": {
                        "type": "integer",
                        "description": "Pin a specific version; omit for the latest.",
                    },
                },
                "required": ["name"],
            },
        },
        {
            "name": "secret_list",
            "description": """List secret names and metadata (owner/admin) — NEVER a secret value. rotation_needed=true means a grant was revoked and the upstream credential should be rotated.

Returns: {status, secrets: [{name, status, rotation_needed, current_version, grant_count, created_at, updated_at}], count}.""",
            "inputSchema": {"type": "object", "properties": {}},
        },
        {
            "name": "secret_revoke_grant",
            "description": """Revoke a recipient's grant on a secret (owner/admin). Stops FUTURE fetches and flags the secret rotation_needed. Not retroactive: a recipient who already fetched the ciphertext may still hold it, so rotate the upstream credential afterwards.

Returns: {status, name, rotation_needed: true}.""",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Secret name."},
                    "recipient_pubkey_id": {
                        "type": "string",
                        "format": "uuid",
                        "description": "The recipient pubkey id whose grant to revoke.",
                    },
                },
                "required": ["name", "recipient_pubkey_id"],
            },
        },
    ]
    # Pre-1.0 schema policy (#990): every tool inputSchema is strict — no
    # undeclared top-level parameters. Applied centrally here so all tools
    # stay uniform and any new tool inherits the policy automatically. This is
    # advisory (handlers read args defensively via ``.get`` and never
    # Pydantic-validate), so it tightens the client-facing contract without
    # changing server behaviour. Nested object params are unaffected — only the
    # top-level argument object is closed.
    for tool in tools:
        schema = tool.get("inputSchema")
        if isinstance(schema, dict) and schema.get("type") == "object":
            schema.setdefault("additionalProperties", False)
    # #1683: title and standard ToolAnnotations come from one table in
    # ``_annotations.py``, which also sets the legacy ``readOnly`` from
    # ``readOnlyHint`` — it overrides any ``readOnly`` written in an entry above.
    # Those per-entry keys are dead text, due for removal in a follow-up; the
    # ``recall`` and ``get_agent_bootstrap`` entries still say ``readOnly: True``
    # but are served without it.
    return annotate_tool_definitions(tools)


# ============================================================================
# Tool Execution Helpers (Issue #172: DRY reduction)
# ============================================================================


# ============================================================================
# Main Tool Execution Entry Point
# ============================================================================
