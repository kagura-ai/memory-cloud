"use client";

/**
 * Workspace Dashboard Page
 *
 * Issue #115 - Workspace-level Multi-tenancy Support
 * Issue #234 - Progressive disclosure (KPI above fold + collapsible admin)
 */

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { usePathname, useRouter, useSearchParams } from "next/navigation";
import { useTranslations } from "next-intl";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { hasWorkspaceRole, WorkspaceRole } from "@/lib/auth/rbac";
import { PageContainer } from "@/components/common/PageContainer";
import { PageHeader } from "@/components/common/PageHeader";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { QuotaNotice } from "@/components/dashboard/QuotaOverview";
import type { QuotaUsage } from "@/lib/api/usage";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { RefreshCw, AlertCircle, X } from "lucide-react";
import { apiClient } from "@/lib/api/base";
import {
  InlineSpinner,
  SpinnerLoading,
} from "@/components/common/LoadingState";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { UsageStats, type UsageStatsRef } from "@/components/dashboard/UsageStats";
import { UsageTrends, type UsageTrendsRef } from "@/components/dashboard/UsageTrends";
import { KpiCards } from "@/components/dashboard/KpiCards";
import { ContextBreakdownTable } from "@/components/dashboard/ContextBreakdownTable";
import { CopyContextLinkButton } from "@/components/dashboard/CopyContextLinkButton";
import { MemoryTimelineChart } from "@/components/dashboard/MemoryTimelineChart";
import { AdminSections } from "@/components/dashboard/AdminSections";
import { PlanBadge } from "@/components/common/PlanBadge";
import type { PlanTier } from "@/lib/utils/planLabel";
import { isUuid } from "@/lib/utils/uuid";
import { OnboardingCard } from "@/components/onboarding/OnboardingCard";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useAuth } from "@/contexts/AuthContext";
import {
  getContextStats,
  ContextStatsResponse,
  getWorkspaceMemoryTimeline,
  MemoryTimelineResponse,
  WorkspaceStats,
} from "@/lib/api/workspaces";

export default function WorkspaceStatsPage() {
  const t = useTranslations("workspace");
  const tCommon = useTranslations("common");
  const navigation = useTranslations("dashboard.sections");
  const showPlan = useSystemFeatures()?.plan_page === true;
  const router = useRouter();
  const pathname = usePathname();
  const searchParams = useSearchParams();
  // #2936: `?context=<id>` names the context the view is about. Only a UUID
  // can be a context id; anything else is ignored.
  const contextParam = searchParams?.get("context") ?? null;
  const linkedContextId = isUuid(contextParam) ? contextParam : null;
  const {
    currentWorkspace,
    currentWorkspaceId,
    loading: workspaceLoading,
  } = useWorkspace();
  const { user } = useAuth();

  // Issue #398: viewer cannot read workspace stats (backend 403's on
  // /workspaces/{id}/contexts/stats with required_role="member"). Send
  // viewers to the contexts list — their only data-bearing surface. A link
  // that names a context (#2936) sends them to that context's page instead.
  useEffect(() => {
    if (
      currentWorkspace &&
      !hasWorkspaceRole(
        currentWorkspace.current_user_role,
        WorkspaceRole.Member,
      )
    ) {
      router.push(
        linkedContextId
          ? `/workspace/contexts/${linkedContextId}`
          : "/workspace/contexts",
      );
    }
  }, [currentWorkspace, router, linkedContextId]);

  const [activeTab, setActiveTab] = useState("dashboard-summary");
  const usageRef = useRef<UsageStatsRef>(null);
  const trendsRef = useRef<UsageTrendsRef>(null);
  const [quotaSummary, setQuotaSummary] = useState<{ workspaceId: string; meters: QuotaUsage[] } | null>(null);
  const handleQuotasLoaded = useCallback((workspaceId: string, meters: QuotaUsage[]) => {
    setQuotaSummary({ workspaceId, meters });
  }, []);
  useEffect(() => {
    const syncHash = () => {
      const hash = window.location.hash.slice(1);
      setActiveTab(hash === "dashboard-timeline" ? "dashboard-summary" : hash || "dashboard-summary");
    };
    syncHash();
    window.addEventListener("hashchange", syncHash);
    return () => window.removeEventListener("hashchange", syncHash);
  }, []);
  const selectTab = (value: string) => {
    setActiveTab(value);
    window.history.replaceState(null, "", "#" + value);
  };

  const [stats, setStats] = useState<WorkspaceStats | null>(null);
  const [contextStats, setContextStats] = useState<ContextStatsResponse | null>(
    null,
  );
  const [memoryTimeline, setMemoryTimeline] =
    useState<MemoryTimelineResponse | null>(null);
  const [timelineDays, setTimelineDays] = useState<7 | 30>(30);
  const [selectedContextId, setSelectedContextId] = useState<string | null>(
    null,
  );
  // #2936: the id of a linked context that is not in this workspace's stats;
  // drives the dismissible notice (UUIDs only).
  const [unavailableContextId, setUnavailableContextId] = useState<
    string | null
  >(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // #2936: select the context a link names once the workspace's contexts are
  // known. Each distinct parameter value is handled once, so a refresh does
  // not undo a later choice; choosing a context writes the parameter back
  // (selectContext), which lands here as the same selection.
  const handledContextParam = useRef<string | null | undefined>(undefined);
  useEffect(() => {
    if (!stats) return;
    if (handledContextParam.current === contextParam) return;
    handledContextParam.current = contextParam;
    if (!linkedContextId) {
      // The parameter was removed (e.g. the sidebar item): the address now
      // means "all contexts", so the view must too.
      setUnavailableContextId(null);
      setSelectedContextId(null);
      return;
    }
    const match = stats.contexts.find(
      (ctx) => ctx.context_id.toLowerCase() === linkedContextId.toLowerCase(),
    );
    if (match) {
      setSelectedContextId(match.context_id);
      setUnavailableContextId(null);
    } else {
      setSelectedContextId(null);
      setUnavailableContextId(linkedContextId);
    }
  }, [stats, contextParam, linkedContextId]);

  // Keep the address in step with the selection without a history entry per
  // change; "all contexts" drops the parameter and leaves the others alone.
  const selectContext = (contextId: string | null) => {
    setSelectedContextId(contextId);
    const params = new URLSearchParams(searchParams?.toString() ?? "");
    if (contextId) {
      params.set("context", contextId);
    } else {
      params.delete("context");
    }
    const query = params.toString();
    router.replace(
      `${pathname ?? "/workspace/dashboard"}${query ? `?${query}` : ""}${window.location.hash}`,
      { scroll: false },
    );
  };

  // When a refresh shows that the selected context is no longer in the
  // workspace (it was deleted), go back to all contexts and drop the parameter.
  useEffect(() => {
    if (!stats || !selectedContextId) return;
    if (!stats.contexts.some((ctx) => ctx.context_id === selectedContextId)) {
      selectContext(null);
    }
    // selectContext is recreated each render; the check only depends on these.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [stats, selectedContextId]);

  const fetchStats = async () => {
    try {
      setLoading(true);
      setError(null);
      const [statsResponse, contextStatsResponse] = await Promise.all([
        apiClient.get<WorkspaceStats>("/api/v1/workspace/stats"),
        currentWorkspaceId
          ? getContextStats(currentWorkspaceId)
          : Promise.resolve(null),
      ]);
      setStats(statsResponse);
      setContextStats(contextStatsResponse);
    } catch (err: unknown) {
      console.error("Failed to fetch workspace stats:", err);
      setError(err instanceof Error ? err.message : t("failedToLoadStats"));
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    // Skip the protected fetches for viewer — the redirect useEffect above
    // is sending them to /workspace/contexts, and the backend (workspace
    // stats + contexts/stats) returns 403 for viewer. Without this guard a
    // viewer flashes a "Requires 'member' role or higher" error toast in
    // the gap between login and the redirect.
    //
    // The workspaceLoading guard is load-bearing: during hydration
    // currentWorkspace is null while currentWorkspaceId may already be
    // cached. Without it the viewer-skip is bypassed and fetchStats fires
    // once with unknown role, recreating the flash this code prevents.
    if (workspaceLoading) return;
    if (
      currentWorkspace &&
      !hasWorkspaceRole(
        currentWorkspace.current_user_role,
        WorkspaceRole.Member,
      )
    ) {
      return;
    }
    fetchStats();
  }, [
    currentWorkspaceId,
    currentWorkspace?.current_user_role,
    workspaceLoading,
  ]);

  useEffect(() => {
    if (!currentWorkspaceId) return;
    if (workspaceLoading) return;
    // Same viewer-skip as above — memory-timeline is a member+ surface.
    if (
      currentWorkspace &&
      !hasWorkspaceRole(
        currentWorkspace.current_user_role,
        WorkspaceRole.Member,
      )
    ) {
      return;
    }

    const controller = new AbortController();
    getWorkspaceMemoryTimeline(
      currentWorkspaceId,
      timelineDays,
      selectedContextId || undefined,
    )
      .then((data) => {
        if (!controller.signal.aborted) setMemoryTimeline(data);
      })
      .catch((err) => {
        if (!controller.signal.aborted) {
          console.error("Failed to load memory timeline:", err);
          setMemoryTimeline(null);
        }
      });

    return () => controller.abort();
  }, [
    timelineDays,
    currentWorkspaceId,
    selectedContextId,
    currentWorkspace?.current_user_role,
    workspaceLoading,
  ]);

  const isWorkspaceAdmin = hasWorkspaceRole(currentWorkspace?.current_user_role, WorkspaceRole.Admin);
  const sections = [
    { id: "dashboard-summary", label: navigation("summary") },
    ...(!selectedContextId ? [{ id: "dashboard-contexts", label: navigation("contexts") }] : []),
    ...(isWorkspaceAdmin ? [{ id: "dashboard-members", label: navigation("members") }] : []),
    { id: "dashboard-usage", label: navigation("usage") },
  ];

  const selectedContext = selectedContextId
    ? stats?.contexts.find((ctx) => ctx.context_id === selectedContextId)
    : undefined;

  const selectedTab = sections.some(section => section.id === activeTab) ? activeTab : "dashboard-summary";

  return (
    <PageContainer>
      {/* #3138: PageHeader stacks the controls under the title below sm; the
          workspace name and plan badge sit beside the h1, not inside it. */}
      <PageHeader
        className="mb-6 sm:mb-6"
        title={t("overview")}
        titleAddon={
          <>
            {/* #1755: the numbers below are this workspace's; name it. */}
            {currentWorkspace?.name && (
              <span
                className="min-w-0 truncate text-xl text-muted-foreground"
                title={currentWorkspace.name}
              >
                <span aria-hidden="true" className="hidden sm:inline">· </span>
                {currentWorkspace.name}
              </span>
            )}
            {/* #3139: labelled, and only where a plan page explains it. */}
            {stats && showPlan && (
              <PlanBadge
                planName={stats.plan_name as PlanTier}
                size="sm"
                label={(plan) => t("planBadge", { plan })}
              />
            )}
          </>
        }
        description={currentWorkspace?.description || t("overviewDesc")}
        actions={
          <>
            {stats?.contexts && stats.contexts.length > 0 && (
              <Select
                value={selectedContextId || "all"}
                onValueChange={(value) =>
                  selectContext(value === "all" ? null : value)
                }
              >
                <SelectTrigger
                  className="min-w-0 flex-1 sm:w-[200px] sm:flex-none"
                  aria-label={t("filterByContext")}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="all">{t("allContexts")}</SelectItem>
                  {stats.contexts.map((ctx) => (
                    <SelectItem key={ctx.context_id} value={ctx.context_id}>
                      {ctx.context_name}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            )}
            {/* Fixed-size slot so picking a context does not shift the selector. */}
            <div data-testid="context-link-slot" className="h-9 w-9 shrink-0">
              {selectedContext && (
                <CopyContextLinkButton
                  contextId={selectedContext.context_id}
                  contextName={selectedContext.context_name}
                />
              )}
            </div>
            <Button
              onClick={() => { void fetchStats(); void usageRef.current?.refresh(); void trendsRef.current?.refresh(); }}
              variant="outline"
              size="sm"
              disabled={loading}
            >
              {loading ? (
                <InlineSpinner size="sm" className="mr-2" />
              ) : (
                <RefreshCw className="h-4 w-4 mr-2" />
              )}
              {t("refresh")}
            </Button>
          </>
        }
      />

      <Tabs value={selectedTab} onValueChange={selectTab}>
      {stats && (
        <TabsList aria-label={navigation("label")} className="mb-6 h-auto flex-wrap">
          {sections.map(section => <TabsTrigger key={section.id} value={section.id}>{section.label}</TabsTrigger>)}
        </TabsList>
      )}

      {/* Issue #952: first-run onboarding — self-gates on zero contexts +
          not-dismissed + can-create; renders null otherwise. */}
      {selectedTab === "dashboard-summary" && <OnboardingCard />}

      {error && (
        <Alert variant="destructive" className="mb-6">
          <AlertCircle className="h-4 w-4" />
          <AlertTitle>{tCommon("error")}</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {loading && !stats ? (
        <SpinnerLoading
          size="lg"
          message={t("loadingStats")}
          className="py-12"
        />
      ) : stats ? (
        <>
          {/* #2936: a link to a context that is not in this workspace. The
              text says nothing about whether the context exists; the detail
              page already handles switching workspaces and missing contexts. */}
          {unavailableContextId && (
            <Alert className="mb-6">
              <AlertCircle className="h-4 w-4" />
              <div className="flex items-start justify-between gap-2">
                <AlertDescription className="flex flex-wrap items-center gap-x-3 gap-y-1">
                  <span>{t("contextLinkUnavailable")}</span>
                  <Link
                    href={`/workspace/contexts/${unavailableContextId}`}
                    className="font-medium underline underline-offset-2"
                  >
                    {t("openLinkedContext")}
                  </Link>
                </AlertDescription>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon"
                  className="h-6 w-6 shrink-0"
                  aria-label={tCommon("close")}
                  onClick={() => setUnavailableContextId(null)}
                >
                  <X className="h-4 w-4" aria-hidden="true" />
                </Button>
              </div>
            </Alert>
          )}

          {/* #1496: memories that were saved but cannot be found.
              A failed embedding never reaches Qdrant, and the BM25 sparse
              vectors live there too, so recall misses these in BOTH semantic
              and keyword mode — while the count above still includes them and
              quota is still charged for them. Every number the user could see
              agreed with every other one, and all of them counted rows rather
              than searchability, which is why 467 of these accumulated on
              production with nobody noticing.

              An informational Alert, not ErrorBanner and not a toast: nothing
              the user did failed, and the house rule carves warnings out of
              the error channels. Placed directly above the count it qualifies
              — burying it would repeat the original mistake. */}
          {(stats.unsearchable_memories ?? 0) > 0 && (
            <Alert className="mb-6">
              <AlertCircle className="h-4 w-4" />
              <AlertTitle>{t("unsearchableTitle")}</AlertTitle>
              <AlertDescription>
                {t("unsearchableBody", {
                  count: stats.unsearchable_memories ?? 0,
                  total: stats.total_memories,
                })}
                {(stats.stalled_memories ?? 0) > 0 && (
                  <>
                    {" "}
                    {t("unsearchableStalled", {
                      count: stats.stalled_memories ?? 0,
                    })}
                  </>
                )}
              </AlertDescription>
            </Alert>
          )}

          {(stats.erased_memories ?? 0) > 0 && (
            <p className="mb-6 text-sm text-muted-foreground">
              {t("erasedMemories", { count: stats.erased_memories ?? 0 })}
            </p>
          )}

          <TabsContent value="dashboard-summary" forceMount hidden={selectedTab !== "dashboard-summary"}>
          {quotaSummary?.workspaceId === currentWorkspaceId && (
            <div className="mb-4"><QuotaNotice meters={quotaSummary.meters} onViewUsage={() => selectTab("dashboard-usage")} /></div>
          )}
          <KpiCards
            totalMemories={stats.total_memories}
            contextCount={stats.context_count}
            contextStats={contextStats}
            unsearchableCount={stats.unsearchable_memories ?? 0}
          />
          {memoryTimeline && (
            <MemoryTimelineChart
              timeline={memoryTimeline}
              days={timelineDays}
              onDaysChange={setTimelineDays}
            />
          )}
          <UsageTrends ref={trendsRef} />
          </TabsContent>

          {!selectedContextId && (
            <TabsContent value="dashboard-contexts" forceMount hidden={selectedTab !== "dashboard-contexts"}>
            <ContextBreakdownTable
              contexts={stats.contexts}
              totalMemories={stats.total_memories}
              privateAggregation={stats.private_aggregation}
              contextStats={contextStats}
              workspaceName={currentWorkspace?.name}
              currentUserId={user?.id}
              linkedUserIds={user?.linked_user_ids}
            />
            </TabsContent>
          )}

          {isWorkspaceAdmin && (
            <TabsContent value="dashboard-members" forceMount hidden={selectedTab !== "dashboard-members"}>
              <AdminSections
                selectedContextId={selectedContextId}
                currentWorkspaceId={currentWorkspaceId}
              />
            </TabsContent>
          )}

          <TabsContent value="dashboard-usage" forceMount hidden={selectedTab !== "dashboard-usage"}>
            <UsageStats ref={usageRef} onQuotasLoaded={handleQuotasLoaded} />
          </TabsContent>
        </>
      ) : null}
      </Tabs>
    </PageContainer>
  );
}
