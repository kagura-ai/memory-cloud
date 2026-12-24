"use client";

/**
 * Workspace Settings > Plan (#1121)
 *
 * Owner-facing plan view + billing handoff. Consolidates the previously
 * scattered upgrade prompts (the members "Pro plan required" modal, the
 * contexts/resources quota CTAs) into one page; those gates now route here.
 *
 * - Read-only plan/entitlement for every workspace member.
 * - "Manage billing" routes the OWNER through the signed billing handoff
 *   (#1118) to the external billing service. memory-cloud stays Stripe-agnostic
 *   (#1096) — there is NO self-serve plan mutation here. When billing is
 *   unconfigured the handoff returns 503 and we surface "not available".
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Sparkles } from "lucide-react";
import { PageContainer } from "@/components/common/PageContainer";
import { WorkspacePageHeader as PageHeader } from "@/components/dashboard/WorkspacePageHeader";
import { Section } from "@/components/common/Section";
import {
  InlineSpinner,
  SpinnerLoading,
} from "@/components/common/LoadingState";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { Button } from "@/components/ui/button";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useToast } from "@/hooks/use-toast";
import { getWorkspacePlan, type WorkspacePlanInfo } from "@/lib/api/workspaces";
import { mintBillingHandoff } from "@/lib/api/billing";
import { ApiError } from "@/lib/api/base";
import { useLocale } from "@/i18n";
import {
  isPaidTier,
  isPlanTier,
  planLabelFromEnv,
} from "@/lib/utils/planLabel";
import { PlanFeatureMatrix } from "@/components/plan/PlanFeatureMatrix";
import { SuspendedFeaturesBanner } from "@/components/plan/SuspendedFeaturesBanner";
import { ApplicationReturnNotice } from "@/components/plan/ApplicationReturnNotice";
import { APPLICATION_RETURN_TOP_PLAN } from "@/lib/navigation/applicationReturn";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useFeatureGate } from "@/hooks/useFeatureGate";
import { FeatureGateNotice } from "@/components/common/FeatureGateNotice";

export default function WorkspacePlanPage() {
  const t = useTranslations("workspace");
  const tStoreTurns = useTranslations("contexts.storeTurns");
  const tCommon = useTranslations("common");
  const tUsage = useTranslations("usageStats");
  const access = useTranslations("featureAccess");
  const { locale } = useLocale();
  const { currentWorkspaceId, currentWorkspace } = useWorkspace();
  const { toast } = useToast();
  const systemFeatures = useSystemFeatures();
  // #1646 D3: the page's own deployment gate (ENABLE_PLAN_PAGE). Only
  // `pending` and `deployment` are acted on here; the `role` answer falls
  // through to the owner/non-owner flow below, unchanged (P-12 / P-25).
  const planPage = useFeatureGate("plan_page");

  const [plan, setPlan] = useState<WorkspacePlanInfo | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<Error | null>(null);
  const [pendingWorkspace, setPendingWorkspace] = useState<string | null>(null);
  const handoffRequest = useRef<symbol | null>(null);
  // #2950: where keyboard focus goes when the application-return notice goes away.
  const planSectionRef = useRef<HTMLDivElement>(null);
  const upgrading = pendingWorkspace !== null && pendingWorkspace === currentWorkspaceId;

  const isOwner = currentWorkspace?.current_user_role === "owner";

  // `quiet` (#2950, the notice's "Check again"): keep the page and the last
  // plan on screen, set neither `loading` nor `error`.
  const loadPlan = useCallback(async ({ quiet = false }: { quiet?: boolean } = {}) => {
    if (!currentWorkspaceId) return;
    try {
      if (!quiet) {
        setLoading(true);
        setError(null);
      }
      setPlan(await getWorkspacePlan(currentWorkspaceId));
    } catch (e) {
      if (!quiet) setError(e instanceof Error ? e : new Error(String(e)));
    } finally {
      if (!quiet) setLoading(false);
    }
  }, [currentWorkspaceId]);

  useEffect(() => {
    // #1145: don't fetch plan data until the feature flag resolves enabled —
    // when ENABLE_PLAN_PAGE is off the page short-circuits to a notice, so the
    // owner-only getWorkspacePlan call would otherwise be wasted.
    if (!systemFeatures?.plan_page) return;
    loadPlan();
  }, [loadPlan, systemFeatures]);

  useEffect(() => {
    return () => { handoffRequest.current = null; };
  }, [currentWorkspaceId, isOwner]);

  const handleManageBilling = async () => {
    if (!isOwner || !currentWorkspaceId || handoffRequest.current !== null) return;
    const request = Symbol();
    handoffRequest.current = request;
    try {
      setPendingWorkspace(currentWorkspaceId);
      const res = await mintBillingHandoff(currentWorkspaceId);
      if (handoffRequest.current !== request) return;
      if (res.url) {
        window.location.href = res.url;
        return;
      }
      // Token minted but no ready-to-use URL (PAYMENT_PUBLIC_BASE_URL unset):
      // there is nowhere to send the owner from this deployment.
      toast({
        variant: "destructive",
        title: tCommon("error"),
        description: t("planPage.unavailable"),
      });
    } catch (e) {
      if (handoffRequest.current !== request) return;
      // 503 (BILLING-002) = handoff signing key unconfigured → billing disabled.
      const description =
        e instanceof ApiError && e.status === 503
          ? t("planPage.unavailable")
          : e instanceof Error
            ? e.message
            : t("planPage.upgradeError");
      toast({ variant: "destructive", title: tCommon("error"), description });
    } finally {
      if (handoffRequest.current === request) {
        handoffRequest.current = null;
        setPendingWorkspace(null);
      }
    }
  };

  // Issue #1145: the Plan page is gated behind the backend ENABLE_PLAN_PAGE
  // flag. Wait for it, then render a "not available" notice when it's off (the
  // sidebar entry is hidden too, so this only fires on direct navigation).
  if (planPage.state === "pending") {
    return <SpinnerLoading size="lg" message={tCommon("loading")} />;
  }
  if (planPage.state === "deployment") {
    // A deployment notice never carries an upgrade CTA — here above all,
    // where one would send the reader to the page they are on.
    return (
      <PageContainer>
        <PageHeader
          title={t("planPage.title")}
          description={currentWorkspace?.name ? access("workspace", { name: currentWorkspace.name }) : t("planPage.description")}
        />
        <FeatureGateNotice variant="page" gate={planPage} />
      </PageContainer>
    );
  }

  if (loading) {
    return <SpinnerLoading size="lg" message={tCommon("loading")} />;
  }

  if (error) {
    return (
      <PageContainer>
        <PageHeader
          title={t("planPage.title")}
          description={currentWorkspace?.name ? access("workspace", { name: currentWorkspace.name }) : t("planPage.description")}
        />
        <ErrorBanner error={error.message} />
      </PageContainer>
    );
  }

  // Label precedence: localized tier label (OSS default S/M/L/XL, per-locale
  // override via env) → backend display_name → raw plan_name → em dash.
  const canonicalTier = currentWorkspace?.plan_name;
  const planName = isPlanTier(canonicalTier)
    ? planLabelFromEnv(canonicalTier, locale)
    : (plan?.plan_display_name ?? canonicalTier ?? "—");

  // "Subscribed" = on a paid tier. memory-cloud is price/currency-agnostic
  // (#1096 — payment is the billing SoT; entitlement push carries plan_name +
  // addons only, no price/currency), so the actual billed amount/currency is
  // confirmed in the billing portal, never hardcoded here (#1141).
  const subscribedTier = canonicalTier ?? plan?.current_plan;
  const isSubscribed = isPaidTier(subscribedTier);

  // #3091: the stored-turn pool, where the deployment stores turns or some
  // remain. An older backend sends none of the fields: no meter.
  const turnCount = plan?.turn_memory_count ?? 0;
  const turnLimit = plan?.quotas.turn_memory_limit;
  const turnsPerDay = plan?.quotas.turns_per_day;
  const showTurnPool =
    turnLimit !== undefined &&
    (plan?.store_turns_available === true || turnCount > 0);

  // #3310: already in `memory_limit`; named only where the program is on.
  const referralBonus =
    systemFeatures?.referrals === true
      ? (plan?.quotas.referral_memory_bonus ?? 0)
      : 0;

  return (
    <PageContainer>
      <PageHeader
        title={t("planPage.title")}
        description={currentWorkspace?.name ? access("workspace", { name: currentWorkspace.name }) : t("planPage.description")}
      />

      {/* #1939: back on Free with paid-only objects left — say what paused. */}
      {plan?.suspended && plan.suspended.length > 0 && (
        <SuspendedFeaturesBanner suspended={plan.suspended} className="mb-6" />
      )}

      {/* #2950: the link back to the application, for the workspace's
          canonical owner after an arrival from it (the notice decides). */}
      {isOwner && currentWorkspace && (
        <ApplicationReturnNotice
          workspace={currentWorkspace}
          planLabel={planLabelFromEnv(APPLICATION_RETURN_TOP_PLAN, locale)}
          onRechecked={() => void loadPlan({ quiet: true })}
          focusTargetRef={planSectionRef}
        />
      )}

      <div ref={planSectionRef} tabIndex={-1} className="focus:outline-none">
        <Section title={t("planPage.currentPlan")}>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <div>
              <p className="text-2xl font-semibold capitalize">{planName}</p>
              {isSubscribed && (
                <p className="text-sm text-gray-500 dark:text-gray-400">
                  {t("planPage.billingAmountHint")}
                </p>
              )}
            </div>
            {isOwner ? (
              // Keep the label stable while the handoff is in flight — billing-
              // disabled deployments 503 in milliseconds, and a label swap
              // (label → "opening…" → label) reads as a flicker. The in-flight
              // state is the icon-turned-spinner + disabled + aria-busy, and the
              // change is announced to screen readers via a role="status" live
              // region (a bare sr-only span isn't reliably re-read on toggle).
              <>
                <Button
                  onClick={handleManageBilling}
                  disabled={upgrading}
                  aria-busy={upgrading}
                >
                  {upgrading ? (
                    <InlineSpinner size="sm" className="mr-2" />
                  ) : (
                    <Sparkles className="mr-2 h-4 w-4" />
                  )}
                  {isSubscribed
                    ? t("planPage.reviewOrChangePlan")
                    : t("planPage.manageBilling")}
                </Button>
                {/* Always-mounted live region so the in-flight state is
                    reliably announced when its text flips (a conditionally
                    rendered sr-only span is not re-read on toggle). */}
                <span role="status" aria-live="polite" className="sr-only">
                  {upgrading ? t("planPage.opening") : ""}
                </span>
              </>
            ) : (
              <p className="text-sm text-gray-500 dark:text-gray-400">
                {t("planPage.ownerOnly")}
              </p>
            )}
          </div>
        </Section>
      </div>

      {/* #1560: this block is the workspace's EFFECTIVE entitlements (what it
          runs under today), while the matrix below is the CREATE view (#1551).
          A non-zero public-calls figure here next to a ✗ row below is not a
          contradiction — public contexts made on an earlier plan keep serving
          — so each section says which view it is. */}
      {plan && (
        <Section
          title={t("planPage.usageTitle")}
          description={t("planPage.usageDescription")}
        >
          <dl className="grid grid-cols-1 gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
            <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
              <dt className="text-gray-500 dark:text-gray-400">
                {t("planPage.memories")}
              </dt>
              <dd className="text-right font-medium">
                {plan.usage.memories.toLocaleString()} /{" "}
                {plan.quotas.memory_limit.toLocaleString()}
                {referralBonus > 0 && (
                  <span className="block text-xs font-normal text-gray-500 dark:text-gray-400">
                    {tUsage("quotaReferralBonus", {
                      amount: referralBonus.toLocaleString(),
                    })}
                  </span>
                )}
              </dd>
            </div>
            {showTurnPool && turnLimit !== undefined && (
              <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
                <dt className="text-gray-500 dark:text-gray-400">
                  {tStoreTurns("planMeter")}
                </dt>
                <dd className="font-medium">
                  {turnCount.toLocaleString()} / {turnLimit.toLocaleString()}
                </dd>
              </div>
            )}
            {showTurnPool && turnsPerDay !== undefined && (
              <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
                <dt className="text-gray-500 dark:text-gray-400">
                  {tStoreTurns("planPerDay")}
                </dt>
                <dd className="font-medium">{turnsPerDay.toLocaleString()}</dd>
              </div>
            )}
            <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
              <dt className="text-gray-500 dark:text-gray-400">
                {t("planPage.contexts")}
              </dt>
              <dd className="font-medium">
                {plan.usage.contexts.toLocaleString()} /{" "}
                {plan.quotas.max_contexts.toLocaleString()}
              </dd>
            </div>
            <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
              <dt className="text-gray-500 dark:text-gray-400">
                {t("planPage.mcpPerDay")}
              </dt>
              <dd className="font-medium">
                {plan.quotas.mcp_calls_per_day.toLocaleString()}
              </dd>
            </div>
            <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
              <dt className="text-gray-500 dark:text-gray-400">
                {t("planPage.restPerDay")}
              </dt>
              <dd className="font-medium">
                {plan.quotas.rest_calls_per_day.toLocaleString()}
              </dd>
            </div>
            <div className="flex justify-between border-b border-gray-100 pb-1 dark:border-gray-800">
              <dt className="text-gray-500 dark:text-gray-400">
                {t("planPage.publicPerDay")}
              </dt>
              <dd className="font-medium">
                {plan.quotas.public_calls_per_day.toLocaleString()}
              </dd>
            </div>
          </dl>
        </Section>
      )}

      {/* #1138: per-tier comparison matrix (replaces the old flat "Pro
          benefits" bullet list). No price column — pricing lives on the
          payment side (#1141). The Beta tag now sits on the specific Beta
          capabilities (Connectors / Analysis / Sleep) inside the matrix,
          rather than on the whole section. */}
      <Section
        title={t("planMatrix.title")}
        description={t("planMatrix.description")}
      >
        <PlanFeatureMatrix currentTier={canonicalTier} />
      </Section>
    </PageContainer>
  );
}
