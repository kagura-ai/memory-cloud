/**
 * Referral codes on the client (#3310).
 *
 * A code reaches the app before its holder has a session: from
 * `/login?ref=<code>` or typed on the login page. It is kept in localStorage
 * for up to 24 hours, so any tab of the browser finds it (the emailed link of
 * an email sign-up opens in a new one), and redeemed once after the sign-in
 * (`ReferralRedeemer`). It is sent to the redeem endpoint only: never put in
 * the sign-in provider's URL or in `return_to`.
 *
 * It belongs to the sign-up that follows it: only an account created after the
 * code was entered redeems it. On a shared computer the next person to sign in
 * may be somebody else, whose older account must not be referred by a stranger.
 *
 * It leaves storage before the redeem call, on expiry, when an older account
 * signs in, and when the login page finds out late that its visitor was signed
 * in. A sign-out does not remove it: a new account may have to sign in again
 * before its first page. The callers run nothing here unless
 * `features.referrals` is on.
 */

/** The parameter of `/login?ref=<code>`. */
export const REFERRAL_PARAM = "ref";

/** The characters of a minted code, up to the length the API accepts. */
export const REFERRAL_CODE_PATTERN = /^[A-Za-z0-9_-]{1,24}$/;

/** localStorage key of the waiting code: `{ code, keptAt }` (`Date.now()`). */
export const REFERRAL_CODE_STORAGE_KEY = "kagura:referral-code";

// As long as the return path of an email sign-up (`emailSignup.ts`).
const REFERRAL_CODE_TTL_MS = 24 * 60 * 60 * 1000;

// How far this browser's clock may be ahead of the server's.
const CLOCK_SKEW_MS = 5 * 60 * 1000;

/**
 * localStorage key of the last redeem sent from here:
 * `<user id> <code> <outcome>`. When the same user opens the same link again,
 * an `answered` one (paid or refused) is not sent again, and a `failed` one is,
 * although the account is older than the code by then.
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

function lastRedeem(
  userId: string,
  code: string,
  outcome: RedeemOutcome,
): string {
  return `${userId} ${code} ${outcome}`;
}

interface KeptCode {
  code: string;
  keptAt: number;
}

/** A stored value, checked like any other input. */
function parseKept(raw: string | null): KeptCode | null {
  if (raw === null) return null;
  try {
    const kept = JSON.parse(raw) as Partial<KeptCode> | null;
    if (typeof kept?.keptAt !== "number" || !isReferralCode(kept.code)) {
      return null;
    }
    const age = Date.now() - kept.keptAt;
    if (!(age >= -CLOCK_SKEW_MS && age <= REFERRAL_CODE_TTL_MS)) return null;
    return { code: kept.code, keptAt: kept.keptAt };
  } catch {
    return null;
  }
}

/**
 * Keep a valid code for after the sign-in: `"kept"`, or `"held"` when the same
 * code was waiting already. That one keeps its first time, so an account
 * created between the two visits still redeems it. `null` when it could not be
 * kept.
 */
export function rememberReferralCode(code: string): "kept" | "held" | null {
  if (!isReferralCode(code)) return null;
  try {
    const { localStorage } = window;
    if (
      parseKept(localStorage.getItem(REFERRAL_CODE_STORAGE_KEY))?.code === code
    ) {
      return "held";
    }
    const kept: KeptCode = { code, keptAt: Date.now() };
    localStorage.setItem(REFERRAL_CODE_STORAGE_KEY, JSON.stringify(kept));
    return "kept";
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

/**
 * Take the kept code for one redeem call of `account`. It is removed here,
 * before the call, so a second effect run, a second tab or a reload never sends
 * it again. `null` when there is none, when it cannot be removed, when the
 * account is older than the code (unless its earlier redeem of it failed), or
 * when its redeem of it was answered already. An account whose creation time is unknown takes nothing,
 * and the code stays.
 */
export function takeReferralCode(account: {
  id: string;
  created_at?: string | null;
}): string | null {
  const createdAt = Date.parse(account.created_at ?? "");
  if (Number.isNaN(createdAt)) return null;
  try {
    const { localStorage } = window;
    const raw = localStorage.getItem(REFERRAL_CODE_STORAGE_KEY);
    if (raw === null) return null;
    localStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
    const kept = parseKept(raw);
    if (!kept) return null;
    const last = localStorage.getItem(REFERRAL_CLAIM_KEY);
    if (last === lastRedeem(account.id, kept.code, "answered")) return null;
    if (last === lastRedeem(account.id, kept.code, "failed")) return kept.code;
    return createdAt >= kept.keptAt - CLOCK_SKEW_MS ? kept.code : null;
  } catch {
    return null;
  }
}

/** Note how this user's redeem of `code` ended. Never throws. */
export function recordReferralRedeem(
  userId: string,
  code: string,
  outcome: RedeemOutcome,
): void {
  try {
    window.localStorage.setItem(
      REFERRAL_CLAIM_KEY,
      lastRedeem(userId, code, outcome),
    );
  } catch {
    // Without the record the server still pays a user at most once.
  }
}
