import { afterEach, describe, expect, it } from "vitest";
import { clientErrorRecord, maskedPath } from "./clientError";

describe("maskedPath", () => {
  it("replaces the token of an invitation or join link", () => {
    expect(maskedPath("/invite/abc123")).toBe("/invite/[token]");
    expect(maskedPath("/join/abc123")).toBe("/join/[token]");
    expect(maskedPath("/join/abc123/done")).toBe("/join/[token]/done");
  });

  it("leaves other paths as they are", () => {
    expect(maskedPath("/workspace/contexts")).toBe("/workspace/contexts");
    expect(maskedPath("/invite")).toBe("/invite");
    expect(maskedPath("/admin/join/abc")).toBe("/admin/join/abc");
  });
});

describe("clientErrorRecord", () => {
  const original = window.location.pathname;

  afterEach(() => {
    window.history.replaceState({}, "", original);
  });

  it("records the masked pathname on a join link", () => {
    window.history.replaceState({}, "", "/join/one-time-token?next=x");
    const record = clientErrorRecord(new Error("boom"), "global");
    expect(record.path).toBe("/join/[token]");
    expect(JSON.stringify(record.path)).not.toContain("one-time-token");
  });
});
