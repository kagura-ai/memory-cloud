/**
 * ConnectedAppsSection (#2129)
 *
 * The OAuth apps the signed-in user has authorized (Claude, ChatGPT, Gemini,
 * Cursor, custom clients…), from `GET /api/v1/me/oauth/grants`, each with its MCP
 * default context: a context-scoped tool called over that app's token
 * without `context_id` runs in it (`?context=` on the URL wins). Set with
 * `PUT …/default-context`, cleared with `DELETE`. Disconnect ends the user's
 * own grant of one app (`DELETE /api/v1/me/oauth/grants/{client_id}`, #3262):
 * the user's token rows for that app are deleted (with any pending
 * approval and its default context), so connecting it again is a new
 * authorization; other users keep theirs. The state of a grant (#3364) says
 * whether it is still authorized, not whether the app is connected now.
 *
 * Grants are per user, not per workspace, so the list does not change with
 * the workspace switcher; the contexts offered are the current workspace's
 * (a default elsewhere still shows, by name). An app that wrote memories for
 * the user links to them, one link per workspace (#3365).
 */

"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import Link from "next/link";
import { useLocale, useTranslations } from "next-intl";
import { Loader2, Plug, Unplug } from "lucide-react";
import { Section } from "@/components/common/Section";
import { ErrorBanner } from "@/components/common/ErrorBanner";
import { TableLoadingState } from "@/components/common/LoadingState";
import { EmptyState } from "@/components/ui/empty-state";
import {
  AlertDialog,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge, type BadgeProps } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useAuth } from "@/contexts/AuthContext";
import { useWorkspace } from "@/contexts/WorkspaceContext";
import { useToast } from "@/hooks/use-toast";
import {
  clearOAuthGrantDefaultContext,
  disconnectOAuthGrant,
  listOAuthGrants,
  setOAuthGrantDefaultContext,
} from "@/lib/api/oauth-grants";
import type { OAuthGrant, OAuthGrantState } from "@/lib/types/oauth-grant";
import { formatDateTime, formatRelativeTime } from "@/lib/utils/datetime";
import { DefaultContextControl } from "@/components/credentials/DefaultContextControl";
import {
  defaultContextLabel,
  useWorkspaceContextOptions,
} from "@/hooks/useWorkspaceContextOptions";

const STATE_BADGE = {
  active: "success",
  reconnect_required: "warning",
  settings_only: "neutral",
} as const satisfies Record<OAuthGrantState, BadgeProps["variant"]>;

export function ConnectedAppsSection() {
  const t = useTranslations("connectedApps");
  const tCommon = useTranslations("common");
  const locale = useLocale();
  const { user } = useAuth();
  const { workspaces } = useWorkspace();
  const { toast } = useToast();

  const [grants, setGrants] = useState<OAuthGrant[] | null>(null);
  // The load failure: the server's message, or "" for none usable (shown
  // as the translated fallback). Kept raw so loadGrants does not depend on
  // the translator and re-fetch on every render.
  const [error, setError] = useState<string | null>(null);
  const contexts = useWorkspaceContextOptions();
  // The grant awaiting the Disconnect confirmation, and whether it is in flight.
  const [disconnectTarget, setDisconnectTarget] = useState<OAuthGrant | null>(
    null,
  );
  const [disconnecting, setDisconnecting] = useState(false);

  const stateLabels: Record<OAuthGrantState, string> = {
    active: t("stateActive"),
    reconnect_required: t("stateReconnectRequired"),
    settings_only: t("stateSettingsOnly"),
  };
  const stateHints: Record<OAuthGrantState, string | null> = {
    active: null,
    reconnect_required: t("stateReconnectRequiredHint"),
    settings_only: t("stateSettingsOnlyHint"),
  };

  const isMountedRef = useRef(true);
  useEffect(() => {
    isMountedRef.current = true;
    return () => {
      isMountedRef.current = false;
    };
  }, []);

  const loadGrants = useCallback(async () => {
    try {
      setError(null);
      const data = await listOAuthGrants();
      if (isMountedRef.current) setGrants(data);
    } catch (err: unknown) {
      if (isMountedRef.current) {
        setError(err instanceof Error ? err.message.trim() : "");
        setGrants([]);
      }
    }
  }, []);

  useEffect(() => {
    void loadGrants();
  }, [loadGrants]);

  // User-action failures → toast; rethrown so the control keeps the choice.
  const saveDefault = async (grant: OAuthGrant, contextId: string | null) => {
    try {
      let updated: OAuthGrant;
      if (contextId) {
        updated = await setOAuthGrantDefaultContext(grant.client_id, contextId);
      } else {
        await clearOAuthGrantDefaultContext(grant.client_id);
        updated = {
          ...grant,
          default_context_id: null,
          default_context_name: null,
        };
      }
      setGrants((prev) =>
        (prev ?? []).map((g) =>
          g.client_id === grant.client_id ? updated : g,
        ),
      );
      toast({
        title: tCommon("success"),
        description: contextId ? t("saved") : t("cleared"),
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

  const confirmDisconnect = async () => {
    const grant = disconnectTarget;
    if (!grant) return;
    setDisconnecting(true);
    try {
      await disconnectOAuthGrant(grant.client_id);
      if (!isMountedRef.current) return;
      setGrants((prev) =>
        (prev ?? []).filter((g) => g.client_id !== grant.client_id),
      );
      setDisconnectTarget(null);
      toast({
        title: tCommon("success"),
        description: t("disconnected", { name: grant.client_name }),
      });
    } catch (err: unknown) {
      toast({
        title: tCommon("error"),
        description: err instanceof Error ? err.message : String(err),
        variant: "destructive",
      });
    } finally {
      if (isMountedRef.current) setDisconnecting(false);
    }
  };

  return (
    <Section title={t("title")} description={t("description")}>
      <ErrorBanner error={error === null ? null : error || t("loadError")} />
      {grants === null ? (
        <TableLoadingState rows={2} />
      ) : grants.length === 0 ? (
        error ? null : (
          <EmptyState
            icon={Plug}
            title={t("emptyTitle")}
            description={t("emptyDescription")}
          />
        )
      ) : (
        <ul
          className="divide-y divide-gray-200 dark:divide-gray-700 border border-gray-200 dark:border-gray-700 rounded-lg"
          aria-label={t("title")}
        >
          {grants.map((grant) => (
            <li
              key={grant.client_id}
              className="flex flex-col gap-3 p-4 md:flex-row md:items-center md:justify-between"
            >
              <div className="space-y-1 min-w-0">
                <div className="flex flex-wrap items-center gap-2">
                  <p className="font-semibold text-gray-900 dark:text-gray-100 break-words min-w-0">
                    {grant.client_name}
                  </p>
                  <Badge variant={STATE_BADGE[grant.state]}>
                    {stateLabels[grant.state]}
                  </Badge>
                </div>
                {stateHints[grant.state] && (
                  <p className="text-xs text-gray-600 dark:text-gray-300">
                    {stateHints[grant.state]}
                  </p>
                )}
                <div className="flex flex-wrap items-center gap-1 text-xs text-gray-500 dark:text-gray-400">
                  <span>{t("scopes")}:</span>
                  {grant.scopes.length > 0 ? (
                    grant.scopes.map((scope) => (
                      <code
                        key={scope}
                        className="bg-gray-100 dark:bg-gray-900 px-1.5 py-0.5 rounded"
                      >
                        {scope}
                      </code>
                    ))
                  ) : (
                    <span>—</span>
                  )}
                </div>
                <p className="text-xs text-gray-500 dark:text-gray-400">
                  {t("lastAuthorized")}:{" "}
                  {grant.last_issued_at ? (
                    <span
                      title={formatDateTime(
                        grant.last_issued_at,
                        user?.timezone,
                        locale,
                      )}
                    >
                      {formatRelativeTime(grant.last_issued_at, locale)}
                    </span>
                  ) : (
                    <span>—</span>
                  )}
                </p>
                {grant.sources.length > 0 && (
                  <div className="flex flex-wrap gap-x-3 gap-y-1 text-xs">
                    {grant.sources.map((source) => {
                      const workspace = workspaces.find(
                        (w) => w.id === source.workspace_id,
                      );
                      return (
                        <Link
                          key={source.source_ref}
                          href={`/workspace/integrations/credentials/memories?source_ref=${source.source_ref}`}
                          className="text-primary hover:underline"
                        >
                          {workspace
                            ? t("memoriesIn", { name: workspace.name })
                            : t("memoriesLink")}
                        </Link>
                      );
                    })}
                  </div>
                )}
              </div>
              <div className="space-y-1 md:text-right">
                <p className="text-xs text-gray-500 dark:text-gray-400">
                  {t("defaultContext")}
                </p>
                <DefaultContextControl
                  currentId={grant.default_context_id}
                  currentName={defaultContextLabel(
                    contexts,
                    grant.default_context_id,
                    grant.default_context_name,
                  )}
                  options={contexts}
                  onSave={(contextId) => saveDefault(grant, contextId)}
                  ariaLabel={t("defaultContextFor", {
                    name: grant.client_name,
                  })}
                />
                <Button
                  variant="outline"
                  size="sm"
                  onClick={() => setDisconnectTarget(grant)}
                  aria-label={t("disconnectFor", { name: grant.client_name })}
                >
                  <Unplug className="h-4 w-4 mr-1" aria-hidden="true" />
                  {t("disconnect")}
                </Button>
              </div>
            </li>
          ))}
        </ul>
      )}
      <AlertDialog
        open={disconnectTarget !== null}
        onOpenChange={(open) => {
          if (!open && !disconnecting) setDisconnectTarget(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>{t("disconnectTitle")}</AlertDialogTitle>
            <AlertDialogDescription>
              {disconnectTarget
                ? t("disconnectDescription", {
                    name: disconnectTarget.client_name,
                  })
                : ""}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={disconnecting}>
              {tCommon("cancel")}
            </AlertDialogCancel>
            {/* A regular Button keeps the dialog open while the request runs. */}
            <Button
              variant="destructive"
              onClick={() => void confirmDisconnect()}
              disabled={disconnecting}
            >
              {disconnecting && (
                <Loader2
                  className="h-4 w-4 mr-1 animate-spin"
                  aria-hidden="true"
                />
              )}
              {t("disconnectConfirm")}
            </Button>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </Section>
  );
}
