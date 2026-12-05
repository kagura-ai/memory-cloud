/**
 * APIKeysTabPanel
 *
 * Self-contained panel for the API Keys tab in the consolidated credentials page.
 * Contains all state, handlers, dialogs, and rendering from the api-keys page
 * EXCEPT PageContainer, PageHeader, and FeatureGuide (owned by the parent).
 */

"use client";

import { Fragment, useEffect, useState, useCallback, useRef } from "react";
import { useTranslations, useLocale } from "next-intl";
import { Section } from "@/components/common/Section";
import { ActionButton } from "@/components/common/ActionButton";
import {
  InlineSpinner,
  TableLoadingState,
} from "@/components/common/LoadingState";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { FeatureGateNotice } from "@/components/common/FeatureGateNotice";
import { useErrorGate } from "@/hooks/useErrorGate";
import { ApiError } from "@/lib/api/base";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useAuth } from "@/contexts/AuthContext";
import {
  getMemberCredentials,
  hideAPIKey,
  regenerateAPIKey,
  deleteWorkspaceMemberAPIKey,
  deleteWorkspaceMemberAPIKeyById,
  createAPIKey,
  MemberCredentials,
} from "@/lib/api/member-credentials";
import { getContexts } from "@/lib/api/contexts";
import { updateAPIKeyDefaultContext } from "@/lib/api/api-keys";
import {
  DefaultContextControl,
  DefaultContextName,
} from "@/components/credentials/DefaultContextControl";
import {
  defaultContextLabel,
  useWorkspaceContextOptions,
} from "@/hooks/useWorkspaceContextOptions";
import type { Context } from "@/lib/types/context";
import {
  EyeOff,
  RefreshCw,
  Trash2,
  AlertTriangle,
  Plus,
  Key,
  ChevronDown,
} from "lucide-react";
import { EmptyState } from "@/components/ui/empty-state";
import { MaskedSecretField } from "@/components/common/MaskedSecretField";
import { McpConnectionCard, McpReferenceLinks, DEFAULT_MCP_SETTINGS, type McpConnectionSettings } from "@/components/credentials/McpConnectionCard";
import { SdkSetupGuide } from "@/components/credentials/SdkSetupGuide";
import { MCPConfigBlock } from "@/components/credentials/MCPConfigBlock";
import { mcpEndpoints, withFullProfile, withAdditionalTools } from "@/lib/mcp/url";
import { useAutoOpenOnFreshWindow } from "@/hooks/useAutoOpenOnFreshWindow";
import { formatDateTime, formatRelativeTime } from "@/lib/utils/datetime";
import { useToast } from "@/hooks/use-toast";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Alert, AlertDescription } from "@/components/ui/alert";
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from "@/components/ui/collapsible";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import type { MemberAPIKey } from "@/lib/api/member-credentials";

// Auto-refresh interval: 5 minutes (refresh before 10-minute visibility expiry)
const CREDENTIALS_REFRESH_INTERVAL_MS = 5 * 60 * 1000;

// Key-clarity Phase 1 (docs/design/2026-07-24-workspace-management-key-separation.md):
// a key's effective power is derived from its OWNER's live workspace role —
// admin/owner keys can also call workspace-management APIs. Phase 2 replaces
// this derivation with a per-key can_manage_workspace capability.
const SETUP_KEY_NAME = "admin-cli";

function canManageWorkspaceRole(role: string | undefined): boolean {
  return role === "owner" || role === "admin";
}

// Destructive-action guard (spec §1.3): a key used within this window is
// probably wired into a live MCP/SDK/worker client — warn before breaking it.
export const RECENT_USE_WARNING_WINDOW_MS = 24 * 60 * 60 * 1000;

export function isRecentlyUsed(lastUsedAt: string | null): boolean {
  if (!lastUsedAt) return false;
  // Future timestamps (server/client clock skew) also warn — fail-safe.
  return (
    Date.now() - new Date(lastUsedAt).getTime() < RECENT_USE_WARNING_WINDOW_MS
  );
}

// isRecentlyUsed deliberately treats future timestamps (clock skew) as
// recent, but formatDistanceToNow would render them as "in 1 minute" —
// "this key was used in 1 minute" is nonsense. Clamp to now for display.
// (Invalid dates never reach this: NaN fails the isRecentlyUsed compare.)
export function clampIsoToNow(iso: string): string {
  return new Date(iso).getTime() > Date.now() ? new Date().toISOString() : iso;
}

/**
 * Whether the inline default-context control is offered for a key (#2129).
 *
 * The API refuses a default on a revoked key (400) and on a public-bound,
 * agent-bound or connector key (422); the control is hidden for those.
 * A connector key is the one linked by `connector_id` (#1952, #2299) — the
 * `connector:` name is display only, so a renamed connector key stays one
 * and a legacy key that only looks like one is an ordinary key, as on the API.
 */
export function canSetDefaultContext(apiKey: MemberAPIKey): boolean {
  return (
    !apiKey.revoked_at &&
    !apiKey.bound_context_id &&
    !apiKey.agent_id &&
    !apiKey.connector_id
  );
}

export function APIKeysTabPanel() {
  const t = useTranslations("apiKeys");
  const tMcp = useTranslations("mcpConnection");
  const tCommon = useTranslations("common");
  const tDefault = useTranslations("defaultContext");
  const locale = useLocale();

  const { currentWorkspaceId, currentWorkspace } = useWorkspace();
  const { user } = useAuth();
  const { toast } = useToast();

  const userId = user?.id;

  const [connection, setConnection] = useState<{
    workspaceId: string | null;
    settings: McpConnectionSettings;
  } | null>(null);
  const connectionSettings = connection?.workspaceId === currentWorkspaceId
    ? connection.settings
    : DEFAULT_MCP_SETTINGS;
  const endpoints = mcpEndpoints(
    process.env.NEXT_PUBLIC_API_URL || "http://localhost:8080",
    currentWorkspaceId,
  );
  const selectedUrl = connectionSettings.pinToWorkspace && endpoints.pinnedUrl
    ? endpoints.pinnedUrl : endpoints.mcpUrl;
  const mcpUrl = connectionSettings.allTools
    ? withFullProfile(selectedUrl)
    : withAdditionalTools(selectedUrl, connectionSettings.additionalTools.join(","));

  const [credentials, setCredentials] = useState<MemberCredentials | null>(
    null,
  );
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  // Dialog states
  const [showCreateKeyDialog, setShowCreateKeyDialog] = useState(false);
  const [newKeyName, setNewKeyName] = useState("");
  const [createKeyError, setCreateKeyError] = useState<string | null>(null);
  // #2384: a gate refusal on create (the plan's public_contexts feature when
  // binding a key to a public context) renders as the gate notice with its
  // upgrade prompt, lifted by useErrorGate like every other create error.
  const [createRefusal, setCreateRefusal] = useState<ApiError | null>(null);
  const createGate = useErrorGate(createRefusal, "public_contexts");
  // #2188: the dialog stays open while the create runs; a second click
  // must not mint a second key.
  const [creatingKey, setCreatingKey] = useState(false);
  // Issue #626: public-context binding picker state. Both fields reset on
  // dialog open/close so the operator never carries a stale selection into
  // a fresh create flow.
  const [bindToPublicContext, setBindToPublicContext] = useState(false);
  const [boundContextId, setBoundContextId] = useState<string>("");
  const [publicContexts, setPublicContexts] = useState<Context[]>([]);
  const [loadingPublicContexts, setLoadingPublicContexts] = useState(false);
  // Issue #626: distinguish "fetch failed" from "fetched, list is empty".
  // Without this, a network/auth failure on getContexts() rendered the same
  // "no public contexts available" notice as a successful-but-empty fetch,
  // misleading the operator about the real cause.
  const [publicContextsError, setPublicContextsError] = useState<string | null>(
    null,
  );
  // #2129: the create dialog's optional MCP default context ("" = none).
  const [newKeyDefaultContextId, setNewKeyDefaultContextId] = useState("");
  const workspaceContexts = useWorkspaceContextOptions();
  const [showHideApiKeyDialog, setShowHideApiKeyDialog] = useState(false);
  const [showRegenerateApiKeyDialog, setShowRegenerateApiKeyDialog] =
    useState(false);
  const [showDeleteApiKeyDialog, setShowDeleteApiKeyDialog] = useState(false);
  const [selectedKeyId, setSelectedKeyId] = useState<string | null>(null);
  const [regenerating, setRegenerating] = useState(false);
  const [deleting, setDeleting] = useState(false);
  // Issue #626: dedicated confirmation flow for revoking a public-bound
  // key. Separate from the legacy showDeleteApiKeyDialog so the bound-key
  // path stays clearly distinguished (different copy, calls the per-id
  // delete endpoint rather than the singleton).
  const [showBoundRevokeDialog, setShowBoundRevokeDialog] = useState(false);
  const [boundRevokeKeyId, setBoundRevokeKeyId] = useState<string | null>(null);

  // Track if component is mounted to prevent state updates after unmount
  // (used by the load handlers; copy feedback owns its own mount tracking).
  const isMountedRef = useRef(true);

  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const loadCredentials = useCallback(async () => {
    if (!currentWorkspaceId || !userId) return;

    try {
      setLoading(true);
      setError(null);
      const data = await getMemberCredentials(currentWorkspaceId, userId);
      if (isMountedRef.current) {
        setCredentials(data);
      }
    } catch (err: unknown) {
      if (process.env.NODE_ENV === "development") {
        // eslint-disable-next-line no-console
        console.error("Failed to load credentials:", err);
      }
      if (isMountedRef.current) {
        setError(err instanceof Error ? err.message : String(err));
      }
    } finally {
      if (isMountedRef.current) {
        setLoading(false);
      }
    }
  }, [currentWorkspaceId, userId]);

  useEffect(() => {
    if (currentWorkspaceId && userId) {
      loadCredentials();
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentWorkspaceId, userId]);

  // Auto-refresh every 5 minutes
  useEffect(() => {
    if (!currentWorkspaceId || !userId) return;

    const interval = setInterval(() => {
      loadCredentials();
    }, CREDENTIALS_REFRESH_INTERVAL_MS);

    return () => clearInterval(interval);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [currentWorkspaceId, userId]);

  // Auto-open the MCP Setup Guide whenever a NEW visibility window starts
  // (e.g. just after key creation or regenerate). The hook respects
  // deliberate user closes — same-timestamp re-renders do NOT reopen.
  const [setupGuideOpen, setSetupGuideOpen] = useAutoOpenOnFreshWindow(
    credentials?.api_keys?.[0]?.visibility_expires_at ?? null,
  );

  const handleHideAPIKeyClick = (keyId: string) => {
    setSelectedKeyId(keyId);
    setShowHideApiKeyDialog(true);
  };

  const handleConfirmHideAPIKey = async () => {
    if (!currentWorkspaceId || !userId) return;

    try {
      await hideAPIKey(currentWorkspaceId, userId);
      await loadCredentials();
      setShowHideApiKeyDialog(false);
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : String(err),
        variant: "destructive",
      });
    }
  };

  const handleRegenerateAPIKeyClick = (keyId: string) => {
    setSelectedKeyId(keyId);
    setShowRegenerateApiKeyDialog(true);
  };

  const handleConfirmRegenerateAPIKey = async () => {
    if (!currentWorkspaceId || !userId || !selectedKeyId) return;

    try {
      setRegenerating(true);
      await regenerateAPIKey(currentWorkspaceId, userId, selectedKeyId);
      await loadCredentials();
      setShowRegenerateApiKeyDialog(false);
      toast({
        title: tCommon("success"),
        description: t("regenerateSuccess"),
      });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : String(err),
        variant: "destructive",
      });
    } finally {
      setRegenerating(false);
    }
  };

  const handleDeleteAPIKeyClick = (keyId: string) => {
    setSelectedKeyId(keyId);
    setShowDeleteApiKeyDialog(true);
  };

  const handleConfirmDeleteAPIKey = async () => {
    if (!currentWorkspaceId || !userId || !selectedKeyId) return;

    try {
      setDeleting(true);
      await deleteWorkspaceMemberAPIKey(
        currentWorkspaceId,
        userId,
        selectedKeyId,
      );
      await loadCredentials();
      setShowDeleteApiKeyDialog(false);
      toast({
        title: tCommon("success"),
        description: t("deleteSuccess"),
      });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : String(err),
        variant: "destructive",
      });
    } finally {
      setDeleting(false);
    }
  };

  // Issue #626: load is_public=true contexts for the binding picker when
  // the operator toggles the "bind to public context" option. Fetched on
  // demand rather than eagerly so the credentials page stays cheap when
  // the operator only wants regular keys.
  const loadPublicContexts = useCallback(async () => {
    if (publicContexts.length > 0 || loadingPublicContexts) return;
    // Auth-loading race guard: ``userId`` is undefined during initial
    // render. If the operator toggled the bind option before
    // ``useAuth()`` resolved, filtering by ``created_by === undefined``
    // would always match 0 contexts and cache an empty list, leaving
    // the picker stuck in the "no public contexts available" state.
    // Return early; the useEffect re-fire-on-toggle in the checkbox
    // handler will retry once ``userId`` is populated.
    if (!userId) return;
    setLoadingPublicContexts(true);
    setPublicContextsError(null);
    try {
      const resp = await getContexts();
      // Filter to public contexts the current user can actually bind:
      // backend enforces is_public=true AND created_by==user_id at the
      // route's ownership gate (strict — null-created_by is rejected
      // post-loop-7), so surfacing only those in the picker avoids a
      // "selectable in UI, 403 on submit" confusion.
      const publics = resp.contexts.filter(
        (c) => c.is_public && c.created_by === userId,
      );
      setPublicContexts(publics);
    } catch (err) {
      // Surface fetch failure distinctly from "fetched OK, list is empty".
      // The dialog renders publicContextsError before the empty-list
      // notice so the operator sees the real cause (network / auth
      // failure) instead of a misleading "set is_public=true first" hint.
      setPublicContextsError(
        err instanceof Error && err.message.trim()
          ? err.message
          : t("publicBindLoadError"),
      );
    } finally {
      setLoadingPublicContexts(false);
    }
  }, [publicContexts.length, loadingPublicContexts, userId, t]);

  const resetCreateDialog = () => {
    setShowCreateKeyDialog(false);
    setNewKeyName("");
    setCreateKeyError(null);
    setCreateRefusal(null);
    setBindToPublicContext(false);
    setBoundContextId("");
    setPublicContextsError(null);
    setNewKeyDefaultContextId("");
  };

  // #2129: set or clear one key's MCP default context. Failures are a
  // user-action error → toast; rethrown so the control keeps the choice.
  const handleSaveKeyDefaultContext = async (
    apiKey: MemberAPIKey,
    contextId: string | null,
  ) => {
    try {
      const updated = await updateAPIKeyDefaultContext(apiKey.id, contextId);
      setCredentials((prev) =>
        prev
          ? {
              ...prev,
              api_keys: prev.api_keys.map((k) =>
                k.id === apiKey.id
                  ? {
                      ...k,
                      default_context_id: updated.default_context_id,
                      default_context_name: updated.default_context_name,
                    }
                  : k,
              ),
            }
          : prev,
      );
      toast({
        title: tCommon("success"),
        description: contextId
          ? t("defaultContextSaved")
          : t("defaultContextCleared"),
      });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : String(err),
        variant: "destructive",
      });
      throw err;
    }
  };

  const handleCreateAPIKey = async () => {
    if (!currentWorkspaceId || !userId || creatingKey) return;

    setCreatingKey(true);
    try {
      setCreateKeyError(null);
      setCreateRefusal(null);

      if (!newKeyName.trim()) {
        setCreateKeyError(t("keyNameRequired"));
        return;
      }

      // Issue #626: when bind mode is on, the context selection is required
      // — submitting with no selection is a form-level validation failure.
      if (bindToPublicContext && !boundContextId) {
        setCreateKeyError(t("publicBindContextRequired"));
        return;
      }

      // #2188: the default context goes in the same call; an unreadable
      // one is a 404 and no key is created (reported in the dialog below).
      await createAPIKey(currentWorkspaceId, userId, {
        name: newKeyName,
        ...(bindToPublicContext && boundContextId
          ? { bound_context_id: boundContextId }
          : {}),
        ...(!bindToPublicContext && newKeyDefaultContextId
          ? { default_context_id: newKeyDefaultContextId }
          : {}),
      });

      await loadCredentials();
      resetCreateDialog();

      toast({
        title: tCommon("success"),
        description: t("createSuccess"),
      });
    } catch (err: unknown) {
      // #2384: a gate refusal renders as the gate notice. Not a role gate:
      // this endpoint answers AUTH-101 for context-ownership and binding
      // refusals too, whose own message says more than the generic role copy.
      if (err instanceof ApiError && err.gate && err.gate.state !== "role") {
        setCreateRefusal(err);
        return;
      }
      // Use err.message when available; fall back to the i18n'd error
      // string for non-Error rejections OR when err.message is empty.
      // The previous fallback `String(err) || "Failed to create API key"`
      // had a precedence bug: `String(err)` is always truthy ("undefined",
      // "[object Object]", etc.), so the hardcoded English fallback was
      // dead code AND it bypassed i18n.
      setCreateKeyError(
        err instanceof Error && err.message.trim()
          ? err.message
          : t("errorCreateKey"),
      );
    } finally {
      setCreatingKey(false);
    }
  };

  // Issue #626: per-id delete for bound keys. The legacy singleton DELETE
  // endpoint filters on workspace_id and so cannot see bound keys (which
  // have workspace_id IS NULL). Routes the delete through the new per-id
  // endpoint when the key has a binding. Invoked from the bound-revoke
  // AlertDialog confirm handler — destructive ops never fire on raw click.
  const handleConfirmDeleteBoundKey = async () => {
    if (!currentWorkspaceId || !userId || boundRevokeKeyId === null) return;
    const keyId = boundRevokeKeyId;
    try {
      setDeleting(true);
      await deleteWorkspaceMemberAPIKeyById(currentWorkspaceId, userId, keyId);
      await loadCredentials();
      setShowBoundRevokeDialog(false);
      setBoundRevokeKeyId(null);
      toast({
        title: tCommon("success"),
        description: t("deleteSuccess"),
      });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : String(err),
        variant: "destructive",
      });
    } finally {
      setDeleting(false);
    }
  };

  if (loading && !credentials) {
    return <TableLoadingState rows={3} />;
  }

  const apiKeys = credentials?.api_keys || [];
  const viewerCanManage = canManageWorkspaceRole(credentials?.target_user_role);
  const selectedKey = apiKeys.find((k) => k.id === selectedKeyId) ?? null;
  const boundRevokeKey = apiKeys.find((k) => k.id === boundRevokeKeyId) ?? null;

  // Amber informational notice (NOT an error — matches the publicBindWarning
  // pattern) rendered inside the destructive dialogs when the target key
  // authenticated within the warning window.
  const renderRecentUseWarning = (apiKey: MemberAPIKey | null) =>
    apiKey && isRecentlyUsed(apiKey.last_used_at) ? (
      <div className="rounded-md border border-amber-200 dark:border-amber-800 bg-amber-50 dark:bg-amber-900/20 p-2 text-xs text-amber-800 dark:text-amber-200 flex items-start gap-2">
        <AlertTriangle className="w-4 h-4 shrink-0" aria-hidden="true" />
        <span>
          {t("recentUseWarning", {
            time: formatRelativeTime(
              clampIsoToNow(apiKey.last_used_at!),
              locale,
            ),
          })}
        </span>
      </div>
    ) : null;

  // Issue #943: shared render helpers so the desktop table and the mobile card
  // fallback render identical name/status/actions/secret affordances from one
  // source (no behavior change vs the previous card-only layout).
  const renderNameCell = (apiKey: MemberAPIKey) => (
    <div className="flex items-center gap-2 flex-wrap">
      <span className="font-semibold text-gray-900 dark:text-gray-100">
        {apiKey.name}
      </span>
      {/* Issue #626: public-bound attribution badge — shown INSTEAD of the
          role badge: bound keys cannot authenticate on management surfaces
          at all, so a manage badge on them would be wrong. */}
      {apiKey.bound_context_id ? (
        <span
          className="text-xs bg-amber-100 dark:bg-amber-900/30 text-amber-800 dark:text-amber-200 px-2 py-0.5 rounded border border-amber-200 dark:border-amber-800"
          title={t("publicBindBadgeTitle")}
        >
          {t("publicBindBadge")}
        </span>
      ) : viewerCanManage ? (
        <span
          className="text-xs bg-purple-100 dark:bg-purple-900/30 text-purple-800 dark:text-purple-200 px-2 py-0.5 rounded border border-purple-200 dark:border-purple-800"
          title={t("roleBadgeManageTitle")}
        >
          {t("roleBadgeManage")}
        </span>
      ) : (
        <span
          className="text-xs bg-gray-100 dark:bg-gray-800 text-gray-600 dark:text-gray-300 px-2 py-0.5 rounded border border-gray-200 dark:border-gray-700"
          title={t("roleBadgeDataTitle")}
        >
          {t("roleBadgeData")}
        </span>
      )}
      {apiKey.name === SETUP_KEY_NAME && (
        <span
          className="text-xs text-gray-400 dark:text-gray-500"
          title={t("setupKeyHintTitle")}
        >
          {t("setupKeyHint")}
        </span>
      )}
      {apiKey.issued_by_other && (
        <span
          className="text-xs bg-sky-100 dark:bg-sky-900/30 text-sky-800 dark:text-sky-200 px-2 py-0.5 rounded border border-sky-200 dark:border-sky-800"
          title={t("issuedByOtherBadgeTitle")}
        >
          {t("issuedByOtherBadge")}
        </span>
      )}
    </div>
  );

  const renderStatusBadge = (apiKey: MemberAPIKey) =>
    apiKey.revoked_at ? (
      <span
        className="text-xs text-red-600 dark:text-red-400 bg-red-100 dark:bg-red-900/20 px-2 py-1 rounded"
        title={`${t("revoked")}: ${formatDateTime(apiKey.revoked_at, user?.timezone, locale)}`}
      >
        {t("revoked")}
      </span>
    ) : (
      <span className="text-xs text-green-700 dark:text-green-400 bg-green-100 dark:bg-green-900/20 px-2 py-1 rounded">
        {t("statusActive")}
      </span>
    );

  // Last used: relative time, or "—" when the key has never authenticated.
  const renderLastUsed = (apiKey: MemberAPIKey) =>
    apiKey.last_used_at ? (
      <span title={formatDateTime(apiKey.last_used_at, user?.timezone, locale)}>
        {formatRelativeTime(apiKey.last_used_at, locale)}
      </span>
    ) : (
      <span className="text-gray-400" aria-label={t("neverUsed")}>
        —
      </span>
    );

  // #2129: the key's MCP default context — the inline control where the API
  // accepts one, the name otherwise ("—" for none).
  const renderDefaultContext = (apiKey: MemberAPIKey) => {
    // One context, one name: the select's label when it is offered.
    const currentName = defaultContextLabel(
      workspaceContexts,
      apiKey.default_context_id,
      apiKey.default_context_name,
    );
    if (canSetDefaultContext(apiKey)) {
      return (
        <DefaultContextControl
          currentId={apiKey.default_context_id}
          currentName={currentName}
          options={workspaceContexts}
          onSave={(contextId) =>
            handleSaveKeyDefaultContext(apiKey, contextId)
          }
          ariaLabel={t("defaultContextFor", { name: apiKey.name })}
        />
      );
    }
    return (
      <DefaultContextName
        currentId={apiKey.default_context_id}
        currentName={currentName}
      />
    );
  };

  const renderActions = (apiKey: MemberAPIKey) => (
    <div className="flex gap-2">
      {/* Public-bound keys use their dedicated revoke. Connector keys rotate
          from their connector; the API refuses regeneration here (422). */}
      {!apiKey.revoked_at && !apiKey.bound_context_id && !apiKey.connector_id && (
        <ActionButton
          onClick={() => handleRegenerateAPIKeyClick(apiKey.id)}
          icon={<RefreshCw className="w-4 h-4" />}
        >
          {t("regenerate")}
        </ActionButton>
      )}
      {!apiKey.revoked_at && !apiKey.bound_context_id && (
        <ActionButton
          onClick={() => handleDeleteAPIKeyClick(apiKey.id)}
          variant="danger"
          icon={<Trash2 className="w-4 h-4" />}
        >
          {tCommon("delete")}
        </ActionButton>
      )}
      {apiKey.bound_context_id && !apiKey.revoked_at && (
        <Button
          type="button"
          variant="ghost"
          size="sm"
          onClick={() => {
            setBoundRevokeKeyId(apiKey.id);
            setShowBoundRevokeDialog(true);
          }}
          disabled={deleting}
          title={t("publicBindRevoke")}
          aria-label={t("publicBindRevoke")}
        >
          <Trash2 className="w-4 h-4 text-red-600" />
        </Button>
      )}
    </div>
  );

  // One-time plaintext reveal (create/regenerate). The only chance to copy the
  // secret, so it stays visually prominent — rendered inline in the mobile card
  // and as a full-width expanded row beneath its key in the desktop table.
  const renderPlaintextReveal = (apiKey: MemberAPIKey) => (
    <div className="bg-green-50 dark:bg-green-900/20 p-3 rounded border border-green-200 dark:border-green-800">
      <div className="flex items-center gap-2">
        <MaskedSecretField
          value={apiKey.plaintext_key!}
          displayMask={`${apiKey.key_prefix || "kag_"}•••••••••••`}
          copyToastTitle={t("keyCopied")}
          copyToastDescription={t("keyCopiedHint")}
          copyErrorToastTitle={tCommon("error")}
          copyErrorToastDescription={tCommon("copyFailedManualHint")}
          showLabel={t("showKey")}
          hideLabel={t("hideKey")}
          copyLabel={t("copyToClipboard")}
          className="flex-1"
          data-testid={`api-key-field-${apiKey.id}`}
        />
        {!apiKey.bound_context_id && (
          <Button
            type="button"
            variant="ghost"
            size="icon"
            onClick={() => handleHideAPIKeyClick(apiKey.id)}
            title={t("hideSecretNow")}
            aria-label={t("hideSecretNow")}
          >
            <EyeOff className="w-4 h-4" />
          </Button>
        )}
        {apiKey.visibility_expires_at &&
          (() => {
            const expiresAt = new Date(apiKey.visibility_expires_at);
            const daysUntil =
              (expiresAt.getTime() - Date.now()) / (1000 * 60 * 60 * 24);
            if (daysUntil <= 0) return null;
            return (
              <span className="text-xs text-yellow-600 dark:text-yellow-400 flex items-center gap-1 whitespace-nowrap">
                <AlertTriangle className="w-3 h-3" />
                {daysUntil <= 30
                  ? t("hideInTime", {
                      time: formatRelativeTime(
                        apiKey.visibility_expires_at,
                        locale,
                        false,
                      ),
                    })
                  : t("hideAt", {
                      date: formatDateTime(
                        apiKey.visibility_expires_at,
                        user?.timezone,
                        locale,
                      ),
                    })}
              </span>
            );
          })()}
      </div>
    </div>
  );

  return (
    <>
      <ErrorBanner error={error} />

      {/* API Keys Section */}
      <Section title={t("apiKeysTitle")} description={t("apiKeysDesc")}>
        <div className="space-y-4">
          {/* Key-bearing client snippets (Collapsible) — controlled state so
              the auto-open useEffect can react to fresh visibility windows
              after credentials load asynchronously. URL settings feed both the
              SDK examples and the client snippets below. */}
          <Collapsible
            className="border border-blue-200 dark:border-blue-800 rounded-lg"
            open={setupGuideOpen}
            onOpenChange={setSetupGuideOpen}
          >
            <CollapsibleTrigger
              className="group flex w-full items-center justify-between cursor-pointer px-4 py-3 bg-blue-50 dark:bg-blue-900/20 hover:bg-blue-100 dark:hover:bg-blue-900/30 rounded-lg font-medium text-blue-900 dark:text-blue-100 text-sm"
              aria-expanded={setupGuideOpen}
            >
              <span>📖 {t("mcpSetupGuide")}</span>
              <ChevronDown
                className="w-4 h-4 transition-transform duration-200 group-data-[state=open]:rotate-180"
                aria-hidden="true"
              />
            </CollapsibleTrigger>
            <CollapsibleContent className="space-y-4 p-4 bg-blue-50 dark:bg-blue-900/20">
              <McpConnectionCard
                variant="summary"
                title={tMcp("help.title")}
                description={tMcp("help.apiDescription")}
                settings={connectionSettings}
                onSettingsChange={(settings) => setConnection({ workspaceId: currentWorkspaceId, settings })}
              />
              <SdkSetupGuide kind="api" mcpUrl={mcpUrl} />
              <MCPConfigBlock
                apiKey={apiKeys[0] ?? null}
                mcpUrl={mcpUrl}
                mcpBaseUrl={mcpUrl}
                showToolSettings={false}
              />
              <McpReferenceLinks />
            </CollapsibleContent>
          </Collapsible>

          {/* A populated list keeps its create action above the rows. */}
          {apiKeys.length > 0 && <div>
            <ActionButton
              onClick={() => setShowCreateKeyDialog(true)}
              icon={<Plus className="w-4 h-4" />}
              variant="primary"
            >
              {t("createApiKey")}
            </ActionButton>
          </div>}

          {/* Key-clarity Phase 1: role-derived power, spelled out once per
              panel so the badge glossary is self-explanatory. */}
          {credentials && (
            <p className="text-xs text-gray-500 dark:text-gray-400">
              {viewerCanManage ? t("roleHelpManage") : t("roleHelpData")}
            </p>
          )}

          {/* API Keys Display. Issue #943: table on desktop, card fallback on
              narrow viewports (a table needs horizontal room). Both render from
              the shared helpers above so behavior stays identical. */}
          {apiKeys.length === 0 ? (
            <EmptyState
              icon={Key}
              title={t("noKeysTitle")}
              compact
              description={t("noKeysDesc")}
              actionLabel={t("createApiKey")}
              onAction={() => setShowCreateKeyDialog(true)}
            />
          ) : (
            <>
              {/* Desktop: table */}
              <div className="hidden md:block border border-gray-200 dark:border-gray-700 rounded-lg overflow-hidden">
                <Table>
                  <TableHeader>
                    <TableRow>
                      <TableHead>{t("colName")}</TableHead>
                      <TableHead>{t("colKey")}</TableHead>
                      <TableHead>{t("colStatus")}</TableHead>
                      <TableHead>{t("colDefaultContext")}</TableHead>
                      <TableHead>{t("colLastUsed")}</TableHead>
                      <TableHead>{t("colCreated")}</TableHead>
                      <TableHead className="text-right">
                        {t("colActions")}
                      </TableHead>
                    </TableRow>
                  </TableHeader>
                  <TableBody>
                    {apiKeys.map((apiKey) => (
                      <Fragment key={apiKey.id}>
                        <TableRow>
                          <TableCell>{renderNameCell(apiKey)}</TableCell>
                          <TableCell>
                            <code className="text-xs bg-gray-100 dark:bg-gray-900 px-1.5 py-0.5 rounded">
                              {apiKey.key_prefix}
                            </code>
                          </TableCell>
                          <TableCell>{renderStatusBadge(apiKey)}</TableCell>
                          <TableCell className="text-sm">
                            {renderDefaultContext(apiKey)}
                          </TableCell>
                          <TableCell className="text-xs text-gray-500 dark:text-gray-400 whitespace-nowrap">
                            {renderLastUsed(apiKey)}
                          </TableCell>
                          <TableCell className="text-xs text-gray-500 dark:text-gray-400 whitespace-nowrap">
                            {formatDateTime(
                              apiKey.created_at,
                              user?.timezone,
                              locale,
                            )}
                          </TableCell>
                          <TableCell>
                            <div className="flex justify-end">
                              {renderActions(apiKey)}
                            </div>
                          </TableCell>
                        </TableRow>
                        {/* One-time plaintext reveal: full-width expanded row so
                            the secret stays prominent (only chance to copy it). */}
                        {apiKey.is_visible && apiKey.plaintext_key && (
                          <TableRow className="even:bg-transparent hover:bg-transparent">
                            <TableCell colSpan={7} className="pt-0">
                              {renderPlaintextReveal(apiKey)}
                            </TableCell>
                          </TableRow>
                        )}
                      </Fragment>
                    ))}
                  </TableBody>
                </Table>
              </div>

              {/* Mobile: card fallback */}
              <div className="space-y-3 md:hidden">
                {apiKeys.map((apiKey) => (
                  <div
                    key={apiKey.id}
                    className="bg-white dark:bg-gray-800 border border-gray-200 dark:border-gray-700 rounded-lg p-4 space-y-3"
                  >
                    <div className="flex items-center justify-between gap-2">
                      {renderNameCell(apiKey)}
                      {renderStatusBadge(apiKey)}
                    </div>
                    {apiKey.is_visible && apiKey.plaintext_key ? (
                      renderPlaintextReveal(apiKey)
                    ) : (
                      <div className="text-xs text-gray-400">
                        {t("prefix")}:{" "}
                        <code className="bg-gray-100 dark:bg-gray-900 px-1 py-0.5 rounded">
                          {apiKey.key_prefix}
                        </code>
                      </div>
                    )}
                    <div className="text-xs space-y-1">
                      <p className="text-gray-500 dark:text-gray-400">
                        {t("colDefaultContext")}
                      </p>
                      {renderDefaultContext(apiKey)}
                    </div>
                    {renderActions(apiKey)}
                    <div className="text-xs text-gray-500 dark:text-gray-400 space-y-1">
                      <p>
                        {t("colLastUsed")}: {renderLastUsed(apiKey)}
                      </p>
                      <p>
                        {t("created")}:{" "}
                        {formatDateTime(
                          apiKey.created_at,
                          user?.timezone,
                          locale,
                        )}
                      </p>
                      {apiKey.revoked_at && (
                        <p className="text-red-600 dark:text-red-400">
                          {t("revoked")}:{" "}
                          {formatDateTime(
                            apiKey.revoked_at,
                            user?.timezone,
                            locale,
                          )}
                        </p>
                      )}
                    </div>
                  </div>
                ))}
              </div>
            </>
          )}
        </div>
      </Section>

      {/* Create API Key Dialog */}
      <AlertDialog
        open={showCreateKeyDialog}
        // #2188: closing by Escape / outside click clears the form and any
        // error too, so a reopened dialog starts fresh.
        onOpenChange={(open) =>
          open ? setShowCreateKeyDialog(true) : resetCreateDialog()
        }
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("createApiKeyTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("createApiKeyDesc")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <div className="space-y-4">
            <div>
              <label
                htmlFor="create-api-key-name"
                className="block text-sm font-medium mb-1"
              >
                {t("keyName")}
              </label>
              <Input
                id="create-api-key-name"
                type="text"
                value={newKeyName}
                onChange={(e) => setNewKeyName(e.target.value)}
                placeholder={t("keyNamePlaceholder")}
              />
            </div>

            {/* Issue #626: public-bound key creation. Toggle off by default
                so the existing self-service flow is unchanged for users who
                are just minting a regular workspace-scoped key. */}
            <div className="space-y-2">
              <label className="flex items-center gap-2 text-sm font-medium cursor-pointer">
                <input
                  type="checkbox"
                  checked={bindToPublicContext}
                  onChange={(e) => {
                    const checked = e.target.checked;
                    setBindToPublicContext(checked);
                    setBoundContextId("");
                    setCreateKeyError(null);
                    setCreateRefusal(null);
                    if (checked) {
                      void loadPublicContexts();
                    }
                  }}
                  className="h-4 w-4"
                />
                <span>{t("publicBindToggleLabel")}</span>
              </label>
              {bindToPublicContext && (
                <div className="space-y-2 pl-6">
                  {loadingPublicContexts ? (
                    <p className="text-xs text-muted-foreground flex items-center gap-2">
                      <InlineSpinner size="sm" />
                      {tCommon("loading")}
                    </p>
                  ) : publicContextsError ? (
                    // Fetch failure (network / auth / 5xx). Use the shared
                    // Alert primitive per .claude/rules/frontend.md
                    // "Errors raised inside a Dialog body → <Alert variant=
                    // 'destructive'>". Distinct from the empty-list amber
                    // notice below so the operator sees the real cause.
                    <Alert variant="destructive">
                      <AlertDescription className="text-xs">
                        {publicContextsError}
                      </AlertDescription>
                    </Alert>
                  ) : publicContexts.length === 0 ? (
                    // Informational gating notice (prerequisite hint), NOT an
                    // empty-list "create your first" state — keep the amber
                    // div per .claude/rules/frontend.md "Empty States" rule
                    // for prerequisite-not-met cases.
                    <div className="rounded-md border border-amber-200 dark:border-amber-800 bg-amber-50 dark:bg-amber-900/20 p-2 text-xs text-amber-800 dark:text-amber-200">
                      {t("publicBindNoContextsAvailable")}
                    </div>
                  ) : (
                    <>
                      <label
                        htmlFor="create-api-key-bound-context"
                        className="block text-xs font-medium"
                      >
                        {t("publicBindContextLabel")}
                      </label>
                      <select
                        id="create-api-key-bound-context"
                        className="w-full rounded-md border border-input bg-background px-3 py-2 text-sm"
                        value={boundContextId}
                        onChange={(e) => {
                          setBoundContextId(e.target.value);
                          setCreateRefusal(null);
                        }}
                      >
                        <option value="">
                          {t("publicBindContextPlaceholder")}
                        </option>
                        {publicContexts.map((c) => (
                          <option key={c.id} value={c.id}>
                            {(c.display_name || c.name) +
                              (c.resource_id ? ` (${c.resource_id})` : "")}
                          </option>
                        ))}
                      </select>
                      <div className="rounded-md border border-amber-200 dark:border-amber-800 bg-amber-50 dark:bg-amber-900/20 p-2 text-xs text-amber-800 dark:text-amber-200">
                        {t("publicBindWarning")}
                      </div>
                    </>
                  )}
                </div>
              )}
            </div>

            {/* #2129: optional MCP default context. Not offered for a
                public-bound key — the API refuses one there. */}
            {!bindToPublicContext && (
              <div className="space-y-1">
                <label
                  htmlFor="create-api-key-default-context"
                  className="block text-sm font-medium"
                >
                  {t("defaultContextLabel")}
                </label>
                <select
                  id="create-api-key-default-context"
                  className="w-full rounded-md border border-input bg-background px-3 py-2 text-sm"
                  value={newKeyDefaultContextId}
                  onChange={(e) => setNewKeyDefaultContextId(e.target.value)}
                >
                  <option value="">{tDefault("noDefault")}</option>
                  {workspaceContexts.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.label}
                    </option>
                  ))}
                </select>
                <p className="text-xs text-muted-foreground">
                  {t("defaultContextHelp")}
                </p>
              </div>
            )}

            {createGate && (
              <FeatureGateNotice gate={createGate} className="mb-0" />
            )}
            {createKeyError && (
              <p className="text-sm text-red-600 dark:text-red-400">
                {createKeyError}
              </p>
            )}
            <p className="text-xs text-yellow-700 dark:text-yellow-300">
              💡 {t("securityNote")}
            </p>
          </div>
          <AlertDialogFooter>
            <AlertDialogCancel onClick={resetCreateDialog}>
              {tCommon("cancel")}
            </AlertDialogCancel>
            {/* #2188: keep the dialog open — a validation or create error
                (e.g. 404 for an unreadable default) shows above; success
                closes it via resetCreateDialog. */}
            <AlertDialogAction
              disabled={creatingKey}
              onClick={(e) => {
                e.preventDefault();
                void handleCreateAPIKey();
              }}
            >
              {t("createKey")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Hide API Key Dialog */}
      <AlertDialog
        open={showHideApiKeyDialog}
        onOpenChange={setShowHideApiKeyDialog}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("hideApiKeyTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("hideApiKeyWarning")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <p className="text-sm text-muted-foreground">{t("hideApiKeyNote")}</p>
          <AlertDialogFooter>
            <AlertDialogCancel>{tCommon("cancel")}</AlertDialogCancel>
            <AlertDialogAction onClick={handleConfirmHideAPIKey}>
              {t("hideApiKey")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Regenerate API Key Dialog */}
      <AlertDialog
        open={showRegenerateApiKeyDialog}
        onOpenChange={setShowRegenerateApiKeyDialog}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("regenerateApiKeyTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("regenerateApiKeyDesc")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {renderRecentUseWarning(selectedKey)}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={regenerating}>
              {tCommon("cancel")}
            </AlertDialogCancel>
            <AlertDialogAction
              onClick={handleConfirmRegenerateAPIKey}
              disabled={regenerating}
            >
              {regenerating ? tCommon("saving") : t("regenerate")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Delete API Key Dialog */}
      <AlertDialog
        open={showDeleteApiKeyDialog}
        onOpenChange={setShowDeleteApiKeyDialog}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("deleteApiKeyTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("deleteApiKeyDesc")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {renderRecentUseWarning(selectedKey)}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>
              {tCommon("cancel")}
            </AlertDialogCancel>
            <AlertDialogAction
              onClick={handleConfirmDeleteAPIKey}
              disabled={deleting}
              className="bg-red-600 hover:bg-red-700"
            >
              {deleting ? tCommon("saving") : tCommon("delete")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Issue #626: revoke confirmation for public-bound keys. Separate
          from the legacy Delete dialog above so the copy can be specific
          (the public surface this key was attributing to will lose its
          per-key bucket) and the action routes through the per-id
          endpoint rather than the singleton. */}
      <AlertDialog
        open={showBoundRevokeDialog}
        onOpenChange={(open) => {
          setShowBoundRevokeDialog(open);
          if (!open) setBoundRevokeKeyId(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("publicBindRevoke")}</AlertDialogTitle>
            <AlertDialogDescription>
              {t("publicBindRevokeDesc")}
            </AlertDialogDescription>
          </AlertDialogHeader>
          {renderRecentUseWarning(boundRevokeKey)}
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deleting}>
              {tCommon("cancel")}
            </AlertDialogCancel>
            <AlertDialogAction
              onClick={handleConfirmDeleteBoundKey}
              disabled={deleting}
              className="bg-red-600 hover:bg-red-700"
            >
              {deleting ? tCommon("saving") : t("publicBindRevoke")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
