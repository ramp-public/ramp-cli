import {
  ModelRuntime,
  VERSION as PI_VERSION,
  readStoredCredential,
  type ExtensionAPI,
  type ExtensionContext,
} from "@earendil-works/pi-coding-agent"
import {
  createProvider,
  envApiKeyAuth,
  lazyStream,
  type ClassifierContext,
  type ClassifierModel,
  type ClassifierOptions,
  type ClassifierResult,
  type Credential,
  type Model,
  type ModelCostRates,
  type ModelCostTier,
  type ProviderClassifier,
  type ProviderRequestOptions,
  type ProviderStreams,
  type RefreshModelsContext,
  type ThinkingLevelMap,
} from "@earendil-works/pi-ai"

import {
  closeSync,
  constants as fsConstants,
  fstatSync,
  fsyncSync,
  linkSync,
  mkdirSync,
  openSync,
  readFileSync,
  readSync,
  renameSync,
  unlinkSync,
  writeFileSync,
} from "node:fs"
import { createHmac, randomBytes, randomUUID } from "node:crypto"
import { homedir } from "node:os"
import { join } from "node:path"

import {
  CONTEXT_WINDOW_CAPS_HEADER,
  RAMP_CLI_VERSION_HEADER,
  discoverRouterCatalog,
  normalizeBaseURL,
} from "./discovery.ts"
import type {
  RouterCatalog as DiscoveredCatalog,
  RouterClassifier as DiscoveredClassifier,
  RouterClassifierApi as ClassifierApi,
  RouterModel as DiscoveredModel,
} from "./discovery.ts"
import { registerUsageWidget, usageOriginFromBaseURL } from "./usage.ts"
import { directRouterURL, resolveRouterConnection, type RouterConnection } from "./connection.ts"
import {
  applyWorkspaceDefaultOnSessionStart,
  workspaceDefaultCache,
} from "./workspace-default.ts"

const PROVIDER_ID = "ramp-router"
const API_KEY_ENVS = ["RAMP_ROUTER_API_KEY", "LLM_GATEWAY_API_KEY"]
const BASE_URL_ENVS = ["RAMP_ROUTER_BASE_URL", "LLM_GATEWAY_BASE_URL"]
const DEFAULT_BASE_URL = "https://api.router.com/v1"
// Only the first uncached launch waits for discovery. A stalled Router must not
// inherit the general 10-second request deadline and hold every Pi startup.
const STARTUP_DISCOVERY_TIMEOUT_MS = 2_000
const MAX_SESSION_ID_BYTES = 128
const MAX_SESSION_HEADER_BYTES = 4096
const MAX_TURN_ID_BYTES = 128
// Bound the backward walk for malformed session trees. A normal turn has far
// fewer entries than this between the current leaf and its user message.
const MAX_TURN_LOOKBACK_ENTRIES = 10_000
const SESSION_ID_PATTERN = /^[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?$/
const LINEAGE_HEADERS = [
  "X-Gateway-Client",
  RAMP_CLI_VERSION_HEADER,
  "X-Session-Id",
  "X-Turn-Id",
  "X-Parent-Session-Id",
  "X-Forked-From-Session-Id",
] as const
const REQUEST_CLASS_HEADER = "X-Gateway-Request-Class"

// Written by "ramp router configure pi" beside the credential it also writes.
// Pi hands an extension no configuration of its own, so without this the
// Router to call could only come from the environment, which means setting it
// again in every shell and losing it in any launcher that does not.
const CONFIG_FILE = "ramp-router-config.json"
const RUNTIME_MODELS_FILE = "ramp-router-runtime-models.json"
const MODEL_CACHE_FILE = "ramp-router-model-cache.json"
const MODEL_CACHE_KEY_FILE = "ramp-router-model-cache-key"
const MODEL_CACHE_VERSION = 9
// Local safety ceilings, not Router catalog limits. Oversized private state is
// discarded and rebuilt from the bounded startup request instead of read into
// memory during every Pi launch.
const MAX_MODEL_CACHE_BYTES = 4 * 1024 * 1024
const MAX_MODEL_CACHE_KEY_BYTES = 65
const RUNTIME_BOOTSTRAP_MINIMUM = [0, 84, 1] as const
/** `setModel` stopped rewriting the configured default in Pi 0.84.3. */
const SESSION_SCOPED_SET_MODEL_MINIMUM = [0, 84, 3] as const
const PROCESS_CREDENTIAL_IDENTITY_KEY = randomBytes(32)
let cacheIdentityState:
  | { path: string; key?: Buffer; persistent: boolean }
  | undefined
const PI_THINKING_LEVELS = [
  "off",
  "minimal",
  "low",
  "medium",
  "high",
  "xhigh",
  "max",
] as const

type RouterApi = "openai-responses" | "anthropic-messages"
type NativeModel = Model<"openai-responses"> | Model<"anthropic-messages">
type RouterOwner = "anthropic" | "openai" | "other"
// Discovery owns this classification; Pi's Responses adapter also serves
// non-OpenAI Router models, so API alone is not enough to enable native tools.
// routerHidden models stay callable but are left out of the picker.
type RouterModel = Model<RouterApi> & { routerOwner: RouterOwner; routerHidden?: true }
// Pi's TypeSafe adapter speaks System One, which Router serves on
// /v1/systemone; its OpenAI adapter speaks Decisions, served on /v1/decisions.
// Each classifier API is run by the built-in Pi provider that owns its adapter.
const CLASSIFIER_HOSTS = {
  "typesafe-system-one": "typesafe",
  "openai-decisions": "openai",
} as const satisfies Record<ClassifierApi, string>
type RouterClassifier = ClassifierModel<ClassifierApi>
type RouterCatalog = {
  models: RouterModel[]
  classifiers: RouterClassifier[]
  contextWindowCaps?: string
}
type SessionManager = ExtensionContext["sessionManager"]

function modelBaseURL(api: RouterApi, routerBaseURL: string): string {
  // Pi's Anthropic SDK appends /v1/messages itself. Responses appends only
  // /responses, so it needs the versioned Router URL.
  return api === "anthropic-messages"
    ? routerBaseURL.slice(0, -"/v1".length)
    : routerBaseURL
}

// Recent Claude models accept only adaptive thinking, whatever a stale host
// catalog says. An Anthropic model the host doesn't list is assumed to be a
// continuation of them.
function requiresAdaptiveThinking(model: RouterModel, native?: NativeModel): boolean {
  const major = /^claude-(?:opus|sonnet|haiku|fable)-(\d+)/.exec(model.id)?.[1]
  if (major !== undefined && Number(major) >= 5) return true
  return native === undefined && model.routerOwner === "anthropic"
}

function withNativeModelMetadata(model: RouterModel, native?: NativeModel): RouterModel {
  if (native?.promptCache && model.routerOwner !== "other") {
    model = { ...model, promptCache: { ...native.promptCache, ...model.promptCache } }
  }
  if (model.api === "anthropic-messages") {
    const compat = { ...native?.compat, ...model.compat }
    // Adaptive-only models reject budget-based and disabled thinking.
    if (requiresAdaptiveThinking(model, native)) {
      return {
        ...model,
        reasoning: true,
        // Anthropic's effort scale starts at "low"; Router may still advertise
        // "minimal", which Pi would send (off clamps up to it) and Anthropic rejects.
        thinkingLevelMap: { ...model.thinkingLevelMap, off: null, minimal: "low" },
        compat: { ...compat, forceAdaptiveThinking: true },
      }
    }
    return native?.compat ? { ...model, compat } : model
  }
  const nativeCompat = native?.api === "openai-responses" ? native.compat : undefined
  const explicitCache = nativeCompat?.supportsExplicitPromptCacheMode ??
    (!native && supportsExplicitPromptCacheMode(model.id) ? true : undefined)
  const compat = {
    ...(model.routerOwner === "openai" ? nativeCompat : {}),
    ...(explicitCache !== undefined ? { supportsExplicitPromptCacheMode: explicitCache } : {}),
    ...model.compat,
  }
  return Object.keys(compat).length > 0 ? { ...model, compat } : model
}

async function nativeRuntime(): Promise<ModelRuntime> {
  return ModelRuntime.create({
    // Use Pi's persisted catalog without loading user model overrides.
    modelsPath: runtimeModelsPath(),
    allowModelNetwork: false,
  })
}

async function hostApi(providerId: string): Promise<ProviderStreams> {
  // Pi only makes its public package roots available to path-installed
  // extensions. Resolve the built-in adapter through the host runtime instead
  // of importing an SDK subpath that does not exist beside this package.
  const runtime = await nativeRuntime()
  const provider = runtime.getProvider(providerId)
  if (!provider) throw new Error(`Pi's ${providerId} provider is unavailable`)

  const withNativeMetadata = (model: RouterModel): RouterModel => {
    const native = provider.getModels().find(
      (candidate): candidate is NativeModel => candidate.id === model.id && candidate.api === model.api,
    )
    return withNativeModelMetadata(model, native)
  }

  return {
    stream: (model, context, options) => provider.stream(withNativeMetadata(model as RouterModel), context, options),
    streamSimple: (model, context, options) =>
      provider.streamSimple(withNativeMetadata(model as RouterModel), context, options),
  }
}

type HostSupport = {
  models: ReadonlyMap<RouterApi, ReadonlyMap<string, NativeModel>>
  /** Pi's built-in classifiers by API; empty on hosts before classifier support. */
  classifiers: ReadonlyMap<ClassifierApi, ProviderClassifier>
  /** OpenAI's Decisions models in Pi's catalog, with the window Pi states for each. */
  decisionModels: ReadonlyMap<string, number>
}

async function hostSupport(): Promise<HostSupport> {
  const models = new Map<RouterApi, ReadonlyMap<string, NativeModel>>()
  const classifiers = new Map<ClassifierApi, ProviderClassifier>()
  const decisionModels = new Map<string, number>()
  try {
    // Include Pi's cached catalog updates in native compatibility checks.
    const runtime = await nativeRuntime()
    for (const [api, provider] of [
      ["anthropic-messages", "anthropic"],
      ["openai-responses", "openai"],
    ] as const) {
      models.set(api, new Map(
        runtime.getProvider(provider)?.getModels()
          .filter((model): model is NativeModel => model.api === api)
          .map((model) => [model.id, model]),
      ))
    }
    // Classifier models arrived with Pi 0.99, OpenAI's Decisions models with
    // 1.1. A host can run a Router classifier API only if the built-in
    // provider that owns its adapter lists a classifier on that API.
    for (const [api, providerID] of Object.entries(CLASSIFIER_HOSTS) as [ClassifierApi, string][]) {
      const provider = runtime.getProvider(providerID)
      const native = (provider?.getAllModels?.() ?? []).flatMap((model) =>
        model.type === "classifier" && model.api === api ? [model] : [],
      )
      if (provider && typeof provider.classify === "function" && native.length > 0) {
        classifiers.set(api, { classify: provider.classify.bind(provider) })
        if (api === "openai-decisions") {
          for (const model of native) decisionModels.set(model.id, model.contextWindow)
        }
      }
    }
  } catch {
    // No native compatibility catalog means neither adapter can safely
    // advertise Router models until Pi loads on the next launch.
  }
  return { models, classifiers, decisionModels }
}

/**
 * The isolated credential-runtime options used below landed in Pi 0.84.1.
 *
 * Ramp installs this extension by path, so npm cannot enforce the peer floor
 * against an already-installed Pi. Refuse only the model bootstrap on an
 * older or prerelease host; provider registration and the lineage hook still
 * load so ordinary Pi startup remains usable.
 */
export function supportsRuntimeModelBootstrap(version: string): boolean {
  return releaseAtLeast(version, RUNTIME_BOOTSTRAP_MINIMUM)
}

/**
 * Whether this Pi's `setModel` changes only the session.
 *
 * Before 0.84.3 it also wrote the model into the global settings as the
 * default for every later launch, which is exactly what the organization
 * default must not do, so such hosts keep Pi's own starting model.
 */
export function supportsSessionScopedSetModel(version: string): boolean {
  return releaseAtLeast(version, SESSION_SCOPED_SET_MODEL_MINIMUM)
}

function releaseAtLeast(version: string, minimum: readonly number[]): boolean {
  const match = /^(\d+)\.(\d+)\.(\d+)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?$/.exec(
    version,
  )
  if (!match) return false
  if (match[4] !== undefined) return false

  const actual = match.slice(1, 4).map(Number)
  if (actual.some((part) => !Number.isSafeInteger(part))) return false
  for (let index = 0; index < minimum.length; index += 1) {
    const actualPart = actual[index] ?? 0
    const minimumPart = minimum[index] ?? 0
    if (actualPart !== minimumPart) return actualPart > minimumPart
  }
  return true
}

function firstEnvironmentValue(names: string[]): string | undefined {
  for (const name of names) {
    const value = process.env[name]
    if (value) return value
  }
  return undefined
}

/**
 * An environment URL overrides the saved Router only when it names another
 * deployment. MDM exports the direct URL of the same deployment in every shell;
 * treating that as an override sends Pi around the local Router agent.
 */
export function environmentOverride(
  environmentBaseUrl: string | undefined,
  configuredBaseUrl: string | undefined,
): string | undefined {
  if (!environmentBaseUrl || !configuredBaseUrl) return environmentBaseUrl
  try {
    const environment = normalizeBaseURL(environmentBaseUrl)
    const configured = normalizeBaseURL(configuredBaseUrl)
    return configured !== environment && directRouterURL(configured) === environment
      ? undefined
      : environmentBaseUrl
  } catch {
    return environmentBaseUrl
  }
}

/** Read only a small, owner-private regular file without following symlinks. */
function readPrivateFile(path: string, maxBytes: number): string | undefined {
  let descriptor: number | undefined
  try {
    descriptor = openSync(
      path,
      fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW | fsConstants.O_NONBLOCK,
    )
    const stat = fstatSync(descriptor)
    if (
      !stat.isFile() ||
      stat.size < 0 ||
      stat.size > maxBytes ||
      (process.platform !== "win32" && (stat.mode & 0o077) !== 0) ||
      (process.platform !== "win32" &&
        typeof process.getuid === "function" &&
        stat.uid !== process.getuid())
    ) {
      return undefined
    }

    const buffer = Buffer.alloc(stat.size + 1)
    const bytesRead = readSync(descriptor, buffer, 0, buffer.length, 0)
    if (bytesRead !== stat.size) return undefined
    return buffer.subarray(0, bytesRead).toString("utf8")
  } catch {
    return undefined
  } finally {
    if (descriptor !== undefined) closeSync(descriptor)
  }
}

function boundedSessionID(value: unknown): string | undefined {
  if (
    typeof value !== "string" ||
    Buffer.byteLength(value, "utf8") > MAX_SESSION_ID_BYTES ||
    !SESSION_ID_PATTERN.test(value)
  ) {
    return undefined
  }
  return value
}

function boundedTurnID(value: unknown): string | undefined {
  if (
    typeof value !== "string" ||
    Buffer.byteLength(value, "utf8") > MAX_TURN_ID_BYTES ||
    !SESSION_ID_PATTERN.test(value)
  ) {
    return undefined
  }
  return value
}

/**
 * Pi persists each user message before it calls the model. The nearest user
 * entry on the active branch therefore identifies the turn every model call
 * in that run belongs to, including tool loops and branched sessions.
 */
function currentTurnID(sessionManager: SessionManager | undefined): string | undefined {
  try {
    let entry = sessionManager?.getLeafEntry?.()
    for (let step = 0; entry && step < MAX_TURN_LOOKBACK_ENTRIES; step += 1) {
      if (entry.type === "message" && entry.message.role === "user") {
        return boundedTurnID(entry.id)
      }
      entry = entry.parentId ? sessionManager?.getEntry?.(entry.parentId) : undefined
    }
  } catch {
    // Turn IDs are attribution metadata and never block an inference request.
  }
  return undefined
}

/**
 * Resolve Pi's fork source without reading any conversation entries.
 *
 * A Pi child session records its parent as a file path, while Router needs the
 * parent's stable session ID. The session header is always the first JSONL
 * record, so cap the read and refuse files whose first record exceeds the cap.
 */
function parentSessionID(parentSessionPath: unknown): string | undefined {
  if (typeof parentSessionPath !== "string" || !parentSessionPath) {
    return undefined
  }

  let descriptor: number | undefined
  try {
    descriptor = openSync(
      parentSessionPath,
      // O_NONBLOCK ensures a malicious/extension-supplied FIFO cannot stall
      // the inference request before fstat rejects it as a non-regular file.
      fsConstants.O_RDONLY | fsConstants.O_NOFOLLOW | fsConstants.O_NONBLOCK,
    )
    if (!fstatSync(descriptor).isFile()) return undefined
    const buffer = Buffer.alloc(MAX_SESSION_HEADER_BYTES + 1)
    const bytesRead = readSync(
      descriptor,
      buffer,
      0,
      buffer.length,
      0,
    )
    const newline = buffer.subarray(0, bytesRead).indexOf(0x0a)
    if (newline < 0) return undefined

    const firstLine = buffer.subarray(0, newline)
    const parsed: unknown = JSON.parse(firstLine.toString("utf8"))
    if (!parsed || typeof parsed !== "object") return undefined
    const header = parsed as { type?: unknown; id?: unknown }
    if (header.type !== "session") return undefined
    return boundedSessionID(header.id)
  } catch {
    return undefined
  } finally {
    if (descriptor !== undefined) closeSync(descriptor)
  }
}

function replaceHeader(
  headers: Record<string, string | null>,
  name: string,
  value?: string,
): void {
  const normalizedName = name.toLowerCase()
  for (const existingName of Object.keys(headers)) {
    if (existingName.toLowerCase() === normalizedName) {
      delete headers[existingName]
    }
  }
  if (value !== undefined) headers[name] = value
}


/**
 * Router's client attribution for one Pi session. The CLI version is
 * telemetry and goes out alone when the session ID is unusable.
 */
function sessionAttributionHeaders(
  sessionManager: SessionManager | undefined,
  rampCliVersion: string | undefined,
): Record<string, string> {
  const headers: Record<string, string> = {}
  if (rampCliVersion) headers[RAMP_CLI_VERSION_HEADER] = rampCliVersion
  const sessionID = boundedSessionID(sessionManager?.getSessionId())
  if (!sessionID) return headers
  headers["X-Gateway-Client"] = "pi"
  headers["X-Session-Id"] = sessionID
  const turnID = currentTurnID(sessionManager)
  if (turnID) headers["X-Turn-Id"] = turnID
  const forkedFromSessionID = parentSessionID(sessionManager?.getHeader()?.parentSession)
  if (forkedFromSessionID && forkedFromSessionID !== sessionID) {
    // Keep the compatibility parent field during rollout while giving Router
    // an unambiguous conversation-fork source that is not overloaded with
    // control-plane/subagent parentage.
    headers["X-Parent-Session-Id"] = forkedFromSessionID
    headers["X-Forked-From-Session-Id"] = forkedFromSessionID
  }
  return headers
}

/** Replace any caller-supplied lineage headers with this session's. */
function applyAttribution(
  headers: Record<string, string | null>,
  attribution: Record<string, string>,
): void {
  for (const name of LINEAGE_HEADERS) replaceHeader(headers, name)
  for (const [name, value] of Object.entries(attribution)) replaceHeader(headers, name, value)
}

function supportsReasoning(model: DiscoveredModel): boolean {
  return model.metadata.reasoningEfforts.length > 0
}

/**
 * Map Pi's fixed thinking levels onto the efforts the model accepts.
 *
 * Router reports the accepted set from the provider itself, which no rule
 * about the model's name predicts: gpt-5.6-sol takes six efforts but refuses
 * "minimal". A level Pi offers that the model rejects is a failed request.
 */
function thinkingLevelMap(model: DiscoveredModel): ThinkingLevelMap {
  const supported = new Set(
    model.metadata.reasoningEfforts.map((effort) => effort.value),
  )
  return Object.fromEntries(
    PI_THINKING_LEVELS.map((level) => {
      const effort = level === "off" ? "none" : level
      return [level, supported.has(effort) ? effort : null]
    }),
  )
}

/**
 * Narrow Router's modalities to the two Pi models.
 *
 * Router describes audio, pdf and video as well, and passing one straight
 * through would put a value in the model definition that Pi has no case for.
 * A model that accepts nothing Pi understands still takes text.
 */
function piInputModalities(modalities: readonly string[] | undefined): RouterModel["input"] {
  const supported = (modalities ?? []).filter(
    (kind): kind is "text" | "image" => kind === "text" || kind === "image",
  )
  return supported.length > 0 ? supported : ["text"]
}

// Fallback only for Router GPT models missing from Pi's native catalog. Pi
// needs this capability to turn cacheRetention: "none" into explicit mode.
function supportsExplicitPromptCacheMode(id: string): boolean {
  const match = /^gpt-(\d+)(?:\.(\d+))?(?:-|$)/.exec(id)
  if (!match) return false
  const major = Number(match[1])
  const minor = Number(match[2])
  return Number.isSafeInteger(major) &&
    (major > 5 ||
      (major === 5 && match[2] !== undefined && Number.isSafeInteger(minor) && minor >= 6))
}

function toPiModel(model: DiscoveredModel, baseUrl: string): RouterModel {
  const reasoning = supportsReasoning(model)
  const metadata = model.metadata
  const api = model.ownedBy === "anthropic" ? "anthropic-messages" : "openai-responses"
  return {
    // Pi's model selector hardcodes Model.id as each row's label. Model.name
    // participates in search but appears only below the selected row, unlike
    // Codex, which can at least show the display name in a description column.
    // Keep the canonical request name here because Pi also persists this id and
    // passes it to the provider API; using the display name would change the
    // model sent to Router rather than changing presentation alone.
    // TODO(router-client-model-aliases): Persist a current client_model_id plus
    // historical aliases in Router's catalog. On a display-name change, move
    // the previous id into aliases; reject normalized collisions and never
    // reuse an old alias. Advertise only the current id as Codex's slug and
    // Pi's Model.id, then canonicalize current and historical ids to
    // request_name before policy, routing, logs, and accounting.
    id: model.id,
    name: `${metadata.displayName} via ${metadata.providerDisplayName || model.ownedBy || "Ramp Router"}`,
    api,
    provider: PROVIDER_ID,
    routerOwner: model.ownedBy === "anthropic" || model.ownedBy === "openai"
      ? model.ownedBy : "other",
    ...(model.hidden ? { routerHidden: true as const } : {}),
    baseUrl: modelBaseURL(api, baseUrl),
    reasoning,
    ...(reasoning ? { thinkingLevelMap: thinkingLevelMap(model) } : {}),
    input: piInputModalities(metadata.inputModalities),
    // Router publishes real rates, so Pi's cost display stops reading zero.
    // A model priced at zero would look free rather than unpriced.
    cost: metadata.pricing ?? {
      input: 0,
      output: 0,
      cacheRead: 0,
      cacheWrite: 0,
    },
    contextWindow: metadata.contextWindow,
    maxTokens: metadata.maxOutputTokens,
  }
}

function toPiClassifier(classifier: DiscoveredClassifier, baseUrl: string): RouterClassifier {
  const metadata = classifier.metadata
  const decisions = classifier.api === "openai-decisions"
  const rates = metadata.pricing ?? { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 }
  return {
    type: "classifier",
    id: classifier.id,
    name: `${metadata.displayName} via ${metadata.providerDisplayName || classifier.ownedBy || "Ramp Router"}`,
    api: classifier.api,
    provider: PROVIDER_ID,
    // Pi's adapters append /systemone or /decisions to this.
    baseUrl,
    input: decisions ? piInputModalities(metadata.inputModalities) : ["text"],
    // Router bills Decisions on input tokens only, as OpenAI prices the endpoint.
    cost: decisions ? { input: rates.input, output: 0, cacheRead: 0, cacheWrite: 0 } : rates,
    contextWindow: metadata.contextWindow,
  }
}

/**
 * Router lists OpenAI's Decisions models as chat rows, without a "decisions"
 * surface. Until it advertises one, Pi's own catalog says which ids also
 * answer on /v1/decisions. Pi states the window OpenAI enforces there, which
 * is smaller than the chat window Router reports.
 */
function nativeDecisionClassifiers(
  discovered: DiscoveredCatalog,
  host: HostSupport,
): DiscoveredClassifier[] {
  const advertised = new Set(discovered.classifiers.map((classifier) => classifier.id))
  return discovered.models.flatMap((model): DiscoveredClassifier[] => {
    const nativeWindow = host.decisionModels.get(model.id)
    if (model.ownedBy !== "openai" || nativeWindow === undefined || advertised.has(model.id)) {
      return []
    }
    const { metadata } = model
    return [{
      id: model.id,
      ownedBy: model.ownedBy,
      api: "openai-decisions",
      metadata: {
        displayName: metadata.displayName,
        providerDisplayName: metadata.providerDisplayName,
        contextWindow: Math.min(metadata.contextWindow, nativeWindow),
        inputModalities: metadata.inputModalities,
        ...(metadata.pricing ? { pricing: metadata.pricing } : {}),
      },
    }]
  })
}

function toPiCatalog(
  discovered: DiscoveredCatalog,
  baseUrl: string,
  host: HostSupport,
): RouterCatalog {
  return {
    models: discovered.models.map((model) => toPiModel(model, baseUrl)),
    classifiers: [...discovered.classifiers, ...nativeDecisionClassifiers(discovered, host)]
      .map((classifier) => toPiClassifier(classifier, baseUrl)),
    ...(discovered.contextWindowCaps ? { contextWindowCaps: discovered.contextWindowCaps } : {}),
  }
}

function piHome(): string {
  return process.env.PI_CODING_AGENT_DIR ?? join(homedir(), ".pi", "agent")
}

/** Read the Router that "ramp router configure pi" recorded, if it did. */
function configuredRouter(): {
  baseUrl?: string
  usageBaseUrl?: string
  usageApiKey?: string
  localApiKey?: string
  rampCliVersion?: string
  modelView?: "compact"
} {
  const home = piHome()
  try {
    const parsed: unknown = JSON.parse(readFileSync(join(home, CONFIG_FILE), "utf8"))
    if (parsed && typeof parsed === "object") {
      const record = parsed as {
        baseUrl?: unknown
        usageBaseUrl?: unknown
        usageApiKey?: unknown
        localApiKey?: unknown
        rampCliVersion?: unknown
        modelView?: unknown
      }
      return {
        ...(typeof record.usageApiKey === "string" && typeof record.localApiKey === "string"
          ? { usageApiKey: record.usageApiKey, localApiKey: record.localApiKey }
          : {}),
        ...(typeof record.baseUrl === "string" && record.baseUrl.trim()
          ? { baseUrl: record.baseUrl.trim() }
          : {}),
        ...(typeof record.usageBaseUrl === "string" && record.usageBaseUrl.trim()
          ? { usageBaseUrl: record.usageBaseUrl.trim() }
          : {}),
        ...(typeof record.rampCliVersion === "string" && record.rampCliVersion.trim()
          ? { rampCliVersion: record.rampCliVersion.trim() }
          : {}),
        // Only the compact view changes the listing; "all" is Router's default.
        ...(record.modelView === "compact" ? { modelView: "compact" as const } : {}),
      }
    }
  } catch {
    // Absent, unreadable or malformed all mean the same thing: nothing was
    // recorded, so fall through to the environment and then the default.
  }
  return {}
}

/** The Router model Pi's settings start new sessions on, if any. */
function configuredDefaultModel(): string | undefined {
  try {
    const settings: unknown = JSON.parse(readFileSync(join(piHome(), "settings.json"), "utf8"))
    const record = settings && typeof settings === "object"
      ? settings as { defaultProvider?: unknown; defaultModel?: unknown }
      : {}
    return record.defaultProvider === PROVIDER_ID && typeof record.defaultModel === "string"
      ? record.defaultModel
      : undefined
  } catch {
    return undefined
  }
}

type CatalogGeneration = { current: number }

function resolvedCredentialApiKey(credential?: Credential): string | undefined {
  if (credential === undefined) return firstEnvironmentValue(API_KEY_ENVS)
  if (
    credential.type !== "api_key" ||
    typeof credential.key !== "string" ||
    !credential.key
  ) return undefined
  // Pi resolves templates and commands before constructing RefreshModelsContext
  // or applying filterModels. A resulting key may legitimately begin with `!`
  // (for example `$!opaque`); only raw readStoredCredential callers may treat
  // that prefix as command syntax. Runtime overrides are also effective values.
  return credential.key
}

function routerProvider(
  baseUrl: string,
  catalog: RouterCatalog,
  catalogGeneration: CatalogGeneration,
  host: HostSupport,
  activeSession: () => SessionManager | undefined,
  connectionFor: (key: string) => RouterConnection,
  initialCredentialIdentity?: string,
  rampCliVersion?: string,
  modelView?: string,
) {
  // Pi's generic dynamic-provider helper restores models-store.json by only
  // provider ID. That store carries neither Router URL nor credential scope,
  // so using it here could revive another stack's or business's catalog before
  // our private scoped cache runs. Own refresh directly: ignore `stored`, and
  // update only this process after a credential-bound network response.
  const copyModel = (model: RouterModel): RouterModel => structuredClone(model)
  const copyModels = (values: readonly RouterModel[]): RouterModel[] =>
    values.map(copyModel)
  // Never expose the model objects used as request authority. Pi and other
  // extensions retain Model references and can mutate them after selection.
  let currentModels = copyModels(catalog.models)
  let currentClassifiers = structuredClone(catalog.classifiers)
  // Router's caps marker describes a listing. A session can keep a model from
  // an earlier listing after a refresh, so remember which listing gave each
  // model its window and echo that listing's marker; the newest listing wins.
  let currentContextWindowCaps = catalog.contextWindowCaps
  const listingMarkers = new Map<string, string | undefined>()
  const listingKey = (id: string, contextWindow: number) => `${contextWindow}:${id}`
  const recordListing = (listing: RouterCatalog) => {
    for (const model of [...listing.models, ...listing.classifiers]) {
      listingMarkers.set(listingKey(model.id, model.contextWindow), listing.contextWindowCaps)
    }
  }
  /** The marker of the listing this window came from, else the current one. */
  const listingMarker = (id: string, contextWindow: number) => {
    const key = listingKey(id, contextWindow)
    return listingMarkers.has(key) ? listingMarkers.get(key) : currentContextWindowCaps
  }
  recordListing(catalog)
  let catalogCredentialIdentity = initialCredentialIdentity
  const adoptCatalog = (next: RouterCatalog | undefined, identity: string | undefined) => {
    currentModels = copyModels(next?.models ?? [])
    currentClassifiers = structuredClone(next?.classifiers ?? [])
    currentContextWindowCaps = next?.contextWindowCaps
    if (next) recordListing(next)
    catalogCredentialIdentity = identity
  }
  // Pi owns the effective credential, including runtime --api-key
  // overrides. Filter against that exact resolved value instead of trying
  // to infer whether a refresh credential came from disk or runtime state.
  const credentialMatchesCatalog = (credential?: Credential) => {
    const apiKey = resolvedCredentialApiKey(credential)
    return apiKey !== undefined && credentialIdentity(apiKey) === catalogCredentialIdentity
  }
  // Pi's models.json composer rebuilds models from a fixed field list,
  // dropping routerOwner. Use only the private Router catalog for the owner
  // decision; an unknown or API-swapped model stays hidden.
  // The configured default stays listed even outside the compact view.
  const isAvailableChatModel = (candidate: Model<RouterApi>, shownDefault?: string) => {
    const canonical = currentModels.find(
      (model) => model.id === candidate.id && model.api === candidate.api,
    )
    return (
      canonical !== undefined &&
      (!canonical.routerHidden || canonical.id === shownDefault)
    )
  }
  const payloadModelError = () =>
    new Error("Ramp Router request model is not in the active catalog")
  /** The final payload, checked to be an object naming the expected model. */
  const checkedPayload = (payload: unknown, expectedModelID: string): object => {
    if (payload === null || typeof payload !== "object" || Array.isArray(payload)) {
      throw payloadModelError()
    }
    let model: unknown
    try {
      if (!Object.hasOwn(payload, "model")) throw payloadModelError()
      model = Reflect.get(payload, "model")
    } catch {
      throw payloadModelError()
    }
    if (model !== expectedModelID) throw payloadModelError()
    return payload
  }
  /** Reject a request whose key or headers do not match the active catalog. */
  const assertRequestCredential = (options?: {
    apiKey?: string
    headers?: Record<string, string | null>
  }) => {
    const apiKey = options?.apiKey
    if (
      !apiKey ||
      credentialIdentity(apiKey) !== catalogCredentialIdentity
    ) {
      throw new Error("Ramp Router catalog does not match the active credential")
    }
    for (const name of Object.keys(options?.headers ?? {})) {
      const normalized = name.toLowerCase()
      if (
        normalized === "authorization" ||
        normalized === "x-api-key" ||
        normalized === "cf-aig-authorization"
      ) {
        throw new Error("Ramp Router request authorization is ambiguous")
      }
    }
  }
  const guardedRequestOptions = <T extends ProviderRequestOptions>(
    expectedModelID: string,
    expectedContextWindow: number,
    api: RouterApi,
    options: T | undefined,
  ): T => {
    const transformPayload = options?.onPayload
    // Set here rather than in Pi's session header hook, which direct
    // modelRegistry calls bypass.
    const headers: Record<string, string | null> = { ...options?.headers }
    replaceHeader(headers, CONTEXT_WINDOW_CAPS_HEADER, listingMarker(expectedModelID, expectedContextWindow))
    return {
      ...options,
      headers,
      ...(api === "anthropic-messages"
        ? {
            // Pi's Anthropic adapter normally sends x-api-key. Router's
            // Messages surface expects the same Bearer key as discovery and
            // Responses; give the adapter header-owned auth instead.
            apiKey: undefined,
            headers: {
              ...headers,
              Authorization: `Bearer ${options?.apiKey}`,
              // Keep inference's client identity consistent with discovery.
              "user-agent": "ramp-cli-pi-provider",
            },
          }
        : {}),
      onPayload: async (payload, model) => {
        const replacement = await transformPayload?.(payload, model)
        // Match the underlying adapter: only `undefined` means "use the
        // original". A hook that explicitly returns null must fail closed.
        const finalPayload = checkedPayload(
          replacement === undefined ? payload : replacement,
          expectedModelID,
        )
        let store: unknown
        let stream: unknown
        try {
          store = Reflect.get(finalPayload, "store")
          stream = Reflect.get(finalPayload, "stream")
        } catch {
          throw new Error("Ramp Router request payload violates provider invariants")
        }
        if (
          (api === "openai-responses" &&
            (!Object.hasOwn(finalPayload, "store") || store !== false ||
              !Object.hasOwn(finalPayload, "stream") || stream !== true)) ||
          (api === "anthropic-messages" && store !== undefined)
        ) {
          throw new Error("Ramp Router request payload violates provider invariants")
        }
        // Detach the top-level request from any object retained by an extension
        // hook, then reassert the guarded fields last. A later mutation of the
        // hook's object cannot change the model or storage semantics sent.
        return api === "openai-responses"
          ? { ...finalPayload, model: expectedModelID, store: false, stream: true }
          : { ...finalPayload, model: expectedModelID, stream: true }
      },
    } as T
  }
  const snapshotRequestOptions = <T extends Pick<ProviderRequestOptions, "headers">>(
    options: T | undefined,
  ): T | undefined => {
    if (options === undefined) return undefined
    try {
      const snapshot = { ...options }
      const headers = snapshot.headers
      if (headers === undefined) return snapshot
      if (headers === null || typeof headers !== "object") {
        throw new Error("invalid headers")
      }
      const entries = Object.entries(headers)
      if (entries.some(([, value]) => value !== null && typeof value !== "string")) {
        throw new Error("invalid header value")
      }
      // Forward only a plain, detached snapshot. A retained object or stateful
      // Proxy cannot add Authorization after the guard and before SDK dispatch.
      return {
        ...snapshot,
        headers: Object.fromEntries(entries),
      }
    } catch {
      throw new Error("Ramp Router request headers are invalid")
    }
  }
  const requestModel = (
    model: RouterModel,
    options?: { apiKey?: string; headers?: Record<string, string | null> },
  ): RouterModel => {
    let composed: RouterModel
    try {
      // Pi composes models.json tuning into the Model passed to the provider.
      // Snapshot it before validation so a retained reference cannot change
      // what is checked versus what the selected adapter later consumes.
      composed = copyModel(model)
    } catch {
      throw new Error("Ramp Router model does not match this provider")
    }
    assertRequestCredential(options)
    if (
      composed.provider !== PROVIDER_ID ||
      (composed.api !== "openai-responses" && composed.api !== "anthropic-messages") ||
      composed.baseUrl !== modelBaseURL(composed.api, baseUrl)
    ) {
      // baseUrl is the destination for the credential checked above, not a
      // presentation/tuning override. Router endpoint changes must use the
      // Ramp config/env path, which scopes discovery and the private cache too.
      throw new Error("Ramp Router model does not match this provider")
    }
    const modelID = composed.id
    const canonical = currentModels.find((candidate) => candidate.id === modelID)
    if (!canonical) {
      throw new Error("Ramp Router model is not in the active catalog")
    }
    if (composed.api !== canonical.api) {
      throw new Error("Ramp Router model does not match this provider")
    }
    // Preserve Pi's validated models.json tuning while pinning the four
    // identity-bearing fields to the private active catalog. The adapter and
    // onPayload hooks receive a disposable copy, never that private authority.
    return {
      ...copyModel(canonical),
      name: composed.name,
      reasoning: composed.reasoning,
      ...(composed.thinkingLevelMap === undefined
        ? {}
        : { thinkingLevelMap: composed.thinkingLevelMap }),
      input: composed.input,
      cost: composed.cost,
      contextWindow: composed.contextWindow,
      maxTokens: composed.maxTokens,
      ...(composed.promptCache === undefined ? {} : { promptCache: composed.promptCache }),
      ...(composed.samplingParams === undefined
        ? {}
        : { samplingParams: composed.samplingParams }),
      ...(composed.compat === undefined ? {} : { compat: composed.compat }),
    }
  }
  const apis: Partial<Record<RouterApi, Promise<ProviderStreams>>> = {}
  const getApi = (api: RouterApi) =>
    (apis[api] ??= hostApi(api === "anthropic-messages" ? "anthropic" : "openai"))
  const guardedApi = (api: RouterApi): ProviderStreams => ({
    stream: (model, context, options) =>
      lazyStream(model, async () => {
        const requestOptions = snapshotRequestOptions(options)
        const canonical = requestModel(model as RouterModel, requestOptions)
        const expectedModelID = canonical.id
        if (canonical.api !== api) throw new Error("Ramp Router model does not match this provider")
        const connection = connectionFor(requestOptions!.apiKey!)
        return (await getApi(api)).stream(
          { ...canonical, baseUrl: modelBaseURL(api, connection.baseUrl) },
          context,
          guardedRequestOptions(expectedModelID, canonical.contextWindow, api, {
            ...requestOptions,
            apiKey: connection.apiKey,
          }),
        )
      }),
    streamSimple: (model, context, options) =>
      lazyStream(model, async () => {
        const requestOptions = snapshotRequestOptions(options)
        const canonical = requestModel(model as RouterModel, requestOptions)
        const expectedModelID = canonical.id
        if (canonical.api !== api) throw new Error("Ramp Router model does not match this provider")
        const connection = connectionFor(requestOptions!.apiKey!)
        return (await getApi(api)).streamSimple(
          { ...canonical, baseUrl: modelBaseURL(api, connection.baseUrl) },
          context,
          guardedRequestOptions(expectedModelID, canonical.contextWindow, api, {
            ...requestOptions,
            apiKey: connection.apiKey,
          }),
        )
      }),
  })
  const provider = createProvider({
    id: PROVIDER_ID,
    name: "Ramp Router",
    baseUrl,
    auth: {
      apiKey: envApiKeyAuth("Ramp Router API key", API_KEY_ENVS),
    },
    models: catalog.models,
    api: {
      "openai-responses": guardedApi("openai-responses"),
      "anthropic-messages": guardedApi("anthropic-messages"),
    },
  })
  const requestClassifier = (
    model: RouterClassifier,
    options?: { apiKey?: string; headers?: Record<string, string | null> },
  ): RouterClassifier => {
    let composed: RouterClassifier
    try {
      composed = structuredClone(model)
    } catch {
      throw new Error("Ramp Router model does not match this provider")
    }
    assertRequestCredential(options)
    if (
      composed.type !== "classifier" ||
      composed.provider !== PROVIDER_ID ||
      !Object.hasOwn(CLASSIFIER_HOSTS, composed.api) ||
      composed.baseUrl !== baseUrl
    ) {
      throw new Error("Ramp Router model does not match this provider")
    }
    const canonical = currentClassifiers.find(
      (candidate) => candidate.id === composed.id && candidate.api === composed.api,
    )
    if (!canonical) throw new Error("Ramp Router model is not in the active catalog")
    // As for chat, keep models.json presentation and pricing tuning but pin
    // identity and destination to the private catalog.
    return {
      ...structuredClone(canonical),
      name: composed.name,
      cost: composed.cost,
      contextWindow: composed.contextWindow,
    }
  }
  const guardedClassifierOptions = (
    expectedModelID: string,
    expectedContextWindow: number,
    options: ClassifierOptions | undefined,
  ): ClassifierOptions => {
    const transformPayload = options?.onPayload
    // Pi sends classifier calls outside its header hook, so attribute them here.
    const headers: Record<string, string | null> = { ...options?.headers }
    applyAttribution(headers, sessionAttributionHeaders(activeSession(), rampCliVersion))
    replaceHeader(headers, "user-agent", "ramp-cli-pi-provider")
    replaceHeader(headers, CONTEXT_WINDOW_CAPS_HEADER, listingMarker(expectedModelID, expectedContextWindow))
    return {
      ...options,
      headers,
      onPayload: async (payload, model) => {
        const replacement = await transformPayload?.(payload, model)
        const finalPayload = checkedPayload(
          replacement === undefined ? payload : replacement,
          expectedModelID,
        )
        let stream: unknown
        try {
          stream = Reflect.get(finalPayload, "stream")
        } catch {
          throw new Error("Ramp Router request payload violates provider invariants")
        }
        // System One and Decisions answer in one JSON response.
        if (stream !== undefined && stream !== false) {
          throw new Error("Ramp Router request payload violates provider invariants")
        }
        return { ...finalPayload, model: expectedModelID }
      },
    }
  }
  const classify = async (
    model: RouterClassifier,
    context: ClassifierContext,
    options?: ClassifierOptions,
  ): Promise<ClassifierResult> => {
    try {
      const requestOptions = snapshotRequestOptions(options)
      const canonical = requestClassifier(model, requestOptions)
      const hostClassifier = host.classifiers.get(canonical.api)
      if (!hostClassifier) {
        throw new Error("Update Pi to use classifier models through Ramp Router")
      }
      const connection = connectionFor(requestOptions!.apiKey!)
      return await hostClassifier.classify(
        { ...canonical, baseUrl: connection.baseUrl },
        context,
        guardedClassifierOptions(canonical.id, canonical.contextWindow, {
          ...requestOptions,
          apiKey: connection.apiKey,
        }),
      )
    } catch (error) {
      // Pi's contract: classify reports failures in its result, never rejects.
      return {
        api: typeof model?.api === "string" ? model.api : "",
        provider: PROVIDER_ID,
        model: typeof model?.id === "string" ? model.id : "",
        answers: {},
        stopReason: options?.signal?.aborted ? "aborted" : "error",
        errorMessage: error instanceof Error ? error.message : "Ramp Router classification failed",
        timestamp: Date.now(),
      }
    }
  }
  const hostRunsClassifier = (classifier: RouterClassifier) =>
    host.classifiers.has(classifier.api)
  // The warmer checks TTL and replay safety before calling our stream adapter.
  const getModels = () => copyModels(currentModels.map((model) => {
    const native = host.models.get(model.api)?.get(model.id)
    return withNativeModelMetadata(model, native)
  }))
  const registeredProvider = {
    ...provider,
    getModels,
    filterModels: (candidateModels: readonly RouterModel[], credential?: Credential) => {
      if (!credentialMatchesCatalog(credential)) return []
      const shownDefault = configuredDefaultModel()
      return candidateModels.filter((candidate) => isAvailableChatModel(candidate, shownDefault))
    },
    // Classifier members exist only on hosts that can run them; older Pi
    // reads getModels and never sees a classifier.
    ...(host.classifiers.size > 0
      ? {
          getAllModels: () => [...getModels(), ...structuredClone(currentClassifiers.filter(hostRunsClassifier))],
          filterAllModels: (
            candidates: readonly (Model<RouterApi> | RouterClassifier)[],
            credential?: Credential,
          ) => {
            if (!credentialMatchesCatalog(credential)) return []
            const shownDefault = configuredDefaultModel()
            return candidates.filter((candidate) =>
              candidate.type === "classifier"
                ? currentClassifiers.some(
                    (classifier) =>
                      classifier.id === candidate.id &&
                      classifier.api === candidate.api &&
                      hostRunsClassifier(classifier),
                  )
                : isAvailableChatModel(candidate, shownDefault),
            )
          },
          classify,
        }
      : {}),
    refreshModels: async ({
      credential,
      allowNetwork,
      signal,
      publish,
    }: RefreshModelsContext) => {
      if (signal.aborted) return
      // Pi runs an offline provider-scoped refresh immediately after /login,
      // /logout, or a runtime-key change. That phase must invalidate a catalog
      // discovered for another credential before inference can pair the new
      // key with the old business's models. If Pi has no stored credential,
      // resolve the environment-backed key exactly as inference does.
      const apiKey = allowNetwork
        ? resolvedCredentialApiKey(credential)
        : undefined
      const requestCredentialIdentity = apiKey
        ? credentialIdentity(apiKey)
        : undefined
      if (!allowNetwork) {
        const offlineApiKey = resolvedCredentialApiKey(credential)
        const offlineCredentialIdentity = offlineApiKey
          ? credentialIdentity(offlineApiKey)
          : undefined
        const matchesCatalog =
          offlineCredentialIdentity !== undefined &&
          offlineCredentialIdentity === catalogCredentialIdentity
        if (!matchesCatalog) {
          // Also invalidate the detached startup refresh. Runtime-only API key
          // changes are not visible in auth.json, but Pi always runs this
          // provider-scoped offline phase with the new credential.
          catalogGeneration.current += 1
        }
        await publish({
          // Always remove Pi's legacy provider-ID-only catalog. It cannot be
          // authenticated to this endpoint or credential.
          persist: null,
          ...(!matchesCatalog
            ? {
                update: () => {
                  adoptCatalog(undefined, undefined)
                },
              }
            : {}),
        })
        return
      }
      if (!apiKey) {
        throw new Error(
          `Configure Ramp Router with Pi /login or set ${API_KEY_ENVS[0]}`,
        )
      }
      const refreshGeneration = ++catalogGeneration.current
      const refreshed = await discoverModels(
        baseUrl,
        apiKey,
        rampCliVersion,
        modelView,
        host,
        connectionFor,
        signal,
      )
      if (signal.aborted) return
      if (refreshGeneration !== catalogGeneration.current) return
      if (signal.aborted || refreshGeneration !== catalogGeneration.current) return
      // Cross Pi's refresh-generation gate before mutating either catalog.
      // If /login or a newer refresh superseded this request, publish returns
      // false and the old response cannot touch the live or private cache.
      if (!(await publish({ persist: null }))) return
      if (signal.aborted || refreshGeneration !== catalogGeneration.current) return
      await publish({
        update: () => {
          if (
            signal.aborted ||
            refreshGeneration !== catalogGeneration.current
          ) return
          // Pi invokes update only after its refresh generation is still
          // current. Persist inside that generation-controlled callback so a
          // superseded response can never overwrite a newer credential's
          // private cache.
          try {
            writeModelCache(baseUrl, apiKey, refreshed, modelView)
          } catch {
            // The live provider refresh remains useful when its optional
            // startup cache cannot be updated.
          }
          adoptCatalog(refreshed, requestCredentialIdentity)
        },
      })
    },
  }

  return {
    registeredProvider,
    publishBackground: (
      generation: number,
      apiKey: string,
      refreshed: RouterCatalog,
    ): "published" | "opaque" | "rejected" => {
      if (generation !== catalogGeneration.current) return "rejected"
      const requestCredentialIdentity = credentialIdentity(apiKey)
      // This path has no Pi refresh-generation callback, so mutate live state
      // only when the credential can be revalidated synchronously in the same
      // JavaScript turn. Command-backed credentials still warm their scoped
      // cache, but wait for Pi's owned refresh before changing live models.
      const configuredIdentity = configuredCredentialIdentityNow()
      if (configuredIdentity === null) {
        try {
          writeModelCache(baseUrl, apiKey, refreshed, modelView)
        } catch {
          // The cache is an optional next-launch optimization.
        }
        return "opaque"
      }
      if (configuredIdentity !== requestCredentialIdentity) {
        return "rejected"
      }
      adoptCatalog(refreshed, requestCredentialIdentity)
      try {
        writeModelCache(baseUrl, apiKey, refreshed, modelView)
      } catch {
        // A safely published live catalog remains useful when storage fails.
      }
      return "published"
    },
  }
}

/** Replace a private file without exposing a partially-written value. */
function atomicWritePrivate(path: string, contents: string): void {
  const temporaryPath = `${path}.${process.pid}.${randomUUID()}.tmp`
  let descriptor: number | undefined
  try {
    descriptor = openSync(
      temporaryPath,
      fsConstants.O_WRONLY | fsConstants.O_CREAT | fsConstants.O_EXCL,
      0o600,
    )
    writeFileSync(descriptor, contents, { encoding: "utf8" })
    fsyncSync(descriptor)
    closeSync(descriptor)
    descriptor = undefined
    renameSync(temporaryPath, path)
  } finally {
    if (descriptor !== undefined) closeSync(descriptor)
    try {
      unlinkSync(temporaryPath)
    } catch (error) {
      if (
        !error ||
        typeof error !== "object" ||
        !("code" in error) ||
        error.code !== "ENOENT"
      ) {
        throw error
      }
    }
  }
}

function runtimeModelsPath(): string {
  const home = piHome()
  mkdirSync(home, { recursive: true, mode: 0o700 })
  const path = join(home, RUNTIME_MODELS_FILE)
  atomicWritePrivate(
    path,
    JSON.stringify({
      providers: {
        [PROVIDER_ID]: {
          name: "Ramp Router",
          api: "openai-responses",
          baseUrl: DEFAULT_BASE_URL,
          models: [],
        },
      },
    }),
  )
  return path
}

/** Resolve only Router's request credential without refreshing any provider. */
async function routerApiKey(): Promise<string | undefined> {
  const home = piHome()
  const authPath = join(home, "auth.json")
  const storedCredential = readStoredCredential(PROVIDER_ID, authPath)
  const runtime = await ModelRuntime.create({
    authPath,
    modelsPath: runtimeModelsPath(),
    refreshOnCreate: false,
    allowModelNetwork: false,
  })
  const resolved = await runtime.getAuth(PROVIDER_ID)
  if (resolved?.auth.apiKey) return resolved.auth.apiKey

  // Match Pi's real inference precedence. Once a provider has any stored
  // credential, an incompatible or unresolved value is authoritative failure;
  // Pi does not silently switch to an ambient key for the same provider.
  return storedCredential === undefined
    ? firstEnvironmentValue(API_KEY_ENVS)
    : undefined
}

async function routerCredentialIsCurrent(apiKey: string): Promise<boolean> {
  try {
    const stored = readStoredCredential(
      PROVIDER_ID,
      join(piHome(), "auth.json"),
    )
    // Avoid Pi's process-wide credential-store cache for the ordinary literal
    // form written by ramp-cli. This makes an external configure/login visible
    // even when it lands within the filesystem timestamp resolution window.
    if (
      stored?.type === "api_key" &&
      typeof stored.key === "string" &&
      !stored.key.startsWith("!") &&
      !stored.key.includes("$")
    ) {
      return stored.key === apiKey
    }
    if (stored === undefined) {
      return firstEnvironmentValue(API_KEY_ENVS) === apiKey
    }
    return (await routerApiKey()) === apiKey
  } catch {
    return false
  }
}

/**
 * Return the identity of a synchronously observable configured credential.
 * `null` means Pi must resolve a template/command asynchronously, so callers
 * retain the async checks around publication instead of guessing.
 */
function configuredCredentialIdentityNow(): string | undefined | null {
  try {
    const stored = readStoredCredential(
      PROVIDER_ID,
      join(piHome(), "auth.json"),
    )
    if (stored === undefined) {
      const environmentKey = firstEnvironmentValue(API_KEY_ENVS)
      return environmentKey ? credentialIdentity(environmentKey) : undefined
    }
    if (stored.type === "api_key" && typeof stored.key === "string") {
      if (stored.key.startsWith("!")) return null
      const storedEnvironment = stored.env
      if (
        storedEnvironment !== undefined &&
        (storedEnvironment === null ||
          typeof storedEnvironment !== "object" ||
          Array.isArray(storedEnvironment) ||
          Object.values(storedEnvironment).some(
            (value) => typeof value !== "string",
          ))
      ) return null
      const resolved = resolveCredentialTemplate(
        stored.key,
        storedEnvironment as Record<string, string> | undefined,
      )
      return resolved === undefined ? undefined : credentialIdentity(resolved)
    }
    return null
  } catch {
    return null
  }
}

/** Match Pi's non-command config interpolation without executing anything. */
function resolveCredentialTemplate(
  value: string,
  environment?: Record<string, string>,
): string | undefined {
  let resolved = ""
  for (let index = 0; index < value.length;) {
    if (value[index] !== "$") {
      resolved += value[index]
      index += 1
      continue
    }
    const next = value[index + 1]
    if (next === "$" || next === "!") {
      resolved += next
      index += 2
      continue
    }
    if (next === "{") {
      const end = value.indexOf("}", index + 2)
      if (end >= 0) {
        const name = value.slice(index + 2, end)
        if (/^[A-Za-z_][A-Za-z0-9_]*$/.test(name)) {
          const environmentValue = environment?.[name] || process.env[name]
          if (!environmentValue) return undefined
          resolved += environmentValue
          index = end + 1
          continue
        }
      }
      resolved += "$"
      index += 1
      continue
    }
    const name = value.slice(index + 1).match(/^[A-Za-z_][A-Za-z0-9_]*/)?.[0]
    if (name) {
      const environmentValue = environment?.[name] || process.env[name]
      if (!environmentValue) return undefined
      resolved += environmentValue
      index += name.length + 1
      continue
    }
    resolved += "$"
    index += 1
  }
  return resolved
}

function cacheIdentityKey(): Buffer | undefined {
  const home = piHome()
  mkdirSync(home, { recursive: true, mode: 0o700 })
  const path = join(home, MODEL_CACHE_KEY_FILE)
  if (cacheIdentityState?.path === path) {
    return cacheIdentityState.persistent ? cacheIdentityState.key : undefined
  }

  const readExisting = (): Buffer | undefined => {
    const encoded = readPrivateFile(path, MAX_MODEL_CACHE_KEY_BYTES)
    if (encoded === undefined || !/^[0-9a-f]{64}\n?$/.test(encoded)) {
      return undefined
    }
    return Buffer.from(encoded.trimEnd(), "hex")
  }

  const existing = readExisting()
  if (existing) {
    cacheIdentityState = { path, key: existing, persistent: true }
    return existing
  }

  const temporaryPath = `${path}.${process.pid}.${randomUUID()}.tmp`
  let descriptor: number | undefined
  try {
    const generated = randomBytes(32)
    descriptor = openSync(
      temporaryPath,
      fsConstants.O_WRONLY | fsConstants.O_CREAT | fsConstants.O_EXCL,
      0o600,
    )
    writeFileSync(descriptor, `${generated.toString("hex")}\n`, {
      encoding: "utf8",
    })
    fsyncSync(descriptor)
    closeSync(descriptor)
    descriptor = undefined

    try {
      // link(2) gives this initialization create-if-absent semantics. A plain
      // rename could replace another simultaneous launch's identity key.
      linkSync(temporaryPath, path)
      cacheIdentityState = { path, key: generated, persistent: true }
      return generated
    } catch (error) {
      const code =
        error && typeof error === "object" && "code" in error
          ? error.code
          : undefined
      if (code === "EEXIST") {
        const concurrent = readExisting()
        if (concurrent) {
          cacheIdentityState = { path, key: concurrent, persistent: true }
          return concurrent
        }
      }
      // Atomic no-replace publication requires hard links. Valid homes on
      // filesystems without them still get live discovery, but skip the
      // optional persistent cache rather than exposing a partial key or
      // leaving a crash-stale lock that blocks every later launch.
      cacheIdentityState = { path, persistent: false }
      return undefined
    }
  } catch {
    cacheIdentityState = { path, persistent: false }
    return undefined
  } finally {
    if (descriptor !== undefined) {
      try {
        closeSync(descriptor)
      } catch {
        // Persistent cache initialization is optional.
      }
    }
    try {
      unlinkSync(temporaryPath)
    } catch {
      // A unique owner-private temp may remain after an I/O failure, but it
      // contains only random cache-auth material and is never consumed.
    }
  }
}

function credentialIdentity(apiKey: string): string {
  return createHmac("sha256", PROCESS_CREDENTIAL_IDENTITY_KEY)
    .update(apiKey)
    .digest("hex")
}

function cacheCredentialIdentity(apiKey: string): string | undefined {
  const key = cacheIdentityKey()
  return key === undefined
    ? undefined
    : createHmac("sha256", key).update(apiKey).digest("hex")
}

function cachedCostRates(value: unknown): ModelCostRates | undefined {
  if (!value || typeof value !== "object") return undefined
  const cost = value as Record<string, unknown>
  const costKeys = ["input", "output", "cacheRead", "cacheWrite"] as const
  if (
    Object.keys(cost).length !== costKeys.length ||
    !costKeys.every(
      (key) =>
        typeof cost[key] === "number" &&
        Number.isFinite(cost[key]) &&
        cost[key] >= 0,
    )
  ) {
    return undefined
  }
  return {
    input: cost.input as number,
    output: cost.output as number,
    cacheRead: cost.cacheRead as number,
    cacheWrite: cost.cacheWrite as number,
  }
}

function cachedCost(value: unknown): RouterModel["cost"] | undefined {
  if (!value || typeof value !== "object") return undefined
  const { tiers, ...rates } = value as Record<string, unknown>
  const parsedRates = cachedCostRates(rates)
  if (!parsedRates) return undefined
  if (tiers === undefined) return parsedRates
  if (!Array.isArray(tiers)) return undefined
  const parsedTiers: ModelCostTier[] = []
  for (const tier of tiers) {
    if (!tier || typeof tier !== "object") return undefined
    const { inputTokensAbove, ...tierRates } = tier as Record<string, unknown>
    if (
      typeof inputTokensAbove !== "number" ||
      !Number.isSafeInteger(inputTokensAbove) ||
      inputTokensAbove < 0
    ) return undefined
    const parsedTierRates = cachedCostRates(tierRates)
    if (!parsedTierRates) return undefined
    parsedTiers.push({ inputTokensAbove, ...parsedTierRates })
  }
  return { ...parsedRates, tiers: parsedTiers }
}

function cachedRouterModel(value: unknown, baseUrl: string): RouterModel | undefined {
  if (!value || typeof value !== "object") return undefined
  const model = value as Record<string, unknown>
  const allowedKeys = new Set([
    "id",
    "name",
    "api",
    "provider",
    "routerOwner",
    "routerHidden",
    "baseUrl",
    "reasoning",
    "thinkingLevelMap",
    "input",
    "cost",
    "contextWindow",
    "maxTokens",
  ])
  if (
    Object.keys(model).some((key) => !allowedKeys.has(key)) ||
    typeof model.id !== "string" ||
    !model.id ||
    typeof model.name !== "string" ||
    model.provider !== PROVIDER_ID ||
    (model.routerOwner !== "anthropic" && model.routerOwner !== "openai" && model.routerOwner !== "other") ||
    (model.routerHidden !== undefined && model.routerHidden !== true) ||
    (model.api !== "openai-responses" && model.api !== "anthropic-messages") ||
    (model.routerOwner === "anthropic" && model.api !== "anthropic-messages") ||
    (model.routerOwner !== "anthropic" && model.api !== "openai-responses") ||
    model.baseUrl !== modelBaseURL(model.api as RouterApi, baseUrl) ||
    typeof model.reasoning !== "boolean" ||
    typeof model.contextWindow !== "number" ||
    !Number.isSafeInteger(model.contextWindow) ||
    model.contextWindow <= 0 ||
    typeof model.maxTokens !== "number" ||
    !Number.isSafeInteger(model.maxTokens) ||
    model.maxTokens <= 0 ||
    !Array.isArray(model.input) ||
    model.input.length === 0 ||
    !model.input.every((kind) => kind === "text" || kind === "image")
  ) {
    return undefined
  }

  const cost = cachedCost(model.cost)
  if (!cost) return undefined

  let restoredThinkingLevelMap: ThinkingLevelMap | undefined
  if (model.reasoning) {
    if (!model.thinkingLevelMap || typeof model.thinkingLevelMap !== "object") {
      return undefined
    }
    const mapping = model.thinkingLevelMap as Record<string, unknown>
    if (
      Object.keys(mapping).length !== PI_THINKING_LEVELS.length ||
      !PI_THINKING_LEVELS.every(
        (level) => {
          const expected = level === "off" ? "none" : level
          return (
            Object.hasOwn(mapping, level) &&
            (mapping[level] === null || mapping[level] === expected)
          )
        },
      )
    ) {
      return undefined
    }
    restoredThinkingLevelMap = Object.fromEntries(
      PI_THINKING_LEVELS.map((level) => [level, mapping[level] as string | null]),
    )
  } else if (model.thinkingLevelMap !== undefined) {
    return undefined
  }

  return {
    id: model.id,
    name: model.name,
    api: model.api as RouterApi,
    provider: PROVIDER_ID,
    routerOwner: model.routerOwner as RouterOwner,
    ...(model.routerHidden ? { routerHidden: true as const } : {}),
    baseUrl: modelBaseURL(model.api as RouterApi, baseUrl),
    reasoning: model.reasoning,
    ...(restoredThinkingLevelMap
      ? { thinkingLevelMap: restoredThinkingLevelMap }
      : {}),
    input: [...model.input] as RouterModel["input"],
    cost,
    contextWindow: model.contextWindow,
    maxTokens: model.maxTokens,
  }
}

// System One reads text only; Decisions also judges images.
function cachedClassifierInput(api: ClassifierApi, input: unknown[]): boolean {
  const allowed = api === "openai-decisions" ? ["text", "image"] : ["text"]
  // Router does not fix the order of a model's modalities.
  return (
    input.includes("text") &&
    new Set(input).size === input.length &&
    input.every((kind) => allowed.includes(kind as string))
  )
}

function cachedRouterClassifier(value: unknown, baseUrl: string): RouterClassifier | undefined {
  if (!value || typeof value !== "object") return undefined
  const classifier = value as Record<string, unknown>
  const allowedKeys = new Set([
    "type", "id", "name", "api", "provider", "baseUrl", "input", "cost", "contextWindow",
  ])
  if (
    Object.keys(classifier).some((key) => !allowedKeys.has(key)) ||
    classifier.type !== "classifier" ||
    typeof classifier.id !== "string" ||
    !classifier.id ||
    typeof classifier.name !== "string" ||
    typeof classifier.api !== "string" ||
    !Object.hasOwn(CLASSIFIER_HOSTS, classifier.api) ||
    classifier.provider !== PROVIDER_ID ||
    classifier.baseUrl !== baseUrl ||
    !Array.isArray(classifier.input) ||
    !cachedClassifierInput(classifier.api as ClassifierApi, classifier.input) ||
    typeof classifier.contextWindow !== "number" ||
    !Number.isSafeInteger(classifier.contextWindow) ||
    classifier.contextWindow <= 0
  ) {
    return undefined
  }
  const cost = cachedCost(classifier.cost)
  if (!cost) return undefined
  return {
    type: "classifier",
    id: classifier.id,
    name: classifier.name,
    api: classifier.api as ClassifierApi,
    provider: PROVIDER_ID,
    baseUrl,
    input: classifier.input as RouterClassifier["input"],
    cost,
    contextWindow: classifier.contextWindow,
  }
}

const EMPTY_CATALOG: RouterCatalog = { models: [], classifiers: [] }

function readModelCache(
  baseUrl: string,
  apiKey: string,
  modelView: string | undefined,
): RouterCatalog {
  try {
    const expectedCredentialIdentity = cacheCredentialIdentity(apiKey)
    if (expectedCredentialIdentity === undefined) return EMPTY_CATALOG
    const serialized = readPrivateFile(
      join(piHome(), MODEL_CACHE_FILE),
      MAX_MODEL_CACHE_BYTES,
    )
    if (serialized === undefined) return EMPTY_CATALOG
    const parsed: unknown = JSON.parse(serialized)
    if (!parsed || typeof parsed !== "object") return EMPTY_CATALOG
    const cache = parsed as {
      version?: unknown
      baseUrl?: unknown
      credentialIdentity?: unknown
      modelView?: unknown
      models?: unknown
      classifiers?: unknown
      contextWindowCaps?: unknown
    }
    if (
      cache.version !== MODEL_CACHE_VERSION ||
      cache.baseUrl !== baseUrl ||
      cache.modelView !== modelView ||
      cache.credentialIdentity !== expectedCredentialIdentity ||
      !Array.isArray(cache.models) ||
      !Array.isArray(cache.classifiers)
    ) {
      return EMPTY_CATALOG
    }
    const models = cache.models.map((model) => cachedRouterModel(model, baseUrl))
    const classifiers = cache.classifiers.map((classifier) =>
      cachedRouterClassifier(classifier, baseUrl),
    )
    if (
      !models.every((model): model is RouterModel => model !== undefined) ||
      !classifiers.every((classifier): classifier is RouterClassifier => classifier !== undefined)
    ) {
      return EMPTY_CATALOG
    }
    if (
      new Set(models.map((model) => model.id)).size !== models.length ||
      new Set(classifiers.map((classifier) => classifier.id)).size !== classifiers.length
    ) {
      return EMPTY_CATALOG
    }
    // A cache written before the marker existed has none, so nothing is echoed.
    return {
      models,
      classifiers,
      ...(typeof cache.contextWindowCaps === "string" && cache.contextWindowCaps
        ? { contextWindowCaps: cache.contextWindowCaps }
        : {}),
    }
  } catch {
    return EMPTY_CATALOG
  }
}

function writeModelCache(
  baseUrl: string,
  apiKey: string,
  catalog: RouterCatalog,
  modelView: string | undefined,
): void {
  const persistentCredentialIdentity = cacheCredentialIdentity(apiKey)
  if (persistentCredentialIdentity === undefined) return
  const home = piHome()
  mkdirSync(home, { recursive: true, mode: 0o700 })
  const path = join(home, MODEL_CACHE_FILE)
  atomicWritePrivate(
    path,
    JSON.stringify({
      version: MODEL_CACHE_VERSION,
      baseUrl,
      credentialIdentity: persistentCredentialIdentity,
      modelView,
      models: catalog.models,
      classifiers: catalog.classifiers,
      contextWindowCaps: catalog.contextWindowCaps,
    }),
  )
}

async function discoverModels(
  baseUrl: string,
  apiKey: string,
  rampCliVersion: string | undefined,
  modelView: string | undefined,
  host: HostSupport,
  connectionFor: (key: string) => RouterConnection,
  signal?: AbortSignal,
): Promise<RouterCatalog> {
  const connection = connectionFor(apiKey)
  const discovered = await discoverRouterCatalog({
    baseURL: connection.baseUrl,
    apiKey: connection.apiKey,
    ...(rampCliVersion ? { rampCliVersion } : {}),
    ...(modelView ? { modelView } : {}),
    ...(signal ? { signal } : {}),
  })
  return toPiCatalog(discovered, baseUrl, host)
}

export default async function registerRouterProvider(pi: ExtensionAPI): Promise<void> {
  // The environment still wins, so a one-off run against another stack does
  // not require rewriting the file.
  const configured = configuredRouter()
  const environmentBaseUrl = environmentOverride(
    firstEnvironmentValue(BASE_URL_ENVS),
    configured.baseUrl,
  )
  const baseUrl = normalizeBaseURL(
    environmentBaseUrl ?? configured.baseUrl ?? DEFAULT_BASE_URL,
  )
  // A recorded dashboard belongs to the recorded Router, not to an
  // environment override aimed at another stack.
  const usageOrigin = environmentBaseUrl ? undefined : configured.usageBaseUrl
  const rampCliVersion = configured.rampCliVersion
  const modelView = configured.modelView
  const connectionFor = (key: string) => resolveRouterConnection(baseUrl, key, configured)
  let usageBaseUrl = baseUrl
  try {
    usageBaseUrl = directRouterURL(baseUrl)
  } catch {
    // Keep Pi usable with other providers. The credential resolver still
    // rejects this endpoint before any discovery, inference, or usage call.
  }
  const usageApiKey = async () => {
    const key = await routerApiKey()
    return key ? connectionFor(key).usageApiKey : undefined
  }

  // Resolve Router's credential through Pi's own auth machinery without
  // refreshing any provider. The private cache is scoped to both endpoint and
  // credential, so switching stacks or businesses can never restore models
  // from the previous caller while the fresh catalog is still loading.
  let apiKey: string | undefined
  let startupCredentialIdentity: string | undefined
  let startupCatalog = EMPTY_CATALOG
  let restoredCatalog = false
  const catalogGeneration: CatalogGeneration = { current: 0 }
  const host = await hostSupport()
  try {
    if (!supportsRuntimeModelBootstrap(PI_VERSION)) {
      throw new Error("Pi host does not support isolated model bootstrap")
    }
    apiKey = await routerApiKey()
    if (!apiKey) throw new Error("Ramp Router credential is unavailable")
    startupCredentialIdentity = credentialIdentity(apiKey)
    startupCatalog = readModelCache(baseUrl, apiKey, modelView)
    restoredCatalog = startupCatalog.models.length > 0

    // Match Pi's own network policy exactly: the CLI implements --offline by
    // defining PI_OFFLINE, and its ModelRuntime treats any defined value as
    // disabled. Only an uncached online launch waits, under a startup-specific
    // deadline; cached launches refresh after registration below.
    if (!restoredCatalog && process.env.PI_OFFLINE === undefined) {
      startupCatalog = await discoverModels(
        baseUrl,
        apiKey,
        rampCliVersion,
        modelView,
        host,
        connectionFor,
        AbortSignal.timeout(STARTUP_DISCOVERY_TIMEOUT_MS),
      )
      if (!(await routerCredentialIsCurrent(apiKey))) {
        startupCatalog = EMPTY_CATALOG
        apiKey = undefined
        throw new Error("Ramp Router credential changed during discovery")
      }
      if (startupCatalog.models.length > 0) writeModelCache(baseUrl, apiKey, startupCatalog, modelView)
    }
  } catch {
    // A malformed local store or unavailable Router must not prevent Pi from
    // starting with another provider.
  }

  const shouldRefreshInBackground = Boolean(
    apiKey &&
    restoredCatalog &&
    process.env.PI_OFFLINE === undefined,
  )
  // Reserve the startup refresh before registration. If Pi immediately starts
  // a host refresh while registering this provider, that newer refresh bumps
  // the shared generation and wins deterministically.
  const backgroundGeneration = shouldRefreshInBackground
    ? ++catalogGeneration.current
    : undefined

  // Pi classifier calls carry no session, so remember the active one.
  let activeSession: SessionManager | undefined
  const { registeredProvider, publishBackground } = routerProvider(
    baseUrl,
    startupCatalog,
    catalogGeneration,
    host,
    () => activeSession,
    connectionFor,
    startupCredentialIdentity,
    rampCliVersion,
    modelView,
  )
  pi.registerProvider(registeredProvider)
  registerUsageWidget(pi, {
    baseURL: usageBaseUrl,
    ...(usageOrigin ? { usageOrigin } : {}),
    ...(rampCliVersion ? { rampCliVersion } : {}),
    resolveAPIKey: usageApiKey,
  })

  // Extension factories run before session_start, which is the first point at
  // which Pi exposes its ModelRegistry. A cached startup refresh can update the
  // provider closure immediately, then ask Pi to rebuild only this provider's
  // availability snapshot once the registry exists. Never re-register here:
  // native registration triggers an unscoped refresh of every provider.
  let snapshotRegistry:
    | { refresh(options: { providers: readonly string[]; allowNetwork: boolean }): Promise<unknown> }
    | undefined
  let snapshotRefreshPending = false
  let snapshotRefreshRunning = false
  const flushSnapshotRefresh = () => {
    if (
      !snapshotRegistry ||
      !snapshotRefreshPending ||
      snapshotRefreshRunning
    ) return
    snapshotRefreshPending = false
    snapshotRefreshRunning = true
    void snapshotRegistry.refresh({
      providers: [PROVIDER_ID],
      allowNetwork: false,
    }).catch(() => {
      // Live getModels/request guards are already current. A picker snapshot
      // refresh is best-effort and the next Pi refresh will reconcile it.
    }).finally(() => {
      snapshotRefreshRunning = false
      if (snapshotRefreshPending) flushSnapshotRefresh()
    })
  }
  const requestSnapshotRefresh = () => {
    snapshotRefreshPending = true
    flushSnapshotRefresh()
  }
  // The organization default is applied per new conversation through Pi's
  // own `setModel`, which from 0.84.3 changes this session's model (and
  // records it in the session, so a later resume keeps it) without touching
  // the configured default. Resumed, forked, and reloaded sessions never
  // qualify, and a switch the user makes afterwards stands. Fetched in the
  // background from here on, so a slow Router never holds up a session start.
  const workspaceDefaults = workspaceDefaultCache({
    usageOrigin: usageOrigin ?? usageOriginFromBaseURL(usageBaseUrl),
    resolveAPIKey: usageApiKey,
    ...(rampCliVersion ? { rampCliVersion } : {}),
  })
  const appliesWorkspaceDefault =
    Boolean(apiKey) &&
    process.env.PI_OFFLINE === undefined &&
    supportsSessionScopedSetModel(PI_VERSION) &&
    typeof pi.on === "function" &&
    typeof pi.setModel === "function"
  if (appliesWorkspaceDefault) workspaceDefaults.prefetch()
  const startOnWorkspaceDefault = applyWorkspaceDefaultOnSessionStart({
    providerId: PROVIDER_ID,
    defaults: workspaceDefaults,
    setModel: (model) => pi.setModel(model as Model<any>),
  })
  pi.on?.("session_start", async (event, context) => {
    activeSession = context.sessionManager
    snapshotRegistry = context.modelRegistry
    flushSnapshotRefresh()
    if (appliesWorkspaceDefault) await startOnWorkspaceDefault(event, context)
  })
  // Pi's header hook does not say which requests summarize a compaction, so
  // label every Router request a session makes between session_before_compact
  // and the compaction's end. Pi awaits the compaction before the session's
  // next request, and classifier calls do not pass through the header hook.
  // A cancelling extension ends in session_compact_failed from Pi 0.84.3. Older
  // Pi fires no end event, so the window also closes when the session starts
  // any other request through this hook: an agent turn or a /tree summary.
  const compactions = new Map<ExtensionContext["sessionManager"], AbortSignal>()
  const endCompaction = (_event: unknown, context: ExtensionContext) => {
    compactions.delete(context.sessionManager)
  }
  pi.on?.("session_before_compact", (event, context) => {
    const session = context.sessionManager
    const { signal } = event
    if (signal.aborted) return
    compactions.set(session, signal)
    signal.addEventListener("abort", () => {
      if (compactions.get(session) === signal) compactions.delete(session)
    }, { once: true })
  })
  pi.on?.("session_compact", endCompaction)
  pi.on?.("session_compact_failed", endCompaction)
  pi.on?.("agent_start", endCompaction)
  pi.on?.("turn_start", endCompaction)
  pi.on?.("session_before_tree", endCompaction)

  pi.on?.("session_shutdown", () => {
    activeSession = undefined
    compactions.clear()
  })

  // A cached launch never waits on the network. Refresh only Router directly,
  // then replace live state under the same credential/generation fence. The
  // private cache is an optional next-launch optimization, not a prerequisite
  // for using the newer catalog in this process.
  if (apiKey && backgroundGeneration !== undefined) {
    void discoverModels(baseUrl, apiKey, rampCliVersion, modelView, host, connectionFor)
      .then(async (refreshed) => {
        if (refreshed.models.length > 0) {
          // Pi resolves auth again for inference. If /login or a concurrent
          // configure switched credentials while discovery was in flight,
          // publishing the old caller's catalog would make selectable models
          // disagree with the credential the request will actually use.
          if (!(await routerCredentialIsCurrent(apiKey))) return
          if (backgroundGeneration !== catalogGeneration.current) return
          const publication = publishBackground(
            backgroundGeneration,
            apiKey,
            refreshed,
          )
          if (publication === "published") requestSnapshotRefresh()
        }
      })
      .catch(() => {
        // The restored catalog remains active after a background failure.
      })
  }

  pi.on?.("before_provider_headers", (event, context) => {
    if (context.model?.provider !== PROVIDER_ID) return
    applyAttribution(
      event.headers,
      sessionAttributionHeaders(context.sessionManager, rampCliVersion),
    )
    replaceHeader(
      event.headers,
      REQUEST_CLASS_HEADER,
      compactions.has(context.sessionManager) ? "compaction" : undefined,
    )
  })
}

export { discoverRouterModels, normalizeBaseURL } from "./discovery.ts"
