import assert from "node:assert/strict"
import { execFileSync, spawn } from "node:child_process"
import fs, {
  chmodSync,
  existsSync,
  mkdtempSync,
  readFileSync,
  statSync,
  symlinkSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import { syncBuiltinESMExports } from "node:module"
import { tmpdir } from "node:os"
import { join } from "node:path"
import { afterEach, beforeEach, describe, it, mock } from "node:test"
import { ModelRuntime } from "@earendil-works/pi-coding-agent"

import registerRouterProvider, {
  discoverRouterModels,
  normalizeBaseURL,
  supportsRuntimeModelBootstrap,
  supportsSessionScopedSetModel,
} from "../src/index.ts"

function routerMetadata(id, inputModalities = ["text", "image"]) {
  // What Router publishes for every model it serves.
  return {
    schema_version: 1,
    request_name: id,
    display_name: id,
    listing: { order: 0 },
    limits: { context_window: 128000, max_output_tokens: 16384 },
    capabilities: {
      modalities: { input: inputModalities, output: ["text"] },
      tools: { supported: true },
      reasoning: { efforts: [], default_effort: "" },
    },
  }
}

beforeEach(() => {
  // Keep tests isolated from a developer's real stored Router credential.
  process.env.PI_CODING_AGENT_DIR = mkdtempSync(join(tmpdir(), "pi-home-"))
})

afterEach(() => {
  mock.restoreAll()
  delete process.env.RAMP_ROUTER_API_KEY
  delete process.env.RAMP_ROUTER_BASE_URL
  delete process.env.RAMP_ROUTER_CONTEXT_WINDOW
  delete process.env.RAMP_ROUTER_MAX_OUTPUT_TOKENS
  delete process.env.LLM_GATEWAY_API_KEY
  delete process.env.LLM_GATEWAY_BASE_URL
  delete process.env.PI_OFFLINE
  delete process.env.PI_PROVIDER_TEST_KEY
  delete process.env.PI_CODING_AGENT_DIR
})

describe("normalizeBaseURL", () => {
  it("adds the OpenAI API version exactly once", () => {
    assert.equal(
      normalizeBaseURL("http://localhost:8002"),
      "http://localhost:8002/v1",
    )
    assert.equal(
      normalizeBaseURL("http://localhost:8002/v1/"),
      "http://localhost:8002/v1",
    )
  })
})

describe("supportsRuntimeModelBootstrap", () => {
  it("fails closed before stable Pi 0.84.1", () => {
    assert.equal(supportsRuntimeModelBootstrap("0.81.1"), false)
    assert.equal(supportsRuntimeModelBootstrap("0.84.0"), false)
    assert.equal(supportsRuntimeModelBootstrap("0.84.1-beta.1"), false)
    assert.equal(supportsRuntimeModelBootstrap("0.84.1"), true)
    assert.equal(supportsRuntimeModelBootstrap("0.84.1+build.7"), true)
    assert.equal(supportsRuntimeModelBootstrap("0.85.0-beta.1"), false)
    assert.equal(supportsRuntimeModelBootstrap("1.0.0"), true)
    assert.equal(supportsRuntimeModelBootstrap("9007199254740992.0.0"), false)
    assert.equal(supportsRuntimeModelBootstrap("unknown"), false)
  })
})

describe("supportsSessionScopedSetModel", () => {
  it("requires the Pi whose setModel no longer rewrites the configured default", () => {
    assert.equal(supportsSessionScopedSetModel("0.84.1"), false)
    assert.equal(supportsSessionScopedSetModel("0.84.2"), false)
    assert.equal(supportsSessionScopedSetModel("0.84.3-beta.1"), false)
    assert.equal(supportsSessionScopedSetModel("0.84.3"), true)
    assert.equal(supportsSessionScopedSetModel("1.1.0"), true)
    assert.equal(supportsSessionScopedSetModel("unknown"), false)
  })
})

describe("discoverRouterModels", () => {
  it("authenticates and returns the caller's model list", async () => {
    const fetcher = mock.fn(async () =>
      new Response(
        JSON.stringify({
          object: "list",
          data: [
            { id: "model-a", object: "model", owned_by: "openai", router: routerMetadata("model-a") },
            { id: "model-b", object: "model", owned_by: "anthropic", router: routerMetadata("model-b") },
          ],
        }),
        { status: 200 },
      ),
    )

    const discovered = await discoverRouterModels({
      baseURL: "http://localhost:8002",
      apiKey: "test-secret",
      rampCliVersion: "0.2.38",
      modelView: "compact",
      fetch: fetcher,
    })
    assert.deepEqual(
      discovered.models.map(({ id, ownedBy }) => ({ id, ownedBy })),
      [
        { id: "model-a", ownedBy: "openai" },
        { id: "model-b", ownedBy: "anthropic" },
      ],
    )
    assert.deepEqual(discovered.classifiers, [])
    // Router describes every model, so every discovered one carries limits.
    for (const model of discovered.models) {
      assert.equal(model.metadata.contextWindow, 128000)
      assert.equal(model.metadata.maxOutputTokens, 16384)
    }
    assert.equal(
      fetcher.mock.calls[0].arguments[0],
      "http://localhost:8002/v1/models",
    )
    assert.deepEqual(fetcher.mock.calls[0].arguments[1].headers, {
      authorization: "Bearer test-secret",
      "user-agent": "ramp-cli-pi-provider",
      "X-Gateway-Client": "pi",
      "X-Gateway-Ramp-Cli-Version": "0.2.38",
      "X-Gateway-Model-View": "compact",
    })
  })

  it("preserves 0-indexed listingOrder and org/* benchmark alias order ahead of Switchyard", async () => {
    const ids = [
      "org/writing",
      "org/research",
      "org/building",
      "org/design",
      "org/coding-openai",
      "org/coding-anthropic",
      "gpt-6.1-sol",
    ]
    const fetcher = mock.fn(async () =>
      new Response(
        JSON.stringify({
          object: "list",
          data: ids.map((id, index) => ({
            id,
            object: "model",
            owned_by: id.startsWith("org/") ? "router" : "openai",
            router: { ...routerMetadata(id), listing: { order: index } },
          })),
        }),
        { status: 200 },
      ),
    )

    const { models } = await discoverRouterModels({
      baseURL: "http://localhost:8002",
      apiKey: "test-secret",
      fetch: fetcher,
    })
    assert.deepEqual(
      models.map((m) => [m.id, m.metadata.listingOrder]),
      ids.map((id, index) => [id, index]),
    )
  })

  it("does not include an invalid response body in its error", async () => {
    const fetcher = mock.fn(async () =>
      new Response("private response body", { status: 200 }),
    )

    await assert.rejects(
      discoverRouterModels({
        baseURL: "http://localhost:8002/v1",
        apiKey: "test-secret",
        fetch: fetcher,
      }),
      (error) =>
        error instanceof Error &&
        error.message === "Ramp Router model discovery returned invalid JSON" &&
        !error.message.includes("private response body"),
    )
  })

  it("keeps chat models supporting their Pi API and System One classifiers", async () => {
    const fetcher = mock.fn(async () =>
      new Response(
        JSON.stringify({
          data: [
            { id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") },
            {
              id: "claude-messages-only",
              owned_by: "anthropic",
              router: { ...routerMetadata("claude-messages-only"), surfaces: ["messages"] },
            },
            {
              id: "claude-responses-only",
              owned_by: "anthropic",
              router: { ...routerMetadata("claude-responses-only"), surfaces: ["responses"] },
            },
            {
              id: "gpt-messages-only",
              owned_by: "openai",
              router: { ...routerMetadata("gpt-messages-only"), surfaces: ["messages"] },
            },
            {
              id: "jev-by-surface",
              owned_by: "router",
              router: { ...routerMetadata("jev-by-surface"), surfaces: ["systemone"] },
            },
            { id: "jev-by-owner", owned_by: "typesafe", router: routerMetadata("jev-by-owner") },
          ],
        }),
        { status: 200 },
      ),
    )

    const discovered = await discoverRouterModels({
      baseURL: "http://localhost:8002",
      apiKey: "test-secret",
      fetch: fetcher,
    })
    assert.deepEqual(discovered.models.map(({ id }) => id), ["gpt-5.4", "claude-messages-only"])
    assert.deepEqual(discovered.classifiers, [
      {
        id: "jev-by-surface",
        ownedBy: "router",
        api: "typesafe-system-one",
        metadata: {
          displayName: "jev-by-surface",
          providerDisplayName: "",
          contextWindow: 128000,
          inputModalities: ["text", "image"],
        },
      },
      {
        id: "jev-by-owner",
        ownedBy: "typesafe",
        api: "typesafe-system-one",
        metadata: {
          displayName: "jev-by-owner",
          providerDisplayName: "",
          contextWindow: 128000,
          inputModalities: ["text", "image"],
        },
      },
    ])
  })

  it("drops only the malformed classifier rows", async () => {
    const jev = (id, overrides) => ({
      id, owned_by: "typesafe",
      router: { ...routerMetadata(id, ["text"]), surfaces: ["systemone"], ...overrides },
    })
    const fetcher = mock.fn(async () => new Response(JSON.stringify({ data: [
      { id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") },
      jev("jev-latest", {
        display_name: "Jev 1.13",
        provider_display_name: "TypeSafe",
        limits: { context_window: 65536, max_input_tokens: 32768, max_output_tokens: 65536 },
        pricing: { input: "0.042", output: "0", cache_read_input: "0", cache_write_input: "0" },
      }),
      jev("jev-unknown-schema", { schema_version: 2 }),
      jev("jev-no-window", { limits: {} }),
      jev("jev-no-text", { capabilities: { modalities: { input: ["image"] } } }),
      // A malformed row must not hide a later valid row with the same id.
      jev("jev-preview", { limits: {} }),
      jev("jev-preview"),
    ] }), { status: 200 }))

    const discovered = await discoverRouterModels({
      baseURL: "http://localhost:8002",
      apiKey: "test-secret",
      fetch: fetcher,
    })
    assert.deepEqual(discovered.models.map(({ id }) => id), ["gpt-5.4"])
    assert.deepEqual(discovered.classifiers, [
      {
        id: "jev-latest",
        ownedBy: "typesafe",
        api: "typesafe-system-one",
        metadata: {
          displayName: "Jev 1.13",
          providerDisplayName: "TypeSafe",
          contextWindow: 65536,
          inputModalities: ["text"],
          pricing: { input: 0.042, output: 0, cacheRead: 0, cacheWrite: 0 },
        },
      },
      {
        id: "jev-preview",
        ownedBy: "typesafe",
        api: "typesafe-system-one",
        metadata: {
          displayName: "jev-preview",
          providerDisplayName: "",
          contextWindow: 128000,
          inputModalities: ["text"],
        },
      },
    ])
  })

  it("lists an OpenAI row that advertises decisions as both chat and a Decisions classifier", async () => {
    const fetcher = mock.fn(async () => new Response(JSON.stringify({ data: [
      {
        id: "gpt-6-luna",
        owned_by: "openai",
        router: { ...routerMetadata("gpt-6-luna"), surfaces: ["responses", "messages", "decisions"] },
      },
      // Jev lists "decisions" too but stays on System One.
      {
        id: "jev-latest",
        owned_by: "typesafe",
        router: { ...routerMetadata("jev-latest", ["text"]), surfaces: ["systemone", "decisions"] },
      },
      {
        id: "claude-x",
        owned_by: "anthropic",
        router: { ...routerMetadata("claude-x"), surfaces: ["messages", "decisions"] },
      },
    ] }), { status: 200 }))

    const discovered = await discoverRouterModels({
      baseURL: "http://localhost:8002",
      apiKey: "test-secret",
      fetch: fetcher,
    })
    assert.deepEqual(discovered.models.map(({ id }) => id), ["gpt-6-luna", "claude-x"])
    assert.deepEqual(
      discovered.classifiers.map(({ id, api }) => ({ id, api })),
      [
        { id: "gpt-6-luna", api: "openai-decisions" },
        { id: "jev-latest", api: "typesafe-system-one" },
      ],
    )
  })

  it("rejects a catalog with classifiers but no chat models", async () => {
    const fetcher = mock.fn(async () => new Response(JSON.stringify({ data: [
      { id: "jev-latest", owned_by: "typesafe", router: { ...routerMetadata("jev-latest"), surfaces: ["systemone"] } },
    ] }), { status: 200 }))
    await assert.rejects(
      discoverRouterModels({ baseURL: "http://localhost:8002", apiKey: "test-secret", fetch: fetcher }),
      /returned no models for this API key/,
    )
  })

  it("prices cache writes from the 5m rate when Router publishes writes per TTL", async () => {
    const priced = (id, pricing) => ({
      id,
      owned_by: id.startsWith("claude") ? "anthropic" : "openai",
      router: { ...routerMetadata(id), pricing },
    })
    const fetcher = mock.fn(async () =>
      new Response(
        JSON.stringify({
          data: [
            priced("claude-ttl", {
              input: "5",
              output: "25",
              cache_read_input: "0.5",
              cache_write_input: "0",
              cache_write_input_5m: "6.25",
              cache_write_input_1h: "10",
            }),
            priced("gpt-flat", {
              input: "1",
              output: "2",
              cache_write_input: "1.5",
              cache_write_input_5m: "9",
            }),
            priced("gpt-no-writes", { input: "1", output: "2" }),
          ],
        }),
        { status: 200 },
      ),
    )

    const discovered = await discoverRouterModels({
      baseURL: "http://localhost:8002",
      apiKey: "test-secret",
      fetch: fetcher,
    })
    const writes = Object.fromEntries(
      discovered.models.map(({ id, metadata }) => [id, metadata.pricing?.cacheWrite]),
    )
    assert.deepEqual(writes, {
      "claude-ttl": 6.25,
      "gpt-flat": 1.5,
      "gpt-no-writes": 0,
    })
  })
})

describe("Pi provider extension", () => {
  // The env scenarios are what MDM's /etc/zshenv exports: the same Router's direct URL. That must
  // not route Pi around the local agent, or its requests lose repository tags.
  for (const scenario of ["login", "direct-override", "legacy-env-override"]) {
    it(`pairs credentials and endpoints for discovery and inference after ${scenario}`, async () => {
      const home = process.env.PI_CODING_AGENT_DIR
      const token = `ramp-local-${"a".repeat(64)}`
      const local = "http://127.0.0.1:47317/u/api.router.com/v1"
      const authPath = join(home, "auth.json")
      writeFileSync(authPath, JSON.stringify({ "ramp-router": { type: "api_key", key: token } }))
      writeFileSync(join(home, "ramp-router-config.json"), JSON.stringify({
        baseUrl: local, localApiKey: token, usageApiKey: "saved-real-key",
      }))
      if (scenario === "direct-override") process.env.RAMP_ROUTER_BASE_URL = "https://api.router.com/v1"
      if (scenario === "legacy-env-override") process.env.LLM_GATEWAY_BASE_URL = "https://api.router.com/v1"
      const discovery = mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ data: [
        { id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") },
        { id: "claude-sonnet-4-6", owned_by: "anthropic", router: { ...routerMetadata("claude-sonnet-4-6"), surfaces: ["messages"] } },
      ] })))
      const registerProvider = mock.fn()
      await registerRouterProvider({ registerProvider })
      const provider = registerProvider.mock.calls[0].arguments[0]
      let credential = token
      if (scenario === "login") {
        assert.equal(String(discovery.mock.calls[0].arguments[0]), `${local}/models`)
        assert.equal(discovery.mock.calls[0].arguments[1].headers.authorization, `Bearer ${token}`)
        credential = "rotated-real-key"
        writeFileSync(authPath, JSON.stringify({ "ramp-router": { type: "api_key", key: credential } }))
        const refresh = {
          credential: { type: "api_key", key: credential },
          signal: new AbortController().signal,
          publish: async ({ update }) => { update?.(); return true },
        }
        await provider.refreshModels({ ...refresh, allowNetwork: false })
        assert.deepEqual(provider.getModels(), [])
        await provider.refreshModels({ ...refresh, allowNetwork: true })
      }
      const viaAgent = scenario !== "login"
      const expected = viaAgent ? token : credential
      const lastDiscovery = discovery.mock.calls.at(-1).arguments
      assert.equal(String(lastDiscovery[0]), viaAgent ? `${local}/models` : "https://api.router.com/v1/models")
      assert.equal(lastDiscovery[1].headers.authorization, `Bearer ${expected}`)
      const requests = []
      const capture = async (url, init) => {
        requests.push({ url: String(url), headers: new Headers(init.headers) })
        return new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
          status: 400, headers: { "content-type": "application/json" },
        })
      }
      for (const model of provider.getModels()) {
        await provider.streamSimple(model, { messages: [{ role: "user", content: "hello", timestamp: Date.now() }] }, {
          apiKey: credential, fetch: capture, maxRetries: 0,
        }).result()
      }
      assert.equal(requests.length, 2)
      for (const request of requests) {
        assert.equal(new URL(request.url).origin, viaAgent ? "http://127.0.0.1:47317" : "https://api.router.com")
        assert.equal(request.headers.get("authorization"), `Bearer ${expected}`)
        assert.equal(request.headers.has("x-api-key"), false)
      }
    })
  }

  it("uses the same credential pairing for a cached background discovery", { timeout: 5000 }, async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const token = `ramp-local-${"a".repeat(64)}`
    process.env.RAMP_ROUTER_BASE_URL = "https://api.router.com/v1"
    writeFileSync(join(home, "auth.json"), JSON.stringify({ "ramp-router": { type: "api_key", key: token } }))
    writeFileSync(join(home, "ramp-router-config.json"), JSON.stringify({
      baseUrl: "http://127.0.0.1:47317/u/api.router.com/v1", localApiKey: token, usageApiKey: "real-key",
    }))
    const background = Promise.withResolvers()
    let discoveryCount = 0
    const discovery = mock.method(globalThis, "fetch", async (url, init) => {
      assert.equal(String(url), "http://127.0.0.1:47317/u/api.router.com/v1/models")
      assert.equal(init.headers.authorization, `Bearer ${token}`)
      if (++discoveryCount === 2) background.resolve()
      return new Response(JSON.stringify({ data: [{ id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") }] }))
    })
    await registerRouterProvider({ registerProvider() {} })
    await registerRouterProvider({ registerProvider() {} })
    await background.promise
    await new Promise((resolve) => setImmediate(resolve))
    assert.equal(discovery.mock.callCount(), 2)
  })

  it("uses a local token for discovery and the real key for dashboard calls", { timeout: 5000 }, async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const localKey = `ramp-local-${"a".repeat(64)}`
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: localKey },
    }))
    writeFileSync(join(home, "ramp-router-config.json"), JSON.stringify({
      baseUrl: "http://127.0.0.1:47317/u/api.router.com/v1",
      usageBaseUrl: "https://app.router.com",
      usageApiKey: "real-key",
      localApiKey: localKey,
    }))
    const dashboardSeen = Promise.withResolvers()
    const fetcher = mock.method(globalThis, "fetch", async (url, init) => {
      if (String(url).startsWith("http://127.0.0.1:")) {
        assert.equal(init.headers.authorization, `Bearer ${localKey}`)
        return new Response(JSON.stringify({ data: [{
          id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4"),
        }] }))
      }
      assert.equal(String(url), "https://app.router.com/self-service/coding-agent-settings")
      assert.equal(init.headers.authorization, "Bearer real-key")
      dashboardSeen.resolve()
      return new Response(JSON.stringify({ harnesses: {} }))
    })
    await registerRouterProvider({ registerProvider() {}, on() {}, setModel() {} })
    await dashboardSeen.promise
    assert.equal(fetcher.mock.callCount(), 2)
  })

  beforeEach(() => {
    // Most tests use synthetic Router IDs to exercise cache and credential
    // behavior. Make those IDs known to the mocked Pi host without weakening
    // the production catalog check or the explicit unknown-model tests below.
    const fixtureIDs = [
      "concurrent-model", "live-model", "current-model", "environment-model",
      "escaped-model", "first-model", "stale-model", "superseded-model",
      "audio-only", "second-model", "refreshed-model", "new-host-model",
    ]
    const createRuntime = ModelRuntime.create.bind(ModelRuntime)
    mock.method(ModelRuntime, "create", async (...args) => {
      const runtime = await createRuntime(...args)
      const getProvider = runtime.getProvider.bind(runtime)
      runtime.getProvider = (id) => {
        const native = getProvider(id)
        return id === "openai" && native
          ? { ...native, getModels: () => [
              ...native.getModels(),
              ...fixtureIDs.map((id) => ({ id, api: "openai-responses", compat: {} })),
            ] }
          : native
      }
      return runtime
    })

  })

  it("discovers models from Pi's stored credential during ordinary startup", async () => {
    const home = mkdtempSync(join(tmpdir(), "pi-home-"))
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    process.env.RAMP_ROUTER_API_KEY = "ambient-secret-must-not-win"
    process.env.PI_CODING_AGENT_DIR = home
    const fetcher = mock.method(globalThis, "fetch", async (_url, init) => {
      assert.deepEqual(init.headers, {
        authorization: "Bearer stored-secret",
        "user-agent": "ramp-cli-pi-provider",
        "X-Gateway-Client": "pi",
      })
      return new Response(
        JSON.stringify({
          object: "list",
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      )
    })
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider })

    assert.equal(fetcher.mock.callCount(), 1)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map((model) => model.id), ["gpt-5.4"])
  })

  it("does not replace an incompatible stored credential with an ambient key", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": {
          type: "oauth",
          access: "stored-oauth-access",
          refresh: "stored-oauth-refresh",
          expires: Date.now() + 60_000,
        },
      }),
    )
    process.env.RAMP_ROUTER_API_KEY = "ambient-secret-must-not-win"
    const fetcher = mock.method(globalThis, "fetch", async () => {
      throw new Error("ambient credential reached discovery")
    })
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider })

    assert.equal(fetcher.mock.callCount(), 0)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels(), [])
  })

  it("uses Pi's resolved stored credential templates", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    process.env.PI_PROVIDER_TEST_KEY = "resolved-secret"
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "$PI_PROVIDER_TEST_KEY" },
      }),
    )
    const fetcher = mock.method(globalThis, "fetch", async (_url, init) => {
      assert.equal(init.headers.authorization, "Bearer resolved-secret")
      return new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      )
    })
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider })

    assert.equal(fetcher.mock.callCount(), 1)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map((model) => model.id), ["gpt-5.4"])
  })

  it("restores the cached catalog without network access in offline mode", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    await registerRouterProvider({ registerProvider: mock.fn() })

    const cachePath = join(home, "ramp-router-model-cache.json")
    const cacheKeyPath = join(home, "ramp-router-model-cache-key")
    const cacheText = readFileSync(cachePath, "utf8")
    assert.equal(cacheText.includes("stored-secret"), false)
    assert.equal(statSync(cachePath).mode & 0o777, 0o600)
    assert.equal(statSync(cacheKeyPath).mode & 0o777, 0o600)

    process.env.PI_OFFLINE = "1"
    globalThis.fetch.mock.mockImplementation(async () => {
      throw new Error("offline launch attempted a network request")
    })
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    assert.equal(globalThis.fetch.mock.callCount(), 1)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map((model) => model.id), ["gpt-5.4"])
  })

  it("restores private cache files on Windows without POSIX mode checks", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    await registerRouterProvider({ registerProvider: mock.fn() })
    chmodSync(join(home, "ramp-router-model-cache.json"), 0o666)
    chmodSync(join(home, "ramp-router-model-cache-key"), 0o666)
    process.env.PI_OFFLINE = "1"

    const platform = Object.getOwnPropertyDescriptor(process, "platform")
    Object.defineProperty(process, "platform", { value: "win32" })
    try {
      const registerProvider = mock.fn()
      await registerRouterProvider({ registerProvider })
      assert.deepEqual(
        registerProvider.mock.calls[0].arguments[0].getModels().map((model) => model.id),
        ["gpt-5.4"],
      )
    } finally {
      Object.defineProperty(process, "platform", platform)
    }
  })

  it("rejects request-affecting or malformed fields in the private cache", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    await registerRouterProvider({ registerProvider: mock.fn() })

    const cachePath = join(home, "ramp-router-model-cache.json")
    const cache = JSON.parse(readFileSync(cachePath, "utf8"))
    cache.models[0].headers = { authorization: "Bearer injected" }
    cache.models[0].cost.input = "not-a-number"
    writeFileSync(cachePath, JSON.stringify(cache))
    process.env.PI_OFFLINE = "1"

    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels(), [])
  })

  it("does not follow or load an oversized private cache", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    await registerRouterProvider({ registerProvider: mock.fn() })

    const cachePath = join(home, "ramp-router-model-cache.json")
    const externalPath = join(home, "external-cache.json")
    writeFileSync(externalPath, readFileSync(cachePath), { mode: 0o600 })
    unlinkSync(cachePath)
    symlinkSync(externalPath, cachePath)
    process.env.PI_OFFLINE = "1"

    let registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    assert.deepEqual(
      registerProvider.mock.calls[0].arguments[0].getModels(),
      [],
    )

    unlinkSync(cachePath)
    writeFileSync(cachePath, Buffer.alloc(4 * 1024 * 1024 + 1), { mode: 0o600 })
    chmodSync(cachePath, 0o600)
    registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    assert.deepEqual(
      registerProvider.mock.calls[0].arguments[0].getModels(),
      [],
    )
    assert.equal(globalThis.fetch.mock.callCount(), 1)
  })

  it("rejects duplicate models and remapped reasoning efforts in the private cache", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    const reasoningMetadata = routerMetadata("gpt-5.4")
    reasoningMetadata.capabilities.reasoning.efforts = [
      { value: "none", description: "" },
      { value: "low", description: "" },
      { value: "max", description: "" },
    ]
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: reasoningMetadata,
            },
          ],
        }),
        { status: 200 },
      ),
    )
    await registerRouterProvider({ registerProvider: mock.fn() })

    const cachePath = join(home, "ramp-router-model-cache.json")
    const cache = JSON.parse(readFileSync(cachePath, "utf8"))
    cache.models[0].thinkingLevelMap.low = "max"
    cache.models.push(structuredClone(cache.models[0]))
    writeFileSync(cachePath, JSON.stringify(cache))
    process.env.PI_OFFLINE = "1"

    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels(), [])
  })

  it("keeps concurrent cache writers parseable and private", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )

    await Promise.all(
      Array.from({ length: 8 }, () =>
        registerRouterProvider({ registerProvider: mock.fn() }),
      ),
    )

    const cachePath = join(home, "ramp-router-model-cache.json")
    const cache = JSON.parse(readFileSync(cachePath, "utf8"))
    assert.equal(cache.models[0].id, "gpt-5.4")
    assert.equal(statSync(cachePath).mode & 0o777, 0o600)
    assert.equal(
      JSON.parse(readFileSync(join(home, "ramp-router-runtime-models.json"), "utf8"))
        .providers["ramp-router"].models.length,
      0,
    )
  })

  it("keeps live discovery usable when hard links are unavailable", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const realLinkSync = fs.linkSync
    fs.linkSync = () => {
      const error = new Error("hard links unavailable")
      error.code = "EINVAL"
      throw error
    }
    syncBuiltinESMExports()
    const registerProvider = mock.fn()
    try {
      await registerRouterProvider({ registerProvider })
    } finally {
      fs.linkSync = realLinkSync
      syncBuiltinESMExports()
    }

    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map((model) => model.id), ["gpt-5.4"])
    assert.equal(existsSync(join(home, "ramp-router-model-cache-key")), false)
    assert.equal(existsSync(join(home, "ramp-router-model-cache.json")), false)
  })

  it("adopts one complete cache identity across concurrent processes", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const winnerReady = join(home, "winner-ready")
    const loserReady = join(home, "loser-ready")
    const winnerPublished = join(home, "winner-published")
    const secret = "stored-secret"
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: secret },
      }),
    )

    const childScript = String.raw`
      const fs = require("node:fs");
      const { syncBuiltinESMExports } = require("node:module");
      const waitArray = new Int32Array(new SharedArrayBuffer(4));
      const waitFor = (path) => {
        const deadline = Date.now() + 15000;
        while (!fs.existsSync(path)) {
          if (Date.now() >= deadline) process.exit(3);
          Atomics.wait(waitArray, 0, 0, 5);
        }
      };
      const role = process.env.TEST_ROLE;
      const realLinkSync = fs.linkSync.bind(fs);
      fs.linkSync = (source, destination) => {
        if (role === "winner") {
          fs.writeFileSync(process.env.TEST_WINNER_READY, "");
          waitFor(process.env.TEST_LOSER_READY);
          realLinkSync(source, destination);
          fs.writeFileSync(process.env.TEST_WINNER_PUBLISHED, "");
          return;
        }
        fs.writeFileSync(process.env.TEST_LOSER_READY, "");
        waitFor(process.env.TEST_WINNER_PUBLISHED);
        realLinkSync(source, destination);
      };
      syncBuiltinESMExports();
      globalThis.fetch = async () => new Response(JSON.stringify({
        data: [{
          id: "gpt-5.4",
          owned_by: "openai",
          router: {
            schema_version: 1,
            request_name: "concurrent-model",
            display_name: "concurrent-model",
            listing: { order: 0 },
            limits: { context_window: 128000, max_output_tokens: 16384 },
            capabilities: {
              modalities: { input: ["text"], output: ["text"] },
              tools: { supported: true },
              reasoning: { efforts: [], default_effort: "" },
            },
          },
        }],
      }), { status: 200 });
      import(process.env.TEST_INDEX_URL).then(async ({ default: register }) => {
        let provider;
        await register({ registerProvider(value) { provider = value; } });
        const cache = JSON.parse(fs.readFileSync(process.env.TEST_CACHE_PATH, "utf8"));
        fs.writeFileSync(process.env.TEST_RESULT_PATH, JSON.stringify({
          models: provider.getModels().map(({ id }) => id),
          credentialIdentity: cache.credentialIdentity,
        }));
      }).catch(() => process.exit(4));
    `
    const indexUrl = new URL("../src/index.ts", import.meta.url).href
    const cachePath = join(home, "ramp-router-model-cache.json")
    const startChild = (role) => {
      const resultPath = join(home, `${role}-result.json`)
      const child = spawn(process.execPath, ["-e", childScript], {
        env: {
          PI_CODING_AGENT_DIR: home,
          RAMP_ROUTER_BASE_URL: "https://router.invalid/v1",
          TEST_ROLE: role,
          TEST_INDEX_URL: indexUrl,
          TEST_CACHE_PATH: cachePath,
          TEST_RESULT_PATH: resultPath,
          TEST_WINNER_READY: winnerReady,
          TEST_LOSER_READY: loserReady,
          TEST_WINNER_PUBLISHED: winnerPublished,
        },
        stdio: "ignore",
      })
      const done = new Promise((resolve, reject) => {
        const timer = setTimeout(() => {
          child.kill("SIGKILL")
          reject(new Error(`${role} cache publisher timed out`))
        }, 20000)
        child.once("error", (error) => {
          clearTimeout(timer)
          reject(error)
        })
        child.once("exit", (code) => {
          clearTimeout(timer)
          if (code === 0) resolve()
          else reject(new Error(`${role} cache publisher exited ${code}`))
        })
      })
      return { done, resultPath }
    }

    const winner = startChild("winner")
    const loser = startChild("loser")
    await Promise.all([winner.done, loser.done])

    const winnerResult = JSON.parse(readFileSync(winner.resultPath, "utf8"))
    const loserResult = JSON.parse(readFileSync(loser.resultPath, "utf8"))
    assert.deepEqual(winnerResult.models, ["gpt-5.4"])
    assert.deepEqual(loserResult.models, ["gpt-5.4"])
    assert.equal(
      winnerResult.credentialIdentity,
      loserResult.credentialIdentity,
    )
    assert.match(
      readFileSync(join(home, "ramp-router-model-cache-key"), "utf8"),
      /^[0-9a-f]{64}\n$/,
    )
    assert.equal(
      statSync(join(home, "ramp-router-model-cache-key")).mode & 0o777,
      0o600,
    )
    assert.deepEqual(
      JSON.parse(readFileSync(cachePath, "utf8")).models.map(({ id }) => id),
      ["gpt-5.4"],
    )
    assert.equal(
      fs.readdirSync(home).some(
        (name) => name.endsWith(".lock") || name.endsWith(".tmp"),
      ),
      false,
    )
  })

  it("does not repair a malformed cache identity winner", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const keyPath = join(home, "ramp-router-model-cache-key")
    const malformed = "not-a-private-cache-key\n"
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    writeFileSync(keyPath, malformed, { mode: 0o600 })
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "live-model",
              owned_by: "openai",
              router: routerMetadata("live-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map(({ id }) => id), ["live-model"])
    assert.equal(readFileSync(keyPath, "utf8"), malformed)
    assert.equal(existsSync(join(home, "ramp-router-model-cache.json")), false)
    assert.equal(
      fs.readdirSync(home).some(
        (name) => name.endsWith(".lock") || name.endsWith(".tmp"),
      ),
      false,
    )
  })

  it("does not restore a catalog cached for another Router endpoint", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    process.env.RAMP_ROUTER_BASE_URL = "https://first.example/v1"
    mock.method(globalThis, "fetch", async (url) =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: String(url).includes("first.example") ? "first-model" : "second-model",
              owned_by: "openai",
              router: routerMetadata(
                String(url).includes("first.example") ? "first-model" : "second-model",
              ),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    await registerRouterProvider({ registerProvider: mock.fn() })

    process.env.RAMP_ROUTER_BASE_URL = "https://second.example/v1"
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    assert.equal(globalThis.fetch.mock.callCount(), 2)
    assert.equal(
      globalThis.fetch.mock.calls[1].arguments[0],
      "https://second.example/v1/models",
    )
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(
      provider.getModels().map(({ id, baseUrl }) => ({ id, baseUrl })),
      [{ id: "second-model", baseUrl: "https://second.example/v1" }],
    )
  })

  it("keeps the full catalog callable and shows only the compact view and the default", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async (_url, init) => {
      const ids = init.headers["X-Gateway-Model-View"]
        ? ["compact-model"]
        : ["compact-model", "default-model", "full-model"]
      return new Response(
        JSON.stringify({
          data: ids.map((id) => ({ id, owned_by: "router", router: routerMetadata(id) })),
        }),
        { status: 200 },
      )
    })
    // A catalog cached without the compact view must not be restored for it.
    await registerRouterProvider({ registerProvider: mock.fn() })
    writeFileSync(
      join(home, "ramp-router-config.json"),
      JSON.stringify({ modelView: "compact" }),
    )
    writeFileSync(
      join(home, "settings.json"),
      JSON.stringify({ defaultProvider: "ramp-router", defaultModel: "default-model" }),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    assert.equal(globalThis.fetch.mock.callCount(), 3)
    const [provider] = registerProvider.mock.calls[0].arguments
    const models = provider.getModels()
    assert.deepEqual(models.map(({ id }) => id), ["compact-model", "default-model", "full-model"])
    assert.deepEqual(
      provider.filterModels(models, { type: "api_key", key: "stored-secret" }).map(({ id }) => id),
      ["compact-model", "default-model"],
    )
    // A later default change applies without rediscovery, as after a cached launch.
    writeFileSync(
      join(home, "settings.json"),
      JSON.stringify({ defaultProvider: "ramp-router", defaultModel: "full-model" }),
    )
    assert.deepEqual(
      provider.filterModels(models, { type: "api_key", key: "stored-secret" }).map(({ id }) => id),
      ["compact-model", "full-model"],
    )
  })

  it("does not restore a catalog cached for another Router credential", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const authPath = join(home, "auth.json")
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "first-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async (_url, init) => {
      const credential = init.headers.authorization.replace("Bearer ", "")
      const id = credential === "first-secret" ? "first-model" : "second-model"
      return new Response(
        JSON.stringify({
          data: [
            {
              id,
              owned_by: "openai",
              router: routerMetadata(id),
            },
          ],
        }),
        { status: 200 },
      )
    })
    await registerRouterProvider({ registerProvider: mock.fn() })

    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "second-secret" },
      }),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })

    assert.equal(globalThis.fetch.mock.callCount(), 2)
    assert.equal(
      globalThis.fetch.mock.calls[1].arguments[1].headers.authorization,
      "Bearer second-secret",
    )
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map((model) => model.id), [
      "second-model",
    ])
  })

  it("guards direct and retained-model requests with the active catalog credential", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "current-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "current-model",
              owned_by: "openai",
              router: routerMetadata("current-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments
    const [model] = provider.getModels()
    const context = { messages: [] }

    const fixedFailure = async (candidate, options, pattern) => {
      const result = await provider.streamSimple(candidate, context, options).result()
      assert.equal(result.stopReason, "error")
      assert.match(result.errorMessage, pattern)
      assert.doesNotMatch(result.errorMessage, /current-secret|other-secret/)
    }

    await fixedFailure(
      model,
      { apiKey: "other-secret" },
      /catalog does not match the active credential/,
    )
    await fixedFailure(
      { ...model, id: "retained-model" },
      { apiKey: "current-secret" },
      /model is not in the active catalog/,
    )
    model.id = "mutated-retained-model"
    await fixedFailure(
      model,
      { apiKey: "current-secret" },
      /model is not in the active catalog/,
    )
    assert.deepEqual(provider.getModels().map(({ id }) => id), [
      "current-model",
    ])
    for (const candidate of [
      { ...model, provider: "openai" },
      { ...model, id: "current-model", api: "anthropic-messages" },
      { ...model, baseUrl: "https://other.example/v1" },
    ]) {
      await fixedFailure(
        candidate,
        { apiKey: "current-secret" },
        /model does not match this provider/,
      )
    }
    for (const headers of [
      { Authorization: "Bearer current-secret" },
      { authorization: null },
      { AUTHORIZATION: "" },
      { "X-Api-Key": "other-secret" },
      { "CF-AIG-Authorization": "Bearer current-secret" },
      { "cf-aig-authorization": null },
    ]) {
      await fixedFailure(
        model,
        { apiKey: "current-secret", headers },
        /request authorization is ambiguous/,
      )
    }
    assert.equal(provider.fetchDeferred, undefined)
    assert.equal(provider.cancelDeferred, undefined)
  })

  it("routes Anthropic models through Messages and restores their API from cache", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    const discovery = mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({
      data: [
        {
          id: "claude-sonnet-4-6", owned_by: "anthropic",
          router: {
            ...routerMetadata("claude-sonnet-4-6"), surfaces: ["messages"],
            capabilities: {
              ...routerMetadata("claude-sonnet-4-6").capabilities,
              reasoning: { efforts: [{ value: "medium", description: "" }] },
            },
          },
        },
        { id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") },
      ],
    }), { status: 200 }))
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments
    const [claude, gpt] = provider.getModels()
    assert.equal(claude.api, "anthropic-messages")
    assert.equal(gpt.api, "openai-responses")
    assert.equal(claude.baseUrl, "https://api.router.com")
    assert.equal(gpt.baseUrl, "https://api.router.com/v1")

    const requests = []
    const capture = async (url, init) => {
      requests.push({ url: String(url), headers: new Headers(init.headers), body: JSON.parse(init.body) })
      return new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
        status: 400, headers: { "content-type": "application/json" },
      })
    }
    const context = { messages: [{ role: "user", content: [{ type: "text", text: "hello" }], timestamp: Date.now() }] }
    for (const model of [claude, gpt]) {
      await provider.streamSimple(model, context, {
        apiKey: "current-secret", fetch: capture, maxRetries: 0,
        ...(model === claude ? { reasoning: "medium" } : {}),
      }).result()
    }
    assert.equal(new URL(requests[0].url).pathname, "/v1/messages")
    assert.equal(requests[0].headers.get("authorization"), "Bearer current-secret")
    assert.equal(requests[0].headers.has("x-api-key"), false)
    assert.equal(requests[0].headers.get("user-agent"), "ramp-cli-pi-provider")
    assert.equal(requests[0].body.model, claude.id)
    assert.equal(requests[0].body.messages[0].content[0].text, "hello")
    assert.equal(requests[0].body.stream, true)
    assert.equal(requests[0].body.thinking.type, "adaptive")
    assert.equal(requests[0].body.output_config.effort, "medium")
    assert.equal("store" in requests[0].body, false)
    assert.equal(new URL(requests[1].url).pathname, "/v1/responses")
    assert.equal(requests[1].body.store, false)

    process.env.PI_OFFLINE = "1"
    discovery.mock.mockImplementation(async () => { throw new Error("offline discovery") })
    const restored = mock.fn()
    await registerRouterProvider({ registerProvider: restored })
    assert.deepEqual(restored.mock.calls[0].arguments[0].getModels().map(({ api }) => api), [
      "anthropic-messages", "openai-responses",
    ])
    assert.equal(restored.mock.calls[0].arguments[0].getModels()[0].baseUrl, claude.baseUrl)

    const blocked = async (model, options, pattern) => {
      const result = await provider.streamSimple(model, context, {
        apiKey: "current-secret", fetch: capture, maxRetries: 0, ...options,
      }).result()
      assert.equal(result.stopReason, "error")
      assert.match(result.errorMessage, pattern)
    }
    await blocked({ ...claude, api: "openai-responses" }, {}, /model does not match this provider/)
    await blocked(claude, { onPayload: (payload) => ({ ...payload, model: gpt.id }) }, /request model is not in the active catalog/)
    await blocked(claude, { onPayload: (payload) => ({ ...payload, store: true }) }, /payload violates provider invariants/)
    await blocked(claude, { headers: { "x-api-key": "other-secret" } }, /request authorization is ambiguous/)
    assert.equal(requests.length, 2)
  })

  it("uses Pi's cached catalog updates for selection and native request metadata", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const runtime = await ModelRuntime.create({
      modelsPath: null, refreshOnCreate: false, allowModelNetwork: false,
    })
    const id = "claude-cached-catalog-fixture"
    const native = {
      ...runtime.getProvider("anthropic").getModels()[0],
      id,
      compat: { forceAdaptiveThinking: true },
      promptCache: { short: 300, long: 3600 },
    }
    const terra = {
      ...runtime.getProvider("openai").getModels()[0],
      id: "gpt-6.1-terra",
      promptCache: { short: 600 },
    }
    writeFileSync(join(home, "models-store.json"), JSON.stringify({
      anthropic: { models: [native], lastModified: 8640000000000000 },
      openai: { models: [terra], lastModified: 8640000000000000 },
    }))
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    // User overrides must not become native support or compatibility authority.
    writeFileSync(join(home, "models.json"), JSON.stringify({
      providers: { anthropic: { models: [{ id: "claude-user-only-fixture" }] } },
    }))
    const fetcher = mock.method(globalThis, "fetch", async (url) => {
      assert.equal(String(url), "http://localhost:8002/v1/models")
      return new Response(JSON.stringify({ data: [id, terra.id, "claude-user-only-fixture"].map((modelID) => ({
        id: modelID, owned_by: modelID === terra.id ? "openai" : "anthropic", router: {
          ...routerMetadata(modelID),
          capabilities: {
            ...routerMetadata(modelID).capabilities,
            reasoning: { efforts: [{ value: "high", description: "" }] },
          },
        },
      })) }), { status: 200 })
    })
    process.env.RAMP_ROUTER_BASE_URL = "http://localhost:8002/v1"
    const registered = mock.fn()
    await registerRouterProvider({ registerProvider: registered })
    const [provider] = registered.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map((model) => model.id), [id, terra.id, "claude-user-only-fixture"])
    const [model, terraModel, userOnly] = provider.getModels()
    // User overrides aren't native authority, so this model counts as unknown
    // and is assumed to need adaptive thinking.
    assert.equal(userOnly.compat?.forceAdaptiveThinking, true)
    assert.deepEqual(model.promptCache, native.promptCache)
    assert.deepEqual(terraModel.promptCache, terra.promptCache)
    assert.equal(fetcher.mock.calls.length, 1)
    const requests = []
    await provider.streamSimple(model, {
      messages: [{ role: "user", content: [{ type: "text", text: "hello" }], timestamp: Date.now() }],
    }, {
      apiKey: "current-secret", reasoning: "high", maxRetries: 0,
      fetch: async (_url, init) => {
        requests.push(JSON.parse(init.body))
        return new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
          status: 400, headers: { "content-type": "application/json" },
        })
      },
    }).result()
    assert.equal(requests[0].thinking.type, "adaptive")
    assert.equal(requests[0].model, id)
  })

  it("lists Anthropic models missing from Pi's native catalog and upgrades them once Pi adds it", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({
      data: [{
        id: "claude-unreleased-fixture", owned_by: "anthropic",
        router: {
          ...routerMetadata("claude-unreleased-fixture"), surfaces: ["messages"],
          capabilities: {
            ...routerMetadata("claude-unreleased-fixture").capabilities,
            reasoning: { efforts: [
              { value: "none", description: "" },
              { value: "high", description: "" },
            ] },
          },
        },
      }],
    }), { status: 200 }))
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels().map(({ id }) => id), ["claude-unreleased-fixture"])
    const [cached] = JSON.parse(readFileSync(join(home, "ramp-router-model-cache.json"), "utf8")).models
    assert.equal(cached.id, "claude-unreleased-fixture")
    assert.deepEqual(provider.filterModels([cached], { type: "api_key", key: "current-secret" }), [cached])

    const requests = []
    const capture = async (_url, init) => {
      requests.push(JSON.parse(init.body))
      return new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
        status: 400, headers: { "content-type": "application/json" },
      })
    }
    const context = { messages: [{ role: "user", content: [{ type: "text", text: "hello" }], timestamp: Date.now() }] }
    await provider.streamSimple(cached, context, {
      apiKey: "current-secret", fetch: capture, maxRetries: 0, reasoning: "high",
    }).result()
    assert.equal(requests.length, 1)
    assert.equal(requests[0].model, "claude-unreleased-fixture")
    requests.length = 0

    // A host upgrade then supplies native model metadata, even offline.
    const createRuntime = ModelRuntime.create.bind(ModelRuntime)
    mock.method(ModelRuntime, "create", async (options) => {
      const runtime = await createRuntime(options)
      const getProvider = runtime.getProvider.bind(runtime)
      runtime.getProvider = (id) => {
        const native = getProvider(id)
        return id === "anthropic" && native
          ? { ...native, getModels: () => [...native.getModels(), {
              id: "claude-unreleased-fixture", api: "anthropic-messages",
              compat: { forceAdaptiveThinking: true },
            }] }
          : native
      }
      return runtime
    })
    process.env.PI_OFFLINE = "1"
    const updated = mock.fn()
    await registerRouterProvider({ registerProvider: updated })
    const [updatedProvider] = updated.mock.calls[0].arguments
    const [model] = updatedProvider.getModels()
    assert.equal(model.id, "claude-unreleased-fixture")
    assert.deepEqual(updatedProvider.filterModels([model], { type: "api_key", key: "current-secret" }), [model])
    await updatedProvider.streamSimple(model, context, {
      apiKey: "current-secret", fetch: capture, maxRetries: 0, reasoning: "high",
    }).result()
    assert.equal(requests[0].thinking.type, "adaptive")
    assert.equal(requests[0].output_config.effort, "high")
  })

  it("keeps Claude Opus 5.5 on adaptive thinking whatever the host's compat says", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({
      data: [{
        id: "claude-opus-5-5", owned_by: "anthropic",
        router: {
          ...routerMetadata("claude-opus-5-5"), surfaces: ["messages"],
          capabilities: {
            ...routerMetadata("claude-opus-5-5").capabilities,
            reasoning: { efforts: [
              { value: "none", description: "" },
              { value: "high", description: "" },
            ] },
          },
        },
      }],
    }), { status: 200 }))
    // List the model natively but without compat, so only the provider's
    // own override can select adaptive thinking.
    const createRuntime = ModelRuntime.create.bind(ModelRuntime)
    mock.method(ModelRuntime, "create", async (options) => {
      const runtime = await createRuntime(options)
      const getProvider = runtime.getProvider.bind(runtime)
      runtime.getProvider = (id) => {
        const native = getProvider(id)
        return id === "anthropic" && native
          ? { ...native, getModels: () => [
              ...native.getModels().filter((model) => model.id !== "claude-opus-5-5"),
              { id: "claude-opus-5-5", api: "anthropic-messages" },
            ] }
          : native
      }
      return runtime
    })
    const registered = mock.fn()
    await registerRouterProvider({ registerProvider: registered })
    const [provider] = registered.mock.calls[0].arguments
    const [model] = provider.getModels()
    assert.equal(model.id, "claude-opus-5-5")

    const requests = []
    const capture = async (_url, init) => {
      requests.push(JSON.parse(init.body))
      return new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
        status: 400, headers: { "content-type": "application/json" },
      })
    }
    const context = { messages: [{ role: "user", content: [{ type: "text", text: "hello" }], timestamp: Date.now() }] }
    await provider.streamSimple(model, context, {
      apiKey: "current-secret", fetch: capture, maxRetries: 0, reasoning: "high",
    }).result()
    assert.equal(requests[0].thinking.type, "adaptive")
    assert.equal(requests[0].output_config.effort, "high")
  })

  it("lists OpenAI and Router-only Responses models missing from Pi's native catalog", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    mock.method(globalThis, "fetch", async () => new Response(JSON.stringify({ data: [
      { id: "unlisted-openai-model", owned_by: "openai", router: routerMetadata("unlisted-openai-model") },
      { id: "router-only-model", owned_by: "xai", router: routerMetadata("router-only-model") },
      // No Pi release lists this ID, though the Responses adapter has a
      // request-format fallback for its family.
      { id: "gpt-99-fixture", owned_by: "openai", router: routerMetadata("gpt-99-fixture") },
    ] }), { status: 200 }))
    const registered = mock.fn()
    await registerRouterProvider({ registerProvider: registered })
    const [provider] = registered.mock.calls[0].arguments
    const allIDs = ["unlisted-openai-model", "router-only-model", "gpt-99-fixture"]
    assert.deepEqual(provider.getModels().map(({ id }) => id), allIDs)
    const cached = JSON.parse(readFileSync(join(home, "ramp-router-model-cache.json"), "utf8")).models
    assert.deepEqual(cached.map(({ routerOwner }) => routerOwner), ["openai", "other", "openai"])
    assert.deepEqual(provider.filterModels(cached, { type: "api_key", key: "current-secret" }).map(({ id }) => id), allIDs)
    // Pi's models.json composer rebuilds definitions from a fixed field list;
    // it does not preserve the private owner marker on either candidate.
    const [composedOpenAI, composedRouterOnly] = cached.map(({ routerOwner, ...model }) => model)
    assert.deepEqual(provider.filterModels([composedOpenAI, composedRouterOnly], {
      type: "api_key", key: "current-secret",
    }), [composedOpenAI, composedRouterOnly])
    assert.deepEqual(provider.filterModels([
      { ...composedRouterOnly, api: "anthropic-messages" },
      { ...composedRouterOnly, id: "unknown-model" },
    ], { type: "api_key", key: "current-secret" }), [])
    const capture = mock.fn(async () => new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
      status: 400, headers: { "content-type": "application/json" },
    }))
    await provider.streamSimple(composedRouterOnly, { messages: [] }, {
      apiKey: "current-secret", fetch: capture, maxRetries: 0,
    }).result()
    assert.equal(capture.mock.callCount(), 1)

    const createRuntime = ModelRuntime.create.bind(ModelRuntime)
    mock.method(ModelRuntime, "create", async (...args) => {
      const runtime = await createRuntime(...args)
      const getProvider = runtime.getProvider.bind(runtime)
      runtime.getProvider = (id) => {
        const native = getProvider(id)
        return id === "openai" && native
          ? { ...native, getModels: () => [...native.getModels(), {
              id: "unlisted-openai-model", api: "openai-responses", compat: { supportsStrictMode: true },
            }] }
          : native
      }
      return runtime
    })
    process.env.PI_OFFLINE = "1"
    const updated = mock.fn()
    await registerRouterProvider({ registerProvider: updated })
    const [updatedProvider] = updated.mock.calls[0].arguments
    assert.deepEqual(updatedProvider.getModels().map(({ id }) => id), allIDs)
    await updatedProvider.streamSimple(updatedProvider.getModels()[0], { messages: [] }, {
      apiKey: "current-secret", fetch: capture, maxRetries: 0,
      onPayload: (payload, requestModel) => {
        assert.equal(requestModel.compat.supportsStrictMode, true)
        return payload
      },
    }).result()
    assert.equal(capture.mock.callCount(), 2)
  })

  it("guards the final Responses payload after sampling and extension transforms", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "current-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "current-model",
              owned_by: "openai",
              router: routerMetadata("current-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments
    const [model] = provider.getModels()
    const context = { messages: [] }

    const blockedFetch = mock.fn(async () => {
      throw new Error("the guarded request must not reach fetch")
    })
    const blocked = async (options, pattern) => {
      const result = await provider.streamSimple(model, context, {
        apiKey: "current-secret",
        fetch: blockedFetch,
        maxRetries: 0,
        ...options,
      }).result()
      assert.equal(result.stopReason, "error")
      assert.match(result.errorMessage, pattern)
      assert.doesNotMatch(result.errorMessage, /current-secret|uncatalogued/)
    }

    await blocked(
      { samplingParams: { model: "uncatalogued-model" } },
      /request model is not in the active catalog/,
    )
    await blocked(
      { samplingParams: { store: true } },
      /payload violates provider invariants/,
    )
    await blocked(
      {
        onPayload: (payload) => {
          payload.model = "uncatalogued-model"
        },
      },
      /request model is not in the active catalog/,
    )
    await blocked(
      {
        onPayload: (payload) => ({
          ...payload,
          model: "uncatalogued-model",
        }),
      },
      /request model is not in the active catalog/,
    )
    await blocked(
      {
        onPayload: (payload, requestModel) => {
          requestModel.id = "uncatalogued-model"
          payload.model = "uncatalogued-model"
        },
      },
      /request model is not in the active catalog/,
    )
    await blocked(
      { onPayload: () => null },
      /request model is not in the active catalog/,
    )
    assert.equal(blockedFetch.mock.callCount(), 0)

    let outbound
    const captureFetch = mock.fn(async (_url, init) => {
      outbound = JSON.parse(init.body)
      return new Response(
        JSON.stringify({ error: { message: "fixture stop" } }),
        { status: 400, headers: { "content-type": "application/json" } },
      )
    })
    const tunedModel = {
      ...model,
      name: "Locally tuned model",
      reasoning: true,
      thinkingLevelMap: { off: "none", high: "high" },
      input: ["text", "image"],
      cost: {
        input: 1,
        output: 2,
        cacheRead: 3,
        cacheWrite: 4,
      },
      contextWindow: 64_000,
      promptCache: { short: 120 },
      maxTokens: 4_096,
      samplingParams: { temperature: 0.25 },
      compat: {
        supportsDeveloperRole: false,
        supportsStrictMode: true,
      },
    }
    let observedRequestModel
    await provider.streamSimple(tunedModel, context, {
      apiKey: "current-secret",
      fetch: captureFetch,
      maxRetries: 0,
      onPayload: (payload, requestModel) => {
        observedRequestModel = structuredClone(requestModel)
        return { ...payload, metadata: { fixture: true } }
      },
    }).result()

    assert.equal(captureFetch.mock.callCount(), 1)
    assert.equal(outbound.model, "current-model")
    assert.equal(outbound.store, false)
    assert.equal(outbound.stream, true)
    assert.equal(outbound.temperature, 0.25)
    assert.deepEqual(outbound.metadata, { fixture: true })
    assert.deepEqual(observedRequestModel, tunedModel)
    assert.deepEqual(provider.getModels().map(({ id }) => id), [
      "current-model",
    ])
  })

  it("snapshots request headers before asynchronous Responses dispatch", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "current-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "current-model",
              owned_by: "openai",
              router: routerMetadata("current-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments
    const [model] = provider.getModels()
    const context = { messages: [] }

    const outboundAuthorizations = []
    const captureFetch = mock.fn(async (_url, init) => {
      const headers = new Headers(init.headers)
      outboundAuthorizations.push(headers.get("authorization"))
      return new Response(
        JSON.stringify({ error: { message: "fixture stop" } }),
        { status: 400, headers: { "content-type": "application/json" } },
      )
    })
    const retainedHeaders = {}
    await provider.streamSimple(model, context, {
      apiKey: "current-secret",
      headers: retainedHeaders,
      fetch: captureFetch,
      maxRetries: 0,
      onPayload: (payload) => {
        retainedHeaders.Authorization = "Bearer late-secret"
        return payload
      },
    }).result()

    let ownKeyReads = 0
    const statefulHeaders = new Proxy({}, {
      ownKeys: () => {
        ownKeyReads += 1
        return ownKeyReads === 1 ? [] : ["Authorization"]
      },
      getOwnPropertyDescriptor: () => ({
        configurable: true,
        enumerable: true,
      }),
      get: () => "Bearer proxy-secret",
    })
    await provider.streamSimple(model, context, {
      apiKey: "current-secret",
      headers: statefulHeaders,
      fetch: captureFetch,
      maxRetries: 0,
    }).result()

    assert.equal(captureFetch.mock.callCount(), 2)
    assert.deepEqual(outboundAuthorizations, [
      "Bearer current-secret",
      "Bearer current-secret",
    ])
    assert.equal(ownKeyReads, 1)
  })

  it("filters catalogs with Pi's exact effective credential", async () => {
    process.env.RAMP_ROUTER_API_KEY = "environment-secret"
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "environment-model",
              owned_by: "openai",
              router: routerMetadata("environment-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments

    assert.deepEqual(
      provider.filterModels(provider.getModels(), undefined).map(({ id }) => id),
      ["environment-model"],
    )
    assert.deepEqual(
      provider.filterModels(provider.getModels(), {
        type: "api_key",
        key: "other-secret",
      }),
      [],
    )
  })

  it("accepts a resolved effective credential that begins with an exclamation", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "$!opaque-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "escaped-model",
              owned_by: "openai",
              router: routerMetadata("escaped-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments

    assert.deepEqual(
      provider.filterModels(provider.getModels(), {
        type: "api_key",
        key: "!opaque-secret",
      }).map(({ id }) => id),
      ["escaped-model"],
    )
    let updated = false
    await provider.refreshModels({
      credential: { type: "api_key", key: "!opaque-secret" },
      stored: undefined,
      allowNetwork: false,
      signal: new AbortController().signal,
      publish: async ({ update }) => {
        update?.()
        updated = true
        return true
      },
    })
    assert.equal(updated, true)
    assert.deepEqual(provider.getModels().map(({ id }) => id), [
      "escaped-model",
    ])
  })

  it("publishes a background catalog scoped by credential-local template env", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const cachePath = join(home, "ramp-router-model-cache.json")
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": {
          type: "api_key",
          key: "$LOCAL_ROUTER_KEY",
          env: { LOCAL_ROUTER_KEY: "credential-secret" },
        },
      }),
    )
    let requestCount = 0
    mock.method(globalThis, "fetch", async () => {
      requestCount += 1
      const id = requestCount === 1 ? "cached-model" : "refreshed-model"
      return new Response(
        JSON.stringify({
          data: [
            { id, owned_by: "openai", router: routerMetadata(id) },
          ],
        }),
        { status: 200 },
      )
    })
    await registerRouterProvider({ registerProvider: mock.fn() })

    const realRenameSync = fs.renameSync
    let markBackgroundCached
    const backgroundCached = new Promise((resolve) => {
      markBackgroundCached = resolve
    })
    fs.renameSync = (source, destination) => {
      const result = realRenameSync(source, destination)
      if (destination === cachePath) markBackgroundCached()
      return result
    }
    syncBuiltinESMExports()
    try {
      const registerProvider = mock.fn()
      await registerRouterProvider({ registerProvider })
      const [provider] = registerProvider.mock.calls[0].arguments
      await backgroundCached

      assert.deepEqual(provider.getModels().map(({ id }) => id), [
        "refreshed-model",
      ])
      assert.deepEqual(
        JSON.parse(readFileSync(cachePath, "utf8")).models.map(({ id }) => id),
        ["refreshed-model"],
      )
      assert.deepEqual(
        provider.filterModels(provider.getModels(), {
          type: "api_key",
          key: "credential-secret",
        }).map(({ id }) => id),
        ["refreshed-model"],
      )
    } finally {
      fs.renameSync = realRenameSync
      syncBuiltinESMExports()
    }
  })

  it("does not publish a background catalog after the credential changes", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const authPath = join(home, "auth.json")
    let authResolutionCount = 0
    let finishAuthRecheck
    const authRechecked = new Promise((resolve) => {
      finishAuthRecheck = resolve
    })
    const realCreate = ModelRuntime.create.bind(ModelRuntime)
    mock.method(ModelRuntime, "create", async (...args) => {
      const runtime = await realCreate(...args)
      const realGetAuth = runtime.getAuth.bind(runtime)
      runtime.getAuth = async (...getAuthArgs) => {
        const result = await realGetAuth(...getAuthArgs)
        authResolutionCount += 1
        if (authResolutionCount === 3) finishAuthRecheck()
        return result
      }
      return runtime
    })
    process.env.PI_PROVIDER_TEST_KEY = "first-secret"
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "$PI_PROVIDER_TEST_KEY" },
      }),
    )
    let finishRefresh
    let requestCount = 0
    mock.method(globalThis, "fetch", async () => {
      requestCount += 1
      if (requestCount > 1) {
        await new Promise((resolve) => {
          finishRefresh = resolve
        })
      }
      return new Response(
        JSON.stringify({
          data: [
            {
              id: requestCount === 1 ? "cached-model" : "refreshed-model",
              owned_by: "openai",
              router: routerMetadata(
                requestCount === 1 ? "cached-model" : "refreshed-model",
              ),
            },
          ],
        }),
        { status: 200 },
      )
    })
    await registerRouterProvider({ registerProvider: mock.fn() })

    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    assert.equal(typeof finishRefresh, "function")
    const cachePath = join(home, "ramp-router-model-cache.json")
    const cacheBeforeRefresh = readFileSync(cachePath, "utf8")
    process.env.PI_PROVIDER_TEST_KEY = "second-secret"
    finishRefresh()
    await authRechecked

    assert.equal(registerProvider.mock.callCount(), 1)
    assert.equal(readFileSync(cachePath, "utf8"), cacheBeforeRefresh)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(
      provider.filterModels(provider.getModels(), {
        type: "api_key",
        key: "second-secret",
      }),
      [],
    )
  })

  it("publishes a refreshed live catalog when background cache persistence fails", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const cachePath = join(home, "ramp-router-model-cache.json")
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
      }),
    )
    let requestCount = 0
    mock.method(globalThis, "fetch", async () => {
      requestCount += 1
      const id = requestCount === 1 ? "cached-model" : "refreshed-model"
      return new Response(
        JSON.stringify({
          data: [
            { id, owned_by: "openai", router: routerMetadata(id) },
          ],
        }),
        { status: 200 },
      )
    })
    await registerRouterProvider({ registerProvider: mock.fn() })
    const cacheBeforeRefresh = readFileSync(cachePath, "utf8")

    const realRenameSync = fs.renameSync
    let markCacheWriteAttempted
    const cacheWriteAttempted = new Promise((resolve) => {
      markCacheWriteAttempted = resolve
    })
    fs.renameSync = (source, destination) => {
      if (destination === cachePath) {
        markCacheWriteAttempted()
        throw Object.assign(new Error("simulated cache write failure"), {
          code: "EACCES",
        })
      }
      return realRenameSync(source, destination)
    }
    syncBuiltinESMExports()

    try {
      const registerProvider = mock.fn()
      let sessionStart
      await registerRouterProvider({
        registerProvider,
        on: (event, handler) => {
          if (event === "session_start") sessionStart = handler
        },
      })
      const [provider] = registerProvider.mock.calls[0].arguments
      let markSnapshotRefreshed
      const snapshotRefreshed = new Promise((resolve) => {
        markSnapshotRefreshed = resolve
      })
      const refresh = mock.fn(async (options) => {
        assert.deepEqual(options, {
          providers: ["ramp-router"],
          allowNetwork: false,
        })
        markSnapshotRefreshed()
      })
      sessionStart(
        { type: "session_start", reason: "startup" },
        { modelRegistry: { refresh } },
      )
      await cacheWriteAttempted
      await snapshotRefreshed

      assert.deepEqual(provider.getModels().map((model) => model.id), [
        "refreshed-model",
      ])
      assert.equal(readFileSync(cachePath, "utf8"), cacheBeforeRefresh)
      assert.equal(registerProvider.mock.callCount(), 1)
      assert.equal(refresh.mock.callCount(), 1)
    } finally {
      fs.renameSync = realRenameSync
      syncBuiltinESMExports()
    }
  })

  it("does not let startup refresh overwrite a newer host refresh", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    let authResolutionCount = 0
    let finishBackgroundAuth
    let markBackgroundAuthStarted
    const backgroundAuthStarted = new Promise((resolve) => {
      markBackgroundAuthStarted = resolve
    })
    const realCreate = ModelRuntime.create.bind(ModelRuntime)
    mock.method(ModelRuntime, "create", async (...args) => {
      const runtime = await realCreate(...args)
      const realGetAuth = runtime.getAuth.bind(runtime)
      runtime.getAuth = async (...getAuthArgs) => {
        authResolutionCount += 1
        if (authResolutionCount === 4) {
          markBackgroundAuthStarted()
          await new Promise((resolve) => {
            finishBackgroundAuth = resolve
          })
        }
        return realGetAuth(...getAuthArgs)
      }
      return runtime
    })
    process.env.PI_PROVIDER_TEST_KEY = "stored-secret"
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "$PI_PROVIDER_TEST_KEY" },
      }),
    )
    let requestCount = 0
    mock.method(globalThis, "fetch", async () => {
      requestCount += 1
      const id = requestCount === 1
        ? "cached-model"
        : requestCount === 2
          ? "stale-background-model"
          : "new-host-model"
      return new Response(
        JSON.stringify({
          data: [
            { id, owned_by: "openai", router: routerMetadata(id) },
          ],
        }),
        { status: 200 },
      )
    })
    await registerRouterProvider({ registerProvider: mock.fn() })

    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const provider = registerProvider.mock.calls[0].arguments[0]
    await backgroundAuthStarted
    await provider.refreshModels({
      credential: { type: "api_key", key: "stored-secret" },
      allowNetwork: true,
      signal: new AbortController().signal,
      publish: async ({ update }) => {
        update?.()
        return true
      },
    })
    assert.equal(typeof finishBackgroundAuth, "function")
    finishBackgroundAuth()
    await new Promise((resolve) => setImmediate(resolve))

    assert.equal(registerProvider.mock.callCount(), 1)
    assert.deepEqual(provider.getModels().map((model) => model.id), [
      "new-host-model",
    ])
    assert.deepEqual(
      JSON.parse(
        readFileSync(join(home, "ramp-router-model-cache.json"), "utf8"),
      ).models.map((model) => model.id),
      ["new-host-model"],
    )
  })

  it("does not publish a host catalog after stored auth changes", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const authPath = join(home, "auth.json")
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "first-secret" },
      }),
    )
    let finishRefresh
    let markRefreshStarted
    const refreshStarted = new Promise((resolve) => {
      markRefreshStarted = resolve
    })
    let requestCount = 0
    mock.method(globalThis, "fetch", async () => {
      requestCount += 1
      if (requestCount === 2) {
        markRefreshStarted()
        await new Promise((resolve) => {
          finishRefresh = resolve
        })
      }
      const id = requestCount === 1 ? "first-model" : "stale-model"
      return new Response(
        JSON.stringify({
          data: [{ id, owned_by: "openai", router: routerMetadata(id) }],
        }),
        { status: 200 },
      )
    })
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments
    const cachePath = join(home, "ramp-router-model-cache.json")
    const cacheBeforeRefresh = readFileSync(cachePath, "utf8")
    let updated = false
    const refresh = provider.refreshModels({
      // Pi's real online phase always passes the resolved stored/environment
      // credential, rather than leaving this undefined.
      credential: { type: "api_key", key: "first-secret" },
      allowNetwork: true,
      signal: new AbortController().signal,
      publish: async ({ update }) => {
        update?.()
        updated = updated || Boolean(update)
        return true
      },
    })
    await refreshStarted
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "second-secret" },
      }),
    )
    finishRefresh()
    await refresh

    assert.equal(updated, true)
    assert.notEqual(readFileSync(cachePath, "utf8"), cacheBeforeRefresh)
    assert.deepEqual(
      provider.filterModels(provider.getModels(), {
        type: "api_key",
        key: "second-secret",
      }),
      [],
    )
    const request = await provider.streamSimple(
      provider.getModels()[0],
      { messages: [] },
      { apiKey: "second-secret" },
    ).result()
    assert.equal(request.stopReason, "error")
    assert.match(
      request.errorMessage,
      /catalog does not match the active credential/,
    )
  })

  it("does not misclassify a stale stored credential as a runtime override", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const authPath = join(home, "auth.json")
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "first-secret" },
      }),
    )
    mock.method(globalThis, "fetch", async (_url, init) => {
      const id = init.headers.authorization === "Bearer first-secret"
        ? "first-model"
        : "second-model"
      return new Response(
        JSON.stringify({
          data: [{ id, owned_by: "openai", router: routerMetadata(id) }],
        }),
        { status: 200 },
      )
    })
    const registerProvider = mock.fn()
    await registerRouterProvider({ registerProvider })
    const [provider] = registerProvider.mock.calls[0].arguments

    // Pi read A, then an external configure wrote B before Pi's offline phase.
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "second-secret" },
      }),
    )
    const signal = new AbortController().signal
    const publish = async ({ update }) => {
      update?.()
      return true
    }
    await provider.refreshModels({
      credential: { type: "api_key", key: "first-secret" },
      allowNetwork: false,
      signal,
      publish,
    })
    await provider.refreshModels({
      credential: { type: "api_key", key: "first-secret" },
      allowNetwork: true,
      signal,
      publish,
    })

    assert.deepEqual(
      provider.filterModels(provider.getModels(), {
        type: "api_key",
        key: "second-secret",
      }),
      [],
    )
    assert.equal(
      JSON.parse(
        readFileSync(join(home, "ramp-router-model-cache.json"), "utf8"),
      ).models[0].id,
      "first-model",
    )
  })

  it("does not publish an initial catalog after the credential changes", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const authPath = join(home, "auth.json")
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "first-secret" },
      }),
    )
    let finishDiscovery
    let markDiscoveryStarted
    const discoveryStarted = new Promise((resolve) => {
      markDiscoveryStarted = resolve
    })
    mock.method(globalThis, "fetch", async () => {
      markDiscoveryStarted()
      await new Promise((resolve) => {
        finishDiscovery = resolve
      })
      return new Response(
        JSON.stringify({
          data: [
            {
              id: "first-model",
              owned_by: "openai",
              router: routerMetadata("first-model"),
            },
          ],
        }),
        { status: 200 },
      )
    })
    const registerProvider = mock.fn()
    const registration = registerRouterProvider({ registerProvider })
    await discoveryStarted
    assert.equal(typeof finishDiscovery, "function")

    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "second-secret" },
      }),
    )
    finishDiscovery()
    await registration

    assert.equal(registerProvider.mock.callCount(), 1)
    assert.deepEqual(registerProvider.mock.calls[0].arguments[0].getModels(), [])
    assert.equal(existsSync(join(home, "ramp-router-model-cache.json")), false)
  })

  it("does not resolve or refresh another configured provider", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const marker = join(home, "unrelated-provider-was-resolved")
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "stored-secret" },
        unrelated: { type: "api_key", key: `!touch ${marker}` },
      }),
    )
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "gpt-5.4",
              owned_by: "openai",
              router: routerMetadata("gpt-5.4"),
            },
          ],
        }),
        { status: 200 },
      ),
    )

    await registerRouterProvider({ registerProvider: mock.fn() })

    assert.equal(existsSync(marker), false)
  })

  it("ignores Pi's unscoped provider cache during host registration", async () => {
    process.env.RAMP_ROUTER_API_KEY = "current-secret"
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "current-model",
              owned_by: "openai",
              router: routerMetadata("current-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    let provider
    await registerRouterProvider({
      registerProvider: (candidate) => {
        provider = candidate
      },
    })

    const publications = []
    await provider.refreshModels({
      credential: { type: "api_key", key: "current-secret" },
      stored: {
        models: [
          {
            id: "stale-model",
            name: "stale-model",
            provider: "ramp-router",
            api: "openai-responses",
            baseUrl: "https://old-router.example/v1",
            reasoning: false,
            input: ["text"],
            cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
            contextWindow: 1,
            maxTokens: 1,
          },
        ],
      },
      allowNetwork: false,
      signal: new AbortController().signal,
      publish: async (publication) => {
        publications.push(publication.persist)
        publication.update?.()
        return true
      },
    })

    assert.deepEqual(publications, [null])
    assert.deepEqual(provider.getModels().map((model) => model.id), [
      "current-model",
    ])
  })

  it("ignores and removes Pi's legacy store through the real host lifecycle", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const authPath = join(home, "auth.json")
    const modelsPath = join(home, "host-models.json")
    const modelsStorePath = join(home, "models-store.json")
    writeFileSync(
      authPath,
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "current-secret" },
      }),
    )
    writeFileSync(modelsPath, JSON.stringify({ providers: {} }))
    writeFileSync(
      modelsStorePath,
      JSON.stringify({
        "ramp-router": {
          models: [
            {
              id: "stale-model",
              name: "stale-model",
              provider: "ramp-router",
              api: "openai-responses",
              baseUrl: "https://old-router.example/v1",
              reasoning: false,
              input: ["text"],
              cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
              contextWindow: 1,
              maxTokens: 1,
            },
          ],
        },
      }),
    )
    mock.method(globalThis, "fetch", async (_url, init) => {
      const id = init.headers.authorization === "Bearer second-secret"
        ? "second-model"
        : "current-model"
      return new Response(
        JSON.stringify({
          data: [
            {
              id,
              owned_by: "openai",
              router: routerMetadata(id),
            },
          ],
        }),
        { status: 200 },
      )
    })

    let provider
    await registerRouterProvider({
      registerProvider: (candidate) => {
        provider = candidate
      },
    })
    const runtime = await ModelRuntime.create({
      authPath,
      modelsPath,
      modelsStorePath,
      refreshOnCreate: false,
      allowModelNetwork: false,
    })
    runtime.registerNativeProvider(provider)
    // Explicitly supersede and await the fire-and-forget registration refresh
    // before asserting its durable cleanup.
    const cleanupRefresh = await runtime.refresh({
      providers: ["ramp-router"],
      allowNetwork: false,
    })
    assert.equal(cleanupRefresh.aborted, false)
    assert.equal(cleanupRefresh.errors.size, 0)
    // registerNativeProvider owns an earlier fire-and-forget offline refresh.
    // Its publication chain can still be draining after our superseding
    // refresh resolves, so fence the observable file result rather than race
    // an asynchronous host lifecycle implementation detail.
    for (let attempt = 0; attempt < 100; attempt += 1) {
      if (
        !Object.hasOwn(
          JSON.parse(readFileSync(modelsStorePath, "utf8")),
          "ramp-router",
        )
      ) break
      await new Promise((resolve) => setTimeout(resolve, 5))
    }
    assert.equal(
      Object.hasOwn(JSON.parse(readFileSync(modelsStorePath, "utf8")), "ramp-router"),
      false,
    )
    assert.deepEqual(runtime.getModels("ramp-router").map((model) => model.id), [
      "current-model",
    ])

    await runtime.refresh({
      providers: ["ramp-router"],
      allowNetwork: true,
      force: true,
    })
    assert.deepEqual(runtime.getModels("ramp-router").map((model) => model.id), [
      "current-model",
    ])

    // Pi performs this offline synchronization immediately after a runtime
    // credential change. The prior credential's catalog must disappear before
    // the follow-up network refresh can make the new one selectable.
    await runtime.setRuntimeApiKey("ramp-router", "second-secret")
    assert.deepEqual(runtime.getModels("ramp-router"), [])

    await runtime.refresh({
      providers: ["ramp-router"],
      allowNetwork: true,
      force: true,
    })
    assert.deepEqual(runtime.getModels("ramp-router").map((model) => model.id), [
      "second-model",
    ])
    assert.deepEqual(
      JSON.parse(
        readFileSync(join(home, "ramp-router-model-cache.json"), "utf8"),
      ).models.map((model) => model.id),
      ["second-model"],
    )
    assert.equal(
      Object.hasOwn(JSON.parse(readFileSync(modelsStorePath, "utf8")), "ramp-router"),
      false,
    )
  })

  it("still starts Pi when startup discovery is unavailable", async () => {
    process.env.RAMP_ROUTER_API_KEY = "test-secret"
    mock.method(globalThis, "fetch", async () => {
      throw new Error("private network failure")
    })
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider })

    assert.equal(registerProvider.mock.callCount(), 1)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels(), [])
  })

  it("uses the startup-specific deadline for a stalled first discovery", async () => {
    process.env.RAMP_ROUTER_API_KEY = "test-secret"
    const startupController = new AbortController()
    const timeoutValues = []
    mock.method(AbortSignal, "timeout", (milliseconds) => {
      timeoutValues.push(milliseconds)
      if (milliseconds === 2_000) {
        queueMicrotask(() => startupController.abort())
        return startupController.signal
      }
      return new AbortController().signal
    })
    mock.method(globalThis, "fetch", async (_url, init) =>
      new Promise((_resolve, reject) => {
        init.signal.addEventListener(
          "abort",
          () => reject(init.signal.reason),
          { once: true },
        )
      }),
    )
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider })

    assert.ok(timeoutValues.includes(2_000))
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.deepEqual(provider.getModels(), [])
  })

  it("discovers reasoning-aware Responses models with provider auth", async () => {
    writeFileSync(
      join(process.env.PI_CODING_AGENT_DIR, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "test-secret" },
      }),
    )
    process.env.RAMP_ROUTER_BASE_URL = "http://localhost:8002"
    process.env.PI_OFFLINE = "1"
    mock.method(globalThis, "fetch", async (_url, init) => {
      assert.deepEqual(init.headers, {
        authorization: "Bearer test-secret",
        "user-agent": "ramp-cli-pi-provider",
        "X-Gateway-Client": "pi",
      })
      return new Response(
        JSON.stringify({
          object: "list",
          data: [
            { id: "gpt-4o", owned_by: "openai", router: routerMetadata("gpt-4o") },
            { id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") },
            { id: "claude-sonnet-4-6", owned_by: "anthropic", router: routerMetadata("claude-sonnet-4-6") },
            { id: "audio-only", owned_by: "openai", router: routerMetadata("audio-only", ["audio"]) },
          ],
        }),
        { status: 200 },
      )
    })
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider, on: mock.fn() })
    delete process.env.PI_OFFLINE

    assert.equal(registerProvider.mock.callCount(), 1)
    const [provider] = registerProvider.mock.calls[0].arguments
    assert.equal(provider.id, "ramp-router")
    assert.equal(provider.name, "Ramp Router")
    assert.equal(provider.baseUrl, "http://localhost:8002/v1")
    assert.equal(typeof provider.stream, "function")
    assert.deepEqual(provider.getModels(), [])

    const publications = []
    await provider.refreshModels({
      credential: { type: "api_key", key: "test-secret" },
      allowNetwork: true,
      signal: new AbortController().signal,
      publish: async ({ persist, update }) => {
        publications.push(persist)
        update?.()
        return true
      },
    })

    const models = provider.getModels()
    assert.deepEqual(
      models.map((model) => model.id),
      ["gpt-4o", "gpt-5.4", "claude-sonnet-4-6", "audio-only"],
    )
    // Router says these models do not reason, so Pi offers no thinking levels
    // rather than a set derived from their names.
    assert.equal(models[0].reasoning, false)
    assert.equal(models[0].thinkingLevelMap, undefined)
    assert.equal(models[1].thinkingLevelMap, undefined)
    assert.equal(models[2].thinkingLevelMap, undefined)
    assert.equal(models[0].contextWindow, 128000)
    assert.equal(models[0].maxTokens, 16384)
    assert.deepEqual(models[0].input, ["text", "image"])
    // Unsupported-only metadata must not turn into invented image support.
    assert.deepEqual(models[3].input, ["text"])
    assert.deepEqual(publications, [null, undefined])
    const cached = JSON.parse(
      readFileSync(
        join(process.env.PI_CODING_AGENT_DIR, "ramp-router-model-cache.json"),
        "utf8",
      ),
    )
    assert.deepEqual(cached.models.map((model) => model.id), [
      "gpt-4o",
      "gpt-5.4",
      "claude-sonnet-4-6",
      "audio-only",
    ])
  })

  it("does not cache a superseded Pi refresh", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    writeFileSync(
      join(home, "auth.json"),
      JSON.stringify({
        "ramp-router": { type: "api_key", key: "test-secret" },
      }),
    )
    process.env.RAMP_ROUTER_BASE_URL = "http://localhost:8002"
    process.env.PI_OFFLINE = "1"
    mock.method(globalThis, "fetch", async () =>
      new Response(
        JSON.stringify({
          data: [
            {
              id: "superseded-model",
              owned_by: "openai",
              router: routerMetadata("superseded-model"),
            },
          ],
        }),
        { status: 200 },
      ),
    )
    let provider
    await registerRouterProvider({
      registerProvider: (candidate) => {
        provider = candidate
      },
    })
    delete process.env.PI_OFFLINE
    const signal = new AbortController().signal
    let publicationCount = 0

    await provider.refreshModels({
      credential: { type: "api_key", key: "test-secret" },
      allowNetwork: true,
      signal,
      publish: async () => {
        publicationCount += 1
        // The cleanup crosses the first gate, then a newer Pi refresh starts
        // before this response can publish its models.
        if (publicationCount === 1) return true
        return false
      },
    })

    assert.equal(publicationCount, 2)
    assert.equal(existsSync(join(home, "ramp-router-model-cache.json")), false)
    assert.deepEqual(provider.getModels(), [])
  })

  it("uses production Router by default", async () => {
    // Pointed at an empty directory: the plugin reads the configured Router
    // from the agent directory, so a developer whose own Pi is set up would
    // otherwise see their stack here.
    process.env.PI_CODING_AGENT_DIR = mkdtempSync(join(tmpdir(), "pi-home-"))
    const registerProvider = mock.fn()

    await registerRouterProvider({ registerProvider, on: mock.fn() })

    const [provider] = registerProvider.mock.calls[0].arguments
    assert.equal(provider.baseUrl, "https://api.router.com/v1")
  })
})

// Classifier models arrived in Pi 0.99. CI also runs this file against an
// older host, where Router's classifiers must stay invisible.
async function hostClassifies() {
  const runtime = await ModelRuntime.create({
    modelsPath: null,
    refreshOnCreate: false,
    allowModelNetwork: false,
  })
  return typeof runtime.getProvider("typesafe")?.classify === "function"
}

const JEV_ROW = {
  id: "jev-latest",
  owned_by: "typesafe",
  router: {
    ...routerMetadata("jev-latest", ["text"]),
    display_name: "Jev 1.13",
    provider_display_name: "TypeSafe",
    surfaces: ["systemone"],
    limits: { context_window: 65536, max_input_tokens: 32768, max_output_tokens: 65536 },
    pricing: { input: "0.042", output: "0", cache_read_input: "0", cache_write_input: "0" },
  },
}

const JEV_MODEL = {
  type: "classifier",
  id: "jev-latest",
  name: "Jev 1.13 via TypeSafe",
  api: "typesafe-system-one",
  provider: "ramp-router",
  baseUrl: "https://api.router.com/v1",
  input: ["text"],
  cost: { input: 0.042, output: 0, cacheRead: 0, cacheWrite: 0 },
  contextWindow: 65536,
}

const QUESTION = {
  state: { message: "The change works, thanks." },
  questions: {
    approved: {
      type: "bool",
      instructions: "Does the user approve?",
      criteria: { true: "Approval", false: "No approval" },
    },
  },
}

describe("Router classifiers", () => {
  for (const scenario of ["login", "direct-override"]) {
    it(`reconciles classifier credentials after ${scenario}`, async () => {
      const home = process.env.PI_CODING_AGENT_DIR
      const token = `ramp-local-${"a".repeat(64)}`
      const credential = scenario === "login" ? "rotated-key" : token
      writeFileSync(join(home, "auth.json"), JSON.stringify({ "ramp-router": { type: "api_key", key: credential } }))
      writeFileSync(join(home, "ramp-router-config.json"), JSON.stringify({
        baseUrl: "http://127.0.0.1:47317/u/api.router.com/v1", localApiKey: token, usageApiKey: "real-key",
      }))
      if (scenario === "direct-override") process.env.RAMP_ROUTER_BASE_URL = "https://api.router.com/v1"
      const { provider } = await register()
      if (!(await hostClassifies())) return assert.equal(provider.classify, undefined)
      const classifier = provider.getAllModels().find((model) => model.type === "classifier")
      const result = await provider.classify(classifier, QUESTION, { apiKey: credential, maxRetries: 0 })
      assert.equal(result.stopReason, "stop", result.errorMessage)
      assert.equal(systemOneRequests.length, 1)
      assert.equal(new URL(systemOneRequests[0].url).origin, scenario === "login" ? "https://api.router.com" : "http://127.0.0.1:47317")
      assert.equal(systemOneRequests[0].headers.authorization, `Bearer ${credential}`)
    })
  }

  // Serves discovery and records System One calls; anything else fails.
  let systemOneRequests
  beforeEach(() => {
    systemOneRequests = []
    writeFileSync(join(process.env.PI_CODING_AGENT_DIR, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    mock.method(globalThis, "fetch", async (url, init) => {
      if (String(url).endsWith("/v1/models")) {
        return new Response(JSON.stringify({ data: [
          { id: "gpt-5.4", owned_by: "openai", router: routerMetadata("gpt-5.4") },
          JEV_ROW,
        ] }), { status: 200 })
      }
      systemOneRequests.push({
        url: String(url),
        headers: Object.fromEntries(
          Object.entries(init.headers).map(([name, value]) => [name.toLowerCase(), value]),
        ),
        body: JSON.parse(init.body),
      })
      return new Response(JSON.stringify({
        model: "jev-1.13.0",
        answers: { approved: { type: "noul", noul: 0.92 } },
        usage: { input_tokens: 1_000_000, output_tokens: 10 },
      }), { status: 200, headers: { "content-type": "application/json" } })
    })
  })

  async function register() {
    const handlers = {}
    const registerProvider = mock.fn()
    await registerRouterProvider({
      registerProvider,
      on: (event, handler) => { handlers[event] = handler },
    })
    return { provider: registerProvider.mock.calls[0].arguments[0], handlers }
  }

  it("exposes System One models as classifiers only on hosts that can run them", async () => {
    const { provider } = await register()

    assert.deepEqual(provider.getModels().map(({ id }) => id), ["gpt-5.4"])
    // The cache mirrors Router whatever the host, so a Pi upgrade restores
    // classifiers without waiting for discovery.
    const cache = JSON.parse(readFileSync(join(process.env.PI_CODING_AGENT_DIR, "ramp-router-model-cache.json"), "utf8"))
    assert.deepEqual(cache.classifiers, [JEV_MODEL])

    if (await hostClassifies()) {
      assert.deepEqual(provider.getAllModels().filter(({ type }) => type === "classifier"), [JEV_MODEL])
      assert.deepEqual(provider.getAllModels().filter(({ type }) => type !== "classifier").map(({ id }) => id), ["gpt-5.4"])
    } else {
      assert.equal(provider.getAllModels, undefined)
      assert.equal(provider.filterAllModels, undefined)
      assert.equal(provider.classify, undefined)
    }
  })

  it("filters classifiers with the catalog credential", async () => {
    const { provider } = await register()
    if (!(await hostClassifies())) return assert.equal(provider.filterAllModels, undefined)

    const [chat, classifier] = provider.getAllModels()
    const current = { type: "api_key", key: "current-secret" }
    assert.deepEqual(provider.filterAllModels([chat, classifier], current), [chat, classifier])
    assert.deepEqual(provider.filterAllModels([chat, classifier], { type: "api_key", key: "other-secret" }), [])
    assert.deepEqual(provider.filterAllModels([
      { ...classifier, id: "jev-unknown" },
      { ...classifier, api: "cloudflare-workers-ai-system-one" },
    ], current), [])
  })

  it("drops classifiers when the credential changes", async () => {
    const { provider } = await register()
    if (!(await hostClassifies())) return assert.equal(provider.getAllModels, undefined)

    await provider.refreshModels({
      credential: { type: "api_key", key: "other-secret" },
      allowNetwork: false,
      signal: new AbortController().signal,
      publish: async ({ update }) => {
        update?.()
        return true
      },
    })
    assert.deepEqual(provider.getAllModels(), [])
  })

  it("classifies through Router's System One surface with Pi session attribution", async () => {
    const { provider, handlers } = await register()
    if (!(await hostClassifies())) return assert.equal(provider.classify, undefined)

    const sessionID = "019ff2af-7ce1-7000-8000-000000000001"
    handlers.session_start(
      { type: "session_start", reason: "startup" },
      {
        sessionManager: { getSessionId: () => sessionID, getHeader: () => ({ type: "session", id: sessionID }) },
        modelRegistry: { refresh: async () => {} },
      },
    )
    const [jev] = provider.getAllModels().filter(({ type }) => type === "classifier")
    const result = await provider.classify(jev, QUESTION, { apiKey: "current-secret", maxRetries: 0 })

    assert.equal(result.stopReason, "stop", result.errorMessage)
    assert.deepEqual(result.answers, { approved: { type: "bool", probability: 0.92 } })
    // Priced from Router's published rate: $0.042 per million input tokens.
    assert.equal(result.usage.cost.input, 0.042)
    const [request] = systemOneRequests
    assert.equal(request.url, "https://api.router.com/v1/systemone")
    assert.equal(request.headers.authorization, "Bearer current-secret")
    assert.equal(request.headers["user-agent"], "ramp-cli-pi-provider")
    assert.equal(request.headers["x-gateway-client"], "pi")
    assert.equal(request.headers["x-session-id"], sessionID)
    assert.deepEqual(request.body, {
      model: "jev-latest",
      state: QUESTION.state,
      questions: { approved: { ...QUESTION.questions.approved, type: "noul" } },
    })

    // Without an active session the call still goes out, unattributed.
    handlers.session_shutdown({ type: "session_shutdown" }, {})
    await provider.classify(jev, QUESTION, { apiKey: "current-secret", maxRetries: 0 })
    assert.equal(systemOneRequests[1].headers["x-gateway-client"], undefined)
    assert.equal(systemOneRequests[1].headers["x-session-id"], undefined)
    assert.equal(systemOneRequests[1].headers["user-agent"], "ramp-cli-pi-provider")
  })

  it("refuses classifier calls that do not match the active catalog", async () => {
    const { provider } = await register()
    if (!(await hostClassifies())) return assert.equal(provider.classify, undefined)

    const [jev] = provider.getAllModels().filter(({ type }) => type === "classifier")
    const refused = async (model, options, pattern) => {
      const result = await provider.classify(model, QUESTION, { apiKey: "current-secret", maxRetries: 0, ...options })
      assert.equal(result.stopReason, "error")
      assert.match(result.errorMessage, pattern)
    }
    await refused(jev, { apiKey: "other-secret" }, /does not match the active credential/)
    await refused(jev, { headers: { Authorization: "Bearer other-secret" } }, /authorization is ambiguous/)
    await refused({ ...jev, id: "jev-unknown" }, {}, /not in the active catalog/)
    await refused({ ...jev, baseUrl: "https://elsewhere.example/v1" }, {}, /does not match this provider/)
    await refused(jev, { onPayload: (payload) => ({ ...payload, model: "jev-preview" }) }, /not in the active catalog/)
    await refused(jev, { onPayload: (payload) => ({ ...payload, stream: true }) }, /violates provider invariants/)
    assert.equal(systemOneRequests.length, 0)
  })

  it("restores classifiers from the private cache and discards older cache versions", async () => {
    await register()
    const home = process.env.PI_CODING_AGENT_DIR
    const cachePath = join(home, "ramp-router-model-cache.json")
    process.env.PI_OFFLINE = "1"
    globalThis.fetch.mock.mockImplementation(async () => {
      throw new Error("offline launch attempted a network request")
    })

    const { provider } = await register()
    assert.deepEqual(provider.getModels().map(({ id }) => id), ["gpt-5.4"])
    if (await hostClassifies()) {
      assert.deepEqual(provider.getAllModels().filter(({ type }) => type === "classifier"), [JEV_MODEL])
    }

    const cache = JSON.parse(readFileSync(cachePath, "utf8"))
    for (const stale of [
      { ...cache, version: 5 },
      { ...cache, classifiers: [{ ...JEV_MODEL, headers: { authorization: "Bearer injected" } }] },
      { ...cache, classifiers: [{ ...JEV_MODEL, baseUrl: "https://elsewhere.example/v1" }] },
    ]) {
      writeFileSync(cachePath, JSON.stringify(stale))
      const { provider: restored } = await register()
      assert.deepEqual(restored.getModels(), [])
    }
  })
})

// OpenAI's Decisions models arrived in Pi 1.1. Older hosts must not list them.
async function hostDecides() {
  const runtime = await ModelRuntime.create({
    modelsPath: null,
    refreshOnCreate: false,
    allowModelNetwork: false,
  })
  const openai = runtime.getProvider("openai")
  return typeof openai?.classify === "function" &&
    (openai.getAllModels?.() ?? []).some(({ type, api }) => type === "classifier" && api === "openai-decisions")
}

const LUNA_ROW = {
  id: "gpt-6-luna",
  owned_by: "openai",
  router: {
    ...routerMetadata("gpt-6-luna"),
    display_name: "GPT-6 Luna",
    provider_display_name: "OpenAI",
    surfaces: ["responses", "messages"],
    limits: { context_window: 1050000, max_output_tokens: 128000 },
    pricing: { input: "0.1", output: "0.5", cache_read_input: "0.01", cache_write_input: "0.125" },
  },
}

const LUNA_MODEL = {
  type: "classifier",
  id: "gpt-6-luna",
  name: "GPT-6 Luna via OpenAI",
  api: "openai-decisions",
  provider: "ramp-router",
  baseUrl: "https://api.router.com/v1",
  input: ["text", "image"],
  // Router bills Decisions on input tokens only; the window is OpenAI's, not the chat window.
  cost: { input: 0.1, output: 0, cacheRead: 0, cacheWrite: 0 },
  contextWindow: 922000,
}

describe("Router OpenAI Decisions classifiers", () => {
  let decisionRequests
  beforeEach(() => {
    decisionRequests = []
    writeFileSync(join(process.env.PI_CODING_AGENT_DIR, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "current-secret" },
    }))
    mock.method(globalThis, "fetch", async (url, init) => {
      if (String(url).endsWith("/v1/models")) {
        return new Response(JSON.stringify({ data: [LUNA_ROW, JEV_ROW] }), { status: 200 })
      }
      decisionRequests.push({
        url: String(url),
        headers: Object.fromEntries(
          Object.entries(init.headers).map(([name, value]) => [name.toLowerCase(), value]),
        ),
        body: JSON.parse(init.body),
      })
      return new Response(JSON.stringify({
        model: "gpt-6-luna",
        answers: [{ type: "predicate", name: "approved", probability: 0.95 }],
        usage: { input_tokens: 1_000_000, output_tokens: 0 },
      }), { status: 200, headers: { "content-type": "application/json" } })
    })
  })

  async function register() {
    const handlers = {}
    const registerProvider = mock.fn()
    await registerRouterProvider({
      registerProvider,
      on: (event, handler) => { handlers[event] = handler },
    })
    return { provider: registerProvider.mock.calls[0].arguments[0], handlers }
  }

  it("exposes Pi's OpenAI Decisions models next to their chat rows, only on hosts that run them", async () => {
    const { provider } = await register()
    const cache = JSON.parse(readFileSync(join(process.env.PI_CODING_AGENT_DIR, "ramp-router-model-cache.json"), "utf8"))

    if (!(await hostDecides())) {
      assert.deepEqual(cache.classifiers.map(({ id }) => id), ["jev-latest"])
      return assert.deepEqual(
        (provider.getAllModels?.() ?? []).filter(({ type }) => type === "classifier").map(({ id }) => id),
        (await hostClassifies()) ? ["jev-latest"] : [],
      )
    }
    // Router's own classifiers come first, then the ones Pi's catalog adds.
    assert.deepEqual(cache.classifiers, [JEV_MODEL, LUNA_MODEL])
    assert.deepEqual(
      provider.getAllModels().filter(({ type }) => type === "classifier"),
      [JEV_MODEL, LUNA_MODEL],
    )
    // Chat is unaffected: Luna stays a chat model too.
    assert.ok(provider.getModels().some(({ id }) => id === "gpt-6-luna"))
  })

  it("lists a Decisions classifier that Router advertises even if Pi does not know the id", async () => {
    if (!(await hostDecides())) return
    globalThis.fetch.mock.mockImplementation(async () => new Response(JSON.stringify({ data: [
      LUNA_ROW,
      {
        ...LUNA_ROW,
        id: "gpt-7-luna",
        router: { ...LUNA_ROW.router, surfaces: ["responses", "decisions"] },
      },
    ] }), { status: 200 }))
    const { provider } = await register()
    assert.deepEqual(
      provider.getAllModels().filter(({ type }) => type === "classifier").map(({ id, api }) => [id, api]),
      [["gpt-7-luna", "openai-decisions"], ["gpt-6-luna", "openai-decisions"]],
    )
  })

  it("classifies through Router's Decisions surface with Pi session attribution", async () => {
    if (!(await hostDecides())) return
    const { provider, handlers } = await register()
    const sessionID = "019ff2af-7ce1-7000-8000-000000000001"
    handlers.session_start(
      { type: "session_start", reason: "startup" },
      {
        sessionManager: { getSessionId: () => sessionID, getHeader: () => ({ type: "session", id: sessionID }) },
        modelRegistry: { refresh: async () => {} },
      },
    )
    const luna = provider.getAllModels().find(({ type, id }) => type === "classifier" && id === "gpt-6-luna")
    const result = await provider.classify(luna, QUESTION, { apiKey: "current-secret", maxRetries: 0 })

    assert.equal(result.stopReason, "stop", result.errorMessage)
    assert.deepEqual(result.answers, { approved: { type: "bool", probability: 0.95 } })
    assert.equal(result.usage.cost.input, 0.1)
    assert.equal(result.usage.cost.output, 0)
    const [request] = decisionRequests
    assert.equal(request.url, "https://api.router.com/v1/decisions")
    assert.equal(request.headers.authorization, "Bearer current-secret")
    assert.equal(request.headers["user-agent"], "ramp-cli-pi-provider")
    assert.equal(request.headers["x-gateway-client"], "pi")
    assert.equal(request.headers["x-session-id"], sessionID)
    assert.equal(request.body.model, "gpt-6-luna")
    assert.equal(request.body.input, JSON.stringify(QUESTION.state))
    assert.equal(request.body.questions[0].type, "predicate")
    assert.equal(request.body.stream, undefined)
  })

  it("refuses Decisions calls that do not match the active catalog", async () => {
    if (!(await hostDecides())) return
    const { provider } = await register()
    const luna = provider.getAllModels().find(({ type, id }) => type === "classifier" && id === "gpt-6-luna")
    const refused = async (model, options, pattern) => {
      const result = await provider.classify(model, QUESTION, { apiKey: "current-secret", maxRetries: 0, ...options })
      assert.equal(result.stopReason, "error")
      assert.match(result.errorMessage, pattern)
    }
    await refused({ ...luna, api: "typesafe-system-one" }, {}, /not in the active catalog/)
    await refused({ ...luna, baseUrl: "https://elsewhere.example/v1" }, {}, /does not match this provider/)
    await refused(luna, { onPayload: (payload) => ({ ...payload, model: "gpt-6-sol" }) }, /not in the active catalog/)
    await refused(luna, { onPayload: (payload) => ({ ...payload, stream: true }) }, /violates provider invariants/)
    assert.equal(decisionRequests.length, 0)
  })

  it("restores Decisions classifiers from the private cache", async () => {
    await register()
    process.env.PI_OFFLINE = "1"
    globalThis.fetch.mock.mockImplementation(async () => {
      throw new Error("offline launch attempted a network request")
    })
    const { provider } = await register()
    if (!(await hostDecides())) return
    assert.deepEqual(
      provider.getAllModels().filter(({ type, id }) => type === "classifier" && id === "gpt-6-luna"),
      [LUNA_MODEL],
    )

    const cachePath = join(process.env.PI_CODING_AGENT_DIR, "ramp-router-model-cache.json")
    const cache = JSON.parse(readFileSync(cachePath, "utf8"))
    // Router may list modalities in either order.
    writeFileSync(cachePath, JSON.stringify({
      ...cache,
      classifiers: [{ ...LUNA_MODEL, input: ["image", "text"] }],
    }))
    const { provider: reordered } = await register()
    assert.deepEqual(
      reordered.getAllModels().filter(({ type }) => type === "classifier"),
      [{ ...LUNA_MODEL, input: ["image", "text"] }],
    )

    // System One models read text only, so an image-capable one is not ours.
    for (const input of [["text", "image"], ["image"], ["text", "text"]]) {
      writeFileSync(cachePath, JSON.stringify({
        ...cache,
        classifiers: [{ ...JEV_MODEL, input }, { ...LUNA_MODEL, input: ["image"] }],
      }))
      const { provider: restored } = await register()
      assert.deepEqual(restored.getModels(), [])
    }
  })
})

describe("which Router the plugin calls", () => {
  it("uses the one configure recorded, so no shell variable is needed", async () => {
    const home = mkdtempSync(join(tmpdir(), "pi-home-"))
    writeFileSync(
      join(home, "ramp-router-config.json"),
      JSON.stringify({ baseUrl: "http://127.0.0.1:28362/v1" }),
    )
    process.env.PI_CODING_AGENT_DIR = home
    delete process.env.RAMP_ROUTER_BASE_URL

    assert.equal(await registeredBaseUrl(), "http://127.0.0.1:28362/v1")
  })

  it("still lets the environment win for a one-off run", async () => {
    const home = mkdtempSync(join(tmpdir(), "pi-home-"))
    writeFileSync(
      join(home, "ramp-router-config.json"),
      JSON.stringify({ baseUrl: "http://127.0.0.1:28362/v1" }),
    )
    process.env.PI_CODING_AGENT_DIR = home
    process.env.RAMP_ROUTER_BASE_URL = "https://other.example/v1"

    assert.equal(await registeredBaseUrl(), "https://other.example/v1")
  })

  it("falls back to production when nothing was recorded", async () => {
    process.env.PI_CODING_AGENT_DIR = mkdtempSync(join(tmpdir(), "pi-home-"))
    delete process.env.RAMP_ROUTER_BASE_URL

    assert.equal(await registeredBaseUrl(), "https://api.router.com/v1")
  })
})

async function registeredBaseUrl() {
  let seen
  await registerRouterProvider({
    registerProvider: (p) => { seen = p.baseUrl },
    on: mock.fn(),
  })
  return seen
}

async function lineageHeaders({
  provider = "ramp-router",
  sessionID = "019ff2af-7ce1-7000-8000-000000000001",
  parentSession,
  leafEntry,
  entries = [],
  initialHeaders = { "Existing-Header": "preserved" },
} = {}) {
  let handler
  await registerRouterProvider({
    registerProvider: () => {},
    on: (event, candidate) => {
      if (event === "before_provider_headers") handler = candidate
    },
  })
  assert.equal(typeof handler, "function")

  const headers = { ...initialHeaders }
  handler(
    { type: "before_provider_headers", headers },
    {
      model: { provider },
      sessionManager: {
        getSessionId: () => sessionID,
        getLeafEntry: () => leafEntry,
        getEntry: (id) => entries.find((entry) => entry.id === id),
        getHeader: () => ({
          type: "session",
          id: sessionID,
          ...(parentSession ? { parentSession } : {}),
        }),
      },
    },
  )
  return headers
}

describe("Pi session lineage headers", () => {
  it("emits the durable session ID only for Ramp Router", async () => {
    assert.deepEqual(await lineageHeaders(), {
      "Existing-Header": "preserved",
      "X-Gateway-Client": "pi",
      "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
    })
    assert.deepEqual(await lineageHeaders({ provider: "openai" }), {
      "Existing-Header": "preserved",
    })
  })

  it("emits the nearest user message entry as the turn ID", async () => {
    const user = { type: "message", id: "user-entry-1", parentId: null, message: { role: "user" } }
    const tool = { type: "message", id: "tool-entry-1", parentId: user.id, message: { role: "toolResult" } }
    assert.deepEqual(await lineageHeaders({ leafEntry: tool, entries: [user] }), {
      "Existing-Header": "preserved",
      "X-Gateway-Client": "pi",
      "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
      "X-Turn-Id": user.id,
    })
  })

  it("keeps requests untagged when no user entry is available", async () => {
    const tool = { type: "message", id: "tool-entry-1", parentId: null, message: { role: "toolResult" } }
    assert.deepEqual(await lineageHeaders({ leafEntry: tool }), {
      "Existing-Header": "preserved",
      "X-Gateway-Client": "pi",
      "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
    })
  })

  it("replaces differently-cased stale lineage headers", async () => {
    assert.deepEqual(
      await lineageHeaders({
        initialHeaders: {
          "x-gateway-client": "stale",
          "x-session-id": "stale",
          "X-PARENT-SESSION-ID": "stale",
          "x-forked-from-session-id": "stale",
        },
      }),
      {
        "X-Gateway-Client": "pi",
        "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
      },
    )
  })

  it("reports the CLI version configure recorded, replacing a caller's copy", async () => {
    // Pi calls Router directly, so the version can only be the one written
    // beside the credential; a caller-supplied value is not a CLI observation.
    writeFileSync(
      join(process.env.PI_CODING_AGENT_DIR, "ramp-router-config.json"),
      JSON.stringify({ rampCliVersion: "0.2.38" }),
    )

    assert.deepEqual(
      await lineageHeaders({
        initialHeaders: { "x-gateway-ramp-cli-version": "stale" },
      }),
      {
        "X-Gateway-Ramp-Cli-Version": "0.2.38",
        "X-Gateway-Client": "pi",
        "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
      },
    )
    // The version is telemetry, not lineage: it goes out even when the
    // session id cannot, and never for another provider.
    assert.deepEqual(await lineageHeaders({ sessionID: "bad id" }), {
      "Existing-Header": "preserved",
      "X-Gateway-Ramp-Cli-Version": "0.2.38",
    })
    assert.deepEqual(await lineageHeaders({ provider: "openai" }), {
      "Existing-Header": "preserved",
    })
  })

  it("echoes the caps marker of the listing each request's model came from", async () => {
    const home = process.env.PI_CODING_AGENT_DIR
    const cachePath = join(home, "ramp-router-model-cache.json")
    writeFileSync(join(home, "auth.json"), JSON.stringify({
      "ramp-router": { type: "api_key", key: "stored-secret" },
    }))
    let listing = { marker: "capped", contextWindow: 100000 }
    mock.method(globalThis, "fetch", async () => {
      const router = routerMetadata("gpt-5.4")
      router.limits.context_window = listing.contextWindow
      return new Response(
        JSON.stringify({ data: [{ id: "gpt-5.4", owned_by: "openai", router }] }),
        { headers: listing.marker ? { "X-Router-Context-Window-Caps": listing.marker } : {} },
      )
    })
    const launch = async () => {
      let provider
      await registerRouterProvider({ registerProvider: (registered) => { provider = registered } })
      return provider
    }
    // The provider's own request path, which direct modelRegistry calls also take.
    const caps = async (provider, model = provider.getModels()[0]) => {
      let sent
      await provider.streamSimple(model, { messages: [{ role: "user", content: "hi", timestamp: Date.now() }] }, {
        apiKey: "stored-secret",
        headers: { "x-router-context-window-caps": "stale" },
        maxRetries: 0,
        fetch: async (_url, init) => {
          sent = new Headers(init.headers).get("X-Router-Context-Window-Caps")
          return new Response(JSON.stringify({ error: { message: "fixture stop" } }), {
            status: 400, headers: { "content-type": "application/json" },
          })
        },
      }).result()
      return sent
    }

    const online = await launch()
    const selected = online.getModels()[0]
    assert.equal(await caps(online), "capped")
    assert.equal(JSON.parse(readFileSync(cachePath, "utf8")).contextWindowCaps, "capped")

    // After a rediscovery, new selections follow the new listing, while a
    // model Pi selected earlier keeps its window and that listing's marker.
    listing = { marker: "uncapped", contextWindow: 128000 }
    await online.refreshModels({
      credential: { type: "api_key", key: "stored-secret" },
      allowNetwork: true,
      signal: new AbortController().signal,
      publish: async ({ update }) => { update?.(); return true },
    })
    assert.equal(await caps(online), "uncapped")
    assert.equal(await caps(online, selected), "capped")

    process.env.PI_OFFLINE = "1"
    globalThis.fetch.mock.mockImplementation(async () => {
      throw new Error("offline launch attempted a network request")
    })
    assert.equal(await caps(await launch()), "uncapped")

    // A cache written before the marker existed has none to echo.
    const older = JSON.parse(readFileSync(cachePath, "utf8"))
    delete older.contextWindowCaps
    writeFileSync(cachePath, JSON.stringify(older))
    const fromOlderCache = await launch()
    assert.deepEqual(fromOlderCache.getModels().map((model) => model.id), ["gpt-5.4"])
    assert.equal(await caps(fromOlderCache), null)
  })

  it("resolves a fork source from only the parent session header", async () => {
    const directory = mkdtempSync(join(tmpdir(), "pi-parent-"))
    const parent = join(directory, "parent.jsonl")
    writeFileSync(
      parent,
      [
        JSON.stringify({
          type: "session",
          version: 3,
          id: "019ff2af-7ce1-7000-8000-000000000000",
          timestamp: "2026-08-11T00:00:00.000Z",
          cwd: "/tmp",
        }),
        // The resolver must not parse conversation entries after this header.
        "not-json-private-conversation-data",
      ].join("\n"),
    )

    assert.deepEqual(await lineageHeaders({ parentSession: parent }), {
      "Existing-Header": "preserved",
      "X-Gateway-Client": "pi",
      "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
      "X-Parent-Session-Id": "019ff2af-7ce1-7000-8000-000000000000",
      "X-Forked-From-Session-Id": "019ff2af-7ce1-7000-8000-000000000000",
    })
  })

  it("omits invalid, unreadable, and oversized parent headers", async () => {
    const directory = mkdtempSync(join(tmpdir(), "pi-parent-"))
    const invalid = join(directory, "invalid.jsonl")
    const oversized = join(directory, "oversized.jsonl")
    const unterminated = join(directory, "unterminated.jsonl")
    writeFileSync(invalid, '{"type":"session","id":"bad id"}\n')
    writeFileSync(oversized, `${"x".repeat(4097)}\n`)
    writeFileSync(
      unterminated,
      JSON.stringify({ type: "session", id: "valid-but-unterminated" }),
    )

    for (const parentSession of [
      join(directory, "missing.jsonl"),
      invalid,
      oversized,
      unterminated,
    ]) {
      assert.deepEqual(await lineageHeaders({ parentSession }), {
        "Existing-Header": "preserved",
        "X-Gateway-Client": "pi",
        "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
      })
    }
  })

  it(
    "rejects a FIFO parent path without blocking the inference request",
    { skip: process.platform === "win32" },
    async () => {
      const directory = mkdtempSync(join(tmpdir(), "pi-parent-"))
      const fifo = join(directory, "parent.fifo")
      execFileSync("mkfifo", [fifo])

      assert.deepEqual(await lineageHeaders({ parentSession: fifo }), {
        "Existing-Header": "preserved",
        "X-Gateway-Client": "pi",
        "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
      })
    },
  )

  it("does not emit invalid or self-referential session ancestry", async () => {
    assert.deepEqual(await lineageHeaders({ sessionID: "bad id" }), {
      "Existing-Header": "preserved",
    })

    const directory = mkdtempSync(join(tmpdir(), "pi-parent-"))
    const parent = join(directory, "parent.jsonl")
    writeFileSync(
      parent,
      `${JSON.stringify({
        type: "session",
        id: "019ff2af-7ce1-7000-8000-000000000001",
      })}\n`,
    )
    assert.deepEqual(await lineageHeaders({ parentSession: parent }), {
      "Existing-Header": "preserved",
      "X-Gateway-Client": "pi",
      "X-Session-Id": "019ff2af-7ce1-7000-8000-000000000001",
    })
  })
})

describe("Pi compaction request class", () => {
  async function compactionHarness() {
    const handlers = {}
    await registerRouterProvider({
      registerProvider: () => {},
      on: (event, handler) => { handlers[event] = handler },
    })
    const session = (sessionID) => ({
      getSessionId: () => sessionID,
      getLeafEntry: () => undefined,
      getEntry: () => undefined,
      getHeader: () => ({ type: "session", id: sessionID }),
    })
    const main = session("019ff2af-7ce1-7000-8000-000000000001")
    const fire = (event, sessionManager = main, fields = {}) =>
      handlers[event]({ type: event, ...fields }, { sessionManager })
    const requestClass = (sessionManager = main, { provider = "ramp-router", headers = {} } = {}) => {
      handlers.before_provider_headers(
        { type: "before_provider_headers", headers },
        { model: { provider }, sessionManager },
      )
      return headers["X-Gateway-Request-Class"]
    }
    const beginCompaction = (sessionManager = main) => {
      const controller = new AbortController()
      const result = fire("session_before_compact", sessionManager, {
        reason: "threshold",
        willRetry: false,
        signal: controller.signal,
      })
      // Never cancels or replaces Pi's compaction.
      assert.equal(result, undefined)
      return controller
    }
    return { fire, requestClass, beginCompaction, main, session }
  }

  it("labels only the requests inside a compaction", async () => {
    const { fire, requestClass, beginCompaction } = await compactionHarness()
    assert.equal(requestClass(), undefined)

    beginCompaction()
    // A split-turn compaction summarizes the history and the turn prefix separately.
    assert.equal(requestClass(), "compaction")
    assert.equal(requestClass(), "compaction")
    assert.equal(requestClass(undefined, { provider: "openai" }), undefined)
    fire("session_compact", undefined, { reason: "threshold", willRetry: false })

    assert.equal(requestClass(), undefined)
  })

  it("closes the window when a compaction fails or is aborted", async () => {
    const { fire, requestClass, beginCompaction } = await compactionHarness()

    beginCompaction()
    fire("session_compact_failed", undefined, { reason: "threshold", aborted: false })
    assert.equal(requestClass(), undefined)

    beginCompaction().abort()
    assert.equal(requestClass(), undefined)

    beginCompaction()
    fire("session_shutdown")
    assert.equal(requestClass(), undefined)
  })

  it("does not leave a cancelled compaction's window open", async () => {
    const { fire, requestClass, beginCompaction } = await compactionHarness()

    for (const nextStart of ["agent_start", "turn_start", "session_before_tree"]) {
      beginCompaction()
      fire(nextStart)
      assert.equal(requestClass(), undefined)
    }
  })

  it("keeps the window to the compacting session and replaces caller values", async () => {
    const { requestClass, beginCompaction, session } = await compactionHarness()
    const other = session("019ff2af-7ce1-7000-8000-000000000002")

    beginCompaction()
    assert.equal(requestClass(other), undefined)
    assert.equal(
      requestClass(other, { headers: { "x-gateway-request-class": "stale" } }),
      undefined,
    )
  })
})
