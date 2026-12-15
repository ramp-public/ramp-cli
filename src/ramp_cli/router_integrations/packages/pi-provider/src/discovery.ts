import type { ModelCost, ModelCostRates } from "@earendil-works/pi-ai"

export type RouterEffort = {
  value: string
  description: string
}

/** US dollars per million tokens, as published by Router. */
export type RouterPricing = ModelCost

export type RouterModelMetadata = {
  schemaVersion: number
  displayName: string
  /** The provider's public label. "vertex" is shown as "Google Agent
   * Platform", so this cannot be derived from the id. */
  providerDisplayName: string
  description?: string
  /** Router's stable presentation order. Not a quality ranking. */
  listingOrder: number
  /** Router's full window, except GPT's stated standard-price input cap. */
  contextWindow: number
  maxOutputTokens: number
  inputModalities: string[]
  outputModalities: string[]
  toolCalls?: boolean
  reasoningEfforts: RouterEffort[]
  defaultEffort?: string
  reasoningSummaryValues: string[]
  reasoningInclude: string[]
  pricing?: RouterPricing
  /** "active", "deprecated" or "retired" as Router records it. */
  status?: string
  temperature?: boolean
  /** Release date as YYYY-MM-DD, from the model object's created timestamp. */
  releaseDate?: string
}

export type RouterModel = {
  id: string
  ownedBy?: string
  /**
   * Router describes every model it serves, so this is always present.
   * Guessing a model's efforts or limits from the shape of its name produced
   * answers that were confidently wrong, and refusing to guess is the point.
   */
  metadata: RouterModelMetadata
  /** Outside Router's compact view: callable, but kept out of the picker. */
  hidden?: true
}

/**
 * The typed-question APIs Router serves. Pi's adapter for each is chosen by
 * this name: System One for TypeSafe's Jev, Decisions for OpenAI.
 */
export type RouterClassifierApi = "typesafe-system-one" | "openai-decisions"

/** What Pi needs to describe a classifier such as TypeSafe's Jev. */
export type RouterClassifierMetadata = {
  displayName: string
  providerDisplayName: string
  contextWindow: number
  inputModalities: string[]
  pricing?: RouterPricing
}

export type RouterClassifier = {
  id: string
  ownedBy?: string
  api: RouterClassifierApi
  metadata: RouterClassifierMetadata
}

export type RouterCatalog = {
  models: RouterModel[]
  classifiers: RouterClassifier[]
  /** Router's context-window caps marker for this listing, verbatim. */
  contextWindowCaps?: string
}

type OpenAIModel = {
  id?: unknown
  owned_by?: unknown
  created?: unknown
  router?: unknown
}

type OpenAIModelList = {
  data?: unknown
}

const DEFAULT_DISCOVERY_TIMEOUT_MS = 10_000
// Telemetry only: Router records the CLI version that wrote this plugin's
// config and grants nothing for it.
export const RAMP_CLI_VERSION_HEADER = "X-Gateway-Ramp-Cli-Version"
const MODEL_VIEW_HEADER = "X-Gateway-Model-View"
/** Router marks whether a listing was capped; echoed on inference as an analysis label. */
export const CONTEXT_WINDOW_CAPS_HEADER = "X-Router-Context-Window-Caps"

/** The metadata shape this client understands. */
const SUPPORTED_SCHEMA_VERSION = 1
const GPT_MODEL_ID = /(?:^|[/:.])gpt-/

export function normalizeBaseURL(value: string): string {
  const url = new URL(value)
  url.hash = ""
  url.search = ""
  url.pathname = url.pathname.replace(/\/+$/, "")
  if (!url.pathname.endsWith("/v1")) {
    url.pathname = `${url.pathname}/v1`.replace(/\/+/g, "/")
  }
  return url.toString().replace(/\/$/, "")
}

function record(value: unknown): Record<string, unknown> {
  return typeof value === "object" && value !== null
    ? (value as Record<string, unknown>)
    : {}
}

function text(value: unknown): string | undefined {
  return typeof value === "string" && value.length > 0 ? value : undefined
}

function count(value: unknown): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value > 0
    ? value
    : undefined
}

function nonNegativeCount(value: unknown): number | undefined {
  return typeof value === "number" && Number.isSafeInteger(value) && value >= 0
    ? value
    : undefined
}

function flag(value: unknown): boolean | undefined {
  return typeof value === "boolean" ? value : undefined
}

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((item): item is string => typeof item === "string") : []
}

function rate(value: unknown): number | undefined {
  if (typeof value !== "string" || value.length === 0) return undefined
  // Router publishes exact decimal strings, including ratios such as "5/4",
  // so that no rate is rounded before a client chooses how to show it.
  const [numerator, denominator] = value.split("/")
  const parsed =
    denominator === undefined ? Number(numerator) : Number(numerator) / Number(denominator)
  return Number.isFinite(parsed) ? parsed : undefined
}

function isoDate(value: unknown): string | undefined {
  // The model object carries a Unix timestamp; clients want a calendar date.
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) return undefined
  return new Date(value * 1000).toISOString().slice(0, 10)
}

function pricingRates(value: unknown): ModelCostRates | undefined {
  const rates = record(value)
  const input = rate(rates.input)
  const output = rate(rates.output)
  if (input === undefined || output === undefined) return undefined
  return {
    input,
    output,
    cacheRead: rate(rates.cache_read_input) ?? 0,
    // Anthropic rows publish writes per TTL and leave cache_write_input at 0.
    // Pi prices 1h writes itself (2x input), so the 5m rate is its base rate.
    cacheWrite: rate(rates.cache_write_input) || rate(rates.cache_write_input_5m) || 0,
  }
}

function pricing(value: unknown): RouterPricing | undefined {
  const rates = pricingRates(value)
  if (!rates) return undefined
  const bands = record(value)
  const threshold = count(bands.long_context_token_threshold)
  const longContext = pricingRates(bands.long_context)
  return {
    ...rates,
    ...(threshold !== undefined && longContext !== undefined
      ? { tiers: [{ inputTokensAbove: threshold, ...longContext }] }
      : {}),
  }
}

function efforts(value: unknown): RouterEffort[] {
  if (!Array.isArray(value)) return []
  const parsed: RouterEffort[] = []
  for (const raw of value) {
    const entry = record(raw)
    const effort = text(entry.value)
    if (effort) {
      parsed.push({ value: effort, description: text(entry.description) ?? "" })
    }
  }
  return parsed
}

/**
 * Read Router's description of one model.
 *
 * A missing or unrecognized schema is an error rather than a cue to fall back.
 * Router publishes this for everything it serves, so its absence means the two
 * are out of step, and configuring an agent from guesses would hide that until
 * a request failed.
 */
export function parseRouterMetadata(
  value: unknown,
  created: unknown,
  identifier: string,
): RouterModelMetadata {
  const router = record(value)
  if (router.schema_version !== SUPPORTED_SCHEMA_VERSION) {
    throw new Error(
      `Ramp Router described ${identifier} in a format this plugin does not ` +
        `understand. Update the Ramp CLI and restart.`,
    )
  }

  const limits = record(router.limits)
  const capabilities = record(router.capabilities)
  const modalities = record(capabilities.modalities)
  const tools = record(capabilities.tools)
  const reasoning = record(capabilities.reasoning)
  const summary = record(reasoning.summary)
  const continuation = record(reasoning.continuation)

  const description = text(router.description)
  const contextWindow = count(limits.context_window)
  const maxOutputTokens = count(limits.max_output_tokens)
  if (contextWindow === undefined || maxOutputTokens === undefined) {
    // A guessed window makes a client truncate or over-promise against a
    // boundary the model does not have, so an unstated one is an error.
    throw new Error(`Ramp Router did not state token limits for ${identifier}`)
  }
  const toolCalls = flag(tools.supported)
  const defaultEffort = text(reasoning.default_effort)
  const rates = pricing(router.pricing)
  const priceBands = record(router.pricing)
  const longContextThreshold = count(priceBands.long_context_token_threshold)
  // Provider identity outranks request aliases; readable labels are not model ids.
  const contextCap =
    longContextThreshold !== undefined &&
    GPT_MODEL_ID.test(text(router.provider_model) ?? text(router.request_name) ?? identifier) &&
    pricingRates(priceBands.long_context) !== undefined
      ? longContextThreshold
      : contextWindow
  const status = text(router.status)
  const temperature = flag(capabilities.temperature)
  const releaseDate = isoDate(created)

  return {
    schemaVersion: SUPPORTED_SCHEMA_VERSION,
    displayName: text(router.display_name) ?? "",
    providerDisplayName: text(router.provider_display_name) ?? "",
    listingOrder: nonNegativeCount(record(router.listing).order) ?? Number.MAX_SAFE_INTEGER,
    inputModalities: strings(modalities.input),
    outputModalities: strings(modalities.output),
    reasoningEfforts: efforts(reasoning.efforts),
    reasoningSummaryValues: strings(summary.values),
    reasoningInclude: strings(continuation.request_include),
    // GPT retains its inclusive pricing cap. Pi owns compaction for other families.
    contextWindow: Math.min(contextWindow, contextCap),
    maxOutputTokens,
    ...(description !== undefined ? { description } : {}),
    ...(toolCalls !== undefined ? { toolCalls } : {}),
    ...(defaultEffort !== undefined ? { defaultEffort } : {}),
    ...(rates !== undefined ? { pricing: rates } : {}),
    ...(status !== undefined ? { status } : {}),
    ...(temperature !== undefined ? { temperature } : {}),
    ...(releaseDate !== undefined ? { releaseDate } : {}),
  }
}

/**
 * Include only models supporting the API Pi will use: Messages for Anthropic,
 * Responses for everyone else. Router also lists non-LLM tools (TypeSafe
 * answers only on /v1/systemone). Older Routers without a surfaces field
 * predate the distinction, so their rows pass unless the owner identifies them.
 */
function servesPiApi(raw: OpenAIModel): boolean {
  if (raw.owned_by === "typesafe") return false
  const surfaces = record(raw.router).surfaces
  return !Array.isArray(surfaces) || surfaces.includes(
    raw.owned_by === "anthropic" ? "messages" : "responses",
  )
}

/**
 * System One rows answer typed questions on /v1/systemone. Older Routers
 * without a surfaces field mark them only by owner. OpenAI rows that also
 * list "decisions" answer on /v1/decisions. Jev lists it too, but Pi reaches
 * Jev through System One, so only OpenAI's rows take the Decisions adapter.
 */
function classifierApi(raw: OpenAIModel): RouterClassifierApi | undefined {
  const surfaces = record(raw.router).surfaces
  if (!Array.isArray(surfaces)) {
    return raw.owned_by === "typesafe" ? "typesafe-system-one" : undefined
  }
  if (surfaces.includes("systemone")) return "typesafe-system-one"
  if (raw.owned_by === "openai" && surfaces.includes("decisions")) return "openai-decisions"
  return undefined
}

/**
 * Read Router's description of one classifier, or undefined when it cannot
 * be trusted. Unlike chat rows, one bad classifier row only drops itself:
 * chat must keep working on hosts that never use classifiers.
 */
function parseRouterClassifierMetadata(value: unknown): RouterClassifierMetadata | undefined {
  const router = record(value)
  if (router.schema_version !== SUPPORTED_SCHEMA_VERSION) return undefined
  const contextWindow = count(record(router.limits).context_window)
  const modalities = record(record(router.capabilities).modalities)
  if (contextWindow === undefined || !strings(modalities.input).includes("text")) {
    return undefined
  }
  const rates = pricing(router.pricing)
  return {
    displayName: text(router.display_name) ?? "",
    providerDisplayName: text(router.provider_display_name) ?? "",
    contextWindow,
    inputModalities: strings(modalities.input),
    ...(rates !== undefined ? { pricing: rates } : {}),
  }
}

export async function discoverRouterModels(input: {
  baseURL: string
  apiKey: string
  rampCliVersion?: string
  /** "compact" asks Router for its recommended shortlist. */
  modelView?: string
  fetch?: typeof globalThis.fetch
  timeoutMs?: number
  signal?: AbortSignal
}): Promise<RouterCatalog> {
  const fetcher = input.fetch ?? globalThis.fetch
  const baseURL = normalizeBaseURL(input.baseURL)
  const timeoutSignal = AbortSignal.timeout(
    input.timeoutMs ?? DEFAULT_DISCOVERY_TIMEOUT_MS,
  )
  const response = await fetcher(`${baseURL}/models`, {
    headers: {
      authorization: `Bearer ${input.apiKey}`,
      // Production rejects an empty/default fetch user agent before Router
      // can return the catalog. This request is model discovery, not an
      // inference, so use the integration's own stable identifier.
      "user-agent": "ramp-cli-pi-provider",
      // Marks a coding-agent listing, so Router omits rows this key cannot
      // call (BYOK-only providers such as Bedrock).
      "X-Gateway-Client": "pi",
      ...(input.rampCliVersion
        ? { [RAMP_CLI_VERSION_HEADER]: input.rampCliVersion }
        : {}),
      ...(input.modelView ? { [MODEL_VIEW_HEADER]: input.modelView } : {}),
    },
    signal: input.signal
      ? AbortSignal.any([input.signal, timeoutSignal])
      : timeoutSignal,
  })

  if (!response.ok) {
    throw new Error(`Ramp Router model discovery failed with HTTP ${response.status}`)
  }

  let payload: OpenAIModelList
  try {
    payload = (await response.json()) as OpenAIModelList
  } catch {
    throw new Error("Ramp Router model discovery returned invalid JSON")
  }
  if (!Array.isArray(payload.data)) {
    throw new Error("Ramp Router model discovery returned an invalid OpenAI model list")
  }

  // A model can be both a chat row and a classifier (OpenAI's Decisions
  // models), so each kind keeps its own first-wins set.
  const seenModels = new Set<string>()
  const seenClassifiers = new Set<string>()
  const models: RouterModel[] = []
  const classifiers: RouterClassifier[] = []
  for (const raw of payload.data as OpenAIModel[]) {
    const identifier = typeof raw?.id === "string" ? raw.id.trim() : ""
    if (identifier.length === 0) {
      throw new Error("Ramp Router model discovery returned a model without an id")
    }
    // Keep the first, matching the CLI, so both agree on which entry won.
    const ownedBy =
      typeof raw.owned_by === "string" && raw.owned_by.length > 0 ? { ownedBy: raw.owned_by } : {}
    if (servesPiApi(raw) && !seenModels.has(identifier)) {
      seenModels.add(identifier)
      models.push({
        id: identifier,
        ...ownedBy,
        metadata: parseRouterMetadata(raw.router, raw.created, identifier),
      })
    }
    const api = classifierApi(raw)
    if (api && !seenClassifiers.has(identifier)) {
      const metadata = parseRouterClassifierMetadata(raw.router)
      if (metadata) {
        seenClassifiers.add(identifier)
        classifiers.push({ id: identifier, ...ownedBy, api, metadata })
      }
    }
  }

  // Classifiers alone leave Pi nothing to chat with, so they do not count.
  if (models.length === 0) {
    throw new Error("Ramp Router model discovery returned no models for this API key")
  }
  const contextWindowCaps = response.headers.get(CONTEXT_WINDOW_CAPS_HEADER)
  return { models, classifiers, ...(contextWindowCaps ? { contextWindowCaps } : {}) }
}

/**
 * The full catalog, which stays callable, with models outside the requested
 * view marked hidden. A failed compact listing hides nothing.
 */
export async function discoverRouterCatalog(
  input: Parameters<typeof discoverRouterModels>[0],
): Promise<RouterCatalog> {
  const { modelView, ...full } = input
  const [catalog, shortlist] = await Promise.all([
    discoverRouterModels(full),
    modelView ? discoverRouterModels({ ...full, modelView }).catch(() => undefined) : undefined,
  ])
  if (!shortlist) return catalog
  const shown = new Set(shortlist.models.map((model) => model.id))
  return {
    ...catalog,
    models: catalog.models.map((model) => (shown.has(model.id) ? model : { ...model, hidden: true })),
  }
}
