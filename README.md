# ramp-cli

CLI for Ramp's Developer API. Authenticate with OAuth, manage expenses, approve bills, book travel, and more — from your terminal or AI agent.

## Install

```bash
curl -fsSL https://agents.ramp.com/install.sh | sh
```

This detects your platform, downloads a pre-built binary, and sets up the `ramp` command.

After installation, open the Router workspace to connect coding agents and
desktop apps, manage API keys, and edit routing profiles:

```bash
ramp router                          # or: ramp router ui
ramp router ui --inline --height 18  # beneath your prompt (macOS/Linux)
ramp router ui --theme light         # dark, light, terminal, or auto (default)
```

Run `npx @ramp/router@latest configure --enable-agent` to sign in, choose harnesses, and enable the Router agent.
`RAMP_ROUTER_THEME` sets a default theme and `RAMP_ROUTER_REDUCED_MOTION=1`
turns off animation. Interactive `ramp router configure`, `keys`, `strategies`,
and `account` open their workspace screens.

Scripts never get the UI: agent mode, `--no-input`, JSON output, `--quiet`,
redirected stdin/stdout, and `TERM=dumb` keep every command's existing
noninteractive behavior, and `ramp router ui` in those modes is a usage error:

```bash
ramp --agent router keys list
ramp --agent --no-input router configure codex  # key from RAMP_ROUTER_CONFIGURE_API_KEY or --setup-file
```

To start directly at harness setup:

```bash
ramp router configure
```

New production setups use `https://api.router.com/v1` for Router requests.
`ramp router refresh` migrates the exact previous production endpoint
(`https://router-api.ramp.com/v1`) in CLI-managed agent setups to the canonical
host. For Claude Code, the configured `ANTHROPIC_BASE_URL` is the host without
`/v1`. Other saved deployments and current `RAMP_ROUTER_BASE_URL` /
`LLM_GATEWAY_BASE_URL` overrides are preserved. Claude Desktop's Router profile
migrates on refresh when Claude Desktop is closed. Refresh does not interrupt
a running Desktop session; to migrate immediately, run
`ramp router configure desktop --base-url https://api.router.com/v1`.

Claude Code setup also enables native gateway hint headers with
`CLAUDE_CODE_GATEWAY_HINT_HEADERS=1` (Claude Code 2.1.273 or later). These let a
gateway distinguish main conversation turns from subagent, workflow, compaction,
and auxiliary requests such as session titles. Existing setups gain this on
`ramp router refresh`; unconfiguring restores the previous setting. This only
enables request metadata, not cache warming or a Router warming policy.

Without a terminal (for example, during an MDM install), omitting client names
configures all automatic integrations, including Claude Desktop/Cowork when
installed on macOS or Windows. Claude Desktop restarts to apply its Router profile.
All integrations use the same key acquired during that run.
Pass client names, such as `ramp router configure codex`, to limit setup.
For unattended redeployments, add `--reuse-existing-key` to reuse a saved key
for the selected Router deployment without opening the browser. If no compatible
key is saved, setup still requests browser approval. If multiple saved keys
disagree, setup stops so the user can choose a key interactively rather than
silently replacing their credentials. An invalid saved key also fails setup;
run `ramp router configure` without this option to create or select a replacement.

To connect to another Router deployment, pass `--base-url` (the gateway `/v1`
URL written into agent configs) and, for a deployment the CLI does not already
know, `--ui-url` (the web app origin used for browser setup and dashboard
links), or set `RAMP_ROUTER_BASE_URL` and `RAMP_ROUTER_UI_URL`. The installer forwards the same flags when given
`--router --base-url <URL> --ui-url <URL>`:

```bash
ramp router configure --base-url https://internal-api.router.com/v1 --ui-url https://internal.router.com
```

**Homebrew** (macOS and Linux):

```bash
brew install ramp-public/ramp/ramp-cli
```

**Alternative** (if you already have uv):

```bash
uv tool install git+https://github.com/ramp-public/ramp-cli.git
```

## Application-create attribution

To attach a copy reference supplied by a Ramp signup skill, pass it explicitly
on that create invocation (replace the placeholder with the supplied reference):

```bash
ramp applications create --attribution-ref '<COPY_REFERENCE>' --json '<APPLICATION_JSON>' --dry_run
```

The optional reference must be `ar1_` followed by exactly 26 uppercase Crockford
Base32 characters (`0-9`, `A-H`, `J-K`, `M-N`, `P-T`, `V-Z`). It sets
`lead_referral_partner_code` to the reference and
`lead_referral_partner_channel` to `cli`. The flag may appear only once.
Conflicting explicit JSON values in either field or in
`lead_referral_attribution_ref` cause a local usage error (exit 2), including
explicit null or empty values. Equal values are preserved; the CLI never adds
the internal `lead_referral_attribution_ref` field. To preserve other explicit
attribution, including a real partner code, omit the flag: JSON is forwarded
unchanged. No reference is inferred from environment variables, profiles,
credentials, or previous commands, and none is saved. For an existing application,
use `ramp applications progress` instead; this flag applies only to create.

Each create request also carries a fresh random UUID in
`X-Ramp-Application-Attempt-Id`, independent of applicant details or reference
presence. The existing transport auth-refresh retry preserves it; a new command
gets a new UUID. This is correlation metadata, **not an idempotency key** and not
proof of a unique applicant, invite acceptance, or completed application.
`--dry_run` displays the body and correlation header without creating a client,
authenticating, or sending the request. As with any dry run, its displayed body
can contain the supplied applicant details; no new applicant logging is added.

## Application proof of work

`ramp applications create` gets and solves a short proof-of-work challenge before
sending the application. This may take several seconds, depending on your computer.
If no challenge is available, it sends the application without a solution.
Use `--intent` to say what you are doing and why.

## Codex model picker

For eligible Router accounts, `ramp router configure codex` and the refresh
after a CLI update set up two providers. The first setup selects **Ramp Router**
if Codex reports a ChatGPT login. Otherwise it selects **Ramp Router (Legacy)**.
Later refreshes keep your selection. If you sign in later, select **Ramp Router**
in Codex's provider settings. Switching to Legacy sends OpenAI requests through
your Router account for billing.

**Ramp Router** uses the models available to your ChatGPT account alongside
Router workloads and other providers. Both entries use live discovery because
a local model catalog would override the picker for both. Gateway setup requires
a supported local agent and an eligible hosted Router deployment. The agent
starts a local listener for authentication without enabling repository tagging
or background sync. Restart Codex to load provider changes.

The ChatGPT gateway uses a separate, certificate-verified HTTPS listener on
127.0.0.1. New gateways use port 47318; existing HTTPS gateways keep their
saved port across upgrades and certificate renewals. If 47318 is busy, setup
defers enrollment until a later refresh without choosing another port.
Legacy HTTP defaults to 47317. Setup and refresh provision HTTPS automatically, including for existing
HTTP gateway installs. Legacy clients keep their existing endpoints. The agent
does not accept ChatGPT gateway credentials on the HTTP listener.

The CLI adds a managed `SSL_CERT_FILE` entry to Codex's `.env`, not the system
trust store. The bundle includes standard public roots and the local issuer;
tools spawned by Codex can inherit it. The issuer signing key is discarded.
An existing custom `SSL_CERT_FILE` or `CODEX_CA_CERTIFICATE` setting prevents
automatic enrollment. Refresh rotates the local identity within 30 days of
expiry. Restart Codex after rotation. Compatible Router Desktop versions flag
apps and terminal sessions started before migration or rotation and offer to
restart them. Background refresh never forces a restart. The CLI signals each
harness independently under `$XDG_CONFIG_HOME/ramp/restart-required/` (default
`~/.config/ramp/restart-required/`). This migration writes only `codex.json`;
disconnect removes only that signal.
Unconfigure removes the managed entry
and local TLS files.

### Router-only installations

Codex CLI and Desktop use Router's recommended model shortlist by default.
Connect normally, or explicitly select the compact view:

```bash
ramp router configure codex --codex-models compact --reuse-existing-key
```

This uses the same recommendations as Claude Code's compact view, with Codex's
own model capabilities and reasoning settings. Your current model is preserved.
Other catalog entries remain hidden where space permits so existing chats can
still resolve their model metadata. Refreshes and model changes preserve the
saved view. Existing connections without a saved preference switch to compact
on their next configure or refresh. An explicit `all` preference stays unchanged.

To restore the full model picker:

```bash
ramp router configure codex --codex-models all --reuse-existing-key
```

Use the same `--base-url` as your existing connection if it is on another Router
deployment. On macOS, configure quits and reopens running Codex and ChatGPT desktop
apps after saving the settings. Restart any running Codex CLI sessions manually.
Background refreshes leave running apps alone; their updated catalogs apply when
Codex next reloads them.

## Router agent: background refresh and repository tagging

The agent can also keep configured Router model lists and defaults current and
tag supported local coding-agent requests with their Git repository. These
features are **disabled by default**:
`ramp update`, configure, and refresh do not opt you in.

After configuring Router on macOS or Linux:

```bash
ramp router agent enable
ramp router agent status
ramp router agent disable
```

`enable` starts the native agent's local listener, checks its health, and refreshes
existing Claude Code, Codex, OpenCode, and Pi setups to use it. The same process
handles background refresh; there is no separate repository-helper command.
Use `ramp router agent enable --port 47999` to select a different local port.
Restart open coding-agent sessions after enabling or disabling so they reload
their saved endpoints. Cursor's cloud-hosted requests are not tagged.

Clients use a per-user local token for requests to the agent. The agent checks
the caller's OS user, then replaces that token with the Router key stored in a
private file. Each token is limited to one Router host. Direct account and usage
calls continue to use the Router key. After an upgrade from an older tagging
preview, run `ramp router agent enable` and restart open coding-agent sessions
to replace their saved credentials and endpoints.
In Pi, a new key entered through `/login` uses the direct Router endpoint until
`ramp router configure pi` pairs it with the agent again. A direct endpoint
override for the same deployment uses the saved Router key, not the local token.
An override for a different deployment needs that deployment's key.

The choice is saved per user and survives shell restarts, logins, CLI updates, and
refreshes. Enabling installs a launchd or systemd user service that starts at login
and restarts after a crash. `ramp router refresh` reapplies the opted-in setup but
never opts an unenabled or disabled user in. Disabling stops background refresh
and tagging and restores direct Router endpoints, without disconnecting Router
or changing session-start hooks. If a client cannot be restored, an untagged
passthrough listener stays until repair succeeds; run refresh and disable again.
`status` reports refresh, tagging, listener health, and service state;
`--agent` returns one JSON envelope with tagging diagnostics under
`repository_tagging`.
If a client refresh fails during enable, the background preference remains on.
The command and `status` report the failed clients under `refresh_failures` in
the tagging diagnostics. Repair those clients, then run enable again.

While tagging is on, the agent compresses large model requests with zstd before
sending them to Router, which shortens uploads; responses are unchanged. If
something between you and Router rejects compressed requests, the agent resends
that request uncompressed, so it is uploaded twice. Request log lines in
`~/.config/ramp/router-repo-helper.log` with `compression_outcome` set to
`resent_plain` show this happening. To turn compression off, add
`"upstream_compression": "off"` to `~/.config/ramp/router-repo-helper.json`
(both files are under `$XDG_CONFIG_HOME/ramp` when that is set); the agent reads
it on the next request, and `ramp` keeps the key when it rewrites the file.
Remove the key to turn compression back on.

Binary releases include the Rust agent, which checks about every five minutes.
Installs without it use a 15-minute scheduled job when enabled, without repository
tagging. Existing sync-only opt-ins remain unchanged until `agent enable` is run
again. Linux needs a
working systemd user session. On macOS, a disabled Login Items entry must also be
allowed in System Settings. `RAMP_NO_SESSION_SYNC` still blocks automatic sync;
unset it before explicitly enabling the background service.

Session-hook and scheduled refreshes also repair missing CLI-owned OpenCode/Pi
plugin paths after an upgrade moves the bundled plugins, even when the OS service
is disabled and only session hooks are in use. They preserve plugin options,
credentials, custom registrations, and config comments. An existing plugin path
is left alone; use `ramp router refresh` for full setup repair.

When Router states a long-context pricing band, setup caps the default context
window at the last standard-priced input token, as Pi and OpenCode do. The
separate `max_context_window` still permits explicit extended-context overrides;
setup reads the installed Codex binary's `debug models --bundled` catalog for
that ceiling. Without a matching entry, a model with long-context pricing uses
`max(threshold, Router maximum - max output tokens - 50000)`, bounded by Router's
advertised limits. Models without a threshold keep Router's maximum. This is not
a billing guarantee: a large prompt or tool result can still cross the threshold.

## Router skills

Connecting a harness with `ramp router configure` also installs the skills
bundled with this CLI into that harness's global skill directory, so an agent
already has them when its next session starts. Today those are:

| Skill | What it does |
|-------|-------------|
| `ramp-add-router` | Moves an app's LLM calls onto Router: scans the code, creates a dedicated key, wires a central client, tags requests, and checks one call in Logs |
| `ramp-choose-model` | Picks models from Router's live catalog and benchmarks, designs new Auto Jev routing workloads, and audits existing ones |

A bundled skill ships with its scripts, templates, and references, which the
public catalog's single `SKILL.md` cannot carry. Nothing in it runs at install
time; the agent runs its script only when you ask for that work.

- **Where:** `~/.claude/skills` (Claude Code), `~/.agents/skills` (Codex),
  `~/.config/opencode/skills`, `~/.pi/agent/skills`, and Antigravity's global
  skills directory. Hermes, Conductor, Cursor, and Claude Desktop get no skill.
- **Updates:** the copy follows the installed CLI. `ramp router configure`,
  `ramp router refresh` (which `ramp update` runs), and the background sync
  replace the files this CLI ships with the current version, and write nothing
  when they already match. Files you add to the directory are left alone. To
  change a shipped file, copy the skill under a different name.
- **Turning it off:** `ramp router configure --no-skills` (or
  `RAMP_ROUTER_NO_SKILLS=1`) removes the copies Router installed and keeps them
  off for later refreshes. `ramp skills uninstall add-router --target DIR` does
  the same for one directory. `ramp skills install add-router --target DIR`
  brings it back.
- **Disconnecting:** `ramp router unconfigure` removes the copy Router
  installed for that harness.
- **What removal deletes:** turning the skill off or disconnecting deletes the
  files this CLI shipped and keeps any file you added to the directory. If
  files of yours remain, the directory is yours from then on: move it away
  before connecting again.
- **Your own copy:** a copy you installed with `ramp skills install` is yours
  to keep: disconnecting and turning the skill off leave it whole. In a
  connected harness's directory it is kept current like Router's own copy;
  anywhere else, run `ramp skills install add-router --target DIR` again.

A bundled skill directory (such as `ramp-add-router` or `ramp-choose-model`)
without a Ramp installation receipt is yours and is never written to, whatever
it holds. Setup warns and skips it.

## Router connectors MCP

`ramp router configure` downloads the verified catalog from
[`ramp-public/skills`](https://github.com/ramp-public/skills) and installs
`ramp-prefer-ramp-connectors`, and no other catalog skill, for each configured
OpenCode, Pi, Claude Code, and Codex harness, without a separate skills command
or `--connectors` requirement.
Reconfiguration updates CLI-managed copies in place, preserving supporting
files. If the optional skill cannot be downloaded or installed, setup warns
and continues. An existing skill without a Ramp installation receipt is never
overwritten. Claude Desktop keeps its existing Router configuration flow;
this does not install Desktop skills. The preference does not enable connectors or grant consent:
unavailable capabilities fall back to the other tools in the session.

Global skill locations are `~/.config/opencode/skills`, `~/.pi/agent/skills`,
`~/.claude/skills`, and `~/.agents/skills` (Codex). The OpenCode, Pi, and Claude
Code paths respect their configuration-directory environment overrides.
The optional skill update offered by `ramp update` refreshes existing
Ramp-managed skills without adding other catalog skills.

Set up Router login, connector tools, and your coding harnesses or desktop app
in one command:

```bash
ramp router configure --connectors
```

With no client names, setup automatically includes installed Claude Desktop on
macOS and closes and reopens it during configuration. In an interactive terminal,
you can add Claude Code, Codex, OpenCode, or Pi, or continue with Desktop alone.
You can also name clients explicitly, for example
`ramp router configure codex --connectors`.
Setup signs in with connector consent
on every run, enables connectors for the selected harnesses, and configures them
with a Router API key. If no compatible key is saved locally, it creates a
`Ramp CLI` key through the Router key API and uses it immediately, without a reuse
prompt. If a saved key exists, setup asks whether to reuse it or create a new one.
Use `--reuse-existing-key` to reuse a saved key without the key-selection prompt;
OAuth sign-in still runs. `--no-input` and `--agent` are incompatible with this
flow. Use `--no-browser` to print the sign-in URL and open it yourself.
Previously enabled connector registrations for the same Router account,
business, deployment, and credential profile keep working with the new sign-in
through their existing bindings. Setup writes connector registrations for the
selected harnesses and automatically included Desktop; other registrations are
left unchanged.

To authorize and enable connectors separately:

```bash
ramp router login --connectors
ramp router connectors status --output json
ramp router connectors enable --harness claude-code
```

The supported harness IDs are `claude-code`, `desktop`, `codex`, `opencode`, and `pi`.
Enable each selected harness explicitly; this does not change existing Slack,
Google, or other provider connections. To remove only the CLI's
connector registration, run `ramp router connectors disable --harness claude-code`.
Unrelated harness settings and MCP servers are preserved; foreign or customized
`ramp-connectors` entries are not overwritten.

For Claude Desktop on macOS or Windows, run `ramp router configure desktop --connectors`.
Setup enables MCP for Desktop's Router profile and restarts the app. The bridge is
registered in `~/Library/Application Support/Claude-3p/claude_desktop_config.json`
(`%LOCALAPPDATA%\Claude-3p\claude_desktop_config.json` on Windows).
If Desktop is already configured for Router, quit Claude Desktop first, then run
`ramp router connectors enable --harness desktop` after connector login.
To remove just the connector registration, quit Desktop first and run
`ramp router connectors disable --harness desktop`. Reopen Desktop after either
command. Standalone enable/disable refuses to edit while Desktop is running,
because the app can overwrite the change when it quits.

For Pi 0.99 or later, run `ramp router configure pi --connectors`, or
`ramp router connectors enable --harness pi` after connector login. Setup registers
the bridge in `~/.pi/agent/mcp.json` (or `$PI_CODING_AGENT_DIR/mcp.json`). Run
`/reload` in an existing Pi session, then `/mcp` to inspect `ramp-connectors` and
its tools. Tools use Pi's default codemode exposure. Pi's built-in MCP extension
must be enabled; a third-party extension that replaces `/mcp` must be removed to
use this configuration.

To see and change the services (Slack, Linear, Notion…) you've connected:

```bash
ramp router connectors list
ramp router connectors connect slack
ramp router connectors disconnect slack
```

`connect` opens the service's consent page in your default browser, which must be
signed in to Router as you. `disconnect` also removes the connection from other
Ramp products.

Connector setup uses **Router account authentication**, not `ramp auth login`
(Developer API authentication). Supported deployments are the public, internal,
QA, and internal QA Router origins. Capability discovery is available through
`ramp router connectors capabilities --output json` (`router-connectors-mcp-v1`).

Harness configuration contains only the CLI executable and an opaque binding ID,
never tokens. Each registration pins the Router deployment, MCP resource, profile,
user, business, and Core identity, independently of a particular login session.
The bridge resolves the current connector authorization for that identity on each
call. Signing in again with `ramp router login --connectors` as the same user and
business keeps the binding and MCP registration working, including older bindings.
A different account or business requires explicit re-enable; status reports an
identity mismatch as `conflict`. Status is local/cached and does not guarantee live
server authorization. The bridge never opens a browser to recover authentication.

Credentials remain in the private Router CLI store. Processes share its locked,
durable refresh protocol and a private short-lived MCP token cache. A replacement
login cannot reuse an MCP token cached for the previous authorization. Logging out,
missing connector consent, or expired refresh credentials stops the bridge until
valid connector authorization is available for the bound identity. Revoking the
current authorizing session prevents further issuance; an already-issued MCP token
can remain valid for at most 300 seconds after issuance plus the existing
10-second server clock tolerance (310 seconds total), not immediate revocation.
Other sessions and provider connections are unaffected.

The local stdio bridge forwards newline-delimited JSON-RPC over HTTPS POST without
following redirects. It accepts JSON or SSE replies; the current Router gateway
is stateless and does not provide standalone GET/server-push sessions.

## Manage Router API keys

Run `ramp router login`, then `ramp router keys` to select a key and inspect
its usage. The selected-key menu lets you rename it or lock/unlock it. Locking
stops requests without deleting the key; unlocking remains subject to account and
administrator restrictions. New keys route by your account settings.

In `ramp router ui`, the **Routing Profiles** tab starts new profiles from the
dashboard's workload presets: General Purpose Agents, Low latency, Automations,
and Research & analysis. Profiles have
an immutable routing slug. Select a profile's name → **Edit strategies** to edit
the controls supported by its preset. Keys can't be attached to a profile; keys
already attached keep it, and deleting the profile releases them to your account
settings.
The **Harnesses** tab holds **Global Coding Settings**: cost-efficient routing
and cross-provider preference, shared across recognized coding-agent traffic for
the signed-in Router account. **Experimental models → Configure** adds
`switchyard` and `auto-jev-routing` to the model picker alongside your usual models.
Switchyard requires both an efficient and a frontier model. Auto requires 2–6
distinct models, each with a task description; the first is the default. Untouched
inherited settings are preserved when saving.
Ordinary and Experimental coding settings are separate, one-per-account profiles.
Neither accepts API-key assignments. Historical assignments remain visible in
Routing Profiles. Model selection stays per
harness; saving Experimental settings does not switch an existing session's model.
Research & analysis lets you choose benchmarks and weights totaling 100%, or
turn Benchmark routing off. Saving creates or updates the benchmark alias named
after the profile slug; select that slug in your harness model picker to use it.
Benchmark edits are saved before the profile, so a partial-save message means
those edits may already affect requests. Retry to finish; leaving does not undo
them. Unrelated edits preserve older alias bindings and their stored weight ratios.

Existing profiles retain their previously enabled strategies for editing, even
when their preset no longer offers those strategies for new profiles. Stored
Switchyard pairs show **Model pair**; turning Switchyard off clears the pair.
Unrelated edits preserve inherited and advanced settings. Slugless profiles are
**Legacy** and read-only.
The Account default profile cannot be renamed or deleted.

For scripts and AI agents:

```bash
ramp router keys rename KEY_ID --name "Coding"
ramp router keys lock KEY_ID
ramp router keys unlock KEY_ID
```

All three commands support `--dry-run` and the standard `--agent` JSON output.
These changes do not rotate the key's secret or rewrite agent configurations.

For routing profiles, `ramp router strategies` opens the account editor in
human-readable mode. Machine-readable listings preserve the configured API key's
strategy-settings response, even after `ramp router login`. Select account profiles
explicitly with `ramp --agent router strategies list --account` (or
`ramp --agent router strategies --account`). `--account` and `--api-key` cannot be
combined. Account profiles are changed with `strategies create/edit/delete`;
`strategies enable/disable` continues to change key-owner settings.

Strategy saves apply settings and key removals (`strategies edit --remove-key`)
in separate requests. If a save partially fails, some changes may already be
live. The editor reloads the saved
state and preserves your remaining edits for review; if it cannot reload, editing
stops until you reopen the strategy. Browser reauthorization that changes the
user or business stops a pending write so you can review the account and rerun it.

## Quick Start

```bash
ramp auth login                              # OAuth via browser
ramp auth login --read-only                  # Read-only access for this login
ramp users me                                # Current user details
ramp bills search --query "Acme"             # Search bills by vendor name
ramp cards list                              # List your cards (card_state shows ACTIVE)
ramp cards list --rationale "Count active cards" --agent | jq '[.data[0].cards[] | select((.card_state // "" | ascii_downcase) == "active")] | length'  # Count active cards
ramp transactions list --transactions_to_retrieve my_transactions
ramp transactions list --transactions_to_retrieve my_transactions --from_date 2025-01-01
ramp transactions list --transactions_to_retrieve my_transactions --rationale "Monthly review" --agent  # JSON output for scripting
```

### Standalone agent authentication

Standalone agents authenticate without a browser by exchanging OAuth client
credentials for a production access token with a server-reported lifetime. Configure `RAMP_CLIENT_SECRET`
in your agent runtime or CI secret store instead of exporting a literal secret from an
interactive shell. For example, in GitHub Actions:

```yaml
env:
  RAMP_CLIENT_ID: ${{ vars.RAMP_CLIENT_ID }}
  RAMP_CLIENT_SECRET: ${{ secrets.RAMP_CLIENT_SECRET }}
steps:
  - run: ramp --env production agent login
```

`RAMP_CLIENT_ID` and `RAMP_CLIENT_SECRET` are read automatically. Client-credentials
tokens cannot be refreshed. Use the `expires_in` value from the login output to
schedule the next full login before the access token expires. Human users should use
`ramp auth login` and the browser-based PKCE flow instead.

### Switching identities with profiles

Store human and agent credentials separately, then switch the active identity without
logging in again:

```bash
ramp auth login
ramp agent login
ramp profile human
ramp profile agent
ramp profile list
ramp --profile human funds list --rationale "Review my human-owned funds"
```

The CLI stores these identities separately as `human` and `agent`. The active
profile is used by subsequent commands. Use `--profile` for a single command
without changing the default. `RAMP_PROFILE` pins an identity for automation and
cannot be overridden by a conflicting `--profile` flag.

## Commands

| Command        | Description                                        |
| -------------- | -------------------------------------------------- |
| `auth`         | Login, logout, check status                        |
| `config`       | Get/set CLI configuration                          |
| `env`          | Show or set default environment (sandbox/production)|
| `profile`      | Show, list, or switch credential profiles           |
| `applications` | Apply for a Ramp account                           |
| `skills`       | Browse and install agent skill instructions         |
| `feedback`     | Submit feedback about the CLI                      |

## Resources

12 resources, each with their own tools:

| Resource          | Tools                                                        |
| ----------------- | ------------------------------------------------------------ |
| `accounting`      | `categories`, `category-options`                             |
| `bills`           | `search`, `get`, `draft`, `pending`, `approve`, `attachments`|
| `cards`           | `list`, `activate`, `lock` (aliases also under `funds`)      |
| `funds`           | `list`, `activate`, `creds`, `lock`                          |
| `general`         | `comment`, `explain`, `help-center`                          |
| `purchase-orders` | `search`, `get`                                              |
| `receipts`        | `upload`, `attach`                                           |
| `reimbursements`  | `list`, `pending`, `submit`, `approve`, `edit`               |
| `requests`        | `pending`, `approve`                                         |
| `transactions`    | `list`, `get`, `approve`, `edit`, `missing`, `flag-missing`, `explain-missing`, `memo-suggestions`, `trips` |
| `travel`          | `list`, `create`, `bookings`, `locations`                    |
| `users`           | `list`, `me`, `org-chart`                                    |

Usage: `ramp <resource> <tool> [OPTIONS]`

## Global Flags

| Flag               | Description                                       |
| ------------------ | ------------------------------------------------- |
| `--env`, `-e`      | `production` (default) or `sandbox`               |
| `--output`, `-o`   | Output format: `json` or `table`                  |
| `--agent`          | Machine-readable JSON output (default when piped) |
| `--human`          | Human-readable table output (default in terminal) |
| `--wide`           | Show all columns in table output                  |
| `--quiet`, `-q`    | Suppress progress output                          |
| `--no-input`       | Disable interactive prompts (for CI/scripts)      |

## Tool Flags

Each tool has its own flags. Common patterns:

| Flag                   | Description                              |
| ---------------------- | ---------------------------------------- |
| `--json TEXT`          | Raw JSON request body (bypasses flags); pass a file path to read from a file, or `-` for stdin |
| `--dry_run`, `-n`      | Print request without sending            |
| `--page_size N`        | Results per page                         |
| `--next_page_cursor`   | Resume pagination from previous response |

Run `ramp <resource> <tool> --help` to see all available flags for a tool.

## Agent Mode

`--agent` outputs JSON for scripting and AI agent consumption. Pipe to `jq` for processing:

```bash
ramp transactions list --transactions_to_retrieve my_transactions --rationale "Monthly review" --agent | jq '.data[0]'
ramp users me --rationale "Look up my user ID" --agent | jq '.data[0].user_id'
```

## Development

```bash
git clone https://github.com/ramp-public/ramp-cli.git
cd ramp-cli
uv sync
uv run pre-commit install --install-hooks
uv run pre-commit run --all-files
uv run pytest tests/ -v
```

## License

See [LICENSE](LICENSE) for details.
