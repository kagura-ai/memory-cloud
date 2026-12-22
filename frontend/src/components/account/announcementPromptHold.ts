/**
 * Keeps the one-time announcement-email question (#3264) closed while another
 * first-run dialog is open or still deciding whether to open (the dashboard's
 * onboarding guide), so two modal dialogs never stack. The question opens once
 * every hold is released; closing it this way records nothing.
 */

import { useLayoutEffect, useSyncExternalStore } from "react";

let holds = 0;
const listeners = new Set<() => void>();

function emit() {
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => {
    listeners.delete(listener);
  };
}

/** Hold the question closed while `hold` is true and the caller is mounted. */
export function useHoldAnnouncementPrompt(hold: boolean): void {
  // A layout effect, so a dialog mounting in the same commit as the question
  // takes the hold before anything is painted.
  useLayoutEffect(() => {
    if (!hold) return;
    holds += 1;
    emit();
    return () => {
      holds -= 1;
      emit();
    };
  }, [hold]);
}

/** Whether another dialog holds the question closed. */
export function useAnnouncementPromptHeld(): boolean {
  return useSyncExternalStore(
    subscribe,
    () => holds > 0,
    () => false,
  );
}
