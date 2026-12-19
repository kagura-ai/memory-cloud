import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { getAuthConfig } = vi.hoisted(() => ({ getAuthConfig: vi.fn() }));
vi.mock("@/lib/auth/auth", () => ({ getAuthConfig }));

import {
  SETTLE_TIMEOUT_MS,
  __resetTurnstileSiteKey,
  refreshTurnstileSiteKey,
  useTurnstileSiteKey,
} from "./useTurnstileSiteKey";

// Cloudflare's documented dummy site key ("always passes").
const SITE_KEY = "1x00000000000000000000AA";
const CONFIG = {
  password_login_enabled: true,
  google_oauth_enabled: false,
  github_oauth_enabled: false,
};

beforeEach(() => {
  __resetTurnstileSiteKey();
  getAuthConfig.mockReset();
});

describe("useTurnstileSiteKey (#3243)", () => {
  it("gives the key /auth/config reports, read once", async () => {
    getAuthConfig.mockResolvedValue({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    const first = renderHook(() => useTurnstileSiteKey());
    expect(first.result.current.siteKey).toBeNull();
    await waitFor(() => expect(first.result.current.siteKey).toBe(SITE_KEY));
    const second = renderHook(() => useTurnstileSiteKey());
    expect(second.result.current.siteKey).toBe(SITE_KEY);
    expect(getAuthConfig).toHaveBeenCalledTimes(1);
  });

  it.each([
    ["null", { ...CONFIG, turnstile_site_key: null }],
    ["empty", { ...CONFIG, turnstile_site_key: "" }],
    ["absent (an older server)", CONFIG],
  ])(
    "is null when the key is %s, and that is cached",
    async (_name, config) => {
      getAuthConfig.mockResolvedValue(config);
      const first = renderHook(() => useTurnstileSiteKey());
      await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));
      await Promise.resolve();
      expect(first.result.current.siteKey).toBeNull();
      const second = renderHook(() => useTurnstileSiteKey());
      await Promise.resolve();
      expect(second.result.current.siteKey).toBeNull();
      expect(getAuthConfig).toHaveBeenCalledTimes(1);
    },
  );

  it("reads nothing while not enabled", () => {
    const { result } = renderHook(() => useTurnstileSiteKey(false));
    expect(result.current).toEqual({ siteKey: null, loading: false });
    expect(getAuthConfig).not.toHaveBeenCalled();
  });

  it("stays null when the read fails or throws, and reads again later", async () => {
    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    const first = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));
    expect(first.result.current.siteKey).toBeNull();

    getAuthConfig.mockImplementationOnce(() => {
      throw new Error("no client");
    });
    const second = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(2));
    expect(second.result.current.siteKey).toBeNull();

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    const third = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(third.result.current.siteKey).toBe(SITE_KEY));
  });

  it("refresh reads again and gives the key to every mounted form", async () => {
    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    const first = renderHook(() => useTurnstileSiteKey());
    const second = renderHook(() => useTurnstileSiteKey());
    const idle = renderHook(() => useTurnstileSiteKey(false));
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));
    expect(first.result.current.siteKey).toBeNull();

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    await act(async () => {
      expect(await refreshTurnstileSiteKey()).toBe(SITE_KEY);
    });

    expect(first.result.current.siteKey).toBe(SITE_KEY);
    expect(second.result.current.siteKey).toBe(SITE_KEY);
    // A form that is not reading (closed) is left alone.
    expect(idle.result.current.siteKey).toBeNull();
    expect(getAuthConfig).toHaveBeenCalledTimes(2);
  });

  it("refresh replaces a cached 'off' and survives a failed read", async () => {
    getAuthConfig.mockResolvedValueOnce(CONFIG);
    const form = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));

    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    await act(async () => {
      expect(await refreshTurnstileSiteKey()).toBeNull();
    });
    expect(form.result.current.siteKey).toBeNull();

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    await act(async () => {
      await refreshTurnstileSiteKey();
    });
    expect(form.result.current.siteKey).toBe(SITE_KEY);

    form.unmount();
    getAuthConfig.mockResolvedValueOnce(CONFIG);
    await act(async () => {
      await refreshTurnstileSiteKey();
    });
    // An unmounted form is no longer told.
    expect(form.result.current.siteKey).toBe(SITE_KEY);
  });
});

describe("useTurnstileSiteKey loading (#3243)", () => {
  it("is loading until the read answers with a key", async () => {
    let answer: (config: unknown) => void = () => {};
    getAuthConfig.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    const form = renderHook(() => useTurnstileSiteKey());
    expect(form.result.current).toEqual({ siteKey: null, loading: true });

    await act(async () => {
      answer({ ...CONFIG, turnstile_site_key: SITE_KEY });
    });
    expect(form.result.current).toEqual({ siteKey: SITE_KEY, loading: false });
  });

  it("is loading until the read answers that Turnstile is off", async () => {
    getAuthConfig.mockResolvedValue(CONFIG);
    const form = renderHook(() => useTurnstileSiteKey());
    expect(form.result.current.loading).toBe(true);
    await waitFor(() =>
      expect(form.result.current).toEqual({ siteKey: null, loading: false }),
    );
  });

  it("is settled from the first render once the answer is cached", async () => {
    getAuthConfig.mockResolvedValue(CONFIG);
    const first = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(first.result.current.loading).toBe(false));

    const seen: boolean[] = [];
    renderHook(() => {
      const state = useTurnstileSiteKey();
      seen.push(state.loading);
      return state;
    });
    expect(seen).not.toContain(true);
  });

  it("stops loading when the read fails, without a key", async () => {
    getAuthConfig.mockRejectedValue(new Error("down"));
    const form = renderHook(() => useTurnstileSiteKey());
    expect(form.result.current.loading).toBe(true);
    await waitFor(() =>
      expect(form.result.current).toEqual({ siteKey: null, loading: false }),
    );
  });

  it("is not loading while not enabled, and loads once enabled", async () => {
    getAuthConfig.mockResolvedValue({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    const form = renderHook(
      ({ enabled }: { enabled: boolean }) => useTurnstileSiteKey(enabled),
      { initialProps: { enabled: false } },
    );
    expect(form.result.current.loading).toBe(false);

    const seen: boolean[] = [];
    form.rerender({ enabled: true });
    seen.push(form.result.current.loading);
    // Loading from the render that enabled it: no settled-looking frame first.
    expect(seen).toEqual([true]);
    await waitFor(() =>
      expect(form.result.current).toEqual({
        siteKey: SITE_KEY,
        loading: false,
      }),
    );
  });

  it("stops loading when the read does not answer in time", async () => {
    vi.useFakeTimers();
    try {
      let answer: (config: unknown) => void = () => {};
      getAuthConfig.mockReturnValue(
        new Promise((resolve) => {
          answer = resolve;
        }),
      );
      const form = renderHook(() => useTurnstileSiteKey());
      await act(async () => {
        vi.advanceTimersByTime(SETTLE_TIMEOUT_MS - 1);
      });
      expect(form.result.current.loading).toBe(true);
      await act(async () => {
        vi.advanceTimersByTime(1);
      });
      expect(form.result.current).toEqual({ siteKey: null, loading: false });

      // A late answer still brings the key.
      await act(async () => {
        answer({ ...CONFIG, turnstile_site_key: SITE_KEY });
      });
      expect(form.result.current).toEqual({
        siteKey: SITE_KEY,
        loading: false,
      });
    } finally {
      vi.useRealTimers();
    }
  });

  it("stays settled during a refresh", async () => {
    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    const form = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(form.result.current.loading).toBe(false));

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    await act(async () => {
      await refreshTurnstileSiteKey();
    });
    expect(form.result.current).toEqual({ siteKey: SITE_KEY, loading: false });
  });
});
