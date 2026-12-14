"use client";

/**
 * Authentication Context
 *
 * Provides user authentication state and methods throughout the application.
 */

import {
  createContext,
  useContext,
  useEffect,
  useRef,
  useState,
  ReactNode,
} from "react";
import { useRouter } from "next/navigation";
import {
  getCurrentUser,
  logout as logoutApi,
  type LogoutScope,
  type User,
} from "@/lib/auth/auth";
import { setSignInPolicyListener } from "@/lib/api/base";
import { clearIdentityScopedClientState } from "@/lib/auth/clearClientState";

/**
 * #3162: set before the page reloads as another account of the browser
 * session, after the active one had to sign in again; the set-up gate reads
 * it once to say why.
 */
export const HELD_ACCOUNT_SIGNED_OUT_KEY = "kagura.heldAccountSignedOut";

export interface AuthContextType {
  user: User | null;
  isLoading: boolean;
  isAuthenticated: boolean;
  /** Defaults to "all" — see the implementation for the two outcomes. */
  logout: (scope?: LogoutScope) => Promise<void>;
  refetchUser: () => Promise<User | null | undefined>;
  /**
   * #3162: the active account must sign in again with its second step. Signs
   * only that account out of the browser session (once per page), then
   * continues as another account it holds, or goes to /login.
   */
  signInAgain: () => Promise<void>;
  /**
   * #3162: while held, a sign-in-again refusal only clears the user instead
   * of leaving the page (the set-up gate shows its own "sign in again" step
   * after showing the recovery codes). Returns the release.
   */
  holdSignInAgain: () => () => void;
}

/**
 * #3162: 401 `AUTH-313`, the active account must sign in again with its
 * second step (`getCurrentUser` throws it). Kept here rather than imported:
 * pages mock the auth module whole.
 */
function isSignInAgainRequired(error: unknown): boolean {
  return (error as { error?: unknown } | null | undefined)?.error === "AUTH-313";
}

/** Exported for the set-up gate's nested provider (#3162). */
export const AuthContext = createContext<AuthContextType | undefined>(undefined);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [user, setUser] = useState<User | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const router = useRouter();
  // #3162: see signInAgain, holdSignInAgain and the listener below.
  const signInAgainStarted = useRef(false);
  const signInAgainHolds = useRef(0);
  const refetchInFlight = useRef<Promise<User | null | undefined> | null>(null);

  // Mock auth for development (controlled by environment variable)
  const useMockAuth =
    process.env.NODE_ENV === "development" &&
    process.env.NEXT_PUBLIC_ENABLE_MOCK_AUTH === "true";

  // #3162: REQUIRE_MFA_FOR_PASSWORD. The API client reports a refusal of the
  // sign-in policy here: `AUTH-311` re-reads the user once (the set-up gate
  // then shows), `AUTH-313` signs only the held account out.

  const signInAgain = async () => {
    if (signInAgainStarted.current) return;
    signInAgainStarted.current = true;
    let ended = true;
    try {
      ended = (await logoutApi("current")).session_ended;
    } catch (error) {
      console.error("Sign-out of the held account failed:", error);
    }
    clearIdentityScopedClientState();
    if (!ended) {
      try {
        window.sessionStorage.setItem(HELD_ACCOUNT_SIGNED_OUT_KEY, "1");
      } catch {
        // Storage unavailable: the reload still happens, without the notice.
      }
      window.location.assign("/");
      return;
    }
    setUser(null);
    router.push("/login");
  };

  const holdSignInAgain = () => {
    signInAgainHolds.current += 1;
    let released = false;
    return () => {
      if (released) return;
      released = true;
      signInAgainHolds.current -= 1;
    };
  };

  const fetchUser = async () => {
    try {
      setIsLoading(true);

      // Use mock user if enabled
      if (useMockAuth) {
        console.warn("⚠️ MOCK AUTH ENABLED - Development only!");
        setUser({
          id: "mock-dev-user-001",
          email: "dev@localhost",
          name: "Developer (Mock)",
          picture: "",
          role: "admin",
        });
        setIsLoading(false);
        return;
      }

      const currentUser = await getCurrentUser();
      setUser(currentUser);
    } catch (error) {
      if (isSignInAgainRequired(error)) {
        if (signInAgainHolds.current === 0) void signInAgain();
      } else {
        console.error("Failed to fetch user:", error);
      }
      setUser(null);
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    fetchUser();
  }, []);

  const refetchOnce = () => {
    refetchInFlight.current ??= refetchUser().finally(() => {
      refetchInFlight.current = null;
    });
    return refetchInFlight.current;
  };

  useEffect(() => {
    setSignInPolicyListener((code) => {
      if (code === "AUTH-313" && signInAgainHolds.current === 0) {
        void signInAgain();
        return;
      }
      void refetchOnce();
    });
    return () => setSignInPolicyListener(null);
    // The handlers read refs and stable setters only.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  /**
   * Sign out — of the active account, or of every account (#1488 Phase 4).
   *
   * Defaults to "all", so the callers that predate multi-account behave
   * exactly as they did.
   *
   * Two outcomes, and they need different navigations:
   *
   * - the session ENDED → there is no identity left, so go to /login;
   * - the session SURVIVED (another account is now active) → a hard reload,
   *   for the same reason switching accounts does one (see
   *   `useAccountSwitcher.switchTo`): the active workspace is a per-user
   *   column and several providers cache per-user data, so a client-side
   *   route change would leave the departed account's workspace and contexts
   *   on screen under the new identity.
   *
   * Push to /login directly instead of '/' to bypass the RootPage redirect.
   * RootPage's synchronous Server Component redirect interacts badly with
   * Next.js 16 Turbopack perf instrumentation, raising a TypeError on
   * `performance.measure('​RootPage', ...)` with a negative time stamp
   * when the navigation happens via client-side router.push.
   */
  const logout = async (scope: LogoutScope = "all") => {
    try {
      const result = await logoutApi(scope);
      // Both outcomes change who the cached data belongs to.
      clearIdentityScopedClientState();

      if (!result.session_ended) {
        window.location.assign("/");
        return;
      }
      setUser(null);
      router.push("/login");
    } catch (error) {
      console.error("Logout failed:", error);
      // Conservative on failure: never leave the UI looking signed in when the
      // user asked to leave. If the session is in fact still alive, /login
      // bounces back — self-correcting, unlike a stale authenticated view.
      clearIdentityScopedClientState();
      setUser(null);
      router.push("/login");
    }
  };

  /**
   * In-session silent refresh.
   *
   * MUST NOT flip `isLoading` — toggling it would unmount the authenticated
   * subtree via DashboardContent's spinner gate (layout.tsx), destroying the
   * state of inner Contexts (WorkspaceProvider, MemoryContextProvider)
   * mid-flow. See issue #678 for the tree-killer pattern.
   *
   * Transient refetch errors do NOT log the user out — a network blip should
   * not eject a logged-in session. Definitive auth failures (401) DO clear the
   * session. Two paths reach that outcome:
   *   - `getCurrentUser` returns null for a 401 under its current public
   *     contract (see its docblock in `lib/auth/auth.ts`); the success path
   *     then `setUser(null)`-s.
   *   - If a 401 ever surfaces as a thrown error instead, the catch below
   *     branches on `status === 401` and clears the user directly. This makes
   *     the 401-vs-transient distinction explicit at the AuthContext layer and
   *     removes the implicit dependency on `getCurrentUser`'s null-for-401
   *     contract (issue #683).
   * Either way the user lands on null, triggering the normal
   * redirect-to-login path through DashboardContent.
   *
   * In dev mock-auth mode (`useMockAuth`), refetch is a no-op — the mock
   * identity is static and the real `getCurrentUser` would 401 against the
   * dev backend, clearing the mock user.
   */
  const refetchUser = async () => {
    if (useMockAuth) {
      return user;
    }
    try {
      const currentUser = await getCurrentUser();
      setUser(currentUser);
      return currentUser;
    } catch (error) {
      const status = (error as { status?: number } | null | undefined)?.status;
      if (status === 401) {
        // Definitive auth failure — fall through the normal logout path.
        // #3162: an account that must sign in again leaves the browser
        // session on its own (the page then reloads as another account or
        // goes to /login), unless the set-up gate holds the page.
        if (isSignInAgainRequired(error) && signInAgainHolds.current === 0) {
          void signInAgain();
          return null;
        }
        setUser(null);
        return null;
      } else {
        // Transient (5xx, network, etc.) — preserve current user state.
        console.error("Failed to refetch user (silent, transient):", error);
      }
    }
  };

  const value: AuthContextType = {
    user,
    isLoading,
    isAuthenticated: user !== null,
    logout,
    refetchUser,
    signInAgain,
    holdSignInAgain,
  };

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const context = useContext(AuthContext);
  if (context === undefined) {
    throw new Error("useAuth must be used within an AuthProvider");
  }
  return context;
}
