---
name: add-router
description: "Use when adding Ramp Router to an app or agent end to end: route its LLM calls through api.router.com, give it a dedicated API key so spend is attributable, and tag every call (feature, tool, team, user/product for Token Spend Management) with request metadata. Scans the codebase, proposes a tagging plan, creates the key into .env, wires a central client, verifies in Logs. Triggers: add router, implement Ramp Router, move this to Router, route LLM calls through Router, Router API key, tag requests, request metadata, track LLM spend by feature, cost per tool, TSM attribution."
compatibility: "Any agent harness with a shell (Claude Code, Codex, Hermes, OpenCode). Needs python3 >= 3.9, curl, and the Ramp CLI (`ramp`) for key creation."
metadata:
  author: jpa
  version: "1.0.0"
  docs: "https://docs.router.com (every page also served as <path>.md)"
---

# add-router: Ramp Router, end to end

This skill takes an app whose LLM calls go straight to providers and leaves it with four things:
1. Every LLM call goes through **Router** (`https://api.router.com/v1`).
2. The app has **its own Router key** (per environment), so spend is attributable and cappable.
3. Every call carries **request metadata**, so cost breaks down by feature, tool, team and person.
4. One real call has been **checked in Router Logs**.

Router facts and where-things-go tables are in `references/`. Deeper questions go to the
live page at `https://docs.router.com/<path>.md`. The live site is newer than any local copy,
so prefer it when the two disagree.

## Ground rules

- **Never print, paste or echo a key.** `key-create` writes the key straight to the env file.
  Other commands read it from the env and hand it to curl on stdin. Don't `cat .env`. If a key
  shows up in output by accident, tell the user to lock it in app.router.com/keys and create a
  new one.
- **Change the transport, not the behavior.** Prompts, tools, retries, output handling and
  business logic stay as they are. Router speaks the OpenAI Responses schema to every provider.
- **Never invent model IDs.** Use IDs returned by `GET /v1/models` for this key, and read them
  from config or env, not call sites.
- **Get the user's OK before** creating keys, editing the labelling plan, removing provider keys
  from env/CI, or turning on routing strategies (which change where traffic goes and what it
  costs).
- **Check claims marked "verify"** with one real call. Don't assume a framework forwards fields.

## Script

`scripts/add_router.py` sits next to this file; resolve the path from the skill's own directory.
It is stdlib-only, and every subcommand takes `-h`.

```bash
AR="<this skill's dir>/scripts/add_router.py"
python3 "$AR" check                         # ramp CLI, Router login, key present, .env gitignored, /v1/models
python3 "$AR" scan [path] [--json]          # SDKs, call sites (tagged/UNTAGGED), provider keys, base URLs
python3 "$AR" key-create --name <app>-<env> [--env-file .env] [--routing-profile P] [--add-gitignore]
python3 "$AR" models                        # model IDs this key can call
python3 "$AR" smoke --meta feature=x --meta environment=development [--workload slug]
```

Exit codes: `0` ok, `1` findings or failed check (e.g. untagged calls), `2` usage or env error.

## Procedure

### 1. Preflight and inventory (read-only)

1. Run `check`.
   - If `ramp` is missing: `curl -fsSL https://agents.ramp.com/install.sh | sh`.
   - If you're not logged in: `ramp router account login`.
   - If the CLI is behind: `ramp update`.
2. Run `scan` on the repo. Report three things:
   - which SDKs and frameworks are in use
   - each LLM call site with its suggested `feature`
   - provider keys and hard-coded base URLs that will go away
3. Read the call sites. Work out what each one does for the user, whether a human is waiting on
   it, which agent or tool owns it, and whether it streams, uses tools, structured output, images
   or web search. Those capabilities limit model choice and fallbacks.

### 2. Plan and confirm (one message to the user)

Propose all of these together, as a short table, and wait for a yes:

- **Keys.** One per app × environment, named `<app>-<env>` (≤32 chars): `support-bot-prod`,
  `support-bot-dev`. Add separate keys for CI/evals and for big batch jobs if they need their own
  cap.
  - Production should use a key that won't die with one person's account (a service-account key
    where available). The S3 usage export only includes keys whose owner is still linked to the
    org.
- **Spend caps per key.** Suggest an amount from expected volume. Caps are set at
  app.router.com/keys; the CLI can't set them.
- **Tagging plan.**
  - Defaults: `app`, `environment`, and optionally `team` and `version`.
  - A `feature` for each call site, with call sites for the same capability merged.
  - `agent`/`tool`/`step` where the code has agents or pipelines.
  - `user` + `product` where a human triggers the call (TSM).
  - The schema and its rules are in `references/metadata-taxonomy.md`.
  - Proactively suggest the tags they didn't ask for but will want, such as `trigger`,
    `customer` for per-tenant COGS, and `version` for before/after comparisons. Say what question
    each one answers.
- **Model config.** Which `GET /v1/models` ID goes in `RAMP_ROUTER_MODEL`. Add a second env var
  if the app needs a cheap and a strong model.
- **Smart defaults** (from the next section) that fit this app, each with a one-line reason.

### 3. Create the key

```bash
python3 "$AR" key-create --name support-bot-dev --env-file .env --add-gitignore
```

1. Run the command above. It refuses if the env file is tracked by git, and it won't overwrite an
   existing value without `--force`.
2. Add `RAMP_ROUTER_MODEL=<id>` to the env file. Add `RAMP_ROUTER_API_KEY=` and
   `RAMP_ROUTER_MODEL=` to `.env.example`.
3. For prod and CI keys, the user puts the value into their secret manager or CI secrets
   themselves. Tell them which variable name to use.
4. If key creation fails or the secret isn't found in the CLI output, the script says so without
   printing anything secret. Send the user to app.router.com/keys to create the key there.

### 4. Implement

1. **Central client.** Copy `templates/router_client.py` or `templates/router_client.ts` into the
   app and set its defaults (`ROUTER_APP`, `ROUTER_ENV`, `ROUTER_TEAM`). The template gives you:
   - one client pointed at Router
   - `router_metadata()`, which validates tags: snake_case keys, ≤16 tags, `user` must be an
     email
   - context-scoped tags: `router_tags(...)` / `@tagged(tool=...)` in Python,
     `withRouterTags` / `taggedTool` in TS. Every call made inside a tool or request handler is
     tagged without threading arguments through.
   - an `X-Request-Id` on every call
   - a log line with the request id, served model and `usage.cost`
2. **Point each call site at it.**
   - SDK-specific placement (where `metadata` and Router-only fields go, and framework traps like
     LangChain's `metadata=` never reaching the API) is in `references/sdk-recipes.md`.
   - Chat Completions code should move to Responses (`messages`→`input`,
     system→`instructions`, `max_tokens`→`max_output_tokens`, read `output`/`output_text`).
     Leave it on `/v1/chat/completions` only where the client can't change.
   - Anthropic SDK code can stay on `/v1/messages` with `base_url="https://api.router.com"`.
3. **Tag at the right level.**
   - `feature` goes where the user-facing capability starts: the route handler, job entrypoint
     or agent entrypoint.
   - `tool` goes in the tool wrapper.
   - `user`/`product` go where the request's human is known.
   - Per-call `metadata=` is only for overrides.
4. **Remove provider keys** from code, env files, CI and secret managers after the user agrees.
   Router holds provider credentials (or BYOK; see below).
5. Re-run `scan`. The goal is zero `UNTAGGED` call sites and zero provider-key references, or the
   remaining ones listed with a reason. `check` sites are framework constructors; confirm their
   tags by hand.

### 5. Verify

1. `python3 "$AR" smoke --meta feature=router-smoke-test`: one tagged request. It prints status,
   served model, provider, `x-request-id` and cost.
2. Make one real call through the app's own code path, with the app's tags.
3. Open https://app.router.com/logs, find the request id, and confirm three things:
   - **Request metadata** shows the tags.
   - The API key is the new one.
   - The model and provider are as expected.

   Usage is recorded asynchronously, so give it a minute. A request missing from Logs almost
   always means the call failed auth.
4. Run the app's tests.
5. Report:
   - call sites migrated and tagged, plus any you couldn't migrate and why
   - the key name, and whether a cap is set yet
   - the smoke request id
   - next steps

## Smart defaults to propose (pick what fits; explain each in one line)

- **Workloads per call kind.** Pass `workload_slug` per call site, or bind a key to a workload,
  so routing fits the work:
  - interactive → *Low latency*
  - agents → *General purpose agents*
  - cron/batch → *Automations* (Flex-heavy and cheapest; needs generous timeouts)
  - deep analysis → *Research & analysis*

  Create workloads at app.router.com/workloads. See `strategies/workloads`.
- **Fallbacks on critical paths.** A `models` list of 2–3 candidates across providers that all
  support the call's features. Set the client deadline to cover walking the whole list.
  `fallback_timeout` bounds slow starts on streamed calls.
- **Timeouts.**
  - `provider_timeout` and `timeout_before_headers` for streams. The gateway rejects values over
    its max with a 400 that names the max.
  - `allow_flex_tier: true` only on call sites that can wait. An explicit `true` also opts the
    call out of Switchyard and Jev routing.
- **Handle locked keys.** Treat `401 api_key_deactivated` (with a `limit` object) and
  `401 invalid_api_key` both as "key locked or bad", and surface them clearly. `402` means the
  account or wallet is out of budget.
- **Log `x-request-id` and `usage.cost`** in the app's own logs, so an expensive request can be
  found in Router Logs.
- **Separate eval and CI traffic.** Give it its own key and `environment=ci`, so test runs don't
  pollute production cost-per-feature.
- **Warehouse.** If they want spend joined with their own data, set up the S3 usage export
  (Router Admin, about 15 minutes). It's Parquet with a `request_tags` column, one row per
  request; load per `_manifest.json` and dedupe on `event_id`. See `guides/usage-export`.
- **Shadow models.** Before switching to a cheaper model, mirror a percentage of traffic to
  candidates and compare cost and quality. Shadow traffic isn't billed and needs content
  recording. See `strategies/shadow-models`.
- **BYOK / Claude organization billing.** If they have provider contracts, Router can serve
  calls on their own keys, which Router doesn't bill. See `guides/bring-your-own-key` and
  `guides/claude-organization-billing`.
- **Coding agents.** Route the team's Claude Code, Codex and Hermes usage too, with
  `ramp router configure`. Router tags that traffic with session and agent details by itself.

## Gotchas

- Router serves `/v1/models`, `/v1/responses`, `/v1/chat/completions`, `/v1/messages`
  (+`count_tokens`), `/v1/decisions` and `/v1/systemone`. It doesn't serve embeddings, files or
  batches: leave those on the provider and say so.
- `model` and `models` are mutually exclusive; sending both or neither returns 400.
  Single-model SDK clients can't send `models`, so post the request directly.
- A public provider model name may not be in this key's catalog, which gives
  `404 model_not_found`.
- A `501` means the chosen model or provider can't do something the request asks for. Change the
  model or the feature; retrying won't help.
- Streams can only fall back before the first byte reaches the client.
- Logs keep prompt and response content for 1 year by default (opt out in Settings). Mention this
  for sensitive apps.
- Spend caps apply after usage is recorded, so concurrent calls can overshoot a cap slightly.
- Each user can store up to 100 keys.
- On this kind of corporate machine, Python's `urllib` can reject TLS-inspection certificates.
  The script uses curl for that reason.
