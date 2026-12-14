/**
 * API Client Utility
 *
 * Provides a centralized fetch wrapper for communicating with the Kagura Memory Cloud backend API.
 * Handles authentication, error handling, and response parsing.
 */

import { normalizeGate, type FeatureGateFacts } from "@/lib/gates/featureGates";

export const API_BASE_URL =
  process.env.NEXT_PUBLIC_API_URL || "http://localhost:8080";

export interface ApiErrorDetails {
  detail?: string;
  [key: string]: unknown;
}

export class ApiError extends Error {
  readonly error?: string; // Error code from backend (e.g., "RES-001", "AUTH-001")
  readonly status: number;
  readonly details?: ApiErrorDetails;
  /**
   * #1644: the plan / quota / deployment / role / allowlist refusal this
   * error carries, normalised once here so no page re-parses `details` or
   * matches server prose. `undefined` when the error is not a gate refusal —
   * including every bare 403/429 with no semantic code. Carries no
   * `canUpgrade` (that needs React context): `useErrorGate` lifts it.
   */
  readonly gate?: FeatureGateFacts;

  constructor(init: {
    error?: string;
    message: string;
    status: number;
    details?: unknown;
    gate?: FeatureGateFacts;
  }) {
    super(init.message);
    this.name = "ApiError";
    this.error = init.error;
    this.status = init.status;
    this.details = init.details as ApiErrorDetails | undefined;
    this.gate = init.gate;
  }
}

/**
 * #3162: the two refusals of the sign-in policy (`REQUIRE_MFA_FOR_PASSWORD`).
 * `AUTH-311`: the session is held at the second-step set-up page.
 * `AUTH-313`: the active account must sign in again with its second step.
 */
export type SignInPolicyRefusal = "AUTH-311" | "AUTH-313";

type SignInPolicyListener = (code: SignInPolicyRefusal, endpoint: string) => void;

let signInPolicyListener: SignInPolicyListener | null = null;

/**
 * Register the one listener (`AuthProvider`) told about a sign-in policy
 * refusal; `null` unregisters it. Never called for `GET /auth/me` itself (the
 * listener's answer re-reads it), and never for a plain 401: a wrong code at
 * the second-step set-up is a 401 too.
 */
export function setSignInPolicyListener(listener: SignInPolicyListener | null): void {
  signInPolicyListener = listener;
}

const AUTH_ME_PATH = "/api/v1/auth/me";

function notifySignInPolicy(endpoint: string, errorCode: unknown): void {
  if (errorCode !== "AUTH-311" && errorCode !== "AUTH-313") return;
  if (endpoint.split("?")[0] === AUTH_ME_PATH) return;
  signInPolicyListener?.(errorCode, endpoint);
}

export class ApiClient {
  private baseUrl: string;

  constructor(baseUrl: string = API_BASE_URL) {
    this.baseUrl = baseUrl;
  }

  /**
   * Generic fetch wrapper with error handling
   */
  private async fetch<T>(
    endpoint: string,
    options: RequestInit = {},
  ): Promise<T> {
    const url = `${this.baseUrl}${endpoint}`;

    const defaultHeaders: HeadersInit = {
      "Content-Type": "application/json",
    };

    // Merge headers
    const headers = {
      ...defaultHeaders,
      ...(options.headers || {}),
    };

    try {
      const response = await fetch(url, {
        ...options,
        headers,
        credentials: "include", // Include cookies for session management
      });

      // Handle non-OK responses
      if (!response.ok) {
        const errorBody = await response.text();
        let errorDetails;
        try {
          errorDetails = JSON.parse(errorBody);
        } catch {
          // #2384: a plain-text body is the message; a proxy's HTML error
          // page is not, so it falls through to the HTTP status below.
          errorDetails = {
            message: /^\s*</.test(errorBody) ? "" : errorBody,
          };
        }

        // Backend returns { error: "RES-001", message: "...", details: {...} }
        // FastAPI may also return { detail: "..." }. Strings only (#2384): an
        // array `detail` (FastAPI's default 422) is not a message.
        const errorMessage =
          (typeof errorDetails.message === "string" && errorDetails.message) ||
          (typeof errorDetails.detail === "string" && errorDetails.detail) ||
          (response.statusText
            ? `HTTP ${response.status}: ${response.statusText}`
            : `HTTP ${response.status}`);
        const errorCode = errorDetails.error;

        // #992: the canonical 422 envelope is { error: "VAL-001", message,
        // details: { errors: [{loc, msg, type}] } }. Existing field-validation
        // consumers read `details.detail` (the legacy FastAPI array shape).
        // Alias `errors` -> `detail` here, at the single transport choke point,
        // so field-level messages keep rendering without every call site
        // learning the new key. (String-`detail` errors from not-yet-converted
        // raw-HTTPException endpoints have no `errors` key and are untouched.)
        let details = errorDetails.details || errorDetails;
        if (
          details &&
          typeof details === "object" &&
          Array.isArray((details as { errors?: unknown }).errors) &&
          (details as { detail?: unknown }).detail === undefined
        ) {
          details = {
            ...details,
            detail: (details as { errors: unknown[] }).errors,
          };
        }

        // #992 Phase 2: the global StarletteHTTPException handler reshapes a raw
        // string-`detail` error into { error: "HTTP-<status>", message,
        // details: {} }. Consumers that read `apiError.details.detail` (the
        // legacy string) for non-422 errors would otherwise see `undefined`.
        // Alias `detail` back to the top-level message string here, at the same
        // transport choke point, so those call sites keep rendering. Scoped to
        // the reshaped `HTTP-*` placeholder code ONLY, so it never injects a
        // synthetic `detail` into a canonical MemoryCloudException body (whose
        // `error` is a semantic code and whose `details` are authoritative).
        // Dict-`detail` reshaped errors already carry `details.detail` (the
        // handler preserves the object), so this guard's `detail === undefined`
        // check leaves them untouched.
        if (
          details &&
          typeof details === "object" &&
          typeof errorCode === "string" &&
          errorCode.startsWith("HTTP-") &&
          (details as { detail?: unknown }).detail === undefined &&
          (details as { errors?: unknown }).errors === undefined &&
          typeof errorDetails.message === "string" &&
          errorDetails.message.length > 0
        ) {
          details = { ...details, detail: errorDetails.message };
        }

        // #1644: the third and last normalisation at this choke point. It runs
        // after both #992 aliases so it sees the already-aliased `details`, and
        // it derives the gate from `details.gate` or, for an older server, the
        // semantic error code — never from the status alone.
        const gate = normalizeGate(
          response.status,
          typeof errorCode === "string" ? errorCode : undefined,
          details && typeof details === "object" && !Array.isArray(details)
            ? (details as Record<string, unknown>)
            : undefined,
        );

        // #3162: tell AuthProvider, which re-reads the user (AUTH-311 shows the
        // set-up page) or signs the held account out (AUTH-313). The request
        // itself still fails as before.
        notifySignInPolicy(endpoint, errorCode);

        throw new ApiError({
          error: errorCode,
          message: errorMessage,
          status: response.status,
          details,
          gate,
        });
      }

      // Handle empty responses (e.g., 204 No Content)
      const contentLength = response.headers.get("content-length");
      const contentType = response.headers.get("content-type");

      // No content or empty body
      if (response.status === 204 || contentLength === "0" || !contentType) {
        return {} as T;
      }

      // Non-JSON response
      if (!contentType.includes("application/json")) {
        return {} as T;
      }

      return (await response.json()) as T;
    } catch (error) {
      // Re-throw ApiError
      if (error instanceof ApiError) {
        throw error;
      }

      // Wrap network errors
      throw new ApiError({
        message: error instanceof Error ? error.message : "Network error",
        status: 0,
        details: error,
      });
    }
  }

  /**
   * GET request
   */
  async get<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
    return this.fetch<T>(endpoint, {
      ...options,
      method: "GET",
    });
  }

  /**
   * POST request
   */
  async post<T>(
    endpoint: string,
    body?: unknown,
    options: RequestInit = {},
  ): Promise<T> {
    return this.fetch<T>(endpoint, {
      ...options,
      method: "POST",
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  /**
   * PUT request
   */
  async put<T>(
    endpoint: string,
    body?: unknown,
    options: RequestInit = {},
  ): Promise<T> {
    return this.fetch<T>(endpoint, {
      ...options,
      method: "PUT",
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  /**
   * PATCH request
   */
  async patch<T>(
    endpoint: string,
    body?: unknown,
    options: RequestInit = {},
  ): Promise<T> {
    return this.fetch<T>(endpoint, {
      ...options,
      method: "PATCH",
      body: body ? JSON.stringify(body) : undefined,
    });
  }

  /**
   * DELETE request
   */
  async delete<T>(endpoint: string, options: RequestInit = {}): Promise<T> {
    return this.fetch<T>(endpoint, {
      ...options,
      method: "DELETE",
    });
  }
}

// Singleton instance
export const apiClient = new ApiClient();

// ============================================================================
// User Profile API (Issue #221: i18n support)
// ============================================================================

export interface UserProfile {
  user_id: string;
  email: string;
  display_name: string | null;
  locale: string;
  created_at: string;
}

export interface UpdateUserProfileRequest {
  name?: string;
  display_name?: string;
  locale?: string;
  timezone?: string;
}

/**
 * Get current user profile
 */
export async function getUserProfile(): Promise<UserProfile> {
  return apiClient.get<UserProfile>("/api/v1/users/profile");
}

/**
 * Update current user profile
 */
export async function updateUserProfile(
  data: UpdateUserProfileRequest,
): Promise<UserProfile> {
  return apiClient.put<UserProfile>("/api/v1/users/profile", data);
}
