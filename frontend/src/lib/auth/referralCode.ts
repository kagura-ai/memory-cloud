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
 * It leaves storage before the redeem call, on expiry, and when the login page
 * finds out late that its visitor was signed in. A sign-out does not remove
 * it: a new account may have to sign in again before its first page. The
 * callers run nothing here unless `features.referrals` is on.
 */

/** The parameter of `/login?ref=<code>`. */
export const REFERRAL_PARAM = "ref";

/** The characters of a minted code, up to the length the API accepts. */
export const REFERRAL_CODE_PATTERN = /^[A-Za-z0-9_-]{1,24}$/;

/** localStorage key of the waiting code: `{ code, expiresAt }`. */
export const REFERRAL_CODE_STORAGE_KEY = "kagura:referral-code";

// As long as the return path of an email sign-up (`emailSignup.ts`).
const REFERRAL_CODE_TTL_MS = 24 * 60 * 60 * 1000;

/**
 * localStorage key of the last redeem sent from here: `<user id> <code>`. The
 * same user opening the same link again is not a new attempt; another user of
 * this browser is.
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

/** Keep a valid code for after the sign-in. False when it could not be kept. */
export function rememberReferralCode(code: string): boolean {
  if (!isReferralCode(code)) return false;
  try {
    window.localStorage.setItem(
      REFERRAL_CODE_STORAGE_KEY,
      JSON.stringify({ code, expiresAt: Date.now() + REFERRAL_CODE_TTL_MS }),
    );
    return true;
  } catch {
    return false;
  }
}

/** The code in a stored value, checked like any other input. */
function parseStored(raw: string): string | null {
  try {
    const stored = JSON.parse(raw) as {
      code?: unknown;
      expiresAt?: unknown;
    } | null;
    if (typeof stored?.expiresAt !== "number") return null;
    const left = stored.expiresAt - Date.now();
    if (!(left >= 0 && left <= REFERRAL_CODE_TTL_MS)) return null;
    return isReferralCode(stored.code) ? stored.code : null;
  } catch {
    return null;
  }
}

/** Whether this browser holds a valid code. Removes one that is not. */
export function hasReferralCode(): boolean {
  try {
    const raw = window.localStorage.getItem(REFERRAL_CODE_STORAGE_KEY);
    if (raw === null) return false;
    if (parseStored(raw)) return true;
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
 * Take the kept code for the one redeem call of `userId`. It is removed here,
 * before the call, so a second effect run, a second tab, a reload or a refusal
 * never sends it again. `null` when there is none, when it cannot be removed,
 * or when this user sent the same one already.
 */
export function claimReferralCode(userId: string): string | null {
  try {
    const raw = window.localStorage.getItem(REFERRAL_CODE_STORAGE_KEY);
    if (raw === null) return null;
    window.localStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
    const code = parseStored(raw);
    if (!code) return null;
    const claim = `${userId} ${code}`;
    if (window.localStorage.getItem(REFERRAL_CLAIM_KEY) === claim) return null;
    window.localStorage.setItem(REFERRAL_CLAIM_KEY, claim);
    return code;
  } catch {
    return null;
  }
}
