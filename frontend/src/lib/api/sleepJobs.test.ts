/**
 * Tests for the experimental Sleep jobs API client (#3245).
 *
 * Pins the wire contract of the lane ledger, its revert, the open questions,
 * the answers and the topic bundle list: paths, query strings and bodies. An
 * answer from the web UI always carries `confirmed_by_user: true` (the person
 * is at the keyboard) and never names a channel (the server records `web`).
 */

import { describe, it, expect, beforeEach, vi } from "vitest";

const mockGet = vi.fn();
const mockPost = vi.fn();

vi.mock("./base", () => ({
  apiClient: {
    get: (...args: unknown[]) => mockGet(...args),
    post: (...args: unknown[]) => mockPost(...args),
  },
}));

import {
  answerLaneQuestion,
  listLaneDecisions,
  listLaneQuestions,
  listTopicBundles,
  revertLaneDecisions,
} from "./sleepJobs";

const BASE = "/api/v1/contexts/ctx%2F1";

beforeEach(() => {
  mockGet.mockReset();
  mockPost.mockReset();
});

describe("listLaneDecisions", () => {
  it("GETs the ledger with the state, limit and cursor", async () => {
    const page = { decisions: [], next_cursor: null };
    mockGet.mockResolvedValue(page);
    await expect(
      listLaneDecisions("ctx/1", { state: "picked", limit: 200, cursor: "c1" }),
    ).resolves.toEqual(page);
    expect(mockGet).toHaveBeenCalledWith(
      `${BASE}/lane-decisions?state=picked&limit=200&cursor=c1`,
    );
  });

  it("sends no query string without options", async () => {
    mockGet.mockResolvedValue({ decisions: [], next_cursor: null });
    await listLaneDecisions("ctx/1");
    expect(mockGet).toHaveBeenCalledWith(`${BASE}/lane-decisions`);
  });
});

describe("revertLaneDecisions", () => {
  it.each([[false], [true]])(
    "POSTs include_relayed=%s",
    async (includeRelayed) => {
      mockPost.mockResolvedValue({ reverted: 2, kept: 0 });
      await expect(
        revertLaneDecisions("ctx/1", includeRelayed),
      ).resolves.toEqual({ reverted: 2, kept: 0 });
      expect(mockPost).toHaveBeenCalledWith(`${BASE}/lane-decisions/revert`, {
        include_relayed: includeRelayed,
      });
    },
  );
});

describe("listLaneQuestions", () => {
  it("GETs the open questions", async () => {
    const body = { questions: [], count: 0 };
    mockGet.mockResolvedValue(body);
    await expect(listLaneQuestions("ctx/1")).resolves.toEqual(body);
    expect(mockGet).toHaveBeenCalledWith(`${BASE}/lane-questions`);
  });
});

describe("answerLaneQuestion", () => {
  it("POSTs one answer confirmed by the person and returns its status", async () => {
    mockPost.mockResolvedValue({
      answered: [{ memory_id: "m1", answer: "yes", status: "recorded" }],
    });
    await expect(answerLaneQuestion("ctx/1", "m1", "yes")).resolves.toBe(
      "recorded",
    );
    expect(mockPost).toHaveBeenCalledWith(`${BASE}/lane-questions/answers`, {
      answers: [{ memory_id: "m1", answer: "yes" }],
      confirmed_by_user: true,
    });
  });

  it("passes a busy status through", async () => {
    mockPost.mockResolvedValue({
      answered: [{ memory_id: "m1", answer: "no", status: "busy" }],
    });
    await expect(answerLaneQuestion("ctx/1", "m1", "no")).resolves.toBe("busy");
  });

  it("reads a missing outcome as failed", async () => {
    mockPost.mockResolvedValue({ answered: [] });
    await expect(answerLaneQuestion("ctx/1", "m1", "yes")).resolves.toBe(
      "failed",
    );
  });
});

describe("listTopicBundles", () => {
  it("GETs the bundles with the limit and cursor", async () => {
    const body = { context_id: "ctx/1", bundles: [], next_cursor: null };
    mockGet.mockResolvedValue(body);
    await expect(
      listTopicBundles("ctx/1", { limit: 20, cursor: "b1" }),
    ).resolves.toEqual(body);
    expect(mockGet).toHaveBeenCalledWith(
      `${BASE}/topic-bundles?limit=20&cursor=b1`,
    );
  });

  it("sends no query string without options", async () => {
    mockGet.mockResolvedValue({ bundles: [], next_cursor: null });
    await listTopicBundles("ctx/1");
    expect(mockGet).toHaveBeenCalledWith(`${BASE}/topic-bundles`);
  });
});
