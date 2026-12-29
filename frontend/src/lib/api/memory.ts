/**
 * Memory API Client
 *
 * Functions for interacting with Kagura Memory Cloud API
 */

import { apiClient } from "./base";
import type {
  MemoryScope,
  MemoryListResponse,
  MemoryListItem,
  MemoryReference,
  RememberMemoryRequest,
  RememberMemoryResponse,
  RecallParams,
  RecallResponse,
} from "../types/memory";

// Issue #431/#433/#580: Backend `GET /api/v1/memory/list` accepts only
// {context_id, scope, type, q, limit, offset} (plus the filters below).
//
// `q` (Issue #580): case-insensitive substring filter on memory summary.
// Trimmed client-side; whitespace-only values are dropped (the param is not
// sent at all) so the URL stays clean and the backend treats absent and
// whitespace-only identically.
export interface ListMemoriesParams {
  context_id?: string;
  scope?: MemoryScope;
  type?: string;
  q?: string;
  /** ANY-match tag filter (#618). Repeated as ?tags=a&tags=b; blanks ignored. */
  tags?: string[];
  /**
   * #830: how to combine `tags`. `"any"` (default — overlap, preserves #618)
   * or `"all"` (memory must hold every given tag). Only sent when `"all"`.
   */
  tagsMatch?: "any" | "all";
  limit?: number;
  offset?: number;
  /**
   * #1334 WHERE-axis bbox filter (degrees). Bounds may be one-sided; any
   * bound restricts results to memories with a complete location.
   * lonMin > lonMax selects the antimeridian-crossing (±180°) box.
   */
  latMin?: number;
  latMax?: number;
  lonMin?: number;
  lonMax?: number;
  /**
   * #3022: only the caller's own memories of `context_id` that were never
   * delivered. Sent as `never_delivered=true` only when true; needs
   * `context_id` (the backend refuses it without one).
   */
  neverDelivered?: boolean;
  /**
   * #3091: also list stored conversation turns (left out by default). Sent as
   * `include_turns=true` only when true.
   */
  includeTurns?: boolean;
  /**
   * #3365: only memories created by this client registration, by the
   * `source_ref` a memory carries. Sent as `source_ref` when set.
   */
  sourceRef?: string;
}

/**
 * List memories, optionally scoped to a single context.
 *
 * Hits `GET /api/v1/memory/list` and returns the canonical
 * `MemoryListItem` row shape.
 */
export async function getMemories(
  params: ListMemoriesParams = {},
): Promise<MemoryListResponse<MemoryListItem>> {
  const searchParams = new URLSearchParams();

  if (params.context_id) searchParams.set("context_id", params.context_id);
  if (params.scope) searchParams.set("scope", params.scope);
  if (params.type) searchParams.set("type", params.type);
  if (params.q) {
    const trimmed = params.q.trim();
    if (trimmed) searchParams.set("q", trimmed);
  }
  for (const tag of params.tags ?? []) {
    const trimmed = tag.trim();
    if (trimmed) searchParams.append("tags", trimmed);
  }
  // Only send tags_match when "all" — default "any" keeps the URL clean and
  // matches the backend default (#618 behavior preserved).
  if (params.tagsMatch === "all") searchParams.set("tags_match", "all");
  // #1334 bbox bounds — `!= null` (not truthiness) so 0 stays a valid bound.
  if (params.latMin != null) searchParams.set("lat_min", String(params.latMin));
  if (params.latMax != null) searchParams.set("lat_max", String(params.latMax));
  if (params.lonMin != null) searchParams.set("lon_min", String(params.lonMin));
  if (params.lonMax != null) searchParams.set("lon_max", String(params.lonMax));
  if (params.neverDelivered === true) searchParams.set("never_delivered", "true");
  if (params.includeTurns === true) searchParams.set("include_turns", "true");
  if (params.sourceRef) searchParams.set("source_ref", params.sourceRef);
  searchParams.set("limit", String(params.limit ?? 50));
  searchParams.set("offset", String(params.offset ?? 0));

  return apiClient.get<MemoryListResponse<MemoryListItem>>(
    `/api/v1/memory/list?${searchParams.toString()}`,
  );
}

/**
 * Save a new memory (Issue #952).
 *
 * Hits `POST /api/v1/memory/remember`. This is the only in-app memory writer —
 * the first-run onboarding flow uses it to save a sample memory so the user can
 * recall it and feel the value moment. Ongoing memory creation happens via MCP
 * tools, not the web UI. The request is forwarded verbatim; the backend fills
 * defaults for every field this client mirror omits.
 */
export async function rememberMemory(
  request: RememberMemoryRequest,
): Promise<RememberMemoryResponse> {
  return apiClient.post<RememberMemoryResponse>(
    "/api/v1/memory/remember",
    request,
  );
}

/**
 * Search memories with hybrid recall (Issue #952).
 *
 * Hits `POST /api/v1/memory/recall`. Honors the design constraint that recall
 * does NOT auto-trigger explore — this is precision search only. Pass
 * `filters.context_id` to scope to a single context.
 */
export async function recallMemories(
  params: RecallParams,
): Promise<RecallResponse> {
  return apiClient.post<RecallResponse>("/api/v1/memory/recall", params);
}

export interface ReferenceMemoryOptions {
  signal?: AbortSignal;
  // #2518: false reads without recording access stats (`access_count`, the
  // adoption signal `reference_count`, `last_used_at`) — a re-read of the
  // open memory, not an adoption. Omitted: the server default, true.
  recordAccess?: boolean;
}

/**
 * Fetch full memory detail by UUID.
 *
 * Returns the backend's `ReferenceResponse` shape verbatim.
 */
export async function referenceMemory(
  memoryId: string,
  options: ReferenceMemoryOptions = {},
): Promise<MemoryReference> {
  return apiClient.post<MemoryReference>("/api/v1/memory/reference", {
    memory_id: memoryId,
    ...(options.recordAccess === undefined
      ? {}
      : { record_access: options.recordAccess }),
  }, options.signal ? { signal: options.signal } : undefined);
}

/**
 * Delete a memory by UUID (UUID-addressed forget, not the composite-key
 * DELETE which doesn't exist as a REST endpoint).
 */
export async function forgetMemory(memoryId: string): Promise<void> {
  await apiClient.post<unknown>("/api/v1/memory/forget", {
    memory_id: memoryId,
  });
}

/** Filters for `forgetBulk` (#1941). Combined with AND; at least one, or `all`. */
export interface ForgetBulkParams {
  context_id: string;
  created_before?: string;
  created_after?: string;
  type?: string;
  tags?: string[];
  all?: boolean;
  dry_run: boolean;
  /** The previous response's `next_cursor` (resume point). */
  cursor?: string;
}

export interface ForgetBulkResponse {
  status: string;
  dry_run: boolean;
  matched: number | null;
  deleted: number | null;
  /** True when more memories match; repeat the request (≤ 2,000 per request). */
  remaining?: boolean | null;
  /** Pass back as `cursor` to continue where this request stopped. */
  next_cursor?: string | null;
}

/**
 * Delete every memory in one context matching the filters (#1941).
 * `dry_run: true` only counts. Allowed while the workspace is over its
 * Free capacity — it is how the workspace gets back under the cap.
 */
export async function forgetBulk(
  params: ForgetBulkParams,
): Promise<ForgetBulkResponse> {
  return apiClient.post<ForgetBulkResponse>(
    "/api/v1/memory/forget-bulk",
    params,
  );
}

/**
 * Partial update of a memory by UUID (Issue #439).
 *
 * Backend route is `PATCH /api/v1/memory/{memory_id}` and accepts any
 * subset of the patchable fields. Omitted fields preserve their current
 * value; `tags` follows replace-all semantics (an empty array clears tags).
 *
 * `accept_supersede_candidate` / `dismiss_supersede_candidate` (#2600) accept
 * or reject the memory's current supersede suggestion, as MCP `update_memory`
 * does: the accept writes the `supersedes` edge under the memory's author and
 * takes no field edits; the two cannot be combined.
 *
 * Status code surfacing:
 *   - 200: returns the full `MemoryReference`
 *   - 403: an accept whose memories stopped being the caller's own between
 *     resolving the suggestion and writing the edge
 *   - 404: memory does not exist OR caller lacks access (existence not leaked)
 *   - 409: `expected_version` is stale, or an accept met a different declared
 *     edge on the pair (`details.reason`: `version_conflict` / `edge_exists`)
 *   - 410: memory was soft-deleted (distinct from 404 so retries can stop)
 *   - 422: validation error (empty patch, importance > 1, etc.), or an accept
 *     the server refused (no live suggestion, not the caller's own memories,
 *     a candidate newer than the memory)
 *
 * Caller propagates errors as `ApiError` (see `lib/api/base.ts`).
 */
export interface UpdateMemoryByIdPatch {
  summary?: string;
  content?: string;
  type?: string;
  importance?: number;
  tags?: string[];
  details?: Record<string, unknown> | null;
  accept_supersede_candidate?: boolean;
  dismiss_supersede_candidate?: boolean;
}

export async function updateMemoryById(
  memoryId: string,
  patch: UpdateMemoryByIdPatch,
): Promise<MemoryReference> {
  return apiClient.patch<MemoryReference>(
    `/api/v1/memory/${encodeURIComponent(memoryId)}`,
    patch,
  );
}
