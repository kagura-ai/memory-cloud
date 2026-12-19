"use client";

/**
 * Cloudflare Turnstile widget (#3243), for the forms whose request the
 * backend verifies while `TURNSTILE_SITE_KEY` is set: password sign-in,
 * the password reset request and the email sign-up request.
 *
 * Rendered only with a site key (`useTurnstileSiteKey`, or the login page's
 * `/auth/config` read): without one this component is never mounted and the
 * script is never loaded.
 *
 * Explicit rendering: the script is added once per page load, the widget is
 * rendered into this component's own element and its id is kept, so `reset`
 * and the unmount clean-up act on this widget only. `onToken` gets the token
 * when the challenge passes and `null` when it expires, fails or is reset.
 *
 * A token is single-use: the form calls `reset()` (through the ref) after
 * every submit attempt, whatever the answer was.
 */

import {
  forwardRef,
  useEffect,
  useImperativeHandle,
  useRef,
  useState,
} from "react";
import { useTranslations } from "next-intl";

export const TURNSTILE_SCRIPT_SRC =
  "https://challenges.cloudflare.com/turnstile/v0/api.js?render=explicit";

/** The backend's refusal of a missing or rejected token (403). */
export const TURNSTILE_ERROR_CODE = "AUTH-314";

/** The `action` each form's token is issued for; the backend checks it. */
export type TurnstileAction = "login" | "password_reset" | "email_signup";

interface TurnstileRenderOptions {
  sitekey: string;
  action: string;
  theme: "auto" | "light" | "dark";
  size: "normal" | "flexible" | "compact";
  callback: (token: string) => void;
  "expired-callback": () => void;
  "timeout-callback": () => void;
  "error-callback": () => void;
}

interface TurnstileApi {
  render: (container: HTMLElement, options: TurnstileRenderOptions) => string;
  reset: (widgetId: string) => void;
  remove: (widgetId: string) => void;
}

declare global {
  interface Window {
    turnstile?: TurnstileApi;
  }
}

let scriptLoad: Promise<void> | null = null;

/**
 * Add the Turnstile script once; a failed load is retried by the next mount.
 * A script that loads without defining `window.turnstile` (a content blocker
 * answering with an empty stub fires `onload`, not `onerror`) is a failed
 * load too.
 */
function loadTurnstileScript(): Promise<void> {
  if (window.turnstile) return Promise.resolve();
  if (!scriptLoad) {
    scriptLoad = new Promise<void>((resolve, reject) => {
      const script = document.createElement("script");
      const failed = () => {
        scriptLoad = null;
        script.remove();
        reject(new Error("Turnstile script failed to load"));
      };
      script.src = TURNSTILE_SCRIPT_SRC;
      script.async = true;
      script.onload = () => (window.turnstile ? resolve() : failed());
      script.onerror = failed;
      document.head.appendChild(script);
    });
  }
  return scriptLoad;
}

/** Test hook: forget the script load. */
export function __resetTurnstileScript(): void {
  scriptLoad = null;
}

export interface TurnstileHandle {
  /** Drop the current token and ask the widget for a new one. */
  reset: () => void;
}

interface TurnstileWidgetProps {
  siteKey: string;
  action: TurnstileAction;
  /** The token of a passed challenge; `null` once it is no longer usable. */
  onToken: (token: string | null) => void;
  /** `/login` is always light (#1029); themed pages keep `auto`. */
  theme?: "auto" | "light" | "dark";
}

export const TurnstileWidget = forwardRef<
  TurnstileHandle,
  TurnstileWidgetProps
>(function TurnstileWidget({ siteKey, action, onToken, theme = "auto" }, ref) {
  const t = useTranslations("turnstile");
  const containerRef = useRef<HTMLDivElement>(null);
  const widgetIdRef = useRef<string | null>(null);
  const onTokenRef = useRef(onToken);
  const [loadFailed, setLoadFailed] = useState(false);

  useEffect(() => {
    onTokenRef.current = onToken;
  }, [onToken]);

  useEffect(() => {
    let alive = true;
    const clear = () => onTokenRef.current(null);
    loadTurnstileScript()
      .then(() => {
        const container = containerRef.current;
        if (!alive || !container || !window.turnstile) return;
        widgetIdRef.current = window.turnstile.render(container, {
          sitekey: siteKey,
          action,
          theme,
          size: "flexible",
          callback: (token) => onTokenRef.current(token),
          "expired-callback": clear,
          "timeout-callback": clear,
          "error-callback": clear,
        });
      })
      .catch(() => {
        if (alive) setLoadFailed(true);
      });
    return () => {
      alive = false;
      const widgetId = widgetIdRef.current;
      widgetIdRef.current = null;
      if (widgetId !== null) window.turnstile?.remove(widgetId);
      // The removed widget's token must not outlive it in the form's state.
      clear();
    };
  }, [siteKey, action, theme]);

  useImperativeHandle(
    ref,
    () => ({
      reset: () => {
        onTokenRef.current(null);
        const widgetId = widgetIdRef.current;
        if (widgetId !== null) window.turnstile?.reset(widgetId);
      },
    }),
    [],
  );

  return (
    <div>
      <div ref={containerRef} data-testid="turnstile-widget" />
      {loadFailed && (
        <p role="alert" className="text-sm text-red-700">
          {t("loadFailed")}
        </p>
      )}
    </div>
  );
});
