// Router client + spend tags (Node/TypeScript). Copy into the app (e.g. src/llm/router.ts).
//
// One place builds the client and the request metadata. Code that runs a tool or step wraps
// itself in withRouterTags(...); every Router call inside it (any depth, async included) is tagged.
//
//   await withRouterTags({ feature: "invoice-qa", user: req.user.email, product: "invoice-assistant" },
//     () => createResponse({ input: "..." }));
//
//   const searchInvoices = taggedTool("search_invoices", async (q: string) => { ... });
//
// Vercel AI SDK: use `router` at the end of the file (its custom fetch injects the tags;
// @ai-sdk/openai drops unknown provider options, so a fetch wrapper is the documented way to
// add Router fields). Not using the AI SDK? Delete both parts marked "AI SDK only".
import { AsyncLocalStorage } from "node:async_hooks";
import { randomUUID } from "node:crypto";
import OpenAI from "openai";
import { createOpenAI } from "@ai-sdk/openai"; // AI SDK only: delete with the `router` block below

const BASE_URL = "https://api.router.com/v1";
type Tags = Record<string, string | undefined>;

const DEFAULT_TAGS: Tags = {
  app: process.env.ROUTER_APP ?? "my-app",
  environment: process.env.ROUTER_ENV ?? process.env.NODE_ENV ?? "development",
  team: process.env.ROUTER_TEAM,
  version: process.env.GIT_SHA?.slice(0, 12),
};

const store = new AsyncLocalStorage<Tags>();
const KEY = /^[a-z][a-z0-9_]{0,63}$/;
const EMAIL = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

export function withRouterTags<T>(tags: Tags, fn: () => T): T {
  return store.run({ ...(store.getStore() ?? {}), ...tags }, fn);
}

export function taggedTool<A extends unknown[], R>(tool: string, fn: (...a: A) => R) {
  return (...a: A): R => {
    const tags = { ...(store.getStore() ?? {}), tool };
    const result = store.run(tags, () => fn(...a));
    return isGenerator(result) ? (tagSteps(result, tags) as R) : result;
  };
}

// A streaming tool written as a generator (function* or async function*) only starts when it is
// iterated, after the call above has returned. Each of its steps, and its cleanup when the consumer
// stops early, runs with the tags of that call; what the consumer does between two items does not.
function isGenerator(value: unknown): value is Generator | AsyncGenerator {
  const kind = Object.prototype.toString.call(value);
  return kind === "[object Generator]" || kind === "[object AsyncGenerator]";
}

function tagSteps<G extends Generator | AsyncGenerator>(gen: G, tags: Tags): G {
  const step = <T>(run: () => T): T => store.run({ ...(store.getStore() ?? {}), ...tags }, run);
  const stepped = {
    next: (...value: [] | [unknown]) => step(() => gen.next(...value)),
    return: (value?: unknown) => step(() => gen.return(value)),
    throw: (error?: unknown) => step(() => gen.throw(error)),
  };
  // Everything else (for await, yield*, iterator helpers, disposal) still reaches the generator,
  // and gets there through the three methods above.
  return new Proxy(gen, {
    get: (target, key, receiver) =>
      key === "next" || key === "return" || key === "throw" ? stepped[key] : Reflect.get(target, key, receiver),
  });
}

export function routerMetadata(extra: Tags = {}): Record<string, string> {
  const merged = { ...DEFAULT_TAGS, ...(store.getStore() ?? {}), ...extra };
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(merged)) {
    if (v === undefined || v === null) continue;
    const s = String(v);
    if (!KEY.test(k) || s.length > 512) { console.warn(`router metadata: dropping ${k}`); continue; }
    if (k === "user" && !EMAIL.test(s)) { console.warn("router metadata: user must be an email"); continue; }
    out[k] = s;
  }
  if (!out.feature) console.warn("router metadata: call without a 'feature' tag");
  return Object.fromEntries(Object.entries(out).slice(0, 16));
}

export const client = new OpenAI({ apiKey: process.env.RAMP_ROUTER_API_KEY!, baseURL: BASE_URL });

export async function createResponse(
  params: Omit<OpenAI.Responses.ResponseCreateParamsNonStreaming, "model"> & { model?: string },
  opts: { tags?: Tags; routerFields?: Record<string, unknown>; requestId?: string } = {},
) {
  const requestId = opts.requestId ?? `${DEFAULT_TAGS.app}-${randomUUID().slice(0, 16)}`;
  // Tags a caller already put on the request stay; opts.tags win on a clash.
  const metadata = routerMetadata({ ...(params.metadata ?? {}), ...(opts.tags ?? {}) });
  const resp = await client.responses.create(
    {
      ...params,
      model: params.model ?? process.env.RAMP_ROUTER_MODEL!,
      metadata,
      ...(opts.routerFields ?? {}), // workload_slug, provider_timeout, allow_flex_tier, ...
    } as OpenAI.Responses.ResponseCreateParamsNonStreaming,
    { headers: { "X-Request-Id": requestId } },
  );
  console.info(`router call id=${requestId} model=${resp.model} cost=${(resp.usage as any)?.cost ?? "n/a"}`);
  return resp;
}

// ---- AI SDK only: delete from here to the end of the file, and the import above ----
// Vercel AI SDK provider that tags every call made through it.
export const router = createOpenAI({
  apiKey: process.env.RAMP_ROUTER_API_KEY!,
  baseURL: BASE_URL,
  fetch: async (url, init) => {
    if (init?.body && typeof init.body === "string") {
      const body = JSON.parse(init.body);
      body.metadata = { ...routerMetadata(), ...(body.metadata ?? {}) };
      init = { ...init, body: JSON.stringify(body) };
    }
    return fetch(url, init);
  },
});
// usage: generateText({ model: router.responses(process.env.RAMP_ROUTER_MODEL!), prompt })
