import { createHash } from "node:crypto";
import { vi } from "vitest";

/**
 * Make `crypto.subtle.digest` answer in a microtask, so `act()` waits for it.
 * The real one answers from a thread pool. The digests are the real ones.
 */
export function stubInstantDigest() {
  return vi
    .spyOn(globalThis.crypto.subtle, "digest")
    .mockImplementation(async (_algorithm, data) => {
      const hash = createHash("sha256").update(data as Uint8Array).digest();
      return new Uint8Array(hash).buffer;
    });
}
