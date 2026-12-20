/**
 * Experimental Sleep jobs API client (#3245).
 *
 * The lane picker's ledger and its revert, Sleep's open questions and the
 * answers to them, and the topic bundles Sleep built. Every route needs the
 * person's own credential (a browser session passes) and lists the caller's
 * own memories only. The job switches themselves are part of the context's
 * search config (`contexts.ts`).
 */

import { apiClient } from "./base";

/** A ledger row's state (`GET lane-decisions`). */
export type LaneDecisionState =
  | "judged"
  | "picked"
  | "asked"
  | "confirmed"
  | "declined"
  | "expired"
  | "withdrawn";

/** One judged memory of the caller's. Carries no memory text. */
export interface LaneDecision {
  decision_id: string;
  memory_id: string;
  state: LaneDecisionState | string;
  /** The judge's probability that the memory is a standing fact about the user. */
  p: number;
  /** constraint, risk, preference, circumstance, event_or_task, temporary,
   * not_about_user or unclear. */
  reason: string;
  /** The memory's type now. */
  memory_type: string;
  /** The type a pick replaced (what a revert puts back). */
  prior_type: string | null;
  judged_at: string;
  judged_report_id: string | null;
  judge_model: string | null;
  prompt_version: number | null;
  applied_at: string | null;
  applied_report_id: string | null;
  /** How a confirmed row was answered: web or edit (firm), mcp or rest
   * (relayed, revocable by a revert with `include_relayed`). */
  answered_via: string | null;
}

export interface LaneDecisionsPage {
  decisions: LaneDecision[];
  next_cursor: string | null;
}

export interface LaneRevertResult {
  /** Memories given their old type back. */
  reverted: number;
  /** Relayed yes answers left as they are. */
  kept: number;
}

/** One open question about a memory of the caller's. */
export interface LaneQuestion {
  memory_id: string;
  /** A fixed sentence in the person's UI language. */
  question: string;
  /** The head of the memory's summary (160 characters). */
  about: string;
  asked_at: string | null;
  expires_at: string | null;
}

export interface LaneQuestionsPage {
  questions: LaneQuestion[];
  count: number;
}

export type LaneAnswer = "yes" | "no";

/** What happened to one answer; every one of these is HTTP 200. */
export type LaneAnswerStatus =
  | "recorded"
  | "unconfirmed"
  | "not_open"
  | "no_room"
  | "busy"
  | "binding_type_filter"
  | "not_private"
  | "not_writable"
  | "failed";

export interface LaneAnswerOutcome {
  memory_id: string;
  answer: LaneAnswer;
  status: LaneAnswerStatus | string;
}

/** One member of a topic bundle, as a recall shows it. */
export interface TopicBundleMember {
  memory_id: string;
  /** YYYY-MM-DD. */
  date: string;
  type: string;
  /** The first 200 characters of its current summary. */
  summary: string;
  superseded_by?: string;
}

export interface TopicBundleListItem {
  bundle_id: string;
  type: string;
  derived: boolean;
  form: string;
  built_at: string | null;
  /** Whether a recall may serve it now (false once a member changed). */
  current: boolean;
  similarity_threshold: number;
  report_id: string | null;
  member_count: number;
  total_items: number;
  items: TopicBundleMember[];
}

export interface TopicBundlesPage {
  context_id: string;
  bundles: TopicBundleListItem[];
  next_cursor: string | null;
}

function contextPath(contextId: string, rest: string): string {
  return `/api/v1/contexts/${encodeURIComponent(contextId)}/${rest}`;
}

function withQuery(
  path: string,
  params: Record<string, string | number | undefined>,
): string {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries(params)) {
    if (value !== undefined) query.set(key, String(value));
  }
  const text = query.toString();
  return text ? `${path}?${text}` : path;
}

/** The lane picker's ledger for the caller's memories, oldest first. */
export async function listLaneDecisions(
  contextId: string,
  options: { state?: LaneDecisionState; limit?: number; cursor?: string } = {},
): Promise<LaneDecisionsPage> {
  return apiClient.get<LaneDecisionsPage>(
    withQuery(contextPath(contextId, "lane-decisions"), {
      state: options.state,
      limit: options.limit,
      cursor: options.cursor,
    }),
  );
}

/**
 * Give every Sleep pick here its old type back and withdraw the open
 * questions; with `includeRelayed` also the yes answers a client relayed. A
 * Sleep run holding the context answers 409 (nothing changed; send again).
 */
export async function revertLaneDecisions(
  contextId: string,
  includeRelayed: boolean,
): Promise<LaneRevertResult> {
  return apiClient.post<LaneRevertResult>(
    contextPath(contextId, "lane-decisions/revert"),
    { include_relayed: includeRelayed },
  );
}

/** Sleep's open questions about the caller's memories here (at most 10). */
export async function listLaneQuestions(
  contextId: string,
): Promise<LaneQuestionsPage> {
  return apiClient.get<LaneQuestionsPage>(
    contextPath(contextId, "lane-questions"),
  );
}

/**
 * Answer one question. The person gave the answer in this UI, so the call is
 * confirmed by the user; the server records a browser session as `web`.
 * Returns the item's status (`failed` when the server returned none).
 */
export async function answerLaneQuestion(
  contextId: string,
  memoryId: string,
  answer: LaneAnswer,
): Promise<LaneAnswerStatus | string> {
  const result = await apiClient.post<{ answered: LaneAnswerOutcome[] }>(
    contextPath(contextId, "lane-questions/answers"),
    { answers: [{ memory_id: memoryId, answer }], confirmed_by_user: true },
  );
  return result?.answered?.[0]?.status ?? "failed";
}

/** The topic bundles Sleep built from the caller's memories here. */
export async function listTopicBundles(
  contextId: string,
  options: { limit?: number; cursor?: string } = {},
): Promise<TopicBundlesPage> {
  return apiClient.get<TopicBundlesPage>(
    withQuery(contextPath(contextId, "topic-bundles"), {
      limit: options.limit,
      cursor: options.cursor,
    }),
  );
}
