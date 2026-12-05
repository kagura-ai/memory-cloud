"use client";

/**
 * The `eligible_on_grant` permission of one workspace (#3114), shown in the
 * Change Tier dialog next to the plan grant.
 *
 * The top tier (`promax`) from billing always counts for
 * `eligible_for=kagura-public`; the top tier an administrator granted counts
 * only while this permission is on. The strings name the tier by the label
 * the dialog shows for it (`planLabel`).
 * The switch saves at once (its own request and audit row, apart from the
 * plan change) and goes back to the stored value when the save fails. Load
 * and save failures show inside the dialog (an Alert, not a toast).
 */

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { InlineSpinner } from "@/components/common/LoadingState";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Switch } from "@/components/ui/switch";
import { useToast } from "@/hooks/use-toast";
import {
  getAdminWorkspacePlan,
  updateWorkspaceEligibleOnGrant,
} from "@/lib/api/admin";

const BILLING_SOURCE = "external_billing";

interface EligibleOnGrantControlProps {
  workspaceId: string;
  workspaceName: string;
  /** Display label of the top tier, as the dialog's tier list shows it. */
  planLabel: string;
}

interface Loaded {
  permitted: boolean;
  billed: boolean;
}

export function EligibleOnGrantControl({
  workspaceId,
  workspaceName,
  planLabel,
}: EligibleOnGrantControlProps) {
  const t = useTranslations("admin.plans.eligibleOnGrant");
  const tCommon = useTranslations("admin.common");
  const { toast } = useToast();
  const [state, setState] = useState<Loaded | null>(null);
  // A flag, not the message: the fetch must not depend on the translator.
  const [failed, setFailed] = useState(false);
  const [saving, setSaving] = useState(false);
  const [saveError, setSaveError] = useState<string | null>(null);

  useEffect(() => {
    // The dialog mounts this per workspace, so the first state is the reset.
    let active = true;
    getAdminWorkspacePlan(workspaceId)
      .then((row) => {
        if (active) {
          setState({
            permitted: row.eligible_on_grant,
            billed: row.entitlement_source === BILLING_SOURCE,
          });
        }
      })
      .catch(() => {
        if (active) setFailed(true);
      });
    return () => {
      active = false;
    };
  }, [workspaceId]);

  const handleChange = async (next: boolean) => {
    if (state === null) return;
    const previous = state.permitted;
    setState({ ...state, permitted: next });
    setSaving(true);
    setSaveError(null);
    try {
      const result = await updateWorkspaceEligibleOnGrant(workspaceId, next);
      setState((current) =>
        current ? { ...current, permitted: result.eligible_on_grant } : current,
      );
      toast({
        title: tCommon("success"),
        description: t(next ? "setSuccess" : "clearSuccess", {
          name: workspaceName,
        }),
      });
    } catch (err: unknown) {
      setState((current) =>
        current ? { ...current, permitted: previous } : current,
      );
      setSaveError(
        err instanceof Error && err.message ? err.message : t("changeError"),
      );
    } finally {
      setSaving(false);
    }
  };

  const switchId = `eligible-on-grant-${workspaceId}`;
  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex items-center justify-between gap-3">
        <label htmlFor={switchId} className="text-sm font-medium">
          {t("label", { plan: planLabel })}
        </label>
        <Switch
          id={switchId}
          checked={state?.permitted ?? false}
          disabled={state === null || saving}
          onCheckedChange={(checked) => void handleChange(checked)}
          aria-label={t("label", { plan: planLabel })}
        />
      </div>
      <p className="text-xs text-muted-foreground">{t("description", { plan: planLabel })}</p>
      {state === null && !failed && (
        <p className="flex items-center text-xs text-muted-foreground">
          <InlineSpinner className="mr-2" />
          {t("loading")}
        </p>
      )}
      {state?.billed && (
        <p className="text-xs text-muted-foreground">{t("billingNote")}</p>
      )}
      {(failed || saveError) && (
        <Alert variant="destructive">
          <AlertDescription>
            {failed ? t("loadError") : saveError}
          </AlertDescription>
        </Alert>
      )}
    </div>
  );
}
