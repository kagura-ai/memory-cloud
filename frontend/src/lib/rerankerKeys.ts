/**
 * The providers of a workspace's own reranker key, and the kinds of external
 * API keys (#3393).
 *
 * The tables mirror the server's (`config/constants.py`,
 * `services/reranker_key_notice.py`, `services/byok_resolution.py`);
 * `rerankerKeys.test.ts` compares them.
 */

export type RerankerKeyProvider = "voyage" | "cohere";
export type ExternalKeyKind = "llm" | "embedding" | "reranker";

export const RERANKER_PROVIDER_LABELS: Record<RerankerKeyProvider, string> = {
  voyage: "Voyage AI",
  cohere: "Cohere",
};

/** The models a context can name for each provider. */
export const RERANKER_PROVIDER_MODELS: Record<
  RerankerKeyProvider,
  readonly string[]
> = {
  voyage: [
    "rerank-3-lite",
    "rerank-3",
    "rerank-2.5",
    "rerank-2.5-lite",
    "rerank-2",
    "rerank-2-lite",
  ],
  cohere: [
    "rerank-v5.0-fast",
    "rerank-v5.0-pro",
    "rerank-multilingual-v3.0",
    "rerank-english-v3.0",
  ],
};

/** The model a provider starts with: the first one of its list. */
export const RERANKER_DEFAULT_MODELS: Record<RerankerKeyProvider, string> = {
  voyage: RERANKER_PROVIDER_MODELS.voyage[0],
  cohere: RERANKER_PROVIDER_MODELS.cohere[0],
};

/**
 * The version of the notice text in `externalKeys.rerankerNotice.<provider>`.
 * A request that stores or enables a key sends this one, never the version the
 * server reports: it says which text the person confirmed. Change it together
 * with the text and the server's version.
 */
export const RERANKER_NOTICE_VERSIONS: Record<RerankerKeyProvider, string> = {
  voyage: "voyage-2026-12-31",
  cohere: "cohere-2026-12-31",
};

/** What a stored key of each provider is used for. */
export const PROVIDER_KEY_KINDS: Readonly<
  Record<string, readonly ExternalKeyKind[]>
> = {
  openai: ["llm", "embedding"],
  anthropic: ["llm"],
  gemini: ["llm"],
  self_hosted: ["llm"],
  ollama_cloud: ["llm"],
  voyage: ["reranker"],
  cohere: ["reranker"],
};

export const EXTERNAL_KEY_KINDS: readonly ExternalKeyKind[] = [
  "llm",
  "embedding",
  "reranker",
];

export function isRerankerKeyProvider(
  provider: string | null | undefined,
): provider is RerankerKeyProvider {
  return provider === "voyage" || provider === "cohere";
}

/**
 * Whether the deployment lets the owner store or enable a key of `provider`.
 * `accepted` is undefined for a server that does not name the kinds: it
 * accepts them all. A provider that is not listed needs every kind.
 */
export function acceptsProvider(
  accepted: readonly ExternalKeyKind[] | undefined,
  provider: string,
): boolean {
  if (accepted === undefined) return true;
  const kinds = PROVIDER_KEY_KINDS[provider];
  return kinds
    ? kinds.some((kind) => accepted.includes(kind))
    : EXTERNAL_KEY_KINDS.every((kind) => accepted.includes(kind));
}
