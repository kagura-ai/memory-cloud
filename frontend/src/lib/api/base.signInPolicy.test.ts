/**
 * The API client tells AuthProvider about a refusal of the sign-in policy
 * (#3162): `AUTH-311` and `AUTH-313` only, never a plain 401 (a wrong code at
 * the second-step set-up is one), and never for `GET /auth/me` itself.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { normalizeGate } from "@/lib/gates/featureGates";
import { ApiClient, ApiError, setSignInPolicyListener } from "./base";

function respond(status: number, body: unknown) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } })),
  );
}

const listener = vi.fn();
const client = new ApiClient("http://api.test");

beforeEach(() => {
  listener.mockReset();
  setSignInPolicyListener(listener);
});
afterEach(() => {
  setSignInPolicyListener(null);
  vi.unstubAllGlobals();
});

describe("sign-in policy listener", () => {
  it.each([
    [403, "AUTH-311"],
    [401, "AUTH-313"],
  ])("fires for %s %s and the request still fails", async (status, code) => {
    respond(status, { error: code, message: "m", details: {} });
    await expect(client.get("/api/v1/agents")).rejects.toBeInstanceOf(ApiError);
    expect(listener).toHaveBeenCalledExactlyOnceWith(code, "/api/v1/agents");
  });

  it("does not fire for a plain 401", async () => {
    respond(401, { error: "AUTH-001", message: "Invalid or already used verification code", details: {} });
    await expect(client.post("/api/v1/auth/mfa/enable", { code: "1" })).rejects.toBeInstanceOf(ApiError);
    respond(401, { error: "HTTP-401", message: "Not authenticated", details: {} });
    await expect(client.get("/api/v1/agents")).rejects.toBeInstanceOf(ApiError);
    expect(listener).not.toHaveBeenCalled();
  });

  it("does not fire for /auth/me itself", async () => {
    respond(401, { error: "AUTH-313", message: "m", details: {} });
    await expect(client.get("/api/v1/auth/me")).rejects.toBeInstanceOf(ApiError);
    await expect(client.get("/api/v1/auth/me?x=1")).rejects.toBeInstanceOf(ApiError);
    expect(listener).not.toHaveBeenCalled();
  });

  it("a 403 AUTH-311 is no plan or role gate", async () => {
    expect(normalizeGate(403, "AUTH-311", {})).toBeUndefined();
    respond(403, { error: "AUTH-311", message: "m", details: {} });
    const error = await client.get("/api/v1/agents").catch((e: unknown) => e);
    expect((error as ApiError).gate).toBeUndefined();
  });
});
