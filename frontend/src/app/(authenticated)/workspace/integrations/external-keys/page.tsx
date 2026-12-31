"use client";

/**
 * External API Keys Management Page
 *
 * Manage user-specific external API keys (OpenAI, Cohere, Anthropic, etc.)
 * Issue #45 - External Keys UI for per-user configuration
 * Issue #115 - Added OpenAI required alert
 * Issue #223 - i18n support
 * Issue #1613 - "Required" follows the API's is_protected, not the provider
 * Issue #2968 - BYOK off: a delete-only list of stored keys, or, with none
 *   stored, the page answers as a feature that is off
 * Issue #3393 - a reranker key is stored or enabled only after its provider's
 *   notice is confirmed; only the kinds of keys the deployment accepts are offered
 * Fix: Added permission check and redirect on workspace change
 */

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { useFormatter, useTranslations } from "next-intl";
import { WorkspacePageHeader as PageHeader } from "@/components/dashboard/WorkspacePageHeader";
import { PageContainer } from "@/components/common/PageContainer";
import { FeatureGuide } from "@/components/common/FeatureGuide";
import { LoadingState } from "@/components/common/LoadingState";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { EmptyState } from "@/components/ui/empty-state";
import {
  Card,
  CardContent,
  CardDescription,
  CardHeader,
  CardTitle,
} from "@/components/ui/card";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import {
  Key,
  Plus,
  Trash2,
  Edit,
  AlertCircle,
  CheckCircle,
  AlertTriangle,
  ChevronDown,
} from "lucide-react";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Switch } from "@/components/ui/switch";
import { RerankerKeyNotice } from "@/components/integrations/RerankerKeyNotice";
import {
  EXTERNAL_KEY_KINDS,
  RERANKER_NOTICE_VERSIONS,
  acceptsProvider,
  isRerankerKeyProvider,
  type ExternalKeyKind,
} from "@/lib/rerankerKeys";
import {
  getExternalKeyList,
  createExternalAPIKey,
  updateExternalAPIKey,
  deleteExternalAPIKey,
  toggleExternalAPIKey,
  type ExternalAPIKey,
} from "@/lib/api/external-keys";
import { ApiError } from "@/lib/api/base";
import { useToast } from "@/hooks/use-toast";
import { useMemoryContext } from "@/contexts/MemoryContextContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { checkOpenAIKeyStatus } from "@/lib/api/workspaces";
import { useSystemFeatures } from "@/hooks/useSystemFeatures";
import { recordWorkspaceObjectPresence } from "@/hooks/useWorkspaceObjectPresence";

export default function ExternalKeysPage() {
  const t = useTranslations("externalKeys");
  const tCommon = useTranslations("common");
  const tAccess = useTranslations("featureAccess");
  const format = useFormatter();
  const router = useRouter();

  // Provider definitions with auto-generated key names
  const PROVIDERS = [
    {
      value: "openai",
      label: t("providers.openai"),
      keyName: "OPENAI_API_KEY",
      icon: "🔑",
      description: t("providers.openaiDesc"),
    },
    {
      value: "anthropic",
      label: t("providers.anthropic"),
      keyName: "ANTHROPIC_API_KEY",
      icon: "🅰️",
      description: t("providers.anthropicDesc"),
    },
    {
      value: "gemini",
      label: t("providers.gemini"),
      keyName: "GOOGLE_API_KEY",
      icon: "🔷",
      description: t("providers.geminiDesc"),
    },
    {
      value: "self_hosted",
      label: t("providers.self_hosted"),
      keyName: "SELF_HOSTED_BASE_URL",
      icon: "🦙",
      description: t("providers.self_hostedDesc"),
    },
    {
      value: "ollama_cloud",
      label: t("providers.ollamaCloud"),
      keyName: "OLLAMA_API_KEY",
      icon: "☁️",
      description: t("providers.ollamaCloudDesc"),
    },
    {
      value: "voyage",
      label: t("providers.voyage"),
      keyName: "VOYAGE_API_KEY",
      icon: "🚀",
      description: t("providers.voyageDesc"),
    },
    {
      value: "cohere",
      label: t("providers.cohere"),
      keyName: "COHERE_API_KEY",
      icon: "🧬",
      description: t("providers.cohereDesc"),
    },
  ];

  const { contextId } = useMemoryContext(); // For context-scoped keys
  const { currentWorkspaceId, currentWorkspace } = useWorkspace(); // For workspace-scoped keys
  // Issue #1167: the backend ENABLE_BYOK flag gates PROVISIONING only. null
  // while loading → skeleton; false → the Add / Edit affordances go and the
  // provisioning-disabled notice renders, while list / toggle / delete stay
  // (their routes answer with BYOK off — the page is the owner's console for
  // keys stored earlier, #1613; the nav entry follows the same rule, #1616).
  const systemFeatures = useSystemFeatures();
  const byokEnabled = systemFeatures?.byok === true;
  // #3393: only the workspace owner may read, store or enable a key. Anyone
  // else is sent away below and sees no form meanwhile.
  const isOwner = currentWorkspace?.current_user_role === "owner";
  const [keys, setKeys] = useState<ExternalAPIKey[]>([]);
  // #3393: the kinds of keys the deployment accepts now; undefined before the
  // list answered and for an older backend (nothing is held back then).
  const [acceptedKinds, setAcceptedKinds] = useState<
    ExternalKeyKind[] | undefined
  >(undefined);
  const [loading, setLoading] = useState(true);
  // #2968: whether the last list request failed (the "feature is off" answer
  // needs a list that actually loaded empty).
  const [loadFailed, setLoadFailed] = useState(false);
  const [createDialogOpen, setCreateDialogOpen] = useState(false);
  const [editDialogOpen, setEditDialogOpen] = useState(false);
  const [deleteDialogOpen, setDeleteDialogOpen] = useState(false);
  const [deleteKeyName, setDeleteKeyName] = useState<string | null>(null);
  const [deleteLoading, setDeleteLoading] = useState(false);
  const [deleteError, setDeleteError] = useState<string | null>(null);
  const [selectedKey, setSelectedKey] = useState<ExternalAPIKey | null>(null);
  // #3393: the key whose enabling waits for the notice to be confirmed.
  const [keyToEnable, setKeyToEnable] = useState<ExternalAPIKey | null>(null);
  // Of the open create / edit / enable dialog (one at a time).
  const [noticeAcknowledged, setNoticeAcknowledged] = useState(false);
  const [dialogError, setDialogError] = useState<string | null>(null);
  const resetDialogState = () => {
    setNoticeAcknowledged(false);
    setDialogError(null);
  };
  const [formData, setFormData] = useState({
    key_name: "",
    provider: "",
    value: "",
  });
  const { toast } = useToast();

  // Filter providers - only show ones not already configured
  const availableProviders = PROVIDERS.filter(
    (p) =>
      !keys.some((k) => k.provider === p.value) &&
      (!byokEnabled || acceptsProvider(acceptedKinds, p.value)),
  );
  // #3393: BYOK is on for some kinds of keys only.
  const kindsLimited =
    byokEnabled &&
    acceptedKinds !== undefined &&
    acceptedKinds.length < EXTERNAL_KEY_KINDS.length;
  const embeddingKeysAccepted =
    acceptedKinds === undefined || acceptedKinds.includes("embedding");
  const kindLabels: Record<ExternalKeyKind, string> = {
    llm: t("keyKinds.llm"),
    embedding: t("keyKinds.embedding"),
    reranker: t("keyKinds.reranker"),
  };
  // #2968: with BYOK off a stored key can be disabled, not enabled again,
  // except a protected one (#1613: re-enabling it stays possible).
  const canEnable = (key: ExternalAPIKey) =>
    byokEnabled
      ? acceptsProvider(acceptedKinds, key.provider)
      : key.is_protected === true;

  /** #3393: what a request for a key of `provider` has to carry, if anything. */
  const noticeVersionFor = (provider: string): string | undefined =>
    isRerankerKeyProvider(provider)
      ? RERANKER_NOTICE_VERSIONS[provider]
      : undefined;
  const noticePending = (provider: string) =>
    isRerankerKeyProvider(provider) && !noticeAcknowledged;

  /** #3393: the page's own words for the two typed refusals, else null. */
  const typedRefusalText = (error: unknown): string | null => {
    if (!(error instanceof ApiError)) return null;
    if (error.error === "BYOK-001") return t("kindNotAccepted");
    if (error.error === "BYOK-002")
      return error.details?.reason === "outdated"
        ? t("noticeOutdated")
        : t("noticeMissing");
    return null;
  };

  /** Show why a dialog's request failed, inside the dialog. */
  const showDialogError = (error: unknown, fallback: string) => {
    const detail: unknown =
      error instanceof ApiError ? error.details?.detail : undefined;
    const detailText =
      typeof detail === "string"
        ? detail
        : ((detail as { message?: string } | null | undefined)?.message ??
          null);
    const typed = typedRefusalText(error);
    // What the server refused is confirmed again, not sent a second time.
    if (typed !== null) setNoticeAcknowledged(false);
    setDialogError(
      typed ||
        detailText ||
        (error instanceof Error && error.message) ||
        fallback,
    );
  };

  // Issue #169: Quick add handler for dropdown
  const handleQuickAdd = (provider: (typeof PROVIDERS)[0]) => {
    setFormData({
      key_name: provider.keyName,
      provider: provider.value,
      value: "",
    });
    resetDialogState();
    setCreateDialogOpen(true);
  };

  // Issue #115: does THIS workspace own an OpenAI key?
  const hasOpenAIKey = keys.some((k) => k.provider === "openai" && k.enabled);

  // #1495: whether embeddings actually work is a different question, and only
  // the server can answer it — the resolution chain ends at a platform
  // OPENAI_API_KEY that no client can see. Counting key rows told every
  // workspace served by that credential it was broken and had to buy a key.
  //
  // null = not yet known (or the probe failed). Stay quiet then: a false alarm
  // is the bug being fixed here, so silence is the safer default.
  const [canEmbed, setCanEmbed] = useState<boolean | null>(null);
  useEffect(() => {
    if (!currentWorkspaceId) return;
    // Issue #1167: the key-status route is behind `require_byok_enabled` and
    // 404s with BYOK off, so probing there is a guaranteed-failing request.
    // Sidebar and the contexts page already skip it; this surface was the odd
    // one out. Also covers `systemFeatures === null` (still loading), where the
    // answer is simply not known yet.
    if (!byokEnabled) return;
    let cancelled = false;
    checkOpenAIKeyStatus(currentWorkspaceId)
      .then((s) => {
        if (!cancelled) setCanEmbed(s.embedding_available ?? null);
      })
      .catch(() => {
        if (!cancelled) setCanEmbed(null);
      });
    return () => {
      cancelled = true;
    };
  }, [currentWorkspaceId, byokEnabled, keys]);

  const handleProviderChange = (provider: string) => {
    const selectedProvider = PROVIDERS.find((p) => p.value === provider);
    setFormData({
      ...formData,
      provider,
      key_name: selectedProvider?.keyName || "",
    });
    // #3393: a confirmation is for one provider.
    resetDialogState();
  };

  // Permission check: Redirect if not owner when workspace changes
  useEffect(() => {
    if (currentWorkspace && currentWorkspace.current_user_role !== "owner") {
      router.push("/workspace/dashboard");
    }
  }, [currentWorkspace, router]);

  useEffect(() => {
    // Re-fetch when context or workspace changes.
    // Issue #213: contextId can be null (user may not have context yet).
    // v0.42 review #32: fetch regardless of the byok flag — GET /external-keys
    // (list) stays reachable when BYOK provisioning is off, so an owner can
    // still see and delete/disable already-stored keys. Only create/update are
    // gated (see byokEnabled below). The page already redirects non-owners, so
    // the owner-only list call always succeeds here.
    if (currentWorkspaceId !== null && isOwner) {
      loadKeys();
    }
  }, [contextId, currentWorkspaceId, isOwner]);

  const loadKeys = async () => {
    try {
      setLoading(true);
      const response = await getExternalKeyList();
      const loaded = response.keys ?? [];
      setKeys(loaded);
      setAcceptedKinds(response.accepted_key_kinds);
      setLoadFailed(false);
      // #2968: tell the Integrations menus what the list holds now, so the
      // entry they show with BYOK off goes once the last key is deleted.
      if (currentWorkspaceId) {
        recordWorkspaceObjectPresence(
          "externalKeys",
          currentWorkspaceId,
          loaded.length > 0,
        );
      }
    } catch {
      // A page-level load failure: the ErrorBanner below, no toast.
      setLoadFailed(true);
    } finally {
      setLoading(false);
    }
  };

  const handleCreate = async () => {
    if (noticePending(formData.provider)) return;
    const version = noticeVersionFor(formData.provider);
    setDialogError(null);
    try {
      await createExternalAPIKey({
        ...formData,
        ...(version ? { acknowledged_notice_version: version } : {}),
      });
      toast({
        title: tCommon("success"),
        description: t("successCreate"),
      });
      setCreateDialogOpen(false);
      setFormData({ key_name: "", provider: "", value: "" });
      loadKeys();
    } catch (error: unknown) {
      showDialogError(error, t("errorCreateKey"));
    }
  };

  const handleUpdate = async () => {
    if (!selectedKey || noticePending(selectedKey.provider)) return;

    setDialogError(null);
    try {
      await updateExternalAPIKey(
        selectedKey.key_name,
        formData.value,
        noticeVersionFor(selectedKey.provider),
      );
      toast({
        title: tCommon("success"),
        description: t("successUpdate"),
      });
      setEditDialogOpen(false);
      setSelectedKey(null);
      setFormData({ key_name: "", provider: "", value: "" });
      loadKeys();
    } catch (error: unknown) {
      showDialogError(error, t("errorUpdateKey"));
    }
  };

  /** #3393: enable a reranker key, once its notice is confirmed. */
  const handleEnable = async () => {
    if (!keyToEnable || noticePending(keyToEnable.provider)) return;

    setDialogError(null);
    try {
      await toggleExternalAPIKey(
        keyToEnable.key_name,
        true,
        noticeVersionFor(keyToEnable.provider),
      );
      toast({
        title: tCommon("success"),
        description: t("successToggle", { action: t("enabled") }),
      });
      setKeyToEnable(null);
      loadKeys();
    } catch (error: unknown) {
      showDialogError(error, t("errorToggleKey"));
    }
  };

  const openDeleteDialog = (keyName: string) => {
    setDeleteKeyName(keyName);
    setDeleteError(null);
    setDeleteDialogOpen(true);
  };

  const handleDelete = async () => {
    if (!deleteKeyName) return;

    try {
      setDeleteLoading(true);
      setDeleteError(null);
      await deleteExternalAPIKey(deleteKeyName);
      toast({
        title: tCommon("success"),
        description: t("successDelete"),
      });
      setDeleteDialogOpen(false);
      setDeleteKeyName(null);
      loadKeys();
    } catch (error: unknown) {
      const apiErr = error instanceof ApiError ? error : null;
      const errorMessage =
        apiErr?.details?.detail ||
        (error instanceof Error ? error.message : t("errorDeleteKey"));
      setDeleteError(errorMessage);
    } finally {
      // Also after a success: the next delete must not start out busy.
      setDeleteLoading(false);
    }
  };

  const handleToggle = async (key: ExternalAPIKey) => {
    if (!key.enabled && !canEnable(key)) return;
    // #3393: recalls use the key once it is enabled, so the notice comes first.
    if (!key.enabled && isRerankerKeyProvider(key.provider)) {
      resetDialogState();
      setKeyToEnable(key);
      return;
    }
    try {
      await toggleExternalAPIKey(key.key_name, !key.enabled);
      const action = key.enabled ? t("disabled") : t("enabled");
      toast({
        title: tCommon("success"),
        description: t("successToggle", { action }),
      });
      loadKeys();
    } catch (error: unknown) {
      const apiErr = error instanceof ApiError ? error : null;
      const detail = apiErr?.details?.detail as
        { error?: string; message?: string } | string | undefined;
      if (
        typeof detail === "object" &&
        detail?.error === "reranker_provider_conflict"
      ) {
        toast({
          title: t("conflict"),
          description: detail.message,
          variant: "destructive",
        });
      } else if (
        typeof detail === "object" &&
        detail?.error === "cannot_disable_embeddings"
      ) {
        toast({
          title: t("cannotDisable"),
          description: detail.message,
          variant: "destructive",
        });
      } else {
        toast({
          title: tCommon("error"),
          description: typedRefusalText(error) ?? t("errorToggleKey"),
          variant: "destructive",
        });
      }
    }
  };

  const openEditDialog = (key: ExternalAPIKey) => {
    setSelectedKey(key);
    setFormData({ key_name: key.key_name, provider: key.provider, value: "" });
    resetDialogState();
    setEditDialogOpen(true);
  };

  // Issue #1167: wait for the feature flags before deciding whether to show the
  // create affordances (byokEnabled). v0.42 review #32: when BYOK provisioning
  // is OFF we do NOT block the whole page — an owner keeps a management console
  // (list + disable + delete) for already-stored keys, only the create/update
  // affordances are hidden (see byokEnabled gates in the render below).
  // #3393: the same while the workspace loads, and for anyone but its owner
  // (the redirect above is on its way): no form and no key.
  if (systemFeatures === null || !isOwner) {
    return (
      <PageContainer className="space-y-4">
        <PageHeader title={t("title")} description={t("description")} />
        <LoadingState lines={3} />
      </PageContainer>
    );
  }

  if (loading && keys.length === 0) {
    return (
      <PageContainer className="space-y-4">
        <PageHeader title={t("title")} description={t("description")} />
        <LoadingState lines={3} />
      </PageContainer>
    );
  }

  // #2968: BYOK off and nothing stored — nothing to manage and nothing can be
  // added, so the page answers as a feature that is off (the wording the route
  // boundary uses for this page) and offers no control at all.
  if (!byokEnabled && !loading && !loadFailed && keys.length === 0) {
    return (
      <PageContainer className="space-y-4">
        <PageHeader title={t("title")} />
        <EmptyState
          icon={Key}
          title={tAccess("currentlyUnavailable")}
          description={tAccess("about.externalKeys")}
        />
      </PageContainer>
    );
  }

  const addKeyControl = byokEnabled ? (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button size="lg">
          <Plus className="mr-2 h-5 w-5" />
          {t("addApiKey")}
          <ChevronDown className="ml-2 h-4 w-4" />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-64">
        {availableProviders.length === 0 ? (
          <div className="px-2 py-3 text-sm text-muted-foreground text-center">
            {t("allProvidersConfigured")}
          </div>
        ) : (
          availableProviders.map((provider) => (
            <DropdownMenuItem
              key={provider.value}
              onClick={() => handleQuickAdd(provider)}
            >
              <span className="mr-3 text-lg">{provider.icon}</span>
              <div>
                <div className="font-medium">{provider.label}</div>
                <div className="text-xs text-muted-foreground">
                  {provider.description}
                </div>
              </div>
            </DropdownMenuItem>
          ))
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  ) : null;

  return (
    <PageContainer className="space-y-4">
      <PageHeader
        title={t("title")}
        description={t("description")}
      />

      {byokEnabled && keys.length > 0 && (
        <div className="mb-4 flex justify-end">{addKeyControl}</div>
      )}

      <ErrorBanner error={loadFailed ? t("errorLoadKeys") : null} />

      {!byokEnabled && (
        <Alert>
          <AlertDescription>{t("provisioningDisabled")}</AlertDescription>
        </Alert>
      )}

      {kindsLimited && (
        <Alert>
          <AlertDescription>
            {t("limitedKinds", {
              kinds: format.list(acceptedKinds.map((kind) => kindLabels[kind])),
            })}
          </AlertDescription>
        </Alert>
      )}

      <div className="space-y-3">
        {/* The guide describes every kind of key (#3393). */}
        {!kindsLimited && (
          <FeatureGuide
            storageKey="external-keys"
            title={t("featureGuide.title")}
          >
            <p>{t("featureGuide.overview")}</p>
            <p>{t("featureGuide.useCases")}</p>
            <p className="font-medium">{t("featureGuide.howItWorks")}</p>
          </FeatureGuide>
        )}

        {/* #1495: fires on "embedding is unavailable", NOT on "you have no key
            of your own" — with a platform credential configured those differ.
            #3393: none of the three speaks of a key that cannot be added. */}
        {!loading && embeddingKeysAccepted && canEmbed === false && (
          <Alert
            variant="destructive"
            className="border-red-300 bg-red-50 dark:bg-red-950/50"
          >
            <AlertTriangle className="h-5 w-5" />
            <AlertDescription className="ml-2">
              <strong className="font-semibold">{t("openAIRequired")}</strong>
              <p className="mt-1 text-sm">{t("openAIRequiredDesc")}</p>
            </AlertDescription>
          </Alert>
        )}

        {/* Embedding works because this workspace supplied its own key. */}
        {!loading && embeddingKeysAccepted && canEmbed === true && hasOpenAIKey && (
          <Alert className="border-green-300 bg-green-50 dark:bg-green-950/50">
            <CheckCircle className="h-5 w-5 text-green-600" />
            <AlertDescription className="ml-2 text-green-800 dark:text-green-200">
              <strong className="font-semibold">{t("openAIConfigured")}</strong> -{" "}
              {t("openAIConfiguredDesc")}
            </AlertDescription>
          </Alert>
        )}

        {/* #1495: embedding works, but on the platform credential rather than a
            key of this workspace's own. Saying so is the whole point — otherwise
            an empty key list reads as a broken workspace. */}
        {!loading && embeddingKeysAccepted && canEmbed === true && !hasOpenAIKey && (
          <Alert>
            <CheckCircle className="h-5 w-5" />
            <AlertDescription className="ml-2">
              <strong className="font-semibold">{t("embeddingManaged")}</strong> -{" "}
              {t("embeddingManagedDesc")}
            </AlertDescription>
          </Alert>
        )}

        <Alert>
          <AlertCircle className="h-4 w-4" />
          <AlertDescription>{t("securityNotice")}</AlertDescription>
        </Alert>

      </div>

      <Card>
        <CardHeader>
          <CardTitle className="flex items-center gap-2">
            <Key className="h-5 w-5" />
            {t("yourApiKeys")}
          </CardTitle>
          <CardDescription>
            {keys.length === 1
              ? t("keysConfigured", { count: keys.length })
              : t("keysConfiguredPlural", { count: keys.length })}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {loading ? (
            <p className="text-center py-8 text-gray-500">{t("loading")}</p>
          ) : keys.length === 0 ? (
            <div className="text-center py-12">
              <Key className="h-12 w-12 text-gray-400 mx-auto mb-4" />
              <p className="text-gray-600 mb-4">{t("noKeysYet")}</p>
              {addKeyControl}
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead>{t("provider")}</TableHead>
                  <TableHead>{t("keyName")}</TableHead>
                  <TableHead>{t("value")}</TableHead>
                  <TableHead>{t("updated")}</TableHead>
                  <TableHead className="text-right">{t("actions")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {keys.map((key) => (
                  <TableRow
                    key={key.key_name}
                    className={!key.enabled ? "opacity-50" : ""}
                  >
                    <TableCell className="font-medium">
                      {key.provider}
                      {key.enabled &&
                        isRerankerKeyProvider(key.provider) &&
                        (!kindsLimited ||
                          acceptsProvider(acceptedKinds, key.provider)) && (
                          <span className="ml-2 text-xs text-orange-600">
                            {t("activeReranker")}
                          </span>
                        )}
                    </TableCell>
                    <TableCell className="font-mono text-sm">
                      {key.key_name}
                    </TableCell>
                    <TableCell className="font-mono text-xs text-gray-500">
                      {key.masked_value}
                    </TableCell>
                    <TableCell className="text-sm text-gray-500">
                      {new Date(key.updated_at).toLocaleDateString()}
                    </TableCell>
                    <TableCell className="text-right">
                      <div className="flex justify-end gap-2">
                        {/* #1613: the server decides what is protected (an
                            OpenAI key is only while OpenAI embeddings are in
                            use). Re-enabling a protected key stays possible. */}
                        {/* #2968: with BYOK off an enabled key can still be
                            disabled; a disabled one is not offered for enabling,
                            except a protected one (#1613). */}
                        <Switch
                          checked={key.enabled}
                          onCheckedChange={() => handleToggle(key)}
                          disabled={
                            (key.is_protected === true && key.enabled) ||
                            (!key.enabled && !canEnable(key))
                          }
                          title={
                            key.is_protected === true
                              ? t("protectedHint")
                              : t("toggleEnabled")
                          }
                        />
                        {/* Edit performs an update (PUT), gated with provisioning
                            (#32). Toggle + delete stay available when BYOK off.
                            #3393: and only for a kind the deployment accepts. */}
                        {byokEnabled &&
                          acceptsProvider(acceptedKinds, key.provider) && (
                          <Button
                            variant="ghost"
                            size="sm"
                            aria-label={t("updateApiKey")}
                            onClick={() => openEditDialog(key)}
                          >
                            <Edit className="h-4 w-4" />
                          </Button>
                        )}
                        {key.is_protected === true ? (
                          <div
                            className="text-xs text-muted-foreground px-2"
                            title={t("protectedHint")}
                          >
                            {t("required")}
                          </div>
                        ) : (
                          <Button
                            variant="ghost"
                            size="sm"
                            aria-label={t("deleteApiKey")}
                            onClick={() => openDeleteDialog(key.key_name)}
                          >
                            <Trash2 className="h-4 w-4 text-red-600" />
                          </Button>
                        )}
                      </div>
                    </TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>

      {/* Create Dialog */}
      <Dialog open={createDialogOpen} onOpenChange={setCreateDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("addExternalKey")}</DialogTitle>
            <DialogDescription>{t("addNewKey")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <Label htmlFor="provider">{t("provider")}</Label>
              <Select
                value={formData.provider}
                onValueChange={handleProviderChange}
              >
                <SelectTrigger>
                  <SelectValue placeholder={t("selectProvider")} />
                </SelectTrigger>
                <SelectContent>
                  {availableProviders.length === 0 ? (
                    <div className="px-2 py-1.5 text-sm text-gray-500">
                      {t("allProvidersConfigured")}
                    </div>
                  ) : (
                    availableProviders.map((provider) => (
                      <SelectItem key={provider.value} value={provider.value}>
                        {provider.label}
                      </SelectItem>
                    ))
                  )}
                </SelectContent>
              </Select>
            </div>
            <div>
              <Label htmlFor="key_name">{t("keyNameAutoGenerated")}</Label>
              <Input
                id="key_name"
                value={formData.key_name}
                readOnly
                className="bg-gray-50 dark:bg-slate-800 dark:text-slate-200"
              />
            </div>
            <div>
              <Label htmlFor="value">{t("apiKeyValue")}</Label>
              <Input
                id="value"
                type="password"
                placeholder="sk-..."
                value={formData.value}
                onChange={(e) =>
                  setFormData({ ...formData, value: e.target.value })
                }
              />
            </div>
            {isRerankerKeyProvider(formData.provider) && (
              <RerankerKeyNotice
                provider={formData.provider}
                acknowledged={noticeAcknowledged}
                onAcknowledgedChange={setNoticeAcknowledged}
              />
            )}
            {dialogError && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertDescription>{dialogError}</AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setCreateDialogOpen(false)}
            >
              {tCommon("cancel")}
            </Button>
            <Button
              onClick={handleCreate}
              disabled={noticePending(formData.provider)}
            >
              {tCommon("create")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Edit Dialog */}
      <Dialog open={editDialogOpen} onOpenChange={setEditDialogOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("updateApiKey")}</DialogTitle>
            <DialogDescription>
              {t("updateKeyValue", { keyName: selectedKey?.key_name || "" })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div>
              <Label htmlFor="edit_value">{t("newApiKeyValue")}</Label>
              <Input
                id="edit_value"
                type="password"
                placeholder={t("enterNewValue")}
                value={formData.value}
                onChange={(e) =>
                  setFormData({ ...formData, value: e.target.value })
                }
              />
            </div>
            {isRerankerKeyProvider(formData.provider) && (
              <RerankerKeyNotice
                provider={formData.provider}
                acknowledged={noticeAcknowledged}
                onAcknowledgedChange={setNoticeAcknowledged}
              />
            )}
            {dialogError && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertDescription>{dialogError}</AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setEditDialogOpen(false)}>
              {tCommon("cancel")}
            </Button>
            <Button
              onClick={handleUpdate}
              disabled={noticePending(formData.provider)}
            >
              {tCommon("update")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Enable Dialog (#3393): reranker keys only */}
      <Dialog
        open={keyToEnable !== null}
        onOpenChange={(open) => {
          if (!open) setKeyToEnable(null);
        }}
      >
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{t("enableApiKey")}</DialogTitle>
            <DialogDescription>
              {t("enableApiKeyDesc", { keyName: keyToEnable?.key_name || "" })}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            {isRerankerKeyProvider(keyToEnable?.provider) && (
              <RerankerKeyNotice
                provider={keyToEnable.provider}
                acknowledged={noticeAcknowledged}
                onAcknowledgedChange={setNoticeAcknowledged}
              />
            )}
            {dialogError && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertDescription>{dialogError}</AlertDescription>
              </Alert>
            )}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setKeyToEnable(null)}>
              {tCommon("cancel")}
            </Button>
            <Button
              onClick={handleEnable}
              disabled={noticePending(keyToEnable?.provider ?? "")}
            >
              {t("enableKey")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      {/* Delete Dialog */}
      <Dialog
        open={deleteDialogOpen}
        onOpenChange={(open) => {
          if (!deleteLoading) {
            setDeleteDialogOpen(open);
            if (!open) {
              setDeleteKeyName(null);
              setDeleteError(null);
            }
          }
        }}
      >
        <DialogContent className="sm:max-w-[500px]">
          <DialogHeader>
            <DialogTitle>{t("deleteApiKey")}</DialogTitle>
            <DialogDescription>{t("deleteKeyPermanent")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4 py-4">
            <Alert variant="destructive">
              <AlertCircle className="h-4 w-4" />
              <AlertDescription>{t("deleteWarning")}</AlertDescription>
            </Alert>
            {deleteError && (
              <Alert variant="destructive">
                <AlertCircle className="h-4 w-4" />
                <AlertDescription>{deleteError}</AlertDescription>
              </Alert>
            )}
            <p className="text-sm">
              {t("deleteConfirm", { keyName: deleteKeyName || "" })}
            </p>
          </div>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => setDeleteDialogOpen(false)}
              disabled={deleteLoading}
            >
              {tCommon("cancel")}
            </Button>
            <Button
              variant="destructive"
              onClick={handleDelete}
              disabled={deleteLoading}
            >
              {deleteLoading ? t("deleting") : tCommon("delete")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </PageContainer>
  );
}
