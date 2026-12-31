/**
 * The reranker key providers against the server's own tables (#3393).
 *
 * The UI sends the version of the notice text it shows, not the one the
 * server reports: a version raised on the server without a new text here must
 * be refused. This test fails when the two sides are not changed together.
 */
import { readFileSync } from "node:fs";
import { join } from "node:path";

import { describe, expect, it } from "vitest";

import en from "@/messages/en.json";
import ja from "@/messages/ja.json";
import {
  PROVIDER_KEY_KINDS,
  RERANKER_DEFAULT_MODELS,
  RERANKER_NOTICE_VERSIONS,
  RERANKER_PROVIDER_LABELS,
  RERANKER_PROVIDER_MODELS,
  acceptsProvider,
  isRerankerKeyProvider,
} from "./rerankerKeys";

const backend = (path: string) =>
  readFileSync(join(process.cwd(), "..", "backend", "src", path), "utf8");
const strings = (source: string) =>
  Array.from(source.matchAll(/"([^"]+)"/g), (match) => match[1]);

describe("reranker key providers (#3393)", () => {
  it("sends the versions the server asks for", () => {
    const source = backend("services/reranker_key_notice.py");
    for (const [provider, version] of Object.entries(RERANKER_NOTICE_VERSIONS))
      expect(source).toContain(
        `${provider.toUpperCase()}_NOTICE_VERSION = "${version}"`,
      );
  });

  it("offers the models the server accepts, the default first", () => {
    const source = backend("config/constants.py");
    const table = source.slice(
      source.indexOf("RERANKER_PROVIDER_MODELS: dict"),
    );
    const body = table.slice(0, table.indexOf("\n}\n"));
    expect(strings(body)).toEqual([
      "voyage",
      ...RERANKER_PROVIDER_MODELS.voyage,
      "cohere",
      ...RERANKER_PROVIDER_MODELS.cohere,
    ]);
    expect(RERANKER_DEFAULT_MODELS).toEqual({
      voyage: "rerank-3-lite",
      cohere: "rerank-v5.0-fast",
    });
  });

  it("knows the kinds of every provider's key", () => {
    const source = backend("services/byok_resolution.py");
    const table = source.slice(source.indexOf("PROVIDER_KEY_KINDS: dict"));
    const body = table.slice(0, table.indexOf("\n}\n"));
    const served = Object.fromEntries(
      Array.from(
        body.matchAll(/"(\w+)": frozenset\(\{([^}]*)\}\)/g),
        (match) => [match[1], strings(match[2]).sort()],
      ),
    );
    expect(served).toEqual(
      Object.fromEntries(
        Object.entries(PROVIDER_KEY_KINDS).map(([provider, kinds]) => [
          provider,
          [...kinds].sort(),
        ]),
      ),
    );
  });

  it("names the provider and what is sent, in both languages", () => {
    for (const provider of ["voyage", "cohere"] as const) {
      const label = RERANKER_PROVIDER_LABELS[provider];
      expect(en.externalKeys.rerankerNotice[provider]).toContain(label);
      expect(ja.externalKeys.rerankerNotice[provider]).toContain(label);
      expect(en.externalKeys.rerankerNotice[provider]).toMatch(
        /search query and the content of the candidate memories/,
      );
      expect(ja.externalKeys.rerankerNotice[provider]).toMatch(
        /検索クエリと候補メモリの本文/,
      );
      // A search over several contexts needs reranking with the key in each.
      expect(en.externalKeys.rerankerNotice[provider]).toMatch(
        /over several contexts is sent only when .* on in all of them/,
      );
      expect(ja.externalKeys.rerankerNotice[provider]).toMatch(
        /複数のコンテキスト.*そのすべてで.*オン.*だけ送信/,
      );
    }
  });

  it("accepts every provider when the server names no kinds", () => {
    expect(acceptsProvider(undefined, "openai")).toBe(true);
    expect(acceptsProvider(["reranker"], "openai")).toBe(false);
    expect(acceptsProvider(["embedding"], "openai")).toBe(true);
    expect(acceptsProvider(["reranker"], "voyage")).toBe(true);
    // A provider no service reads is accepted only while every kind is.
    expect(acceptsProvider(["reranker"], "other")).toBe(false);
    expect(acceptsProvider(["llm", "embedding", "reranker"], "other")).toBe(
      true,
    );
  });

  it("asks for the notice of the reranker providers only", () => {
    expect(isRerankerKeyProvider("voyage")).toBe(true);
    expect(isRerankerKeyProvider("cohere")).toBe(true);
    expect(isRerankerKeyProvider("openai")).toBe(false);
  });
});
