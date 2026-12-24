/**
 * What a context is for (#3326): three presets that set a new context's
 * visibility, its usage guide and, for personal use, the memories about the
 * user (user facts lane). Onboarding and the create form share them. The use
 * is not stored on the context: it only fills in values that can all be
 * changed later. Search weights are not part of it (they follow the kind of
 * content, lib/searchPurposes.ts).
 */

import {
  getContextSearchConfig,
  updateContextSearchConfig,
  type ContextSearchConfig,
  type ContextSearchConfigUpdate,
} from "@/lib/api/contexts";
import {
  searchPurposeUpdate,
  type PresetSearchPurpose,
} from "@/lib/searchPurposes";

export type ContextUse = "personal" | "work" | "team";

export interface ContextUseValues {
  is_private: boolean;
  /** The choice offers the switch for memories about the user (starts on). */
  offers_about_you: boolean;
}

/** The uses, in the order they are listed. */
export const CONTEXT_USES: readonly ContextUse[] = ["personal", "work", "team"];

export const CONTEXT_USE_PRESETS: Readonly<
  Record<ContextUse, Readonly<ContextUseValues>>
> = {
  personal: { is_private: true, offers_about_you: true },
  work: { is_private: true, offers_about_you: false },
  team: { is_private: false, offers_about_you: false },
};

export function isContextUse(value: unknown): value is ContextUse {
  return CONTEXT_USES.some((use) => use === value);
}

/** The settings a new context gets through its search config. */
export interface ContextSetup {
  /** A search purpose other than the default; undefined leaves the weights. */
  purpose?: PresetSearchPurpose;
  /** Personal use: the switch for memories about the user. */
  aboutYou?: boolean;
}

/**
 * One update that carries everything. Memories about the user always travel
 * with `user_fact_mark: "off"`: with the mark on "auto", turning the lane on
 * would send memory text to a model.
 */
export function contextSetupUpdate(
  setup: ContextSetup,
  stored: ContextSearchConfig,
): ContextSearchConfigUpdate {
  const base: ContextSearchConfigUpdate = setup.purpose
    ? searchPurposeUpdate(setup.purpose, stored)
    : {
        semantic_weight: stored.semantic_weight,
        bm25_weight: stored.bm25_weight,
        fetch_factor: stored.fetch_factor,
        use_rerank: stored.use_rerank,
        reranker_provider: stored.reranker_provider,
        reranker_model: stored.reranker_model,
      };
  if (setup.aboutYou === undefined) return base;
  return { ...base, user_facts_lane: setup.aboutYou, user_fact_mark: "off" };
}

/**
 * Apply the setup to a context that was just created. Throws when it was not
 * applied; the context stays as created.
 *
 * `onlyIfUntouched` is for a repeat after a reload: when the lane or the mark
 * no longer has its initial value, the first request arrived or the person
 * changed the settings, and nothing is written.
 */
export async function applyContextSetup(
  contextId: string,
  setup: ContextSetup,
  { onlyIfUntouched = false }: { onlyIfUntouched?: boolean } = {},
): Promise<void> {
  const stored = await getContextSearchConfig(contextId);
  if (setup.aboutYou !== undefined) {
    // Never turn the lane on where the mark cannot be turned off with it.
    if (
      stored.user_facts_lane === undefined ||
      stored.user_fact_mark === undefined
    ) {
      throw new Error("user_fact_mark is not supported by this server");
    }
    if (
      onlyIfUntouched &&
      (stored.user_facts_lane || stored.user_fact_mark !== "auto")
    ) {
      return;
    }
  }
  await updateContextSearchConfig(contextId, contextSetupUpdate(setup, stored));
}
