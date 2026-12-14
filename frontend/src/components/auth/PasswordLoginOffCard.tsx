"use client";

/**
 * #3162: the password pages while password sign-in is switched off
 * (`PASSWORD_LOGIN_ENABLED=false`). The forgot-password page and the emailed
 * reset and set-up links show this instead of a form the server refuses.
 */

import Link from "next/link";
import { useTranslations } from "next-intl";
import { KeyRound } from "lucide-react";

import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";

export function PasswordLoginOffCard() {
  const t = useTranslations("passwordRecovery");
  return (
    <div className="flex min-h-screen items-center justify-center bg-gradient-to-br from-slate-50 to-slate-100 px-4 dark:from-slate-900 dark:to-slate-800">
      <Card className="w-full max-w-md">
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <KeyRound className="h-5 w-5" />
            {t("loginOff.title")}
          </CardTitle>
          <CardDescription>{t("loginOff.body")}</CardDescription>
        </CardHeader>
        <CardContent>
          <p className="text-center text-sm">
            <Link href="/login" className="text-muted-foreground underline">
              {t("backToLogin")}
            </Link>
          </p>
        </CardContent>
      </Card>
    </div>
  );
}
