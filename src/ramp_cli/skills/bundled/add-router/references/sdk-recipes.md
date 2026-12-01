# Where the Router pieces go, per SDK

Base URL is `https://api.router.com/v1`. Keep the `/v1`, except for the Anthropic SDK, which adds
`/v1` itself. The key is always the Router key; never send a provider key. The model comes from the
`RAMP_ROUTER_MODEL` env var or config, using an ID from `GET /v1/models`.

Sources:
- https://docs.router.com/getting-started/connect
- https://docs.router.com/api/responses-and-messages
- https://docs.router.com/api/metadata

| Stack | Client change | `metadata` goes | Router-only fields (`workload_slug`, `provider_timeout`, `allow_flex_tier`, `fallback_timeout`, `models`) |
|---|---|---|---|
| OpenAI SDK, Python / TS | `base_url` / `baseURL` | `metadata=` native argument on `responses.create` | `extra_body` (Py) / spread into the body (TS) |
| OpenAI Chat Completions (can't migrate) | same; endpoint `/v1/chat/completions` | `metadata=` | **None.** No `models`, timeouts or `usage.cost`. Prefer Responses |
| Anthropic SDK | `base_url="https://api.router.com"` | `extra_body={"metadata": {...}}`. The SDK types `metadata` as `{user_id}`; Router records the full object and forwards only `user_id` to Anthropic | `workload_slug` only, via `extra_body`; other Router fields unsupported on Messages |
| LangChain Py | `ChatOpenAI(base_url=..., use_responses_api=True)` | `extra_body={"metadata": {...}}`. **Not** `ChatOpenAI(metadata=...)`: that is LangChain tracing metadata and is never sent | `extra_body` |
| LangChain TS | `configuration: { baseURL }`, `useResponsesApi: true` | `modelKwargs: { metadata }` | `modelKwargs` |
| Vercel AI SDK | `createOpenAI({ baseURL })`, use `router.responses(id)` | inject in a custom `fetch` (see `templates/router_client.ts`) | custom `fetch` (the SDK drops unknown options) |
| Pydantic AI | `OpenAIResponsesModel` + `OpenAIProvider(base_url=...)` | `settings={"extra_body": {"metadata": {...}}}` | same `extra_body` |
| LlamaIndex | `OpenAIResponses(api_base=..., context_window=N)` | `additional_kwargs={"extra_body": {"metadata": {...}}}` | same |
| LiteLLM | not on the Router docs; treat as OpenAI-compatible (`api_base`, `openai/` prefix) and verify | `metadata` in LiteLLM is its own logging field; send Router's via `extra_body` and verify | `extra_body` |
| Raw HTTP / curl | POST `/v1/responses` | top-level `"metadata": {...}` | top-level fields |

**Verify every non-native row.** After wiring, make one call, open the request in Logs and check
that *Request metadata* shows your tags. The `smoke` subcommand covers raw HTTP. For framework
paths, the agent should make one real call through the framework itself.

## Fallback lists

`models: [...]` holds 1–15 `provider:model[:tier]` candidates and is mutually exclusive with
`model`. No single-model client can send it, so for those calls post directly. In Python OpenAI:

```python
client.post("/responses", cast_to=httpx.Response,
            body={"models": [...], "input": ..., "metadata": router_metadata(feature="x")})
```

Every candidate must support the tools, inputs and output schema the call uses.

## Coding agents and desktop apps

The path is `ramp router configure [claude-code|codex|opencode|pi|hermes|conductor|cursor]`. The
manual setup pages are https://docs.router.com/coding-agents/<harness>. Keys route by your account
settings; to see what a connected harness routes by, run `ramp router keys workloads --harness <h>`,
and switch its workload with `ramp router configure model`.

## Response fields worth logging

- `x-request-id` and `x-trace-id` response headers.
- `X-Router-Provider`, or `provider` in the body.
- `model`: the model that actually served the call. It can differ from the request after a
  fallback or strategy.
- `usage.cost`: USD, Responses only. It is omitted when Router can't price the call, and it
  ignores promotions; Logs show the real charge.
