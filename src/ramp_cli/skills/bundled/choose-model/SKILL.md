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
- **Save CLI catalog output to a temp file; do not dump raw JSON into context.** The live catalog is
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

With `ramp` and Router web login, fetch the callable catalog once per run. For audits, save **both** files.
If the CLI or login is unavailable, skip these commands and use the API-key fallback below.

```bash
# Primary: callable models + pricing + capabilities + managed aliases + benchmark metadata/scores
ramp --agent router workloads models --compact --callable-only > /tmp/router-catalog.json

# Full catalog (includes non-active and policy-denied rows)
ramp --agent router workloads models --compact > /tmp/router-catalog-all.json
```

The catalog is **`data[0]`**, not the top level. Example CLI response with the optional resolved
shortlist (model and benchmark rows omitted):

```json
{
  "schema_version": "1.0",
  "data": [{
    "models": [],
    "benchmarks": [],
    "coding_agent_recommended_model_ids": ["claude-sonnet-4-6"],
    "coding_agent_recommended_inventory_ids": ["anthropic:claude-sonnet-4-6"]
  }],
  "pagination": null
}
```

For a Python filter, redirect the saved file to stdin (`python3 filter.py < /tmp/router-catalog.json`):

```python
import json, sys
d = json.load(sys.stdin)
catalog = d["data"][0]
recommended = catalog.get(
    "coding_agent_recommended_inventory_ids", catalog["coding_agent_recommended_model_ids"]
)
```

Read these fields from `catalog`:
- `models`: concrete provider rows (`id`, `public_model_id`, `provider`, `status`,
  `context_window`, `max_output_tokens`, `input_modalities`, `reasoning_efforts`, `pricing`,
  `long_context_token_threshold`, `long_context_pricing`, `byok_only`, `policy_denial`,
  `managed_aliases`, `requestable_models`, `benchmark_scores`) plus managed `-latest` alias rows
  (which have `managed_alias` set and mirror their current target).
- `benchmarks`: benchmark definitions (`id`, `name`, `description`, `higher_is_better`, `featured`).
  Inspect these to pick benchmarks that match the user's task and interpret directionality.
- Prefer `coding_agent_recommended_inventory_ids`: Router's policy-filtered `provider:model` IDs.
  Match **exactly** against callable rows by `id` and check the required modalities. An empty list
  means no recommendations. Never expand it from the raw list or substitute another provider.
- Use `coding_agent_recommended_model_ids` (the unchanged raw shortlist) **only if the inventory field
  is absent**, as on older servers or CLIs. Match qualified IDs by `id`. For bare IDs like `kimi-k3`,
  match `public_model_id` and choose a callable, non-QA provider with the required modalities,
  preferring first-party hosting. Skip recommendations without an eligible match.
- **Null safety:** `input_modalities` can be `null` (not `[]`) when a provider does not publish
  modalities; any ad-hoc script should guard with `(m.get("input_modalities") or [])`.

**API-key fallback for model selection:** If `ramp` is missing or `ramp router account login` hasn't
completed, run the estimator **without `--catalog` or piped input**. Never pass an empty or error file
from a failed fetch. The estimator tries `ramp`, then `GET /v1/models` with `$RAMP_ROUTER_API_KEY` or
`$ROUTER_API_KEY`. Use pricing, limits, modalities and reasoning efforts from this narrower catalog.
Skip benchmark and recommendation filters. Workload management still requires CLI login or Router MCP.

## Scripts (resolve paths from this skill's directory)

Both scripts are stdlib-only Python 3.9+ and use `curl` so corporate TLS inspection works.

```bash
CM="<this skill's dir>/scripts"

# Adapt token counts, job volume and benchmark IDs to the task (default: 20 cheapest eligible rows).
python3 "$CM/estimate.py" --catalog /tmp/router-catalog.json \
  --in 120k --out 6k --runs 400 --benchmarks ifbench,output_speed

# Instead, for API-key access without CLI login:
python3 "$CM/estimate.py" --in 120k --out 6k --runs 400

# Only after cost approval: substitute a callable ID; use --tests text for access alone.
python3 "$CM/probe.py" --models '<provider:model_id>' --tests image,pdf
```

`estimate.py` displays provider-qualified `id`s, filters out non-LLM surfaces (classifiers/decision
endpoints), internal QA endpoints, 0/0 unpriced entries, and duplicate `-latest` alias rows by
default. Use `--include-aliases` or `--include-free` to include those rows, `--top 0` to remove
the display limit, `--models a,b` for a shortlist, `--files` to require **both** images and PDFs,
and `--json` for machine-readable output. Exit codes:
`estimate.py` returns `0` ok, `2` bad args or catalog error; `probe.py` returns `0` all passed,
`1` some failed, `2` missing key or bad args.

**Version-dependent options:** check each installed script's `--help` first. Only use these flags
if listed; otherwise filter the saved catalog directly and estimate each turn separately.

- `python3 "$CM/estimate.py" --catalog /tmp/router-catalog.json --list-benchmarks` lists benchmark
  definitions and coverage. Without it, read `catalog["benchmarks"]` or run `ramp --agent router workloads benchmarks`.
- For quality-first selection, use `--sort <benchmark_id>` and `--min-score <benchmark_id>=<n>`.
  `--recommended` restricts to the coding shortlist. Check results against `recommended` above;
  if it is empty, report no recommendations. `--dedupe-weights` collapses hosted copies.
  Use `--images` or `--pdf` for a single modality.
- For a loop, try `--in 80000 --out 2500 --turns 10 --in-growth 5500 --cache`. `--out` is per turn;
  `--runs` counts independent conversations. `--turns` defaults to 1. `--in-growth` defaults to 0
  and includes **all** extra input each turn, including previous output and tool results. `--cache`
  starts cold, then reads the previous input from cache and writes the growth.
- On `probe.py`, `--reasoning-effort <level>` and `--max-output-tokens <n>` let you test the proposed
  configuration. The default output limit is 2000 tokens; without an effort flag the model decides.

### Benchmarks and latency

`--benchmarks featured` shows all benchmarks the catalog marks as featured, or the first five if
none are marked. Use `--list-benchmarks --json` to check the current set. For task-specific
comparisons, choose explicit IDs such as `ifbench` for strict format or instruction following,
`tau2_bench` for customer interactions, `gdpval_aa_v2` for professional writing,
`intelligence_index` for general capability, and `output_speed` for generation throughput.
Check `higher_is_better` before ranking.

Missing scores aren't zeros. A hosted copy can borrow a first-party score as a proxy **only** for
identical weights. Entire generations (e.g. Opus 5.5, Sonnet 5.5, Fable 5.2, GPT-6.x and Gemini 4)
can lack scores. Label any previous-generation comparison as a rough proxy, not a measurement.
Recommend a small labeled eval on representative user examples before choosing on quality.

The catalog has no time to first token (TTFT) or p95 latency. `probe.py` elapsed time is **one
end-to-end sample** per test. Auto Jev adds a classification hop (roughly 200 ms median in an early
test, not a guarantee). Measure TTFT and p95 on representative traffic before promising a latency target.

### Multi-turn agents and prompt caching

Price the conversation, not just its first prompt. Each turn's input includes the history sent again,
including tool results and prior replies. Check context limits and `long_context_token_threshold`
against that turn's cumulative input, even with caching. Sum per-turn costs, then multiply by runs.

For a repeated prefix, compare a cold run with cache hits at `pricing.cache_read_per_1m`. Use
`cache_write_5m_per_1m` for five-minute writes; on automatic caching providers, `"0"` means no extra
write fee, **not** free input. Charge new tokens at the input rate.

Jev routes per request. Router can favor a warm model during tool loops, but switching models loses
reuse of the previous model's cache. Repricing a long prefix can cost more than the routing saves.
For long agent loops, prefer choosing a model once per conversation in the application.

---

## Workflow 1: Pick the best model for a job

1. **Pin down the job.** Determine:
   - Task type (research, synthesis, extraction, classification, writing, coding, tool-using agent, multimodal analysis)
   - Realistic input and output sizes per request. **Include reasoning tokens in `--out`.** Prefer
     measured usage. To estimate total output, multiply visible tokens by 1× for `none`, 1–1.5× for
     `low`, 2–3× for `medium`, or 3–6× for `high`/`max`. Apply this per turn to output only, not to
     accumulated history.
   - Whether requests include images, PDFs, audio, or video
   - Volume (one-off vs. N runs) and latency sensitivity (interactive vs. batch)
   - Stakes (cost of a wrong answer) and whether a human reviews outputs
   Infer what you can from context and ask only what would change the pick in one concise question set.
2. **Get the live catalog.** Save the callable catalog or use the API-key fallback above without `--catalog`.
3. **Apply hard constraints from live metadata.** Use fields available from the selected source;
   don't treat missing CLI-only fields such as `requestable_models` as empty. Drop any model that fails:
   - **Surface & status:** active generative LLM (`status == "active"`, non-empty
     `requestable_models`, no `policy_denial`, excluding classifiers/decision endpoints and internal
     QA endpoints; `estimate.py` filters these by default).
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
   - Use the benchmark and caching guidance above. Prefer the user's own evals over generic benchmarks.
   - Remember `-latest` alias rows mirror their concrete target; do not double-count them as separate
     models.
5. **Probe when uncertain and the user approves the cost.** For images, PDFs, or BYOK access, run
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

`create` makes a personal coding workload. Coding agents **and backend services** can send
`"model": "<slug>"` to `/v1/responses` or `/v1/messages` with the owner's personal key if it allows
profile selection and workspace policy permits personal workloads. Don't also send `workload_slug`.
Service account keys cannot select personal workloads; they use `workload_slug` with their own
application profiles and a separate `model`.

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
     If the user still wants Jev, propose just two candidates with distinct text signals and compare
     against the pinned baseline. Don't assume routing will save money.
2. **Shortlist and price candidates** using Workflow 1 steps 2–4 with representative requests for
   each task type. Choose exactly one strategy. For Switchyard or ordered fallbacks, **skip the Jev
   steps below** and follow **Create a non-Jev workload** instead.
3. **Draft 2–6 candidates** for `auto_routing_settings.candidates`:
   - **Use provider-qualified `id`s** (e.g., `anthropic:claude-sonnet-4-6`, `openai:gpt-6-luna`) or
     managed `-latest` alias names for `candidates[].model` so Router does not reject ambiguous bare
     IDs or route onto a provider lacking needed modalities.
   - **Candidate 0 is the default.** On a fresh session, low confidence leaves it first. The base
     probability threshold is 0.70 for two candidates and varies with list size. Pick a reliable default.
   - **What Jev actually sees (critical for descriptions):**
     - Jev inspects bounded **text** projections only: session goal (first user message), recent
       user messages, current request text, the agent's last assistant message, the tail of the last
       tool result, and recent tool names.
     - Jev **cannot** read `input_file` / PDF contents or `input_image` contents.
     - An `input_image` anywhere in the submitted history bypasses Jev and routes to **candidate 0**.
       If the client replays a screenshot every turn, every such turn loses routing, even text-only
       follow-ups. Candidate 0 **must support images** for these sessions.
     - For PDF/document pipelines, Jev only sees the accompanying text prompt — do not write
       candidate descriptions that depend on inspecting PDF pages or attachment contents unless the
       caller puts those signals into user text.
   - **Write Jev-effective classifier descriptions.** Describe concrete, visible text signals in
     user messages, assistant messages, tool names, and tool outputs (e.g., short formatting or
     lookup queries, single-file diffs, multi-file debugging with stack traces, structured text
     extraction). Avoid hidden system-prompt rules, unobservable business context, or vague
     "easy vs. hard" labels. Keep candidate boundaries distinct and non-overlapping.
   - **Choose effort per candidate.** Pin a supported value from `reasoning_efforts` (e.g.
     `"reasoning_effort": "medium"`), or use `"reasoning_effort": null` or omit the key to keep
     the caller's setting (model default if unspecified). Never send the string `"null"`.
4. **Show the plan and cost estimate.** The slug is immutable. Name it after the job, not the model,
   e.g. `support-triage` (1–64 lowercase letters or digits separated by single hyphens). Avoid catalog
   names and managed aliases. Present the proposed `--slug`, the ordered candidate table
   (position, `model`, `reasoning_effort`, `description`), and per-request / job cost estimates
   from `scripts/estimate.py` for representative request sizes.
5. **Wait for explicit user confirmation**, then save (omit `auto_routing_enabled` — Router's
   coding-workload endpoint rejects extra top-level fields and enables Auto Jev automatically when
   `auto_routing_settings` is provided):

```bash
ramp router workloads create --slug support-triage --json '{
  "auto_routing_settings": {
    "candidates": [
      {
        "model": "<provider:default_model_id>",
        "description": "Investigate conflicting ticket details or multiple reported failures.",
        "reasoning_effort": "medium"
      },
      {
        "model": "<provider:efficient_model_id>",
        "description": "Label a single, clearly stated issue using the supplied categories.",
        "reasoning_effort": null
      }
    ]
  }
}'
```

6. **Verify the saved workload** using the checks below. These also apply if you used Router MCP's
   `save_my_router_workload` instead of the CLI after confirmation.

### Create a non-Jev workload

Show the immutable, task-based slug, the exact models and estimated cost. Wait for explicit approval,
then use **only** the selected command, without Jev JSON. For an approved strategy change, use
`edit <id>` instead of `create --slug <slug>` after reviewing the current strategy as in Workflow 3.

- **Switchyard:** check `ramp --agent router workloads switchyard-models --capable <capable_id>` for
  compatible pairs. Run `ramp router workloads create --slug <slug> --capable-model <capable_id> --efficient-model <efficient_id>`.
  Omit `--efficient-model` only to use Router's default.
- **Ordered fallbacks:** run `ramp router workloads create --slug <slug> --model <primary_id> --model <fallback_id>`.
  Repeat `--model` for additional fallbacks in priority order.

Go directly to the verification checks below. Do not also create a Jev workload.

### Call and verify after every create or edit

1. Run `ramp --agent router workloads show <id>` with the returned ID. Check `data[0]` against the
   approved plan and require `unusable_candidates` to be empty. Record the initial `version` on create;
   check it increased after a changed Jev list (a no-op doesn't bump it).
   - **Auto Jev:** compare `auto_routing_settings.candidates` in order, including descriptions and efforts.
   - **Switchyard:** check `switchyard_settings.capable_model` and `switchyard_settings.efficient_model`
     (null for the built-in efficient default).
   - **Ordered fallbacks:** compare the entire `candidate_models` list in order.
2. With approval for one billable request, send `"model": "<slug>"` to `/v1/responses` or
   `/v1/messages` and check the served candidate in Router Logs. Use the slug, **not** the ID.
   If verification isn't authorized or the result differs from the plan, say so.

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

   Inspect `data[0].personal[]` and `data[0].company[]` from `list`. Look for `auto_routing_enabled: true`
   **and** non-null `auto_routing_settings` (`harness_strategy: "classifier"` for a named Jev workload).
   An enabled profile with no settings inherits candidates; it doesn't own a list. On `show`, read
   `data[0].auto_routing_settings.candidates` for Jev. `candidate_models` belongs to an alias-backed
   strategy, not Jev. If no Auto Jev workloads are visible, say so and offer Workflow 2 or conversion
   of an existing personal profile. Don't convert one without approval.
2. **Save both catalogs** using Live Router data sources. Diagnose stale entries in the full catalog;
   choose replacements only from the callable catalog.
3. **Audit each Auto Jev workload against live data:**
   - **Health:** flag missing or non-active models (including deprecated or retired ones), a
     `policy_denial`, empty `requestable_models`, BYOK blockers, or entries in `unusable_candidates`.
   - **Upgrades & aliases:** check whether newer active releases or managed `-latest` aliases
     deliver better live `benchmark_scores` or lower cost for the same slot.
   - **Pricing & tiers:** use the full catalog with `--models` to compare current and proposed IDs at
     representative input and output sizes. Check `long_context_token_threshold` steps. If an older
     script excludes a stale candidate, compare its catalog rates manually when available.
   - **Routing quality:** verify candidate 0 can handle low-confidence and image requests,
     check that descriptions rely only on observable text/tool signals
     without overlap, confirm provider-qualified `id`s (or managed aliases), and confirm each
     `reasoning_effort` is valid in that model's live `reasoning_efforts` (or `null`).
   - **Company workloads:** note clearly that company workloads are read-only for members; summarize
     recommended changes for an admin without trying to edit them.
4. **Read before editing and show the diff.** Run `show` first and note `version`. Personal `show`
   requires `is_coding_workload: true`. For a personal profile with `is_coding_workload: false`,
   `show` returns 404, but `edit` can convert it if it has a slug. Review its `list` entry and explain
   the conversion. Profiles without a slug can't be edited here.
   - `edit` replaces the **entire strategy**, not the whole profile. Send all 2–6 Jev candidates in
     order, carrying forward every unchanged model, description and effort pin. A shorter valid list
     drops omitted candidates. Switching strategies disables the previous one.
   - Router preserves `provider_routing_preference`, `cost_efficient_routing_enabled`, shadow settings
     and assigned keys. Don't send these fields or `auto_routing_enabled` in the strategy body.
   - Show the full before/after plan, including effects on assigned keys, with cost and benchmark rationale.
5. **Wait for explicit user confirmation**, then run `ramp router workloads edit <id> --json '<strategy>'`
   with the complete JSON object in the same shape as Workflow 2, or use `save_my_router_workload`
   if available. Never send only the changed candidate.
6. **Verify the edit** with `ramp --agent router workloads show <id>` and the Logs check in
   **Call and verify after every create or edit** above.
