/**
 * The passkey second step of a password sign-in (#3162): `verifyMfaWithPasskey`
 * posts the pending token to `mfa/options`, asks the browser for an assertion,
 * posts it to `mfa/verify`, and resolves to the route's `redirect_url`. Every
 * failure is an `MfaPasskeyError` whose reason comes from where it stopped and
 * the HTTP status, never from server text.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  MfaPasskeyError,
  mfaPasskeyStepEnded,
  verifyMfaWithPasskey,
} from "./passkeys";

const TOKEN = "pending-token";
const fetchMock = vi.fn();
const getMock = vi.fn();

function jsonResponse(status: number, body: unknown): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "content-type": "application/json" },
  });
}

const OPTIONS = {
  challenge: "Y2hhbGxlbmdlLWNoYWxsZW5nZQ",
  allowCredentials: [{ type: "public-key", id: "AQID" }],
  userVerification: "required",
};

function assertion() {
  const bytes = new Uint8Array([1, 2, 3]).buffer;
  return {
    id: "AQID",
    rawId: bytes,
    type: "public-key",
    response: {
      authenticatorData: bytes,
      clientDataJSON: bytes,
      signature: bytes,
      userHandle: null,
    },
  };
}

function domError(name: string): Error {
  const error = new Error(name);
  error.name = name;
  return error;
}

async function reason(promise: Promise<unknown>): Promise<string> {
  try {
    await promise;
  } catch (error) {
    expect(error).toBeInstanceOf(MfaPasskeyError);
    return (error as MfaPasskeyError).reason;
  }
  throw new Error("expected a failure");
}

beforeEach(() => {
  fetchMock.mockReset();
  getMock.mockReset();
  vi.stubGlobal("fetch", fetchMock);
  vi.stubGlobal("navigator", { credentials: { get: getMock } });
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("verifyMfaWithPasskey", () => {
  it("posts the token, then the assertion, and resolves to redirect_url", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(200, OPTIONS))
      .mockResolvedValueOnce(jsonResponse(200, { redirect_url: "/profile" }));
    getMock.mockResolvedValue(assertion());

    await expect(verifyMfaWithPasskey(TOKEN, "/profile")).resolves.toBe(
      "/profile",
    );

    const [optionsUrl, optionsInit] = fetchMock.mock.calls[0] as [
      string,
      RequestInit,
    ];
    expect(optionsUrl).toMatch(/\/api\/v1\/auth\/passkeys\/mfa\/options$/);
    expect(JSON.parse(optionsInit.body as string)).toEqual({
      mfa_session_token: TOKEN,
    });
    const [verifyUrl, verifyInit] = fetchMock.mock.calls[1] as [
      string,
      RequestInit,
    ];
    expect(verifyUrl).toMatch(
      /\/api\/v1\/auth\/passkeys\/mfa\/verify\?return_to=%2Fprofile$/,
    );
    const body = JSON.parse(verifyInit.body as string);
    expect(body.mfa_session_token).toBe(TOKEN);
    expect(body.challenge).toBe(OPTIONS.challenge);
    expect(body.credential.rawId).toBe("AQID");
    // The prompt is an ordinary one, never conditional mediation.
    expect(getMock.mock.calls[0][0].mediation).toBe("optional");
  });

  it("sends no return_to when there is none", async () => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(200, OPTIONS))
      .mockResolvedValueOnce(jsonResponse(200, { redirect_url: "/" }));
    getMock.mockResolvedValue(assertion());
    await verifyMfaWithPasskey(TOKEN);
    expect(fetchMock.mock.calls[1][0]).toMatch(/\/mfa\/verify$/);
  });

  it.each([
    [401, "expired"],
    [429, "rateLimited"],
    [409, "unavailable"],
  ])("options %i is %s", async (status, expected) => {
    fetchMock.mockResolvedValueOnce(jsonResponse(status, { error: "X" }));
    expect(await reason(verifyMfaWithPasskey(TOKEN))).toBe(expected);
    expect(getMock).not.toHaveBeenCalled();
  });

  it.each([
    ["NotAllowedError", "cancelled"],
    ["AbortError", "cancelled"],
    ["InvalidStateError", "unavailable"],
  ])("a browser %s is %s", async (name, expected) => {
    fetchMock.mockResolvedValueOnce(jsonResponse(200, OPTIONS));
    getMock.mockRejectedValue(domError(name));
    expect(await reason(verifyMfaWithPasskey(TOKEN))).toBe(expected);
    expect(fetchMock).toHaveBeenCalledTimes(1);
  });

  it.each([
    [401, "rejected"],
    [429, "rateLimited"],
    [503, "incomplete"],
  ])("verify %i is %s", async (status, expected) => {
    fetchMock
      .mockResolvedValueOnce(jsonResponse(200, OPTIONS))
      .mockResolvedValueOnce(jsonResponse(status, { error: "X" }));
    getMock.mockResolvedValue(assertion());
    expect(await reason(verifyMfaWithPasskey(TOKEN))).toBe(expected);
  });
});

describe("mfaPasskeyStepEnded", () => {
  it("ends the step for the two 401s and an unfinished verify only", () => {
    expect(mfaPasskeyStepEnded("expired")).toBe(true);
    expect(mfaPasskeyStepEnded("rejected")).toBe(true);
    expect(mfaPasskeyStepEnded("incomplete")).toBe(true);
    expect(mfaPasskeyStepEnded("cancelled")).toBe(false);
    expect(mfaPasskeyStepEnded("unavailable")).toBe(false);
    expect(mfaPasskeyStepEnded("rateLimited")).toBe(false);
  });
});
