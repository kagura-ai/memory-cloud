"use client";

/**
 * "Have a referral code?" on the login page (#3310): the place and form of the
 * invite-link entry (#1655). A valid code is only kept in this browser; it is
 * redeemed after the sign-in.
 */

import { useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Gift } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  parseReferralCodeInput,
  rememberReferralCode,
} from "@/lib/auth/referralCode";

export function ReferralLoginEntry({
  onKept,
}: {
  /** `introduced` is false when the same code was waiting already. */
  onKept: (introduced: boolean) => void;
}) {
  const t = useTranslations("referrals");
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [error, setError] = useState<"invalid" | "notKept" | null>(null);
  const refocusToggle = useRef(false);

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();
    const code = parseReferralCodeInput(value);
    if (!code) {
      setError("invalid");
      return;
    }
    const outcome = rememberReferralCode(code);
    if (!outcome) {
      setError("notKept");
      return;
    }
    setValue("");
    refocusToggle.current = true;
    setOpen(false);
    onKept(outcome === "kept");
  };

  if (!open) {
    return (
      <button
        ref={(node) => {
          // The form that held the focus is gone.
          if (node && refocusToggle.current) {
            refocusToggle.current = false;
            node.focus();
          }
        }}
        type="button"
        onClick={() => setOpen(true)}
        className="inline-flex items-center gap-2 text-sm font-medium text-kagura-link hover:underline"
      >
        <Gift className="h-4 w-4" aria-hidden="true" />
        {t("login.toggle")}
      </button>
    );
  }

  return (
    <form onSubmit={handleSubmit} className="space-y-2" noValidate>
      <Label htmlFor="referralCode" className="text-gray-700">
        {t("login.label")}
      </Label>
      <div className="flex gap-2">
        <Input
          id="referralCode"
          type="text"
          value={value}
          onChange={(e) => {
            setValue(e.target.value);
            setError(null);
          }}
          placeholder={t("login.placeholder")}
          autoComplete="off"
          autoCapitalize="none"
          spellCheck={false}
          autoFocus
          aria-invalid={error !== null}
          aria-describedby={error ? "referralCodeError" : undefined}
          className="bg-white text-gray-900"
        />
        <Button type="submit" variant="outline" className="shrink-0">
          {t("login.submit")}
        </Button>
      </div>
      {error && (
        <p
          id="referralCodeError"
          role="alert"
          className="text-sm text-red-700"
        >
          {error === "invalid" ? t("login.invalid") : t("login.notKept")}
        </p>
      )}
    </form>
  );
}
