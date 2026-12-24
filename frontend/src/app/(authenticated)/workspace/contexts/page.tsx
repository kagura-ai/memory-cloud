"use client";

/**
 * Contexts Management Page
 *
 * Allows users to create, view, switch, and delete contexts.
 * Each context corresponds to a separate Qdrant collection for memory isolation.
 *
 * Issue #82: Context-based Multi-Collection Support
 * Issue #223: i18n support
 */

import { useEffect, useState, useCallback, useRef } from "react";
import { useRouter, useSearchParams } from "next/navigation";
import Link from "next/link";
import { useTranslations, useLocale } from "next-intl";
import { useAuth } from "@/contexts/AuthContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useMemoryContext } from "@/contexts/MemoryContextContext";
import { SleepModeBadge } from "@/components/contexts/SleepModeBadge";
import { CurrentContextBadge } from "@/components/contexts/CurrentContextBadge";
import { ContextPrivacyChoice } from "@/components/contexts/ContextPrivacyChoice";
import { SearchPurposeSelect } from "@/components/contexts/SearchPurposeSelect";
import {
  DEFAULT_SEARCH_PURPOSE,
  PRESET_SEARCH_PURPOSES,
  type PresetSearchPurpose,
} from "@/lib/searchPurposes";
import {
  ContextUseChoice,
  useContextUseText,
} from "@/components/contexts/ContextUseChoice";
import {
  applyContextSetup,
  CONTEXT_USE_PRESETS,
  CONTEXT_USES,
  type ContextUse,
} from "@/lib/contextUses";
import {
  MemoryHealthReport,
  MemoryHealthStatusBadge,
} from "@/components/contexts/MemoryHealthReport";
import { useMemoryHealthBreakdown } from "@/hooks/useMemoryHealthBreakdown";
import { UNATTRIBUTED_SCOPE } from "@/lib/api/memory-health";
import { formatDateTime, formatRelativeTime } from "@/lib/utils/datetime";
import {
  Plus,
  FolderOpen,
  Brain,
  AlertCircle,
  AlertTriangle,
  Loader2,
  Zap,
  Settings2,
  ChevronDown,
  BarChart,
  MoreVertical,
  ShieldCheck,
  Lock,
  Users,
  Globe,
  Database,
  Activity,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { GettingStarted } from "@/components/onboarding/GettingStarted";
import { onboardingScope } from "@/components/onboarding/progress";
import { PageHeader } from "@/components/common/PageHeader";
import { FeatureGateNotice } from "@/components/common/FeatureGateNotice";
import { PageContainer } from "@/components/common/PageContainer";
import { SpinnerLoading } from "@/components/common/LoadingState";
import { cn } from "@/lib/utils";
import { typography, colors } from "@/styles/design-tokens";
import {
  getContexts,
  createContext,
  getContextStats,
  getEmbeddingModels,
  type EmbeddingModel,
} from "@/lib/api/contexts";
import { checkOpenAIKeyStatus } from "@/lib/api/workspaces";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { useCanUpgrade } from "@/hooks/useCanUpgrade";
import { useFeatureGate } from "@/hooks/useFeatureGate";
import { useErrorGate } from "@/hooks/useErrorGate";
import { usePlanTierMatrix } from "@/hooks/usePlanFeatures";
import { hasWorkspaceRole, WorkspaceRole } from "@/lib/auth/rbac";
import { ApiError } from "@/lib/api/base";
import { gateFromFacts, quotaGate } from "@/lib/gates/featureGates";
import type { Context, ContextStats } from "@/lib/types/context";
import { CONTEXT_TEMPLATES, getTemplate } from "@/lib/templates/usage-guide";
import { createExternalAPIKey } from "@/lib/api/external-keys";
import { contextOwnerKind, contextOwnerLabel } from "@/lib/utils/contextOwner";
import { EmptyState } from "@/components/ui/empty-state";
import { useToast } from "@/hooks/use-toast";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

// Constants (must match backend validation)
const CONTEXT_NAME_PATTERN = /^[a-z0-9_-]+$/;

/** The context-cap notice; every create control it disables points here. */
const CONTEXT_QUOTA_NOTICE_ID = "context-quota-notice";

/**
 * #1646 (Q2): a create dialog's error line. A QUOTA refusal (`err.gate` is a
 * quota) renders as the gate notice — the same copy, and the same Plan-page
 * rule, as the page's own cap notice — instead of a sentence; every other
 * error keeps the string the handler built (`message`). A refusal from a
 * server that sent no gate details has no `err.gate`, so it stays a string.
 */
function CreateErrorNotice({
  message,
  refusal,
}: {
  message: string | null;
  refusal: unknown;
}) {
  const gate = useErrorGate(refusal, "contexts");
  if (gate?.state === "quota") {
    return <FeatureGateNotice gate={gate} className="mb-0" />;
  }
  if (!message) return null;
  return (
    <Alert variant="destructive">
      <AlertCircle className="h-4 w-4" />
      <AlertDescription>{message}</AlertDescription>
    </Alert>
  );
}

export default function ContextsPage() {
  const t = useTranslations("contexts");
  const tCommon = useTranslations("common");
  const tDetail = useTranslations("contextDetail");
  const router = useRouter();
  const searchParams = useSearchParams();
  const { user } = useAuth();
  const locale = useLocale();
  const { currentWorkspace } = useWorkspace();
  // Current context is derived from URL via MemoryContextContext; the
  // server-side current_context_id was removed when contexts became
  // URL-driven, so this hook is the only source of truth.
  const { contextId: currentContextId } = useMemoryContext();
  const [contexts, setContexts] = useState<Context[]>([]);
  const [loading, setLoading] = useState(true);

  // #1755: who made a context, as the list shows it (rule in
  // lib/utils/contextOwner.ts, shared with the dashboard breakdown). The
  // filter offers only the two states a row can be attributed to; a row
  // with an unknown creator matches neither.
  const ownerKindOf = (context: Context) =>
    contextOwnerKind(context.created_by, user?.id, user?.linked_user_ids);
  const OWNER_FILTERS = ["all", "mine", "shared"] as const;
  const [ownerFilter, setOwnerFilter] =
    useState<(typeof OWNER_FILTERS)[number]>("all");
  const visibleContexts =
    ownerFilter === "all"
      ? contexts
      : contexts.filter((c) => ownerKindOf(c) === ownerFilter);
  // A filter chosen in one workspace means nothing in the next.
  useEffect(() => {
    setOwnerFilter("all");
  }, [currentWorkspace?.id]);

  // Check if context quota is reached (Issue #188, corrected in #1487).
  //
  // This used to be `plan_name === "free" && contexts.length >= 1`, which
  // re-implemented the server's quota in the browser and got it wrong four
  // ways: it ignored the PLAN_*_MAX_CONTEXTS settings overrides, ignored the
  // purchasable addon bonus, never gated basic (3) or pro (20) at all, and hid
  // the quota dialog behind a control it had already disabled.
  //
  // The server now sends the effective cap it actually enforces, so read it.
  // `undefined` (older API, or workspace still loading) means "do not block" —
  // the create call is still authoritative and returns a clear error.
  //
  // Count with max(list, workspace stat) rather than either alone, because the
  // two are wrong in opposite directions:
  //   - `contexts.length` is ACCESS-FILTERED — GET /contexts hides other users'
  //     private contexts, so an admin can see 1 of 20 and think there is room,
  //     while the server counts all 20 and rejects.
  //   - `context_count` matches the server's own query exactly (workspace_id +
  //     deleted_at IS NULL, the same as the create check) but comes from the
  //     workspace payload, so it can lag by one right after a create.
  // Taking the larger never under-counts, which is the direction that produces
  // a promise the server then breaks.
  const maxContexts = currentWorkspace?.max_contexts;
  const usedContexts = Math.max(
    contexts.length,
    currentWorkspace?.context_count ?? 0,
  );
  const [error, setError] = useState<string | null>(null);
  const [actionLoading, setActionLoading] = useState<string | null>(null);
  const [hasOpenAIKey, setHasOpenAIKey] = useState<boolean | null>(null); // Issue #165: API key check

  // Create dialog state (Advanced)
  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [newContextName, setNewContextName] = useState("");
  const [newContextDisplayName, setNewContextDisplayName] = useState("");
  const [newContextDescription, setNewContextDescription] = useState("");
  const [newContextSummary, setNewContextSummary] = useState("");
  const [newContextUsageGuide, setNewContextUsageGuide] = useState("");
  // Note: Embedding model is now fixed via EMBEDDING_MODEL env var (single collection mode)
  const [isPrivate, setIsPrivate] = useState(true); // Issue #165: Privacy control
  const [newEmbeddingModel, setNewEmbeddingModel] = useState<string>(""); // Issue #49: empty = default
  // #2983: applied after the create; the default is today's defaults.
  const [newSearchPurpose, setNewSearchPurpose] = useState<PresetSearchPurpose>(
    DEFAULT_SEARCH_PURPOSE,
  );
  // #3326: what the context is for; fills in values, stored nowhere.
  const contextUseText = useContextUseText();
  const [contextUse, setContextUse] = useState<ContextUse | null>(null);
  const [newAboutYou, setNewAboutYou] = useState(true);
  const isPresetGuide = (guide: string) =>
    CONTEXT_USES.some((preset) => contextUseText.guide(preset) === guide);
  const guideNote =
    !contextUse || !newContextUsageGuide.trim()
      ? ""
      : isPresetGuide(newContextUsageGuide)
        ? t("use.guideFilled")
        : t("use.guideKept");
  const chooseContextUse = (use: ContextUse | null) => {
    setContextUse(use);
    setNewAboutYou(true);
    if (use) setIsPrivate(CONTEXT_USE_PRESETS[use].is_private);
    // Only an empty field or an unedited preset text is replaced.
    setNewContextUsageGuide((guide) =>
      !guide.trim() || isPresetGuide(guide)
        ? use
          ? contextUseText.guide(use)
          : ""
        : guide,
    );
  };
  // Left without creating: both create dialogs share `isPrivate`, so a use
  // must not stay behind with the visibility and the guide it set.
  const handleCreateDialogOpenChange = (open: boolean) => {
    setCreateDialogOpen(open);
    if (!open && contextUse) {
      chooseContextUse(null);
      setIsPrivate(true);
    }
  };
  const [createError, setCreateError] = useState<string | null>(null);
  // #1646 (Q2): the refusal behind `createError`, so a quota refusal renders
  // as the gate notice (CreateErrorNotice). Cleared with every new attempt.
  const [createRefusal, setCreateRefusal] = useState<unknown>(null);
  const [creating, setCreating] = useState(false);

  // Quick Create dialog state (Issue #169)
  const [quickCreateDialogOpen, setQuickCreateDialogOpen] = useState(false);
  const [quickCreateName, setQuickCreateName] = useState("");
  const [quickCreateError, setQuickCreateError] = useState<string | null>(null);
  const [quickCreateRefusal, setQuickCreateRefusal] = useState<unknown>(null);
  const [quickCreating, setQuickCreating] = useState(false);

  // Embedding models (Issue #49)
  const [embeddingModels, setEmbeddingModels] = useState<EmbeddingModel[]>([]);
  const [defaultEmbeddingModel, setDefaultEmbeddingModel] =
    useState<string>("");

  // API Key setup dialog state
  const [apiKeyDialogOpen, setApiKeyDialogOpen] = useState(false);
  const [apiKeyValue, setApiKeyValue] = useState("");
  const [apiKeySaving, setApiKeySaving] = useState(false);
  const [apiKeyError, setApiKeyError] = useState<string | null>(null);
  const { toast } = useToast();

  // #2764: memory health of the contexts the caller created. One request per
  // page load, never awaited by the list: badges and the unattributed card
  // fill in when it arrives, and a failed request leaves them out silently.
  const tHealth = useTranslations("memoryHealth");
  const { breakdown: healthBreakdown } = useMemoryHealthBreakdown();
  const healthByContext = new Map(
    (healthBreakdown?.contexts ?? []).flatMap((entry) =>
      entry.context_id ? [[entry.context_id, entry.overall_status] as const] : [],
    ),
  );
  const unattributedHealth = healthBreakdown?.contexts.find(
    (entry) => entry.context_id === null,
  );
  const [unattributedHealthOpen, setUnattributedHealthOpen] = useState(false);

  // Stats state
  const [contextStats, setContextStats] = useState<
    Record<string, ContextStats>
  >({});
  const [loadingStats, setLoadingStats] = useState<Record<string, boolean>>({});

  // Issue #398: admin/owner-only controls (create button, per-row kebab,
  // settings/connections/graph navigation). hasWorkspaceRole returns false
  // while currentWorkspace hydrates — controls stay hidden until role is known.
  const canManageContexts = hasWorkspaceRole(
    currentWorkspace?.current_user_role,
    WorkspaceRole.Admin,
  );
  // The kebab "Analysis" entry mirrors the analyses tab gating in
  // [id]/page.tsx: owner role AND workspace allowlist membership.
  // Both must be true for the menu to appear (#497).
  const canStartAnalysis =
    hasWorkspaceRole(
      currentWorkspace?.current_user_role,
      WorkspaceRole.Owner,
    ) && currentWorkspace?.analyses_enabled === true;
  const tAnalyses = useTranslations("analyses");
  // #1643: may we point this member at /workspace/settings/plan at all? The
  // explanatory copy around every upsell stays either way — only the
  // actionable element is withheld.
  const canUpgrade = useCanUpgrade();

  // #1645: the context cap as a gate descriptor — WRAPPED, not replaced: the
  // count logic above does not move. An unknown cap (`maxContexts` undefined,
  // an older API) is limit 0, which never blocks. A cap of 0 — a tier that
  // excludes contexts altogether (the server's zero floor) — is not a quota
  // the descriptor expresses, so it keeps blocking here exactly as before.
  const tiers = usePlanTierMatrix();
  const contextQuota = quotaGate({
    key: "contexts",
    current: usedContexts,
    limit: maxContexts ?? 0,
    planName: currentWorkspace?.plan_name,
    tiers,
    canUpgrade: canUpgrade === true,
    locale,
  });
  // #1645: the quota upsell reads the descriptor's NARROWED answer, not the
  // raw Plan-page one: an owner at the top tier's cap has no served tier that
  // raises it, so the Plan page would be a dead end. `quotaGate` reads limit
  // 0 as "unknown" and answers "allowed", so a KNOWN zero cap is lifted
  // through `gateFromFacts` from the counts the page holds: the same
  // narrowing, which offers the upgrade exactly when a served tier's cap is
  // above zero.
  const zeroCapGate =
    maxContexts === 0
      ? gateFromFacts(
          {
            state: "quota",
            quotaType: "contexts",
            current: usedContexts,
            limit: 0,
            currentPlan: currentWorkspace?.plan_name || undefined,
          },
          {
            fallbackKey: "contexts",
            canUpgrade: canUpgrade === true,
            locale,
            tiers,
          },
        )
      : null;
  // #1646 (Q1): the ONE descriptor the cap notice renders, and the one every
  // create control is disabled on — so a disabled control's
  // `aria-describedby` always points at a notice that is on screen.
  const contextCapGate = zeroCapGate ?? contextQuota;
  const isQuotaReached = contextCapGate.state === "quota";

  // #1645: may a context be made shared on this tier? One gate for both
  // create dialogs, read from the tier matrix's `shared_contexts` — the same
  // answer context settings gets. `pending` (still resolving) keeps the
  // option inert and silent: no upsell before the answer is known. #1646:
  // ContextPrivacyChoice renders it, once, for both dialogs.
  const shared = useFeatureGate("shared_contexts");

  const fetchContexts = useCallback(async () => {
    try {
      setLoading(true);
      setError(null);
      const response = await getContexts();
      setContexts(response.contexts);
    } catch (err) {
      setError("Failed to load contexts");
    } finally {
      setLoading(false);
    }
  }, []);

  // Issue #1167: with BYOK off the key-status probe 404s and env keys serve
  // embeddings — skip the check so hasOpenAIKey stays null (creation enabled,
  // no "configure key" CTA pointing at a disabled page).
  const systemFeatures = useSystemFeatures();
  const byokEnabled = systemFeatures?.byok === true;
  const checkApiKey = useCallback(async () => {
    if (!user?.current_workspace_id) return;
    if (!byokEnabled) return;

    try {
      const status = await checkOpenAIKeyStatus(user.current_workspace_id);
      // #1495: gate on whether embedding WORKS, not on whether this workspace
      // owns a key. #1167 already handled the BYOK-off case above; this closes
      // the other half — BYOK on AND a platform credential set, where has_key
      // is false for a workspace that embeds perfectly well. Gating creation on
      // it is #1487 all over again.
      //
      // `?? null` so a server predating the field leaves the gate open rather
      // than blocking on a question it never answered.
      setHasOpenAIKey(status.embedding_available ?? null);
    } catch (err) {
      setHasOpenAIKey(null);
    }
  }, [user?.current_workspace_id, byokEnabled]);

  useEffect(() => {
    fetchContexts();
    // Fetch available embedding models
    getEmbeddingModels()
      .then((resp) => {
        setEmbeddingModels(resp.models);
        setDefaultEmbeddingModel(resp.default_model);
      })
      .catch(() => {}); // Non-critical: selector won't show
  }, [fetchContexts]);

  // v0.42 review #38: the key-status probe legitimately re-runs once the byok
  // flag resolves (checkApiKey depends on byokEnabled). Kept in its OWN effect
  // so that late flag resolution does not re-fire fetchContexts /
  // getEmbeddingModels above — which double-fetched contexts + models and
  // re-flashed the loading skeleton on every first visit.
  useEffect(() => {
    checkApiKey();
  }, [checkApiKey]);

  // Redirect ?edit=<id> to settings page (Issue #96: edit modal removed)
  const editHandled = useRef(false);
  useEffect(() => {
    const editId = searchParams.get("edit");
    if (editId && !editHandled.current) {
      editHandled.current = true;
      router.replace(`/workspace/contexts/${editId}?tab=settings`);
    }
  }, [searchParams, router]);

  // Auto-select Shared for Admins when opening create dialogs
  useEffect(() => {
    if (
      (createDialogOpen || quickCreateDialogOpen) &&
      currentWorkspace?.current_user_role === "admin"
    ) {
      setIsPrivate(false); // Admins can only create shared contexts
    }
  }, [
    createDialogOpen,
    quickCreateDialogOpen,
    currentWorkspace?.current_user_role,
  ]);

  // Issue #169: Quick Create - minimal form, just name
  const handleQuickCreate = async () => {
    setQuickCreateRefusal(null);
    if (!quickCreateName.trim()) {
      setQuickCreateError(t("nameRequired"));
      return;
    }

    if (!CONTEXT_NAME_PATTERN.test(quickCreateName)) {
      setQuickCreateError(t("invalidName"));
      return;
    }

    try {
      setQuickCreating(true);
      setQuickCreateError(null);
      await createContext({
        expected_workspace_id: currentWorkspace?.id,
        name: quickCreateName.trim(),
        is_private: isPrivate, // Issue #182: Privacy control
      });
      setQuickCreateDialogOpen(false);
      setQuickCreateName("");
      setIsPrivate(true); // Reset to default
      fetchContexts();
    } catch (err: unknown) {
      const apiError = err instanceof ApiError ? err : null;

      let errorMessage =
        apiError?.details?.detail ||
        (err instanceof Error ? err.message : t("failedToCreate"));

      // Translate common error messages. A quota refusal needs none: it
      // renders as the gate notice (CreateErrorNotice), not as this string.
      if (
        errorMessage.includes("already exists") ||
        errorMessage.includes("name taken")
      ) {
        errorMessage = t("nameTaken");
      } else if (
        errorMessage.includes("Invalid") &&
        errorMessage.includes("name")
      ) {
        errorMessage = t("invalidName");
      }

      setQuickCreateError(errorMessage);
      setQuickCreateRefusal(err);
    } finally {
      setQuickCreating(false);
    }
  };

  // Advanced Create - full form with all options
  const handleCreateContext = async () => {
    setCreateRefusal(null);
    if (!newContextName.trim()) {
      setCreateError(t("nameRequired"));
      return;
    }

    // Validate context name format (must match backend)
    if (!CONTEXT_NAME_PATTERN.test(newContextName)) {
      setCreateError(t("invalidName"));
      return;
    }

    try {
      setCreating(true);
      setCreateError(null);
      const created = await createContext({
        expected_workspace_id: currentWorkspace?.id,
        name: newContextName.trim(),
        display_name: newContextDisplayName.trim() || undefined,
        description: newContextDescription.trim() || undefined,
        summary: newContextSummary.trim() || undefined,
        usage_guide: newContextUsageGuide.trim() || undefined,
        embedding_model: newEmbeddingModel || undefined,
        is_private: isPrivate, // Issue #165
      });
      const purpose =
        newSearchPurpose === DEFAULT_SEARCH_PURPOSE
          ? undefined
          : newSearchPurpose;
      const aboutYou =
        contextUse && CONTEXT_USE_PRESETS[contextUse].offers_about_you
          ? newAboutYou
          : undefined;
      setCreateDialogOpen(false);
      setNewContextName("");
      setNewContextDisplayName("");
      setNewContextDescription("");
      setNewContextSummary("");
      setNewContextUsageGuide("");
      setIsPrivate(true);
      setNewEmbeddingModel("");
      setNewSearchPurpose(DEFAULT_SEARCH_PURPOSE);
      setContextUse(null);
      setNewAboutYou(true);
      // The create is done: the follow-up below does not hold the dialog's
      // busy state.
      setCreating(false);
      fetchContexts();
      // #2983: the default purpose is the create's own defaults, so only
      // another purpose needs the search-config update, and #3326 the
      // personal use, in the same request. The context exists
      // either way: a failed update is reported, not rolled back.
      if (purpose !== undefined || aboutYou !== undefined) {
        try {
          await applyContextSetup(created.id, { purpose, aboutYou });
        } catch (err: unknown) {
          const reason = err instanceof Error ? err.message : "";
          const purposeText = reason
            ? t("searchPurposeNotAppliedReason", { reason })
            : t("searchPurposeNotApplied");
          toast({
            title: tCommon("error"),
            description:
              aboutYou === undefined
                ? purposeText
                : [
                    purpose === undefined ? t("use.created") : purposeText,
                    t("use.aboutYouNotApplied"),
                    ...(purpose === undefined && reason
                      ? [t("use.reason", { reason })]
                      : []),
                  ].join(" "),
            variant: "destructive",
            // Too much to read in the default five seconds: it stays until
            // it is closed.
            ...(aboutYou === undefined ? {} : { duration: Infinity }),
          });
        }
      }
    } catch (err: unknown) {
      setCreateRefusal(err);
      const errorMessage =
        err instanceof Error ? err.message : t("failedToCreate");

      // Translate common error messages (but keep resource_id duplicates
      // as-is). A quota refusal needs none: it renders as the gate notice
      // (CreateErrorNotice), not as this string.
      if (errorMessage.includes("already used")) {
        // Resource ID duplicate error - show API message as-is (includes context name)
        setCreateError(errorMessage);
      } else if (
        errorMessage.includes("already exists") ||
        errorMessage.includes("name taken")
      ) {
        setCreateError(t("nameTaken"));
      } else if (
        errorMessage.includes("Invalid") &&
        errorMessage.includes("name")
      ) {
        setCreateError(t("invalidName"));
      } else {
        setCreateError(errorMessage);
      }
    } finally {
      setCreating(false);
    }
  };

  const handleViewStats = async (context: Context) => {
    router.push(`/workspace/contexts/${context.id}`);
  };

  const handleLoadStats = async (context: Context) => {
    if (loadingStats[context.id]) return;

    try {
      setLoadingStats((prev) => ({ ...prev, [context.id]: true }));
      const stats = await getContextStats(context.id);
      setContextStats((prev) => ({ ...prev, [context.id]: stats }));
    } catch (err) {
    } finally {
      setLoadingStats((prev) => ({ ...prev, [context.id]: false }));
    }
  };

  const handleSaveApiKey = async () => {
    try {
      setApiKeySaving(true);
      setApiKeyError(null);

      // Validation
      if (!apiKeyValue.trim()) {
        setApiKeyError(t("apiKeyRequired"));
        return;
      }

      if (!apiKeyValue.startsWith("sk-")) {
        setApiKeyError(t("invalidApiKeyFormat"));
        return;
      }

      // Create OpenAI API key
      await createExternalAPIKey({
        key_name: "OPENAI_API_KEY",
        provider: "openai",
        value: apiKeyValue.trim(),
      });

      // Success
      toast({
        title: tCommon("success"),
        description: t("apiKeySaved"),
      });

      // Refresh OpenAI key status
      await checkApiKey();

      // Close dialog and reset
      setApiKeyDialogOpen(false);
      setApiKeyValue("");
      setApiKeyError(null);
    } catch (err: unknown) {
      const apiErr = err instanceof ApiError ? err : null;
      let errorMessage = t("failedToSaveApiKey");
      if (
        apiErr?.status === 409 ||
        apiErr?.details?.detail?.includes("already exists")
      ) {
        errorMessage = t("apiKeyAlreadyExists");
      } else if (apiErr?.details?.detail) {
        errorMessage = apiErr.details.detail;
      } else if (err instanceof Error) {
        errorMessage = err.message;
      }

      setApiKeyError(errorMessage);
      toast({
        title: tCommon("error"),
        description: errorMessage,
        variant: "destructive",
      });
    } finally {
      setApiKeySaving(false);
    }
  };

  return (
    <PageContainer>
      <PageHeader
        title={t("title")}
        // #1755: the list is the current workspace only; say which one.
        description={
          currentWorkspace?.name
            ? t("subtitleInWorkspace", { workspace: currentWorkspace.name })
            : t("subtitle")
        }
        actions={
          <div className="flex flex-wrap items-center gap-2">
            {/* Issue #169: Dropdown for Quick Create vs Advanced Create */}
            {/* Issue #398: admin/owner-only — hidden for member/viewer. */}
            {canManageContexts && usedContexts > 0 && (
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    size="sm"
                    // #1487: NOT disabled — on either condition.
                    //
                    // A missing BYOK key must not gate this: context creation
                    // has no server-side key precondition (the create path
                    // makes the row, the search config and the collection with
                    // no embedding call and no key lookup) and the probe was
                    // added as *guidance* (#181), not an entitlement gate.
                    //
                    // A reached quota must not gate it either. This is the
                    // dropdown TRIGGER: it stays enabled so the two create
                    // items stay discoverable. At the cap they are disabled
                    // and point (aria-describedby) at the cap notice below
                    // the header, which explains why without any interaction
                    // (#1646 Q1 — it replaced the quota dialog these items
                    // used to open instead).
                  >
                    <Plus className="h-4 w-4 mr-2" />
                    {t("newContext")}
                    <ChevronDown className="h-4 w-4 ml-1" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent align="end" className="w-56">
                  <DropdownMenuItem
                    disabled={isQuotaReached}
                    aria-describedby={
                      isQuotaReached ? CONTEXT_QUOTA_NOTICE_ID : undefined
                    }
                    onSelect={() => setQuickCreateDialogOpen(true)}
                  >
                    <Zap className="h-4 w-4 mr-2 text-amber-500" />
                    <div>
                      <div className="font-medium">{t("quickCreate")}</div>
                      <div className="text-xs text-muted-foreground">
                        {t("quickCreateDesc")}
                      </div>
                    </div>
                  </DropdownMenuItem>
                  <DropdownMenuSeparator />
                  <DropdownMenuItem
                    disabled={isQuotaReached}
                    aria-describedby={
                      isQuotaReached ? CONTEXT_QUOTA_NOTICE_ID : undefined
                    }
                    onSelect={() => setCreateDialogOpen(true)}
                  >
                    <Settings2 className="h-4 w-4 mr-2 text-blue-500" />
                    <div>
                      <div className="font-medium">{t("advancedCreate")}</div>
                      <div className="text-xs text-muted-foreground">
                        {t("advancedCreateDesc")}
                      </div>
                    </div>
                  </DropdownMenuItem>
                </DropdownMenuContent>
              </DropdownMenu>
            )}
          </div>
        }
      />

      {/* Quota Warning (Issue #188) - Below header.

          #1488 Phase 4: the GATE was widened in #1487 from "free plan and one
          context" to "any plan at the cap the server sent", but the banner
          kept asserting the old rule verbatim — so a Pro workspace at 20/20
          was told "Free plan allows 1 context. Upgrade to Basic or Pro", which
          is false three ways and is the same misleading-explanation failure
          #1487 was filed for. State the plan and the cap actually in force.

          #1646 (Q1): the one treatment of the cap. It replaced both the
          hand-rolled yellow banner (which printed the raw plan key) and the
          quota dialog the create controls used to open; the notice names the
          workspace's tier by its label, and offers the Plan page only where
          the descriptor's narrowed canUpgrade does (#1643 / #1645). */}
      {!loading && !error && currentWorkspace && user && (
        <GettingStarted key={onboardingScope(user.id, currentWorkspace.id)}
          scope={onboardingScope(user.id, currentWorkspace.id)} contexts={contexts.filter(ctx => ctx.workspace_id === currentWorkspace.id)}
          owner={currentWorkspace.current_user_role === "owner"} admin={currentWorkspace.current_user_role === "admin"}
          onCreated={ctx => setContexts(list => list.some(item => item.id === ctx.id) ? list : [...list, ctx])}
          onCreateShared={shared.state === "allowed" && !isQuotaReached ? () => { setIsPrivate(false); setCreateDialogOpen(true); } : undefined} />
      )}
      <FeatureGateNotice
        gate={contextCapGate}
        id={CONTEXT_QUOTA_NOTICE_ID}
        className="mb-6"
      />

      {/* #1487: the missing-key notice used to live ONLY in the
          `contexts.length === 0` empty state, so a workspace that already had
          contexts saw a disabled button and no explanation whatsoever — which
          is exactly how this got reported as a plan/quota problem. Creation is
          no longer blocked on the key, but the guidance still has to be
          reachable, so surface it here for the non-empty case too. */}
      {hasOpenAIKey === false && contexts.length > 0 && (
        <Alert className="mb-6 bg-amber-50 dark:bg-amber-900/20 border-amber-200 dark:border-amber-800">
          <AlertTriangle className="h-4 w-4 text-amber-600 dark:text-amber-500" />
          <AlertTitle className="text-amber-900 dark:text-amber-100">
            {t("setupNeededOpenAI")}
          </AlertTitle>
          <AlertDescription className="text-amber-800 dark:text-amber-200">
            {t("openAIKeyRequired")}
            <div className="mt-3">
              <Button
                variant="outline"
                size="sm"
                className="border-amber-300 dark:border-amber-700 text-amber-900 dark:text-amber-100 hover:bg-amber-100 dark:hover:bg-amber-800"
                onClick={() => setApiKeyDialogOpen(true)}
              >
                {t("configureApiKey")} →
              </Button>
            </div>
          </AlertDescription>
        </Alert>
      )}

      {/* #2764: signals recorded outside the caller's own contexts (account-
          wide sleep runs, cross-context recalls, deleted or someone else's
          contexts) have no row to badge, so they get one card. */}
      {unattributedHealth && (
        <Card className="mb-6" data-testid="health-unattributed-card">
          <CardContent className="flex flex-wrap items-center justify-between gap-3 p-4">
            <div className="flex min-w-0 items-start gap-3">
              <Activity className="mt-0.5 h-4 w-4 flex-shrink-0 text-muted-foreground" />
              <div className="min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <span className="font-medium">{tHealth("unattributed.title")}</span>
                  <MemoryHealthStatusBadge status={unattributedHealth.overall_status} />
                </div>
                <p className="text-xs text-muted-foreground">
                  {tHealth("unattributed.description")}
                </p>
              </div>
            </div>
            <Button
              variant="outline"
              size="sm"
              onClick={() => setUnattributedHealthOpen(true)}
            >
              {tHealth("unattributed.action")}
            </Button>
          </CardContent>
        </Card>
      )}
      <Dialog open={unattributedHealthOpen} onOpenChange={setUnattributedHealthOpen}>
        <DialogContent className="max-w-4xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{tHealth("unattributed.title")}</DialogTitle>
            <DialogDescription>{tHealth("unattributed.description")}</DialogDescription>
          </DialogHeader>
          <MemoryHealthReport scope={UNATTRIBUTED_SCOPE} />
        </DialogContent>
      </Dialog>

      {/* Advanced Create Dialog */}
      <Dialog
        open={createDialogOpen}
        onOpenChange={handleCreateDialogOpenChange}
      >
        <DialogContent className="max-w-2xl max-h-[90vh] overflow-y-auto">
          <DialogHeader>
            <DialogTitle>{t("createDialogTitle")}</DialogTitle>
            <DialogDescription>{t("createDialogDesc")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("contextName")}
              </label>
              <Input
                placeholder={t("contextNamePlaceholder")}
                value={newContextName}
                onChange={(e) =>
                  setNewContextName(e.target.value.toLowerCase())
                }
                className="font-mono"
              />
              <p className={cn(typography.caption, colors.text.muted)}>
                {t("contextNameHelp")}
              </p>
            </div>
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("displayName")}{" "}
                <span className="text-gray-400">
                  {t("summaryUsageTemplateOptional")}
                </span>
              </label>
              <Input
                placeholder={t("displayNamePlaceholder")}
                value={newContextDisplayName}
                onChange={(e) => setNewContextDisplayName(e.target.value)}
                maxLength={200}
              />
              <p className={cn(typography.caption, colors.text.muted)}>
                {t("displayNameHelp")}
              </p>
            </div>
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("descriptionOptional")}
              </label>
              <Textarea
                placeholder={t("contextDescriptionPlaceholder")}
                value={newContextDescription}
                onChange={(e) => setNewContextDescription(e.target.value)}
                rows={3}
              />
            </div>

            {/* Summary & Usage Guide Template */}
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("summaryUsageTemplate")}{" "}
                <span className="text-gray-400">
                  {t("summaryUsageTemplateOptional")}
                </span>
              </label>
              <Select
                onValueChange={(templateId) => {
                  const template = getTemplate(templateId);
                  if (template) {
                    setNewContextSummary(template.summary);
                    setNewContextUsageGuide(template.usage_guide);
                  }
                }}
              >
                <SelectTrigger>
                  <SelectValue placeholder={t("templatePlaceholder")} />
                </SelectTrigger>
                <SelectContent>
                  {CONTEXT_TEMPLATES.map((t) => (
                    <SelectItem key={t.id} value={t.id}>
                      <div className="flex items-center gap-2">
                        <span className="text-xs px-2 py-0.5 rounded bg-slate-100 dark:bg-slate-800">
                          {t.category}
                        </span>
                        <div>
                          <span className="font-medium">{t.name}</span>
                          <span className="text-xs text-muted-foreground ml-2">
                            - {t.description}
                          </span>
                        </div>
                      </div>
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
              <p className={cn(typography.caption, colors.text.muted)}>
                {t("customizeManually")}
              </p>
            </div>

            {/* Summary: a short note on what the context is for (#1716) */}
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("summaryForAI")}{" "}
                <span className="text-gray-400">
                  {t("summaryUsageTemplateOptional")}
                </span>
              </label>
              <Textarea
                placeholder={t("summaryPlaceholder")}
                value={newContextSummary}
                onChange={(e) => setNewContextSummary(e.target.value)}
                // #1193: matches CONTEXT_SUMMARY_MAX_LENGTH (500→2000).
                maxLength={2000}
                rows={2}
              />
              <p className={cn(typography.caption, colors.text.muted)}>
                {t("summaryHelp")} {newContextSummary.length}/2000
              </p>
            </div>

            {/* Usage Guide: the owner's notes on the context (#1698) */}
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("usageGuideForAI")}{" "}
                <span className="text-gray-400">
                  {t("summaryUsageTemplateOptional")}
                </span>
              </label>
              <Textarea
                placeholder={t("usageGuidePlaceholder")}
                value={newContextUsageGuide}
                onChange={(e) => setNewContextUsageGuide(e.target.value)}
                maxLength={2000}
                rows={4}
              />
              <p className={cn(typography.caption, colors.text.muted)}>
                {t("usageGuideHelp")} {newContextUsageGuide.length}/2000
              </p>
            </div>

            {/* Embedding Model - Issue #49 */}
            {embeddingModels.filter((m) => m.available).length > 1 && (
              <div className="space-y-2">
                <label className={cn(typography.bodySmall, "font-medium")}>
                  {t("embeddingModel")}
                </label>
                <select
                  value={newEmbeddingModel}
                  onChange={(e) => setNewEmbeddingModel(e.target.value)}
                  className="w-full rounded-md border border-gray-300 dark:border-gray-600 bg-white dark:bg-gray-800 px-3 py-2 text-sm"
                >
                  <option value="">
                    {t("embeddingModelDefault", {
                      model: defaultEmbeddingModel,
                    })}
                  </option>
                  {embeddingModels
                    .filter((m) => m.available)
                    .map((m) => (
                      <option key={m.name} value={m.name}>
                        {m.name} ({m.dimensions}d, {m.provider})
                      </option>
                    ))}
                </select>
                <p className={cn(typography.caption, colors.text.muted)}>
                  {t("embeddingModelHelp", {
                    default:
                      "Immutable after creation. Determines vector dimensions and search quality.",
                  })}
                </p>
              </div>
            )}

            {/* What the context is for - #3326 */}
            <ContextUseChoice
              question={t("use.question")}
              value={contextUse}
              onChange={chooseContextUse}
              aboutYou={newAboutYou}
              onAboutYouChange={setNewAboutYou}
              mayCreatePrivate={
                currentWorkspace?.current_user_role === WorkspaceRole.Owner
              }
              shared={shared}
              withNone
              guideNote={guideNote}
              disabled={creating}
            />

            {/* Search purpose - #2983 */}
            <SearchPurposeSelect
              id="new_context_search_purpose"
              value={newSearchPurpose}
              purposes={PRESET_SEARCH_PURPOSES}
              onChange={setNewSearchPurpose}
              hint={t("searchPurposeHint")}
            />

            {/* Privacy Control - Issue #182 */}
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("privacy")}{" "}
                <span className="text-red-500">{t("required")}</span>
              </label>
              <ContextPrivacyChoice
                isPrivate={isPrivate}
                onChange={(next) => {
                  // Another visibility than the use sets: no longer that use.
                  if (
                    contextUse &&
                    CONTEXT_USE_PRESETS[contextUse].is_private !== next
                  ) {
                    chooseContextUse(null);
                  }
                  setIsPrivate(next);
                }}
                isAdmin={currentWorkspace?.current_user_role === "admin"}
                shared={shared}
                dialog="advanced"
              />
            </div>

            <CreateErrorNotice message={createError} refusal={createRefusal} />
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => handleCreateDialogOpenChange(false)}
            >
              {tCommon("cancel")}
            </Button>
            <Button onClick={handleCreateContext} disabled={creating}>
              {creating && <Loader2 className="h-4 w-4 mr-2 animate-spin" />}
              {creating ? t("creating") : t("create")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {error && (
        <Alert variant="destructive">
          <AlertCircle className="h-4 w-4" />
          <AlertTitle>Error</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}

      {/* Empty State - Unified Design */}
      {loading ? (
        <SpinnerLoading size="lg" message="Loading contexts..." />
      ) : contexts.length === 0 ? (
        <Alert
          className={cn(
            hasOpenAIKey === false
              ? "bg-amber-50 dark:bg-amber-900/20 border-amber-200 dark:border-amber-800"
              : "bg-blue-50 dark:bg-blue-900/20 border-blue-200 dark:border-blue-800",
          )}
        >
          {hasOpenAIKey === false ? (
            <AlertTriangle className="h-4 w-4 text-amber-600 dark:text-amber-500" />
          ) : (
            <Brain className="h-4 w-4 text-blue-600 dark:text-blue-500" />
          )}
          <AlertTitle
            className={cn(
              hasOpenAIKey === false
                ? "text-amber-900 dark:text-amber-100"
                : "text-blue-900 dark:text-blue-100",
            )}
          >
            {hasOpenAIKey === false
              ? t("setupNeededOpenAI")
              : t("noContextsYet")}
          </AlertTitle>
          <AlertDescription
            className={cn(
              hasOpenAIKey === false
                ? "text-amber-800 dark:text-amber-200"
                : "text-blue-800 dark:text-blue-200",
            )}
          >
            {hasOpenAIKey === false ? (
              <>
                {t("openAIKeyRequired")}
                {/* Wraps at 390px: three buttons in one row overflowed main (#3138). */}
                <div className="mt-3 flex flex-wrap gap-2">
                  <Button
                    variant="outline"
                    size="sm"
                    className="border-amber-300 dark:border-amber-700 text-amber-900 dark:text-amber-100 hover:bg-amber-100 dark:hover:bg-amber-800"
                    onClick={() => setApiKeyDialogOpen(true)}
                  >
                    {t("configureApiKey")} →
                  </Button>
                  {/* #1487: was hard-disabled on the missing key. Creation has
                      no server-side key precondition, so let it through — the
                      amber notice above already says what to configure.
                      It must still honour the SAME gates as the header control,
                      though: this branch sits outside `canManageContexts`, so
                      without them a viewer would get a create button the header
                      correctly hides, and a workspace at its cap would get one
                      the header correctly disables. */}
                  {canManageContexts && (
                    <>
                    <Button
                      variant="outline"
                      size="sm"
                      className="border-amber-300 dark:border-amber-700 text-amber-900 dark:text-amber-100 hover:bg-amber-100 dark:hover:bg-amber-800"
                      // At the cap: disabled, and described by the cap notice
                      // above — a disabled control with no reachable
                      // explanation is the bug, so it always has one (#1646).
                      disabled={isQuotaReached}
                      aria-describedby={
                        isQuotaReached ? CONTEXT_QUOTA_NOTICE_ID : undefined
                      }
                      onClick={() => setQuickCreateDialogOpen(true)}
                    >
                      <Plus className="h-4 w-4 mr-2" />
                      {t("create")}
                    </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={isQuotaReached}
                    aria-describedby={isQuotaReached ? CONTEXT_QUOTA_NOTICE_ID : undefined}
                    onClick={() => setCreateDialogOpen(true)}
                  >
                    {t("advancedCreate")}
                  </Button>
                    </>
                  )}
                </div>
              </>
            ) : !currentWorkspace?.current_user_role ? null : !hasWorkspaceRole(
                currentWorkspace.current_user_role,
                WorkspaceRole.Admin,
              ) ? (
              <>{t("createFirstContextNonAdmin")}</>
            ) : (
              <>
                {t("createFirstContext")}
                <div className="mt-3 flex flex-wrap gap-2">
                  <Button
                    size="sm"
                    // Same cap gate as the amber branch above and the header
                    // items. "No contexts visible" does not mean "no contexts
                    // exist": the cap counts the workspace's contexts, and a
                    // member can see zero of them while every slot is taken
                    // by other people's private ones. Without this the page
                    // renders the cap notice AND an enabled Create in the same
                    // view, and the create fails at the server.
                    disabled={isQuotaReached}
                    aria-describedby={
                      isQuotaReached ? CONTEXT_QUOTA_NOTICE_ID : undefined
                    }
                    onClick={() => setQuickCreateDialogOpen(true)}
                  >
                    <Plus className="h-4 w-4 mr-2" />
                    {t("create")}
                  </Button>
                  <Button
                    size="sm"
                    variant="ghost"
                    disabled={isQuotaReached}
                    aria-describedby={isQuotaReached ? CONTEXT_QUOTA_NOTICE_ID : undefined}
                    onClick={() => setCreateDialogOpen(true)}
                  >
                    {t("advancedCreate")}
                  </Button>
                </div>
              </>
            )}
          </AlertDescription>
        </Alert>
      ) : (
        <div className="overflow-x-auto border border-gray-200 dark:border-gray-700 rounded-lg">
          {/* #1755: owner filter — client-side; GET /contexts is unpaginated. */}
          <div
            role="group"
            aria-label={t("ownerFilter.label")}
            className="flex flex-wrap items-center gap-1 px-4 py-2 border-b border-gray-200 dark:border-gray-700"
          >
            {OWNER_FILTERS.map((kind) => (
              <Button
                key={kind}
                size="sm"
                variant={ownerFilter === kind ? "secondary" : "ghost"}
                aria-pressed={ownerFilter === kind}
                onClick={() => setOwnerFilter(kind)}
              >
                {t(`ownerFilter.${kind}`)}
              </Button>
            ))}
          </div>
          <table className="w-full text-sm">
            <thead>
              <tr className="border-b border-gray-200 dark:border-gray-700 bg-gray-50 dark:bg-gray-800/50">
                <th className="px-4 py-3 text-left font-medium text-gray-600 dark:text-gray-300">
                  {t("contextName")}
                </th>
                <th className="px-4 py-3 text-left font-medium text-gray-600 dark:text-gray-300">
                  {t("createdBy")}
                </th>
                <th className="px-4 py-3 text-right font-medium text-gray-600 dark:text-gray-300">
                  {t("memories")}
                </th>
                <th className="px-4 py-3 text-center font-medium text-gray-600 dark:text-gray-300">
                  {t("lastActivity")}
                </th>
                <th className="px-4 py-3 text-center font-medium text-gray-600 dark:text-gray-300">
                  {t("visibility")}
                </th>
                <th className="px-4 py-3 text-center font-medium text-gray-600 dark:text-gray-300">
                  {t("sleepModeBadgeHeader")}
                </th>
                <th className="px-4 py-3 text-center font-medium text-gray-600 dark:text-gray-300">
                  {tCommon("actions")}
                </th>
              </tr>
            </thead>
            <tbody>
              {visibleContexts.length === 0 && (
                <tr>
                  <td colSpan={7} className="p-4">
                    <EmptyState
                      compact
                      icon={FolderOpen}
                      title={t("ownerFilter.empty")}
                      description={t("ownerFilter.emptyDescription")}
                      actionLabel={t("ownerFilter.showAll")}
                      onAction={() => setOwnerFilter("all")}
                    />
                  </td>
                </tr>
              )}
              {visibleContexts.map((context) => {
                const isCurrent = context.id === currentContextId;
                const ownerKind = ownerKindOf(context);
                const healthStatus = healthByContext.get(context.id);
                return (
                  <tr
                    key={context.id}
                    aria-current={isCurrent ? "true" : undefined}
                    className={cn(
                      "border-b border-gray-100 dark:border-gray-800 hover:bg-gray-50 dark:hover:bg-gray-800/30",
                      isCurrent &&
                        "bg-brand-green-50 dark:bg-brand-green-900/10",
                    )}
                  >
                    {/* Name + inline badges */}
                    <td className="px-4 py-3">
                      <div className="flex items-center gap-2">
                        <Brain className="h-4 w-4 text-brand-green-600 flex-shrink-0" />
                        <div>
                          <div className="flex items-center gap-1.5">
                            <span className="font-medium text-gray-900 dark:text-gray-100">
                              {context.display_name || context.name}
                            </span>
                            {isCurrent && <CurrentContextBadge />}
                            {/* #3139: only problems earn a badge; OK is the norm. */}
                            {healthStatus && healthStatus !== "ok" && (
                              <Link
                                href={`/workspace/contexts/${context.id}?tab=health`}
                                prefetch={false}
                                data-testid={`health-badge-${context.id}`}
                                aria-label={tHealth("badgeLabel", {
                                  status: tHealth(`status.${healthStatus}`),
                                })}
                                title={tHealth("badgeLabel", {
                                  status: tHealth(`status.${healthStatus}`),
                                })}
                                className="leading-none"
                              >
                                <MemoryHealthStatusBadge
                                  status={healthStatus}
                                  className="px-1 py-0 text-[10px]"
                                />
                              </Link>
                            )}
                            {context.is_default && (
                              <Badge
                                variant="outline"
                                className="text-[10px] px-1 py-0 bg-amber-50 text-amber-700 border-amber-200 dark:bg-amber-900/30 dark:text-amber-300 dark:border-amber-700"
                              >
                                {t("default")}
                              </Badge>
                            )}
                            {context.is_locked && (
                              <span
                                title={t("locked")}
                                aria-label={t("locked")}
                              >
                                <ShieldCheck className="h-3 w-3 text-amber-500" />
                              </span>
                            )}
                          </div>
                          {context.description && (
                            <div
                              className="text-xs text-gray-500 dark:text-gray-400 truncate max-w-[300px]"
                              title={context.description}
                            >
                              {context.description}
                            </div>
                          )}
                        </div>
                      </div>
                    </td>

                    {/* #1755: Created by — "You", the creator's name, a
                        stand-in for a nameless creator, or a dash */}
                    <td className="px-4 py-3 text-sm text-gray-700 dark:text-gray-300">
                      <span
                        className={cn(
                          "truncate max-w-[160px] inline-block align-bottom",
                          ownerKind === "mine" && "font-medium",
                          ownerKind === "unknown" && "text-gray-400",
                        )}
                        title={
                          ownerKind === "shared"
                            ? (context.created_by_name ?? undefined)
                            : undefined
                        }
                      >
                        {contextOwnerLabel(ownerKind, context.created_by_name, {
                          you: t("ownerYou"),
                          unnamed: t("ownerUnnamed"),
                        })}
                      </span>
                    </td>

                    {/* Memories count */}
                    <td className="px-4 py-3 text-right">
                      <div className="flex items-center justify-end gap-1">
                        <Database className="h-3 w-3 text-gray-400" />
                        <span className="text-sm tabular-nums text-gray-700 dark:text-gray-300">
                          {context.memory_count.toLocaleString()}
                        </span>
                      </div>
                    </td>

                    {/* Last Activity */}
                    <td className="px-4 py-3 text-center text-xs text-gray-500 dark:text-gray-400">
                      {context.last_activity_at ? (
                        <span
                          title={formatDateTime(
                            context.last_activity_at,
                            user?.timezone,
                            locale,
                          )}
                        >
                          {formatRelativeTime(context.last_activity_at, locale)}
                        </span>
                      ) : (
                        "—"
                      )}
                    </td>

                    {/* Visibility. #2895: Shared and Public open the
                        context's Members tab; Private has no members. */}
                    <td className="px-4 py-3 text-center">
                      {context.is_private && !context.is_public ? (
                        <span className="inline-flex items-center gap-1 text-xs text-blue-600 dark:text-blue-400">
                          <Lock className="h-3 w-3" />
                          {t("privateOption")}
                        </span>
                      ) : (
                        <Link
                          href={`/workspace/contexts/${context.id}?tab=members`}
                          prefetch={false}
                          data-testid={`visibility-link-${context.id}`}
                          aria-label={t("visibilityMembersLink", {
                            visibility: t(
                              context.is_public ? "publicLabel" : "sharedOption",
                            ),
                            name: context.display_name || context.name,
                          })}
                          className={cn(
                            "inline-flex items-center gap-1 rounded text-xs underline-offset-2 hover:underline focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring",
                            context.is_public
                              ? "text-purple-600 dark:text-purple-400"
                              : "text-green-600 dark:text-green-400",
                          )}
                        >
                          {context.is_public ? (
                            <Globe className="h-3 w-3" />
                          ) : (
                            <Users className="h-3 w-3" />
                          )}
                          {context.is_public
                            ? t("publicLabel")
                            : t("sharedOption")}
                        </Link>
                      )}
                    </td>

                    <td className="px-4 py-3 text-center">
                      <SleepModeBadge mode={context.sleep_mode} />
                    </td>

                    {/* Actions */}
                    <td className="px-4 py-3">
                      <div className="flex items-center justify-center gap-1">
                        <Button
                          variant="ghost"
                          size="sm"
                          className="h-7 w-7 p-0"
                          onClick={() => handleViewStats(context)}
                          title={t("viewUsage")}
                        >
                          <BarChart className="h-3.5 w-3.5" />
                        </Button>
                        {/* Issue #398: kebab navigates to admin-only tabs;
                          hide entirely for member/viewer (overview reachable
                          via the BarChart button above). */}
                        {canManageContexts && (
                          <DropdownMenu>
                            <DropdownMenuTrigger asChild>
                              <Button
                                variant="ghost"
                                size="sm"
                                className="h-7 w-7 p-0"
                              >
                                <MoreVertical className="h-3.5 w-3.5" />
                              </Button>
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                              <DropdownMenuItem
                                onClick={() =>
                                  router.push(
                                    `/workspace/contexts/${context.id}?tab=memories`,
                                  )
                                }
                              >
                                <Settings2 className="h-4 w-4 mr-2" />
                                {tDetail("tabs.memories")}
                              </DropdownMenuItem>
                              <DropdownMenuItem
                                onClick={() =>
                                  router.push(
                                    `/workspace/contexts/${context.id}?tab=connections`,
                                  )
                                }
                              >
                                <Settings2 className="h-4 w-4 mr-2" />
                                {t("connections")}
                              </DropdownMenuItem>
                              <DropdownMenuItem
                                onClick={() =>
                                  router.push(
                                    `/workspace/contexts/${context.id}?tab=graph`,
                                  )
                                }
                              >
                                <Settings2 className="h-4 w-4 mr-2" />
                                {t("graph")}
                              </DropdownMenuItem>
                              {/* Issue #497: owner-only entry — placed
                                before Settings so the kebab order matches
                                the tab order (analyses → settings). */}
                              {canStartAnalysis && (
                                <DropdownMenuItem
                                  onClick={() =>
                                    router.push(
                                      `/workspace/contexts/${context.id}?tab=analyses`,
                                    )
                                  }
                                >
                                  <BarChart className="h-4 w-4 mr-2" />
                                  {tAnalyses("actions.newAnalysis")}
                                </DropdownMenuItem>
                              )}
                              <DropdownMenuItem
                                onClick={() =>
                                  router.push(
                                    `/workspace/contexts/${context.id}?tab=settings`,
                                  )
                                }
                              >
                                <Settings2 className="h-4 w-4 mr-2" />
                                {tCommon("settings")}
                              </DropdownMenuItem>
                            </DropdownMenuContent>
                          </DropdownMenu>
                        )}
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {/* Issue #169: Quick Create Dialog */}
      <Dialog
        open={quickCreateDialogOpen}
        onOpenChange={setQuickCreateDialogOpen}
      >
        <DialogContent className="sm:max-w-md">
          <DialogHeader>
            <DialogTitle className="flex items-center gap-2">
              <Zap className="h-5 w-5 text-amber-500" />
              {t("quickCreateContext")}
            </DialogTitle>
            <DialogDescription>{t("quickCreateContextDesc")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("contextName")}
              </label>
              <Input
                placeholder={t("contextNamePlaceholder")}
                value={quickCreateName}
                onChange={(e) =>
                  setQuickCreateName(e.target.value.toLowerCase())
                }
                className="font-mono"
                onKeyDown={(e) => {
                  if (e.key === "Enter" && !quickCreating) {
                    handleQuickCreate();
                  }
                }}
                autoFocus
              />
              <p className={cn(typography.caption, colors.text.muted)}>
                {t("contextNameHelp")}
              </p>
            </div>

            {/* Privacy Control - Quick Create - Issue #182 */}
            <div className="space-y-2">
              <label className={cn(typography.bodySmall, "font-medium")}>
                {t("privacy")}
              </label>
              <ContextPrivacyChoice
                isPrivate={isPrivate}
                onChange={setIsPrivate}
                isAdmin={currentWorkspace?.current_user_role === "admin"}
                shared={shared}
                dialog="quick"
              />
            </div>

            <CreateErrorNotice
              message={quickCreateError}
              refusal={quickCreateRefusal}
            />
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => {
                setQuickCreateDialogOpen(false);
                setQuickCreateName("");
                setQuickCreateError(null);
                setQuickCreateRefusal(null);
              }}
            >
              {tCommon("cancel")}
            </Button>
            <Button onClick={handleQuickCreate} disabled={quickCreating}>
              {quickCreating && (
                <Loader2 className="h-4 w-4 mr-2 animate-spin" />
              )}
              {quickCreating ? t("creating") : tCommon("create")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* OpenAI API Key Setup Dialog */}
      <Dialog open={apiKeyDialogOpen} onOpenChange={setApiKeyDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("configureOpenAIKey")}</DialogTitle>
            <DialogDescription>{t("openAIKeyDialogDesc")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            {/* Error Display */}
            {apiKeyError && (
              <div className="p-3 bg-red-50 dark:bg-red-900/20 border border-red-200 dark:border-red-800 rounded-lg">
                <p className="text-sm text-red-700 dark:text-red-300">
                  {apiKeyError}
                </p>
              </div>
            )}

            <div className="space-y-2">
              <Label htmlFor="api-key">{t("openAIApiKey")}</Label>
              <Input
                id="api-key"
                type="password"
                value={apiKeyValue}
                onChange={(e) => {
                  setApiKeyValue(e.target.value);
                  setApiKeyError(null); // Clear error on input change
                }}
                placeholder="sk-..."
                className="font-mono"
                autoComplete="off"
              />
              <p className="text-xs text-muted-foreground">
                {t("openAIKeyHelp")}{" "}
                <a
                  href="https://platform.openai.com/api-keys"
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-blue-600 hover:underline"
                >
                  {t("openAIPlatform")}
                </a>
              </p>
            </div>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => {
                setApiKeyDialogOpen(false);
                setApiKeyValue("");
                setApiKeyError(null);
              }}
              disabled={apiKeySaving}
            >
              {tCommon("cancel")}
            </Button>
            <Button
              onClick={handleSaveApiKey}
              disabled={apiKeySaving || !apiKeyValue.trim()}
            >
              {apiKeySaving ? (
                <>
                  <Loader2 className="h-4 w-4 mr-2 animate-spin" />
                  {t("savingApiKey")}
                </>
              ) : (
                t("saveApiKey")
              )}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </PageContainer>
  );
}
