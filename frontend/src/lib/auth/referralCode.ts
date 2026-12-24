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

/**
 * localStorage key of the last code this browser took for a redeem. Another
 * tab holding the same code, however late, is not a new attempt. Kept until
 * the identity changes (`clearReferralCode`).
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

/** Drop the kept code only: what was claimed stays known. Never throws. */
export function dropKeptReferralCode(): void {
  try {
    window.sessionStorage.removeItem(REFERRAL_CODE_STORAGE_KEY);
  } catch {
    // Storage blocked: nothing was kept either.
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

/** True when another tab claimed this code already; else records ours. */
function claimedElsewhere(code: string): boolean {
  try {
    if (window.localStorage.getItem(REFERRAL_CLAIM_KEY) === code) return true;
    window.localStorage.setItem(REFERRAL_CLAIM_KEY, code);
  } catch {
    // Without localStorage the server still pays a user at most once.
  }
  return false;
}

/**
 * Take the kept code for the one redeem call. It is removed here, before the
 * call, so a second effect run, a reload or a refusal never sends it again.
 * `null` when there is none, or when another tab already took the same one.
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
