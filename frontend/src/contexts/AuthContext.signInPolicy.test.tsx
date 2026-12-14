/**
 * AuthProvider's answer to a refusal of the sign-in policy (#3162).
 *
 * - `AUTH-311` (held at the set-up page): one re-read of the user, single
 *   flight; the re-read user carries `mfa_enrolment_required`.
 * - `AUTH-313` (the active account must sign in again), from any request or
 *   from `/auth/me` itself: sign only that account out of the browser session
 *   (`logout?scope=current`), once, then continue as the next account or go
 *   to /login. Not while the set-up page holds it.
 */
import { act, render, screen, waitFor } from "@testing-library/react";
import { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { ApiError } from "@/lib/api/base";
import type { LogoutScope, User } from "@/lib/auth/auth";
import { AuthProvider, HELD_ACCOUNT_SIGNED_OUT_KEY, useAuth } from "./AuthContext";

const { push, getCurrentUser, logout, listener } = vi.hoisted(() => ({
  push: vi.fn(),
  getCurrentUser: vi.fn(),
  logout: vi.fn(),
  listener: { current: null as ((code: string, endpoint: string) => void) | null },
}));
vi.mock("next/navigation", () => ({ useRouter: () => ({ push }) }));
vi.mock("@/lib/auth/auth", async () => ({
  ...(await vi.importActual<typeof import("@/lib/auth/auth")>("@/lib/auth/auth")),
  getCurrentUser: () => getCurrentUser(),
  logout: (scope?: LogoutScope) => logout(scope),
}));
vi.mock("@/lib/api/base", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/lib/api/base")>()),
  setSignInPolicyListener: (fn: ((code: string, endpoint: string) => void) | null) => {
    listener.current = fn;
  },
}));
vi.mock("@/lib/auth/clearClientState", () => ({ clearIdentityScopedClientState: vi.fn() }));

const ALICE: User = { id: "alice", email: "a@example.test", name: "Alice" };
const SIGN_IN_AGAIN = new ApiError({ error: "AUTH-313", message: "m", status: 401 });

function Probe({ hold = false }: { hold?: boolean }) {
  const { user, holdSignInAgain } = useAuth();
  useEffect(() => {
    if (!hold) return;
    return holdSignInAgain();
    // Once, like the set-up page holds it while shown.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [hold]);
  return <span data-testid="user">{user?.id ?? "none"}</span>;
}

const realLocation = Object.getOwnPropertyDescriptor(window, "location");
let assign: ReturnType<typeof vi.fn>;

async function renderSignedIn(hold = false) {
  render(
    <AuthProvider>
      <Probe hold={hold} />
    </AuthProvider>,
  );
  await waitFor(() => expect(screen.getByTestId("user").textContent).toBe("alice"));
}

beforeEach(() => {
  vi.clearAllMocks();
  getCurrentUser.mockResolvedValue(ALICE);
  logout.mockResolvedValue({ session_ended: false, active_user_id: "bob" });
  assign = vi.fn();
  Object.defineProperty(window, "location", {
    configurable: true,
    value: { assign, origin: "https://app.test", href: "https://app.test/" },
  });
  window.sessionStorage.clear();
});
afterEach(() => {
  if (realLocation) Object.defineProperty(window, "location", realLocation);
});

describe("AUTH-311", () => {
  it("re-reads the user once for a burst of refusals", async () => {
    await renderSignedIn();
    expect(getCurrentUser).toHaveBeenCalledTimes(1);
    let resolve: (user: User) => void = () => {};
    getCurrentUser.mockImplementationOnce(() => new Promise((r) => (resolve = r)));
    act(() => {
      listener.current?.("AUTH-311", "/api/v1/agents");
      listener.current?.("AUTH-311", "/api/v1/contexts");
    });
    await act(async () => resolve({ ...ALICE, mfa_enrolment_required: true }));
    expect(getCurrentUser).toHaveBeenCalledTimes(2);
    expect(logout).not.toHaveBeenCalled();
  });
});

describe("AUTH-313", () => {
  it("signs only the held account out and continues as the next one", async () => {
    await renderSignedIn();
    await act(async () => {
      listener.current?.("AUTH-313", "/api/v1/agents");
      listener.current?.("AUTH-313", "/api/v1/contexts");
    });
    expect(logout).toHaveBeenCalledExactlyOnceWith("current");
    expect(assign).toHaveBeenCalledWith("/");
    expect(window.sessionStorage.getItem(HELD_ACCOUNT_SIGNED_OUT_KEY)).toBe("1");
    expect(push).not.toHaveBeenCalled();
  });

  it("goes to /login when it was the last account", async () => {
    logout.mockResolvedValue({ session_ended: true, active_user_id: null });
    await renderSignedIn();
    await act(async () => listener.current?.("AUTH-313", "/api/v1/agents"));
    expect(push).toHaveBeenCalledWith("/login");
    expect(assign).not.toHaveBeenCalled();
  });

  it("from /auth/me at load does the same", async () => {
    getCurrentUser.mockRejectedValue(SIGN_IN_AGAIN);
    render(
      <AuthProvider>
        <Probe />
      </AuthProvider>,
    );
    await waitFor(() => expect(logout).toHaveBeenCalledExactlyOnceWith("current"));
  });

  it("while the set-up page holds it, only clears the user", async () => {
    await renderSignedIn(true);
    getCurrentUser.mockRejectedValue(SIGN_IN_AGAIN);
    await act(async () => listener.current?.("AUTH-313", "/api/v1/auth/mfa/enable"));
    await waitFor(() => expect(screen.getByTestId("user").textContent).toBe("none"));
    expect(logout).not.toHaveBeenCalled();
  });
});
