"use client";

/**
 * Short per-client connection steps (#3247): one tab each for Claude, ChatGPT
 * and Muse, about three steps, and a link to the client's section of the MCP
 * client setup guide. Shown after onboarding creates the first context
 * (ChatStep) and on the Integrations connection card, so the two never drift.
 *
 * The steps refer to "the MCP URL", which both places show right above. For
 * ChatGPT the deployment's app listing comes first where one is configured
 * (`CHATGPT_APP_URL`, #2760), the URL way second.
 */

import { ArrowUpRight } from "lucide-react";
import { useTranslations } from "next-intl";
import {
  ChatGptAppLink,
  chatGptAppHref,
} from "@/components/common/ChatGptAppLink";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { useSystemInfo } from "@/hooks/useSystemFeatures";

/** The guide the connection card links as "MCP client setup guide". */
export const MCP_CLIENTS_DOCS_URL =
  "https://github.com/kagura-ai/memory-cloud/blob/main/docs/mcp-clients.md";

/** Product names are not translated; the anchors are the guide's headings. */
const CLIENTS = [
  { id: "claude", name: "Claude", anchor: "#claude-desktop--claude-chat-web" },
  { id: "chatgpt", name: "ChatGPT", anchor: "#chatgpt-desktop" },
  { id: "muse", name: "Muse", anchor: "#muse" },
] as const;

const STEPS = ["step1", "step2", "step3"] as const;

export function ClientConnectionSteps({ className }: { className?: string }) {
  const t = useTranslations("mcpConnection");
  const info = useSystemInfo();
  const hasChatGptApp = chatGptAppHref(info?.chatgpt_app_url) !== null;

  return (
    <Tabs defaultValue="claude" className={className}>
      <TabsList aria-label={t("clients.label")}>
        {CLIENTS.map((client) => (
          <TabsTrigger key={client.id} value={client.id}>
            {client.name}
          </TabsTrigger>
        ))}
      </TabsList>
      {CLIENTS.map((client) => (
        <TabsContent key={client.id} value={client.id} className="space-y-2">
          {client.id === "chatgpt" && hasChatGptApp && (
            <>
              <ChatGptAppLink />
              <p className="text-sm font-medium">{t("clients.orUrl")}</p>
            </>
          )}
          <ol className="list-decimal space-y-1 pl-5 text-sm">
            {STEPS.map((step) => (
              <li key={step}>{t(`clients.${client.id}.${step}`)}</li>
            ))}
          </ol>
          <a
            href={MCP_CLIENTS_DOCS_URL + client.anchor}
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
  );
}
