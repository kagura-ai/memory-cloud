import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const mockApiClientGet = vi.fn();
const mockApiClientPost = vi.fn();
const mockApiClientDelete = vi.fn();

vi.mock("../api/base", () => ({
  apiClient: {
    get: (...args: unknown[]) => mockApiClientGet(...args),
    post: (...args: unknown[]) => mockApiClientPost(...args),
    delete: (...args: unknown[]) => mockApiClientDelete(...args),
  },
  ApiError: class ApiError extends Error {},
}));

import {
  acceptTerms,
  getAuthUrl,
  getGitHubAuthUrl,
  loginWithPassword,
  logout,
  verifyMfa,
} from "./auth";

/** Make `Intl.DateTimeFormat()` report `timeZone` (or throw). */
function stubTimeZone(timeZone: string | Error) {
  vi.spyOn(Intl, "DateTimeFormat").mockImplementation(function () {
    if (timeZone instanceof Error) throw timeZone;
    return { resolvedOptions: () => ({ timeZone }) };
  } as unknown as typeof Intl.DateTimeFormat);
}

// #2700: the JSON-mode OAuth login carries the sign-in page's language and the
// browser's time zone. Pinned so the exact URLs below are machine-independent.
const PREFS = "locale=en&timezone=Asia%2FTokyo";

beforeEach(() => {
  mockApiClientGet.mockReset();
  mockApiClientPost.mockReset();
  mockApiClientGet.mockResolvedValue({ authorization_url: "https://idp/" });
  mockApiClientPost.mockResolvedValue({ success: true, mfa_required: false });
  localStorage.setItem("kagura_locale", "en");
  stubTimeZone("Asia/Tokyo");
});

afterEach(() => {
  vi.restoreAllMocks();
  localStorage.clear();
});

describe("getAuthUrl — no return_to query param appended (post-#775 contract)", () => {
  it("calls /api/v1/auth/google/login without return_to", async () => {
    await getAuthUrl();
    expect(mockApiClientGet).toHaveBeenCalledWith(
      `/api/v1/auth/google/login?${PREFS}`,
    );
  });
});

describe("getGitHubAuthUrl — no return_to query param appended (post-#775 contract)", () => {
  it("calls /api/v1/auth/github/login without return_to", async () => {
    await getGitHubAuthUrl();
    expect(mockApiClientGet).toHaveBeenCalledWith(
      `/api/v1/auth/github/login?${PREFS}`,
    );
  });
});

describe("JSON-mode OAuth login carries the sign-in page's language and time zone (#2700)", () => {
  it("starts the query with ? when there is no terms version", async () => {
    localStorage.setItem("kagura_locale", "ja");
    await getAuthUrl();
    expect(mockApiClientGet).toHaveBeenLastCalledWith(
      "/api/v1/auth/google/login?locale=ja&timezone=Asia%2FTokyo",
    );
    await getGitHubAuthUrl();
    expect(mockApiClientGet).toHaveBeenLastCalledWith(
      "/api/v1/auth/github/login?locale=ja&timezone=Asia%2FTokyo",
    );
  });

  it("joins them to accepted_terms with &", async () => {
    localStorage.setItem("kagura_locale", "ja");
    await getGitHubAuthUrl("2026-09");
    const url = new URL(mockApiClientGet.mock.lastCall?.[0], "http://x");
    expect(url.pathname).toBe("/api/v1/auth/github/login");
    expect(url.search).toBe(
      "?accepted_terms=2026-09&locale=ja&timezone=Asia%2FTokyo",
    );
    expect(Object.fromEntries(url.searchParams)).toEqual({
      accepted_terms: "2026-09",
      locale: "ja",
      timezone: "Asia/Tokyo",
    });
  });

  it("omits the time zone when Intl throws", async () => {
    vi.restoreAllMocks();
    stubTimeZone(new RangeError("no tz support"));
    await getAuthUrl();
    expect(mockApiClientGet).toHaveBeenLastCalledWith(
      "/api/v1/auth/google/login?locale=en",
    );
  });
});

describe("loginWithPassword — return_to encoding via returnToParam", () => {
  it("omits ?return_to when returnTo is not provided", async () => {
    await loginWithPassword("user", "pass");
    expect(mockApiClientPost).toHaveBeenCalledWith("/api/v1/auth/login", {
      login_id: "user",
      password: "pass",
    });
  });

  it("appends ?return_to with encoded value when returnTo is a simple path", async () => {
    await loginWithPassword("user", "pass", "/dashboard");
    expect(mockApiClientPost).toHaveBeenCalledWith(
      "/api/v1/auth/login?return_to=%2Fdashboard",
      { login_id: "user", password: "pass" },
    );
  });

  it("encodes URL-special characters (& ? # =) so they survive transport", async () => {
    await loginWithPassword("user", "pass", "/foo?bar=baz&qux#frag");
    expect(mockApiClientPost).toHaveBeenCalledWith(
      "/api/v1/auth/login?return_to=%2Ffoo%3Fbar%3Dbaz%26qux%23frag",
      { login_id: "user", password: "pass" },
    );
  });

  it("encodes whitespace (space, tab, newline)", async () => {
    await loginWithPassword("user", "pass", "/path with\ttab\nnewline");
    const url = mockApiClientPost.mock.calls[0][0];
    expect(url).toBe(
      "/api/v1/auth/login?return_to=%2Fpath%20with%09tab%0Anewline",
    );
  });

  it("encodes multi-byte Unicode characters (Japanese)", async () => {
    await loginWithPassword("user", "pass", "/ワークスペース");
    const url = mockApiClientPost.mock.calls[0][0];
    expect(url).toBe(
      "/api/v1/auth/login?return_to=%2F%E3%83%AF%E3%83%BC%E3%82%AF%E3%82%B9%E3%83%9A%E3%83%BC%E3%82%B9",
    );
  });

  it("encodes emoji (4-byte UTF-8)", async () => {
    await loginWithPassword("user", "pass", "/🚀");
    const url = mockApiClientPost.mock.calls[0][0];
    expect(url).toBe("/api/v1/auth/login?return_to=%2F%F0%9F%9A%80");
  });

  it("double-encodes already-encoded sequences (caller contract: pass raw paths)", async () => {
    // encodeURIComponent("%20") → "%2520". Documents the one-way encoder contract.
    // Callers should pass raw paths; pre-encoded input is treated as literal text.
    await loginWithPassword("user", "pass", "/foo%20bar");
    const url = mockApiClientPost.mock.calls[0][0];
    expect(url).toBe("/api/v1/auth/login?return_to=%2Ffoo%2520bar");
  });
});

describe("verifyMfa — return_to encoding delegates to returnToParam (smoke)", () => {
  it("omits ?return_to when returnTo is not provided", async () => {
    await verifyMfa("session-token", "123456");
    expect(mockApiClientPost).toHaveBeenCalledWith("/api/v1/auth/mfa/verify", {
      mfa_session_token: "session-token",
      totp_code: "123456",
    });
  });

  it("appends ?return_to with encoded value when returnTo is provided", async () => {
    await verifyMfa("session-token", "123456", "/foo?bar=baz");
    expect(mockApiClientPost).toHaveBeenCalledWith(
      "/api/v1/auth/mfa/verify?return_to=%2Ffoo%3Fbar%3Dbaz",
      { mfa_session_token: "session-token", totp_code: "123456" },
    );
  });
});

describe("logout — scope (#1488 Phase 4)", () => {
  it("defaults to ending the whole session", async () => {
    // Callers written before multi-account existed call logout() bare. If this
    // ever defaulted to "current" they would silently start leaving accounts
    // signed in — a security-relevant change with no visible symptom.
    mockApiClientPost.mockResolvedValue({ success: true, session_ended: true });
    await logout();
    expect(mockApiClientPost).toHaveBeenCalledWith(
      "/api/v1/auth/logout?scope=all",
    );
  });

  it("sends the requested scope", async () => {
    mockApiClientPost.mockResolvedValue({
      success: true,
      session_ended: false,
    });
    await logout("current");
    expect(mockApiClientPost).toHaveBeenCalledWith(
      "/api/v1/auth/logout?scope=current",
    );
  });

  it("reports a surviving session so the caller reloads instead of leaving", async () => {
    mockApiClientPost.mockResolvedValue({
      success: true,
      session_ended: false,
      active_user_id: "bob",
    });
    await expect(logout("current")).resolves.toEqual({
      session_ended: false,
      active_user_id: "bob",
    });
  });

  it("reads a pre-#1488 response as a full sign-out", async () => {
    // During a blue/green rollout the old backend answers `{success: true}`
    // with no `session_ended`. It only ever ended the whole session, so `true`
    // describes what happened — not a blind default.
    mockApiClientPost.mockResolvedValue({ success: true });
    await expect(logout()).resolves.toEqual({
      session_ended: true,
      active_user_id: null,
    });
  });

  it("propagates a failure rather than reporting a sign-out that did not happen", async () => {
    mockApiClientPost.mockRejectedValue(new Error("network"));
    await expect(logout("all")).rejects.toThrow("network");
  });
});

describe("terms acceptance plumbing (#1665)", () => {
  it("getAuthUrl / getGitHubAuthUrl add ?accepted_terms when given", async () => {
    await getAuthUrl("2026-09");
    expect(mockApiClientGet).toHaveBeenLastCalledWith(
      `/api/v1/auth/google/login?accepted_terms=2026-09&${PREFS}`,
    );
    await getGitHubAuthUrl("a&b");
    expect(mockApiClientGet).toHaveBeenLastCalledWith(
      `/api/v1/auth/github/login?accepted_terms=a%26b&${PREFS}`,
    );
  });

  it("loginWithPassword sends accepted_terms in the body only when given", async () => {
    await loginWithPassword("user", "pass", undefined, "2026-09");
    expect(mockApiClientPost).toHaveBeenLastCalledWith("/api/v1/auth/login", {
      login_id: "user",
      password: "pass",
      accepted_terms: "2026-09",
    });
    await loginWithPassword("user", "pass");
    expect(mockApiClientPost).toHaveBeenLastCalledWith("/api/v1/auth/login", {
      login_id: "user",
      password: "pass",
    });
  });

  it("acceptTerms posts the version to /me/terms-acceptance", async () => {
    await acceptTerms("2026-09");
    expect(mockApiClientPost).toHaveBeenCalledWith(
      "/api/v1/me/terms-acceptance",
      { version: "2026-09" },
    );
  });
});

describe("password endpoints (#1678)", () => {
  it("posts the reset request, reset, set-up, set-up request and change", async () => {
    const {
      requestPasswordReset,
      resetPassword,
      setupPassword,
      requestPasswordSetup,
      changePassword,
    } = await import("./auth");
    mockApiClientPost.mockResolvedValue({});

    await requestPasswordReset("a@example.com");
    await resetPassword("tok", "New-Pass-123!");
    await setupPassword("tok2", "New-Pass-123!");
    await requestPasswordSetup();
    await changePassword("Old-Pass-123!", "New-Pass-123!");

    expect(mockApiClientPost.mock.calls).toEqual([
      ["/api/v1/auth/password/reset-request", { email: "a@example.com" }],
      [
        "/api/v1/auth/password/reset",
        { token: "tok", new_password: "New-Pass-123!" },
      ],
      [
        "/api/v1/auth/password/setup",
        { token: "tok2", new_password: "New-Pass-123!" },
      ],
      ["/api/v1/me/password/setup-request"],
      [
        "/api/v1/me/password/change",
        { current_password: "Old-Pass-123!", new_password: "New-Pass-123!" },
      ],
    ]);
  });
});

describe("removePassword (#1678)", () => {
  it("sends the current password in the DELETE body", async () => {
    const { removePassword } = await import("./auth");
    mockApiClientDelete.mockResolvedValue({});
    await removePassword("Old-Pass-123!");
    expect(mockApiClientDelete).toHaveBeenCalledWith("/api/v1/me/password", {
      body: JSON.stringify({ current_password: "Old-Pass-123!" }),
    });
  });
});

describe("Turnstile token (#3243)", () => {
  it("is left out of the sign-in and reset requests when there is none", async () => {
    const { requestPasswordReset } = await import("./auth");
    await loginWithPassword("user", "pass", undefined, undefined, undefined);
    await requestPasswordReset("a@example.com");
    expect(mockApiClientPost.mock.calls).toEqual([
      ["/api/v1/auth/login", { login_id: "user", password: "pass" }],
      ["/api/v1/auth/password/reset-request", { email: "a@example.com" }],
    ]);
  });

  it("rides the sign-in and reset request bodies when there is one", async () => {
    const { requestPasswordReset } = await import("./auth");
    await loginWithPassword("user", "pass", "/dashboard", "2026-09", "tok-1");
    await requestPasswordReset("a@example.com", "tok-2");
    expect(mockApiClientPost.mock.calls).toEqual([
      [
        "/api/v1/auth/login?return_to=%2Fdashboard",
        {
          login_id: "user",
          password: "pass",
          accepted_terms: "2026-09",
          turnstile_token: "tok-1",
        },
      ],
      [
        "/api/v1/auth/password/reset-request",
        { email: "a@example.com", turnstile_token: "tok-2" },
      ],
    ]);
  });
});
