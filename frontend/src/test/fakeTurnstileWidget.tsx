/**
 * Stand-in for `@/components/auth/TurnstileWidget` in form tests (#3243):
 *
 *   vi.mock("@/components/auth/TurnstileWidget", () =>
 *     import("@/test/fakeTurnstileWidget"),
 *   );
 *
 * A button that "solves" the challenge on click (a new token each time) and
 * counts the resets the form asks for through the ref. The widget's own
 * behaviour is covered in TurnstileWidget.test.tsx.
 */
import { forwardRef, useImperativeHandle } from "react";

export const TURNSTILE_ERROR_CODE = "AUTH-314";

export const turnstileSpy = { resets: 0, issued: 0 };

export function resetTurnstileSpy(): void {
  turnstileSpy.resets = 0;
  turnstileSpy.issued = 0;
}

interface FakeProps {
  siteKey: string;
  action: string;
  onToken: (token: string | null) => void;
  theme?: string;
}

export const TurnstileWidget = forwardRef<{ reset: () => void }, FakeProps>(
  function FakeTurnstileWidget({ siteKey, action, onToken, theme }, ref) {
    useImperativeHandle(
      ref,
      () => ({
        reset: () => {
          turnstileSpy.resets += 1;
          onToken(null);
        },
      }),
      [onToken],
    );
    return (
      <button
        type="button"
        data-testid="turnstile-widget"
        data-site-key={siteKey}
        data-action={action}
        data-theme={theme ?? ""}
        onClick={() => {
          turnstileSpy.issued += 1;
          onToken(`token-${turnstileSpy.issued}`);
        }}
      >
        solve
      </button>
    );
  },
);
