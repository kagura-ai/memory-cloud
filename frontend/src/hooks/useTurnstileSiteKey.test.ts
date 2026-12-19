import { act, renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { getAuthConfig } = vi.hoisted(() => ({ getAuthConfig: vi.fn() }));
vi.mock("@/lib/auth/auth", () => ({ getAuthConfig }));

import {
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
    expect(first.result.current).toBeNull();
    await waitFor(() => expect(first.result.current).toBe(SITE_KEY));
    const second = renderHook(() => useTurnstileSiteKey());
    expect(second.result.current).toBe(SITE_KEY);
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
      expect(first.result.current).toBeNull();
      const second = renderHook(() => useTurnstileSiteKey());
      await Promise.resolve();
      expect(second.result.current).toBeNull();
      expect(getAuthConfig).toHaveBeenCalledTimes(1);
    },
  );

  it("reads nothing while not enabled", () => {
    const { result } = renderHook(() => useTurnstileSiteKey(false));
    expect(result.current).toBeNull();
    expect(getAuthConfig).not.toHaveBeenCalled();
  });

  it("stays null when the read fails or throws, and reads again later", async () => {
    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    const first = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));
    expect(first.result.current).toBeNull();

    getAuthConfig.mockImplementationOnce(() => {
      throw new Error("no client");
    });
    const second = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(2));
    expect(second.result.current).toBeNull();

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    const third = renderHook(() => useTurnstileSiteKey());
    await waitFor(() => expect(third.result.current).toBe(SITE_KEY));
  });

  it("refresh reads again and gives the key to every mounted form", async () => {
    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    const first = renderHook(() => useTurnstileSiteKey());
    const second = renderHook(() => useTurnstileSiteKey());
    const idle = renderHook(() => useTurnstileSiteKey(false));
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));
    expect(first.result.current).toBeNull();

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    await act(async () => {
      expect(await refreshTurnstileSiteKey()).toBe(SITE_KEY);
    });

    expect(first.result.current).toBe(SITE_KEY);
    expect(second.result.current).toBe(SITE_KEY);
    // A form that is not reading (closed) is left alone.
    expect(idle.result.current).toBeNull();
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
    expect(form.result.current).toBeNull();

    getAuthConfig.mockResolvedValueOnce({
      ...CONFIG,
      turnstile_site_key: SITE_KEY,
    });
    await act(async () => {
      await refreshTurnstileSiteKey();
    });
    expect(form.result.current).toBe(SITE_KEY);

    form.unmount();
    getAuthConfig.mockResolvedValueOnce(CONFIG);
    await act(async () => {
      await refreshTurnstileSiteKey();
    });
    // An unmounted form is no longer told.
    expect(form.result.current).toBe(SITE_KEY);
  });
});
