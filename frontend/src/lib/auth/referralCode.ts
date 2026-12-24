/**
 * Referral codes on the client (#3310).
 *
 * A code reaches the app before its holder has a session: from
 * `/login?ref=<code>` or typed on the login page. It is kept in localStorage
 * for 24 hours after it was last entered, so any tab of the browser finds it
 * (the emailed link of an email sign-up opens in a new one), and redeemed once
 * after the sign-in (`ReferralRedeemer`). It is sent to the redeem endpoint only: never put in
 * the sign-in provider's URL or in `return_to`.
 *
 * It belongs to the sign-up that follows it: only an account created after the
 * code was first entered redeems it. On a shared computer the next person to
 * sign in may be somebody else, whose older account must not be referred by a
 * stranger.
 *
 * It leaves storage before the redeem call (and goes back when the call failed
 * without a decision), on expiry, when an older account
 * signs in, and when the login page finds out late that its visitor was signed
 * in. A sign-out does not remove it: a new account may have to sign in again
 * before its first page. The callers run nothing here unless
 * `features.referrals` is on.
 */

/** The parameter of `/login?ref=<code>`. */
export const REFERRAL_PARAM = "ref";

/** The characters of a minted code, up to the length the API accepts. */
export const REFERRAL_CODE_PATTERN = /^[A-Za-z0-9_-]{1,24}$/;

/** localStorage key of the waiting code (`KeptCode`). */
export const REFERRAL_CODE_STORAGE_KEY = "kagura:referral-code";

// As long as the return path of an email sign-up (`emailSignup.ts`).
const REFERRAL_CODE_TTL_MS = 24 * 60 * 60 * 1000;

// How much older than the code an account may be: the times are rounded and
// travel over the network.
const TOLERANCE_MS = 5 * 60 * 1000;

/**
 * localStorage key of how the last redeems sent from here ended, by a digest of
 * user and code (`RedeemRecord`): it outlives a sign-out, so it names neither.
 * When the same user opens the same link again, an `answered` one (paid or
 * refused) is not sent again, and a `failed` one is, although the account may
 * be older than the code by then.
 *
 * A browser without `crypto.subtle` (a page not served over HTTPS) keeps no
 * record: a repeat right after the sign-up gets the server's answer, "already
 * used"; a later one finds the account older than the code.
 */
export const REFERRAL_CLAIM_KEY = "kagura:referral-claim";

export function isReferralCode(value: unknown): value is string {
  return typeof value === "string" && REFERRAL_CODE_PATTERN.test(value);
}

/** The link an inviter shares. */
export function referralLink(origin: string, code: string): string {
  return `${origin}/login?${REFERRAL_PARAM}=${encodeURIComponent(code)}`;
}

/**
 * The code in what someone typed or pasted: a bare code, or a whole referral
 * link, also without its scheme or host (`app.example.com/login?ref=...`,
 * `/login?ref=...`). Anything else is `null`.
 */
export function parseReferralCodeInput(value: string): string | null {
  const trimmed = value.trim();
  if (REFERRAL_CODE_PATTERN.test(trimmed)) return trimmed;
  // Not left to `new URL`: it reads the host of "localhost:3000/login" as a
  // scheme. Only the path and the parameter are used, never the host.
  let absolute = trimmed;
  if (trimmed.startsWith("/")) absolute = `https://app.invalid${trimmed}`;
  else if (!/^https?:\/\//i.test(trimmed)) absolute = `https://${trimmed}`;
  let url: URL;
  try {
    url = new URL(absolute);
  } catch {
    return null;
  }
  if (url.pathname.replace(/\/$/, "") !== "/login") return null;
  const code = url.searchParams.get(REFERRAL_PARAM);
  return isReferralCode(code) ? code : null;
}

/** Whether the server decided, or nothing was (busy, server, network). */
export type RedeemOutcome = "answered" | "failed";

interface RedeemRecord {
  outcome: RedeemOutcome;
  /** `Date.now()`: the oldest record leaves first. */
  at: number;
}

const MAX_RECORDS = 5;

/** The key of a user's redeem of a code; null when it cannot be computed. */
async function recordKey(userId: string, code: string): Promise<string | null> {
  try {
    const digest = await globalThis.crypto.subtle.digest(
      "SHA-256",
      new TextEncoder().encode(`${userId}\n${code}`),
    );
    return Array.from(new Uint8Array(digest), (byte) =>
      byte.toString(16).padStart(2, "0"),
    )
      .join("")
      .slice(0, 32);
  } catch {
    return null;
  }
}

/** The stored records that are well-formed. */
function readRecords(): Map<string, RedeemRecord> {
  const records = new Map<string, RedeemRecord>();
  let stored: unknown;
  try {
    stored = JSON.parse(
      window.localStorage.getItem(REFERRAL_CLAIM_KEY) ?? "null",
    );
  } catch {
    return records;
  }
  if (typeof stored !== "object" || stored === null) return records;
  for (const [key, value] of Object.entries(stored)) {
    const { outcome, at } = (value ?? {}) as Partial<RedeemRecord>;
    if (
      /^[0-9a-f]{32}$/.test(key) &&
      (outcome === "answered" || outcome === "failed") &&
      typeof at === "number"
    ) {
      records.set(key, { outcome, at });
    }
  }
  return records;
}

/** Times are `Date.now()` of this browser. */
export interface KeptCode {
  code: string;
  /** First entered: an older account does not redeem it. */
  keptAt: number;
  /** Last entered: it expires 24 hours later. */
  seenAt: number;
}

/** A stored value, checked like any other input. */
function parseKept(raw: string | null): KeptCode | null {
  if (raw === null) return null;
  try {
    const kept = JSON.parse(raw) as Partial<KeptCode> | null;
    if (
      typeof kept?.keptAt !== "number" ||
      typeof kept.seenAt !== "number" ||
      kept.keptAt > kept.seenAt ||
      !isReferralCode(kept.code)
    ) {
      return null;
    }
    const age = Date.now() - kept.seenAt;
    if (!(age >= -TOLERANCE_MS && age <= REFERRAL_CODE_TTL_MS)) return null;
    return { code: kept.code, keptAt: kept.keptAt, seenAt: kept.seenAt };
  } catch {
    return null;
  }
}

/**
 * Keep a valid code for after the sign-in: `"kept"`, or `"held"` when the same
 * code was waiting already. That one keeps its first time, so an account
 * created between the two visits still redeems it, and lives 24 hours from now.
 * `null` when it could not be kept.
 */
export function rememberReferralCode(code: string): "kept" | "held" | null {
  if (!isReferralCode(code)) return null;
  try {
    const { localStorage } = window;
    const now = Date.now();
    const waiting = parseKept(localStorage.getItem(REFERRAL_CODE_STORAGE_KEY));
    const held = waiting?.code === code;
    const keptAt = held ? waiting.keptAt : now;
    const kept: KeptCode = { code, keptAt, seenAt: Math.max(now, keptAt) };
    localStorage.setItem(REFERRAL_CODE_STORAGE_KEY, JSON.stringify(kept));
    return held ? "held" : "kept";
  } catch {
    return null;
  }
}

/** Whether this browser holds a valid code. Removes one that is not. */
export function hasReferralCode(): boolean {
  try {
    const raw = window.localStorage.getItem(REFERRAL_CODE_STORAGE_KEY);
    if (raw === null) return false;
    if (parseKept(raw)) return true;
    window.localStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
  } catch {
    // Storage blocked: nothing usable was kept.
  }
  return false;
}

/** Drop the kept code; the last redeem stays known. Never throws. */
export function dropKeptReferralCode(): void {
  try {
    window.localStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
  } catch {
    // Storage blocked: nothing was kept either.
  }
}

/** A code taken for one series of redeem calls. */
export interface TakenCode {
  kept: KeptCode;
  /** Where `recordReferralRedeem` notes the end; null: nowhere. */
  record: string | null;
  /** This user's last redeem of it ended without a decision. */
  failedBefore: boolean;
}

/**
 * Take the kept code for one series of redeem calls of `account`. It is removed
 * here, before the first call, so a second effect run, a second tab or a reload
 * does not send it too. `null` when there is none, when it cannot be removed,
 * when the account is older than the code (unless its earlier redeem of it
 * failed), or when its redeem of it was answered already. An account whose
 * creation time is unknown takes nothing, and the code stays; it also stays
 * when `signal` is aborted by the time it would be removed.
 *
 * `createdAtLocal` is on this browser's clock, like the code's times.
 */
export async function takeReferralCode(
  account: { id: string; createdAtLocal?: number },
  signal?: AbortSignal,
): Promise<TakenCode | null> {
  const { id, createdAtLocal } = account;
  if (createdAtLocal === undefined || Number.isNaN(createdAtLocal)) return null;
  try {
    const { localStorage } = window;
    const waiting = parseKept(localStorage.getItem(REFERRAL_CODE_STORAGE_KEY));
    if (!waiting) {
      dropKeptReferralCode();
      return null;
    }
    const record = await recordKey(id, waiting.code);
    if (signal?.aborted) return null;
    // Nothing is awaited from here on: of two callers one finds the code.
    const kept = parseKept(localStorage.getItem(REFERRAL_CODE_STORAGE_KEY));
    if (!kept) return null;
    // Another code was entered meanwhile: its record is another one.
    if (kept.code !== waiting.code) return takeReferralCode(account, signal);
    localStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
    const last = record === null ? undefined : readRecords().get(record);
    if (last?.outcome === "answered") return null;
    const failedBefore = last?.outcome === "failed";
    if (!failedBefore && createdAtLocal < kept.keptAt - TOLERANCE_MS) {
      return null;
    }
    return { kept, record, failedBefore };
  } catch {
    return null;
  }
}

/**
 * Put a taken code back for a later attempt, with the times it had: neither its
 * 24 hours nor the accounts that may redeem it change. A code entered meanwhile
 * stays instead. Never throws.
 */
export function putBackReferralCode(kept: KeptCode): void {
  try {
    const { localStorage } = window;
    if (parseKept(localStorage.getItem(REFERRAL_CODE_STORAGE_KEY))) return;
    localStorage.setItem(REFERRAL_CODE_STORAGE_KEY, JSON.stringify(kept));
  } catch {
    // Storage blocked: the account settings still take the code.
  }
}

/** Note how the redeem of a taken code ended (`TakenCode.record`). Never throws. */
export function recordReferralRedeem(
  record: string | null,
  outcome: RedeemOutcome,
): void {
  if (record === null) return;
  try {
    const records = readRecords();
    records.delete(record);
    records.set(record, { outcome, at: Date.now() });
    const newest = [...records]
      .sort(([, a], [, b]) => a.at - b.at)
      .slice(-MAX_RECORDS);
    window.localStorage.setItem(
      REFERRAL_CLAIM_KEY,
      JSON.stringify(Object.fromEntries(newest)),
    );
  } catch {
    // Without the record the server still pays a user at most once.
  }
}
