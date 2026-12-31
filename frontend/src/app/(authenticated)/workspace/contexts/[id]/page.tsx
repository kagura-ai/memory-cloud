/**
 * Consolidated Context Detail Page
 *
 * Issue #232: Consolidate context detail into tabbed layout (Overview / Connections / Settings)
 * Replaces 4 separate routes with one tabbed page using entity Tabs (#225) and useTabParam (#230).
 */

"use client";

import { useEffect, useMemo, useState, useCallback } from "react";
import { useParams } from "next/navigation";
import { useTranslations } from "next-intl";
import Link from "next/link";
import dynamic from "next/dynamic";
import { PageContainer } from "@/components/common/PageContainer";
import { RoleGuidance } from "@/components/common/RoleGuidance";
import { PageHeader } from "@/components/common/PageHeader";
import { SpinnerLoading } from "@/components/common/LoadingState";
import { Button } from "@/components/ui/button";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { Separator } from "@/components/ui/separator";
import { useTabParam } from "@/hooks/useTabParam";
import { getContext } from "@/lib/api/contexts";
import type { Context } from "@/lib/types/context";
import { useAuth } from "@/contexts/AuthContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useToast } from "@/hooks/use-toast";
import { hasWorkspaceRole, WorkspaceRole } from "@/lib/auth/rbac";
import {
  Lock,
  Users,
  Globe,
  ChevronRight,
  ArrowLeft,
  AlertCircle,
} from "lucide-react";
import { OverviewTabPanel } from "@/components/contexts/OverviewTabPanel";
import { SearchDiagnosisCard } from "@/components/contexts/SearchDiagnosisCard";
import { MemoriesTabPanel } from "@/components/contexts/MemoriesTabPanel";
import { ConnectionsTabPanel } from "@/components/contexts/ConnectionsTabPanel";
import { SettingsTabPanel } from "@/components/contexts/SettingsTabPanel";
import { SearchSettingsSection } from "@/components/contexts/SearchSettingsSection";
import { ExternalRerankerNotice } from "@/components/contexts/ExternalRerankerNotice";
import { ContextMembersTabPanel } from "@/components/contexts/ContextMembersTabPanel";
import { ProtectionSection } from "@/components/contexts/ProtectionSection";
import {
  StoreTurnsSection,
  storeTurnsSectionHidden,
} from "@/components/contexts/StoreTurnsSection";
import { useStoreTurns } from "@/hooks/useStoreTurns";
import type { StoreTurns } from "@/lib/types/context";
import { ExportContextButton } from "@/components/contexts/ExportContextButton";
import { CurrentContextBadge } from "@/components/contexts/CurrentContextBadge";
import { MemoryHealthReport } from "@/components/contexts/MemoryHealthReport";
import { useMemoryHealthBreakdown } from "@/hooks/useMemoryHealthBreakdown";
// Issue #233: graph viz tab — lazy-loaded so d3 modules are code-split.
const GraphTabPanel = dynamic(
  () =>
    import("@/components/contexts/GraphTabPanel").then((m) => ({
      default: m.GraphTabPanel,
    })),
  { ssr: false },
);
// Issue #497: analyses tab — lazy-loaded so the Memory Analysis bundle
// (recharts placeholder + scatter SVG + modal) stays out of the
// non-owner sessions even though the tab itself is owner-gated upstream.
const AnalysesTabPanel = dynamic(
  () =>
    import("@/components/contexts/analyses/AnalysesTabPanel").then((m) => ({
      default: m.AnalysesTabPanel,
    })),
  { ssr: false },
);

const ADMIN_CONTEXT_TABS = [
  "overview",
  "memories",
  "connections",
  "graph",
  "settings",
] as const;
const OWNER_CONTEXT_TABS = [
  "overview",
  "memories",
  "connections",
  "graph",
  "analyses",
  "settings",
] as const;

export default function ContextDetailPage() {
  const params = useParams();
  const id = params.id as string;
  const { currentWorkspace } = useWorkspace();
  // A navigation or workspace switch cannot reuse another target's loaded data.
  return <ScopedContextDetail key={JSON.stringify([currentWorkspace?.id, id])} />;
}

function ScopedContextDetail() {
  const params = useParams();
  const contextId = params.id as string;
  const t = useTranslations("contextDetail");
  // Issue #497: analyses namespace is top-level, so a second hook
  // call is needed for the tab label. next-intl supports multiple
  // useTranslations() in one component.
  const tAnalyses = useTranslations("analyses");
  const { user } = useAuth();
  const { currentWorkspace, workspaces, switchWorkspace } = useWorkspace();
  const { toast } = useToast();
  const [targetWorkspaceId, setTargetWorkspaceId] = useState<string | null>(null);
  const [switching, setSwitching] = useState(false);
  const targetWorkspace = workspaces?.find(ws => ws.id === targetWorkspaceId);

  // All roles can discover a tab; only authorized roles mount its panel.
  const canSeeAdminTabs = hasWorkspaceRole(
    currentWorkspace?.current_user_role,
    WorkspaceRole.Admin,
  );
  // Analyses tab gating: requires owner role AND workspace allowlist
  // membership (#497). Hiding the tab entirely for non-allowlisted owners
  // keeps the UX honest — there is no path forward inside the tab until
  // the workspace is on the allowlist.
  const canSeeAnalysesTab =
    hasWorkspaceRole(
      currentWorkspace?.current_user_role,
      WorkspaceRole.Owner,
    ) && currentWorkspace?.analyses_enabled === true;
  // #2764: the Health tab is for the person who created the context. The
  // breakdown lists exactly the caller's own contexts, so it decides; while
  // it loads, or when it fails, there is no tab (and no error: the report is
  // an extra, not a precondition). A ?tab=health deep link without the tab
  // falls back to the default tab through useTabParam's allowed values.
  const { breakdown } = useMemoryHealthBreakdown();
  const canSeeHealthTab =
    breakdown?.contexts.some((entry) => entry.context_id === contextId) === true;
  const tHealth = useTranslations("memoryHealth");
  const visibleTabs = useMemo<readonly string[]>(() => {
    const base = canSeeAnalysesTab ? OWNER_CONTEXT_TABS : ADMIN_CONTEXT_TABS;
    // Health sits before Settings, like Analyses; Members (#2895, every
    // role) comes right before Settings.
    return [
      ...base.slice(0, -1),
      ...(canSeeHealthTab ? ["health"] : []),
      "members",
      "settings",
    ];
  }, [canSeeAnalysesTab, canSeeHealthTab]);
  const [tab, setTab] = useTabParam("overview", "tab", visibleTabs);
  const [context, setContext] = useState<Context | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const fetchContext = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      setTargetWorkspaceId(null);
      if (!currentWorkspace?.id) return;
      const ctx = await getContext(contextId);
      if (!ctx.workspace_id || ctx.workspace_id !== currentWorkspace.id) {
        setContext(null);
        setTargetWorkspaceId(ctx.workspace_id ?? null);
        return;
      }
      setContext(ctx);
    } catch {
      setError(t("failedToLoad"));
    } finally {
      setLoading(false);
    }
  }, [contextId, currentWorkspace?.id, t]);

  useEffect(() => {
    fetchContext();
  }, [fetchContext]);


  useEffect(() => {
    const title = context?.display_name || context?.name || t("title");
    document.title = `${title} - Kagura Memory Cloud`;
  }, [context, t]);

  const handleContextUpdated = useCallback((updated: Context) => {
    setContext(updated);
  }, []);

  // #3091: the store_turns status, for the settings section, the lane lock in
  // the search settings and the memory list's "Show stored turns" switch.
  const tStoreTurns = useTranslations("contexts.storeTurns");
  const storeTurns = useStoreTurns(
    contextId,
    canSeeAdminTabs && context !== null,
    tStoreTurns("loadFailed"),
  );
  const { setStatus: setStoreTurnsStatus } = storeTurns;
  const handleStoreTurnsChanged = useCallback(
    (next: StoreTurns) => {
      setStoreTurnsStatus(next);
      setContext((prev) => (prev ? { ...prev, store_turns: next.enabled } : prev));
    },
    [setStoreTurnsStatus],
  );

  if (loading) {
    return (
      <PageContainer>
        <SpinnerLoading size="lg" message={t("loading")} />
      </PageContainer>
    );
  }

  if (targetWorkspace) {
    return (
      <PageContainer>
        <Alert>
          <AlertCircle className="h-4 w-4" />
          <AlertTitle>{t("switchWorkspace.title")}</AlertTitle>
          <AlertDescription>
            <p>{t("switchWorkspace.message")}</p>
            <p className="font-medium">{targetWorkspace.name}</p>
            <Button className="mt-4" disabled={switching} onClick={async () => {
              setSwitching(true);
              try {
                // The provider verifies membership, refreshes the selected
                // workspace, and reopens this same URL (including its tab).
                await switchWorkspace(targetWorkspace.id);
              } catch {
                toast({ title: t("switchWorkspace.failed"), variant: "destructive" });
              } finally {
                setSwitching(false);
              }
            }}>
              {t("switchWorkspace.action")}
            </Button>
          </AlertDescription>
        </Alert>
      </PageContainer>
    );
  }

  if (error || !context) {
    return (
      <PageContainer>
        <Alert variant="destructive">
          <AlertCircle className="h-4 w-4" />
          <AlertTitle>{t("notFoundTitle")}</AlertTitle>
          <AlertDescription>
            {error || t(targetWorkspaceId ? "failedToLoad" : "notFoundDescription")}
          </AlertDescription>
        </Alert>
        <Link href="/workspace/contexts">
          <Button variant="outline" className="mt-4">
            <ArrowLeft className="h-4 w-4 mr-2" />
            {t("backToContexts")}
          </Button>
        </Link>
      </PageContainer>
    );
  }

  const displayName = context.display_name || context.name;

  // Mirror the icon + color choice on the contexts list page so the title
  // glyph is the same one the user just clicked through.
  // - Public  → Globe (purple)
  // - Private → Lock  (blue)
  // - Shared  → Users (green)
  const privacyIcon = context.is_public ? (
    <Globe
      className="h-5 w-5 text-purple-600 dark:text-purple-400 inline-block"
      aria-label={t("publicContext")}
    />
  ) : context.is_private ? (
    <Lock
      className="h-5 w-5 text-blue-600 dark:text-blue-400 inline-block"
      aria-label={t("privateContext")}
    />
  ) : (
    <Users
      className="h-5 w-5 text-green-600 dark:text-green-400 inline-block"
      aria-label={t("sharedContext")}
    />
  );

  // Spans only: this renders inside the PageHeader <h1>.
  const pageTitle = (
    <span className="flex items-center gap-2">
      {privacyIcon}
      <span className="min-w-0 break-words">{displayName}</span>
    </span>
  );

  return (
    <PageContainer>
      <PageHeader
        breadcrumb={
          <nav className="flex min-w-0 items-center gap-2 text-sm text-gray-600 dark:text-gray-400">
            <Link
              href="/workspace/contexts"
              className="shrink-0 hover:text-gray-900 dark:hover:text-gray-200 hover:underline"
            >
              {t("breadcrumbContexts")}
            </Link>
            <ChevronRight className="h-4 w-4 shrink-0" />
            <span className="truncate text-gray-900 dark:text-gray-100">
              {displayName}
            </span>
          </nav>
        }
        title={pageTitle}
        // #3138: status badges sit beside the title, so the actions hold
        // only Export and the title is not squeezed at 390px.
        titleAddon={
          <>
            {contextId === user?.current_context_id && (
              <CurrentContextBadge />
            )}
            {context.is_default && (
              <Badge variant="secondary">{t("default")}</Badge>
            )}
            {context.sleep_mode !== "skip" && (
              <Badge variant="outline">
                {
                  {
                    full: t("sleepModeBadgeFull"),
                    edges_only: t("sleepModeBadgeEdgesOnly"),
                  }[context.sleep_mode]
                }
              </Badge>
            )}
          </>
        }
        actions={
          // #1941: export stays available on a capacity-locked workspace
          <ExportContextButton
            contextId={contextId}
            contextName={context.name}
          />
        }
      />

      {(context.feed_management_mode === "feed" || context.feed_management_mode === "stopping") && (
        <Alert className="mb-4">
          <Lock className="h-4 w-4" />
          <AlertTitle>{t("feedManaged.title")}</AlertTitle>
          <AlertDescription>{t(context.feed_management_mode === "stopping" ? "feedManaged.stopping" : "feedManaged.description")}</AlertDescription>
        </Alert>
      )}
      <Tabs value={tab} onValueChange={setTab}>
        {/* Up to eight tabs: the TabsList primitive scrolls sideways on a
            narrow screen instead of widening the page. */}
        <TabsList className="w-full">
          <TabsTrigger value="overview">{t("tabs.overview")}</TabsTrigger>
          <TabsTrigger value="memories">{t("tabs.memories")}</TabsTrigger>
          <TabsTrigger value="connections">{t("tabs.connections")}</TabsTrigger>
          <TabsTrigger value="graph">{t("tabs.graph")}</TabsTrigger>
          {/* Analyses tab is owner-only AND requires allowlist membership.
              Owners whose workspace is not on the allowlist do not see
              the tab at all (#497 — operator preference). */}
          {canSeeAnalysesTab && (
            <TabsTrigger value="analyses">{tAnalyses("tabLabel")}</TabsTrigger>
          )}
          {canSeeHealthTab && (
            <TabsTrigger value="health">{tHealth("tabLabel")}</TabsTrigger>
          )}
          <TabsTrigger value="members">{t("tabs.members")}</TabsTrigger>
          <TabsTrigger value="settings">{t("tabs.settings")}</TabsTrigger>
        </TabsList>

        <TabsContent value="overview">
          <OverviewTabPanel contextId={contextId} context={context} />
        </TabsContent>

        {/* TabsContent for admin-only tabs is also gated so the panels never
            render for member/viewer (eliminates one-frame flash on direct
            ?tab=settings deep-link before the URL snap effect fires, and
            keeps GraphTabPanel's d3 bundle out of non-admin sessions). */}
        {canSeeAdminTabs ? (
          <>
            <TabsContent value="memories">
              <MemoriesTabPanel
                contextId={contextId}
                readOnly={context.feed_management_mode === "feed" || context.feed_management_mode === "stopping"}
                showStoredTurnsToggle={
                  storeTurns.status !== null &&
                  (storeTurns.status.enabled || storeTurns.status.turn_count > 0)
                }
              />
            </TabsContent>

            <TabsContent value="connections">
              <ConnectionsTabPanel contextId={contextId} />
            </TabsContent>

            <TabsContent value="graph">
              <GraphTabPanel contextId={contextId} readOnly={context.feed_management_mode === "feed" || context.feed_management_mode === "stopping"} />
            </TabsContent>

            <TabsContent value="settings">
              {/* #3138: min-w-0 on each fieldset. A fieldset's default
                  min-inline-size is min-content, which widened the page at 390px. */}
              <fieldset className="min-w-0" disabled={context.feed_management_mode === "feed" || context.feed_management_mode === "stopping"}>
              <SettingsTabPanel
                contextId={contextId}
                context={context}
                onContextUpdated={handleContextUpdated}
              />
              <Separator className="my-8" />
              <SearchSettingsSection
                contextId={contextId}
                storeTurnsEnabled={
                  storeTurns.status?.enabled ?? context.store_turns === true
                }
                sleepMode={context.sleep_mode}
                isPrivate={context.is_private}
                isPublic={context.is_public}
              />
              </fieldset>
              {/* #3144: turn storage sits with the search settings that read it;
                  ProtectionSection (lock and delete) stays the last section. */}
              {!storeTurnsSectionHidden(storeTurns.status) && (
                <>
                  <Separator className="my-8" />
                  <fieldset className="min-w-0" disabled={context.feed_management_mode === "feed" || context.feed_management_mode === "stopping"}>
                  <StoreTurnsSection
                    contextId={contextId}
                    status={storeTurns.status}
                    loading={storeTurns.loading}
                    error={storeTurns.error}
                    onChanged={handleStoreTurnsChanged}
                  />
                  </fieldset>
                </>
              )}
              <Separator className="my-8" />
              <SearchDiagnosisCard contextId={contextId} />
              <Separator className="my-8" />
              <fieldset className="min-w-0" disabled={context.feed_management_mode === "feed" || context.feed_management_mode === "stopping"}>
              <ProtectionSection context={context} />
              </fieldset>
            </TabsContent>
          </>
        ) : (
          ADMIN_CONTEXT_TABS.filter((value) => value !== "overview").map((value) => (
            <TabsContent key={value} value={value} className="space-y-4">
              <RoleGuidance required={WorkspaceRole.Admin} />
              {/* #3393: a member is told where their recalls send to, also
                  without the settings themselves. */}
              {value === "settings" && context.external_reranker_provider && (
                <ExternalRerankerNotice
                  provider={context.external_reranker_provider}
                />
              )}
            </TabsContent>
          ))
        )}
        {/* Analyses TabsContent gated on tab visibility so the scatter
            bundle never enters non-owner / non-allowlisted sessions. */}
        {canSeeAnalysesTab && (
          <TabsContent value="analyses">
            <AnalysesTabPanel
              contextId={contextId}
              contextName={context.display_name || context.name}
            />
          </TabsContent>
        )}
        {canSeeHealthTab && (
          <TabsContent value="health">
            <MemoryHealthReport scope={contextId} />
          </TabsContent>
        )}
        {/* #2895: every role opens Members; the panel decides what each may
            do. Like the members section it replaced in Settings, it stays
            outside the feed-managed fieldset. */}
        <TabsContent value="members">
          <ContextMembersTabPanel
            contextId={contextId}
            context={context}
            onOpenSettings={() => setTab("settings")}
          />
        </TabsContent>
      </Tabs>
    </PageContainer>
  );
}
