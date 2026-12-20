/**
 * State rules of the experimental Sleep job controls (#3245).
 *
 * `sleep_jobs_state` is computed by the server for a switch STORED on; a
 * switch stored off always reads `off`. What a stored-on switch reports is
 * about the context, so it holds for its siblings too: `deployment_off` and
 * `sleep_off` for all three jobs, `not_private` and `not_writable` for the
 * other lane job (the server computes the lane state once for both). The
 * lane itself is known locally (the form holds it). With every switch stored
 * off nothing is known beforehand; the line then follows the save.
 *
 * A control that cannot take effect cannot be turned on, but a switch stored
 * on (or staged on) while blocked stays operable, both ways, so it can be
 * turned off before the condition clears and it starts running, and a
 * mistaken flip can be undone.
 */

import type { SleepJobField, SleepJobState } from "@/lib/api/contexts";

/** The states that say a switch does not take effect. */
export const BLOCKING_STATES = [
  "deployment_off",
  "sleep_off",
  "lane_off",
  "not_private",
  "not_writable",
] as const;
export type BlockingState = (typeof BLOCKING_STATES)[number];

/** The two jobs that need the user facts lane. */
export const LANE_JOB_FIELDS: readonly SleepJobField[] = [
  "sleep_lane_picker",
  "sleep_lane_questions",
];

/** States of one switch that hold for every job of the context. */
const CONTEXT_STATES = ["deployment_off", "sleep_off"] as const;
/** States of one lane job that hold for the other lane job. */
const LANE_STATES = ["not_private", "not_writable"] as const;

/**
 * Why `field` does not take effect, or null, in the server's order:
 * deployment, Sleep, the lane, then the lane's context checks. A state is
 * taken from any switch it holds for (see the module comment). The stored
 * lane decides only until the form changes it: the lane off in the form
 * blocks the lane jobs, and a stored `lane_off` no longer applies once the
 * lane is on there.
 */
export function blockingReason(
  field: SleepJobField,
  states: Partial<Record<SleepJobField, SleepJobState>> | null | undefined,
  laneOn: boolean,
): BlockingState | null {
  const all = Object.values(states ?? {});
  for (const state of CONTEXT_STATES) if (all.includes(state)) return state;
  if (!LANE_JOB_FIELDS.includes(field)) return null;
  if (!laneOn) return "lane_off";
  const lane = LANE_JOB_FIELDS.map((name) => states?.[name]);
  for (const state of LANE_STATES) if (lane.includes(state)) return state;
  return null;
}

/**
 * A blocked control cannot be turned on; one stored on or staged on stays
 * operable both ways until it is saved off.
 */
export function controlDisabled(
  reason: BlockingState | null,
  storedOn: boolean,
  currentOn: boolean,
  saving: boolean,
): boolean {
  return saving || (reason !== null && !storedOn && !currentOn);
}

/** What the line under a control says (a `sleepJobs.state.*` key). */
export type StateLine = BlockingState | "on" | "unknown" | "afterSave";

export function stateLine(input: {
  field: SleepJobField;
  states: Partial<Record<SleepJobField, SleepJobState>> | null;
  laneOn: boolean;
  storedOn: boolean;
  currentOn: boolean;
}): StateLine | null {
  const { field, states, laneOn, storedOn, currentOn } = input;
  const stored = states?.[field];
  if (states === null || stored === undefined) return "unknown";
  const reason = blockingReason(field, states, laneOn);
  if (reason !== null) return reason;
  if (!currentOn) return null;
  return storedOn && stored === "on" ? "on" : "afterSave";
}
