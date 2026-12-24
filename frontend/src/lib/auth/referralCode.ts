/**
 * Referral codes on the client (#3310).
 *
 * A code reaches the app before its holder has a session: from
 * `/login?ref=<code>` or typed on the login page. It is kept in this tab's
 * sessionStorage for the sign-in round trip and redeemed once afterwards
 * (`ReferralRedeemer`). It is sent to the redeem endpoint only: never put in
 * the sign-in provider's URL or in `return_to`.
 */

/** The parameter of `/login?ref=<code>`. */
export const REFERRAL_PARAM = "ref";

/** The characters of a minted code, up to the length the API accepts. */
export const REFERRAL_CODE_PATTERN = /^[A-Za-z0-9_-]{1,24}$/;

/** sessionStorage key of the code waiting for the sign-in. */
export const REFERRAL_CODE_STORAGE_KEY = "kagura:referral-code";

/** localStorage key of the last claim: `<code> <Date.now()>`. */
export const REFERRAL_CLAIM_KEY = "kagura:referral-claim";

/**
 * Duplicating a tab copies its sessionStorage. A second claim of the same code
 * within this time is that copy, not a new attempt.
 */
export const REFERRAL_CLAIM_WINDOW_MS = 60_000;

export function isReferralCode(value: unknown): value is string {
  return typeof value === "string" && REFERRAL_CODE_PATTERN.test(value);
}

/** The link an inviter shares. */
export function referralLink(origin: string, code: string): string {
  return `${origin}/login?${REFERRAL_PARAM}=${encodeURIComponent(code)}`;
}

/**
 * The code in what someone typed or pasted: a bare code, or a whole referral
 * link. Anything else is `null`.
 */
export function parseReferralCodeInput(value: string): string | null {
  const trimmed = value.trim();
  if (isReferralCode(trimmed)) return trimmed;
  let url: URL;
  try {
    url = new URL(trimmed);
  } catch {
    return null;
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") return null;
  if (url.pathname.replace(/\/$/, "") !== "/login") return null;
  const code = url.searchParams.get(REFERRAL_PARAM);
  return isReferralCode(code) ? code : null;
}

/** Keep a valid code for after the sign-in. False when it could not be kept. */
export function rememberReferralCode(code: string): boolean {
  if (!isReferralCode(code)) return false;
  try {
    window.sessionStorage.setItem(REFERRAL_CODE_STORAGE_KEY, code);
    return true;
  } catch {
    return false;
  }
}

/** Whether this tab holds a valid code. */
export function hasReferralCode(): boolean {
  try {
    return isReferralCode(
      window.sessionStorage.getItem(REFERRAL_CODE_STORAGE_KEY),
    );
  } catch {
    return false;
  }
}

/** Forget the kept code and the last claim. Never throws. */
export function clearReferralCode(): void {
  try {
    window.sessionStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
    window.localStorage.removeItem(REFERRAL_CLAIM_KEY);
  } catch {
    // Storage blocked: nothing was kept either.
  }
}

/** True when another tab claimed this code a moment ago; else records ours. */
function claimedElsewhere(code: string): boolean {
  const now = Date.now();
  try {
    const [claimed, at] = (
      window.localStorage.getItem(REFERRAL_CLAIM_KEY) ?? ""
    ).split(" ");
    if (
      claimed === code &&
      Math.abs(now - Number(at)) < REFERRAL_CLAIM_WINDOW_MS
    ) {
      return true;
    }
    window.localStorage.setItem(REFERRAL_CLAIM_KEY, `${code} ${now}`);
  } catch {
    // Without localStorage the server still pays a user at most once.
  }
  return false;
}

/**
 * Take the kept code for the one redeem call. It is removed here, before the
 * call, so a second effect run, a reload or a refusal never sends it again.
 * `null` when there is none, or when a copy of this tab already took it.
 */
export function claimReferralCode(): string | null {
  let code: string | null;
  try {
    code = window.sessionStorage.getItem(REFERRAL_CODE_STORAGE_KEY);
    window.sessionStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
  } catch {
    return null;
  }
  if (!isReferralCode(code) || claimedElsewhere(code)) return null;
  return code;
}
