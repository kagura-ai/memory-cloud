import { renderHook, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { getAuthConfig } = vi.hoisted(() => ({ getAuthConfig: vi.fn() }));
vi.mock("@/lib/auth/auth", () => ({ getAuthConfig }));

import {
  __resetConfiguredSignInProviders,
  useConfiguredSignInProviders,
} from "./useConfiguredSignInProviders";

beforeEach(() => {
  __resetConfiguredSignInProviders();
  getAuthConfig.mockReset();
});

describe("useConfiguredSignInProviders (#3162)", () => {
  it("lists the providers /auth/config reports, read once", async () => {
    getAuthConfig.mockResolvedValue({
      password_login_enabled: false,
      google_oauth_enabled: false,
      github_oauth_enabled: true,
    });
    const first = renderHook(() => useConfiguredSignInProviders());
    await waitFor(() => expect(first.result.current).toEqual(["github"]));
    const second = renderHook(() => useConfiguredSignInProviders());
    expect(second.result.current).toEqual(["github"]);
    expect(getAuthConfig).toHaveBeenCalledTimes(1);
  });

  it("reads nothing while not enabled", () => {
    const { result } = renderHook(() => useConfiguredSignInProviders(false));
    expect(result.current).toBeNull();
    expect(getAuthConfig).not.toHaveBeenCalled();
  });

  it("stays unknown when the read fails, and reads again later", async () => {
    getAuthConfig.mockRejectedValueOnce(new Error("down"));
    const first = renderHook(() => useConfiguredSignInProviders());
    await waitFor(() => expect(getAuthConfig).toHaveBeenCalledTimes(1));
    expect(first.result.current).toBeNull();
    getAuthConfig.mockResolvedValueOnce({
      password_login_enabled: true,
      google_oauth_enabled: true,
      github_oauth_enabled: false,
    });
    const second = renderHook(() => useConfiguredSignInProviders());
    await waitFor(() => expect(second.result.current).toEqual(["google"]));
  });
});
