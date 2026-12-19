/**
 * lib/mcp/url — the single MCP URL derivation (#1836).
 *
 * withProfile / toBareMcpUrl / the command builders are exercised through
 * MCPConfigBlock.test.tsx (re-exported there); this file pins the parts that
 * module did not cover: the API-origin strip and the bare / pinned pair.
 */
import { describe, expect, it } from "vitest";

import { apiOrigin, mcpEndpoints, withAdditionalTools, withDefaultContext } from "./url";

describe("apiOrigin", () => {
  it.each([
    ["https://host/api/v1", "https://host"],
    ["https://host/api/v1/", "https://host"],
    ["https://host", "https://host"],
    ["https://host/", "https://host"],
    ["http://localhost:8080/api/v1", "http://localhost:8080"],
  ])("%s → %s", (input, expected) => {
    expect(apiOrigin(input)).toBe(expected);
  });
});

describe("mcpEndpoints", () => {
  it("derives the bare endpoint and the workspace-pinned form from one origin", () => {
    expect(mcpEndpoints("https://host/api/v1/", "ws-1")).toEqual({
      baseUrl: "https://host",
      mcpUrl: "https://host/mcp",
      pinnedUrl: "https://host/mcp/w/ws-1",
    });
  });

  it("has no pinned form without a workspace", () => {
    expect(mcpEndpoints("https://host/api/v1", null).pinnedUrl).toBeNull();
  });
});

describe("withAdditionalTools", () => {
  it("normalizes and deduplicates comma-separated tool names", () => {
    expect(withAdditionalTools("https://host/mcp", " explore, setup_resource, explore "))
      .toBe("https://host/mcp?add_tools=explore,setup_resource");
  });
  it("replaces or clears additional tools without losing query options or a fragment", () => {
    expect(withAdditionalTools("https://host/mcp?context=demo&add_tools=old#help", "explore"))
      .toBe("https://host/mcp?context=demo&add_tools=explore#help");
    expect(withAdditionalTools("https://host/mcp?add_tools=old#help", ""))
      .toBe("https://host/mcp#help");
  });
  it("encodes names so typed text cannot inject query parameters", () => {
    expect(withAdditionalTools("https://host/mcp", "explore&tools=other"))
      .toBe("https://host/mcp?add_tools=explore%26tools%3Dother");
  });
});

describe("withDefaultContext (#3247)", () => {
  it("names the connection's default context on the bare endpoint", () => {
    expect(withDefaultContext("https://host/mcp", "c1d2e3f4-0000-4000-8000-000000000001"))
      .toBe("https://host/mcp?context=c1d2e3f4-0000-4000-8000-000000000001");
  });
  it("replaces an existing context and keeps other query options and a fragment", () => {
    expect(withDefaultContext("https://host/mcp?profile=full&context=old#help", "new"))
      .toBe("https://host/mcp?profile=full&context=new#help");
  });
  it("encodes the id so it cannot add query parameters", () => {
    expect(withDefaultContext("https://host/mcp", "a&profile=full"))
      .toBe("https://host/mcp?context=a%26profile%3Dfull");
  });
});

describe("withAdditionalTools and withDefaultContext share one query builder (#3247)", () => {
  it("compose in either order without dropping or repeating the other's parameter", () => {
    const base = "https://host/mcp?profile=full#help";
    expect(withDefaultContext(withAdditionalTools(base, "explore"), "c1"))
      .toBe("https://host/mcp?profile=full&add_tools=explore&context=c1#help");
    expect(withAdditionalTools(withDefaultContext(base, "c1"), "explore"))
      .toBe("https://host/mcp?profile=full&context=c1&add_tools=explore#help");
  });
  it("clearing the tools keeps the default context, and a context named like the prefix is not matched", () => {
    expect(withAdditionalTools("https://host/mcp?context=c1&add_tools=explore", ""))
      .toBe("https://host/mcp?context=c1");
    expect(withDefaultContext("https://host/mcp?contexts=x", "c1"))
      .toBe("https://host/mcp?contexts=x&context=c1");
  });
});
