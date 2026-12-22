"use client";

/**
 * Short per-client connection steps (#3247): one tab each for Claude, ChatGPT
 * and Muse, about three steps, and a link to the client's section of the
 * connection guide. Shown after onboarding creates the first context
 * (ChatStep) and on the Integrations connection card, so the two never drift.
 *
 * #3256: where the deployment's connector is listed in a client's directory
 * (`CLAUDE_DIRECTORY_URL`, `CHATGPT_APP_URL`), that tab leads there and shows
 * no custom-connector steps and no URL. Otherwise it shows the URL steps; with
 * `showUrl` (onboarding, which has no URL box of its own) the tab shows the
 * plain MCP URL itself, else the steps refer to the card's URL above. Muse is
 * set up by a request pasted into its chat. The guide links go to the
 * deployment's help page (`CONNECT_HELP_URL`) when it sets one.
 */

import { ArrowUpRight } from "lucide-react";
import { useId, useState } from "react";
import { useTranslations } from "next-intl";
import { chatGptAppHref } from "@/components/common/ChatGptAppLink";
import { CopyIconButton } from "@/components/common/CopyIconButton";
import { Alert, AlertDescription } from "@/components/ui/alert";
import { Button } from "@/components/ui/button";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useCopyFeedback } from "@/hooks/useCopyFeedback";
import { useSystemInfo } from "@/hooks/useSystemFeatures";
import { API_BASE_URL } from "@/lib/api/base";
import type { SystemInfo } from "@/lib/api/system";
import { mcpEndpoints } from "@/lib/mcp/url";
import { httpsHref } from "@/lib/utils/httpsHref";

/** The guide the connection card links as "MCP client setup guide". */
export const MCP_CLIENTS_DOCS_URL =
  "https://github.com/kagura-ai/memory-cloud/blob/main/docs/mcp-clients.md";

/**
 * Product names are not translated. `anchor` is the client's heading in
 * docs/mcp-clients.md; `helpAnchor` the id a deployment's own help page
 * (`CONNECT_HELP_URL`) gives that client's section.
 */
const CLIENTS = [
  {
    id: "claude",
    name: "Claude",
    anchor: "#claude-desktop--claude-chat-web",
    helpAnchor: "#claude",
  },
  {
    id: "chatgpt",
    name: "ChatGPT",
    anchor: "#chatgpt-desktop",
    helpAnchor: "#chatgpt",
  },
  { id: "muse", name: "Muse", anchor: "#muse", helpAnchor: "#muse" },
] as const;

export type ConnectionClient = (typeof CLIENTS)[number]["id"];

/** Steps by way, as literal keys so the orphan scan sees every one. */
const STEPS = {
  claudeCustom: [
    "clients.claude.step1",
    "clients.claude.step2",
    "clients.claude.step3",
  ],
  claudeListed: [
    "clients.claude.listed.step1",
    "clients.claude.listed.step2",
    "clients.claude.listed.step3",
  ],
  chatgptUrl: [
    "clients.chatgpt.step1",
    "clients.chatgpt.step2",
    "clients.chatgpt.step3",
  ],
  chatgptListed: [
    "clients.chatgpt.listed.step1",
    "clients.chatgpt.listed.step2",
    "clients.chatgpt.listed.step3",
  ],
  muse: ["clients.muse.step1", "clients.muse.step2", "clients.muse.step3"],
} as const;

const URL_COPY_KEY = "client-steps-mcp-url";
const REQUEST_COPY_KEY = "client-steps-muse-request";

/**
 * Where a guide link goes: the deployment's help page (`CONNECT_HELP_URL`,
 * https only) with the client's anchor, else docs/mcp-clients.md with the
 * client's heading. Without a client, the page itself.
 */
export function connectGuideHref(
  info: Pick<SystemInfo, "connect_help_url"> | null | undefined,
  client?: ConnectionClient,
): string {
  const entry = CLIENTS.find((c) => c.id === client);
  const help = httpsHref(info?.connect_help_url);
  if (help) return entry ? help.split("#")[0] + entry.helpAnchor : help;
  return MCP_CLIENTS_DOCS_URL + (entry?.anchor ?? "");
}

export function ClientConnectionSteps({
  className,
  showUrl = false,
  onCopyFailed,
  url,
}: {
  className?: string;
  /** Show the plain MCP URL in a tab whose steps need it (onboarding). */
  showUrl?: boolean;
  /**
   * A failed copy: the caller's channel (a toast on a page). Without it the
   * copy-by-hand hint shows in the tab, as a dialog needs.
   */
  onCopyFailed?: () => void;
  /**
   * The MCP URL the steps name. The connection card passes the URL its own
   * box shows (tool settings, workspace pin), so the Muse request carries the
   * same one. Default: the deployment's plain MCP URL (onboarding).
   */
  url?: string;
}) {
  const t = useTranslations("mcpConnection");
  const common = useTranslations("common");
  const info = useSystemInfo();
  const { isCopied, copyToTarget } = useCopyFeedback();
  const [copyFailed, setCopyFailed] = useState(false);
  const requestLabelId = useId();

  const claudeListing = httpsHref(info?.claude_directory_url);
  const chatGptListing = chatGptAppHref(info?.chatgpt_app_url);
  // The deployment's plain endpoint: never `?context=` or a workspace pin.
  const mcpUrl = url ?? mcpEndpoints(API_BASE_URL, null).mcpUrl;
  const museRequest = t("clients.muse.request", {
    // Its own key, so rewording the logo's aria-label cannot rename it.
    name: common("productName"),
    url: mcpUrl,
  });
  const copied = isCopied(URL_COPY_KEY) || isCopied(REQUEST_COPY_KEY);

  const copy = async (text: string, key: string) => {
    setCopyFailed(false);
    try {
      await copyToTarget(text, key);
    } catch {
      if (onCopyFailed) onCopyFailed();
      else setCopyFailed(true);
    }
  };

  const steps = (keys: readonly string[]) => (
    <ol className="list-decimal space-y-1 pl-5 text-sm">
      {keys.map((key) => (
        <li key={key}>{t(key)}</li>
      ))}
    </ol>
  );

  const urlBox = showUrl && (
    <div className="space-y-1">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-stretch">
        <code className="min-w-0 flex-1 select-all break-all rounded-md border bg-muted/30 px-3 py-2 font-mono text-sm">
          {mcpUrl}
        </code>
        <CopyIconButton
          value={mcpUrl}
          copyKey={URL_COPY_KEY}
          label={isCopied(URL_COPY_KEY) ? t("quickStart.copied") : t("copyUrl")}
          isCopied={isCopied}
          onCopy={(text, key) => void copy(text, key)}
          className="shrink-0"
        />
      </div>
      <p className="text-xs text-muted-foreground">{t("noSecret")}</p>
    </div>
  );

  // #3286: the same primary button for every client's directory listing.
  const directoryButton = (
    href: string,
    label: "clients.claude.listed.button" | "clients.chatgpt.listed.button",
  ) => (
    <Button asChild className="min-h-11 gap-1">
      <a href={href} target="_blank" rel="noopener noreferrer">
        {t(label)}
        <ArrowUpRight aria-hidden="true" className="h-4 w-4" />
        <span className="sr-only">{t("clients.newTab")}</span>
      </a>
    </Button>
  );

  const content = (client: ConnectionClient) => {
    if (client === "claude" && claudeListing) {
      return (
        <>
          {directoryButton(claudeListing, "clients.claude.listed.button")}
          {steps(STEPS.claudeListed)}
        </>
      );
    }
    if (client === "claude") {
      return (
        <>
          {urlBox}
          {steps(STEPS.claudeCustom)}
        </>
      );
    }
    if (client === "chatgpt" && chatGptListing) {
      return (
        <>
          {directoryButton(chatGptListing, "clients.chatgpt.listed.button")}
          {steps(STEPS.chatgptListed)}
        </>
      );
    }
    if (client === "chatgpt") {
      return (
        <>
          {urlBox}
          {steps(STEPS.chatgptUrl)}
        </>
      );
    }
    return (
      <>
        <p className="text-sm text-muted-foreground">
          {t("clients.muse.intro")}
        </p>
        {/* A <pre> cannot carry a name; the group around it can. */}
        <div
          role="group"
          aria-labelledby={requestLabelId}
          className="space-y-1"
        >
          <p id={requestLabelId} className="text-sm font-medium">
            {t("clients.muse.requestLabel")}
          </p>
          <div className="flex flex-col gap-2 sm:flex-row sm:items-start">
            <pre className="min-w-0 flex-1 select-all whitespace-pre-wrap break-words rounded-md border bg-muted/30 px-3 py-2 font-mono text-sm">
              {museRequest}
            </pre>
            <CopyIconButton
              value={museRequest}
              copyKey={REQUEST_COPY_KEY}
              label={
                isCopied(REQUEST_COPY_KEY)
                  ? t("quickStart.copied")
                  : t("clients.muse.copyRequest")
              }
              isCopied={isCopied}
              onCopy={(text, key) => void copy(text, key)}
              className="shrink-0"
            />
          </div>
        </div>
        {steps(STEPS.muse)}
      </>
    );
  };

  return (
    <div className={className}>
      {copyFailed && (
        <Alert variant="destructive" className="mb-2">
          <AlertDescription>{common("copyFailedManualHint")}</AlertDescription>
        </Alert>
      )}
      <Tabs defaultValue="claude">
        <TabsList aria-label={t("clients.label")}>
          {CLIENTS.map((client) => (
            <TabsTrigger key={client.id} value={client.id}>
              {client.name}
            </TabsTrigger>
          ))}
        </TabsList>
        {CLIENTS.map((client) => (
          <TabsContent key={client.id} value={client.id} className="space-y-2">
            {content(client.id)}
            <a
              href={connectGuideHref(info, client.id)}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex min-h-11 items-center gap-1 text-sm font-medium text-primary underline underline-offset-4 hover:decoration-2"
            >
              {t("clients.guide", { client: client.name })}
              <ArrowUpRight aria-hidden="true" className="h-4 w-4" />
              <span className="sr-only">{t("clients.newTab")}</span>
            </a>
          </TabsContent>
        ))}
      </Tabs>
      {/* The icon buttons' label change is not announced; this region is. */}
      <span className="sr-only" aria-live="polite">
        {copied ? t("quickStart.copied") : ""}
      </span>
    </div>
  );
}
