---
name: choose-model
description: "Pick the best LLM for a job, design new Auto Jev routing workloads, or audit and update existing Auto Jev workloads using Ramp Router's live model catalog, pricing, capabilities, and benchmark scores. Triggers: which model should I use, best model for, cheapest model that can, compare models, model for this task, design an auto routing workload, create a Jev workload, audit my routing workloads, update my Auto Jev candidates, refresh my Router workloads."
compatibility: "Auto-installed by `ramp router configure` for Claude Code, Codex, OpenCode, Pi, and Antigravity; installable into any shell-capable agent harness via `ramp skills install choose-model --target <dir>`. Needs python3 >= 3.9, curl, and the Ramp CLI (`ramp`) for live Router catalog and workload management."
metadata:
  version: "1.0.0"
  docs: "https://docs.router.com (every page also served as <path>.md)"
---

# choose-model: Live model selection & Auto Jev workload design on Ramp Router

Use Ramp Router's **live** model catalog, pricing, capabilities, managed `-latest` aliases, and
benchmark scores to:

1. **Pick the best model for a job** (cheapest option that clears the quality, latency, and modality bar, plus fallback and escalation).
2. **Design and create a suggested Auto Jev Routing workload** from a blank start.
3. **Audit and update existing Auto Jev workloads** weekly or on demand as models launch, reprice, or deprecate.

## Ground rules

- **Never print, paste, or echo API keys.** Scripts read `RAMP_ROUTER_API_KEY` or `ROUTER_API_KEY`
  from the environment (or `.env.local` / `.env` when unset) and pass `Authorization` to `curl` on
  stdin, never argv. Do not `cat .env`. If a key leaks into output, tell the user to lock it at
  `https://app.router.com/keys` and rotate it.
- **Live catalog only — never invent model IDs, prices, limits, or benchmark scores.** Do not rely
  on memory or static tables for pricing, context windows, modalities, or rankings. Fetch fresh
  data from Router on every run.
- **Save the catalog to a temp file; do not dump raw JSON into context.** The live catalog is
  ~200–300 KB even with `--compact`. Redirect stdout to a file (e.g. `/tmp/router-catalog.json`)
  and inspect it through `scripts/estimate.py` or a small targeted filter script.
- **Use provider-qualified catalog IDs (`provider:provider_model`).** Many `public_model_id`s
  exist on multiple providers (for example first-party vs. Bedrock) with different modalities and
  pricing. Prefer the unique `id` (e.g., `anthropic:claude-sonnet-4-6`, `openai:gpt-6-luna`) or a
  managed `-latest` alias in `auto_routing_settings.candidates[].model`, `--models`, and `probe.py`.
  Bare IDs without `:` can either fail workload validation when ambiguous or route to a provider
  that lacks the modality you need.
- **Confirm before every write.** Before running `ramp router workloads create` or
  `ramp router workloads edit` (or Router MCP `save_my_router_workload`), show the exact proposed
  candidates, reasoning efforts, descriptions, and cost rationale, and wait for explicit user
  approval.
- **Respect company workload permissions.** Company workloads are read-only for members: audit and
  recommend changes for them, but only apply edits to personal workloads.

## Live Router data sources

Save the live catalog to a temp file first:

```bash
# Primary: callable models + pricing + capabilities + managed aliases + benchmark metadata/scores
ramp --agent router workloads models --compact --callable-only > /tmp/router-catalog.json

# Full catalog (includes deprecated, replaced, retired, and policy-denied rows — use for audits)
ramp --agent router workloads models --compact > /tmp/router-catalog-all.json
```

Payload fields worth checking:
- `models`: concrete provider rows (`id`, `public_model_id`, `provider`, `status`,
  `context_window`, `max_output_tokens`, `input_modalities`, `reasoning_efforts`, `pricing`,
  `long_context_token_threshold`, `long_context_pricing`, `byok_only`, `policy_denial`,
  `managed_aliases`, `requestable_models`, `benchmark_scores`) plus managed `-latest` alias rows
  (which have `managed_alias` set and mirror their current target).
- `benchmarks`: benchmark definitions (`id`, `name`, `description`, `higher_is_better`, `featured`).
  Inspect these to pick benchmarks that match the user's task and interpret directionality.
- `coding_agent_recommended_model_ids`: Router's live recommended shortlist for coding agents.
- **Null safety:** `input_modalities` can be `null` (not `[]`) when a provider does not publish
  modalities; any ad-hoc script should guard with `(m.get("input_modalities") or [])`.

If `ramp` is missing (`curl -fsSL https://agents.ramp.com/install.sh | sh`) or the user is not
logged into Router web auth (`ramp router account login`), `scripts/estimate.py` falls back to
`GET ${RAMP_ROUTER_BASE_URL:-https://api.router.com/v1}/models` using `$RAMP_ROUTER_API_KEY` or
`$ROUTER_API_KEY`. Note that `/v1/models` provides pricing, limits, modalities, and reasoning
efforts, while `ramp router workloads models` also returns benchmark definitions/scores, managed
`-latest` aliases, surfaces, policy denials, and BYOK flags.

## Scripts (resolve paths from this skill's directory)

Both scripts are stdlib-only Python 3.9+ and use `curl` so corporate TLS inspection works.

```bash
CM="<this skill's dir>/scripts"

# Filtered cost + featured benchmark summary from saved catalog (default: top 20 cheapest LLM rows)
python3 "$CM/estimate.py" --catalog /tmp/router-catalog.json \
  --in 120k --out 6k --runs 400 [--files] [--no-byok] [--benchmarks featured] [--top 15] [--models a,b] [--json]

# Or let estimate.py fetch directly (tries ramp first, then /v1/models)
python3 "$CM/estimate.py" --in 40k --out 4k --runs 100

# Live multimodal / PDF / text input path probe against /v1/responses (prints served provider; costs a few cents)
python3 "$CM/probe.py" --models <provider:model_id> --tests image,pdf
python3 "$CM/probe.py" --models <provider:model_id> --tests text
```

`estimate.py` displays provider-qualified `id`s, filters out non-LLM surfaces (classifiers/decision
endpoints), internal QA endpoints, 0/0 unpriced entries, and duplicate `-latest` alias rows by
default (pass `--include-aliases`, `--include-free`, or `--top 0` when you want them). Exit codes:
`estimate.py` returns `0` ok, `2` bad args or catalog error; `probe.py` returns `0` all passed,
`1` some failed, `2` missing key or bad args.

---

## Workflow 1: Pick the best model for a job

1. **Pin down the job.** Determine:
   - Task type (research, synthesis, extraction, classification, writing, coding, tool-using agent, multimodal analysis)
   - Realistic input size and output size per request (**include reasoning tokens in `--out`**; as a
     rough rule of thumb, `none`/`low` effort stays near ~1–1.5× visible output, `medium` adds
     ~2–3× visible output, and `high`/`max` can be ~3–6× visible output or several thousand tokens
     on complex tasks)
   - Whether requests include images, PDFs, audio, or video
   - Volume (one-off vs. N runs) and latency sensitivity (interactive vs. batch)
   - Stakes (cost of a wrong answer) and whether a human reviews outputs
   Infer what you can from context and ask only what would change the pick in one concise question set.
2. **Fetch and save the live catalog.** Run
   `ramp --agent router workloads models --compact --callable-only > /tmp/router-catalog.json`
   (or let `estimate.py` fall back to `GET /v1/models`).
3. **Apply hard constraints from live metadata.** Drop any model that fails:
   - **Surface & status:** active generative LLM (`status == "active"`, non-empty
     `requestable_models`, no `policy_denial`, excluding classifiers/decision endpoints and internal
     QA endpoints; `estimate.py` filters these automatically).
   - **Context & output limits:** `in + out <= context_window` and `out <= max_output_tokens`.
   - **Modalities:** check live `input_modalities` (guarding against `null`) for image, file/PDF,
     audio, or video support. Remember two providers hosting the same `public_model_id` can differ
     on `file`/`pdf` support, so check the specific provider-qualified `id`.
   - **Access:** check `byok_only` (pass `--no-byok` if the user lacks provider keys, or verify
     account access with `probe.py --tests text`).
   - **Latency & reasoning effort:** choose an effort level from the model's live
     `reasoning_efforts` (or default when none exist). Interactive jobs usually want faster models
     or lower reasoning effort; reserve high/max effort for high-stakes or offline work.
4. **Compare cost per task, benchmarks, and long-context steps.** Run `scripts/estimate.py` with
   realistic token counts, run volume, and relevant `--benchmarks`:
   - Account for `long_context_token_threshold` + `long_context_pricing`: crossing a model's
     threshold reprices the request into its long-context band, which can flip which model is
     cheaper.
   - Use `benchmarks` metadata (`description`, `higher_is_better`, `featured`) and
     `coding_agent_recommended_model_ids` to pick relevant scores.
   - **Patchy or missing benchmarks:** when no benchmark directly matches the task (e.g., structured
     invoice extraction) or a hosted copy (e.g., Bedrock) omits `benchmark_scores`, reference the
     first-party twin's scores if weights match, verify capabilities with `probe.py`, and weight the
     user's own evals above generic benchmarks.
   - Remember `-latest` alias rows mirror their concrete target; do not double-count them as separate
     models.
5. **Probe when uncertain.** Before relying on a model for images, PDFs, or BYOK access, run
   `scripts/probe.py --models <provider:model_id> --tests image,pdf` (or `--tests text`). Check the
   printed `provider=` field so you know which upstream route actually served the probe. One-page
   generated fixtures verify the input path works on Router; they do not prove quality on long or
   scanned PDFs.
6. **Deliver a concise recommendation:**

```text
**Pick:** <provider:model_id> (<reasoning_effort>) · ~$<cost per request or job>
**Why:** 1–2 reasons grounded in live catalog limits, pricing, and benchmark scores
**Fallback / cheaper:** <provider:model_id> · when to use it instead
**Escalate to:** <provider:model_id> if <specific failure check> (set a Router spend cap before escalating at volume)
**Watch out:** the constraint most likely to bite (long-context price step, BYOK, provider modality difference, context/output cap, or latency)
```

Include a short comparison table only when weighing 3 or more options.

---

## Workflow 2: Design & create a suggested Auto Jev Routing workload

Use this when the user wants a new custom Auto Jev workload from a blank start.

1. **Understand the tool or workflow — and check if Auto Jev fits.** Ask or infer:
   - What distinct request types or steps it sends (e.g., quick classification, routine edits,
     multi-file debugging, deep analysis)
   - Expected volume, latency budget, and price-vs-quality bar
   - Whether they prefer stable provider-qualified IDs or managed `-latest` aliases that roll
     forward automatically
   - **Single-task & document-only pipelines:** Auto Jev shines when incoming text requests vary in
     difficulty or task type. For homogeneous single-task pipelines (for example batch invoice PDF
     extraction with the same prompt every turn), a **pinned model + application-level escalation
     rule** (retry on schema/confidence failure with a stronger model) is often simpler and cheaper.
2. **Inspect the live catalog.** Save
   `ramp --agent router workloads models --compact --callable-only > /tmp/router-catalog.json` and
   query it with `scripts/estimate.py --catalog /tmp/router-catalog.json ... --benchmarks featured`.
3. **Draft 2–6 candidates** for `auto_routing_settings.candidates`:
   - **Use provider-qualified `id`s** (e.g., `anthropic:claude-sonnet-4-6`, `openai:gpt-6-luna`) or
     managed `-latest` alias names for `candidates[].model` so Router does not reject ambiguous bare
     IDs or route onto a provider lacking needed modalities.
   - **Candidate 0 is the default.** Jev applies a **0.70 confidence gate** and routes to the first
     candidate whenever classification confidence is below 0.70. Make candidate 0 a capable,
     reliable default — never a fragile ultra-budget model.
   - **What Jev actually sees (critical for descriptions):**
     - Jev inspects bounded **text** projections only: session goal (first user message), recent
       user messages, current request text, the agent's last assistant message, the tail of the last
       tool result, and recent tool names.
     - Jev **cannot** read `input_file` / PDF contents or `input_image` contents.
     - Requests containing `input_image` **bypass Jev entirely** and always route to **candidate 0
       (the default)**, so ensure candidate 0 supports vision if the workload receives images.
     - For PDF/document pipelines, Jev only sees the accompanying text prompt — do not write
       candidate descriptions that depend on inspecting PDF pages or attachment contents unless the
       caller puts those signals into user text.
   - **Write Jev-effective classifier descriptions.** Describe concrete, visible text signals in
     user messages, assistant messages, tool names, and tool outputs (e.g., short formatting or
     lookup queries, single-file diffs, multi-file debugging with stack traces, structured text
     extraction). Avoid hidden system-prompt rules, unobservable business context, or vague
     "easy vs. hard" labels. Keep candidate boundaries distinct and non-overlapping.
   - **Pin `reasoning_effort` per candidate.** Set `reasoning_effort` to a valid value from that
     model's live `reasoning_efforts` list, or `null` to use the model default.
4. **Show the plan and cost estimate.** Present the proposed `--slug`, the ordered candidate table
   (position, `model`, `reasoning_effort`, `description`), and per-request / job cost estimates
   from `scripts/estimate.py` for representative request sizes.
5. **Wait for explicit user confirmation**, then save (omit `auto_routing_enabled` — Router's
   coding-workload endpoint rejects extra top-level fields and enables Auto Jev automatically when
   `auto_routing_settings` is provided):

```bash
ramp router workloads create --slug <slug> --json '{
  "auto_routing_settings": {
    "candidates": [
      {
        "model": "<provider:default_model_id>",
        "description": "<concrete visible text/tool signals for default/complex turns>",
        "reasoning_effort": "<valid_effort_or_null>"
      },
      {
        "model": "<provider:efficient_model_id>",
        "description": "<concrete visible text/tool signals for routine/fast turns>",
        "reasoning_effort": "<valid_effort_or_null>"
      }
    ]
  }
}'
```

If Router MCP is connected in the session and exposes `save_my_router_workload`, you may use that
tool after confirmation instead of the CLI command.

---

## Workflow 3: Audit & update existing Auto Jev workloads

Use this weekly or on demand to keep existing Auto Jev workloads healthy and cost-effective.

1. **Read saved workloads:**

```bash
ramp --agent router workloads list
ramp --agent router workloads show <id>
# Add --company to inspect a company workload (read-only for members):
ramp --agent router workloads show <id> --company
```

2. **Fetch the live Router catalog to a file (full + callable):**

```bash
ramp --agent router workloads models --compact > /tmp/router-catalog-all.json
```

   Using the unfiltered `--compact` catalog lets you see why an existing candidate went stale
   (`status` changed to `deprecated` / `replaced` / `retired` / `inactive`, `policy_denial` set,
   empty `requestable_models`, or `unusable_candidates` listed on the workload). Filter to active,
   callable generative LLM models when choosing replacements.
3. **Audit each Auto Jev workload against live data:**
   - **Health:** flag any deprecated, replaced, retired, inactive, policy-denied, unrequestable, or
     BYOK-blocked candidate.
   - **Upgrades & aliases:** check whether newer active releases or managed `-latest` aliases
     deliver better live `benchmark_scores` or lower cost for the same slot.
   - **Pricing & tiers:** run `scripts/estimate.py --catalog /tmp/router-catalog-all.json` on current
     vs. proposed candidates across representative prompt sizes, checking
     `long_context_token_threshold` steps.
   - **Routing quality:** verify candidate 0 is a capable default (for Jev's 0.70 confidence gate
     and image-input fallback), check that descriptions rely only on observable text/tool signals
     without overlap, confirm provider-qualified `id`s (or managed aliases), and confirm each
     `reasoning_effort` is valid in that model's live `reasoning_efforts` (or `null`).
   - **Company workloads:** note clearly that company workloads are read-only for members; summarize
     recommended changes for an admin without trying to edit them.
4. **Present a clear diff.** Show before vs. after for every proposed change (model swaps,
   `reasoning_effort` changes, description refinements) with cost and benchmark rationale.
5. **Wait for explicit user confirmation**, then update personal workloads (again omitting
   `auto_routing_enabled`):

```bash
ramp router workloads edit <id> --json '{
  "auto_routing_settings": {
    "candidates": [
      {
        "model": "<provider:updated_model_id>",
        "description": "<refined description>",
        "reasoning_effort": "<valid_effort_or_null>"
      }
    ]
  }
}'
```

If Router MCP's `save_my_router_workload` is available in the session, you may use it after
confirmation instead of `ramp router workloads edit`.
