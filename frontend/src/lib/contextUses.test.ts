/** #3326: the presets and the one update that applies them. */
import { beforeEach, describe, expect, it, vi } from "vitest";

const mockGet = vi.fn();
const mockPut = vi.fn();
vi.mock("@/lib/api/contexts", () => ({
  getContextSearchConfig: (...a: unknown[]) => mockGet(...a),
  updateContextSearchConfig: (...a: unknown[]) => mockPut(...a),
}));

import type { ContextSearchConfig } from "@/lib/api/contexts";
import { applyContextSetup, CONTEXT_USE_PRESETS } from "./contextUses";

const REQUIRED = {
  semantic_weight: 0.7,
  bm25_weight: 0.3,
  fetch_factor: 3,
  use_rerank: false,
  reranker_provider: "voyage",
  reranker_model: "rerank-2",
} as const;
const STORED: ContextSearchConfig = {
  context_id: "c1",
  ...REQUIRED,
  fusion: "auto",
  user_facts_lane: false,
  user_fact_mark: "auto",
  created_at: "",
  updated_at: "",
};

beforeEach(() => {
  vi.clearAllMocks();
  mockGet.mockResolvedValue(STORED);
  mockPut.mockResolvedValue(STORED);
});

describe("context uses", () => {
  it("only the team use is shared, only personal use offers memories about the user", () => {
    expect(CONTEXT_USE_PRESETS).toEqual({
      personal: { is_private: true, offers_about_you: true },
      work: { is_private: true, offers_about_you: false },
      team: { is_private: false, offers_about_you: false },
    });
  });

  it.each([true, false])("sends the lane (%s) with the mark off and leaves the weights", async (aboutYou) => {
    await applyContextSetup("c1", { aboutYou });
    expect(mockPut.mock.calls).toEqual([
      ["c1", { ...REQUIRED, user_facts_lane: aboutYou, user_fact_mark: "off" }],
    ]);
  });

  it("sends the purpose and the lane in one request", async () => {
    await applyContextSetup("c1", { purpose: "documents", aboutYou: true });
    expect(mockPut).toHaveBeenCalledTimes(1);
    expect(mockPut.mock.calls[0][1]).toMatchObject({
      semantic_weight: 0.8,
      bm25_weight: 0.2,
      user_facts_lane: true,
      user_fact_mark: "off",
    });
  });

  it("a purpose alone touches neither the lane nor the mark", async () => {
    await applyContextSetup("c1", { purpose: "documents" });
    expect(mockPut.mock.calls[0][1]).not.toHaveProperty("user_facts_lane");
    expect(mockPut.mock.calls[0][1]).not.toHaveProperty("user_fact_mark");
  });

  it("never turns the lane on where the server has no mark setting", async () => {
    mockGet.mockResolvedValue({ ...STORED, user_fact_mark: undefined });
    await expect(applyContextSetup("c1", { aboutYou: true })).rejects.toThrow();
    expect(mockPut).not.toHaveBeenCalled();
  });

  it.each([{ user_facts_lane: true }, { user_fact_mark: "off" }])(
    "a repeat leaves settings that were already changed: %j",
    async (changed) => {
      mockGet.mockResolvedValue({ ...STORED, ...changed });
      await applyContextSetup("c1", { aboutYou: true }, { onlyIfUntouched: true });
      expect(mockPut).not.toHaveBeenCalled();
    },
  );
});
