/**
 * Identity-scoped client state is dropped on identity change (#1488 Phase 4).
 *
 * The interesting assertions here are the NEGATIVE ones. Clearing too much is
 * as wrong as clearing too little: wipe `theme` or `kagura_locale` and the one
 * human who keeps a work account and a personal account has the app forget how
 * they like it every time they move between them.
 */
import { describe, it, expect, beforeEach, afterEach, vi } from "vitest";

import { BETA_INVITE_CARD_DISMISS_KEY } from "@/components/beta-invites/InviteFriendCard";
import { REFERRAL_CARD_DISMISS_KEY } from "@/components/referrals/ReferralCard";
import { hasReferralCode, rememberReferralCode } from "./referralCode";
import { clearIdentityScopedClientState } from "./clearClientState";
import { takeSelectionPrompt } from "@/lib/navigation/workspaceManagement";
import {
  APPLICATION_RETURN_STORAGE_KEY,
  hasApplicationReturn,
  rememberApplicationReturn,
} from "@/lib/navigation/applicationReturn";
import type { UsageCurrentResponse } from "@/lib/api/usage";

const mockGetUsage = vi.fn();
vi.mock("@/lib/api/workspaces", () => ({
  getWorkspaceUsageCurrent: (...a: unknown[]) => mockGetUsage(...a),
}));

import { loadUsageCurrent, usageCurrentFor } from "@/lib/usageCurrentStore";

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("clearIdentityScopedClientState", () => {
  it("forgets the referral card's × but keeps a code still waiting for a sign-in (#3310)", () => {
    // A new account may have to sign in again before its first page; the code
    // is nobody's until it is redeemed, and expires on its own.
    localStorage.setItem(REFERRAL_CARD_DISMISS_KEY, "true");
    rememberReferralCode("Friend_1");
    clearIdentityScopedClientState();
    expect(localStorage.getItem(REFERRAL_CARD_DISMISS_KEY)).toBeNull();
    expect(hasReferralCode()).toBe(true);
  });

  it("forgets the Workspace management prompt, so the next sign-in in this tab is prompted (#2919)", () => {
    sessionStorage.clear();
    sessionStorage.setItem("unrelated", "kept");
    expect(takeSelectionPrompt("alice")).toBe(true);
    expect(takeSelectionPrompt("alice")).toBe(false);
    clearIdentityScopedClientState();
    expect(takeSelectionPrompt("alice")).toBe(true);
    expect(sessionStorage.getItem("unrelated")).toBe("kept");
    sessionStorage.clear();
  });

  it("forgets the shared workspace usage answer and a read still in flight (#3260)", async () => {
    // Another member of the same workspace signing in next in this tab must
    // not see the previous account's answer (it carries account figures).
    mockGetUsage.mockResolvedValueOnce({
      workspace_id: "ws-1",
      usage: { memory_count: 1 },
    } as unknown as UsageCurrentResponse);
    await loadUsageCurrent("ws-1");
    let finish!: (v: UsageCurrentResponse) => void;
    mockGetUsage.mockReturnValueOnce(
      new Promise<UsageCurrentResponse>((r) => {
        finish = r;
      }),
    );
    const read = loadUsageCurrent("ws-1", { force: true });

    clearIdentityScopedClientState();
    expect(usageCurrentFor("ws-1")).toBeNull();

    finish({ workspace_id: "ws-1", usage: { memory_count: 2 } } as unknown as UsageCurrentResponse);
    await read;
    expect(usageCurrentFor("ws-1")).toBeNull();
  });

  it("drops the workspace preselect", () => {
    // The visible symptom: sign out as A, back in as B, and B's workspace
    // picker opens on A's workspace.
    localStorage.setItem("kagura_last_workspace_id", "ws-belonging-to-alice");
    clearIdentityScopedClientState();
    expect(localStorage.getItem("kagura_last_workspace_id")).toBeNull();
  });

  it("drops per-user onboarding progress", () => {
    localStorage.setItem("onboarding:dismissed", "true");
    clearIdentityScopedClientState();
    expect(localStorage.getItem("onboarding:dismissed")).toBeNull();
  });

  it("drops the dismissed invite-a-friend card (#1582)", () => {
    // A pressed × on the card; B has its own invites to give. Set through the
    // card's own constant so a renamed key cannot drift away from the list.
    localStorage.setItem(BETA_INVITE_CARD_DISMISS_KEY, "true");
    clearIdentityScopedClientState();
    expect(localStorage.getItem(BETA_INVITE_CARD_DISMISS_KEY)).toBeNull();
  });

  it("drops EVERY feature-guide key, not every other one", () => {
    // removeItem() re-indexes localStorage, so deleting inside a forward
    // key(i) walk skips entries. With three keys a naive loop leaves one
    // behind; this fails on that implementation and passes on the
    // collect-then-remove one.
    localStorage.setItem("feature-guide:contexts", "open");
    localStorage.setItem("feature-guide:memories", "closed");
    localStorage.setItem("feature-guide:storage", "open");

    clearIdentityScopedClientState();

    expect(
      Object.keys(localStorage).filter((k) => k.startsWith("feature-guide:")),
    ).toEqual([]);
  });

  it("KEEPS device preferences", () => {
    // Not identity: the person set these on this machine, and none of them
    // says anything about who is signed in.
    localStorage.setItem("theme", "dark");
    localStorage.setItem("kagura_locale", "ja");
    localStorage.setItem("sidebar-collapsed-sections", '{"admin":true}');

    clearIdentityScopedClientState();

    expect(localStorage.getItem("theme")).toBe("dark");
    expect(localStorage.getItem("kagura_locale")).toBe("ja");
    expect(localStorage.getItem("sidebar-collapsed-sections")).toBe(
      '{"admin":true}',
    );
  });

  it("keeps the application-return marker", () => {
    // #2950: the marker names no user and survives a sign-out and an account
    // switch on purpose, so the notice can show the account now signed in.
    sessionStorage.clear();
    rememberApplicationReturn();
    const marker = sessionStorage.getItem(APPLICATION_RETURN_STORAGE_KEY);
    expect(marker).not.toBeNull();

    clearIdentityScopedClientState();

    expect(sessionStorage.getItem(APPLICATION_RETURN_STORAGE_KEY)).toBe(marker);
    expect(hasApplicationReturn()).toBe(true);
    sessionStorage.clear();
  });

  it("does not throw when storage is unavailable", () => {
    // Private mode / disabled storage / quota. The server has already ended
    // the session by the time this runs, so failing to tidy must not surface
    // as a failed sign-out.
    vi.spyOn(Storage.prototype, "removeItem").mockImplementation(() => {
      throw new Error("SecurityError");
    });
    localStorage.setItem("kagura_last_workspace_id", "ws-1");

    expect(() => clearIdentityScopedClientState()).not.toThrow();
  });
});
