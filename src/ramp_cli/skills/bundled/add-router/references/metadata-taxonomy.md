# Metadata taxonomy for Router spend tracking

Source: https://docs.router.com/api/metadata (and `request_tags` in https://docs.router.com/guides/usage-export).

## What Router does with metadata

- Put labels in the request body's `metadata` object (`/v1/responses`, `/v1/chat/completions`,
  `/v1/messages`).
- Router stores the whole object with the usage record. It shows up as **Request metadata** in
  the Logs request detail, as `request_metadata`, and as `key:value` strings in `request_tags`
  (also a column in the S3 usage export).
- On `/v1/messages`, Router records the whole object but forwards only Anthropic's `user_id` key
  to Anthropic. That's safe to send.
- The two **special keys** feed Ramp Token Spend Management (TSM):
  - `user`: must be the email address of the person the request is for. These requests appear on
    that person's *My AI Spend* page.
  - `product`: a stable name for the tool, so that person's spend splits by product.
  These two matter most on shared keys and shared internal tools.

## Rules for values

The OpenAI `metadata` field this rides on allows 16 pairs, keys up to 64 chars and string values
up to 512 chars. Router's docs don't state their own limits, so stay inside OpenAI's.

- **Use stable, short, low-cardinality labels.** You group spend by them, and a label with 10,000
  distinct values is noise.
- **Write keys in lowercase snake_case and values in kebab-case.** Keep `:` out of keys, since
  tags are flattened to `key:value`.
- **Keep per-request IDs out of metadata.** Request IDs, trace IDs and timestamps go in the
  `X-Request-Id` / `X-Trace-Id` headers, which Router echoes and shows in Logs.
- **Never put prompts, free text, secrets or PII in metadata.** The one exception is the email in
  `user`.
- **Values must be strings.** Write numbers and booleans as strings.

## The schema

| Key | Status | Example | Answers |
|---|---|---|---|
| `app` | **required** | `support-bot` | Which service/repo spent it |
| `feature` | **required** | `ticket-summary` | What capability spent it. This is the main cost-per-feature dimension |
| `environment` | **required** | `production` / `staging` / `development` / `ci` | Keeps eval and dev spend out of prod numbers |
| `team` | recommended | `customer-operations` | Chargeback by owning team |
| `user` | when a human triggered it | `jane@acme.com` | TSM per-person spend; email only |
| `product` | with `user` | `support-assistant` | TSM per-product breakdown for that person |
| `agent` | multi-agent apps | `triage-agent` | Which agent (or sub-agent) ran the turn |
| `tool` | agent tools that call an LLM | `search_invoices` | Cost of each tool |
| `step` | pipelines | `extract`, `classify`, `draft` | Which stage of a multi-call workflow costs most |
| `trigger` | recommended | `user` / `cron` / `webhook` / `eval` / `backfill` | Interactive vs background spend |
| `customer` | B2B apps with per-tenant COGS | `acct_8f2c` (internal ID, never a name) | Cost to serve each customer; the one high-cardinality key worth having |
| `version` | optional | git short SHA or `prompt-v7` | Before/after cost of a prompt or model change |
| `workload` | optional | mirrors `workload_slug` | Lets the routing choice show up in tag breakdowns |

You don't have to use all of them. `app` + `feature` + `environment` is the minimum. Add the rest
when someone would actually ask the question in the "Answers" column.

## Deriving labels from the code (what the agent proposes)

1. Run `scan`. Each call site gets a `suggested_feature` built from its enclosing function or file
   name.
2. Group call sites that serve one user-facing capability under **one** `feature`. For example,
   `summarize_ticket` and `summarize_ticket_followup` both become `ticket-summary`.
3. Agent frameworks:
   - Set `agent` in the agent loop.
   - Wrap each tool function with the `tagged(tool=...)` / `taggedTool(...)` helper, so LLM calls
     made inside a tool are attributed to it.
   - Leave plain tool calls that don't call an LLM alone. They cost nothing on Router.
4. Background jobs get `trigger=cron` (or `webhook`/`backfill`). Eval harnesses get
   `environment=ci` or `trigger=eval`, plus ideally their own key.
5. Show the user the proposed table: `feature` → call sites, plus the defaults. Get a yes before
   editing code. Renaming labels later splits the history.

## Coding agents

Claude Code, Codex, OpenCode, Pi and Hermes configured through `ramp router configure` or the
per-harness pages send `X-Gateway-Client`. Router then records session and agent details on its
own: the usage export's `client_kind`, `client_session_id`, `client_agent_id` and related
columns. Don't hand-roll metadata for coding-agent traffic. Instead, give each machine or person
its own key.
