/**
 * State rules of the experimental Sleep job controls (#3245).
 *
 * `sleep_jobs_state` is computed by the server for a switch STORED on; a
 * switch stored off always reads `off`, so the server never says beforehand
 * why turning it on would not take effect. Only the lane is known locally
 * (the form holds it). Hence: a control that cannot take effect cannot be
 * turned on, but a switch stored on while blocked stays operable, so it can
 * be turned off before the condition clears and it starts running.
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

function isBlocking(state: unknown): state is BlockingState {
  return (BLOCKING_STATES as readonly unknown[]).includes(state);
}

/**
 * Why `field` does not take effect, or null. The stored lane decides only
 * until the form changes it: the lane off in the form blocks the lane jobs,
 * and a stored `lane_off` no longer applies once the lane is on there.
 */
export function blockingReason(
  field: SleepJobField,
  storedState: SleepJobState | null | undefined,
  laneOn: boolean,
): BlockingState | null {
  const laneJob = LANE_JOB_FIELDS.includes(field);
  if (laneJob && !laneOn) return "lane_off";
  if (storedState === "lane_off") return null;
  return isBlocking(storedState) ? storedState : null;
}

/** A blocked control cannot be turned on; one that is on can be turned off. */
export function controlDisabled(
  reason: BlockingState | null,
  currentOn: boolean,
  saving: boolean,
): boolean {
  return saving || (reason !== null && !currentOn);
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
  const reason = blockingReason(field, stored, laneOn);
  if (reason !== null) return reason;
  if (!currentOn) return null;
  return storedOn && stored === "on" ? "on" : "afterSave";
}
