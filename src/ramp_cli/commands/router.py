"""Configure coding agents to use Ramp Router."""

from __future__ import annotations

import contextlib
import functools
import hashlib
import hmac
import io
import json
import math
import ntpath
import os
import re
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable, Iterable, Iterator
from contextlib import (
    AbstractContextManager,
    contextmanager,
    nullcontext,
    redirect_stderr,
)
from copy import copy
from dataclasses import dataclass, field
from dataclasses import field as dataclass_field
from dataclasses import replace as dataclass_replace
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from functools import lru_cache
from pathlib import Path, PurePath
from typing import Literal, NoReturn
from urllib.parse import urlsplit
from urllib.request import url2pathname

import click
import httpx
import json5
import questionary
import zstandard
from click.core import ParameterSource

from ramp_cli import (
    __version__,
    admin_defaults,
    claude_cowork,
    codex_desktop,
    codex_hook_trust,
    cost_script,
    hermes_agent,
    json5_edit,
    router_skills,
)
from ramp_cli.commands import (
    antigravity,
    claude_code,
    claude_code_default,
    codex_default,
    conductor,
    cursor,
    cursor_models,
    cursor_variants,
    router_aliases,
    router_credentials,
    router_picks,
    router_repo,
    router_schedule,
    router_settings,
)
from ramp_cli.commands import router_sync as router_sync_module
from ramp_cli.commands.router_connectors import (
    configure_harnesses as configure_connector_harnesses,
)
from ramp_cli.commands.router_sync import (
    SYNC_HOOK_STOP_EVENT,
    SYNC_HOOK_USER_MANAGED,
    SYNC_OPT_OUT_ENV,
    claim_sync_slot,
    command_runs_session_sync,
    log_failure,
    session_sync_hook_command,
    spawn_detached_refresh,
    sync_is_due,
    sync_lock,
    touch_cooldown,
    update_notice,
)
from ramp_cli.commands.router_user import RouterMenuGroup, register_router_user_commands
from ramp_cli.commands.router_user_strategies import (
    output_user_strategies,
    register_user_strategy_commands,
    run_user_strategies,
    use_account_strategies,
)
from ramp_cli.config.settings import config_dir
from ramp_cli.errors import EXIT_AUTH_REQUIRED, EXIT_RUNTIME, RampCLIError
from ramp_cli.output.formatter import (
    print_agent_json,
    print_json,
    print_table,
    resolve_format,
)
from ramp_cli.output.style import show_notice, start_spinner
from ramp_cli.router_connectors import harnesses as connector_harnesses
from ramp_cli.router_connectors import skill as connector_skill
from ramp_cli.router_integrations import integration_package_path
from ramp_cli.router_setup import (
    ROUTER_SETUP_DEFERRED_EXIT_CODE,
    acquire_router_api_key,
    confirm_router_browser_setup,
    record_mdm_event,
)
from ramp_cli.router_ui import launch as router_ui
from ramp_cli.version_check import (
    installed_version_path,
    refresh_version_cache,
    server_recommended_version_path,
    suppress_next_update_notice,
    sync_update_notice_file,
)

DEFAULT_ROUTER_BASE_URL = "https://api.router.com/v1"
LEGACY_ROUTER_BASE_URL = "https://router-api.ramp.com/v1"

# The bundled plugins already take these, and reading them here too means a
# stack other than production can be reached without hand-editing the files
# this command writes, which a later configure would overwrite anyway.
BASE_URL_ENVS = ("RAMP_ROUTER_BASE_URL", "LLM_GATEWAY_BASE_URL")

# Read by the bundled Pi plugin, which Pi gives no other way to be told which
# Router to call.
PI_PLUGIN_CONFIG_FILE = "ramp-router-config.json"
PI_PLUGIN_MODEL_CACHE_FILE = "ramp-router-model-cache.json"
PI_PLUGIN_MODEL_CACHE_KEY_FILE = "ramp-router-model-cache-key"
PI_PLUGIN_RUNTIME_MODELS_FILE = "ramp-router-runtime-models.json"
# The only part of a Pi models.json Router provider entry that configure keeps.
# Pi applies modelOverrides to the plugin's models (context window, thinking
# levels, pricing) without adding models or changing where requests go, and
# the plugin pins identity and destination to Router's catalog regardless.
# Everything else in the entry (baseUrl, api, apiKey, models, headers, ...) is
# the static provider older setups wrote, or would redirect the plugin.
PI_PRESERVED_PROVIDER_KEYS = ("modelOverrides",)
PI_OVERRIDES_KEPT_LIVE_KEY = "provider_overrides_kept_live"
ROUTER_UI_URL = "https://app.router.com"
ROUTER_UI_URL_ENV = "RAMP_ROUTER_UI_URL"
ROUTER_BASE_URL_ENV = BASE_URL_ENVS[0]
# Deployments whose dashboard is not the data-plane host minus /v1.
KNOWN_DEPLOYMENT_UI_URLS = {
    DEFAULT_ROUTER_BASE_URL: ROUTER_UI_URL,
    LEGACY_ROUTER_BASE_URL: ROUTER_UI_URL,
    "https://qa-api.router.com/v1": "https://qa.router.com",
    "https://internal-api.router.com/v1": "https://internal.router.com",
    "https://qa-internal-api.router.com/v1": "https://qa-internal.router.com",
}
ROUTER_PROVIDER = "ramp-router"
# The provider name inside Hermes's own configuration. Hermes ships a bundled
# ``router`` provider profile (hermes-agent plugins/model-providers/router),
# and the ``providers.router`` entry written for older Hermes versions uses
# the same name so both generations resolve one provider identity.
HERMES_ROUTER_PROVIDER = "router"
# Read instead of --api-key so the secret stays out of shell history and out
# of the process list.
CONFIGURE_KEY_ENV = "RAMP_ROUTER_CONFIGURE_API_KEY"
# Newly created keys reach the control-plane database before the data plane's
# request-time projection. Retry only that known-new key long enough for its
# materialized record to arrive.
NEW_KEY_RETRY_DELAYS = (0.25, 0.5, 1.0, 2.0, 4.0, 8.0)

# Router answers a client in that client's own shape when it says which client
# it is. This selects a response format and nothing else.
GATEWAY_CLIENT_HEADER = "X-Gateway-Client"
CODEX_CLIENT_NAME = "codex"
CODEX_ROUTER_CATALOG = "ramp-router-models.json"
CODEX_ROUTER_CATALOG_DIGEST_KEY = "router_catalog_digest"
CODEX_ROUTER_CATALOG_MANAGED_KEY = "router_catalog_managed"
CODEX_MODEL_VIEW_KEY = "codex_model_view"
PLUGIN_MODEL_VIEW_KEY = "model_view"
# The name the Router dashboard serves; manual installs land on the same file.
CODEX_COST_HOOK = "codex-cost-hook"
CODEX_COST_HOOK_MANAGED_KEY = "cost_hook_managed"
# The dashboard origin the setup sends session-usage calls to; the cost hook
# carries it too, but the hook is optional (Windows, failed download).
CODEX_USAGE_ORIGIN_KEY = "usage_origin"
# The digest of the exact SessionStart group this CLI rendered — or the
# user-managed sentinel when a user group already invokes the sync — so only
# that group is ever replaced or removed.
CODEX_SYNC_HOOK_STATE_KEY = "session_sync_hook"
# The Codex catalog slug of the admin default model this setup enforces for
# new sessions, cached from the last configure or refresh. The session-start
# and Stop hooks read it without the network and put config.toml's model back
# to it whenever a session's own pick moved it, so every new session starts on
# the admin default. Absent when no admin default is set.
CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY = "admin_default_model"
# The receipt record of the managed [[hooks.Stop]] group that runs the sync in
# its Stop event mode; the same digest-or-user-managed contract as the
# SessionStart group's CODEX_SYNC_HOOK_STATE_KEY.
CODEX_STOP_SYNC_HOOK_STATE_KEY = "stop_sync_hook"
# Shown in Codex's hook review list and while each hook runs.
CODEX_COST_HOOK_LABEL = "Ramp Router: showing this turn's cost"
CODEX_SYNC_HOOK_LABEL = "Ramp Router: refreshing model settings"
CODEX_STOP_SYNC_HOOK_LABEL = "Ramp Router: restoring the default model"
# The hooks.state entries configure trusted, as {key: trusted_hash}, so
# unconfigure removes exactly those.
CODEX_HOOK_TRUST_STATE_KEY = "trusted_hooks"
# Codex Desktop reads only the first 100 catalog rows by priority, for its
# picker and some per-model checks. Codex core reads every row.
CODEX_CATALOG_MODEL_LIMIT = 100
_GPT_MODEL_ID = re.compile(r"(?:^|[/:.])gpt-")
CLIENT_NAMES = {
    "claude-code": "Claude Code",
    "codex": "Codex",
    "opencode": "OpenCode",
    "pi": "Pi",
    "hermes": "Hermes",
    "conductor": "Conductor",
    "antigravity": "Antigravity",
}
# The command each agent puts on PATH. Used to tell which agents this machine
# actually has, so the picker does not offer to write configuration into
# directories for agents that were never installed. Conductor is absent
# deliberately: it is a macOS app with no PATH executable, so its detection
# lives in conductor.is_installed() and joins the pickers separately.
CLIENT_EXECUTABLES = {
    "claude-code": "claude",
    "codex": "codex",
    "opencode": "opencode",
    "pi": "pi",
    "hermes": "hermes",
}
# Codex ships standalone and inside ChatGPT, with its CLI off PATH. Require
# the bundled CLI so legacy chat-only ChatGPT installs are not counted.
_CODEX_APP_LOCATIONS = (
    Path("/Applications/ChatGPT.app"),
    Path.home() / "Applications" / "ChatGPT.app",
    Path("/Applications/Codex.app"),
    Path.home() / "Applications" / "Codex.app",
    # The picker mod replaces ChatGPT.app with a launcher and moves the real app here.
    Path("/Applications/.openai/ChatGPT.app"),
)
_CODEX_APP_BUNDLED_CLIS = (
    Path("Contents/Resources/codex-cli/bin/codex"),
    Path("Contents/Resources/codex"),
)
# Claude Desktop joins the configure and unconfigure pickers but stays out of
# CLIENT_NAMES: it has no config file of its own, exists only on macOS, and is
# set up through Claude Desktop's profile library rather than through the
# config-path machinery the coding agents share.
COWORK_CLIENT = "cowork"
# Cursor requires explicit, guided setup: its account-synced settings cannot
# be written or restored by the automatic configuration flow.
CURSOR_CLIENT = "cursor"
AGENT_NAMES = {
    **CLIENT_NAMES,
    COWORK_CLIENT: "Claude Desktop",
    CURSOR_CLIENT: "Cursor",
}
# Claude Desktop is the user-facing name: Router switches the whole app, its
# Code tab included, not just Cowork. "cowork" stays accepted, and stays the
# internal id, so existing scripts, receipts, and JSON output keep working.
DESKTOP_COMMAND_NAME = "desktop"


def _command_name(client: str) -> str:
    """The name to type for a client on the command line."""
    return DESKTOP_COMMAND_NAME if client == COWORK_CLIENT else client


class _AgentChoice(click.Choice):
    """Agent names, listing "desktop" where the internal id is "cowork"."""

    def __init__(self, case_sensitive: bool = True):
        super().__init__(
            tuple(_command_name(name) for name in AGENT_NAMES),
            case_sensitive=case_sensitive,
        )

    def convert(self, value, param, ctx):
        if isinstance(value, str) and value.lower() in (
            DESKTOP_COMMAND_NAME,
            COWORK_CLIENT,
        ):
            return COWORK_CLIENT
        return super().convert(value, param, ctx)


ArtifactClaim = Literal["create", "replace"]


@dataclass(frozen=True)
class RouterModel:
    """One model as Router describes it on GET /v1/models.

    Router states its metadata for every model it serves, so this is required
    rather than optional. Guessing a model's efforts or limits from the shape
    of its name produced answers that were confidently wrong, and refusing to
    guess is the point of the extension.
    """

    id: str
    metadata: "RouterModelMetadata"
    # Router's release timestamp, in Unix seconds; 0 when it states none.
    created: int = 0
    # Input, output, and cached-input prices as Router states them: USD per
    # million tokens, as decimal strings; None where it states none.
    pricing: tuple[str | None, str | None, str | None] = (None, None, None)


@dataclass(frozen=True)
class RouterConfigureSummary:
    remaining_credits: Decimal | None
    switchyard_routing_enabled: bool | None
    cost_efficient_routing_enabled: bool | None


@dataclass(frozen=True)
class RouterModelMetadata:
    request_name: str
    # The provider's own spelling of the model, as Router's catalog carries
    # it. Alias candidates are stored provider-qualified against this
    # spelling, which for rolling names such as claude-sonnet-4-5 is a dated
    # snapshot rather than the request name itself.
    provider_model: str
    display_name: str
    description: str
    listing_order: int
    efforts: tuple[tuple[str, str], ...]
    default_effort: str
    input_modalities: tuple[str, ...]
    # Router states a window for every model it serves. The plugins refuse a
    # model without one, so accepting it here would let configure claim
    # success for a list the agent then rejects.
    context_window: int
    max_output_tokens: int
    tool_calls: bool | None
    long_context_token_threshold: int | None = None
    # Set on a caller alias row (its top-level router_alias): its candidates,
    # each as the bare model and as provider:provider_model, for
    # router_aliases.candidate_routes_model. An alias routes models; it
    # isn't one of its own.
    alias_candidates: tuple[str, ...] | None = None
    # Set on a caller alias row that pins an effort (its top-level
    # router_alias.reasoning_effort): an effort variant, not a model.
    pinned_effort: str = ""


def _model_metadata(raw: object, identifier: str) -> RouterModelMetadata:
    """Read Router's description of one model.

    A missing or unrecognized schema is an error rather than a cue to fall
    back. Router publishes this for everything it serves, so its absence means
    the two are out of step, and configuring an agent from guesses would hide
    that until a request failed.
    """
    if not isinstance(raw, dict) or raw.get("schema_version") != 1:
        raise click.ClickException(
            f"Ramp Router described {identifier!r} in a format this version of "
            "the CLI does not understand. Update the Ramp CLI and try again."
        )
    capabilities = raw.get("capabilities")
    capabilities = capabilities if isinstance(capabilities, dict) else {}
    reasoning = capabilities.get("reasoning")
    reasoning = reasoning if isinstance(reasoning, dict) else {}
    modalities = capabilities.get("modalities")
    modalities = modalities if isinstance(modalities, dict) else {}
    listing = raw.get("listing")
    listing = listing if isinstance(listing, dict) else {}

    efforts = tuple(
        (option["value"], option.get("description") or "")
        for option in reasoning.get("efforts") or []
        if isinstance(option, dict) and isinstance(option.get("value"), str)
    )
    inputs = tuple(
        value for value in modalities.get("input") or [] if isinstance(value, str)
    )
    limits = raw.get("limits")
    limits = limits if isinstance(limits, dict) else {}
    tools = capabilities.get("tools")
    tools = tools if isinstance(tools, dict) else {}
    order = listing.get("order")
    return RouterModelMetadata(
        request_name=raw.get("request_name") or "",
        provider_model=raw.get("provider_model") or "",
        display_name=raw.get("display_name") or "",
        description=raw.get("description") or "",
        listing_order=order if isinstance(order, int) else sys.maxsize,
        efforts=efforts,
        default_effort=reasoning.get("default_effort") or "",
        input_modalities=inputs,
        context_window=_token_limit(
            limits.get("context_window"), "context_window", identifier
        ),
        max_output_tokens=_token_limit(
            limits.get("max_output_tokens"), "max_output_tokens", identifier
        ),
        tool_calls=tools.get("supported")
        if isinstance(tools.get("supported"), bool)
        else None,
        long_context_token_threshold=_long_context_threshold(raw.get("pricing")),
    )


def _long_context_threshold(pricing: object) -> int | None:
    """Match the plugins: require a valid threshold and a complete price band."""
    if not isinstance(pricing, dict):
        return None
    threshold = pricing.get("long_context_token_threshold")
    band = pricing.get("long_context")
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, int)
        or not 0 < threshold <= 2**53 - 1
        or not isinstance(band, dict)
    ):
        return None
    for key in ("input", "output"):
        rate = band.get(key)
        if not isinstance(rate, str):
            return None
        try:
            if not math.isfinite(float(Fraction(rate))):
                return None
        except (OverflowError, ValueError, ZeroDivisionError):
            return None
    return threshold


def _token_limit(value: object, field: str, identifier: str) -> int:
    """Read a token limit, refusing one Router did not state.

    A guessed limit makes an agent truncate or over-promise against a boundary
    the model does not have, which surfaces much later as a confusing failure.
    """
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    raise click.ClickException(
        f"Ramp Router did not state {field} for {identifier!r}. "
        "Update the Ramp CLI and try again."
    )


# TODO(router-plugin-npm): Reconsider publishing these plugins if they need a
# lifecycle independent of ramp-cli. Bundling gives us an atomic, offline-tested
# CLI/plugin release, but gives up several npm-distribution benefits:
# - users and third-party installers could install a plugin without ramp-cli;
# - plugin fixes could ship under their own semver without a new Python release;
# - OpenCode/Pi could participate in native package install/update and pinning;
# - npm would provide registry discovery/download telemetry plus standard
#   dependency resolution, caching, lockfile integrity, and provenance tooling.
_OPENCODE_PLUGIN_PACKAGE = "@ramp/router-opencode-provider"
_PI_PLUGIN_PACKAGE = "@ramp/router-pi-provider"


def _human_join(values: list[str]) -> str:
    if len(values) == 1:
        return values[0]
    if len(values) == 2:
        return " and ".join(values)
    return ", ".join(values[:-1]) + f", and {values[-1]}"


def _codex_harness_prompt(
    default_model: str, *, router_models: list[RouterModel] | None = None
) -> str | None:
    executable = shutil.which("codex")
    if executable:
        # Once the config points at Router, the ordinary read reports Router's
        # catalog, which carries no instructions; the bundled read recovers the
        # prompt, so a CLI installed after an earlier configure still gets it.
        return _codex_harness_prompt_from(
            executable, default_model, router_models=router_models
        ) or _codex_harness_prompt_from(
            executable, default_model, bundled=True, router_models=router_models
        )
    # Without a Codex on PATH, the desktop app's bundled CLI is the binary the
    # app actually runs, so its prompt matches the app. Only the bundled read
    # works there, since the app shares a config that may already select Router.
    return _codex_harness_prompt_from(
        _codex_app_bundled_cli(),
        default_model,
        bundled=True,
        router_models=router_models,
    )


def _codex_harness_prompt_from(
    executable: str | Path | None,
    default_model: str,
    *,
    bundled: bool = False,
    router_models: list[RouterModel] | None = None,
) -> str | None:
    """Read Codex's own harness prompt out of the installed binary.

    Codex replaces its prompt with whatever a catalog entry's base_instructions
    says, and that prompt is some 18,000 characters describing its editing
    constraints, tool protocol and output rules. Router cannot supply it and a
    stand-in makes the agent worse, so it comes from the user's own install and
    matches their version. Returns None when Codex is absent or says something
    unexpected, since a missing prompt is better than a wrong one.

    With ``bundled``, the binary's own shipped catalog answers instead of the
    configured provider's: a Codex already pointed at Router reports Router's
    catalog — whose base_instructions are empty — from the ordinary command,
    which is exactly the contamination the bundled read escapes.
    """
    catalog = (
        _bundled_codex_catalog_from(str(executable))
        if bundled and executable
        else _codex_catalog_from(executable)
    )
    if catalog is None:
        return None
    prompts = {
        model["slug"]: model["base_instructions"]
        for model in catalog["models"]
        if isinstance(model, dict)
        and isinstance(model.get("slug"), str)
        and isinstance(model.get("base_instructions"), str)
        and model["base_instructions"]
    }
    if not prompts:
        return None
    if default_model in prompts:
        return prompts[default_model]
    # Router promotes readable picker slugs that differ from Codex's native
    # names. Resolve their stated identity before choosing a shared prompt.
    model = next(
        (
            model
            for model in router_models or ()
            if default_model in (model.id, model.metadata.request_name)
        ),
        None,
    )
    if model is None:
        matches = [
            model
            for model in router_models or ()
            if model.metadata.display_name == default_model
        ]
        if len(matches) == 1:
            model = matches[0]
    if model is not None:
        for name in (
            model.metadata.provider_model,
            model.metadata.request_name,
            model.id,
        ):
            if name in prompts:
                return prompts[name]
    # Codex ships a different prompt per model family, but instructions are a
    # single global setting. With no prompt for the model being configured,
    # take the one the most families share: that is Codex's general harness
    # text rather than a specialization. Ties break on the slug so two runs
    # against the same install agree.
    prompt_stats: dict[str, tuple[int, str]] = {}
    for slug, prompt in prompts.items():
        count, minimum_slug = prompt_stats.get(prompt, (0, slug))
        prompt_stats[prompt] = (count + 1, min(minimum_slug, slug))
    return max(prompt_stats, key=prompt_stats.__getitem__)


@lru_cache(maxsize=4)
def _bundled_codex_catalog_from(executable: str) -> dict | None:
    """Share one offline bundled read across setup during this CLI process."""
    return _codex_catalog_from(executable, bundled=True)


def _codex_catalog_from(
    executable: str | Path | None, *, bundled: bool = False
) -> dict | None:
    if not executable:
        return None
    command = [str(executable), "debug", "models"]
    if bundled:
        command = [
            str(executable),
            "-c",
            f"model_provider={json.dumps('openai')}",
            "debug",
            "models",
            "--bundled",
        ]
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
            check=False,
        )
    except UnicodeError as exc:
        raise click.ClickException(
            f"Could not decode Codex model catalog from {executable}: {exc}"
        ) from None
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    try:
        catalog = json.loads(result.stdout)
    except (json.JSONDecodeError, AttributeError):
        return None
    return (
        catalog
        if isinstance(catalog, dict) and isinstance(catalog.get("models"), list)
        else None
    )


def _codex_bundled_context_windows(executable: str | Path | None) -> dict[str, int]:
    if not executable:
        return {}
    return {
        model["slug"]: model["max_context_window"]
        for model in (_bundled_codex_catalog_from(str(executable)) or {}).get(
            "models", []
        )
        if isinstance(model, dict)
        and isinstance(model.get("slug"), str)
        and isinstance(model.get("max_context_window"), int)
        and not isinstance(model["max_context_window"], bool)
        and model["max_context_window"] > 0
    }


def _codex_original_catalog(root_values: dict) -> str | None:
    """Snapshot the restored provider's catalog for the original profile.

    Codex 0.147.0 caches every provider in the same models_cache.json and keys
    that cache only by Codex version. A profile can therefore select OpenAI
    correctly and still draw Router's cached models. model_catalog_json is
    authoritative, so a profile-local snapshot keeps its picker isolated until
    Codex starts partitioning the shared cache by provider.
    """
    executable = shutil.which("codex")
    if root_values.get("model_catalog_json") or not executable:
        return None

    provider = _codex_restored_provider(root_values)
    if provider == "openai":
        # The ordinary debug command still consults models_cache.json. That is
        # the provider-agnostic cache we are escaping, so a fresh Router entry
        # there would make us snapshot the exact contamination this file is
        # meant to prevent. The bundled catalog cannot read that cache.
        catalog = _bundled_codex_catalog_from(executable)
        if catalog is not None and catalog["models"]:
            return json.dumps(catalog, indent=2) + "\n"
        return None
    else:
        commands = [
            [
                "codex",
                "-c",
                f"model_provider={json.dumps(provider)}",
                "debug",
                "models",
            ]
        ]

    for command in commands:
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
                check=False,
            )
        except UnicodeError as exc:
            raise click.ClickException(
                f"Could not decode Codex model catalog for provider {provider}: {exc}"
            ) from None
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode != 0:
            continue
        try:
            catalog = json.loads(result.stdout)
        except json.JSONDecodeError:
            continue
        if (
            isinstance(catalog, dict)
            and isinstance(catalog.get("models"), list)
            and catalog["models"]
        ):
            return json.dumps(catalog, indent=2) + "\n"
    return None


def _codex_key_command(key_path: Path) -> tuple[str, list[str]]:
    """Return a command that prints the key file, for this platform.

    Codex needs a command rather than an inline token, and the obvious POSIX
    choice does not exist on Windows.
    """
    if os.name == "nt":
        return "cmd", ["/c", "type", str(key_path)]
    return "/bin/cat", [str(key_path)]


def _codex_provider(
    key_path: Path,
    base_url: str | None = None,
    *,
    repository_attribution: bool = False,
    api_key: str | None = None,
) -> str:
    """Describe the Router provider to Codex.

    The credential is read by a command rather than written inline, because
    Codex only refreshes its model list for providers using command auth or a
    ChatGPT account. With experimental_bearer_token it never asks the provider
    what models exist, which is what forced a generated catalog file. Printing
    the key from a private file is the smallest command that satisfies it.

    The client marker is what makes Router answer with Codex's own catalog
    shape. It is declared here rather than left to the version string Codex
    already sends, because that shape carries no harness prompt and is only
    safe alongside the model_instructions_file this same setup writes.
    """
    http_headers = ", ".join(
        f"{json.dumps(name)} = {json.dumps(value)}"
        for name, value in (
            (GATEWAY_CLIENT_HEADER, CODEX_CLIENT_NAME),
            (claude_code.RAMP_CLI_VERSION_HEADER, __version__),
        )
    )
    setup_base_url = base_url
    if repository_attribution:
        setup_base_url, local_key = router_repo.client_credentials(
            base_url or router_base_url(),
            api_key
            if api_key is not None
            else key_path.read_text(encoding="utf-8").strip(),
        )
        if router_repo.is_wrapped(setup_base_url):
            key_path = router_repo.local_token_path(local_key)
    command, args = _codex_key_command(key_path)
    return f'''[model_providers.ramp-router]
name = "Ramp Router"
base_url = "{(setup_base_url or router_base_url()).rstrip("/")}"
wire_api = "responses"
supports_websockets = false
http_headers = {{ {http_headers} }}

[model_providers.ramp-router.auth]
command = {json.dumps(command)}
args = {json.dumps(args)}
timeout_ms = 5000
'''


_TABLE_HEADER = re.compile(r"^\s*\[.*]\s*(?:#.*)?$")
_TOML_LINE = re.compile(r"[^\n]*\n|[^\n]+")
_OWNED_CODEX_TABLE = re.compile(
    r"^\s*\[\s*(?:model_providers|\"model_providers\"|'model_providers')\s*\.\s*"
    r"(?:ramp-router|\"ramp-router\"|'ramp-router')\s*(?:\.|])"
)
# Codex desktop writes quoted keys ("model" = ...), so match those too.
_OWNED_CODEX_ROOT_KEY = re.compile(
    r"""^\s*(["']?)(?:model|model_provider|model_catalog_json|model_instructions_file)\1\s*="""
)
# A Stop group is not ours by header alone; see _is_owned_cost_hook_chunk.
_CODEX_STOP_HOOK_TABLE = re.compile(
    r"^\s*\[\[\s*(?:hooks|\"hooks\"|'hooks')\s*\.\s*"
    r"(?:Stop|\"Stop\"|'Stop')\s*]]\s*(?:#.*)?$"
)
# The bare [hooks.state] header Codex writes above its trust entries.
_CODEX_HOOK_STATE_TABLE = re.compile(
    r"^\s*\[\s*(?:hooks|\"hooks\"|'hooks')\s*\.\s*"
    r"(?:state|\"state\"|'state')\s*]\s*(?:#.*)?$"
)
# A SessionStart group is not ours by header alone; see
# _is_recorded_sync_hook_chunk.
_CODEX_SESSION_START_HOOK_TABLE = re.compile(
    r"^\s*\[\[\s*(?:hooks|\"hooks\"|'hooks')\s*\.\s*"
    r"(?:SessionStart|\"SessionStart\"|'SessionStart')\s*]]\s*(?:#.*)?$"
)
_OWNED_ROOT_KEYS = (
    "model",
    "model_provider",
    "model_catalog_json",
    # Written by this command, so its previous value has to be captured to be
    # given back.
    "model_instructions_file",
)

# Codex has no way to make a profile the default, so Router has to own the root
# keys to be the default. The selection it displaces is written here instead of
# only into the undo receipt, which keeps the previous setup one flag away
# rather than reachable only by unconfiguring.
CODEX_ORIGINAL_PROFILE = "original"
# Codex resolves an empty model_instructions_file to CODEX_HOME and refuses to
# start, so a profile cannot blank the key Router writes at the root. It gets
# its own copy of Codex's prompt instead. Named like the rest of what this
# command writes, since the profile filename is the only one Codex dictates.
CODEX_ORIGINAL_INSTRUCTIONS = "ramp-router-original-instructions.md"
# Codex currently shares models_cache.json across providers. The original
# profile points at this provider-specific snapshot instead.
CODEX_ORIGINAL_CATALOG = "ramp-router-original-models.json"
# Records what the escape profile held when it was written, so a profile the
# user has since edited is left alone instead of deleted.
CODEX_ORIGINAL_PROFILE_DIGEST_KEY = "original_profile_digest"
# Names the file this CLI created, so unconfigure removes only its own and
# never a profile the user happened to name the same.
CODEX_ORIGINAL_PROFILE_STATE_KEY = "original_profile"
CODEX_ORIGINAL_CATALOG_DIGEST_KEY = "original_catalog_digest"
CODEX_ORIGINAL_CATALOG_STATE_KEY = "original_catalog"
CODEX_ORIGINAL_INSTRUCTIONS_DIGEST_KEY = "original_instructions_digest"
CODEX_ORIGINAL_INSTRUCTIONS_STATE_KEY = "original_instructions"
CODEX_PREEXISTING_ROUTER_SESSIONS_STATE_KEY = "preexisting_router_sessions"
# Codex keeps live transcripts under sessions/ and moves an archived thread's
# transcript into archived_sessions/. Every pass over Codex transcripts must
# cover both: the archived list is filtered by provider exactly like the live
# one, so a transcript retagged in only one direction is stranded out of view.
CODEX_SESSION_DIRECTORIES = ("sessions", "archived_sessions")


# prompt_toolkit ships ("selected", "reverse"), which paints checked rows in
# inverse video. Each class is stated outright so selected rows carry the brand
# color the rest of the CLI uses while remaining distinct from the cursor.
_RAMP_YELLOW = (228, 242, 33)
_PICKER_YELLOW = "#e4f221"
_PICKER_POINTER = "\u25b6"


@lru_cache(maxsize=1)
def _picker_style() -> questionary.Style:
    return questionary.Style(
        [
            ("qmark", f"fg:{_PICKER_YELLOW} bold"),
            ("question", "bold"),
            ("instruction", "fg:#8a8a8a"),
            ("pointer", f"fg:{_PICKER_YELLOW} bold"),
            ("highlighted", "fg:#ffffff bold noreverse"),
            ("selected", f"fg:{_PICKER_YELLOW} noreverse"),
            ("answer", f"fg:{_PICKER_YELLOW} bold"),
            ("text", "fg:#a8a8a8"),
            ("disabled", "fg:#585858 italic"),
        ]
    )


def __getattr__(name: str):
    # The style is built once, on first use.
    if name == "_PICKER_STYLE":
        return _picker_style()
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _codex_original_profile_path(home: Path) -> Path:
    return home / f"{CODEX_ORIGINAL_PROFILE}.config.toml"


def _claim_escape_artifact(
    path: Path,
    state: dict,
    state_key: str,
    digest_key: str,
) -> ArtifactClaim | None:
    """Decide what to do with an escape artifact this run wants to own.

    A missing path can be created exclusively. An existing path is replaceable
    only when the receipt names it and its recorded digest still matches.
    Matching bytes alone establish no provenance: a user can independently
    create exactly the same default profile or overlay.
    """
    if not path.exists():
        return "create"
    if (
        state.get(state_key) == path.name
        and isinstance(state.get(digest_key), str)
        and _is_unmodified(path, state.get(digest_key))
    ):
        return "replace"
    return None


def _record_escape_artifact(
    state: dict,
    path: Path,
    content: str,
    state_key: str,
    digest_key: str,
) -> bool:
    """Record one owned artifact; return whether the receipt changed."""
    recorded = (path.name, _content_digest(content))
    if (state.get(state_key), state.get(digest_key)) == recorded:
        return False
    state[state_key], state[digest_key] = recorded
    return True


def _render_codex_original_profile(
    root_values: dict,
    instructions: Path | None = None,
    catalog: Path | None = None,
) -> str:
    """Render the profile that puts a session back on the previous provider.

    A profile overrides only the keys it states, and the base config now holds
    Router's values, so every key Router writes has to be answered here. A
    config that never named a provider still names the built-in one, and one
    that never named an instructions file is pointed at its own copy of
    Codex's prompt rather than being left to inherit Router's.
    """
    values = {key: root_values.get(key) for key in _OWNED_ROOT_KEYS}
    # Do not synthesize a model when the previous setup had none. Once this
    # profile selects its provider and isolated catalog, Codex resolves that
    # catalog's own default without inheriting Router's root model.
    values["model_provider"] = values.get("model_provider") or "openai"
    if instructions is not None and not values.get("model_instructions_file"):
        values["model_instructions_file"] = str(instructions)
    if catalog is not None and not values.get("model_catalog_json"):
        values["model_catalog_json"] = str(catalog)
    return "".join(
        f"{key} = {json.dumps(value)}\n"
        for key, value in values.items()
        if value is not None
    )


_PROFILE_CLIENTS = ("claude-code", "codex")
_MODEL_VIEW_CLIENTS = (*_PROFILE_CLIENTS, "opencode", "pi", "antigravity")


def _profile_notice(results: list[dict], restore_clients: str) -> list[str]:
    """Spell out what taking the default costs, for the agents it costs it in.

    Neither Claude Code nor Codex can select a profile by default, so Router
    has to own the default outright, and that is not something a user should
    discover from a support thread. Returns no lines when neither was
    configured, since nothing was displaced.
    """
    configured = [
        result["client"] for result in results if result["client"] in _PROFILE_CLIENTS
    ]
    if not configured:
        return []
    names = " & ".join(CLIENT_NAMES[client] for client in configured)
    verb = "supports" if len(configured) == 1 else "support"
    lines = [
        f"{names} only {verb} one model provider at a time, so we've replaced "
        "the default with Ramp Router.",
    ]
    escapes = [
        result.get("original_setup_command")
        for result in results
        if result.get("original_setup_command")
    ]
    if escapes:
        lines += ["", "Run your previous setup at any time in parallel:"]
        lines += [f"  {escape}" for escape in escapes]
    lines += [
        "",
        "To remove Router and make your previous setup the default again:",
        f"  ramp router unconfigure{restore_clients}",
    ]
    if "claude-code" in configured:
        # Last, because it is the consequence a reader should leave with rather
        # than something to scroll past on the way to the commands.
        lines += [
            "",
            "claude.ai connectors and other subscription-only features are "
            "unavailable in Claude Code while Router is the default.",
        ]
    return lines


def _read_state_file(path: Path) -> dict:
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _read_codex_catalog(path_value: object) -> dict | None:
    if not isinstance(path_value, str) or not path_value:
        return None
    catalog_path = Path(path_value).expanduser()
    if not catalog_path.is_absolute():
        return None
    try:
        catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    models = catalog.get("models") if isinstance(catalog, dict) else None
    return catalog if isinstance(models, list) and bool(models) else None


def _codex_catalog_is_usable(path_value: object) -> bool:
    return _read_codex_catalog(path_value) is not None


def _codex_original_profile_is_usable(home: Path, state: dict) -> bool:
    """Check that an unowned profile still escapes Router safely.

    Codex writes selections such as model_reasoning_effort back into the active
    profile. That intentionally breaks our deletion digest, but it does not
    make the profile unusable. Provider and catalog are the fields that decide
    whether the command really leaves Router, so validate those directly.
    """
    root_values = state.get("root")
    if not isinstance(root_values, dict):
        return False
    try:
        profile = tomllib.loads(
            _codex_original_profile_path(home).read_text(encoding="utf-8")
        )
    except (OSError, UnicodeError, tomllib.TOMLDecodeError):
        return False
    if profile.get("model_provider") != _codex_restored_provider(root_values):
        return False

    expected_catalog = root_values.get("model_catalog_json")
    if not isinstance(expected_catalog, str) or not expected_catalog:
        expected_catalog = str(home / CODEX_ORIGINAL_CATALOG)
    if profile.get("model_catalog_json") != expected_catalog:
        return False
    catalog = _read_codex_catalog(expected_catalog)
    if catalog is None:
        return False
    profile_model = profile.get("model")
    catalog_models = {
        model.get("slug")
        for model in catalog["models"]
        if isinstance(model, dict) and isinstance(model.get("slug"), str)
    }
    if profile_model is not None and profile_model not in catalog_models:
        return False
    if root_values.get("model_catalog_json"):
        # A catalog from the pre-Router config is user-selected provenance.
        return True

    catalog_path = Path(expected_catalog)
    if state.get(CODEX_ORIGINAL_CATALOG_STATE_KEY) == catalog_path.name and isinstance(
        state.get(CODEX_ORIGINAL_CATALOG_DIGEST_KEY), str
    ):
        return _is_unmodified(
            catalog_path, state.get(CODEX_ORIGINAL_CATALOG_DIGEST_KEY)
        )

    # A profile may survive because Codex added harmless settings and broke
    # its ownership digest. If its catalog lacks receipt provenance too,
    # compare it with a fresh provider-specific snapshot before advertising.
    expected_body = _codex_original_catalog(root_values)
    if expected_body is None:
        return False
    try:
        return catalog_path.read_text(encoding="utf-8") == expected_body
    except (OSError, UnicodeError):
        return False


def _claude_original_settings_are_usable(path: Path, state: dict) -> bool:
    """Validate an escape overlay independently of who owns its file."""
    try:
        current = claude_code.read_settings(claude_code.original_settings_path(path))
    except click.ClickException:
        return False
    expected = claude_code.plan_original_settings(state)
    current_environment = current.get("env")
    expected_environment = expected.get("env")
    if not isinstance(current_environment, dict) or not isinstance(
        expected_environment, dict
    ):
        return False
    if any(
        current_environment.get(key) != value
        for key, value in expected_environment.items()
    ):
        return False
    return all(
        current.get(key) == value for key, value in expected.items() if key != "env"
    )


def _original_setup_command(client: str, path: Path) -> str | None:
    """How to run one agent on the setup Router replaced, if we kept it.

    A receipt proves ownership. A profile Codex or the user has since edited
    remains theirs, but can still be offered when its provider and catalog
    prove that it safely runs the setup Router replaced.
    """
    if client == "codex":
        state = _read_state_file(path.parent / "ramp-router-state.json")
        if _codex_original_profile_is_usable(path.parent, state):
            return f"codex --profile {CODEX_ORIGINAL_PROFILE}"
        return None
    if client == "claude-code":
        try:
            state = claude_code.read_state(path)
        except click.ClickException:
            return None
        if _claude_original_settings_are_usable(path, state):
            original = claude_code.plan_original_settings(state)
            return claude_code.original_settings_command(
                path, use_default_model="model" not in original
            )
    return None


def _clients_with_a_receipt() -> tuple[str, ...]:
    """Return the agents this CLI has a Router setup recorded for.

    Deliberately weaker than configured_router_clients, which also requires a
    readable credential: an unusable key is a reason to unconfigure, not a
    reason to hide the agent from the list of what can be undone.
    """
    return tuple(
        client
        for client in CLIENT_NAMES
        if (_client_config_path(client).parent / "ramp-router-state.json").is_file()
    )


def _installed_clients() -> tuple[str, ...]:
    """Return the coding agents whose commands are present on this machine.

    Configuration directories can outlive an uninstall or be created by setup
    before the agent exists. Detection only narrows what the picker offers;
    naming an agent explicitly still supports preconfiguration.
    """
    return tuple(
        client
        for client, executable in CLIENT_EXECUTABLES.items()
        if shutil.which(executable)
    )


def _codex_app_bundled_cli() -> Path | None:
    """Locate the Codex CLI bundled inside Codex or ChatGPT on this Mac."""
    if sys.platform != "darwin":
        return None
    for location in _CODEX_APP_LOCATIONS:
        for relative_path in _CODEX_APP_BUNDLED_CLIS:
            bundled_cli = location / relative_path
            if bundled_cli.is_file():
                return bundled_cli
    return None


def _codex_app_installed() -> bool:
    """Report whether a desktop app with Codex is installed on this Mac.

    The app reads the same Codex config the Codex entry writes, so it earns
    that entry a place in the picker even where no `codex` is on PATH.
    """
    return _codex_app_bundled_cli() is not None


def _detected_clients() -> tuple[str, ...]:
    """Return every harness present on this machine, apps included.

    PATH detection alone misses Conductor, which ships no executable, and
    Codex on machines that only have a desktop app's bundled CLI.
    """
    detected = set(_installed_clients())
    if _codex_app_installed():
        detected.add("codex")
    if conductor.is_installed():
        detected.add("conductor")
    if antigravity.is_installed():
        detected.add("antigravity")
    if claude_cowork.is_available():
        detected.add(COWORK_CLIENT)
    return tuple(client for client in AGENT_NAMES if client in detected)


def _cursor_routes_to_router() -> bool:
    """Report whether Cursor's OpenAI base-URL override points at Router.

    Any known Router deployment counts, as does the one this command targets,
    so a key pasted against QA or a custom gateway still reads as connected.
    """
    return _is_router_url(cursor.override_base_url())


def _is_router_url(url: str | None) -> bool:
    return url is not None and url in {router_base_url(), *KNOWN_DEPLOYMENT_UI_URLS}


def _can_draw_picker(ctx: click.Context) -> bool:
    """Report whether there is a terminal to draw the picker on.

    An installer or CI job supplies the key through the environment without
    passing --no-input, and a full-screen prompt in that shape aborts the
    command instead of configuring anything. Omitting client names there
    configures all automatic integrations, including available desktop apps.
    """
    if ctx.obj["no_input"]:
        return False
    return all(
        hasattr(stream, "isatty") and stream.isatty()
        for stream in (sys.stdin, sys.stdout)
    )


def _can_prompt(ctx: click.Context, fmt: str) -> bool:
    """Keep machine output non-interactive even when it is attached to a TTY."""
    return fmt != "json" and _can_draw_picker(ctx)


def _pick_installed_clients() -> tuple[str, ...]:
    """Ask which coding agents to configure, with no agents preselected.

    Cowork is deliberately not a line here and asks no question of its own:
    it is Claude Desktop's side of the same Claude setup, so the one Claude
    entry covers both Claude apps, the way the one Codex entry covers the
    Codex CLI and the Codex app.
    """
    candidates = _installed_clients()
    codex_cli_installed = "codex" in candidates
    codex_app_installed = _codex_app_installed()
    if not codex_cli_installed and codex_app_installed:
        # The desktop app carries its CLI inside the bundle rather than on
        # PATH, so command detection alone misses app-only machines.
        candidates = tuple(
            client
            for client in CLIENT_EXECUTABLES
            if client in candidates or client == "codex"
        )
    if conductor.is_installed():
        # Conductor ships no PATH executable, so app-level detection is what
        # earns it a line beside the agents found by command name.
        candidates = (*candidates, "conductor")
    if antigravity.is_installed():
        candidates = (*candidates, "antigravity")
    cowork_available = claude_cowork.is_available()
    if cowork_available and "claude-code" not in candidates:
        # The Claude entry is the only interactive road to Cowork, so an
        # available Cowork earns it a place even where Claude Code itself
        # was not detected.
        candidates = (*candidates, "claude-code")
    if not candidates:
        # Detection may miss, and preparing an agent before installing it is
        # supported. Hermes needs its executable; Conductor needs its app.
        click.echo("No coding agents found. Showing every agent Router supports.")
        candidates = tuple(
            client
            for client in CLIENT_NAMES
            if (client != "hermes" or hermes_agent.hermes_executable() is not None)
            and (client != "conductor" or conductor.is_installed())
            and (client != "antigravity" or antigravity.is_installed())
        )
    # The list says which apps an entry covers, so nobody has to think of
    # Claude Code and Claude Desktop as two separate things to configure.
    titles = dict(AGENT_NAMES)
    # Like the Claude entry, the Codex title names only the apps found here,
    # so a Mac without the Codex CLI is never told it has one.
    if codex_cli_installed and codex_app_installed:
        titles["codex"] = "Codex (CLI + desktop app)"
    elif codex_app_installed:
        titles["codex"] = "Codex (desktop app)"
    if cowork_available:
        titles["claude-code"] = "Claude (CLI + desktop app)"
    selected = _pick_clients(
        "Choose the agents you want to configure with Ramp Router",
        candidates,
        titles=titles,
    )
    if cowork_available and "claude-code" in selected:
        # The Claude entry covers both Claude apps without another question,
        # the way the Codex entry covers the Codex CLI and app. The same
        # availability answer that rendered the label expands the selection,
        # so what was promised on screen is exactly what happens.
        selected = tuple(
            dict.fromkeys(
                expanded
                for client in selected
                for expanded in (
                    ("claude-code", COWORK_CLIENT)
                    if client == "claude-code"
                    else (client,)
                )
            )
        )
    return selected


_BACK_TO_ROUTER_MENU = object()
_UNCHECKED = object()


def _agent_checkbox(message, *, choices, validate, **kwargs):
    from prompt_toolkit.keys import Keys  # noqa: PLC0415
    from questionary.prompts.common import InquirerControl  # noqa: PLC0415

    submit = object()
    prompt = questionary.select(
        message,
        choices=[*choices, questionary.Choice("Submit", value=submit)],
        **kwargs,
    )
    control = next(
        control
        for control in prompt.application.layout.find_all_controls()
        if isinstance(control, InquirerControl)
    )
    labels = {choice.value: choice.title for choice in choices}
    selected = set()

    def redraw():
        for choice in choices:
            choice.title = (
                f"{'●' if choice.value in selected else '○'} {labels[choice.value]}"
            )

    def toggle(event):
        value = control.get_pointed_at().value
        if value is submit:
            return
        if value in selected:
            selected.remove(value)
        else:
            selected.add(value)
        control.error_message = None
        redraw()

    bindings = prompt.application.key_bindings
    bindings.remove(Keys.ControlM)

    @bindings.add(Keys.ControlM, eager=True)
    def accept(event):
        if control.get_pointed_at().value is not submit:
            toggle(event)
            return
        answer = [choice.value for choice in choices if choice.value in selected]
        verdict = validate(answer)
        if verdict is not True:
            control.error_message = str(verdict)
            return
        control.is_answered = True
        event.app.exit(result=answer)

    bindings.add(" ", eager=True)(toggle)

    @bindings.add("a", eager=True)
    def toggle_all(event):
        if len(selected) == len(choices):
            selected.clear()
        else:
            selected.update(labels)
        control.error_message = None
        redraw()

    @bindings.add(Keys.Escape, eager=True)
    def go_back(event):
        event.app.exit(result=_BACK_TO_ROUTER_MENU)

    redraw()
    return prompt


def _pick_clients(
    message: str,
    candidates: tuple[str, ...],
    titles: dict[str, str] | None = None,
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    """Ask which of ``candidates`` to act on, starting with none selected."""
    labels = titles or AGENT_NAMES
    selected = _agent_checkbox(
        message,
        choices=[
            questionary.Choice(title=labels[client], value=client, checked=False)
            for client in candidates
        ],
        validate=lambda answer: (
            allow_empty or bool(answer) or "Select at least one agent."
        ),
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(↑/↓ move, enter/space toggle, a toggle all; Submit confirm, Esc back)",
    ).ask()
    if selected is _BACK_TO_ROUTER_MENU:
        ctx = click.get_current_context()
        click.echo(ctx.parent.get_help())
        ctx.exit()
    if selected is None:
        raise click.Abort()
    return tuple(selected)


def _pick_claude_models(
    current: str = "compact", clients: tuple[str, ...] = ("claude-code",)
) -> str:
    model_clients = tuple(client for client in clients if client in _MODEL_VIEW_CLIENTS)
    subject = _human_join([CLIENT_NAMES[client] for client in model_clients])
    recommended_default = any(
        client in (*_PROFILE_CLIENTS, "antigravity") for client in model_clients
    )
    recommended = "Recommended models"
    if recommended_default:
        recommended += " (default)"
    if "opencode" in model_clients:
        recommended += " - OpenCode can use only these"
    selected = questionary.select(
        f"Which models should {subject} show?",
        choices=[
            questionary.Choice(title=recommended, value="compact"),
            questionary.Choice(
                title="All available models"
                + ("" if recommended_default else " (default)"),
                value="all",
            ),
        ],
        default=current,
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if selected is None:
        raise click.Abort()
    return selected


def _workspace_options(command):
    """Display flags shared by `ramp router` and `ramp router ui`."""
    command = click.option(
        "--theme",
        "theme_mode",
        type=click.Choice(("auto", "dark", "light", "terminal"), case_sensitive=False),
        envvar="RAMP_ROUTER_THEME",
        default=None,
        show_default="auto",
        help="Adapt to the terminal, use a fixed palette, or inherit its ANSI colors.",
    )(command)
    command = click.option(
        "--height",
        "inline_height",
        type=click.IntRange(12, 60),
        default=38,
        show_default=True,
        help="Inline workspace height in terminal rows; requires --inline.",
    )(command)
    return click.option(
        "--inline",
        is_flag=True,
        help="Run beneath the shell prompt instead of full-screen (macOS/Linux).",
    )(command)


def _workspace_display(
    ctx: click.Context, inline: bool, inline_height: int, theme_mode: str | None
) -> dict:
    """Only flags typed on this command, so `router --inline ui` keeps --inline."""
    height_given = (
        ctx.get_parameter_source("inline_height") == ParameterSource.COMMANDLINE
    )
    if (
        height_given
        and not inline
        and not ctx.meta.get(router_ui.DISPLAY_KEY, {}).get("inline")
    ):
        raise click.UsageError("--height requires --inline.")
    display = {"theme_mode": theme_mode} if theme_mode else {}
    if inline:
        display["inline"] = True
    if height_given:
        display["inline_height"] = inline_height
    return display


@click.group(
    "router",
    cls=RouterMenuGroup,
    invoke_without_command=True,
    no_args_is_help=False,
    help="Connect coding agents and desktop apps to Ramp Router",
)
@_workspace_options
@click.pass_context
def router_group(
    ctx: click.Context, inline: bool, inline_height: int, theme_mode: str | None
) -> None:
    # Subcommands that open the workspace (e.g. `router --inline account`)
    # inherit these display flags through ctx.meta.
    ctx.meta[router_ui.DISPLAY_KEY] = _workspace_display(
        ctx, inline, inline_height, theme_mode
    )
    if ctx.invoked_subcommand is None and not router_ui.launch(ctx):
        click.echo(ctx.get_help())
        ctx.exit(2)


@router_group.command(
    "ui",
    help="Open the Router workspace, full-screen or inline beneath your prompt.",
    short_help="Open the Router workspace.",
)
@_workspace_options
@click.pass_context
def router_workspace(
    ctx: click.Context, inline: bool, inline_height: int, theme_mode: str | None
) -> None:
    ctx.meta[router_ui.DISPLAY_KEY] = {
        **ctx.meta.get(router_ui.DISPLAY_KEY, {}),
        **_workspace_display(ctx, inline, inline_height, theme_mode),
    }
    if not router_ui.launch(ctx, explicit=True):
        raise click.UsageError(
            "Router UI needs an interactive human terminal. Remove --agent, "
            "--no-input, --quiet, and JSON output; use router subcommands for scripts."
        )


register_router_user_commands(
    router_group,
    picker_style=_picker_style,
    picker_pointer=_PICKER_POINTER,
    # Late-bound: the clipboard helper is defined further down this module.
    copy_to_clipboard=lambda text: _copy_to_clipboard(text),
)


@router_group.command("codex-connection-fingerprint", hidden=True)
def router_codex_connection_fingerprint() -> None:
    path = _client_config_path("codex")
    _, config = _read_codex_config(path)
    if config.get("model_provider") != ROUTER_PROVIDER:
        click.echo("unconfigured")
        return
    base_url = _stored_router_base_url("codex", path)
    try:
        api_key = _stored_router_api_key("codex", path)
    except click.ClickException:
        api_key = None
    # MDM compares connections without copying credentials into shell variables
    # or treating refreshed models and version headers as a connection change.
    click.echo(_content_digest(json.dumps([base_url, api_key])))


@router_group.command(
    "configure-cowork",
    hidden=True,
    help="Deprecated alias for 'ramp router configure desktop'.",
)
@click.option(
    "--setup-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Router setup JSON downloaded by the Get started button.",
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key. Opens browser setup when omitted. "
        f"Set {CONFIGURE_KEY_ENV} instead to keep it out of shell history."
    ),
)
@click.option(
    "--no-browser",
    is_flag=True,
    help="Print the Router setup URL instead of opening a browser.",
)
@click.pass_context
def router_configure_cowork(
    ctx: click.Context,
    setup_file: Path | None,
    api_key: str | None,
    no_browser: bool,
) -> None:
    """Kept for scripts and muscle memory; Cowork now lives in configure."""
    _run_configure(
        ctx,
        clients=(COWORK_CLIENT,),
        setup_file=setup_file,
        api_key=api_key,
        no_browser=no_browser,
        claude_models=None,
        api_key_source=ctx.get_parameter_source("api_key"),
        legacy_cowork_alias=True,
    )


@router_group.command(
    "unconfigure-cowork",
    hidden=True,
    help="Deprecated alias for 'ramp router unconfigure desktop'.",
)
@click.pass_context
def router_unconfigure_cowork(ctx: click.Context) -> None:
    """Kept for scripts and muscle memory; Cowork now lives in unconfigure."""
    _run_unconfigure(ctx, clients=(COWORK_CLIENT,), legacy_cowork_alias=True)


def _validate_deployment_url(
    ctx: click.Context, param: click.Parameter, value: str | None
) -> str | None:
    if value is None:
        return None
    value = value.strip().rstrip("/")
    parsed = urlsplit(value)
    loopback = parsed.hostname in ("localhost", "127.0.0.1")
    if not parsed.hostname or parsed.scheme not in (
        ("https", "http") if loopback else ("https",)
    ):
        raise click.BadParameter(
            "must be an HTTPS URL (http:// is allowed only for localhost)"
        )
    expected_path = "/v1" if param.name == "base_url" else ""
    if parsed.path != expected_path or parsed.query or parsed.fragment:
        raise click.BadParameter(
            "must end in /v1 with no query or fragment"
            if expected_path
            else "must be an origin with no path, query, or fragment"
        )
    return value


@dataclass(frozen=True)
class _CursorOptions:
    """The Cursor model-list and effort-variant flags, as typed."""

    models_view: str | None = None
    effort_variants: tuple[tuple[str, tuple[str, ...]], ...] | None = None
    no_effort_variants: bool = False

    def given(self) -> bool:
        return self.models_view is not None

    def variants_given(self) -> bool:
        return self.effort_variants is not None or self.no_effort_variants


def _cursor_options(
    cursor_models_view: str | None,
    effort_variants: tuple[str, ...] = (),
    no_effort_variants: bool = False,
) -> _CursorOptions:
    """Check the flags' shapes before any browser or network work."""
    if effort_variants and no_effort_variants:
        raise click.UsageError(
            "--effort-variants cannot be combined with --no-effort-variants."
        )
    variants = (
        tuple(cursor_variants.parse_variant_flags(effort_variants))
        if effort_variants
        else None
    )
    return _CursorOptions(
        models_view=cursor_models_view.lower() if cursor_models_view else None,
        effort_variants=variants,
        no_effort_variants=no_effort_variants,
    )


def _cursor_model_options(command):
    """The flags `configure cursor` and `ramp router cursor` share."""
    command = click.option(
        "--no-effort-variants",
        is_flag=True,
        help="Remove the effort-variant names this machine set up.",
    )(command)
    command = click.option(
        "--effort-variants",
        metavar="MODEL=LEVEL[,LEVEL]",
        multiple=True,
        help="Add Cursor model names that pin a higher effort, such as "
        "ramp-opus-5-5-high, for Claude models and Router's recommended GPT "
        "models. Repeatable; MODEL is claude-opus-5-5, ramp-opus-5-5, "
        "opus-5-5 or gpt-6-luna. Saved for later runs.",
    )(command)
    return click.option(
        "--cursor-models",
        "cursor_models_view",
        type=click.Choice(
            (cursor_models.VIEW_COMPACT, cursor_models.VIEW_ALL), case_sensitive=False
        ),
        help="Models Cursor lists: Router's recommended list (compact) or all "
        "models. Saved for later runs. Without it, a non-interactive run keeps "
        "the saved choice (all models on a first run) and removes nothing; "
        "with it, it also removes models setup added that the choice leaves "
        "out, without asking. Models you added yourself are never removed.",
    )(command)


@router_group.command(
    "configure",
    help=(
        "Configure coding agents and desktop apps. Omit names to choose "
        "interactively, or configure all automatic integrations without a terminal. "
        "A Cursor-only run that sets nothing up says why and exits 1."
    ),
)
@click.argument(
    "clients",
    type=_AgentChoice(case_sensitive=False),
    nargs=-1,
)
@click.option(
    "--setup-file",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="Router setup JSON downloaded by the Get started button.",
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key. Opens browser setup when omitted. "
        f"Set {CONFIGURE_KEY_ENV} instead to keep it out of shell history."
    ),
)
@click.option(
    "--no-browser",
    is_flag=True,
    help="Print the Router setup URL instead of opening a browser.",
)
@click.option(
    "--connectors",
    is_flag=True,
    help=(
        "Sign in with connector access on every run, enable MCP, and configure Claude Code, "
        "Claude Desktop, Codex, OpenCode, or Pi. Create a key if none is saved; otherwise offer reuse. "
        "Bare --connectors includes installed Claude Desktop and restarts it."
    ),
)
@click.option(
    "--enable-agent",
    is_flag=True,
    help="Sign in, configure selected harnesses, and enable background refresh and repository tagging.",
)
@click.option(
    "--reuse-existing-key",
    is_flag=True,
    help=(
        "Reuse a saved key for this Router deployment without a key picker. "
        "Opens browser setup if none is saved; fails if saved keys disagree."
    ),
)
@click.option(
    "--confirm-browser",
    is_flag=True,
    help=(
        "Show a macOS Connect/Later dialog before browser setup. "
        "Later or a five-minute timeout defers setup with exit code 3."
    ),
)
@click.option(
    "--no-skills",
    is_flag=True,
    help=(
        "Leave out the Router skills setup installs with each harness, and "
        "remove the ones it installed. Stays off for later refreshes. "
        f"{router_skills.OPT_OUT_ENV}=1 does the same."
    ),
)
@click.option(
    "--codex-models",
    type=click.Choice(("compact", "all"), case_sensitive=False),
    help="Models shown by Codex: compact recommendations (default) or all models. Saved across refreshes.",
)
@click.option(
    "--opencode-models",
    type=click.Choice(("compact", "all"), case_sensitive=False),
    help="Models OpenCode offers: all models (default) or compact recommendations, the only models OpenCode can then use. Saved across refreshes.",
)
@click.option(
    "--pi-models",
    type=click.Choice(("compact", "all"), case_sensitive=False),
    help="Models shown by Pi: all models (default) or compact recommendations. Saved across refreshes.",
)
@click.option(
    "--claude-models",
    type=click.Choice(("compact", "all"), case_sensitive=False),
    help="Models shown by Claude Code: recommended compact list or all models.",
)
@click.option(
    "--antigravity-models",
    type=click.Choice(("compact", "all"), case_sensitive=False),
    help=(
        "Models shown by Antigravity: compact recommendations (default) or all "
        "models. Saved across refreshes."
    ),
)
@click.option(
    "--base-url",
    metavar="URL",
    envvar=ROUTER_BASE_URL_ENV,
    callback=_validate_deployment_url,
    help="Router gateway /v1 URL written into agent configs (HTTPS).",
)
@click.option(
    "--ui-url",
    metavar="URL",
    envvar=ROUTER_UI_URL_ENV,
    callback=_validate_deployment_url,
    help="Router web app origin for browser setup and dashboard links (HTTPS).",
)
@_cursor_model_options
@click.pass_context
def router_configure(
    ctx: click.Context,
    clients: tuple[str, ...],
    setup_file: Path | None,
    api_key: str | None,
    no_browser: bool,
    connectors: bool,
    enable_agent: bool,
    reuse_existing_key: bool,
    confirm_browser: bool,
    no_skills: bool,
    claude_models: str | None,
    codex_models: str | None,
    opencode_models: str | None,
    pi_models: str | None,
    antigravity_models: str | None,
    base_url: str | None,
    ui_url: str | None,
    cursor_models_view: str | None = None,
    effort_variants: tuple[str, ...] = (),
    no_effort_variants: bool = False,
) -> None:
    if no_skills:
        # Read wherever a harness is configured, the workspace's own
        # 'configure connect' child process included.
        os.environ[router_skills.OPT_OUT_ENV] = "1"
    cursor_options = _cursor_options(
        cursor_models_view, effort_variants, no_effort_variants
    )
    if (
        cursor_options.given() or cursor_options.variants_given()
    ) and CURSOR_CLIENT not in clients:
        raise click.UsageError(
            "--cursor-models, --effort-variants and --no-effort-variants apply "
            "to Cursor: "
            "'ramp router configure cursor --cursor-models compact|all'."
        )
    if confirm_browser and no_browser:
        raise click.UsageError(
            "--confirm-browser cannot be combined with --no-browser."
        )
    if connectors and confirm_browser:
        raise click.UsageError(
            "--connectors cannot be combined with --confirm-browser."
        )
    if enable_agent:
        if confirm_browser or setup_file is not None or reuse_existing_key:
            raise click.UsageError(
                "--enable-agent cannot be combined with --confirm-browser, --setup-file, or --reuse-existing-key."
            )
        fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
        if (
            fmt == "json"
            or ctx.obj.get("no_input")
            or ctx.obj.get("agent_mode")
            or not _can_prompt(ctx, fmt)
        ):
            raise click.UsageError(
                "--enable-agent requires an interactive human terminal."
            )
        if os.environ.get(SYNC_OPT_OUT_ENV):
            raise click.UsageError(
                f"Unset {SYNC_OPT_OUT_ENV} before enabling the agent."
            )
        if (
            sys.platform not in ("darwin", "win32")
            and not sys.platform.startswith("linux")
        ) or not router_repo.service_supported():
            raise click.UsageError(
                "--enable-agent requires the native Router agent and a supported service manager."
            )
        base = base_url or router_base_url()
        origin = ui_url or _statusline_origin(base)
        _validate_deployment_url(ctx, click.Option(["--base-url"]), base)
        _validate_deployment_url(ctx, click.Option(["--ui-url"]), origin)
        if origin != _router_key_origin(base):
            raise click.UsageError("Router API and sign-in deployments must match.")
        # Cursor is named explicitly only: its binding is what the agent uses.
        supported = (*router_credentials.HARNESSES, CURSOR_CLIENT)
        if any(client not in supported for client in clients):
            raise click.UsageError(
                "--enable-agent supports only " + ", ".join(supported) + "."
            )
    # Click has already copied any configured key into api_key. Drop it from
    # the environment before the workspace starts, whose detection probes
    # (Claude Desktop's among them) run as child processes.
    os.environ.pop(CONFIGURE_KEY_ENV, None)
    # --no-browser keeps this command's own path, which honors it; the
    # workspace's sign-in and key creation may open a browser. Scripted
    # --reuse-existing-key and --confirm-browser (MDM) runs never open it.
    if (
        codex_models is None
        and opencode_models is None
        and pi_models is None
        and antigravity_models is None
        and not no_browser
        and not reuse_existing_key
        and not confirm_browser
        and not connectors
        and not enable_agent
        and not cursor_options.given()
        and not cursor_options.variants_given()
        and (not clients or (api_key is None and setup_file is None))
        and router_ui.launch(
            ctx,
            "connect",
            clients=clients,
            api_key=api_key,
            setup_file=setup_file,
            claude_models=claude_models,
            base_url=base_url,
            ui_url=ui_url,
        )
    ):
        return
    # The rest of this module resolves the deployment from these variables.
    if base_url:
        os.environ[ROUTER_BASE_URL_ENV] = base_url
    if ui_url:
        os.environ[ROUTER_UI_URL_ENV] = ui_url
    run = functools.partial(
        _run_configure,
        ctx,
        clients=clients,
        setup_file=setup_file,
        api_key=api_key,
        no_browser=no_browser,
        claude_models=claude_models,
        codex_models=codex_models,
        opencode_models=opencode_models,
        pi_models=pi_models,
        antigravity_models=antigravity_models,
        api_key_source=ctx.get_parameter_source("api_key"),
        deployment_override=bool(base_url or ui_url),
        reuse_existing_key=reuse_existing_key,
        confirm_browser=confirm_browser,
        connectors=connectors,
        enable_agent=enable_agent,
        cursor_options=cursor_options,
    )
    results = None
    if confirm_browser:
        _run_mdm_configure(run)
    else:
        results = run()
    if enable_agent:
        ctx.invoke(router_agent_enable, helper_port=None)
        tagging = router_repo.status()
        if (
            router_schedule.background_status()["state"] != "running"
            or not tagging["healthy"]
            or tagging.get("refresh_failures")
        ):
            raise click.ClickException(
                "Router is configured, but the agent is not running or a harness could not be migrated. Check 'ramp router agent status' and rerun configure --enable-agent."
            )
        cursor_result = next(
            (result for result in results or [] if result["client"] == CURSOR_CLIENT),
            None,
        )
        if cursor_result is not None:
            click.echo(_cursor_enable_agent_summary(cursor_result))


def _cursor_enable_agent_summary(result: dict) -> str:
    """The last line of configure cursor --enable-agent: done, or what's left."""
    if result.get("settings_written"):
        return f"{_cursor_written_line(result, tagging=True)} {_CURSOR_ACCOUNT_LINE}"
    if result.get("steps_shown") is False:
        return (
            "Cursor: repository tagging is on, but Cursor isn't set up yet (see above)."
        )
    return (
        "Cursor: repository tagging is on. Finish the steps above to use Router "
        "in Cursor."
    )


_CURSOR_ACCOUNT_LINE = (
    "If you sign in to a different Cursor account, run "
    "'ramp router configure cursor' again."
)


def _cursor_written_line(result: dict, *, tagging: bool = False) -> str:
    """What to do after setup wrote Cursor's settings, in one line."""
    model = result.get("suggested_model")
    pick = f"pick {model}" if model else "pick a Router model"
    reopened = result.get("reopened")
    tag = ", with repository tagging on" if tagging else ""
    # Cursor names the local run target after the platform.
    machine = "This PC" if sys.platform == "win32" else "This Mac"
    if reopened:
        status = (
            "force quit, set up, and reopened"
            if result.get("quit_outcome") == cursor.QUIT_FORCED
            else "set up and reopened"
        )
        return f"Cursor: {status}{tag}. In a new chat on {machine}, {pick}."
    status = f"set up{tag}"
    if reopened is False:
        status += ", but it couldn't be reopened"
    return f"Cursor: {status}. Open Cursor, and in a new chat on {machine}, {pick}."


def _cursor_added_line(result: dict) -> str | None:
    """Which model names this run added to Cursor; None when it added none."""
    names = result.get("model_names_added") or []
    if not names:
        return None
    if len(names) <= 4:
        return f"Cursor: added {_human_join(names)}."
    suggested = result.get("suggested_model")
    example = suggested if suggested in names else names[0]
    return f"Cursor: added {len(names)} Router models, including {example}."


def _cursor_removed_line(result: dict) -> str | None:
    """Which model names this run took out of Cursor; None when none."""
    names = result.get("model_names_removed") or []
    if not names:
        return None
    if len(names) <= 4:
        return f"Cursor: removed {_human_join(names)}."
    aliases = len(set(names) & set(result.get("alias_names_removed") or []))
    return (
        f"Cursor: removed {_models_and_aliases(len(names) - aliases, aliases)} "
        "setup had added."
    )


def _cursor_scope_line(result: dict) -> str | None:
    """Which model list Cursor now shows, and how many models that is."""
    scope = result.get("model_scope")
    count = result.get("models_in_scope")
    if not isinstance(scope, dict) or not isinstance(count, int):
        return None
    label = "model" if count == 1 else "models"
    line = f"Cursor lists {result.get('model_scope_label')}: {count} Router {label}"
    aliases = result.get("aliases_in_scope")
    if isinstance(aliases, int) and aliases:
        line += f", plus {aliases} of your aliases"
    return line + "."


def _echo_cursor_not_set_up(result: dict) -> None:
    """Why Cursor wasn't set up, on a run that shows no paste-in steps."""
    click.echo(result["fallback_message"])
    if result.get("reopened"):
        click.echo("Cursor: reopened.")
    click.echo(_CURSOR_BY_HAND)


def _run_mdm_configure(run: Callable[[], None]) -> None:
    """Bracket an MDM run with start/finish events so every exit is visible."""
    record_mdm_event(
        "router_mdm_started",
        router_ui_url=router_ui_url(),
        base_url=router_base_url(),
    )
    outcome, detail = "failed", None
    try:
        run()
        outcome = "configured"
    except SystemExit as exc:
        if exc.code == ROUTER_SETUP_DEFERRED_EXIT_CODE:
            outcome = "deferred"
        raise
    except click.ClickException as exc:
        detail = exc.message
        raise
    except Exception as exc:
        detail = f"{type(exc).__name__}: {exc}"
        raise
    finally:
        record_mdm_event(
            "router_mdm_finished",
            outcome=outcome,
            detail=detail,
            router_ui_url=router_ui_url(),
        )


def _with_claude_desktop(
    ctx: click.Context,
    fmt: str,
    clients: tuple[str, ...],
    requested_clients: tuple[str, ...],
) -> tuple[str, ...]:
    """Offer Claude Desktop when Claude Code is named and Desktop isn't on Router.

    The menu's Claude entry already covers both apps. Naming claude-code, as
    the TUI's Connect does, set up only the CLI, so Desktop's Code tab and
    Cowork kept signing in first-party while Claude showed as connected.
    """
    if (
        "claude-code" not in requested_clients
        or COWORK_CLIENT in clients
        or not claude_cowork.is_available()
        or claude_cowork.desktop_status() == "connected"
    ):
        return clients
    # Setting up Desktop quits and reopens it, which would end a session
    # running inside it, and it needs a key this run may not be able to get.
    # Desktop marks its sessions "claude-desktop", or "claude-desktop-3p" on
    # a 3P profile such as Router's own.
    inside_desktop = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith(
        "claude-desktop"
    )
    # Changing Desktop's profile and restarting it needs the user's consent,
    # so only an interactive run asks; scripts get the command to run instead.
    if not inside_desktop and _can_prompt(ctx, fmt):
        connect = questionary.confirm(
            "Claude Desktop isn't connected to Ramp Router. Connect it too? "
            "This restarts Claude Desktop.",
            default=False,
            style=_picker_style(),
        ).ask()
        if connect:
            return (*clients, COWORK_CLIENT)
    if fmt != "json":
        reason = (
            " from a terminal outside Claude Desktop, since setup restarts it"
            if inside_desktop
            else ""
        )
        click.echo(
            "Claude Desktop isn't connected to Ramp Router, so its Code tab "
            "and Cowork still sign in first-party. To connect it, run "
            f"'ramp router configure desktop'{reason}."
        )
    return clients


def _router_skills_line(added: list[str]) -> str:
    """Say which Router skills a configure run just installed, and the way out."""
    names = sorted(set(added))
    label, pronoun = ("skill", "it") if len(names) == 1 else ("skills", "them")
    return (
        f"Router {label} installed: {_human_join(names)}. "
        f"Leave {pronoun} out with 'ramp router configure --no-skills'."
    )


def _run_configure(
    ctx: click.Context,
    *,
    clients: tuple[str, ...],
    setup_file: Path | None,
    api_key: str | None,
    no_browser: bool,
    claude_models: str | None,
    api_key_source: ParameterSource | None,
    codex_models: str | None = None,
    opencode_models: str | None = None,
    pi_models: str | None = None,
    antigravity_models: str | None = None,
    legacy_cowork_alias: bool = False,
    deployment_override: bool = False,
    reuse_existing_key: bool = False,
    confirm_browser: bool = False,
    connectors: bool = False,
    enable_agent: bool = False,
    cursor_options: _CursorOptions | None = None,
) -> list[dict] | None:
    cursor_options = cursor_options or _CursorOptions()
    # Click has already copied any configured value into api_key. Drop the
    # secret from the environment before anything here spawns a child: the
    # workspace's detection probes, the Cowork availability probe behind the
    # picker, the host preflight, and Codex itself all inherit what this
    # process still carries.
    os.environ.pop(CONFIGURE_KEY_ENV, None)
    # A command the user runs reads Router's current coding-agent settings;
    # the harnesses it configures then share that one response.
    admin_defaults.clear_cache()
    if (
        codex_models is None
        and opencode_models is None
        and pi_models is None
        and antigravity_models is None
        and not no_browser
        and not reuse_existing_key
        and not connectors
        and not enable_agent
        and not cursor_options.given()
        and not cursor_options.variants_given()
        and (
            not clients
            or api_key is None
            or ("claude-code" in clients and claude_models is None)
        )
    ) and router_ui.launch(
        ctx,
        "connect",
        clients=clients,
        api_key=api_key,
        setup_file=setup_file,
        claude_models=claude_models,
    ):
        return
    if (
        setup_file is not None
        and api_key is not None
        and api_key_source is ParameterSource.COMMANDLINE
    ):
        raise click.UsageError("--setup-file cannot be combined with --api-key.")
    if setup_file is None and api_key is not None:
        # A flag- or environment-supplied key is known now, so an empty one
        # is named as the invalid input before the picker draws, any host
        # check runs, or any network work happens.
        api_key = api_key.strip()
        if not api_key:
            raise click.BadParameter(
                "cannot be empty", param_hint="'--api-key'"
            ) from None
    for client, view in (
        ("codex", codex_models),
        ("opencode", opencode_models),
        ("pi", pi_models),
        ("antigravity", antigravity_models),
    ):
        if view is not None and clients != (client,):
            raise click.UsageError(
                f"--{client}-models requires exactly one agent: "
                f"'ramp router configure {client} --{client}-models compact|all'."
            )
    all_clients = (
        router_credentials.HARNESSES
        if enable_agent
        else tuple(
            COWORK_CLIENT if harness == DESKTOP_COMMAND_NAME else harness
            for harness in connector_harnesses.HARNESSES
        )
        if connectors
        else tuple(CLIENT_NAMES)
    )
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    requested_clients = tuple(dict.fromkeys(clients))
    if connectors and any(item not in all_clients for item in requested_clients):
        raise click.UsageError(
            "--connectors supports only "
            + ", ".join(_command_name(client) for client in all_clients)
            + "."
        )
    picked_from_menu = False
    if not requested_clients:
        include_desktop = (
            connectors and COWORK_CLIENT in all_clients and claude_cowork.is_available()
        )
        if connectors and not include_desktop:
            all_clients = tuple(item for item in all_clients if item != COWORK_CLIENT)
        if include_desktop and fmt != "json":
            click.echo("Claude Desktop is included and will restart during setup.")
        if _can_prompt(ctx, fmt):
            if connectors or enable_agent:
                installed = set(_detected_clients())
                candidates = tuple(item for item in all_clients if item in installed)
                if include_desktop:
                    candidates = tuple(
                        item for item in candidates if item != COWORK_CLIENT
                    )
                    additional = (
                        _pick_clients(
                            "Choose any additional coding agents to configure with Ramp Router",
                            candidates,
                            allow_empty=True,
                        )
                        if candidates
                        else ()
                    )
                    requested_clients = (*additional, COWORK_CLIENT)
                else:
                    requested_clients = _pick_clients(
                        "Choose the agents you want to configure with Ramp Router",
                        candidates or all_clients,
                    )
                if not requested_clients:
                    raise click.Abort()
            else:
                requested_clients = _pick_installed_clients()
            picked_from_menu = True
        else:
            # Cowork uses a desktop profile rather than agent config files,
            # but belongs in unattended setup too.
            if not connectors and claude_cowork.is_available():
                all_clients = (*all_clients, COWORK_CLIENT)
    clients = requested_clients or all_clients
    if enable_agent:
        for client in clients:
            if client == CURSOR_CLIENT:
                continue  # no local config file to validate up front
            try:
                path = (
                    connector_harnesses.config_path(client)
                    if client == "opencode"
                    else _client_config_path(client)
                )
            except RampCLIError as exc:
                raise click.ClickException(str(exc)) from None
            if client == "codex":
                _read_codex_config(path)
            elif client == "claude-code":
                claude_code.read_settings(path)
            elif path.exists():
                _read_json_text(client, path)
    if (
        claude_models is not None
        and clients != ("claude-code",)
        and not (picked_from_menu and "claude-code" in clients)
    ):
        # A picker selection that grew to cover Cowork still has exactly one
        # Claude Code for the option to describe.
        raise click.UsageError(
            "--claude-models requires exactly one agent: "
            "'ramp router configure claude-code --claude-models compact|all'."
        )
    if not connectors and not enable_agent:
        clients = _with_claude_desktop(ctx, fmt, clients, requested_clients)

    claude_path = _client_config_path("claude-code")
    existing_claude = claude_code.state_path(claude_path).is_file()
    if (
        clients == ("claude-code",)
        and existing_claude
        and setup_file is None
        and api_key is None
        and not deployment_override
        and not connectors
        and not enable_agent
        and _same_router(
            _configured_claude_code_router_url(claude_path), router_base_url()
        )
    ):
        # A repeat configure keeps the connection; supported clients also
        # refresh the saved picker lineup. A new deployment needs reconfigure.
        _stored_router_api_key("claude-code", claude_path)
        current_view = claude_code.model_view(
            claude_code.read_settings(claude_path), claude_path
        )
        if claude_models is None and _can_prompt(ctx, fmt):
            claude_models = _pick_claude_models(current_view, clients)
        view = claude_models or current_view
        _write_claude_model_view(claude_path, view)
        # The stale Fable denial hides a row from the very picker this
        # preference configures, so the repeat-configure shortcut clears it
        # like a full configure would.
        _scrub_stale_fable_verdict()
        if connector_skill.refresh():
            connector_skill.install("claude-code")
        added_skills = router_skills.sync("claude-code")
        # Like every other configure, so RAMP_NO_SESSION_SYNC=1 removes the
        # job here too.
        router_schedule.install()
        if fmt == "json":
            settings = claude_code.read_settings(claude_path)
            print_agent_json(
                {
                    "client": "claude-code",
                    "config_path": str(claude_path),
                    "provider": ROUTER_PROVIDER,
                    "default_model": settings.get("model"),
                    # This shortcut does not report a projection count.
                    "models_available": None,
                    "setup_file_deleted": False,
                    "replaced_outdated_setup": False,
                    "original_setup_command": _original_setup_command(
                        "claude-code", claude_path
                    ),
                    "model_view": view,
                    "note_lines": _claude_code_picker_note_lines(claude_path),
                },
                pagination=None,
            )
        else:
            click.echo(f"Claude Code model list: {view}")
            for line in _claude_code_picker_note_lines(claude_path):
                click.echo(line)
            if added_skills:
                click.echo(_router_skills_line(added_skills))
        return

    if reuse_existing_key and not connectors and setup_file is None and api_key is None:
        credentials = _stored_router_api_key_choices()
        if len(credentials) > 1:
            if confirm_browser:
                record_mdm_event(
                    "router_mdm_key_lookup",
                    outcome="conflict",
                    saved_keys=len(credentials),
                )
            raise click.UsageError(
                "Saved Ramp Router keys disagree. Run 'ramp router configure' "
                "interactively to choose a key, or supply --api-key."
            )
        if credentials:
            api_key = credentials[0][0]
        if confirm_browser:
            record_mdm_event(
                "router_mdm_key_lookup",
                outcome="reused" if credentials else "none_saved",
                saved_by=",".join(credentials[0][1]) if credentials else None,
            )

    if (
        ctx.obj["no_input"]
        and not connectors
        and setup_file is None
        and api_key is None
    ):
        raise click.UsageError(
            "Pass --setup-file or --api-key when using non-interactive mode, or set "
            f"{CONFIGURE_KEY_ENV} to keep the key out of shell history "
            f"and process listings. Create a key at {router_ui_url()}."
        )
    asks_model_view = "claude-code" in clients or (
        picked_from_menu and any(client in clients for client in _MODEL_VIEW_CLIENTS)
    )
    if asks_model_view and claude_models is None:
        if "claude-code" in clients:
            current_view = (
                claude_code.model_view(
                    claude_code.read_settings(claude_path), claude_path
                )
                if existing_claude
                else "compact"
            )
        elif "codex" in clients:
            current_view = _configured_codex_model_view(_codex_config_path())
        elif "antigravity" in clients:
            current_view = _configured_antigravity_model_view(antigravity.config_path())
        else:
            current_view = _configured_plugin_model_view(
                _json_config_path("opencode" if "opencode" in clients else "pi")
            )
        if not enable_agent and _can_prompt(ctx, fmt):
            claude_models = _pick_claude_models(current_view, clients)
            # The question names every listed client. Apply an answer to
            # them all, but never copy an unprompted Claude default over a
            # saved preference during unattended multi-client setup.
            if "codex" in clients and codex_models is None:
                codex_models = claude_models
            if "opencode" in clients and opencode_models is None:
                opencode_models = claude_models
            if "pi" in clients and pi_models is None:
                pi_models = claude_models
            if "antigravity" in clients and antigravity_models is None:
                antigravity_models = claude_models
        else:
            claude_models = current_view
    restore_clients = (
        ""
        if clients == all_clients
        else "".join(f" {_command_name(client)}" for client in clients)
    )
    target_phrase = (
        "Claude Desktop"
        if clients == (COWORK_CLIENT,)
        else "your coding agent"
        if len(clients) == 1
        else "your coding agents"
    )
    if fmt != "json":
        click.echo(f"Connecting Ramp Router to {target_phrase}")
    base_url = router_base_url()
    newly_created_key = False
    if setup_file is not None:
        # Parsed before the host check so a malformed file is classified as
        # the invalid input even where Cowork setup cannot run at all.
        base_url, api_key = claude_cowork.read_setup_file(setup_file)
    if COWORK_CLIENT in clients:
        # Reject a Router endpoint Cowork cannot safely call before the host
        # check runs: what the user got wrong outranks what the host lacks,
        # and both come before discovery puts the credential on the wire.
        claude_cowork.gateway_base_url(base_url)
        # Fail before a browser opens, a key is created, or discovery puts the
        # credential on the wire for a host where Cowork setup cannot succeed.
        claude_cowork.preflight()
    if "conductor" in requested_clients and not conductor.host_is_supported():
        # Named on a host that cannot run Conductor: fail before a browser
        # opens or a key is created for a setup that cannot be written.
        raise click.ClickException("Conductor is only available on macOS.")
    # Which models Cursor lists is asked before a browser opens or a key is
    # created, so cancelling it leaves nothing behind.
    cursor_scope = (
        _requested_cursor_scope(
            cursor_options,
            ask=(lambda question: question())
            if _can_prompt(ctx, fmt) and not confirm_browser
            else None,
        )
        if CURSOR_CLIENT in clients
        else None
    )
    # Cursor's settings can be written only while it is closed, so ask before
    # a browser opens or a key is created.
    cursor_quit = _offer_to_quit_cursor(ctx, fmt, clients, unattended=confirm_browser)
    # An interactive setup that can write Cursor shows no paste-in steps: it either
    # finishes or says how to run it again.
    cursor_quiet = (
        CURSOR_CLIENT in clients
        and _cursor_writes_supported()
        and _can_prompt(ctx, fmt)
        and not confirm_browser
    )
    pending_key_reused = False
    # Models already fetched with a reused key, so they aren't fetched twice.
    pending_key_models = None
    if (
        clients == (CURSOR_CLIENT,)
        and api_key is None
        and setup_file is None
        and not connectors
        and not enable_agent
        and (pending_key := router_repo.pending_cursor_key(base_url))
    ):
        # The key an earlier Cursor setup created but never got into Cursor.
        # Only a Cursor-only run takes it: other agents and --enable-agent
        # keep their own sign-in.
        try:
            pending_key_models = _fetch_models(pending_key, base_url=base_url)
        except RouterKeyRejectedError:
            # Revoked or otherwise unusable: create a new key as usual.
            router_repo.clear_pending_cursor_key()
        else:
            api_key, pending_key_reused = pending_key, True
            if fmt != "json" and not ctx.obj["quiet"]:
                click.echo(
                    "Cursor: reusing the Router key from your last unfinished setup."
                )
    connector_skill_available = (
        any(
            item in ("claude-code", "codex", "opencode", "pi", "antigravity")
            for item in clients
        )
        and connector_skill.refresh()
    )
    connector_binding = None
    if connectors:
        connector_clients = tuple(
            c
            for c in clients
            if c != "antigravity" or requested_clients or antigravity.is_installed()
        )
        api_key, newly_created_key, connector_binding = configure_connector_harnesses(
            ctx,
            connector_clients,
            base_url=base_url,
            api_key=api_key,
            no_browser=no_browser,
            reuse_existing_key=reuse_existing_key,
            can_prompt=_can_prompt(ctx, fmt),
        )
    elif enable_agent and api_key is None:
        api_key, newly_created_key = router_credentials.acquire_key(
            _statusline_origin(base_url),
            profile=ctx.obj.get("profile"),
            no_browser=no_browser,
        )
    if (
        setup_file is None
        and api_key is None
        and not reuse_existing_key
        and _can_prompt(ctx, fmt)
    ):
        api_key = _pick_stored_router_api_key()
    if setup_file is None and api_key is None:
        if clients == (CURSOR_CLIENT,) and not _clipboard_available():
            # A Cursor-only setup stores the key nowhere: no agent config
            # file will hold it, so the clipboard is the only handoff. With
            # no working helper, browser setup would mint a key with nowhere
            # to go; 'ramp router cursor --show-key' prints one instead.
            raise click.UsageError(
                "No clipboard tool was found, so a newly created key would "
                "have nowhere to go. Run 'ramp router cursor --show-key' to "
                "print a key, or pass --api-key with an existing key."
            )
        if confirm_browser:
            if fmt == "json":
                raise click.UsageError(
                    "--confirm-browser requires --human when browser setup is needed."
                )
            if not confirm_router_browser_setup(router_ui_url()):
                click.echo("Ramp Router installed; browser setup deferred.")
                # main() uses Click's non-standalone mode, which returns ctx.exit
                # codes instead of propagating them to the invoking MDM policy.
                raise SystemExit(ROUTER_SETUP_DEFERRED_EXIT_CODE)
            api_key = acquire_router_api_key(router_ui_url(), mdm=True)
        else:
            api_key = acquire_router_api_key(router_ui_url(), no_browser=no_browser)
        newly_created_key = True
    api_key = api_key.strip()
    if not api_key:
        # A user-supplied key was validated above, so what is empty here came
        # back from browser setup, a stored credential, or a setup file.
        raise click.ClickException("Ramp Router did not return an API key.")
    results = []
    failures = []
    added_skills: list[str] = []
    # A harness too old for Router fails with its own exit code, so the app can offer an update.
    failure_error = click.ClickException
    cowork_note = None
    setup_messages = io.StringIO() if connectors and fmt != "json" else None
    # A push started here is owed to every harness on this machine, not
    # only the ones this run connects.
    switchyard_push = _SwitchyardPush((*clients, *configured_router_clients()))
    # Everything from here to the summary is silent work against the network
    # and each agent's files, so it is the stretch that needs to look alive.
    spinner_shown = fmt != "json" and not ctx.obj["quiet"] and not connectors
    stop_spinner = (
        start_spinner(f"Setting up {target_phrase}")
        if spinner_shown
        else (lambda: None)
    )

    def ask_with_spinner_paused(question: Callable[[], object]) -> object:
        # A question can't share its line with the spinner, so it pauses.
        nonlocal stop_spinner
        stop_spinner()
        try:
            return question()
        finally:
            stop_spinner = (
                start_spinner(f"Setting up {target_phrase}")
                if spinner_shown
                else (lambda: None)
            )

    cursor_plan = None
    cursor_ask = (
        ask_with_spinner_paused
        if _can_prompt(ctx, fmt) and not confirm_browser
        else None
    )
    if setup_messages is not None and not ctx.obj["quiet"]:
        click.echo("\nSetting up agents...")
    try:
        models_by_client: dict[str, list[RouterModel]] = {}
        standard_clients = tuple(
            item for item in clients if item not in ("claude-code", COWORK_CLIENT)
        )
        if standard_clients:
            models = pending_key_models or _fetch_models(
                api_key,
                base_url=base_url,
                wait_for_key=setup_file is not None or newly_created_key,
            )
            models_by_client.update(dict.fromkeys(standard_clients, models))
        if CURSOR_CLIENT in clients:
            # Decided, and the flags checked against the catalog, before any
            # agent is written or any alias created.
            cursor_fallback = _router_fallback_model(CURSOR_CLIENT, api_key, base_url)
            try:
                cursor_plan = _plan_cursor_models(
                    api_key,
                    base_url,
                    models_by_client[CURSOR_CLIENT],
                    cursor_options,
                    scope=cursor_scope,
                    router_fallback=cursor_fallback,
                    ask=cursor_ask,
                    writes=_cursor_writes_supported()
                    and not cursor_quit.get("fallback"),
                )
            except (click.ClickException, click.Abort) as exc:
                # Stopped before anything was written: Cursor comes back, and
                # the key this run created is kept for the next Cursor setup
                # instead of being orphaned.
                _reopen_cursor(cursor_quit)
                if newly_created_key:
                    stop_spinner()
                    _keep_cancelled_cursor_key(
                        base_url,
                        api_key,
                        stopped=isinstance(exc, click.ClickException),
                    )
                raise
            models_by_client[CURSOR_CLIENT] = cursor_plan.models
        if COWORK_CLIENT in clients:
            # Cowork accepts the ids from its own projection, same as every
            # other client, so discovery asks for that projection by name.
            models_by_client[COWORK_CLIENT] = _fetch_models(
                api_key,
                gateway_client=claude_cowork.GATEWAY_CLIENT,
                base_url=base_url,
                wait_for_key=setup_file is not None or newly_created_key,
            )
        if "claude-code" in clients:
            # The --claude-models choice is a presentation preference for
            # Claude Code's own picker; it is honored below by what gets
            # written into the settings, not by this fetch. This list exists
            # to choose and validate a default model id, so it must see every
            # callable model: ids are identical across views, but the compact
            # view can omit callable models (the GPT tiers, which duplicate
            # Claude Code's own tier rows), and a fetch that missed
            # DEFAULT_MODEL would silently hand fresh setups whatever model
            # happens to be listed first.
            models_by_client["claude-code"] = _fetch_models(
                api_key,
                claude_code_view=True,
                model_view="all",
                base_url=base_url,
                wait_for_key=setup_file is not None or newly_created_key,
            )
        for item in clients:
            models = models_by_client[item]
            if (
                item == "hermes"
                and not requested_clients
                and hermes_agent.hermes_executable() is None
            ):
                # Hermes is configured through its own `hermes config`
                # surface, so it is the one agent a bare run cannot set up
                # before it is installed. Skipping keeps "configure
                # everything" meaning everything configurable on this
                # machine; naming hermes explicitly still reports the
                # missing binary as the failure it is.
                continue
            if (
                item == "conductor"
                and not requested_clients
                and not conductor.is_installed()
            ):
                # Conductor's setup can be written before the app exists, so
                # naming it explicitly still preconfigures — but a bare run
                # should not seed ~/.conductor on machines that never had it.
                continue
            if (
                item == "antigravity"
                and not requested_clients
                and not antigravity.is_installed()
            ):
                continue
            if item == COWORK_CLIENT:
                try:
                    profile_path, migrated_selections = claude_cowork.configure(
                        api_key,
                        base_url,
                        model_ids=tuple(model.id for model in models),
                        **(
                            {"connector_binding": connector_binding}
                            if connector_binding is not None
                            else {}
                        ),
                    )
                except (click.ClickException, RampCLIError) as exc:
                    failures.append(f"{AGENT_NAMES[item]}: {exc}")
                    continue
                preferred = next(
                    (
                        model
                        for model in models
                        if model.metadata.request_name == DEFAULT_MODEL
                    ),
                    models[0],
                )
                preferred_label = (
                    preferred.metadata.display_name
                    or preferred.metadata.request_name
                    or preferred.id
                )
                cowork_note = (
                    "Claude Desktop was restarted. "
                    f"Pick {preferred_label} in Claude Desktop and send a message to "
                    "verify the connection."
                )
                if migrated_selections:
                    count = len(migrated_selections)
                    plural = "" if count == 1 else "s"
                    cowork_note = (
                        f"Updated {count} saved model selection{plural} to the "
                        "ids Router serves today. " + cowork_note
                    )
                results.append(
                    {
                        "client": item,
                        "config_path": str(profile_path),
                        "provider": ROUTER_PROVIDER,
                        # Cowork keeps its own model selection, so configure
                        # recommends a starting model rather than claiming to
                        # have set a default.
                        "recommended_model": preferred.id,
                        "migrated_model_selections": len(migrated_selections),
                        "models_available": len(models),
                        "setup_file_deleted": setup_file is not None,
                        **({"connectors_enabled": True} if connectors else {}),
                    }
                )
                continue
            if item == CURSOR_CLIENT:
                # Write Cursor's local settings while it is quit. A running
                # Cursor would overwrite them on quit, so it gets the values
                # to paste instead.
                assert cursor_plan is not None
                # Variant deletes first: the alias limit was planned with
                # the room they free.
                _apply_cursor_variants(cursor_plan)
                claude_aliases = cursor_plan.claude_aliases(
                    _ensure_claude_aliases(
                        api_key, base_url, models, listing=cursor_plan.alias_listing
                    )
                )
                suggested = _cursor_suggested_model(
                    models, cursor_fallback, claude_aliases
                )
                written, fallback = _write_cursor_settings(
                    api_key,
                    base_url,
                    models,
                    claude_aliases,
                    announce=not ctx.obj["quiet"],
                    prompt=_can_prompt(ctx, fmt),
                    quit_state=cursor_quit,
                    plan=cursor_plan,
                )
                # The team setting makes Cursor ignore these values, so say so
                # rather than walk the user through steps that can't work.
                # Read before Cursor is reopened, while the file is still ours.
                keys_blocked = (
                    {"personal_keys_blocked": True}
                    if cursor.personal_keys_blocked()
                    else {}
                )
                reopen_result = _reopen_cursor(cursor_quit)
                reopened = (
                    {"reopened": reopen_result} if reopen_result is not None else {}
                )
                reused = {"api_key_reused": True} if pending_key_reused else {}
                if written is not None:
                    _finalize_cursor_variants(cursor_plan)
                    # Cursor sends this key now, so the agent's transcript
                    # uploads use it too, and it is no longer pending.
                    router_repo.bind_cursor(base_url, api_key, cursor.user_dir())
                    router_repo.clear_pending_cursor_key()
                    results.append(
                        {
                            "client": item,
                            "provider": ROUTER_PROVIDER,
                            "settings_written": True,
                            "suggested_model": suggested,
                            "api_key_on_clipboard": False,
                            "models_added": len(written["models_added"]),
                            "model_names_added": written.get("added_now", []),
                            "model_names_removed": written.get("removed_now", []),
                            "alias_names_removed": [
                                name
                                for name in written.get("removed_now", [])
                                if name in cursor_plan.alias_names
                            ],
                            **cursor_plan.to_json(),
                            "model_notes": cursor_plan.notes,
                            "variant_lines": _cursor_variant_lines(
                                cursor_plan, claude_aliases
                            ),
                            "config_path": str(cursor.state_db_path()),
                            "setup_file_deleted": setup_file is not None,
                            **(
                                {"quit_outcome": cursor_quit["outcome"]}
                                if "outcome" in cursor_quit
                                else {}
                            ),
                            **reopened,
                            **keys_blocked,
                            **reused,
                        }
                    )
                    continue
                fallback = fallback or {}
                cursor_plan = cursor_plan.unsaved()
                # With no steps to paste from, a key only this run holds would
                # reach nothing, so the next Cursor setup reuses it. If it
                # can't be kept, show the steps after all.
                key_only_here = (
                    (newly_created_key or pending_key_reused)
                    and clients == (CURSOR_CLIENT,)
                    and not enable_agent
                )
                steps_hidden = cursor_quiet and (
                    not key_only_here
                    or router_repo.mark_cursor_key_pending(base_url, api_key)
                )
                key_copied = False if steps_hidden else _copy_to_clipboard(api_key)
                if not steps_hidden and fallback.get("reason") == (
                    _CURSOR_FALLBACK_PLATFORM
                ):
                    # Here the steps are the setup, as with 'ramp router
                    # cursor': no later run writes Cursor's list instead.
                    _finalize_cursor_variants(cursor_plan)
                if not steps_hidden:
                    # Pasted in, this is the key Cursor will send.
                    router_repo.bind_cursor(base_url, api_key, cursor.user_dir())
                    if pending_key_reused and key_copied:
                        # Handed over; kept otherwise, for 'ramp router
                        # cursor --show-key' to print.
                        router_repo.clear_pending_cursor_key()
                results.append(
                    {
                        "client": item,
                        "provider": ROUTER_PROVIDER,
                        "settings_written": False,
                        "fallback_reason": fallback.get("reason"),
                        "fallback_message": fallback.get("message"),
                        **{
                            key: value
                            for key, value in fallback.items()
                            if key not in ("reason", "message")
                        },
                        "suggested_model": suggested,
                        "claude_aliases": claude_aliases,
                        **reopened,
                        "api_key_on_clipboard": key_copied,
                        **cursor_plan.to_json(),
                        "instructions": _cursor_setup_steps(
                            base_url,
                            suggested,
                            claude_aliases,
                            names=cursor_plan.listed_names(claude_aliases),
                            variants=cursor_plan.variant_names(claude_aliases),
                            dropped=cursor_plan.dropped_variants,
                        ),
                        "note_lines": _cursor_note_lines(
                            models, claude_aliases, base_url=base_url
                        )
                        + _cursor_variant_lines(cursor_plan, claude_aliases)
                        + cursor_plan.notes,
                        "setup_file_deleted": setup_file is not None,
                        **keys_blocked,
                        **reused,
                        **({"steps_shown": False} if steps_hidden else {}),
                    }
                )
                continue
            try:
                configure_options = {"base_url": base_url}
                if item == "claude-code":
                    configure_options["claude_model_view"] = claude_models
                elif item == "codex" and codex_models is not None:
                    configure_options["codex_model_view"] = codex_models
                elif item == "opencode" and opencode_models is not None:
                    configure_options["plugin_model_view"] = opencode_models
                elif item == "pi" and pi_models is not None:
                    configure_options["plugin_model_view"] = pi_models
                elif item == "antigravity" and antigravity_models is not None:
                    configure_options["antigravity_model_view"] = antigravity_models
                # The same origin this setup is being written to send its
                # session-usage calls to.
                pushed = switchyard_push.plan(
                    item,
                    api_key,
                    base_url,
                    origin=_statusline_origin(base_url),
                    models=models,
                )
                if pushed is not None:
                    configure_options["selected_model"] = pushed
                    if item == "codex":
                        configure_options["explicit_model"] = True
                # Keep optional setup diagnostics inside the final Notice.
                # Exceptions still reach the command's normal error handling.
                with (
                    redirect_stderr(setup_messages)
                    if setup_messages is not None
                    else nullcontext()
                ):
                    path, default_model, repaired = _configure_client(
                        item,
                        api_key,
                        models,
                        **configure_options,
                    )
            except click.ClickException as exc:
                switchyard_push.settle(written=False)
                failures.append(f"{AGENT_NAMES[item]}: {exc.message}")
                if isinstance(exc, HarnessOutdatedError):
                    failure_error = HarnessOutdatedError
                continue
            switchyard_push.settle(written=True)
            if connector_skill_available and item in (
                "claude-code",
                "codex",
                "opencode",
                "pi",
                "antigravity",
            ):
                connector_skill.install(item)
            added_skills.extend(router_skills.sync(item))
            switchyard_model = (
                pushed if pushed is not None and default_model == pushed else None
            )
            result = {
                "client": item,
                "config_path": str(path),
                "provider": ROUTER_PROVIDER,
                "default_model": default_model,
                "models_available": len(models),
                "setup_file_deleted": setup_file is not None,
                "replaced_outdated_setup": repaired,
                "original_setup_command": _original_setup_command(item, path),
                "switchyard_model": switchyard_model,
            }
            if connectors:
                result["connectors_enabled"] = True
            if item == "codex":
                catalog = _read_codex_catalog(
                    str((path.parent / CODEX_ROUTER_CATALOG).resolve())
                )
                result["model_view"] = _configured_codex_model_view(path)
                if catalog is not None:
                    result["models_visible"] = sum(
                        model.get("visibility", "list") == "list"
                        for model in catalog["models"]
                    )
            if item == "opencode" and (notes := _opencode_user_model_note(path)):
                result["note_lines"] = notes
            if item == "claude-code":
                result["note_lines"] = _claude_code_picker_note_lines(path)
            if item == "antigravity":
                ag_view = _configured_antigravity_model_view(path)
                result["model_view"] = ag_view
                ag_cfg = antigravity.read_config(path)
                ag_list = (
                    ag_cfg.get("models", {}).get("list")
                    if isinstance(ag_cfg.get("models"), dict)
                    else None
                )
                if isinstance(ag_list, list):
                    result["models_visible"] = len(ag_list)
                result["note_lines"] = _antigravity_note_lines(
                    ag_view,
                    configured_count=len(ag_list) if isinstance(ag_list, list) else 0,
                )
            results.append(result)
        if confirm_browser:
            record_mdm_event(
                "router_mdm_clients_configured",
                key_source="browser" if newly_created_key else "reused",
                configured=",".join(result["client"] for result in results) or None,
                failed="; ".join(failures) or None,
            )
        # A Cursor-only run writes the key to no agent config, so when the
        # clipboard also failed to take it, the setup file is the only copy
        # of the credential left; deleting it would strand the user with a
        # key nothing can hand over.
        setup_file_holds_the_only_key = (
            bool(results)
            and all(result["client"] == CURSOR_CLIENT for result in results)
            and not any(
                result["api_key_on_clipboard"] or result.get("settings_written")
                for result in results
            )
        )
        if setup_file is not None and not failures and setup_file_holds_the_only_key:
            for result in results:
                result["setup_file_deleted"] = False
        if (
            setup_file is not None
            and not failures
            and not setup_file_holds_the_only_key
        ):
            try:
                setup_file.unlink()
            except OSError as exc:
                configured_names = _human_join(
                    [AGENT_NAMES[result["client"]] for result in results]
                )
                raise click.ClickException(
                    f"Ramp Router was configured for {configured_names}, but "
                    f"the setup file {setup_file} could not be deleted: {exc}"
                ) from None
    finally:
        switchyard_push.finish()
        # Stopped on the way out too, so a failed key does not leave the
        # terminal spinning with the cursor hidden.
        stop_spinner()

    # MDM owns its restart, gated on the connection fingerprint. Keep this at
    # the command boundary so background catalog refreshes never close apps.
    if not failures and not confirm_browser and not enable_agent:
        for result in results:
            if result["client"] == "codex":
                result["restarted_apps"] = codex_desktop.restart_running()
            elif result["client"] == "antigravity":
                if antigravity.restart_running(action="configured"):
                    result["restarted_apps"] = ["Antigravity"]
                    if result.get("note_lines"):
                        result["note_lines"] = [
                            line
                            for line in result["note_lines"]
                            if not line.startswith("Restart Antigravity")
                        ]

    connector_undo = (
        "\nTo disable connector tools, run:\n"
        + "\n".join(
            f"  ramp router connectors disable --harness {_command_name(client)}"
            for client in clients
        )
        if connectors
        else ""
    )
    notice = _profile_notice(results, restore_clients) if fmt != "json" else []
    if setup_messages is not None:
        diagnostics = setup_messages.getvalue()
        if not failures:
            if not notice:
                notice = [
                    "Ramp Router and connectors are configured for "
                    + _human_join([AGENT_NAMES[result["client"]] for result in results])
                    + ".",
                    "",
                    "To restore your previous settings:",
                    f"  ramp router unconfigure{restore_clients}",
                ]
            for result in results:
                if result.get("note_lines"):
                    notice.extend(["", *result["note_lines"]])
                if result["client"] == CODEX_CLIENT_NAME:
                    trust_lines = _codex_hook_trust_note_lines(_codex_config_path())
                    if trust_lines:
                        notice.extend(["", *trust_lines])
            notice.extend(connector_undo.splitlines())
            if cowork_note:
                notice.extend(["", cowork_note])
            if diagnostics:
                notice.extend(["", *diagnostics.rstrip().splitlines()])
            if not ctx.obj["quiet"]:
                click.echo("Configured agents.")
            click.echo()
            show_notice("NOTICE", notice)
            suppress_next_update_notice()
            _exit_if_cursor_variants_undelivered(ctx, cursor_plan, fmt)
            return results
        if diagnostics:
            click.echo(diagnostics, err=True, nl=False)
    if failures and fmt == "json":
        raise failure_error(
            "Could not configure " + "; ".join(failures) + connector_undo
        )
    if fmt == "json":
        payload = (
            results[0]
            if len(requested_clients) == 1 and results
            else {"clients": results}
        )
        if legacy_cowork_alias and results:
            # The deprecated alias is kept precisely for existing scripts, so
            # it keeps answering with the client name those scripts parse.
            payload = {**payload, "client": claude_cowork.GATEWAY_CLIENT}
        print_agent_json(payload, pagination=None)
    elif not failures:
        connected = [result for result in results if result["client"] != CURSOR_CLIENT]
        if connected:
            connected_names = _human_join(
                [AGENT_NAMES[result["client"]] for result in connected]
            )
            click.echo(f"Connected to: {connected_names}")
        added_models = False
        for result in results:
            if result["client"] == CURSOR_CLIENT:
                # Cursor names what it added below, or wasn't set up.
                continue
            model_count = result.get("models_visible", result["models_available"])
            model_label = "model" if model_count == 1 else "models"
            # Cowork discovers choices without adding picker rows.
            discovered = result["client"] == COWORK_CLIENT
            action = "discovered" if discovered else "added"
            added_models = added_models or not discovered
            prefix = f"{AGENT_NAMES[result['client']]}: " if len(results) > 1 else ""
            message = f"{prefix}{model_count} {model_label} {action}."
            if len(results) == 1 and not discovered:
                message += (
                    " Pick a model in Antigravity."
                    if result.get("restarted_apps")
                    and result["client"] == "antigravity"
                    else " Restart any running Codex CLI sessions, then pick a model."
                    if result.get("restarted_apps")
                    else " Restart any running agents, then pick a model."
                )
            click.echo(message)
        if len(results) > 1 and added_models:
            click.echo("Restart any running agents, then pick a model.")
        if added_skills:
            click.echo(_router_skills_line(added_skills))
        for result in results:
            if result.get("restarted_apps"):
                click.echo("Reopened: " + _human_join(result["restarted_apps"]) + ".")
            if result.get("model_view"):
                client_label = CLIENT_NAMES.get(result["client"], result["client"])
                click.echo(
                    f"{client_label} model picker: {result['model_view']} "
                    "(saved for future refreshes)."
                )
            if result.get("switchyard_model"):
                click.echo(
                    _switchyard_push_notice(
                        result["client"], result["switchyard_model"]
                    )
                )
        if cowork_note:
            click.echo(cowork_note)
        cursor_result = next(
            (result for result in results if result["client"] == CURSOR_CLIENT), None
        )
        if cursor_result and cursor_result.get("settings_written"):
            if added := _cursor_added_line(cursor_result):
                click.echo(added)
            if removed := _cursor_removed_line(cursor_result):
                click.echo(removed)
            if scope := _cursor_scope_line(cursor_result):
                click.echo(scope)
            for line in cursor_result.get("variant_lines") or []:
                click.echo(line)
            for note in cursor_result.get("model_notes") or []:
                click.echo(f"Cursor: {note}")
            if not enable_agent:
                # --enable-agent ends with one line that says this itself.
                click.echo(_cursor_written_line(cursor_result))
                click.echo(_CURSOR_ACCOUNT_LINE)
        elif cursor_result and cursor_result.get("steps_shown") is False:
            click.echo()
            _echo_cursor_not_set_up(cursor_result)
        elif cursor_result:
            click.echo()
            if cursor_result.get("fallback_message"):
                click.echo(cursor_result["fallback_message"])
            if cursor_result["api_key_on_clipboard"]:
                click.echo("Cursor: your Router API key is on the clipboard.")
            elif newly_created_key and all(
                result["client"] == CURSOR_CLIENT for result in results
            ):
                # No agent config file took the key either, so this browser
                # key exists nowhere the user can reach; ask before printing.
                _offer_undelivered_browser_key(api_key)
            elif setup_file is not None and setup_file_holds_the_only_key:
                click.echo(
                    "Cursor: no clipboard tool could take the key, so the "
                    f"setup file {setup_file} was kept. Run configure again "
                    "once a clipboard tool is available, or run "
                    "'ramp router cursor --show-key' to print a key."
                )
            else:
                click.echo(
                    "Cursor: no clipboard tool was found; run "
                    "'ramp router cursor --show-key' to print the key."
                )
            _echo_cursor_guidance(cursor_result["instructions"])
            show_notice("NOTE", cursor_result["note_lines"])
        if cursor_result and cursor_result.get("personal_keys_blocked"):
            show_notice("NOTICE", _CURSOR_KEYS_BLOCKED_LINES)
        if cursor_result and not enable_agent and (hint := _cursor_tagging_hint()):
            click.echo(hint)
        for result in results:
            if result["client"] != CURSOR_CLIENT and result.get("note_lines"):
                show_notice("NOTE", result["note_lines"])
        if notice:
            show_notice("NOTICE", notice)
        if any(result["client"] == CODEX_CLIENT_NAME for result in results):
            trust_lines = _codex_hook_trust_note_lines(_codex_config_path())
            if trust_lines:
                show_notice("NOTE", trust_lines)

    if failures:
        cursor_result = next(
            (result for result in results if result["client"] == CURSOR_CLIENT), None
        )
        if cursor_result is not None and fmt != "json":
            # The summary above is skipped when another agent failed, so
            # Cursor's own outcome is said here.
            if cursor_result.get("settings_written"):
                click.echo(_cursor_written_line(cursor_result))
            elif cursor_result.get("steps_shown") is False:
                _echo_cursor_not_set_up(cursor_result)
            elif cursor_result.get("fallback_message"):
                click.echo(cursor_result["fallback_message"])
        if cursor_result is not None and cursor_result["api_key_on_clipboard"]:
            # The key was copied before the failing client ran; a failed run
            # must not leave a credential on the clipboard unannounced.
            click.echo(
                "Cursor: your Router API key is already on the clipboard; run "
                "'ramp router cursor' to finish Cursor setup."
            )
        # Configuration is written before the agent-specific steps, so a
        # partial failure is recoverable; the user has no reason to guess that.
        raise failure_error(
            "Could not configure "
            # A failure that is a sentence already ends in a period.
            + "; ".join(failures).rstrip(".")
            + f". Run 'ramp router unconfigure{restore_clients}' to restore your "
            f"previous settings.{connector_undo}"
        )
    nothing_changed = bool(results) and all(
        result.get("steps_shown") is False for result in results
    )
    if nothing_changed:
        # A Cursor-only run that set nothing up has said why; it ends the way
        # the checks before sign-in do. Nothing is bound for Cursor either, so
        # --enable-agent has nothing to tag yet.
        raise SystemExit(CURSOR_NOT_SET_UP_EXIT_CODE)
    router_schedule.install()
    if fmt != "json" and not enable_agent:
        _warn_if_agent_off()
    if fmt != "json" and not notice and not nothing_changed:
        # The notice carries this line itself, alongside the profiles it is
        # restoring, so repeating it here would only be noise.
        click.echo(
            f"Run 'ramp router unconfigure{restore_clients}' to restore the previous "
            "settings."
        )
    if fmt != "json":
        summary = _fetch_configure_summary(api_key, base_url=base_url)
        if summary is not None:
            strategy_notice = _strategy_savings_notice(
                switchyard_routing_enabled=summary.switchyard_routing_enabled,
                cost_efficient_routing_enabled=summary.cost_efficient_routing_enabled,
            )
            remaining_credits = summary.remaining_credits
            if strategy_notice is not None or remaining_credits is not None:
                click.echo()
            if strategy_notice is not None:
                click.secho(strategy_notice, fg=_RAMP_YELLOW)
            if remaining_credits is not None:
                click.secho(
                    "Router credits remaining: "
                    f"{_format_credits_usd(remaining_credits)}",
                    fg=_RAMP_YELLOW,
                )
    _exit_if_cursor_variants_undelivered(ctx, cursor_plan, fmt)
    return results


def _refresh_cowork_model_selections(
    *,
    models_only: bool = False,
    restart_desktop: bool = False,
    skip: frozenset[tuple[str, str]] = frozenset(),
) -> dict | None:
    """Migrate Cowork's persisted model selections during a refresh.

    Cowork also moves a CLI-owned profile from the legacy production host
    while Desktop is closed, except in a ``models_only`` (background) refresh,
    which leaves the profile's endpoint alone. It must not quit an active
    Cowork session merely because a session-start hook ran. A selection that
    predates a Router model rename keeps an id Claude no longer recognizes,
    which it sizes at its 200k unknown-model fallback instead of the model's
    real window. Refresh heals those whenever Claude Desktop is closed;
    configure covers the deterministic case because it stops the app first.

    Strictly best-effort: this leg reports what it did (or why it could
    not run) but never joins the refresh failures. A stale Cowork receipt,
    a rotated credential, or an unreachable Router must not fail refreshes
    for otherwise healthy clients, and a running Claude Desktop skips the
    pass before any authenticated network request is made.
    """
    if not claude_cowork.state_path().exists():
        return None
    # Pick up sessions a mode switch hid.
    with contextlib.suppress(click.ClickException):
        claude_cowork.sync_code_sessions()
    # Background refreshes also keep the route in step (the agent setting, or
    # SSH sessions that cannot reach it), but only while Desktop is closed, so
    # they never quit it. A temporary fallback is undone the same way.
    # A route left unchanged still has a usable credential, so model sync runs.
    route: dict[str, str] = {}
    if not models_only or not claude_cowork.claude_is_running():
        try:
            claude_cowork.refresh_agent_routing(
                restart=restart_desktop and not models_only
            )
        except click.ClickException as exc:
            route = {"route_error": exc.message}
    if claude_cowork.claude_is_running():
        return {
            **route,
            "client": COWORK_CLIENT,
            "migrated_model_selections": 0,
            "skipped_while_running": True,
        }
    try:
        api_key, gateway_origin = claude_cowork.configured_router_connection()
        base_url = f"{gateway_origin}/v1"
        if (base_url.rstrip("/"), api_key) in skip:
            return None
        migrated_gateway = False
        if (
            not models_only
            and base_url == LEGACY_ROUTER_BASE_URL
            and not any(os.environ.get(name, "").strip() for name in BASE_URL_ENVS)
        ):
            migrated_gateway = claude_cowork.migrate_gateway_base_url(
                _router_host(LEGACY_ROUTER_BASE_URL),
                _router_host(DEFAULT_ROUTER_BASE_URL),
            )
            if migrated_gateway:
                base_url = DEFAULT_ROUTER_BASE_URL
            elif claude_cowork.claude_is_running():
                return {
                    **route,
                    "client": COWORK_CLIENT,
                    "migrated_model_selections": 0,
                    "skipped_while_running": True,
                }
            else:
                # Another configure could have changed the profile while
                # refresh waited for the lock; never fetch against a stale
                # endpoint paired with this credential. Read both together.
                api_key, gateway_origin = claude_cowork.configured_router_connection()
                base_url = f"{gateway_origin}/v1"
            # On success keep the legacy credential read before migration:
            # both production hosts accept it, even if another configure
            # switches this profile to a custom deployment in the meantime.
        # Cowork accepts the ids from its own projection, same as configure.
        models = _fetch_models(
            api_key,
            gateway_client=claude_cowork.GATEWAY_CLIENT,
            base_url=base_url,
        )
        outcome = claude_cowork.migrate_model_selections(
            tuple(model.id for model in models)
        )
    except click.ClickException as exc:
        return {
            **route,
            "client": COWORK_CLIENT,
            "migrated_model_selections": 0,
            "skipped_while_running": False,
            "error": exc.message,
        }
    return {
        **route,
        "client": COWORK_CLIENT,
        "migrated_model_selections": len(outcome.migrated),
        "skipped_while_running": outcome.skipped_while_running,
        **({"migrated_gateway": True} if migrated_gateway else {}),
        **(
            {"applied_default_model": outcome.applied_default_model}
            if outcome.applied_default_model
            else {}
        ),
    }


def _cowork_failure(result: dict) -> str | None:
    """Desktop's route and model errors, for callers that report failures."""
    return (
        " ".join(result[key] for key in ("route_error", "error") if result.get(key))
        or None
    )


def _cowork_refresh_message(result: dict) -> str:
    route_error = result.get("route_error")
    message = _cowork_models_message(result)
    return f"{route_error} {message}" if route_error else message


def _cowork_models_message(result: dict) -> str:
    error = result.get("error")
    if error is not None:
        return f"Claude Desktop's saved model selections were not checked: {error}"
    if result["skipped_while_running"]:
        return (
            "Claude Desktop's saved model selections were not checked because "
            "Claude Desktop is running. Quit Claude Desktop, run 'ramp router "
            "refresh', then reopen it; available models are discovered at launch."
        )
    migrated_gateway = result.get("migrated_gateway") is True
    count = result["migrated_model_selections"]
    if count:
        plural = "" if count == 1 else "s"
        message = (
            f"Updated {count} saved Claude Desktop model selection{plural} to "
            "the ids Router serves today."
        )
    else:
        message = "Claude Desktop's saved model selections are current."
    applied = result.get("applied_default_model")
    if applied:
        message = (
            f"Switched Claude Desktop to {applied}, as chosen for Claude Code. "
            + message
        )
    if migrated_gateway:
        return "Moved Claude Desktop's Router profile to api.router.com. " + message
    return message


@router_group.group(
    "agent",
    help="Manage background refresh and local repository tagging (off by default).",
)
def router_agent() -> None:
    pass


def _cursor_tagging_status() -> dict | None:
    """Cursor's repository-tagging state; interactive status only.

    Reads Cursor's settings database read-only and the agent's local files,
    never the Keychain, so it is cheap enough for every status call.
    """
    # The Cursor the agent scans: the folder the binding names, if any.
    user = router_repo.cursor_bound_user_dir()
    read, override = cursor.read_override_base_url(user)
    info = router_repo.cursor_tagging(
        override, _is_router_url(override), override_known=read
    )
    if info is not None and cursor.personal_keys_blocked(user):
        info["personal_keys_blocked"] = True
    return info


_CURSOR_BROKEN_REASONS = {
    "binding_unreadable": "the agent's record of Cursor's Router key can't be read",
    "credential_missing": "the Router key it uploads with is missing",
}
_CURSOR_UPLOAD_OUTCOMES = {
    "ok": "accepted",
    "rejected": "not accepted",
    "unreachable": "Router was unreachable",
}


def _cursor_tagging_lines(info: dict, tagging_enabled: bool) -> list[str]:
    lines = _cursor_state_lines(info, tagging_enabled)
    if info.get("personal_keys_blocked"):
        # Cursor sends nothing to Router then, so no chat gets a repository.
        lines.append(" ".join(_CURSOR_KEYS_BLOCKED_LINES))
    return lines


def _cursor_state_lines(info: dict, tagging_enabled: bool) -> list[str]:
    state = info["state"]
    fix = "Run 'ramp router configure cursor' to fix it."
    if state == router_repo.CURSOR_NEEDS_SETUP:
        return [
            "Cursor repository tagging: not set up. Run 'ramp router configure "
            "cursor' to tag Cursor chats by repository."
        ]
    if state == router_repo.CURSOR_UNUSED:
        # Right after a paste-in setup Cursor is not on Router yet either, so
        # finishing that setup is offered before removing it.
        advice = (
            "If you just ran setup, finish entering the values in Cursor's "
            "settings; otherwise run 'ramp router unconfigure cursor' to "
            "remove its setup."
        )
        if not tagging_enabled:
            # The agent uploads nothing while tagging is off.
            return [
                f"Cursor repository tagging: inactive; Cursor isn't using Router. {advice}"
            ]
        return [
            "Cursor repository tagging: still uploading, but Cursor isn't using "
            f"Router. {advice}"
        ]
    if state == router_repo.CURSOR_STALE:
        return [
            f"Cursor repository tagging: out of date (set up for {info['upstream']}, "
            f"but Cursor now uses {info['cursor_upstream']}). {fix}"
        ]
    if state == router_repo.CURSOR_BROKEN:
        if info["reason"] == "host_not_allowed":
            return [
                f"Cursor repository tagging: broken ({info['upstream']} is not a "
                "Router host the agent sends to). With Router configured for that "
                "deployment, run 'ramp router agent enable'."
            ]
        return [
            f"Cursor repository tagging: broken "
            f"({_CURSOR_BROKEN_REASONS[info['reason']]}). {fix}"
        ]
    if not tagging_enabled:
        return [
            "Cursor repository tagging: set up; uploads start once repository "
            "tagging is enabled ('ramp router agent enable')."
        ]
    lines = ["Cursor repository tagging: set up."]
    upload = info.get("last_upload")
    if upload:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(upload["at"]))
        outcome = _CURSOR_UPLOAD_OUTCOMES.get(upload["outcome"], upload["outcome"])
        if upload.get("http_status"):
            outcome += f", HTTP {upload['http_status']}"
        lines.append(f"Last Cursor upload: {when} ({outcome}).")
    return lines


def _router_setup_remains() -> bool:
    """Whether any setup this CLI made remains, Cursor's binding included."""
    return (
        bool(_clients_with_a_receipt())
        or claude_cowork.state_path().exists()
        or _cursor_set_up()
    )


def _print_background_status(ctx: click.Context) -> None:
    status = router_schedule.background_status()
    tagging = router_repo.status()
    tagging["cursor"] = _cursor_tagging_status()
    status["repository_tagging"] = tagging
    if resolve_format(ctx.obj["format"], ctx.obj["config_format"]) == "json":
        print_agent_json(status, pagination=None)
        return
    click.echo(f"Background sync: {'enabled' if status['enabled'] else 'disabled'}.")
    click.echo(f"Service: {status['service']} ({status['state']}).")
    for failure in tagging.get("refresh_failures", []):
        click.echo(
            f"Client refresh failed ({failure['client']}): {failure['error']}. "
            "Repair the client, then run 'ramp router agent enable' again."
        )
    # Removing the last setup removes the agent but keeps both preferences:
    # nothing is stranded, and enabling again would need a setup first.
    awaiting_setup = (
        status["state"] == router_schedule.AGENT_NOT_INSTALLED
        and not _router_setup_remains()
    )
    if tagging["enabled"] and tagging["healthy"]:
        click.echo(f"Repository tagging: enabled (running on port {tagging['port']}).")
    elif tagging["enabled"] and awaiting_setup:
        click.echo(
            "Repository tagging: enabled; the agent starts again with the next "
            "Router setup."
        )
    elif tagging["enabled"]:
        click.echo(
            f"Repository tagging: enabled, but nothing answers on port {tagging['port']}. "
            "Coding agents set up through it may not reach Router. To repair it, stop "
            "any other program using the port, then run 'ramp router agent disable' "
            "and 'ramp router agent enable'."
        )
    elif not tagging["service_supported"]:
        click.echo(
            "Repository tagging: unavailable (requires the native Router agent)."
        )
    else:
        click.echo("Repository tagging: disabled.")
    if tagging["cursor"] is not None and tagging["service_supported"]:
        for line in _cursor_tagging_lines(tagging["cursor"], tagging["enabled"]):
            click.echo(line)
    if not tagging["enabled"] and tagging["clients"]:
        click.echo(
            "Some clients still use the local listener, so it remains in passthrough mode. "
            "Run 'ramp router refresh' and then 'ramp router agent disable' again."
        )
    if status["environment_opt_out"]:
        click.echo(f"{SYNC_OPT_OUT_ENV} is set; background sync is blocked.")
    if status["state"] == router_schedule.AGENT_DISABLED:
        click.echo(f"To allow the service, {router_schedule.LOGIN_ITEMS_HINT}.")
    elif (
        status["enabled"]
        and status["state"] not in ("running", "scheduled")
        and not awaiting_setup
    ):
        click.echo(
            "The preference is saved, but the service is not running. "
            "Run 'ramp router agent enable' again from a logged-in desktop session."
        )


RESTART_DESKTOP = "restart_claude_desktop"


def _allow_desktop_restart(ctx: click.Context) -> None:
    """Only a person at a terminal may have an open Claude Desktop restarted.

    MDM and the Router app run these commands unattended; they leave Desktop
    open and get the quit/refresh/reopen instruction instead.
    """
    ctx.meta[RESTART_DESKTOP] = _can_draw_picker(ctx)


@router_agent.command(
    "enable", help="Enable background refresh and repository tagging at each login."
)
@click.option(
    "--port",
    "helper_port",
    type=click.IntRange(1024, 65535),
    default=None,
    help=f"Local repository-tagging port (default {router_repo.DEFAULT_PORT}).",
)
@click.pass_context
def router_agent_enable(ctx: click.Context, helper_port: int | None) -> None:
    _allow_desktop_restart(ctx)
    if sys.platform not in ("darwin", "win32") and not sys.platform.startswith("linux"):
        raise click.UsageError("Background sync requires macOS, Linux, or Windows.")
    if os.environ.get(SYNC_OPT_OUT_ENV):
        raise click.UsageError(
            f"Unset {SYNC_OPT_OUT_ENV} before enabling background sync."
        )
    if sys.platform == "win32" and not router_repo.service_supported():
        # Windows has no timer fallback: background sync is the agent.
        raise click.ClickException(
            "Background sync on Windows needs the Ramp Router agent "
            "(ramp-router-agent.exe), which ships with the Windows installer."
        )
    # Cursor has no receipt a refresh could read, but its binding is a setup
    # the agent serves: it uploads Cursor's repository tags.
    cursor_only = not _scheduled_sync_connections()
    if cursor_only and not router_repo.cursor_bound():
        raise click.UsageError("Configure Router first with 'ramp router configure'.")
    tagging_supported = router_repo.service_supported()
    if helper_port is not None and not tagging_supported:
        raise click.UsageError("--port requires the native Router agent.")
    if cursor_only and not tagging_supported:
        # Only the agent uploads Cursor's tags; a plain timer would sync nothing.
        raise click.ClickException(
            "Cursor repository tagging needs the Ramp Router agent, which ships "
            "with the ramp installers on macOS, and on Linux with systemd."
        )
    if tagging_supported:
        # Establish a healthy listener before clients can depend on it. A failed
        # start preserves the old settings and does not opt into background sync.
        router_repo.enable(ctx, helper_port)
    router_schedule.enable_background()
    _print_background_status(ctx)
    if (
        tagging_supported
        and not cursor_only
        and resolve_format(ctx.obj["format"], ctx.obj["config_format"]) != "json"
    ):
        click.echo("Restart open coding-agent sessions to pick up the local endpoint.")


@router_agent.command(
    "disable", help="Disable refresh and tagging; restore direct Router endpoints."
)
@click.pass_context
def router_agent_disable(ctx: click.Context) -> None:
    _allow_desktop_restart(ctx)
    # Stop sync first, retaining the listener until endpoint migration finishes.
    router_schedule.disable_background()
    tagging = router_repo.enabled() or router_repo.listener_port() is not None
    refreshed: list[dict] = []
    if tagging or clients_using_repo_helper():
        refreshed = router_repo.disable(ctx)["refreshed"]
        for result in refreshed:
            if result.get("client") == COWORK_CLIENT and (
                failure := _cowork_failure(result)
            ):
                click.echo(f"Claude Desktop: {failure}", err=True)
    _print_background_status(ctx)
    if (
        tagging
        # Cursor-only: no local agent's endpoint changed, so nothing to restart.
        and (refreshed or not router_repo.cursor_bound())
        and resolve_format(ctx.obj["format"], ctx.obj["config_format"]) != "json"
    ):
        click.echo("Restart open coding-agent sessions to pick up the direct endpoint.")


@router_agent.command(
    "status", help="Show refresh, repository tagging, and actual service state."
)
@click.pass_context
def router_agent_status(ctx: click.Context) -> None:
    _print_background_status(ctx)


@router_group.command(
    "refresh",
    help="Reapply current Router setup to agents already configured with it",
)
@click.pass_context
def router_refresh(ctx: click.Context) -> list[dict]:
    return _refresh_clients(ctx)


def _set_claude_code_statusline(path: Path, *, enabled: bool) -> bool:
    """Apply the widget setting to Claude Code; report whether settings changed."""
    command = None
    if enabled:
        base_url = _refresh_router_base_url("claude-code", path)
        with _pinned_usage_origin(
            _stored_usage_origin("claude-code", path), keep_override=True
        ):
            command = _install_claude_code_statusline(path, base_url)
        if command is None:
            return False
    with claude_code.settings_lock(path):
        settings = claude_code.read_settings(path)
        if command is None:
            state = None
            updated = claude_code.without_router_statusline(settings, path)
        else:
            state = claude_code.read_state(path)
            updated, state = claude_code.plan_statusline_restore(
                settings, state, path, command
            )
        if updated == settings:
            return False
        try:
            if state is not None:
                _write_private_file(
                    claude_code.state_path(path), json.dumps(state, indent=2) + "\n"
                )
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
        except OSError as exc:
            raise click.ClickException(
                f"Could not update Claude Code settings {path}: {exc}"
            ) from None
    return True


def _set_codex_cost_hook(path: Path, *, enabled: bool) -> bool:
    """Apply the widget setting to Codex; report whether its config changed."""
    command = None
    if enabled:
        base_url = _refresh_router_base_url(CODEX_CLIENT_NAME, path)
        with _pinned_usage_origin(
            _stored_usage_origin(CODEX_CLIENT_NAME, path), keep_override=True
        ):
            command = _install_codex_cost_hook(path, base_url)
        if command is None:
            return False
    state_path = path.parent / "ramp-router-state.json"
    with codex_config_lock(path):
        existing, _data = _read_codex_config(path)
        receipt = _read_state_file(state_path)
        if command is None:
            updated = _without_managed_cost_hook(existing, receipt)
        elif not receipt:
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        else:
            updated = _register_codex_cost_hook(path, existing, command)
        if updated == existing:
            return False
        try:
            if command is not None:
                receipt[CODEX_COST_HOOK_MANAGED_KEY] = True
                _write_private_file(state_path, json.dumps(receipt, indent=2) + "\n")
            _write_private_file(path, updated)
        except OSError as exc:
            raise click.ClickException(
                f"Could not update Codex config {path}: {exc}"
            ) from None
    return True


@router_group.command(
    "run-cost-script",
    hidden=True,
    add_help_option=False,
    context_settings={"ignore_unknown_options": True},
)
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
def router_run_cost_script(args: tuple[str, ...]) -> None:
    """Run a downloaded Router cost script with this CLI's own Python.

    Normally answered before the CLI loads; see cost_script.
    """
    sys.exit(cost_script.run(list(args)))


@router_group.command(
    "harness-widget",
    short_help="Show or hide the usage widget.",
    help=(
        "Show or hide Router's cost and savings widget and update notices in "
        "every harness."
    ),
)
@click.argument("action", type=click.Choice(["enable", "disable"]))
@click.pass_context
def router_harness_widget(ctx: click.Context, action: str) -> None:
    enabled = action == "enable"
    router_settings.set_harness_widget_enabled(enabled)
    appliers = {
        "claude-code": _set_claude_code_statusline,
        CODEX_CLIENT_NAME: _set_codex_cost_hook,
    }
    changed = []
    failures = []
    for client in configured_router_clients():
        if client not in appliers:
            continue
        try:
            if appliers[client](_client_config_path(client), enabled=enabled):
                changed.append(client)
        except click.ClickException as exc:
            failures.append(f"{client}: {exc.message}")
    if failures:
        raise click.ClickException(
            f"Saved the setting, but could not update {'; '.join(failures)}"
        )
    if resolve_format(ctx.obj["format"], ctx.obj["config_format"]) == "json":
        print_agent_json(
            {"harness_widget_enabled": enabled, "updated_clients": changed},
            pagination=None,
        )
        return
    click.echo(
        f"Router harness widget {action}d. Pi and OpenCode follow on their next "
        "turn; Claude Code and Codex follow in new sessions."
    )


def _format_refresh_failures(failures: list[tuple[str, str]]) -> str:
    """Group agents that failed for the same reason so one error isn't repeated."""
    grouped: dict[str, list[str]] = {}
    for client_name, message in failures:
        grouped.setdefault(message, []).append(client_name)
    parts = [f"{', '.join(names)}: {message}" for message, names in grouped.items()]
    return "Could not refresh " + "; ".join(parts)


def _raise_refresh_failures(
    failures: list[tuple[str, str]], *, all_key_rejected: bool
) -> NoReturn:
    message = _format_refresh_failures(failures)
    if all_key_rejected:
        raise RouterKeyRejectedError(message)
    raise click.ClickException(message)


def _refresh_clients(
    ctx: click.Context,
    *,
    models_only: bool = False,
    skip: frozenset[tuple[str, str]] = frozenset(),
    preserve_sync_opt_out: bool = False,
    failures_out: list[dict] | None = None,
) -> list[dict]:
    """Refresh every configured setup; return one result per refreshed setup.

    ``models_only`` is the background mode (the scheduled job and the session
    hook): it updates model lists/defaults and repairs missing CLI-owned plugin
    paths after upgrades. Other settings stay as the user has them. ``skip`` holds (base URL, key)
    pairs a background run already knows are revoked or unreachable.
    """
    admin_defaults.clear_cache()
    clients = configured_router_clients()
    results = []
    failures: list[tuple[str, str]] = []
    all_key_rejected = True
    models_by_request: dict[tuple[str, bool, str], list[RouterModel]] = {}
    rejected_keys: dict[tuple[str, str], str] = {}
    switchyard_push = _SwitchyardPush(clients)
    # However the command ends, a push an interrupt left in flight is settled.
    ctx.call_on_close(switchyard_push.finish)
    added_skills: list[str] = []
    for client in clients:
        api_key: str | None = None
        base_url: str | None = None
        settings_origin: str | None = None
        # The Router skills come from this CLI, not the network, so every
        # refresh brings them to the installed version. A background run
        # prints nothing.
        added_skills.extend(router_skills.sync(client, quiet=models_only))
        try:
            path = _client_config_path(client)
            if models_only and client in {"opencode", "pi"}:
                # Local upgrade repair must work even if discovery is offline.
                # Do not reconfigure options, credentials, or user registrations.
                _repair_moved_plugin(client, path)
            # For Hermes, the credential read, endpoint read, model
            # discovery, and reconfiguration form one transaction under its
            # config lock. With the reads outside the lock, an unconfigure
            # interleaving after the key read could restore a pre-Router
            # endpoint that the discovery request would then transmit the
            # live Router credential to.
            # Conductor shares the same shape: refresh's key and endpoint
            # reads must not straddle a configure toward a new generation,
            # or the old credential meets the new endpoint and the stale
            # pair is then written back over the requested setup.
            if client == "hermes":
                transaction = _hermes_config_lock()
            elif client == "conductor":
                transaction = _conductor_settings_lock(path)
            else:
                transaction = nullcontext()
            with transaction:
                if client == "hermes" and (
                    not (path.parent / "ramp-router-state.json").exists()
                    or not _hermes_receipt_enrolls(
                        path.parent / "ramp-router-state.json"
                    )
                ):
                    # A concurrent unconfigure finished between the
                    # enrollment scan and this lock: nothing is left to
                    # refresh, and the credential and endpoint on disk are
                    # the user's restored state, not ours to read or use.
                    raise click.ClickException(
                        "Ramp Router is no longer configured in Hermes."
                    )
                if client == "conductor" and not _conductor_receipt_enrolls(
                    path.parent / "ramp-router-state.json"
                ):
                    raise click.ClickException(
                        "Ramp Router is no longer configured in Conductor."
                    )
                antigravity_expected_connection: tuple[str, str | None] | None = None
                if client == "antigravity":
                    # Read receipt, credential, endpoint, and dashboard origin
                    # atomically under the config lock, then release before
                    # network discovery so slow requests never block concurrent
                    # configure/unconfigure; the write step rechecks receipt and
                    # expected_connection under the lock.
                    with _antigravity_config_lock(path):
                        if not antigravity.receipt_enrolls(
                            antigravity.state_path(path)
                        ):
                            raise click.ClickException(
                                "Ramp Router is no longer configured in Antigravity."
                            )
                        api_key = _stored_router_api_key(client, path)
                        antigravity_expected_connection = (
                            api_key,
                            _stored_router_base_url(client, path),
                        )
                        base_url = _refresh_router_base_url(client, path)
                        usage_origin = _stored_usage_origin(client, path)
                else:
                    api_key = _stored_router_api_key(client, path)
                    # Keep the endpoint paired with the stored credential for
                    # other deployments, regardless of the environment under
                    # which a session-start sync happens. Both production hosts
                    # accept the same keys, so migrate only the exact CLI-owned
                    # legacy production URL unless this run explicitly selects
                    # a deployment through the environment.
                    base_url = _refresh_router_base_url(client, path)
                    # The dashboard origin belongs to the same snapshot as the
                    # credential and endpoint: read it now, not after discovery,
                    # so a configure that reconnects to another deployment in
                    # the meantime cannot pair the old key with the new host.
                    # The rewrite below keeps it for the same reason.
                    usage_origin = _stored_usage_origin(client, path)
                if (base_url.rstrip("/"), api_key) in skip:
                    continue
                settings_origin = usage_origin or _router_key_origin(base_url)
                rejection_key = (api_key, base_url.rstrip("/"))
                if rejection_key in rejected_keys:
                    raise RouterKeyRejectedError(rejected_keys[rejection_key])
                claude_code_view = client == "claude-code"
                request_key = (api_key, claude_code_view, base_url)
                models = models_by_request.get(request_key)
                if models is None:
                    # Always the exhaustive view, whatever picker view the
                    # user chose: this list validates the configured default
                    # model id, ids are identical across views, and the
                    # compact view can omit callable models. The configured
                    # preference still flows into the settings via
                    # claude_model_view below.
                    models = (
                        _fetch_models(
                            api_key,
                            claude_code_view=True,
                            model_view="all",
                            base_url=base_url,
                        )
                        if claude_code_view
                        else _fetch_models(api_key, base_url=base_url)
                    )
                    models_by_request[request_key] = models
                # Asks Router's coding-agent settings once per key and
                # origin; before the selection is read, like discovery.
                pushed = switchyard_push.plan(
                    client,
                    api_key,
                    base_url,
                    origin=settings_origin,
                    models=models,
                )
                # Read the selection after the network round trips, so a
                # model saved while they were in flight is the one written
                # back rather than the one from before them.
                selected_model = _configured_model(client, path)
                configure_options = {
                    "base_url": base_url,
                    "selected_model": (
                        _follow_switchyard_rename(selected_model, models)
                        if pushed is None
                        else pushed
                    ),
                }
                if client in ("codex", "antigravity") and pushed is not None:
                    # Refresh normally re-reads the harness's own selection
                    # under the lock after discovery. A pushed model is the
                    # change itself, but only while the selection it replaces
                    # is still there.
                    configure_options["replace_model"] = selected_model
                if client == "claude-code":
                    configure_options["claude_model_view"] = (
                        "all" if _configured_claude_model_view_all(path) else "compact"
                    )
                    configure_options["preserve_model_view_ownership"] = True
                elif client == "hermes":
                    # The receipt was just checked, but only inside this
                    # same lock scope — keep the check at the write too so
                    # the invariant survives future callers of the locked
                    # configure path.
                    configure_options["hermes_require_receipt"] = True
                    configure_options["hermes_lock_held"] = True
                elif client == "conductor":
                    # Recheck the receipt inside the Conductor settings lock
                    # too: a concurrent unconfigure between the enrollment
                    # scan and the write must win, not be resurrected.
                    configure_options["conductor_require_receipt"] = True
                    configure_options["conductor_lock_held"] = True
                elif client == "antigravity":
                    configure_options["antigravity_require_receipt"] = True
                    configure_options["expected_connection"] = (
                        antigravity_expected_connection
                    )
                with _pinned_usage_origin(usage_origin, keep_override=True):
                    if models_only:
                        default_model = _refresh_client_models(
                            client,
                            path,
                            api_key,
                            models,
                            base_url=base_url,
                            selected_model=configure_options["selected_model"],
                            replace_model=configure_options.get(
                                "replace_model", _UNCHECKED
                            ),
                        )
                    else:
                        _, default_model, _ = _configure_client(
                            client, api_key, models, **configure_options
                        )
        except RouterKeyRejectedError:
            switchyard_push.settle(written=False)
            dashboard = settings_origin or _router_key_origin(base_url)
            message = (
                "the saved Ramp Router API key was rejected (expired or revoked). "
                f"Run 'ramp router configure' to reconnect with a new key ({dashboard}), "
                "or 'ramp router unconfigure' to remove Router."
            )
            if api_key is not None and base_url is not None:
                rejected_keys[(api_key, base_url.rstrip("/"))] = message
            failures.append((CLIENT_NAMES[client], message))
            if failures_out is not None:
                failures_out.append({"client": client, "error": message})
            continue
        except click.ClickException as exc:
            switchyard_push.settle(written=False)
            all_key_rejected = False
            failures.append((CLIENT_NAMES[client], exc.message))
            if failures_out is not None:
                failures_out.append({"client": client, "error": exc.message})
            continue
        # Also when Codex kept a model the user chose during discovery: that
        # choice is their answer, not something to push over later.
        switchyard_push.settle(written=True)
        switchyard_model = (
            pushed
            if pushed is not None
            and default_model == pushed
            and selected_model != pushed
            else None
        )
        result = {
            "client": client,
            "config_path": str(path),
            "default_model": default_model,
            "models_available": len(models),
            "switchyard_model": switchyard_model,
        }
        if client == CODEX_CLIENT_NAME:
            with codex_config_lock(path):
                result["catalog_refresh"] = codex_desktop.refresh_catalog(
                    path, path.parent / CODEX_ROUTER_CATALOG
                )
        if client == "opencode" and (notes := _opencode_user_model_note(path)):
            result["note_lines"] = notes
        if client == "claude-code":
            result["note_lines"] = _claude_code_picker_note_lines(path)
        results.append(result)

    cowork_result = _refresh_cowork_model_selections(
        models_only=models_only,
        skip=skip,
        restart_desktop=ctx.meta.get(RESTART_DESKTOP, False),
    )
    if cowork_result is not None:
        results.append(cowork_result)
        cowork_failure = _cowork_failure(cowork_result)
        if failures_out is not None and cowork_failure:
            failures_out.append({"client": COWORK_CLIENT, "error": cowork_failure})
    # Cursor's settings live in Cursor, but its binding keeps the agent: this
    # still reconciles the service (an updated agent binary, for one).
    cursor_bound = not clients and cowork_result is None and router_repo.cursor_bound()
    if results or cursor_bound:
        # Before the failure check, so one broken setup cannot keep the job
        # from the healthy ones.
        if preserve_sync_opt_out:
            router_schedule.install(preserve_opt_out=True)
        else:
            router_schedule.install()

    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    if failures and failures_out is None and fmt == "json":
        _raise_refresh_failures(failures, all_key_rejected=all_key_rejected)
    if (
        fmt != "json"
        and (results or cursor_bound)
        and not os.environ.get(router_schedule.SCHEDULED_ENV)
    ):
        _warn_if_agent_off()
    if fmt == "json":
        print_agent_json({"clients": results}, pagination=None)
    elif cursor_bound:
        click.echo(
            "Nothing to refresh: Cursor keeps its Router settings in Cursor. "
            "Run 'ramp router cursor' to set it up again."
        )
    elif not clients and cowork_result is None:
        click.echo("Ramp Router is not configured in any coding agent.")
    else:
        for result in results:
            if result["client"] == COWORK_CLIENT:
                click.echo(_cowork_refresh_message(result))
                continue
            name = CLIENT_NAMES[result["client"]]
            click.echo(f"Refreshed the Ramp Router configuration for {name}.")
            if result.get("catalog_refresh"):
                click.echo(
                    codex_desktop.catalog_refresh_message(result["catalog_refresh"])
                )
            if result["switchyard_model"]:
                click.echo(
                    _switchyard_push_notice(
                        result["client"], result["switchyard_model"]
                    )
                )
            for line in result.get("note_lines", []):
                click.echo(line)
        if any(result["client"] == CODEX_CLIENT_NAME for result in results):
            trust_lines = _codex_hook_trust_note_lines(_codex_config_path())
            if trust_lines:
                show_notice("NOTE", trust_lines)
    if added_skills and fmt != "json" and not models_only:
        # An upgrade is how an existing setup first gets a Router skill, and
        # 'ramp update' runs this refresh: say so, as configure does.
        click.echo(_router_skills_line(added_skills))

    if failures and failures_out is None:
        _raise_refresh_failures(failures, all_key_rejected=all_key_rejected)
    # The scheduled sync reads this to tell a skipped Cowork pass from a done one.
    return results


def _cursor_suggested_model(
    models: list[RouterModel],
    router_fallback: str | None = None,
    claude_aliases: dict[str, str] | None = None,
) -> str | None:
    """Pick a starting model name Cursor's override can actually serve.

    Router's fallback for Cursor (from its coding-agent settings), then the
    built-in ``DEFAULT_MODEL``, while they are models the override serves. A
    Claude fallback is suggested under the ramp- alias setup created for it.
    """
    if router_fallback and router_fallback.startswith("claude-"):
        request_names = {
            model.metadata.request_name
            for model in models
            if router_fallback in (model.id, model.metadata.request_name)
        } or {router_fallback}
        alias = next(
            (
                alias
                for alias, target in (claude_aliases or {}).items()
                if target in request_names
            ),
            None,
        )
        if alias is not None:
            return alias
    suggested = next(
        (
            model
            for preferred in (router_fallback, DEFAULT_MODEL)
            if preferred and not preferred.startswith("claude-")
            for model in models
            if preferred in (model.id, model.metadata.request_name)
        ),
        None,
    )
    if suggested is None:
        # Cursor never routes claude- ids through the override, so a Claude
        # entry would recommend a model the override cannot serve.
        suggested = next(
            (
                model
                for model in models
                if not model.metadata.request_name.startswith("claude-")
            ),
            None,
        )
    # A catalog with no non-claude entries has nothing the override can
    # serve directly; suggesting the absent default would 404 in Cursor.
    return suggested.metadata.request_name if suggested else None


# Tells _ensure_claude_aliases to read the alias listing itself.
_READ_LISTING = object()


@dataclass
class _CursorVariantWork:
    """What effort-variant planning read, for carrying the plan out."""

    origin: str
    base_url: str
    headers: dict
    listing: router_aliases.AliasListing
    # This machine's receipt for this Router and the key's account.
    mine: dict[str, dict]
    # The account the receipt is kept under, once known.
    owner: str | None = None


@dataclass
class _CursorModelPlan:
    """Which catalog models Cursor setup lists, decided before writing."""

    # What Cursor lists this run.
    scope: cursor_models.ModelScope
    models: list[RouterModel]
    # Names setup added earlier that this run takes back out of Cursor.
    remove: list[str]
    notes: list[str]
    # The choice kept for the next run: the scope, unless this run fell back
    # to all models because the recommended list couldn't be read.
    saved_scope: cursor_models.ModelScope | None = None
    # Every row of Router's catalog, as configure has always reported it.
    catalog_size: int = 0
    # The caller's alias names in Router's listing, for counting them apart.
    alias_names: frozenset[str] = frozenset()
    # Base ramp-* aliases Router's listing already shows, for Claude models
    # in the list: Cursor lists them even when the alias lookup fails.
    base_aliases: dict[str, str] = dataclass_field(default_factory=dict)
    # Whether this run saves the choice: only a run that writes Cursor's
    # settings does.
    saves: bool = False
    # Router's whole catalog (aliases dropped as prepare says), to explain
    # why a variant this machine lists isn't offered now.
    catalog: list[RouterModel] = field(default_factory=list)
    # Effort variants: the names this run could offer and, decided before
    # anything is written, what it does with them (then what it did).
    offers: list[cursor_variants.Offer] = field(default_factory=list)
    variants: cursor_variants.VariantOutcome = field(
        default_factory=cursor_variants.VariantOutcome
    )
    # "flags" for --effort-variants, "none" for --no-effort-variants.
    variant_request: str | None = None
    variant_work: _CursorVariantWork | None = None
    # Variant names an earlier run listed that this run takes out of Cursor.
    dropped_variants: list[str] = field(default_factory=list)
    # Variant names Cursor keeps listing while Router's couldn't be read.
    kept_variants: list[str] = field(default_factory=list)
    # The ids the chosen scope listed, before the suggested model joined
    # them: on Recommended, Router's recommended list.
    scope_ids: frozenset[str] = frozenset()
    # The caller's Router aliases as planning read them (None when they
    # couldn't be), for the base aliases; unset when planning didn't read.
    alias_listing: object = _READ_LISTING

    def cursor_list(self, claude_aliases: dict[str, str]) -> list[str]:
        """Every name Cursor lists, each effort variant after its base name.

        A row under a variant's name is an alias, never a base model: it is
        listed as the variant when it is one, and not at all otherwise.
        """
        variant_space = self.variant_space()
        base = [
            name
            for name in cursor.model_names_to_add(
                [model.metadata.request_name for model in self.models], claude_aliases
            )
            if name not in variant_space
        ]
        by_model: dict[str, list[tuple[str, str]]] = {}
        for name, (request_name, effort) in self.variants.advertised.items():
            by_model.setdefault(request_name, []).append((name, effort))
        names: list[str] = []
        for name in base:
            names.append(name)
            for variant, _effort in sorted(
                by_model.pop(claude_aliases.get(name, name), []),
                key=lambda pair: cursor_variants.effort_sort_key(pair[1]),
            ):
                names.append(variant)
        names.extend(
            variant
            for pairs in by_model.values()
            for variant, _effort in pairs
            if variant not in names
        )
        names.extend(name for name in self.kept_variants if name not in names)
        return names

    def variant_space(self) -> set[str]:
        """Names that belong to effort variants, never to Cursor's base list."""
        return {
            *(offer.name for offer in self.offers),
            *(name for name, _ in self.variants.conflicts),
            *self.variants.advertised,
            *self.kept_variants,
        }

    def variant_names(self, claude_aliases: dict[str, str]) -> list[str]:
        return [
            name
            for name in self.cursor_list(claude_aliases)
            if name in self.variants.advertised
        ]

    def label(self) -> str:
        return self.scope.describe()

    def narrowed(self) -> bool:
        return self.scope.view == cursor_models.VIEW_COMPACT

    def scope_to_save(self) -> cursor_models.ModelScope:
        return self.saved_scope or self.scope

    def unsaved(self) -> _CursorModelPlan:
        """This plan once Cursor's settings weren't written: nothing was
        saved, so it neither reports a saved choice nor says one stays."""
        return dataclass_replace(
            self,
            saves=False,
            notes=[note.removesuffix(_CURSOR_RECOMMENDED_STAYS) for note in self.notes],
        )

    def claude_aliases(self, created: dict[str, str]) -> dict[str, str]:
        """The alias names for Claude models in the list: those the alias
        lookup confirmed or created, plus the ones Router's listing shows."""
        return {**self.base_aliases, **created}

    def listed_names(self, claude_aliases: dict[str, str]) -> list[str] | None:
        """The names to paste in for a narrowed list; None for all models."""
        if not self.narrowed():
            return None
        return self.cursor_list(claude_aliases)

    def to_json(self) -> dict:
        count = len(cursor_models.models_only(self.models))
        payload = {
            "models_available": self.catalog_size,
            "model_scope": self.scope.to_json(),
            "model_scope_label": self.label(),
            # An alias row routes models; it is never counted as one.
            "models_in_scope": count,
            # A conflicting alias under a variant's name isn't listed.
            "aliases_in_scope": len(
                [
                    model
                    for model in self.models
                    if cursor_models.is_alias(model)
                    and model.id not in self.variant_space()
                ]
            ),
            # Names kept while Router couldn't be read are still listed.
            "effort_variants": self.variants.to_json(self.kept_variants),
        }
        if self.saves and self.scope_to_save() != self.scope:
            payload["model_scope_saved"] = self.scope_to_save().to_json()
        return payload


def _saved_cursor_scope() -> cursor_models.ModelScope | None:
    """The model-list choice Cursor setup last saved.

    A receipt from before the choice existed counts as all models, which is
    what setup listed then, so a re-run never narrows it unasked.
    """
    saved = cursor_models.ModelScope.from_json(cursor.saved_model_scope())
    if saved is None and cursor.has_receipt():
        return cursor_models.ModelScope(view=cursor_models.VIEW_ALL)
    return saved


_CURSOR_RECOMMENDED_UNAVAILABLE = (
    "Router's recommended list couldn't be loaded, so Cursor lists all models "
    "this run and nothing is removed."
)
_CURSOR_RECOMMENDED_STAYS = " The recommended list stays your choice for the next run."


def _cursor_scope_models(
    api_key: str,
    base_url: str,
    catalog: list[RouterModel],
    scope: cursor_models.ModelScope,
    *,
    saves: bool = False,
) -> tuple[cursor_models.ModelScope, list[RouterModel], list[str], bool]:
    """(scope, the models it keeps, notes, fell back) for one choice.

    The recommended list is a second request. When it fails, this run lists
    all models instead of failing every agent with it. ``saves`` says the
    run keeps the choice, so the note can say the choice stays.
    """
    compact_ids = None
    if scope.view == cursor_models.VIEW_COMPACT:
        try:
            compact_ids = {
                model.id
                for model in _fetch_models(
                    api_key, model_view=cursor_models.VIEW_COMPACT, base_url=base_url
                )
            }
        except click.ClickException:
            return (
                cursor_models.ModelScope(view=cursor_models.VIEW_ALL),
                list(catalog),
                [
                    _CURSOR_RECOMMENDED_UNAVAILABLE
                    + (_CURSOR_RECOMMENDED_STAYS if saves else "")
                ],
                True,
            )
    models = cursor_models.in_scope(catalog, scope, compact_ids)
    if not models:
        return (
            cursor_models.ModelScope(view=cursor_models.VIEW_ALL),
            list(catalog),
            [
                "None of Router's models matched that choice, so Cursor lists "
                "all models."
            ],
            False,
        )
    return scope, models, [], False


def _requested_cursor_scope(
    options: _CursorOptions,
    *,
    ask: Callable[[Callable[[], object]], object] | None = None,
) -> cursor_models.ModelScope:
    """The model list this run asks for, decided before any sign-in.

    The flag decides first. Otherwise an interactive run asks, with the
    saved choice preselected (all models for a receipt from before the
    choice existed, the recommended list on a first run); an unattended run
    keeps the saved choice, or lists every model on a first run, so scripts
    don't change silently. Needs no key or catalog, so a cancelled question
    leaves no key behind.
    """
    previous = _saved_cursor_scope()
    if options.models_view is not None:
        return cursor_models.ModelScope(view=options.models_view)
    if ask is not None:
        scope = ask(lambda: _pick_cursor_model_scope(previous))
        if scope is None:
            raise click.Abort()
        return scope
    return previous or cursor_models.ModelScope(view=cursor_models.VIEW_ALL)


def _plan_cursor_models(
    api_key: str,
    base_url: str,
    catalog: list[RouterModel],
    options: _CursorOptions,
    *,
    scope: cursor_models.ModelScope | None = None,
    ask: Callable[[Callable[[], object]], object] | None = None,
    writes: bool = False,
    router_fallback: str | None = None,
) -> _CursorModelPlan:
    """Choose Cursor's model list, and what leaving models out removes.

    ``scope`` is what ``_requested_cursor_scope`` returned before sign-in;
    without it, that is decided here.

    The model ``_cursor_suggested_model`` will suggest (Router's fallback for
    Cursor, else ``DEFAULT_MODEL``) stays in the list even when the choice
    leaves it out, so the suggestion is always a name Cursor lists and never
    one this run removes. ``router_fallback`` is that fallback.

    ``writes`` says this run writes Cursor's settings, so leaving out models
    an earlier run added would remove them. An interactive run confirms that
    first, and declining keeps the previous choice; an unattended run
    removes them only when the flag asked for the new choice. A run that
    fell back to all models removes nothing.

    Router's listing includes the caller's aliases; ``cursor_models.prepare``
    says which of them Cursor's list counts, and pinned effort variants are
    never added or removed here.
    """
    catalog_size = len(catalog)
    if scope is None:
        scope = _requested_cursor_scope(options, ask=ask)
    requested = scope
    base_aliases = cursor_models.base_aliases(catalog)
    catalog, untouched = cursor_models.prepare(catalog)
    # A base ramp-* alias row was dropped as its Claude model, so it counts
    # as that model; these are the caller's other aliases.
    alias_names = frozenset(
        [model.id for model in catalog if cursor_models.is_alias(model)] + untouched
    )
    # Names this machine set up never join Cursor's base list, even while
    # Router's listing catches up with a deletion.
    variant_names = sorted(
        cursor_variants.receipt_names(cursor_variants.read_receipt())
    )
    catalog = [model for model in catalog if model.id not in variant_names]
    previous = _saved_cursor_scope()
    scope, models, notes, fell_back = _cursor_scope_models(
        api_key, base_url, catalog, requested, saves=writes
    )
    scope_ids = {model.id for model in models}
    models = _with_cursor_suggestion(models, catalog, router_fallback)
    remove: list[str] = []
    # Variant names leave Cursor through the variant reconcile, not here.
    planned = (
        cursor.planned_removals(
            [*cursor_models.cursor_names(models), *untouched, *variant_names]
        )
        if writes and not fell_back
        else []
    )
    if planned and ask is not None:
        if ask(lambda: _confirm_cursor_removals(planned, alias_names)):
            remove = planned
        else:
            requested = previous or cursor_models.ModelScope(
                view=cursor_models.VIEW_ALL
            )
            scope, models, notes, _ = _cursor_scope_models(
                api_key, base_url, catalog, requested, saves=writes
            )
            scope_ids = {model.id for model in models}
            models = _with_cursor_suggestion(models, catalog, router_fallback)
    elif planned and options.given():
        remove = planned
    plan = _CursorModelPlan(
        scope=scope,
        models=models,
        remove=remove,
        notes=notes,
        saved_scope=requested,
        catalog_size=catalog_size,
        alias_names=alias_names,
        base_aliases={
            alias: target
            for alias, target in base_aliases.items()
            if any(model.metadata.request_name == target for model in models)
        },
        saves=writes,
        catalog=catalog,
        scope_ids=frozenset(scope_ids),
    )
    _plan_cursor_variants(api_key, base_url, plan, options, ask=ask)
    return plan


def _with_cursor_suggestion(
    models: list[RouterModel],
    catalog: list[RouterModel],
    router_fallback: str | None,
) -> list[RouterModel]:
    """``models`` plus the catalog row for Router's fallback, else for
    ``DEFAULT_MODEL``, the way ``_cursor_suggested_model`` prefers them."""
    for preferred in (router_fallback, DEFAULT_MODEL):
        row = next(
            (
                model
                for model in catalog
                if preferred and preferred in (model.id, model.metadata.request_name)
            ),
            None,
        )
        if row is None:
            continue
        if any(model.id == row.id for model in models):
            return models
        return [*models, row]
    return models


def _pick_cursor_model_scope(
    previous: cursor_models.ModelScope | None,
) -> cursor_models.ModelScope | None:
    """Ask which models Cursor lists; None when the question was cancelled."""
    current = previous or cursor_models.ModelScope(view=cursor_models.VIEW_COMPACT)
    if previous is not None:
        click.echo(f"Cursor lists {previous.describe()} now.")
    recommended = "Recommended models"
    if current.view == cursor_models.VIEW_COMPACT:
        recommended += " (default)"
    choice = questionary.select(
        "Which models should Cursor show?",
        choices=[
            questionary.Choice(title=recommended, value=cursor_models.VIEW_COMPACT),
            questionary.Choice(
                title="All available models", value=cursor_models.VIEW_ALL
            ),
        ],
        default=current.view,
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if choice is None:
        return None
    return cursor_models.ModelScope(view=choice)


def _keep_cancelled_cursor_key(
    base_url: str, api_key: str, *, stopped: bool = False
) -> None:
    """Keep a key a cancelled Cursor setup created, for the next one to use.

    ``stopped`` is a run a flag error stopped before anything was written,
    rather than one the user cancelled.
    """
    what = (
        "Cursor setup stopped before anything was written."
        if stopped
        else "Cursor setup was cancelled."
    )
    if router_repo.mark_cursor_key_pending(base_url, api_key):
        click.echo(
            f"{what} The Router key it created is kept, and the next "
            "'ramp router configure cursor' uses it.",
            err=True,
        )
    else:
        click.echo(
            f"{what} The Router key it created was not delivered and remains "
            f"unused; manage keys at {router_ui_url()}.",
            err=True,
        )


def _cursor_removal_count(names: list[str], alias_names: Iterable[str]) -> str:
    """'112 models', '112 models and 1 alias': aliases are never models."""
    aliases = len(set(names) & set(alias_names))
    return _models_and_aliases(len(names) - aliases, aliases)


def _models_and_aliases(models: int, aliases: int) -> str:
    parts = [f"{models} model" + ("" if models == 1 else "s")] if models else []
    if aliases:
        parts.append(f"{aliases} alias" + ("" if aliases == 1 else "es"))
    return " and ".join(parts) or "0 models"


def _confirm_cursor_removals(names: list[str], alias_names: Iterable[str] = ()) -> bool:
    """Ask before taking models setup added out of Cursor; No by default."""
    count = len(names)
    shown = ", ".join(names[:6]) + (f", and {count - 6} more" if count > 6 else "")
    click.echo(
        f"This removes {_cursor_removal_count(names, alias_names)} from Cursor: "
        f"{shown}."
    )
    answer = questionary.confirm(
        "Remove them?",
        default=False,
        style=_picker_style(),
    ).ask()
    if answer is None:
        raise click.Abort()
    if not answer:
        click.echo("Cursor keeps the models it lists now; none are removed.")
    return bool(answer)


def _router_alias_listing(
    api_key: str, base_url: str
) -> router_aliases.AliasListing | None:
    """The key owner's Router aliases, read once a run; None when unreadable."""
    return router_aliases.list_aliases(
        _statusline_origin(base_url), _router_alias_headers(api_key)
    )


def _router_alias_headers(api_key: str) -> dict:
    return {"Authorization": f"Bearer {api_key}", **_router_telemetry_headers()}


def _plan_cursor_variants(
    api_key: str,
    base_url: str,
    plan: _CursorModelPlan,
    options: _CursorOptions,
    *,
    ask: Callable[[Callable[[], object]], object] | None = None,
) -> None:
    """Decide effort variants for ``plan`` before anything is written.

    The flags are checked first; then Router's levels and aliases are read,
    the user picks (or the flags or the saved names decide), and the deletes
    and creates are checked against Router's alias limit, counting the base
    aliases still to be made. A flag run that doesn't fit stops here, before
    any alias, key binding or agent is written. A variant follows its base
    name: one setup no longer offers is kept, and says why, unless the user
    unticks it, its model left Router's catalog, or this run takes its base
    name out of Cursor.
    """
    found = (
        cursor_variants.flag_models(list(options.effort_variants), plan.catalog)
        if options.effort_variants is not None
        else None
    )
    if options.no_effort_variants:
        plan.variant_request = "none"
    elif found is not None:
        plan.variant_request = "flags"
    origin = _statusline_origin(base_url)
    headers = _router_alias_headers(api_key)
    receipt = cursor_variants.read_receipt()
    by_name = {model.metadata.request_name: model for model in plan.catalog}
    here = [
        entry
        for account in receipt["accounts"]
        if account["origin"] == origin
        for entry in account["variants"].values()
        if isinstance(entry, dict)
    ]
    listed_models = [
        model for model in plan.models if cursor_variants.may_have_variants(model)
    ]
    flagged = [model for model, _ in found or []]
    if not (listed_models or here or found or options.no_effort_variants):
        _settle_dropped_variants(plan, receipt)
        return

    def keep(owner: str | None = None, **state) -> None:
        # Router couldn't say what exists, so Cursor keeps what it lists, on
        # the key's account. Before the key's owner is known, that is only
        # while the key is the one Cursor already sends: another key may
        # belong to another account, without those names.
        plan.variants = cursor_variants.VariantOutcome(**state)
        same_key = owner is not None or (
            router_repo.cursor_bound_api_key() == api_key
            and router_repo.cursor_bound_upstream()
            == router_repo.router_upstream(base_url)
        )
        plan.kept_variants = sorted(
            name
            for account in receipt["accounts"]
            if same_key
            and account["origin"] == origin
            and cursor_variants.in_cursor(account)
            and (owner is None or account["owner"] == owner)
            for name, entry in account["variants"].items()
            if not isinstance(entry, dict) or cursor_variants.entry_in_cursor(entry)
        )
        plan.notes = [*plan.notes, *plan.variants.note_lines(f"{origin}/strategies")]
        _settle_dropped_variants(plan, receipt)

    recommended_ids = None
    levels = cursor_variants.EffortLevels()
    if not options.no_effort_variants:
        if plan.scope.view == cursor_models.VIEW_COMPACT:
            # The recommended list is the scope, read once already; the
            # suggested model joins Cursor's list without joining it.
            recommended_ids = set(plan.scope_ids)
        elif plan.scope_to_save() != plan.scope:
            # It couldn't be read this run, which lists all models instead.
            recommended_ids = None
        elif any(
            cursor_variants.family(model) == "gpt"
            for model in [*listed_models, *flagged]
        ):
            # GPT variants follow Router's recommended list whatever the scope.
            try:
                recommended_ids = {
                    model.id
                    for model in _fetch_models(
                        api_key,
                        model_view=cursor_models.VIEW_COMPACT,
                        base_url=base_url,
                    )
                }
            except click.ClickException:
                recommended_ids = None
        asked = {
            model.metadata.request_name: model
            for model in [
                *(
                    model
                    for model in listed_models
                    if cursor_variants.eligible(model, recommended_ids)
                ),
                *(
                    by_name[entry["model"]]
                    for entry in here
                    if entry.get("model") in by_name
                ),
                *flagged,
            ]
        }
        if asked:
            # Asked before the prompt, so an older Router says it has no
            # variants before anyone is asked to choose some.
            levels = cursor_variants.fetch_effort_levels(
                origin, headers, asked.values()
            )
            if levels.status == cursor_variants.LEVELS_UNSUPPORTED:
                keep(unsupported=True)
                return
            if levels.status == cursor_variants.LEVELS_UNAVAILABLE:
                keep(levels_unavailable=True)
                return
    listing = _router_alias_listing(api_key, base_url)
    # Read once: base aliases are made from the same listing.
    plan.alias_listing = listing
    if listing is None:
        keep(listed=False)
        return
    if cursor_variants.predates_variants(listing):
        keep(listing.owner, unsupported=True)
        return
    mine = cursor_variants.account_variants(receipt, origin, listing.owner)
    offers = cursor_variants.variant_offers(plan.models, recommended_ids, levels)
    offered = {offer.name for offer in offers}
    listed_names = {model.metadata.request_name for model in plan.models}
    removed_bases = set(plan.remove)
    scope_is_recommended = plan.scope.view == cursor_models.VIEW_COMPACT

    def why(model, effort: str, *, listed: bool = False) -> cursor_variants.Unoffered:
        return cursor_variants.unoffered(
            model,
            effort,
            in_scope=model.metadata.request_name in listed_names,
            scope_is_recommended=scope_is_recommended,
            recommended_ids=recommended_ids,
            levels=levels,
            listed=listed,
        )

    kept: dict[str, cursor_variants.Kept] = {}
    follow_out: set[str] = set()
    for name, entry in mine.items():
        if name in offered:
            continue
        model = by_name.get(entry.get("model"))
        effort = entry.get("effort")
        if model is None or effort not in cursor_variants.OFFERED_EFFORTS:
            # Its model left Router's catalog.
            follow_out.add(name)
            continue
        request_name = model.metadata.request_name
        if (
            router_aliases.base_alias_name(request_name) or request_name
        ) in removed_bases:
            # This run takes its base name out of Cursor; it goes with it.
            follow_out.add(name)
            continue
        kept[name] = cursor_variants.Kept(
            cursor_variants.Offer(model, effort, levels.candidates.get(request_name)),
            why(model, effort, listed=True),
        )
    skipped: list[tuple[str, cursor_variants.Unoffered]] = []
    desired: set[str] | None
    if options.no_effort_variants:
        desired = set()
    elif found is not None:
        desired, skipped = cursor_variants.resolve_variant_flags(
            found, offers, mine, why, present=listing.aliases, leaving=follow_out
        )
    elif ask is not None and (offers or kept):
        saved = cursor_variants.saved_selection(listing, offers, mine)
        on_account = {
            offer.name
            for offer in offers
            if offer.name not in mine
            and (alias := listing.aliases.get(offer.name)) is not None
            and cursor_variants.alias_matches(alias, offer)
        }
        desired = ask(
            lambda: _pick_cursor_effort_variants(offers, saved, kept, on_account)
        )
    else:
        desired = None
    outcome = cursor_variants.plan_variants(
        listing,
        offers,
        mine,
        desired=desired,
        kept=kept,
        follow_out=follow_out,
        listed=[model.id for model in plan.models],
        namespace=cursor_variants.namespace_offers(plan.models),
    )
    outcome.skipped = skipped
    base_to_create = {
        alias
        for model in plan.models
        if (alias := router_aliases.base_alias_name(model.metadata.request_name))
    } - set(listing.aliases)
    cursor_variants.check_budget(outcome, listing, mine, len(base_to_create))
    if outcome.over_budget and plan.variant_request == "flags":
        raise click.ClickException(
            cursor_variants.budget_message(
                outcome.over_budget, f"{origin}/strategies", interactive=False
            )
        )
    plan.offers = offers
    plan.variants = outcome
    plan.variant_work = _CursorVariantWork(
        origin=origin,
        base_url=base_url,
        headers=headers,
        listing=listing,
        mine=mine,
        owner=listing.owner,
    )
    _settle_dropped_variants(plan, receipt)


def _settle_dropped_variants(plan: _CursorModelPlan, receipt: dict) -> None:
    """Which receipt names leave Cursor, on any Router, and a note for the
    names left on a Router or account Cursor no longer uses."""
    work = plan.variant_work
    staying = {*plan.variants.advertised, *plan.kept_variants}
    plan.dropped_variants = sorted(cursor_variants.listed_names(receipt) - staying)
    stranded: dict[tuple[str, str | None], list[str]] = {}
    for account in receipt["accounts"]:
        if not cursor_variants.in_cursor(account) or (
            work is not None
            and account["origin"] == work.origin
            and account["owner"] == work.owner
        ):
            continue
        names = sorted(
            name
            for name, entry in account["variants"].items()
            if name not in staying and isinstance(entry, dict) and entry.get("created")
        )
        # The same name on the account Cursor uses now doesn't keep this
        # one in use; only an unknown current account falls back to names.
        if names and (work is not None or not set(account["variants"]) & staying):
            stranded.setdefault(
                (account["origin"], account.get("base_url")), []
            ).extend(names)
    for (origin, base), names in stranded.items():
        plan.notes = [*plan.notes, _stranded_variants_line(origin, base, names, work)]


def _prune_command(base: str | None, *, with_key: bool = True) -> str:
    command = "ramp router cursor prune-variants"
    if with_key:
        command += " --api-key KEY"
    if not base:
        return command
    if sys.platform == "win32":
        return f"{command} --base-url {base}"
    return f"{ROUTER_BASE_URL_ENV}={base} {command}"


def _stranded_variants_line(
    origin: str, base: str | None, names: list[str], work: _CursorVariantWork | None
) -> str:
    where = (
        "on another Router account"
        if work is not None and origin == work.origin
        else f"on {origin}"
    )
    command = _prune_command(base if work is None or origin != work.origin else None)
    them = "it" if len(names) == 1 else "them"
    return (
        f"Cursor no longer lists {', '.join(names)}: setup made {them} {where}, "
        f"which Cursor isn't set up with now. To delete {them}, run '{command}' "
        "with that account's key."
    )


def _apply_cursor_variants(plan: _CursorModelPlan) -> None:
    """Carry out the effort-variant plan: deletes, then creates.

    Like the base aliases, variants are a bonus on a working setup: a
    failure here means fewer names, never a failed setup (a flag run then
    exits 1 at the end). Until Cursor's list is written, the receipt keeps
    the names this run takes out, so a failed write still knows to take
    them out next time; ``_finalize_cursor_variants`` settles it after.
    """
    work = plan.variant_work
    if work is None:
        return
    outcome = plan.variants
    created_by = cursor_variants.apply_variants(
        work.origin, work.headers, outcome, work.mine
    )
    work.owner = work.owner or created_by
    receipt = cursor_variants.read_receipt()
    cursor_variants.set_account_variants(
        receipt,
        work.origin,
        work.owner,
        {
            **{name: {**entry, "created": False} for name, entry in work.mine.items()},
            **{
                # Cursor still lists what it listed until its list is written.
                name: (
                    cursor_variants.listed_entry(entry)
                    if name in work.mine
                    and cursor_variants.entry_in_cursor(work.mine[name])
                    else entry
                )
                for name, entry in outcome.entries.items()
            },
        },
        base_url=work.base_url,
    )
    cursor_variants.write_receipt(receipt)
    plan.notes = [
        *plan.notes,
        *outcome.note_lines(
            f"{work.origin}/strategies", flags=plan.variant_request == "flags"
        ),
    ]
    _settle_dropped_variants(plan, cursor_variants.read_receipt())


def _finalize_cursor_variants(plan: _CursorModelPlan) -> None:
    """Once Cursor's list is written, the receipt records what it lists now;
    never raises. Until then it keeps the names this run took out, so the
    next run still takes them out (``ramp router cursor`` writes nothing and
    calls this once its steps are printed)."""
    receipt = cursor_variants.read_receipt()
    work = plan.variant_work
    if work is not None and work.owner is not None:
        cursor_variants.set_account_variants(
            receipt,
            work.origin,
            work.owner,
            dict(plan.variants.entries),
            base_url=work.base_url,
        )
    staying = {*plan.variants.advertised, *plan.kept_variants}
    # The account Cursor uses now, when this run knows it: the same name
    # on another Router or account doesn't keep that one in use.
    current = (
        (work.origin, work.owner)
        if work is not None and work.owner is not None
        else None
    )
    for account in receipt["accounts"]:
        in_use = bool(set(account["variants"]) & staying) and (
            current is None or (account["origin"], account["owner"]) == current
        )
        if not in_use:
            # Left on a Router or account Cursor no longer uses; kept so
            # unconfigure can say so, and prune-variants there finds them.
            account["in_cursor"] = False
        else:
            account.pop("in_cursor", None)
    cursor_variants.write_receipt(receipt)


def _cursor_variants_undelivered(plan: _CursorModelPlan | None) -> bool:
    """Whether a flag asked for something effort variants couldn't do."""
    if plan is None or plan.variant_request is None:
        return False
    outcome = plan.variants
    if plan.variant_request == "none":
        # Nothing can exist on a Router that doesn't support variants.
        return bool(
            outcome.failed
            or outcome.referenced
            or outcome.managed_key
            or not outcome.listed
        )
    return outcome.undelivered()


def _exit_if_cursor_variants_undelivered(
    ctx: click.Context, plan: _CursorModelPlan | None, fmt: str
) -> None:
    if not _cursor_variants_undelivered(plan):
        return
    if fmt != "json":
        click.echo(
            "Cursor: not every effort variant asked for could be set up; "
            "see the notes above.",
            err=True,
        )
    # Not ctx.exit: main runs the CLI outside standalone mode, which would
    # turn that into exit 0.
    raise SystemExit(1)


_CURSOR_EFFORT_LINES = (
    "Cursor's effort picker has no effect on models that go through Router. "
    "Router can add model names that pin a higher reasoning effort, such as "
    "ramp-opus-5-5-high.",
    "Higher effort uses more tokens and costs more. Cursor Teams plans also "
    "charge a per-token fee on these requests.",
)


def _pick_cursor_effort_variants(
    offers: list[cursor_variants.Offer],
    saved: set[str],
    kept: dict[str, cursor_variants.Kept] | None = None,
    on_account: set[str] = frozenset(),
) -> set[str] | None:
    """Ask which effort-variant names to list; None keeps what is listed.

    One y/N gate, default No, then one list of concrete names. Nothing is
    selected on a first run; a re-run starts from its names, ticked, with
    the ones setup no longer offers labelled why, and unticking removes.
    Answering No, or cancelling, keeps them.
    """
    kept = kept or {}
    for line in _CURSOR_EFFORT_LINES:
        click.echo(line)
    current = [offer.name for offer in offers if offer.name in saved] + list(kept)
    if current:
        question = (
            "Change the higher-effort model names? (now: " + ", ".join(current) + ")"
        )
    else:
        question = "Add model names with a higher reasoning effort?"
    change = questionary.confirm(question, default=False, style=_picker_style()).ask()
    if not change:
        return None
    rows = [
        (
            offer,
            offer.name in saved,
            "(already on your Router account)" if offer.name in on_account else "",
        )
        for offer in offers
    ] + [(item.offer, True, item.why.picker_label()) for item in kept.values()]
    width = max(len(offer.name) for offer, _, _ in rows)
    chosen = questionary.checkbox(
        "Which higher-effort names should be added?",
        choices=[
            questionary.Choice(
                title=f"{offer.name.ljust(width)}  "
                f"{offer.model.metadata.display_name or offer.request_name}, "
                f"{offer.effort} effort" + (f"  {label}" if label else ""),
                value=offer.name,
                checked=checked,
            )
            for offer, checked, label in rows
        ],
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(space to toggle, enter to confirm; unticked names are removed)"
        if current
        else "(space to toggle, enter to confirm; none selected adds none)",
    ).ask()
    if chosen is None:
        return None
    return set(chosen)


def _cursor_variant_lines(
    plan: _CursorModelPlan, claude_aliases: dict[str, str]
) -> list[str]:
    """Each effort-variant name Cursor lists, with what it means, after the
    base name and the effort that one runs at."""
    names = plan.variant_names(claude_aliases)
    if not names:
        return []
    by_request = {model.metadata.request_name: model for model in plan.catalog}
    base_of = {model: alias for alias, model in claude_aliases.items()}
    rows: list[tuple[str, str]] = []
    for name in names:
        request_name, effort = plan.variants.advertised[name]
        model = by_request.get(request_name)
        label = (model.metadata.display_name if model else "") or request_name
        base = base_of.get(request_name, request_name)
        if not any(row[0] == base for row in rows):
            default = cursor_variants.effective_default(model) if model else None
            shown = "no reasoning" if default == "none" else default
            rows.append((base, f"{label} ({shown}, model default)" if shown else label))
        rows.append((name, f"{label}, {effort} effort"))
    width = max(len(name) for name, _ in rows)
    return ["Reasoning effort for each Cursor model name:"] + [
        f"  {name.ljust(width)}  {meaning}" for name, meaning in rows
    ]


def _remove_cursor_effort_variants() -> dict | None:
    """Delete the effort variants this machine created, for unconfigure.

    Only the Router the bound key belongs to is called, and only for the
    account that key owns: a key is never sent to another Router. There,
    only what this machine's receipt records as created here is deleted,
    while Router still stamps it self-service with its effort. Everything
    else is left and named with why (``kept``, with a reason code); base
    ramp- aliases stay, as before. The receipt goes either way: after
    unconfigure nothing on this machine uses those names, so
    `ramp router cursor prune-variants` can find what was left. Returns None
    when the receipt listed none; never raises.
    """
    receipt = cursor_variants.read_receipt()
    cursor_variants.clear_receipt()
    if not any(account["variants"] for account in receipt["accounts"]):
        return None
    api_key = router_repo.cursor_bound_api_key()
    bound = router_repo.cursor_bound_upstream() if api_key else None
    removed: list[str] = []
    kept: list[dict] = []
    listings: dict[str, router_aliases.AliasListing | None] = {}
    stopped: str | None = None
    for account in receipt["accounts"]:
        origin = account["origin"]
        entries = {
            name: entry
            for name, entry in sorted(account["variants"].items())
            if isinstance(entry, dict)
        }
        created = {
            name: entry for name, entry in entries.items() if entry.get("created")
        }
        base = account.get("base_url")
        if not (
            bound
            and isinstance(base, str)
            and router_repo.router_upstream(base) == bound
        ):
            # Another Router's key made these; this one is never sent there.
            kept.extend(
                {
                    "name": name,
                    "reason": "other_router",
                    "router": origin,
                    **({"base_url": base} if isinstance(base, str) else {}),
                }
                for name in created
            )
            continue
        assert api_key is not None
        headers = _router_alias_headers(api_key)
        if origin not in listings:
            try:
                listings[origin] = router_aliases.list_aliases(origin, headers)
            except Exception:
                listings[origin] = None
        listing = listings[origin]
        if listing is None:
            kept.extend({"name": name, "reason": "unreachable"} for name in created)
            continue
        if listing.owner is not None and listing.owner != account["owner"]:
            kept.extend({"name": name, "reason": "other_account"} for name in created)
            continue
        for name, entry in entries.items():
            alias = listing.aliases.get(name)
            if alias is None:
                continue
            if cursor_variants.pin_cleared(alias):
                # Edited in the dashboard: it's the user's now.
                kept.append({"name": name, "reason": "edited"})
            elif not entry.get("created"):
                kept.append({"name": name, "reason": "another_machine"})
            elif not cursor_variants.deletable(entry, alias):
                kept.append({"name": name, "reason": "edited"})
            elif stopped is not None:
                kept.append({"name": name, "reason": stopped})
            else:
                verdict = cursor_variants.delete_alias(origin, headers, name)
                if verdict == cursor_variants.DELETED:
                    removed.append(name)
                    continue
                reason = {
                    cursor_variants.NOT_SELF_SERVICE: "edited",
                    cursor_variants.REFERENCED: "referenced",
                    cursor_variants.MANAGED: "managed_key",
                    cursor_variants.UNSUPPORTED: "unsupported",
                }.get(verdict, "failed")
                if reason in ("managed_key", "unsupported"):
                    # Every other delete would be refused the same way.
                    stopped = reason
                kept.append({"name": name, "reason": reason})
    if not removed and not kept:
        return None
    return {"removed": removed, "kept": kept}


def _unconfigure_variant_lines(variants: dict) -> list[str]:
    """What unconfigure did with the effort variants, and what it left."""
    lines: list[str] = []
    if variants.get("removed"):
        lines.append(
            "Removed the effort-variant names this machine created on Router: "
            + ", ".join(variants["removed"])
            + "."
        )
    by_reason: dict[str, list[dict]] = {}
    for row in variants.get("kept") or []:
        by_reason.setdefault(row["reason"], []).append(row)
    stays = {
        "another_machine": "another machine created it",
        "edited": "it was edited in the Router dashboard, so it's yours now",
        "referenced": "a routing profile uses it",
    }
    for reason, why in stays.items():
        lines.extend(
            f"{row['name']} stays on your Router account: {why}."
            for row in by_reason.get(reason, [])
        )
    routers: dict[tuple[str, str | None], list[str]] = {}
    for row in by_reason.get("other_router", []):
        routers.setdefault((row["router"], row.get("base_url")), []).append(row["name"])
    for (router, base), names in routers.items():
        command = _prune_command(base)
        lines.append(
            f"These stay on {router}, which Cursor isn't set up with now: "
            f"{', '.join(names)}. To delete them, run '{command}' with a key "
            "for that Router."
        )
    if rows := by_reason.get("other_account"):
        lines.append(
            "These stay on the Router account whose key created them: "
            + ", ".join(row["name"] for row in rows)
            + ". To delete them, run 'ramp router cursor prune-variants --api-key "
            "KEY' with that key."
        )
    if rows := by_reason.get("managed_key"):
        lines.append(
            cursor_variants.MANAGED_KEY_NOTE
            + " These stay on your Router account: "
            + ", ".join(row["name"] for row in rows)
        )
    rest = [
        row["name"]
        for reason in ("unsupported", "unreachable", "failed")
        for row in by_reason.get(reason, [])
    ]
    if rest:
        lines.append(
            "These effort-variant names couldn't be removed and stay on your "
            "Router account; run 'ramp router cursor prune-variants' later, or "
            f"remove them at {_statusline_origin(router_base_url())}/strategies: "
            + ", ".join(rest)
        )
    return lines


def _ensure_claude_aliases(
    api_key: str,
    base_url: str,
    models: list[RouterModel],
    *,
    listing: router_aliases.AliasListing | None | object = _READ_LISTING,
) -> dict[str, str]:
    """Give every Claude catalog model an alias name Cursor can route.

    Cursor never sends model ids beginning with claude- through its base-URL
    override, and its backend also pattern-matches custom model names against
    its own catalog: a bare `fable-5` is treated as Claude Fable 5 and
    inherits the org's model policy ("ask your admin"), while a name that no
    longer resembles a catalog entry passes straight through the override.
    Each Claude model is therefore offered under its id with the claude-
    prefix swapped for ramp- (claude-fable-5 becomes ramp-fable-5, verified
    to evade the matcher where fable-5 is blocked), created through Router's
    API-key self-service surface. Returns the usable alias names mapped to
    the models they route. Alias creation is a bonus on top of a working
    setup, so every failure here — an older Router 404ing the surface, a
    network error, a name the user already spent — reads as "fewer aliases",
    never as a failed setup; guidance for models left without an alias falls
    back to the dashboard.

    ``listing`` is the run's alias listing from ``_router_alias_listing``
    (read here when not passed; None when it couldn't be read). Aliases this
    creates are recorded in it.
    """
    claude_models = [
        model
        for model in models
        if router_aliases.base_alias_name(model.metadata.request_name)
    ]
    if not claude_models:
        return {}
    if listing is _READ_LISTING:
        listing = _router_alias_listing(api_key, base_url)
    if not isinstance(listing, router_aliases.AliasListing):
        return {}
    origin = _statusline_origin(base_url)
    headers = _router_alias_headers(api_key)
    aliases: dict[str, str] = {}
    for model in claude_models:
        model_name = model.metadata.request_name
        alias_name = router_aliases.base_alias_name(model_name)
        assert alias_name is not None
        if alias_name in listing.aliases:
            # The name is only offered as this model's route when it in fact
            # routes there; a name the user already spent on something else
            # stays theirs and simply is not advertised.
            if router_aliases.routed_models(
                router_aliases.candidate_models(listing.aliases[alias_name]), [model]
            ):
                aliases[alias_name] = model_name
            continue
        try:
            created = httpx.post(
                f"{origin}{router_aliases.SELF_SERVICE_PATH}",
                headers=headers,
                json={"name": alias_name, "candidate_models": [model_name]},
                timeout=10,
            )
        except httpx.HTTPError:
            continue
        if created.status_code == 201:
            aliases[alias_name] = model_name
            try:
                body = created.json()
            except ValueError:
                body = None
            listing.record(
                body
                if isinstance(body, dict) and body.get("name") == alias_name
                else {"name": alias_name, "candidate_models": [model_name]}
            )
    return aliases


def _cursor_setup_steps(
    base_url: str,
    suggested_name: str | None,
    claude_aliases: dict[str, str] | None = None,
    *,
    names: list[str] | None = None,
    variants: list[str] | None = None,
    dropped: list[str] | None = None,
) -> list[str]:
    """The fields Cursor actually has, in the order its UI presents them.

    ``names`` lists every model name for a narrowed model list; all models
    leave the choice to the user, with the Claude alias names spelled out.
    Either way the model step names the suggested model when it isn't listed
    yet, since the last step picks it and a fresh Cursor profile has not
    added it. ``variants`` are effort-variant names to add (a narrowed list
    already has them), and ``dropped`` ones an earlier setup listed that
    should go.
    """
    names = list(names) if names else [*sorted(claude_aliases or {}), *(variants or [])]
    if suggested_name and suggested_name not in names:
        names = [suggested_name, *names]
    if names:
        models = "Add these model names: " + ", ".join(names) + "."
    else:
        models = "Add or turn on the Router models you want."
    if dropped:
        models += " Remove these if you added them earlier: " + ", ".join(dropped) + "."
    return [
        f"Open Cursor Settings ({cursor.settings_shortcut()}) > Models > API Keys.",
        'Paste the key into "OpenAI API Key".',
        f'Turn on "Override OpenAI Base URL" and set it to {base_url}',
        'Turn on "OpenAI API Key" and confirm "Enable OpenAI API Key".',
        models,
        f"Pick {suggested_name or 'a Router model'} in Cursor's chat.",
    ]


def _cursor_removal_steps() -> list[str]:
    """Undo the same fields setup filled in, in the same place."""
    return [
        f"Open Cursor Settings ({cursor.settings_shortcut()}) > Models > API Keys.",
        'Turn off "OpenAI API Key", or paste back the OpenAI key you used before.',
        'Turn off "Override OpenAI Base URL", or set back the URL you used before.',
        "Remove the Router models you added, and turn off any you turned on for "
        "Router.",
        "The ramp- model names stay on your Router account (this machine's "
        "effort variants are removed); remove any you don't "
        f"want at {_statusline_origin(router_base_url())}/strategies.",
    ]


def _cursor_note_lines(
    models: list[RouterModel],
    claude_aliases: dict[str, str] | None = None,
    *,
    base_url: str | None = None,
) -> list[str]:
    lines = [
        "Cursor sends these requests from its own servers, so your Router key "
        "passes through Cursor, like any API key you add there.",
        "Tab completion and Cursor's own models still run on Cursor.",
    ]
    claude_models = [
        model.metadata.request_name
        for model in models
        if model.metadata.request_name.startswith("claude-")
    ]
    if not claude_models:
        # No Claude models in this catalog means no aliases to talk about;
        # pointing at the dashboard would ask the user to fix nothing.
        return lines
    lines.append(
        "Cursor won't send claude- model names to Router, so Claude models use "
        "these names:"
    )
    aliases = claude_aliases or {}
    for alias_name, model_name in sorted(aliases.items()):
        lines.append(f"  {alias_name} -> {model_name}")
    # Any Claude model left without an advertised alias — the surface was
    # unreachable, its name was already spent, or creation failed — stays
    # reachable only through a dashboard-made alias, so say which ones.
    missing = sorted(name for name in claude_models if name not in aliases.values())
    if missing:
        # A custom deployment manages its aliases on its own origin; sending
        # those users to app.router.com would point at the wrong dashboard.
        strategies_origin = (
            _statusline_origin(base_url) if base_url else router_ui_url()
        )
        lines.append(
            f"Create names for these at {strategies_origin}/strategies: "
            + ", ".join(missing)
        )
    return lines


def _echo_cursor_guidance(steps: list[str]) -> None:
    click.echo("Finish in Cursor:")
    for number, step in enumerate(steps, start=1):
        click.echo(f"  {number}. {step}")


_CURSOR_KEYCHAIN_NOTE = (
    'Cursor: macOS will ask to let "{program}" use "Cursor Safe Storage", '
    "Cursor's encryption key. Ramp uses it only to save your Router key in "
    "Cursor. Enter your Mac password if asked, then click Allow."
)


_CURSOR_KEYS_BLOCKED_LINES = [
    "Your Cursor team blocks personal API keys, so Cursor won't use the Router",
    "key or base URL. Ask your Cursor team admin to allow personal API keys.",
]

# Why configure gave Cursor paste-in steps instead of writing its settings;
# JSON callers read these as fallback_reason.
_CURSOR_FALLBACK_PLATFORM = "unsupported_platform"
_CURSOR_FALLBACK_RUNNING = "cursor_running"
_CURSOR_FALLBACK_NOT_FOUND = "settings_not_found"
_CURSOR_FALLBACK_KEYCHAIN = "keychain_unavailable"
_CURSOR_FALLBACK_ERROR = "settings_error"

# A Cursor-only configure that changed nothing exits with this code, after
# saying why, with no "Error:" prefix: a user's own "no" is not an error.
CURSOR_NOT_SET_UP_EXIT_CODE = EXIT_RUNTIME
_CURSOR_CONFIGURE = "'ramp router configure cursor'"
# The last line whenever Cursor wasn't set up and no paste-in steps follow.
_CURSOR_BY_HAND = "Or set it up by hand: ramp router cursor"


def _cursor_set_up() -> bool:
    """Whether this CLI set Cursor up: settings it wrote, or a key it bound
    for transcript uploads (a setup pasted in by hand leaves only the latter).
    """
    return cursor.has_receipt() or router_repo.cursor_binding_path().exists()


def _echo_past_spinner(text: str) -> None:
    """Print a stderr line the spinner won't draw over.

    The leading \\r and clear-line move past the spinner's line.
    """
    click.echo("\r\033[K" + text if sys.stderr.isatty() else text, err=True)


def _echo_cursor_keychain_note() -> None:
    """Say why the macOS permission dialog is about to appear."""
    # macOS names the real executable, not the `ramp` symlink.
    _echo_past_spinner(
        _CURSOR_KEYCHAIN_NOTE.format(
            program=os.path.basename(os.path.realpath(sys.executable))
        )
    )


def _cursor_writes_supported() -> bool:
    """Whether configure can write Cursor's settings on this platform."""
    return sys.platform in ("darwin", "win32")


def _cursor_fallback(reason: str, message: str, **details) -> dict:
    """Why Cursor's settings were not written: the reason and what to do next."""
    return {"reason": reason, "message": message, **details}


def _cursor_not_set_up(because: str, next_step: str = "") -> str:
    """Every outcome that left Cursor unset, worded one way."""
    return f"Cursor wasn't set up because {because}." + (
        f" {next_step}" if next_step else ""
    )


def _cursor_open_message(outcome: str | None) -> str:
    """Why an open Cursor kept its settings, by how asking it to quit went."""
    rerun = f"run {_CURSOR_CONFIGURE} again"
    quit_first = cursor.quit_instruction()
    if outcome == "declined":
        return _cursor_not_set_up(
            "it's still open", f"When you're ready, {rerun} and let it quit Cursor."
        )
    if outcome in (cursor.QUIT_DONE, cursor.QUIT_FORCED):
        return _cursor_not_set_up(
            "it was opened again during setup",
            f"Run {_CURSOR_CONFIGURE} again and keep Cursor closed until it finishes.",
        )
    if outcome == cursor.QUIT_DENIED:
        return _cursor_not_set_up(
            "macOS didn't let Ramp quit it",
            f"{quit_first} and {rerun}. To let setup quit it next time, allow your "
            "terminal in System Settings › Privacy & Security › Automation.",
        )
    because = {
        cursor.QUIT_TIMEOUT: "it didn't quit in time",
        cursor.QUIT_FAILED: "it didn't quit",
        cursor.QUIT_FORCE_FAILED: "it didn't quit, even when forced",
    }.get(outcome, "it's open")
    return _cursor_not_set_up(because, f"{quit_first}, then {rerun}.")


# Quit outcomes after which setup offers to force quit Cursor, and what the
# offer says happened. A cancel in Cursor's own dialog can't be told apart
# from a dialog left unanswered, so it is a timeout too.
_CURSOR_FORCE_QUIT_REASONS = {
    cursor.QUIT_TIMEOUT: (
        f"Cursor is still open after {int(cursor.QUIT_CONFIRM_SECONDS)} seconds. "
        "It may be waiting for you to answer a dialog."
    ),
    cursor.QUIT_DENIED: "macOS didn't let Ramp quit Cursor.",
    cursor.QUIT_FAILED: "Cursor didn't quit.",
}


def _cursor_running_fallback(
    pids: list[int] | None,
    quit_outcome: str | None = None,
    *,
    inside: bool = False,
    **details,
) -> dict:
    """Why a running Cursor kept its settings; ``pids`` is None when setup
    couldn't tell whether Cursor is running, which counts as running."""
    details = {"cursor_pids": pids or [], **details}
    if quit_outcome is not None:
        details["quit_outcome"] = quit_outcome
    if pids is None:
        details["process_check_failed"] = True
        message = _cursor_not_set_up(
            "Ramp couldn't check whether Cursor is running",
            f"Quit Cursor yourself if it's open, then run {_CURSOR_CONFIGURE} again.",
        )
    elif inside or (quit_outcome is None and cursor.runs_inside_cursor()):
        # Quitting Cursor would end this run too, as in Cursor's own agent.
        message = _cursor_not_set_up(
            "this is running in Cursor's terminal",
            f"Run {_CURSOR_CONFIGURE} from "
            + (
                "Terminal or iTerm."
                if sys.platform == "darwin"
                else "a terminal outside Cursor."
            ),
        )
        details["inside_cursor"] = True
    else:
        message = _cursor_open_message(quit_outcome)
    return _cursor_fallback(_CURSOR_FALLBACK_RUNNING, message, **details)


def _cursor_missing_settings_fallback() -> dict:
    path = cursor.state_db_path()
    looked = f"(Looked in {cursor.user_dir()}.)"
    other = cursor.other_build_user_dirs()
    if other:
        name, _ = other[0]
        message = _cursor_not_set_up(
            f"only {name} was found, and automatic setup supports only the "
            "standard Cursor app",
            looked,
        )
    else:
        message = _cursor_not_set_up(
            "its settings weren't found",
            f"Open Cursor once, then run {_CURSOR_CONFIGURE} again. (Looked in "
            f"{cursor.user_dir()}. If you start Cursor with --user-data-dir, set "
            f"{cursor.USER_DIR_ENV} to that User folder.)",
        )
    return _cursor_fallback(
        _CURSOR_FALLBACK_NOT_FOUND, message, settings_path=str(path)
    )


def _cursor_keychain_fallback() -> dict:
    return _cursor_fallback(
        _CURSOR_FALLBACK_KEYCHAIN,
        _cursor_not_set_up(
            'macOS didn\'t allow access to "Cursor Safe Storage"',
            f"Run {_CURSOR_CONFIGURE} again and click Allow.",
        ),
    )


def _cursor_error_fallback(exc: Exception) -> dict:
    return _cursor_fallback(
        _CURSOR_FALLBACK_ERROR,
        _cursor_not_set_up(
            f"of an error: {str(exc).rstrip('.')}",
            f"Run {_CURSOR_CONFIGURE} again.",
        ),
    )


def _stop_cursor_setup(fallback: dict) -> NoReturn:
    """End a Cursor-only run that can't set Cursor up, before anything changed."""
    click.echo(fallback["message"])
    if fallback.get("personal_keys_blocked"):
        show_notice("NOTICE", _CURSOR_KEYS_BLOCKED_LINES)
    click.echo(_CURSOR_BY_HAND)
    raise SystemExit(CURSOR_NOT_SET_UP_EXIT_CODE)


def _offer_to_quit_cursor(
    ctx: click.Context, fmt: str, clients: tuple[str, ...], *, unattended: bool
) -> dict:
    """Before sign-in, check that Cursor setup can finish, and offer to quit
    an open Cursor so it can.

    Only interactive macOS and Windows runs offer to quit. First check for
    settings, team policy and (on macOS) access to the encryption key. A
    Cursor-only run that cannot finish stops before sign-in. Other clients
    can continue with the known Cursor fallback.
    """
    if (
        CURSOR_CLIENT not in clients
        or not _cursor_writes_supported()
        or unattended
        or not _can_prompt(ctx, fmt)
    ):
        return {}
    state: dict = {}

    def give_up(fallback: dict) -> dict:
        if clients == (CURSOR_CLIENT,):
            # Nothing else to set up and no paste-in steps here.
            _stop_cursor_setup(fallback)
        state["fallback"] = fallback
        return state

    pids = cursor.running_pids()
    if pids is None:
        # Neither whether Cursor runs nor whether this runs inside it is
        # known, and a reopen would refuse too: never quit it blind.
        return give_up(_cursor_running_fallback(None))
    running = pids != []
    if running and cursor.runs_inside_cursor():
        # Quitting Cursor would end this run too.
        return give_up(_cursor_running_fallback(pids, inside=True))
    if not cursor.state_db_path().is_file():
        return give_up(_cursor_missing_settings_fallback())
    if running and cursor.personal_keys_blocked():
        # Cursor would ignore the settings, so it isn't worth quitting.
        return give_up(_cursor_running_fallback(pids, personal_keys_blocked=True))
    if running and not click.confirm(
        "Cursor is open. Setup needs to quit it, then reopens it with your open "
        "files. Chats still running in Cursor will stop. Quit Cursor now?",
        default=True,
    ):
        state["outcome"] = "declined"
        return give_up(_cursor_running_fallback(pids, "declined"))
    if sys.platform == "darwin":
        _echo_cursor_keychain_note()
        try:
            cursor.unlock()
        except cursor.CursorKeychainError:
            return give_up(_cursor_keychain_fallback())
        except cursor.CursorSettingsError as exc:
            return give_up(_cursor_error_fallback(exc))
        state["unlocked"] = True
    if not running:
        return state
    state["reopen"] = True
    # Registered before the quit, so Cursor is reopened however this run ends,
    # Ctrl+C during the wait included.
    ctx.call_on_close(lambda: _reopen_cursor(state))
    click.echo(
        "Cursor: quitting. If macOS asks to let your terminal control Cursor, "
        "click OK. If Cursor asks you to confirm, confirm."
        if sys.platform == "darwin"
        else "Cursor: quitting. If Cursor asks you to confirm, confirm."
    )
    outcome = cursor.request_quit()
    if outcome != cursor.QUIT_DONE and cursor.running_pids() == []:
        outcome = cursor.QUIT_DONE
    if outcome in _CURSOR_FORCE_QUIT_REASONS:
        if click.confirm(
            f"{_CURSOR_FORCE_QUIT_REASONS[outcome]} Force quit it? Unsaved changes "
            "and chats still running in Cursor may be lost.",
            default=False,
        ):
            click.echo("Cursor: force quitting.")
            outcome = cursor.force_quit()
        elif cursor.running_pids() == []:
            # It quit while the question was open.
            outcome = cursor.QUIT_DONE
    state["outcome"] = outcome
    if outcome not in (cursor.QUIT_DONE, cursor.QUIT_FORCED):
        return give_up(_cursor_running_fallback(cursor.running_pids() or [], outcome))
    return state


def _reopen_cursor(state: dict) -> bool | None:
    """Reopen a Cursor setup quit, once; None when there was nothing to do."""
    if not state.get("reopen"):
        return None
    state["reopen"] = False
    if cursor.running_pids() != []:
        # Never quit, or already opened again.
        return None
    state["reopened"] = cursor.reopen()
    return state["reopened"]


def _write_cursor_settings(
    api_key: str,
    base_url: str,
    models: list[RouterModel],
    claude_aliases: dict[str, str],
    *,
    announce: bool = False,
    prompt: bool = True,
    quit_state: dict | None = None,
    plan: _CursorModelPlan | None = None,
) -> tuple[dict | None, dict | None]:
    """Write Cursor's settings: (receipt, None), or (None, why it fell back)."""
    if not _cursor_writes_supported():
        return None, _cursor_fallback(
            _CURSOR_FALLBACK_PLATFORM,
            "Cursor wasn't set up automatically because automatic setup works "
            "only on macOS and Windows for now.",
        )
    state = quit_state or {}
    if state.get("fallback"):
        return None, state["fallback"]
    quit_outcome = state.get("outcome")
    if (pids := cursor.running_pids()) != []:
        # Left open, or opened again after setup quit it: either way there
        # is nothing to wait for.
        return None, _cursor_running_fallback(pids, quit_outcome)
    if not cursor.state_db_path().is_file():
        return None, _cursor_missing_settings_fallback()
    # Windows unlocks Cursor's key silently with the user's own credentials;
    # only macOS asks first.
    if announce and prompt and not state.get("unlocked") and sys.platform == "darwin":
        _echo_cursor_keychain_note()
    names = cursor.model_names_to_add(
        [model.metadata.request_name for model in models], claude_aliases
    )
    if plan is not None:
        names = plan.cursor_list(claude_aliases)
    try:
        return (
            cursor.configure(
                api_key,
                base_url,
                names,
                prompt=prompt,
                **(
                    {
                        "remove": [*plan.remove, *plan.dropped_variants],
                        # Variant names reach Cursor by hand too ('ramp
                        # router cursor'); this machine's receipt owns them.
                        "remove_owned": plan.dropped_variants,
                        "model_scope": plan.scope_to_save().to_json(),
                    }
                    if plan is not None
                    else {}
                ),
            ),
            None,
        )
    except cursor.CursorKeychainError:
        return None, _cursor_keychain_fallback()
    except cursor.CursorSettingsError as exc:
        if (pids := cursor.running_pids()) != []:
            # Cursor was opened again around the write.
            return None, _cursor_running_fallback(pids, quit_outcome)
        return None, _cursor_error_fallback(exc)


@router_group.group(
    "cursor",
    invoke_without_command=True,
    help=(
        "Print the steps to set up Ramp Router in Cursor by hand "
        "('ramp router configure cursor' does it for you on macOS and Windows)."
    ),
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key. Opens browser setup when omitted. "
        f"Set {CONFIGURE_KEY_ENV} instead to keep it out of shell history."
    ),
)
@click.option(
    "--no-browser",
    is_flag=True,
    help="Print the Router setup URL instead of opening a browser.",
)
@click.option(
    "--show-key",
    is_flag=True,
    help="Print the API key instead of only copying it to the clipboard.",
)
@_cursor_model_options
@click.pass_context
def router_cursor(
    ctx: click.Context,
    api_key: str | None,
    no_browser: bool,
    show_key: bool,
    cursor_models_view: str | None = None,
    effort_variants: tuple[str, ...] = (),
    no_effort_variants: bool = False,
) -> None:
    """Provision a Router key and walk through Cursor's two BYOK fields.

    Cursor keeps its provider settings in its own UI and sends base-URL
    override traffic from Cursor's servers, so no local proxy can sit in
    between. This prints the credential and the exact values to paste, and
    works while Cursor is open; 'configure cursor' writes them for a closed
    Cursor on macOS and Windows.
    """
    if ctx.invoked_subcommand is not None:
        # A subcommand resolves its own key; one given here still counts.
        ctx.obj["cursor_api_key"] = api_key
        return
    # Click has already copied any configured value into api_key. Drop the
    # secret from the environment before anything here spawns a child: the
    # workspace's probes and the clipboard helper below inherit what this
    # process still carries.
    os.environ.pop(CONFIGURE_KEY_ENV, None)
    options = _cursor_options(cursor_models_view, effort_variants, no_effort_variants)
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    # A key an unfinished 'configure cursor' created is handed over here
    # rather than creating another one, to a person reading the steps only:
    # JSON and --no-input callers still pass their own key.
    pending_key = (
        router_repo.pending_cursor_key(router_base_url())
        if api_key is None and fmt != "json" and not ctx.obj["no_input"]
        else None
    )
    pending_models = None
    if pending_key is not None:
        try:
            pending_models = _fetch_models(pending_key)
        except RouterKeyRejectedError:
            # Revoked or otherwise unusable: create a new key as usual.
            router_repo.clear_pending_cursor_key()
            pending_key = None
        else:
            api_key = pending_key
    # --show-key asks for the key in this terminal, which the workspace's
    # clipboard handoff doesn't offer, and --no-browser is honored only here,
    # so either keeps this command's own path, as do the model-list flags.
    if (
        api_key is None
        and not show_key
        and not no_browser
        and not options.given()
        and not options.variants_given()
        and router_ui.launch(ctx, "connect", clients=("cursor",))
    ):
        return
    if api_key is not None:
        # A flag- or environment-supplied key is known now, so an empty one
        # is named as the invalid input before any browser or network work.
        api_key = api_key.strip()
        if not api_key:
            raise click.BadParameter(
                "cannot be empty", param_hint="'--api-key'"
            ) from None
    if ctx.obj["no_input"] and api_key is None:
        raise click.UsageError(
            "Pass --api-key when using non-interactive mode, or set "
            f"{CONFIGURE_KEY_ENV} to keep the key out of shell history "
            f"and process listings. Create a key at {router_ui_url()}."
        )
    browser_acquired_key = False
    if api_key is None and _can_prompt(ctx, fmt):
        api_key = _pick_stored_router_api_key()
    # Asked before a browser opens, so cancelling it creates no key.
    scope = _requested_cursor_scope(
        options,
        ask=(lambda question: question()) if _can_prompt(ctx, fmt) else None,
    )
    if api_key is None:
        if fmt == "json":
            # Machine output must stay non-interactive: browser setup waits on
            # a human for up to fifteen minutes, which is not an answer JSON
            # callers can parse. Redirected human output still reaches the
            # browser flow, the same as configure.
            raise click.UsageError(
                "Pass --api-key when requesting JSON output, or set "
                f"{CONFIGURE_KEY_ENV}. Create a key at {router_ui_url()}."
            )
        if not show_key and not _clipboard_available():
            # Browser setup mints a key this machine has no way to hand over:
            # no clipboard can take it and nothing stores it, and printing a
            # secret nobody asked to see is not an answer. Refusing before
            # the browser opens means no key is created only to be orphaned.
            raise click.UsageError(
                "No clipboard tool was found, so a newly created key would "
                "have nowhere to go. Rerun with --show-key to print the key, "
                "or pass --api-key with an existing key."
            )
        api_key = acquire_router_api_key(router_ui_url(), no_browser=no_browser)
        browser_acquired_key = True
    api_key = api_key.strip()
    if not api_key:
        # A user-supplied key was validated above, so what is empty here came
        # back from browser setup or a stored credential.
        raise click.ClickException("Ramp Router did not return an API key.")
    base_url = router_base_url()
    catalog = pending_models or _fetch_models(
        api_key, wait_for_key=browser_acquired_key
    )
    # Decided, and the flags checked against the catalog, before anything is
    # bound or created. Nothing here writes Cursor's list, so nothing is
    # removed and the choice isn't saved.
    router_fallback = _router_fallback_model(CURSOR_CLIENT, api_key, base_url)
    try:
        plan = _plan_cursor_models(
            api_key,
            base_url,
            catalog,
            options,
            scope=scope,
            router_fallback=router_fallback,
            ask=(lambda question: question()) if _can_prompt(ctx, fmt) else None,
        )
    except (click.ClickException, click.Abort) as exc:
        # A flag Router's catalog refutes, or a cancelled question: a key
        # this run created is kept for the next Cursor setup.
        if browser_acquired_key:
            _keep_cancelled_cursor_key(
                base_url, api_key, stopped=isinstance(exc, click.ClickException)
            )
        raise
    models = plan.models
    router_repo.bind_cursor(base_url, api_key, cursor.user_dir())
    # Reconcile the agent for the binding, as configure does: a Cursor-only
    # machine whose agent was removed with its last setup gets it back.
    router_schedule.install()
    # Variant deletes first: the alias limit was planned with the room they
    # free.
    _apply_cursor_variants(plan)
    claude_aliases = plan.claude_aliases(
        _ensure_claude_aliases(api_key, base_url, models, listing=plan.alias_listing)
    )
    suggested_name = _cursor_suggested_model(models, router_fallback, claude_aliases)
    key_on_clipboard = False if show_key else _copy_to_clipboard(api_key)
    if pending_key is not None and (show_key or key_on_clipboard):
        # Handed over, so it is no longer pending. Kept when it couldn't be,
        # so a rerun with --show-key prints this key instead of a new one.
        router_repo.clear_pending_cursor_key()
    steps = _cursor_setup_steps(
        base_url,
        suggested_name,
        claude_aliases,
        names=plan.listed_names(claude_aliases),
        variants=plan.variant_names(claude_aliases),
        dropped=plan.dropped_variants,
    )
    # Nothing writes Cursor's list here; the steps say what to change.
    _finalize_cursor_variants(plan)
    keys_blocked = cursor.personal_keys_blocked()
    if fmt == "json":
        payload = {
            "client": "cursor",
            "base_url": base_url,
            **plan.to_json(),
            "suggested_model": suggested_name,
            "claude_aliases": claude_aliases,
            "api_key_on_clipboard": key_on_clipboard,
            "instructions": steps,
        }
        if keys_blocked:
            payload["personal_keys_blocked"] = True
        if show_key:
            payload["api_key"] = api_key
        print_agent_json(payload, pagination=None)
        _exit_if_cursor_variants_undelivered(ctx, plan, fmt)
        return
    click.echo("Connecting Ramp Router to Cursor")
    if pending_key is not None:
        click.echo("Reusing the Router key from your last unfinished Cursor setup.")
    click.echo()
    if show_key:
        click.echo(f"Router API key: {api_key}")
    elif key_on_clipboard:
        click.echo("Your Router API key is on the clipboard.")
    elif browser_acquired_key:
        # The helper existed at preflight but delivery failed (for example a
        # session with no usable display). The key exists nowhere else, so
        # the consented print is the remaining safe handoff.
        _offer_undelivered_browser_key(api_key)
    else:
        click.echo(
            "No clipboard tool was found; rerun with --show-key to print the key."
        )
    click.echo()
    _echo_cursor_guidance(steps)
    click.echo()
    show_notice(
        "NOTE",
        _cursor_note_lines(models, claude_aliases, base_url=base_url)
        + _cursor_variant_lines(plan, claude_aliases)
        + plan.notes,
    )
    if keys_blocked:
        show_notice("NOTICE", _CURSOR_KEYS_BLOCKED_LINES)
    summary = _fetch_configure_summary(api_key, base_url=base_url)
    if summary is not None and summary.remaining_credits is not None:
        click.secho(
            "Router credits remaining: "
            f"{_format_credits_usd(summary.remaining_credits)}",
            fg=_RAMP_YELLOW,
        )
    if hint := _cursor_tagging_hint():
        click.echo(hint)
    _exit_if_cursor_variants_undelivered(ctx, plan, fmt)


@router_cursor.command(
    "prune-variants",
    help=(
        "Delete effort-variant aliases (ramp-<model>-<effort>) that setup made "
        "but this machine's Cursor doesn't list, such as ones left by another "
        "or a wiped machine."
    ),
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help="Ramp Router API key. Defaults to the key Cursor was set up with.",
)
@click.option(
    "--base-url",
    metavar="URL",
    callback=_validate_deployment_url,
    help="Router gateway /v1 URL to prune.",
)
@click.option("--yes", is_flag=True, help="Delete without asking.")
@click.pass_context
def router_cursor_prune_variants(
    ctx: click.Context, api_key: str | None, base_url: str | None, yes: bool
) -> None:
    os.environ.pop(CONFIGURE_KEY_ENV, None)
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    api_key = api_key or ctx.obj.get("cursor_api_key")
    base = base_url or router_base_url()
    if not api_key:
        api_key = router_repo.cursor_bound_api_key()
        bound = router_repo.cursor_bound_upstream()
        if api_key and bound != router_repo.router_upstream(base):
            # The saved key belongs to the Router Cursor was set up with; it
            # is never sent to another one.
            raise click.UsageError(_prune_other_router_message(bound, base))
    api_key = api_key.strip() if api_key else None
    if not api_key:
        raise click.UsageError(
            f"Pass --api-key or set {CONFIGURE_KEY_ENV}: no Cursor setup on this "
            "machine names a Router key."
        )
    origin = _router_key_origin(base_url) if base_url else _statusline_origin(base)
    headers = _router_alias_headers(api_key)
    listing = router_aliases.list_aliases(origin, headers)
    if listing is None:
        raise click.ClickException(
            "Router's alias list couldn't be read. Check the key and your "
            "connection, then try again."
        )
    if cursor_variants.predates_variants(listing):
        # A Router without pinned efforts (older, or rolled back): nothing
        # here can be told apart, so nothing is read as edited or orphaned.
        if fmt == "json":
            print_agent_json(
                {"orphans": [], "deleted": [], "unsupported": True}, pagination=None
            )
        else:
            click.echo(
                "This Router doesn't support effort variants yet, so nothing was "
                "pruned."
            )
        return
    receipt = cursor_variants.read_receipt()
    # This machine's names a dashboard edit took over: left where they are
    # and said once. They stay in the receipt until setup takes them out of
    # Cursor's list.
    edited = cursor_variants.edited_variants(listing, receipt, origin)
    if edited:
        cursor_variants.mark_edited(receipt, origin, listing.owner, edited)
        cursor_variants.write_receipt(receipt)
        if fmt != "json":
            for name in edited:
                click.echo(
                    f"Left {name} in place: it was edited in the Router dashboard "
                    "and no longer pins an effort. Delete it at "
                    f"{origin}/strategies or rename it."
                )
    orphans = cursor_variants.orphaned_variants(listing, receipt, origin)
    rows = [
        {
            "name": alias["name"],
            "candidate_models": router_aliases.candidate_models(alias),
            "reasoning_effort": alias["reasoning_effort"],
        }
        for alias in orphans
    ]
    also = {"edited": edited} if edited else {}
    if not rows:
        if fmt == "json":
            print_agent_json({"orphans": [], "deleted": [], **also}, pagination=None)
        else:
            click.echo("No effort-variant aliases to prune.")
        return
    if fmt != "json":
        click.echo("Effort-variant aliases this machine's Cursor doesn't list:")
        width = max(len(row["name"]) for row in rows)
        for row in rows:
            click.echo(
                f"  {row['name'].ljust(width)}  "
                f"{', '.join(row['candidate_models'])} at {row['reasoning_effort']}"
            )
        click.echo(
            "Another machine's Cursor may still use these; after deleting one, "
            "that Cursor fails on it until setup runs there again."
        )
    if not yes:
        if not _can_prompt(ctx, fmt):
            if fmt == "json":
                print_agent_json(
                    {"orphans": rows, "deleted": [], "confirm_with": "--yes", **also},
                    pagination=None,
                )
            else:
                click.echo("Run this again with --yes to delete them.")
            return
        confirmed = questionary.confirm(
            f"Delete {'this alias' if len(rows) == 1 else f'these {len(rows)} aliases'}"
            " from Router?",
            default=False,
            style=_picker_style(),
        ).ask()
        if not confirmed:
            click.echo("Nothing was deleted.")
            return
    deleted: list[str] = []
    kept: list[dict] = []
    stopped: str | None = None
    for row in rows:
        if stopped is not None:
            kept.append({"name": row["name"], "reason": stopped})
            continue
        verdict = cursor_variants.delete_alias(origin, headers, row["name"])
        if verdict == cursor_variants.DELETED:
            deleted.append(row["name"])
            continue
        reason = {
            cursor_variants.NOT_SELF_SERVICE: "edited",
            cursor_variants.REFERENCED: "referenced",
            cursor_variants.MANAGED: "managed_key",
            cursor_variants.UNSUPPORTED: "unsupported",
        }.get(verdict, "failed")
        if reason in ("managed_key", "unsupported"):
            # Every other delete would be refused the same way.
            stopped = reason
        kept.append({"name": row["name"], "reason": reason})
    if fmt == "json":
        print_agent_json(
            {"orphans": rows, "deleted": deleted, "kept": kept, **also},
            pagination=None,
        )
    else:
        if deleted:
            click.echo("Deleted: " + ", ".join(deleted))
        if stopped == "managed_key":
            click.echo(cursor_variants.MANAGED_KEY_NOTE)
        for row in kept:
            if row["reason"] == "referenced":
                click.echo(f"{row['name']} stays: a routing profile uses it.")
        if others := [row["name"] for row in kept if row["reason"] != "referenced"]:
            click.echo(
                "Couldn't delete these; remove them at "
                f"{origin}/strategies: " + ", ".join(others)
            )
    if kept:
        raise SystemExit(1)


def _prune_other_router_message(bound: str | None, selected_base: str) -> str:
    """Why prune won't use the saved key here, and how to point it right."""
    base = next(
        (
            account["base_url"]
            for account in cursor_variants.read_receipt()["accounts"]
            if isinstance(account.get("base_url"), str)
            and router_repo.router_upstream(account["base_url"]) == bound
        ),
        None,
    )
    fix = (
        f"run '{_prune_command(base, with_key=False)}'"
        if base
        else f"set {ROUTER_BASE_URL_ENV} to that Router's URL"
    )
    return (
        f"Cursor's saved Router key belongs to {bound or 'another Router'}, not "
        f"{router_repo.router_upstream(selected_base)}, so it isn't sent "
        f"here. To prune there, {fix}; to prune here, pass --api-key."
    )


def _cursor_tagging_hint() -> str | None:
    """One line pointing a finished Cursor setup at repository tagging while
    it is off and could be turned on here; never raises."""
    try:
        if (
            router_repo.enabled()
            or os.environ.get(SYNC_OPT_OUT_ENV)
            or not router_repo.cursor_bound()
            or not router_repo.service_supported()
        ):
            return None
    except Exception:
        return None
    return (
        "Repository tagging is off; run 'ramp router agent enable' to tag Cursor "
        "chats by repository ('ramp router configure cursor --enable-agent' does both)."
    )


_CLIPBOARD_COMMANDS: tuple[list[str], ...] = (
    ["pbcopy"],
    ["clip"],
    ["wl-copy"],
    ["xclip", "-selection", "clipboard"],
)


def _clipboard_available() -> bool:
    """Whether any supported clipboard helper exists, without touching it.

    Deliberately a presence check and nothing more: any probe write would
    destroy clipboard flavors no text read can restore (images, HTML, RTF,
    file lists). The common failure — no helper installed at all — is caught
    here with zero side effects; the rare present-but-broken helper is
    handled after the fact by _offer_undelivered_browser_key, which asks
    before disclosing anything.
    """
    return any(shutil.which(command[0]) is not None for command in _CLIPBOARD_COMMANDS)


def _terminal_is_interactive() -> bool:
    """Whether a human is on stdin AND the output lands on their terminal.

    Both ends matter for disclosing a secret: a piped stdin cannot consent,
    and a redirected stdout would write the answer into a file or transcript
    the prompt never mentioned.
    """
    try:
        return (
            click.get_text_stream("stdin").isatty()
            and click.get_text_stream("stdout").isatty()
        )
    except (OSError, ValueError):
        return False


def _offer_undelivered_browser_key(api_key: str) -> bool:
    """Consented last-resort handoff for a browser key no clipboard took.

    The key was minted moments ago and stored nowhere, so silence would
    orphan it — but printing a secret is opt-in, so the prompt is the opt-in.
    Consent must come from a person: a piped stdin cannot answer, so the
    prompt is only offered on an interactive terminal, and only when stdout
    is that terminal rather than a redirect that would capture the key.
    Returns True when the user consented and the key was printed; on decline,
    EOF, or a non-interactive stream the key stays undisclosed and the
    guidance treats it as unused.
    """
    consented = False
    if _terminal_is_interactive():
        try:
            consented = click.confirm(
                "The clipboard copy failed. Print the new key to the terminal instead?",
                default=False,
            )
        except (click.Abort, EOFError):
            consented = False
    if consented:
        click.echo(f"Router API key: {api_key}")
        return True
    click.echo(
        "The new key was not delivered and remains unused. Rerun with "
        f"--show-key to print a fresh key, and manage keys at {router_ui_url()}."
    )
    return False


def _copy_to_clipboard(text: str) -> bool:
    """Best-effort clipboard copy so the key never has to hit the terminal."""
    for command in _CLIPBOARD_COMMANDS:
        if shutil.which(command[0]) is None:
            continue
        try:
            subprocess.run(
                command,
                input=text.encode(),
                check=True,
                timeout=5,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        return True
    return False


@router_group.command(
    "sync",
    hidden=True,
)
@click.option(
    "--hook",
    "hook_mode",
    is_flag=True,
    help="Session-start hook mode: quiet, cooldown-gated, and fail-open.",
)
@click.option(
    "--client",
    type=click.Choice(("claude-code", "codex", "opencode")),
    default=None,
    help="Hosting agent; selects the structured hook output in --hook mode.",
)
@click.option(
    "--detached",
    "detached_mode",
    is_flag=True,
    hidden=True,
    help="Internal: the spawned background half of --hook.",
)
@click.option(
    "--scheduled",
    "scheduled_mode",
    is_flag=True,
    hidden=True,
    help="Internal: the OS scheduled job; refreshes only when Router's setup changed.",
)
@click.option(
    "--env-file",
    "env_file",
    default=None,
    hidden=True,
    help="Internal: the environment the scheduled job was installed with.",
)
@click.option(
    "--event",
    type=click.Choice((SYNC_HOOK_STOP_EVENT,)),
    default=None,
    hidden=True,
    help="Internal: the hook event when it is not the session start.",
)
@click.pass_context
def router_sync(
    ctx: click.Context,
    hook_mode: bool,
    client: str | None,
    detached_mode: bool,
    scheduled_mode: bool,
    env_file: str | None,
    event: str | None,
) -> None:
    """Keep locally installed Router artifacts fresh.

    --hook is the session-start mode: cooldown-gated, detached, and fail-open.
    """
    if scheduled_mode:
        if env_file:
            router_schedule.load_job_environment(env_file)
        _run_scheduled_sync(ctx)
        return
    if detached_mode:
        # The background half of --hook, off the session-start path, so
        # blocking on the network is fine here. The synchronous cache fetch
        # is what keeps "latest" fresh — and the update notice able to fire —
        # on machines where ramp only ever runs through hooks; the passive
        # daemon-thread check dies with short-lived processes.
        # Under the same lock as the scheduled job, so a session-hook refresh
        # and a scheduled tick never write the agent configs at once.
        # A background run: its refresh never reloads the job or undoes an
        # opt-out. It updates models and repairs missing managed plugin paths.
        os.environ[router_schedule.SCHEDULED_ENV] = "1"
        try:
            with sync_lock() as locked:
                if locked:
                    refresh_version_cache()
                    _refresh_clients(ctx, models_only=True)
        finally:
            os.environ.pop(router_schedule.SCHEDULED_ENV, None)
        return
    if hook_mode:
        _run_hook_sync(client, event)
        return
    raise click.UsageError(
        "Use --hook for session-start sync or 'ramp router refresh'."
    )


@dataclass(frozen=True)
class _SyncConnection:
    """One Router endpoint and key that configured setups use."""

    base_url: str
    api_key: str
    # Control-plane origins whose coding-agent defaults this key's setups
    # apply; empty when none of them reads those defaults.
    settings_origins: frozenset[str] = frozenset()

    @property
    def digest(self) -> str:
        return hashlib.sha256(f"{self.base_url}\n{self.api_key}".encode()).hexdigest()


def _scheduled_sync_connections() -> list[_SyncConnection]:
    """Distinct (base_url, api_key) connections across every configured setup."""
    origins: dict[tuple[str, str], set[str]] = {}
    for client in configured_router_clients():
        path = _client_config_path(client)
        receipt = path.parent / "ramp-router-state.json"
        # The same locks and enrollment rechecks as router_refresh: read
        # unlocked, a concurrent unconfigure could pair a restored
        # pre-Router credential with the Router endpoint it is sent to.
        if client == "hermes":
            transaction = _hermes_config_lock()
        elif client == "conductor":
            transaction = _conductor_settings_lock(path)
        elif client == "antigravity":
            transaction = _antigravity_config_lock(path)
        elif client == "claude-code":
            transaction = claude_code.settings_lock(path)
        elif client == "codex":
            # Codex's writer replaces the endpoint and key separately.
            transaction = codex_config_lock(path)
        else:
            transaction = nullcontext()
        try:
            with transaction:
                if client == "hermes" and not (
                    receipt.exists() and _hermes_receipt_enrolls(receipt)
                ):
                    continue
                if client == "claude-code" and not receipt.exists():
                    continue
                if client == "conductor" and not _conductor_receipt_enrolls(receipt):
                    continue
                if client == "antigravity" and not antigravity.receipt_enrolls(receipt):
                    continue
                base_url = _refresh_router_base_url(client, path)
                connection = origins.setdefault(
                    (base_url.rstrip("/"), _stored_router_api_key(client, path)),
                    set(),
                )
                if client in CODING_AGENT_SETTINGS_HARNESSES:
                    # The origin refresh reads this setup's defaults from.
                    connection.add(_settings_origin(client, path, base_url))
        except click.ClickException:
            continue
    if claude_cowork.state_path().exists():
        try:
            api_key, origin = claude_cowork.configured_router_connection()
            origins.setdefault((f"{origin}/v1".rstrip("/"), api_key), set())
        except click.ClickException:
            pass
    return [
        _SyncConnection(url, key, frozenset(found))
        for (url, key), found in origins.items()
    ]


# Outcomes of one background check of a connection.
_SYNC_OK = "ok"
_SYNC_REVOKED = "revoked"  # 401/403: the key is revoked or no longer active
_SYNC_UNAVAILABLE = "unavailable"  # an outage, timeout, or unreadable answer
_SYNC_UNSUPPORTED = "unsupported"  # an older Router without the endpoint


def _sync_check(
    url: str, api_key: str, read: Callable[[dict], object]
) -> tuple[str, str | None]:
    """One authenticated GET, classified; the value only for _SYNC_OK."""
    try:
        response = httpx.get(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                **_router_telemetry_headers(),
            },
            timeout=5,
        )
    except httpx.HTTPError:
        return _SYNC_UNAVAILABLE, None
    if response.status_code in (401, 403):
        return _SYNC_REVOKED, None
    if response.status_code in (404, 405, 501):
        return _SYNC_UNSUPPORTED, None
    if response.status_code != 200:
        return _SYNC_UNAVAILABLE, None
    try:
        value = read(response.json())
    except (ValueError, AttributeError, KeyError, TypeError):
        return _SYNC_UNAVAILABLE, None
    if not isinstance(value, str) or not value:
        return _SYNC_UNAVAILABLE, None
    return _SYNC_OK, value


def _fetch_sync_version(base_url: str, api_key: str) -> tuple[str, str | None, bool]:
    """Router's opaque version and whether it covers coding-agent settings."""
    includes_settings = False

    def read(body: dict) -> object:
        nonlocal includes_settings
        includes_settings = body.get("includes_coding_agent_settings") is True
        return body.get("version")

    outcome, version = _sync_check(f"{base_url}/client/sync-version", api_key, read)
    return outcome, version, includes_settings


def _fetch_defaults_version(origin: str, api_key: str) -> tuple[str, str | None]:
    """A digest of the coding-agent defaults refresh would apply for this key.

    Older Routers' versions cover model lists only. The effective default for each
    harness also follows workspace settings, workspace model policy, and the
    key's Switchyard configuration, all of which this one response reflects;
    ``switchyard_offered`` starts the one-time Switchyard push.

    The body read here is pinned in ``admin_defaults``, so a refresh in this
    run applies exactly what this digest describes; a failed read pins none.
    """

    def digest(body: object) -> str:
        pinned = admin_defaults.pin(api_key, origin, body)
        if pinned is None:
            raise ValueError("no usable coding-agent settings")
        covered: object = pinned["harnesses"]
        if body.get("switchyard_offered") is True:
            # Only when set, so digests recorded before the field still match.
            covered = {"harnesses": covered, "switchyard_offered": True}
        return hashlib.sha256(json.dumps(covered, sort_keys=True).encode()).hexdigest()[
            :16
        ]

    outcome, value = _sync_check(
        f"{origin}/self-service/coding-agent-settings", api_key, digest
    )
    if outcome != _SYNC_OK:
        admin_defaults.pin(api_key, origin, None)
    if outcome == _SYNC_UNSUPPORTED:
        return _SYNC_OK, "none"  # no defaults to apply on this control plane
    return outcome, value


def _connection_version(
    connection: _SyncConnection, stored: str | None = None
) -> tuple[str, str | None]:
    """The connection's combined version: Router's, then each defaults digest.

    Router's answer alone classifies the connection. A defaults check that
    fails (an outage, a redirect, a 401/403 from the control plane) keeps that
    origin's digest from ``stored``, the version last recorded for this
    connection, so the model lists still sync and a defaults change is caught
    once the control plane answers again. With combined-version coverage, a
    failed read records "?" so the agent keeps checking defaults until recovery.
    Refresh reads those defaults fail-open as well.
    """
    outcome, version, includes_settings = _fetch_sync_version(
        connection.base_url, connection.api_key
    )
    if outcome != _SYNC_OK:
        return outcome, None
    origins = sorted(connection.settings_origins)
    previous = stored.split("|") if stored else []
    if len(previous) != len(origins) + 1:
        # Nothing comparable to keep: "?" makes the next real answer count
        # as a change.
        previous = []
    parts = [version]
    for index, origin in enumerate(origins, start=1):
        outcome, defaults = _fetch_defaults_version(origin, connection.api_key)
        if outcome != _SYNC_OK:
            # The agent may skip defaults polling when Router covers settings.
            # Keep polling after a failed read, even with an unchanged version.
            defaults = previous[index] if previous and not includes_settings else "?"
        parts.append(defaults)
    return _SYNC_OK, "|".join(parts)


def _warn_if_agent_off() -> None:
    """Tell the user when they turned the background agent off; never raises."""
    try:
        if router_schedule.agent_state() == router_schedule.AGENT_DISABLED:
            click.echo(
                "Router setups are not kept fresh in the background: "
                f"{router_schedule.LOGIN_ITEMS_HINT}.",
                err=True,
            )
    except Exception:
        pass


def _write_agent_manifest(
    connections: list[_SyncConnection], renew_at: float | None = None
) -> None:
    """Tell the Ramp Router agent what to check until the next scheduled sync.

    The agent repeats each connection's version requests and compares them
    with the parts recorded here, then runs this sync only on a difference,
    a rejected key, once ``due_at`` (the daily refresh or a due retry) has
    passed, or once Claude Desktop exits with a Cowork pass pending. Never
    raises.
    """
    try:
        if router_schedule.agent_executable() is None:
            return  # the plain scheduled job runs this sync on its own timer
        state = router_schedule.load_state()
        now = time.time()
        full_seconds = router_schedule.FULL_REFRESH_SECONDS
        last = state.get("last_full_refresh")
        retry_after = state.get("retry_after")
        # A Cowork pass waits for Claude Desktop to close. The agent watches
        # these processes and runs this sync once they are gone, rather than
        # polling with a full sync while Desktop stays open for hours. With
        # Desktop closed the pass already ran (and failed) at the start of
        # this sync: it waits for the next one rather than every agent tick.
        cowork_wait_pids = (
            claude_cowork.claude_pids() if state.get("cowork_pending") else []
        )
        if not connections:
            # Cursor-only setups have no refreshable receipts. Stay idle until
            # a configure clears the manifest, with a daily safety recheck.
            due_at = now + full_seconds
        elif isinstance(retry_after, int | float):
            due_at = retry_after
        elif isinstance(last, int | float):
            due_at = last + full_seconds
        else:
            due_at = now
        stored = (
            state.get("versions") if isinstance(state.get("versions"), dict) else {}
        )
        revoked = state.get("revoked") if isinstance(state.get("revoked"), dict) else {}
        entries = []
        for connection in connections:
            origins = sorted(connection.settings_origins)
            previous = stored.get(connection.digest)
            parts = previous.split("|") if isinstance(previous, str) else None
            if parts is not None and len(parts) != len(origins) + 1:
                parts = None  # nothing comparable: any answer counts as a change
            since = revoked.get(connection.digest)
            entries.append(
                {
                    "checks": [
                        {
                            "kind": "sync",
                            "url": f"{connection.base_url}/client/sync-version",
                        },
                        *(
                            {
                                "kind": "defaults",
                                "url": f"{origin}/self-service/coding-agent-settings",
                            }
                            for origin in origins
                        ),
                    ],
                    "headers": {
                        "Authorization": f"Bearer {connection.api_key}",
                        **_router_telemetry_headers(),
                    },
                    "expected": parts,
                    "skip_until": (
                        since + full_seconds if isinstance(since, int | float) else None
                    ),
                }
            )
        if entries and all(
            entry["skip_until"] is not None and entry["skip_until"] > now
            for entry in entries
        ):
            # No connection can be refreshed before its revocation cooldown
            # ends. An overdue daily refresh must not bypass those cooldowns.
            due_at = max(due_at, min(entry["skip_until"] for entry in entries))
        if renew_at is not None:
            due_at = min(due_at, renew_at)
        unsupported_due_at = router_sync_module.cooldown_due_at()
        if isinstance(retry_after, int | float):
            # Rust checks this deadline independently of due_at. An expired
            # legacy cooldown must not bypass Python's failed-refresh backoff.
            unsupported_due_at = max(unsupported_due_at, retry_after)
        router_schedule.write_manifest(
            {
                "version": 1,
                "written_at": now,
                "due_at": due_at,
                "unsupported_due_at": unsupported_due_at,
                "cowork_wait_pids": cowork_wait_pids,
                "connections": entries,
            }
        )
    except Exception as exc:  # the agent falls back to running this sync
        log_failure(f"could not write the Ramp Router agent manifest: {exc!r}")


def _run_scheduled_sync(ctx: click.Context) -> None:
    """The OS-scheduled job: refresh only when Router says the setup changed.

    Cheap in the common case (a small GET or two per Router key, no writes).
    Never raises; failures go to the state-dir log.
    """
    suppress_next_update_notice()
    os.environ[router_schedule.SCHEDULED_ENV] = "1"
    try:
        if os.environ.get(SYNC_OPT_OUT_ENV):
            return
        if not router_schedule.background_enabled():
            # Nothing is written yet, so removing the job from its own tick
            # interrupts nothing.
            router_schedule.remove_after_opt_out()
            return
        from ramp_cli.client.router_user import (  # noqa: PLC0415
            edge_renewal_due,
            renew_edge_access,
            saved_origins,
            selected_origin,
        )

        dues = []
        origins = saved_origins()
        with contextlib.suppress(Exception):
            origins.add(selected_origin(profile=ctx.obj.get("profile")))
        for origin in origins:
            with contextlib.suppress(Exception):
                renew_edge_access(origin)
                due = edge_renewal_due(origin)
                if due is not None:
                    dues.append(max(due, time.time() + 3600))
        renew_at = min(dues, default=None)
        with sync_lock() as locked:
            if not locked:
                return
            # Before the version gate: a dead helper must not wait for Router.
            _reconcile_helper_endpoints()
            connections = _scheduled_sync_connections()
            if not connections:
                if router_repo.cursor_bound():
                    # Nothing to refresh, but Cursor's uploads run in the agent:
                    # re-render it so an updated binary replaces the running one,
                    # as a refresh does for every other setup.
                    router_schedule.install()
                _write_agent_manifest(connections, renew_at)
                return
            state = router_schedule.load_state()
            if state.get("cowork_pending"):
                state = _retry_pending_cowork(state)
            _scheduled_tick(ctx, connections, state)
            _write_agent_manifest(connections, renew_at)
    except Exception as exc:  # fail-open is this mode's contract
        log_failure(f"scheduled sync failed: {exc!r}")
    finally:
        os.environ.pop(router_schedule.SCHEDULED_ENV, None)


def _scheduled_tick(
    ctx: click.Context, connections: list[_SyncConnection], state: dict
) -> None:
    """Check each connection, then refresh at most once.

    - ok: refresh when its version moved since the last refresh.
    - revoked: its setups are left as they are, and the key is not checked
      again for a day, so a dead key never drives hourly retries.
    - unavailable: nothing is decided for it; the next tick checks again,
      so an outage recovers on its own.
    - unsupported (an older Router): the session-hook cooldown paces a refresh.

    The versions seen are stored whether or not the refresh succeeds, so one
    broken setup cannot hold back healthy ones or make every tick refresh
    again. A failed refresh is retried on its own backoff instead (an hour,
    doubling to a day while it keeps failing); a new version still refreshes
    at once. The session-hook cooldown starts only on success.
    """
    now = time.time()
    stored = state.get("versions") if isinstance(state.get("versions"), dict) else {}
    revoked_since = (
        state.get("revoked") if isinstance(state.get("revoked"), dict) else {}
    )
    revoked: dict[str, float] = {}
    versions: dict[str, str] = {}
    skip: set[tuple[str, str]] = set()
    unavailable: set[str] = set()
    retry_connections = state.get("retry_connections")
    # Older state used a global retry; treat it as pending for every connection.
    if isinstance(retry_connections, list):
        pending = {digest for digest in retry_connections if isinstance(digest, str)}
    elif isinstance(state.get("retry_after"), int | float):
        pending = {connection.digest for connection in connections}
    else:
        pending = set()
    reachable_connections: set[str] = set()
    changed = unsupported = reachable = False
    for connection in connections:
        digest = connection.digest
        since = revoked_since.get(digest)
        recent = (
            isinstance(since, int | float)
            and now - since < router_schedule.FULL_REFRESH_SECONDS
        )
        if recent:
            outcome, version = _SYNC_REVOKED, None
        else:
            outcome, version = _connection_version(connection, stored.get(digest))
        if outcome == _SYNC_REVOKED:
            if digest not in revoked_since:
                log_failure(
                    "Router rejected a configured key as revoked or inactive; "
                    "its setups are left as they are until it is replaced"
                )
            revoked[digest] = since if recent else now
            skip.add((connection.base_url, connection.api_key))
        elif outcome == _SYNC_UNAVAILABLE:
            skip.add((connection.base_url, connection.api_key))
            unavailable.add(digest)
        elif outcome == _SYNC_UNSUPPORTED:
            unsupported = reachable = True
            reachable_connections.add(digest)
        else:
            reachable = True
            reachable_connections.add(digest)
            versions[digest] = version
            changed = changed or stored.get(digest) != version
    # Revoked or removed connections cannot be retried. Their revocation
    # cooldown (or a later configure), not the refresh backoff, owns recovery.
    pending &= reachable_connections | unavailable
    updated = dict(state)
    if revoked != revoked_since:
        updated["revoked"] = revoked
    if pending:
        updated["retry_connections"] = sorted(pending)
    else:
        for key in ("retry_connections", "retry_after", "retry_delay"):
            updated.pop(key, None)
    backing_off = router_schedule.retry_pending(updated)
    due = reachable and (
        changed
        or (
            router_schedule.retry_due(updated) and bool(pending & reachable_connections)
        )
        or (
            not backing_off
            and (
                router_schedule.full_refresh_due(state)
                or (unsupported and sync_is_due())
            )
        )
    )
    if not due:
        retry_blocked = router_schedule.retry_due(updated) and bool(
            pending & unavailable
        )
        daily_blocked = (
            bool(unavailable)
            and not backing_off
            and router_schedule.full_refresh_due(updated)
        )
        if retry_blocked or daily_blocked:
            # Neither a due retry nor an overdue daily refresh could run. Keep
            # both on a backoff instead of publishing an expired manifest deadline.
            updated["retry_connections"] = sorted(pending | unavailable)
            updated.update(router_schedule.retry_after_failure(updated, now))
        if updated != state:
            router_schedule.save_state(updated)
        return
    # Keep versions for connections whose check failed this run.
    refreshed: dict = {
        "versions": {**stored, **versions},
        "last_full_refresh": now,
    }
    if revoked:
        refreshed["revoked"] = revoked
    # Unavailable connections missed this refresh even if their version has not
    # changed. Retain their retries independently of success on reachable ones.
    skipped_retries = unavailable
    if skipped_retries:
        refreshed["retry_connections"] = sorted(skipped_retries)
        refreshed.update(
            {
                key: updated[key]
                for key in ("retry_after", "retry_delay")
                if key in updated
            }
            if backing_off
            else router_schedule.retry_after_failure(updated, now)
        )
    try:
        refresh_version_cache()
        with contextlib.redirect_stdout(io.StringIO()):
            results = _refresh_clients(ctx, models_only=True, skip=frozenset(skip))
    except Exception as exc:
        log_failure(f"scheduled refresh failed: {getattr(exc, 'message', exc)!s}")
        refreshed.update(router_schedule.retry_after_failure(updated, now))
        refreshed["retry_connections"] = sorted(skipped_retries | reachable_connections)
        if state.get("cowork_pending"):
            refreshed["cowork_pending"] = True  # the retry runs the Cowork pass
        router_schedule.save_state(refreshed)
        return
    if not _cowork_refreshed(results):
        # Cowork waits for Claude Desktop to close; acknowledging the
        # version now would leave it stale until the daily refresh.
        refreshed["cowork_pending"] = True
    router_schedule.save_state(refreshed)
    touch_cooldown()


def _cowork_refreshed(results: list[dict]) -> bool:
    cowork = next((r for r in results if r.get("client") == COWORK_CLIENT), None)
    return cowork is None or not (
        # A route left unchanged is reported, but models synced; retrying
        # would repeat the same pass until the user reconnects Desktop.
        cowork.get("skipped_while_running") or cowork.get("error")
    )


def _retry_pending_cowork(state: dict) -> dict:
    """Finish a Cowork pass a scheduled refresh skipped, once Desktop is closed."""
    if claude_cowork.claude_is_running():
        return state
    if not _cowork_refreshed(
        [_refresh_cowork_model_selections(models_only=True) or {}]
    ):
        return state
    state = {key: value for key, value in state.items() if key != "cowork_pending"}
    router_schedule.save_state(state)
    return state


def _run_hook_sync(client: str | None, event: str | None = None) -> None:
    """The session-start path: never block, never fail, no model-visible output.

    Plain SessionStart stdout can be injected into the model's context, which
    must never see the update notice lest it run `ramp update` itself. Output
    is therefore emitted only in a host-specific structured envelope consumed
    by user UI. The shutdown update notice is suppressed for the same reason,
    and failures go to the state-dir log. Codex's Stop event runs the same
    path with ``event`` set: it exists to reset the default model, so it
    emits nothing on a channel whose JSON has other meanings.
    """
    suppress_next_update_notice()
    try:
        if os.environ.get(SYNC_OPT_OUT_ENV):
            return
        if client == CODEX_CLIENT_NAME:
            # Every start and every turn end, no cooldown: a local line
            # rewrite that is a no-op unless a session's own pick moved the
            # model, so the next new session starts on the admin default.
            try:
                _apply_codex_admin_default(_codex_config_path())
            except (OSError, click.ClickException, tomllib.TOMLDecodeError) as exc:
                log_failure(f"admin default model reset failed: {exc!r}")
        elif client == "claude-code":
            # The same offline reset for Claude Code's saved model.
            try:
                _apply_claude_code_admin_default(claude_code.settings_path())
            except (OSError, click.ClickException, ValueError) as exc:
                log_failure(f"admin default model reset failed: {exc!r}")
        # claim_sync_slot re-checks dueness and advances the cooldown under
        # an exclusive lock, so concurrent session starts cannot stampede;
        # losers fall through silently. Spawned before the notice because the
        # spawn truncates the log to this run.
        if sync_is_due() and claim_sync_slot():
            spawn_detached_refresh()
        if event is not None:
            return
        # Every session start, fast path included: these are user-only
        # channels reading cached state, so recurring per session is nudging,
        # not context spam, and it stops the moment the install is current.
        _emit_hook_update_notice(client)
    except Exception as exc:  # fail-open is this mode's contract
        log_failure(f"session sync failed: {exc!r}")


def _emit_hook_update_notice(client: str | None) -> None:
    """Surface a pending CLI update to the user, never the model."""
    # Keeps the statusline's pending-update file in step on every session
    # start, so an out-of-band upgrade clears the nudge immediately.
    sync_update_notice_file()
    if not router_settings.harness_widget_enabled():
        return
    notice = update_notice()
    if not notice:
        return
    if client == "opencode":
        # The bundled TUI plugin consumes this envelope directly. Keep its
        # field host-neutral rather than borrowing Codex's hook vocabulary.
        click.echo(json.dumps({"updateNotice": notice}))
        return
    if client != "codex":
        # claude-code emits nothing on any channel: its statusline renders a
        # persistent nudge from the pending-update file instead. An absent
        # --client also withholds — the registered commands always pass it,
        # and guessing a host's output contract risks plain text reaching
        # the model.
        if client is None:
            log_failure("hook invoked without --client; update notice withheld")
        return
    # systemMessage is a SessionStart output field Codex shows to the user —
    # with a "warning:" prefix, so the text must read naturally as one — and
    # never adds to model context. Never additionalContext or plain stdout,
    # which the model would see.
    click.echo(json.dumps({"systemMessage": notice}))


SUBAGENT_TIERS = ("sonnet", "opus", "haiku", "fable")
MINIMUM_TRUTHFUL_CLAUDE_CODE_VERSION = (2, 1, 118)


@router_group.command(
    "subagents", help="Show or set the models Claude Code sub-agents use"
)
@click.option(
    "--sonnet",
    metavar="MODEL",
    help="Model for sonnet-tier sub-agents, the tier Claude Code spawns by default.",
)
@click.option("--opus", metavar="MODEL", help="Model for opus-tier sub-agents.")
@click.option(
    "--haiku",
    metavar="MODEL",
    help="Model for haiku-tier sub-agents and Claude Code's background helpers.",
)
@click.option("--fable", metavar="MODEL", help="Model for fable-tier sub-agents.")
@click.option("--reset", is_flag=True, help="Remove all four tier overrides.")
@click.pass_context
def router_subagents(
    ctx: click.Context,
    sonnet: str | None,
    opus: str | None,
    haiku: str | None,
    fable: str | None,
    reset: bool,
) -> None:
    """Point Claude Code's sub-agent tiers at models Router serves.

    Claude Code dispatches some sub-agents with a tier alias (sonnet, opus,
    haiku, fable) that it resolves to a canonical Anthropic model id unless an
    ANTHROPIC_DEFAULT_<TIER>_MODEL setting names a different model. Router
    writes the matching _MODEL_NAME setting too, so Claude Code reports the
    real model instead of the Anthropic tier whose behavior it is using.
    Changes apply to running sessions.

    MODEL may be an exact id from Claude Code's model list, or any unique
    fragment of an id, request name, or display name.
    """
    # Subagent tiers are edited under Claude Code in the Harnesses tab.
    if not any((sonnet, opus, haiku, fable, reset)) and router_ui.launch(
        ctx, "harnesses"
    ):
        return
    picks = {
        tier: value
        for tier, value in (
            ("sonnet", sonnet),
            ("opus", opus),
            ("haiku", haiku),
            ("fable", fable),
        )
        if value is not None
    }
    if reset and picks:
        raise click.UsageError("--reset cannot be combined with a tier option.")
    path = _client_config_path("claude-code")
    # Read before anything else so an unconfigured setup fails with the state
    # message rather than a credential or network error.
    claude_code.read_state(path)
    if picks:
        _require_truthful_claude_code_model_names()
    # Reset only removes local keys, so it must work exactly when the remote
    # setup is unusable — an expired key or an unreachable Router must not
    # stop someone from clearing overrides that are failing every spawn.
    models: list[RouterModel] = []
    if picks or not reset:
        api_key = _stored_router_api_key("claude-code", path)
        # Tier overrides may point at any callable model, and the labels
        # rendered below must recognize every id a tier could hold, so this
        # fetch ignores the configured picker view and asks for the exhaustive
        # one. The compact view can omit callable models (the GPT tiers, which
        # duplicate Claude Code's own tier rows); resolving against it would
        # reject those ids as not found and mislabel existing overrides as no
        # longer served.
        models = _fetch_models(
            api_key,
            claude_code_view=True,
            model_view="all",
            base_url=_configured_claude_code_router_url(path),
        )
    models_by_id = {model.id: model for model in models}

    if picks or reset:
        tiers: dict[str, str | None] = (
            dict.fromkeys(SUBAGENT_TIERS)
            if reset
            else {
                tier: _resolve_subagent_model(value, models, f"--{tier}")
                for tier, value in picks.items()
            }
        )
        settings = _write_subagent_tiers(path, tiers, models)
    else:
        settings = claude_code.read_settings(path)

    environment = settings.get("env")
    environment = environment if isinstance(environment, dict) else {}
    tiers_payload: dict[str, dict] = {}
    for tier in SUBAGENT_TIERS:
        value = environment.get(claude_code.SUBAGENT_TIER_ENV_KEYS[tier])
        entry: dict = {"model": value}
        if value in models_by_id:
            entry["display_name"] = models_by_id[value].metadata.display_name
        elif value is not None:
            # A model this Router no longer lists still dispatches nothing, so
            # saying so beats letting sub-agents fail with model_not_found.
            entry["served"] = False
        tiers_payload[tier] = entry

    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    if fmt == "json":
        print_agent_json(
            {"config_path": str(path), "tiers": tiers_payload}, pagination=None
        )
        return
    for tier in SUBAGENT_TIERS:
        entry = tiers_payload[tier]
        if entry["model"] is None:
            rendered = (
                "not set — Claude Code uses its Anthropic default, "
                "which this Router does not serve"
            )
        elif "display_name" in entry:
            rendered = f"{entry['display_name']} ({entry['model']})"
        else:
            rendered = f"{entry['model']} — no longer served by this Router"
        click.echo(f"{tier:<7} {rendered}")
    if not picks and not reset:
        click.echo(
            "Set with: ramp router subagents --sonnet MODEL "
            "[--opus MODEL] [--haiku MODEL] [--fable MODEL]"
        )


def _write_subagent_tiers(
    path: Path,
    tiers: dict[str, str | None],
    models: list[RouterModel],
) -> dict:
    """Apply tier overrides to the settings and state documents, atomically.

    Everything from reading the documents to writing them happens under the
    settings lock: both files are rewritten whole, so a concurrent update
    working from its own snapshot would otherwise be silently dropped by
    whichever write lands last, and the state receipt could end up describing
    the other update.
    """
    with claude_code.settings_lock(path):
        state = claude_code.read_state(path)
        settings = claude_code.read_settings(path)
        display_names = _subagent_tier_metadata(tiers, models)
        updated, new_state = claude_code.plan_subagent_update(
            settings,
            path,
            state,
            tiers,
            display_names=display_names,
            automatic_tiers=set(),
        )
        state_path = claude_code.state_path(path)
        # State first, so a successful settings write is always paired with
        # the managed values needed to undo it.
        try:
            _write_private_file(state_path, json.dumps(new_state, indent=2) + "\n")
        except OSError as exc:
            raise click.ClickException(
                f"Could not save Claude Code setup state to {state_path}: {exc}"
            ) from None
        try:
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
        except OSError as exc:
            _restore_private_file(state_path, json.dumps(state, indent=2) + "\n")
            raise click.ClickException(
                f"Could not update Claude Code settings {path}: {exc}"
            ) from None
    return updated


def _write_claude_model_view(path: Path, view: str) -> None:
    """Update Claude's model projection and prevent stale entitlement refreshes."""
    picker_options = None
    if _claude_code_supports_model_picker():
        # Pair the saved key with its saved deployment, never a shell override.
        # Keep the snapshot consistent with concurrent CLI connection changes.
        with claude_code.settings_lock(path):
            api_key = _stored_router_api_key("claude-code", path)
            base_url = _stored_router_base_url("claude-code", path)
            if base_url is None:
                raise click.ClickException(
                    "Could not read the saved Claude Code Router endpoint. "
                    "Run 'ramp router configure claude-code' to repair it."
                )
        models = _fetch_models(
            api_key, claude_code_view=True, model_view=view, base_url=base_url
        )
        picker_options = _claude_code_picker_lineup(models)
    with claude_code.settings_lock(path):
        state = claude_code.read_state(path)
        if picker_options is not None and (
            _stored_router_api_key("claude-code", path) != api_key
            or _stored_router_base_url("claude-code", path) != base_url
        ):
            raise click.ClickException(
                "The Claude Code connection changed during the update. Reload before saving."
            )
        original_state = state
        settings = claude_code.read_settings(path)
        settings, state = claude_code.plan_automatic_subagent_cleanup(
            settings, path, state
        )
        updated, new_state = claude_code.plan_model_view_update(
            settings, path, state, view
        )
        if picker_options is not None:
            updated, new_state = claude_code.plan_model_picker_update(
                updated, new_state, picker_options
            )
        overlay = _prepare_claude_original_settings(path, new_state)
        state_path = claude_code.state_path(path)
        try:
            _write_private_file(state_path, json.dumps(new_state, indent=2) + "\n")
        except OSError as exc:
            raise click.ClickException(
                f"Could not save Claude Code setup state to {state_path}: {exc}"
            ) from None
        try:
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
        except OSError as exc:
            _restore_private_file(
                state_path, json.dumps(original_state, indent=2) + "\n"
            )
            raise click.ClickException(
                f"Could not update Claude Code settings {path}: {exc}"
            ) from None
        _save_claude_original_settings(*overlay)


def _subagent_tier_metadata(
    tiers: dict[str, str | None],
    models: list[RouterModel],
) -> dict[str, str]:
    """Return truthful display names for every selected Router model."""
    models_by_id = {model.id: model for model in models}
    return {
        tier: models_by_id[model].metadata.display_name
        for tier, model in tiers.items()
        if model in models_by_id
    }


def _resolve_subagent_model(value: str, models: list[RouterModel], flag: str) -> str:
    """Resolve what the user typed to one id from Claude Code's model view.

    An exact id wins, then an exact request or display name, then a unique
    case-insensitive fragment of any of the three. Ambiguity is an error
    rather than a guess: sub-agents will quietly run whatever this resolves
    to, so a wrong pick costs real money without being seen.
    """
    if value in {model.id for model in models}:
        return value
    named = sorted(
        {
            model.id
            for model in models
            if value in (model.metadata.request_name, model.metadata.display_name)
        }
    )
    if len(named) == 1:
        return named[0]
    needle = value.lower()
    matches = named or sorted(
        {
            model.id
            for model in models
            if needle in model.id.lower()
            or needle in model.metadata.request_name.lower()
            or needle in model.metadata.display_name.lower()
        }
    )
    if len(matches) == 1:
        return matches[0]
    if matches:
        raise click.BadParameter(
            f"{value!r} matches several models: {', '.join(matches)}. "
            "Use the exact id.",
            param_hint=flag,
        )
    raise click.BadParameter(
        f"{value!r} does not match a model this Router serves.", param_hint=flag
    )


# CLI strategy names, in the order the web strategies page presents them,
# mapped to the field the Router strategy-settings API stores each one under.
# Only these two are manageable over an API key; Shadow models stay
# browser-only because enabling them requires the content-recording consent
# flow that only the web app presents.
STRATEGY_SETTINGS = {
    "cost-efficient-routing": "allow_flex_tier_default",
    "switchyard-routing": "switchyard_routing_enabled",
}
STRATEGY_TITLES = {
    "cost-efficient-routing": "Cost-efficient routing",
    "switchyard-routing": "NVIDIA NeMo Switchyard",
}
SWITCHYARD_STRATEGY = "switchyard-routing"
SWITCHYARD_SENSITIVITY_NAMES = ("aggressive", "balanced", "conservative", "strict")
# Picker labels: only the two extremes explain themselves; the mechanics
# (picker mode, confidence threshold) stay out of the UI and remain available
# in the JSON output for scripts.
SWITCHYARD_SENSITIVITY_TITLES = {
    "aggressive": "aggressive (favors efficient model)",
    "balanced": "balanced",
    "conservative": "conservative",
    "strict": "strict (favors frontier model)",
}
# Distinguishes "no config change requested" from an explicit null config,
# which resets Switchyard to the Router defaults.
_NO_SWITCHYARD_CONFIG_CHANGE = object()


@router_group.group(
    "strategies",
    invoke_without_command=True,
    help=(
        "Create, edit, and assign Ramp Router routing strategies; run without a "
        "subcommand to edit interactively. Human-readable output uses your "
        "'ramp router login' account. Machine-readable listings keep stored-key "
        "settings unless --account is selected. --api-key selects key settings."
    ),
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key naming the account to manage. Defaults to the "
        "key stored by 'ramp router configure'."
    ),
)
@click.option(
    "--account",
    is_flag=True,
    help="Use the Router login account's strategies instead of an API key's.",
)
@click.pass_context
def router_strategy_group(
    ctx: click.Context, api_key: str | None, account: bool
) -> None:
    # Subcommands resolve their own --api-key; keep a group-level value so
    # 'ramp router strategies --api-key KEY enable ...' acts on KEY's account
    # instead of silently falling back to a stored key.
    ctx.obj["strategies_api_key"] = api_key
    ctx.obj["strategies_account"] = account
    if account and api_key is not None:
        raise click.UsageError("--account cannot be combined with --api-key.")
    if account and ctx.invoked_subcommand in ("enable", "disable"):
        raise click.UsageError(
            "--account is not supported by enable/disable; use strategies edit."
        )
    ctx.obj["strategies_api_key_from_flag"] = (
        ctx.get_parameter_source("api_key") == ParameterSource.COMMANDLINE
    )
    if ctx.invoked_subcommand is not None:
        return
    if router_ui.launch(ctx, "legacy" if api_key else "strategies", api_key=api_key):
        return
    if api_key is None and use_account_strategies(ctx):
        run_user_strategies(ctx, style=_picker_style(), pointer=_PICKER_POINTER)
        return
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    key = _resolve_strategy_api_key(ctx, api_key, fmt)
    payload = _strategy_settings_request(key)
    if not _can_prompt(ctx, fmt):
        # Without a terminal to toggle on, the bare command still answers the
        # question it was asked: what is the current configuration?
        _print_strategy_settings(fmt, payload)
        return
    _toggle_strategies_interactively(key, payload)


register_user_strategy_commands(
    router_strategy_group, picker_style=_picker_style, picker_pointer=_PICKER_POINTER
)


def _toggle_strategies_interactively(key: str, payload: dict) -> None:
    """Offer every strategy with its current state and apply what changed."""
    settings = _strategy_states(payload)
    selected = questionary.checkbox(
        "Toggle Ramp Router routing strategies",
        choices=[
            questionary.Choice(
                title=STRATEGY_TITLES[name],
                value=name,
                checked=enabled,
            )
            for name, enabled in settings.items()
        ],
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(space to toggle, enter to apply)",
    ).ask()
    if selected is None:
        raise click.Abort()
    desired = {name: name in selected for name in settings}
    changes: dict[str, object] = {
        STRATEGY_SETTINGS[name]: enabled
        for name, enabled in desired.items()
        if enabled != settings[name]
    }
    if not changes:
        click.echo("No strategy changes.")
        return
    switchyard = payload.get("switchyard")
    configure_switchyard = (
        desired[SWITCHYARD_STRATEGY]
        and not settings[SWITCHYARD_STRATEGY]
        and isinstance(switchyard, dict)
    )
    if configure_switchyard:
        changes["switchyard_config"] = _pick_switchyard_config(switchyard)
    updated_payload = _strategy_settings_request(key, changes)
    updated = _strategy_states(updated_payload)
    withheld = []
    for name, enabled in desired.items():
        if enabled == settings[name]:
            continue
        if updated[name] != enabled:
            withheld.append(name)
            continue
        verb = "Enabled" if enabled else "Disabled"
        click.echo(f"{verb} {STRATEGY_TITLES[name]}.")
    if configure_switchyard and SWITCHYARD_STRATEGY not in withheld:
        updated_switchyard = updated_payload.get("switchyard")
        if isinstance(updated_switchyard, dict):
            click.echo(f"Switchyard: {_switchyard_summary(updated_switchyard)}")
    if withheld:
        raise click.ClickException(
            _withheld_strategy_message(withheld, desired[withheld[0]])
        )


def _switchyard_model_display_name(switchyard: dict, model_id: str) -> str:
    for option in switchyard.get("efficient_models") or []:
        if isinstance(option, dict) and option.get("id") == model_id:
            return str(option.get("display_name") or model_id)
    # A stored model outside the offered list has no display name to show;
    # drop the provider prefix so the raw catalog id reads as a model name.
    _, _, provider_model = model_id.partition(":")
    return provider_model or model_id


def _switchyard_summary(switchyard: dict) -> str:
    """One line saying what Switchyard would do right now."""
    config = switchyard.get("config") or {}
    defaults = switchyard.get("defaults") or {}
    stored = any(value is not None for value in config.values())
    model_id = config.get("efficient_model")
    if model_id:
        model_text = _switchyard_model_display_name(switchyard, model_id)
    else:
        default_model = str(defaults.get("efficient_model") or "")
        model_text = (
            f"{_switchyard_model_display_name(switchyard, default_model)} (default)"
        )
    if config.get("effort"):
        thinking_text = str(config["effort"])
    elif stored or not defaults.get("effort"):
        # A stored config carries a thinking override only through its own
        # effort field, so an absent one means the model's own settings.
        thinking_text = "model's own"
    else:
        thinking_text = f"{defaults['effort']} (default)"
    if config.get("sensitivity_config_name"):
        sensitivity_text = str(config["sensitivity_config_name"])
    elif (
        config.get("picker") is not None
        or config.get("confidence_threshold") is not None
    ):
        sensitivity_text = "custom"
    else:
        sensitivity_text = (
            f"{defaults.get('sensitivity_config_name', 'balanced')} (default)"
        )
    return f"model: {model_text} · thinking: {thinking_text} · sensitivity: {sensitivity_text}"


def _pick_switchyard_config(switchyard: dict) -> dict | None:
    """Ask how Switchyard should route; ``None`` means the Router defaults."""
    defaults = switchyard.get("defaults") or {}
    config = switchyard.get("config") or {}
    default_model = _switchyard_model_display_name(
        switchyard, str(defaults.get("efficient_model") or "")
    )
    default_thinking = defaults.get("effort") or "model's own"
    default_summary = (
        f"{default_model} model, {default_thinking} thinking, "
        f"{defaults.get('sensitivity_config_name', 'balanced')} sensitivity"
    )
    choice = questionary.select(
        "How should NVIDIA NeMo Switchyard route?",
        choices=[
            questionary.Choice(title=f"Default — {default_summary}", value="default"),
            questionary.Choice(
                title="Custom — choose the model, thinking, and sensitivity",
                value="custom",
            ),
        ],
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if choice is None:
        raise click.Abort()
    if choice == "default":
        # An explicit null resets any stored overrides so "Default" always
        # means exactly what the Router defaults to.
        return None
    model_id = _pick_switchyard_model(switchyard, config, defaults)
    return {
        "efficient_model": model_id,
        "effort": _pick_switchyard_thinking(switchyard, model_id, config),
        "sensitivity_config_name": _pick_switchyard_sensitivity(switchyard, config),
    }


def _pick_switchyard_model(switchyard: dict, config: dict, defaults: dict) -> str:
    options = [
        option
        for option in switchyard.get("efficient_models") or []
        if isinstance(option, dict) and option.get("id")
    ]
    if not options:
        raise click.ClickException(
            "Ramp Router did not offer any Switchyard models. Please try again."
        )
    default_id = defaults.get("efficient_model")
    current = config.get("efficient_model") or default_id
    choices = [
        questionary.Choice(
            title=(
                f"{_switchyard_model_display_name(switchyard, option['id'])}"
                + (" — default" if option["id"] == default_id else "")
            ),
            value=option["id"],
        )
        for option in options
    ]
    selected = questionary.select(
        "Which efficient model should Switchyard route to?",
        choices=choices,
        default=current if any(option["id"] == current for option in options) else None,
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if selected is None:
        raise click.Abort()
    return selected


def _pick_switchyard_thinking(
    switchyard: dict, model_id: str, config: dict
) -> str | None:
    efforts: list[str] = []
    for option in switchyard.get("efficient_models") or []:
        if isinstance(option, dict) and option.get("id") == model_id:
            efforts = [
                effort
                for effort in option.get("efforts") or []
                if isinstance(effort, str)
            ]
            break
    if not efforts:
        # A model that advertises no thinking efforts has nothing to choose;
        # asking would only offer the no-override entry.
        return None
    # "" stands in for no override because a cancelled prompt already
    # answers None.
    choices = [
        questionary.Choice(
            title="Model's own settings (no thinking override)", value=""
        )
    ]
    choices += [questionary.Choice(title=effort, value=effort) for effort in efforts]
    current = (
        config.get("effort") if config.get("efficient_model") == model_id else None
    )
    selected = questionary.select(
        "How much should the efficient model think?",
        choices=choices,
        default=current if current in efforts else "",
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if selected is None:
        raise click.Abort()
    return selected or None


def _pick_switchyard_sensitivity(switchyard: dict, config: dict) -> str:
    presets = [
        preset
        for preset in switchyard.get("sensitivity_configs") or []
        if isinstance(preset, dict) and preset.get("name")
    ]
    if not presets:
        raise click.ClickException(
            "Ramp Router did not offer any Switchyard sensitivity presets. Please try again."
        )
    choices = [
        questionary.Choice(
            title=SWITCHYARD_SENSITIVITY_TITLES.get(
                preset["name"], str(preset["name"])
            ),
            value=preset["name"],
        )
        for preset in presets
    ]
    # A retained custom sensitivity stays preselected so re-enabling and
    # accepting the prompts never silently rewrites it; balanced is the
    # recommended starting point otherwise.
    default = next(
        (
            name
            for name in (config.get("sensitivity_config_name"), "balanced")
            if any(preset["name"] == name for preset in presets)
        ),
        None,
    )
    selected = questionary.select(
        "How sensitive should escalation between the tiers be?",
        choices=choices,
        default=default,
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if selected is None:
        raise click.Abort()
    return selected


def _resolve_strategy_api_key(ctx: click.Context, api_key: str | None, fmt: str) -> str:
    """Choose the credential a strategy command should act for.

    Strategy settings belong to the key's owning account, so the stored
    receipt credentials are reused rather than asking the browser for a new
    key: creating a key is never required just to flip a setting.
    """
    if api_key is None:
        api_key = ctx.obj.get("strategies_api_key")
    elif (
        ctx.obj.get("strategies_api_key_from_flag")
        and ctx.obj.get("strategies_api_key") is not None
        and ctx.get_parameter_source("api_key") != ParameterSource.COMMANDLINE
    ):
        # The subcommand option also binds the env var, so an environment
        # value would otherwise beat an explicit group-level --api-key.
        api_key = ctx.obj["strategies_api_key"]
    if api_key is not None:
        key = api_key.strip()
        if not key:
            # Fall through to a stored key here and an unset shell variable
            # would silently change a different account's strategies.
            raise click.ClickException(
                "The provided Ramp Router API key is empty. Pass a real key "
                f"with --api-key, or unset {CONFIGURE_KEY_ENV} to use the "
                "key stored by 'ramp router configure'."
            )
        return key
    credentials = _stored_router_api_key_choices()
    if not credentials:
        raise click.ClickException(
            "No Ramp Router API key found for this Router. Run "
            "'ramp router configure' first, or pass --api-key "
            f"(set {CONFIGURE_KEY_ENV} to keep it out of shell history)."
        )
    if len(credentials) == 1:
        return credentials[0][0]
    if _can_prompt(ctx, fmt):
        choices = [
            questionary.Choice(
                title=(
                    "Key used by "
                    f"{_human_join([AGENT_NAMES[item] for item in clients])}"
                ),
                value=index,
            )
            for index, (_, clients) in enumerate(credentials)
        ]
        selected = questionary.select(
            "Which Ramp Router API key's account should this change?",
            choices=choices,
            style=_picker_style(),
            pointer=_PICKER_POINTER,
            instruction="(enter to confirm)",
        ).ask()
        if selected is None:
            raise click.Abort()
        return credentials[selected][0]
    raise click.ClickException(
        "Multiple Ramp Router API keys are configured. Pass --api-key "
        f"(or set {CONFIGURE_KEY_ENV}) to choose the account to change."
    )


def _router_key_origin(base_url: str | None) -> str:
    """The Router origin serving API-key-authenticated reads for ``base_url``."""
    if base_url is None:
        return _statusline_origin()
    return KNOWN_DEPLOYMENT_UI_URLS.get(
        base_url.rstrip("/"), base_url.rstrip("/").removesuffix("/v1")
    )


def _router_key_request(
    api_key: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, object] | None = None,
    base_url: str | None = None,
    errors: dict[int, str] | None = None,
) -> object:
    """Call a Router endpoint authenticated by the API key itself.

    These live on the same origin and API-key surface as the status line's
    session-usage reads. ``errors`` overrides the message for a status code.
    """
    url = f"{_router_key_origin(base_url)}/session-usage/{path}"
    headers = {"Authorization": f"Bearer {api_key}", **_router_telemetry_headers()}
    try:
        if method == "GET":
            response = httpx.get(url, headers=headers, timeout=10)
        else:
            send = {"PATCH": httpx.patch, "PUT": httpx.put}[method]
            response = send(url, headers=headers, json=body, timeout=10)
        response.raise_for_status()
        return response.json()
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if errors and status in errors:
            raise click.ClickException(errors[status]) from None
        if status in (401, 403):
            raise click.ClickException(
                "That API key wasn't accepted by Ramp Router. "
                f"Create or copy a key at {router_ui_url()} and try again."
            ) from None
        if status == 404:
            raise click.ClickException(
                "This Ramp Router doesn't support strategy management yet. "
                f"Manage strategies at {router_ui_url()}/strategies instead."
            ) from None
        if status == 422:
            # Config validation errors name the exact problem (unknown model,
            # effort the model does not advertise); surface that instead of a
            # generic retry hint.
            detail = None
            try:
                payload = exc.response.json()
                if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                    detail = payload["error"].get("message")
            except ValueError:
                detail = None
            raise click.ClickException(
                detail
                if isinstance(detail, str) and detail
                else "Ramp Router rejected the strategy request. Please try again."
            ) from None
        raise click.ClickException(
            "Ramp Router couldn't process the strategy request "
            f"(HTTP {status}). Please try again."
        ) from None
    except (httpx.HTTPError, ValueError):
        raise click.ClickException(
            "We couldn't reach Ramp Router. Check your connection and try again."
        ) from None


def _strategy_settings_request(
    api_key: str,
    changes: dict[str, object] | None = None,
    *,
    base_url: str | None = None,
) -> dict:
    """Read or update the key owner's strategy settings on Router.

    Returns the full strategies payload with the toggle fields validated.
    """
    payload = _router_key_request(
        api_key,
        "strategies",
        method="GET" if changes is None else "PATCH",
        body=changes,
        base_url=base_url,
    )
    if not isinstance(payload, dict) or any(
        not isinstance(payload.get(field), bool) for field in STRATEGY_SETTINGS.values()
    ):
        raise click.ClickException(
            "Ramp Router returned an unexpected strategies response. Please try again."
        )
    return payload


# Harnesses Router's coding-agent settings describe, and so the ones the
# one-time Switchyard push reaches. Hermes has no entry in Router's
# CodingHarness enum, so it never fetches these and stays on the
# `configure model` path for Switchyard.
CODING_AGENT_SETTINGS_HARNESSES = ("claude-code", "codex", "opencode", "pi")
# Router's request name for its Switchyard virtual model in every /v1/models
# projection. The id differs: `switchyard` in the generic view and Codex's
# catalog, a Claude-shaped alias in Claude Code's.
SWITCHYARD_REQUEST_NAME = "switchyard"
# Router's marker on Claude Code ids for models with a 1M-token window.
CLAUDE_ONE_MILLION_SUFFIX = "[1m]"


def _coding_agent_settings(
    api_key: str, *, origin: str, timeout: float = 10
) -> dict | None:
    """This key's per-harness coding-agent settings, or None when unavailable.

    ``origin`` is the control-plane host a setup already sends its
    session-usage calls to (see ``_settings_origin``), so the saved key goes
    nowhere new. Fail-open: older Routers (404), revoked business access,
    and network errors all read as None. The response is cached per key and
    origin for a short while (see ``admin_defaults``), so the Switchyard
    push and the admin default read in one run share a single request.
    """
    return admin_defaults.coding_agent_settings(api_key, origin, timeout=timeout)


def _settings_origin(client: str, path: Path | None, base_url: str | None) -> str:
    """The origin a connected harness's coding-agent settings are read from.

    The setup records where its session-usage calls go (the dashboard origin
    configure was given), which on a split deployment is not the data-plane
    host minus /v1; fall back to deriving it only when nothing is recorded.
    """
    return _stored_usage_origin(client, path) or _router_key_origin(base_url)


def _switchyard_push_path() -> Path:
    return config_dir() / "router-switchyard-push.json"


def _legacy_switchyard_defaults_path() -> Path:
    # Written by CLIs that applied Router's per-key Switchyard selection on
    # every refresh. A key recorded there was already moved to Switchyard.
    return config_dir() / "router-switchyard-defaults.json"


def _switchyard_push_token(api_key: str, base_url: str | None) -> str:
    """Names one Router endpoint and credential without storing either."""
    return hashlib.sha256(
        f"{api_key}\0{_router_key_origin(base_url)}".encode()
    ).hexdigest()


def _read_switchyard_pushes() -> dict:
    """The endpoint and credential pairs the one-time push already ran for."""
    return _read_state_file(_switchyard_push_path())


def _switchyard_model_id(models: list[RouterModel]) -> str | None:
    """The id this harness's model list serves Switchyard under, if any."""
    return next(
        (
            model.id
            for model in models
            if model.metadata.request_name == SWITCHYARD_REQUEST_NAME
        ),
        None,
    )


def _edit_switchyard_pushes(edit: Callable[[dict], object]) -> object | None:
    """Apply ``edit`` to the push records under their lock; None if unsaved.

    ``edit`` changes the map in place and returns its result; returning
    None skips the write. A configure and a detached session-start refresh
    can race, so every read-modify-write shares the lock.
    """
    path = _switchyard_push_path()
    try:
        with claude_code.advisory_lock(path.parent / ".router-switchyard-push.lock"):
            pushes = _read_switchyard_pushes()
            result = edit(pushes)
            if result is not None:
                _write_private_file(path, json.dumps(pushes, indent=2) + "\n")
            return result
    except OSError as exc:
        log_failure(f"could not save {path}: {exc!r}")
        return None


# A harness's part in a push: still owed it, or done with it (pushed, being
# pushed, or skipped for good).
_SWITCHYARD_OWED = "owed"
_SWITCHYARD_DONE = "done"


def _switchyard_push_state(entry: object, client: str) -> str:
    harnesses = entry.get("harnesses") if isinstance(entry, dict) else None
    if isinstance(harnesses, dict) and harnesses.get(client) == _SWITCHYARD_OWED:
        return _SWITCHYARD_OWED
    return _SWITCHYARD_DONE


def _set_switchyard_push_state(
    token: str, client: str, state: str, *, expect: str
) -> bool:
    """Move one harness from ``expect`` to ``state``; report whether it moved."""

    def update(pushes: dict) -> bool | None:
        entry = pushes.get(token)
        if not isinstance(entry, dict):
            return None
        harnesses = entry.get("harnesses")
        if not isinstance(harnesses, dict):
            return None
        if _switchyard_push_state(entry, client) != expect:
            return None
        pushes[token] = {**entry, "harnesses": {**harnesses, client: state}}
        return True

    return _edit_switchyard_pushes(update) is True


def _claim_switchyard_push(
    token: str, client: str, *, owed: set[str], skipped: set[str]
) -> bool:
    """Take one harness's part of the one-time push for a token.

    Each Router endpoint and credential gets one push. The first claim
    records it, owing it to every harness configured at that moment
    (``owed``) except those already passed over for good (``skipped``);
    one connected later is not pushed at all. A claim marks the harness
    done before it changes, and only one run can make that move, so a
    push is never repeated over whatever the user picked since: not by a
    later refresh, not by one running alongside, and not when recording the
    outcome fails. A write known not to have landed hands the part back
    (see ``_release_switchyard_push``). No record, no push.
    """
    legacy = _read_state_file(_legacy_switchyard_defaults_path())

    def claim(pushes: dict) -> bool | None:
        entry = pushes.get(token)
        if entry is None:
            if token in legacy:
                return None
            entry = {
                "pushed_at": int(time.time()),
                "harnesses": {
                    name: _SWITCHYARD_DONE if name in skipped else _SWITCHYARD_OWED
                    for name in {*owed, client}
                },
            }
        elif _switchyard_push_state(entry, client) != _SWITCHYARD_OWED:
            return None
        pushes[token] = {
            **entry,
            "harnesses": {**entry["harnesses"], client: _SWITCHYARD_DONE},
        }
        return True

    return _edit_switchyard_pushes(claim) is True


def _release_switchyard_push(token: str, client: str) -> None:
    """Owe the push to a harness again after a write that did not land."""
    _set_switchyard_push_state(token, client, _SWITCHYARD_OWED, expect=_SWITCHYARD_DONE)


def _skip_switchyard_push(token: str, client: str) -> None:
    """Pass over a harness for good: the push is not one it can take."""
    _set_switchyard_push_state(token, client, _SWITCHYARD_DONE, expect=_SWITCHYARD_OWED)


class _SwitchyardPush:
    """The one-time Switchyard push across the harnesses of one configure or refresh.

    When Router reports ``switchyard_offered`` for a key, every configured
    harness that lists Switchyard gets it as its saved model, once per
    Router endpoint and credential; a harness whose write did not land (or
    that was not reached) is retried by later runs until it takes the push.
    Afterwards the user's own choices stand: nothing re-applies Switchyard,
    and Router no longer names it as a per-session default. Workspace
    defaults keep their own lifecycle in the harness integrations, so on a
    harness with one the org default still starts each new session.
    """

    def __init__(self, clients: Iterable[str]) -> None:
        # The harnesses a push started now is owed to.
        self._owed = {
            client for client in clients if client in CODING_AGENT_SETTINGS_HARNESSES
        }
        # token -> harnesses this run passed over for good.
        self._skipped: dict[str, set[str]] = {}
        # (token, client, model) of the push handed out and not yet settled.
        self._in_flight: tuple[str, str, str] | None = None

    def plan(
        self,
        client: str,
        api_key: str,
        base_url: str | None,
        *,
        origin: str,
        models: list[RouterModel],
    ) -> str | None:
        """The Switchyard id to save for this harness now, or None to leave it."""
        if client not in CODING_AGENT_SETTINGS_HARNESSES:
            return None
        if not admin_defaults.switchyard_offered(api_key, origin):
            return None
        token = _switchyard_push_token(api_key, base_url)
        # Router offers Switchyard only when the key can reach it; a harness
        # whose list lacks it (a BYOK-only capable model, say) is passed
        # over, as are Codex and Claude Code under an org default: each has
        # one model setting, which its hooks keep on that default for every
        # new session.
        model = _switchyard_model_id(models)
        if model is None or (
            client in (CODEX_CLIENT_NAME, "claude-code")
            and admin_defaults.admin_default_model(client, api_key, origin) is not None
        ):
            self._skipped.setdefault(token, set()).add(client)
            _skip_switchyard_push(token, client)
            return None
        if not _claim_switchyard_push(
            token, client, owed=self._owed, skipped=self._skipped.get(token, set())
        ):
            return None
        self._in_flight = (token, client, model)
        return model

    def settle(self, *, written: bool) -> None:
        """Record the outcome of the harness write that carried the push, if any.

        Called right after the write, before any other harness is touched.
        The claim already counts the harness as done; only a write known not
        to have landed owes it the push again. A failed write still took the
        push when the model itself landed: a setup spanning several files
        (OpenCode's config and its terminal settings) can fail after the
        model was written, and a later pick must not be pushed over.
        """
        if self._in_flight is None:
            return
        token, client, model = self._in_flight
        self._in_flight = None
        if not written and not _holds_model(client, model):
            _release_switchyard_push(token, client)

    def finish(self) -> None:
        """Settle a push an interrupt left in flight."""
        self.settle(written=False)


def _follow_switchyard_rename(
    selected: str | None, models: list[RouterModel]
) -> str | None:
    """A saved Switchyard id Router has since renamed, mapped to today's id.

    Claude Code's Switchyard alias carries the "[1m]" suffix only while the
    capable model has a 1M-token window, so changing the capable model
    renames it. A harness on Switchyard stays on it, rather than falling
    back to the default the way a vanished model does.
    """
    if selected is None or any(model.id == selected for model in models):
        return selected
    current = _switchyard_model_id(models)
    if current is None:
        return selected
    suffix = CLAUDE_ONE_MILLION_SUFFIX
    if selected.removesuffix(suffix) == current.removesuffix(suffix):
        return current
    return selected


def _holds_model(client: str, model: str) -> bool:
    try:
        return _configured_model(client, _client_config_path(client)) == model
    except (click.ClickException, OSError, UnicodeError, ValueError):
        return False


def _switchyard_push_notice(client: str, model: str) -> str:
    return (
        f"Switched {CLIENT_NAMES[client]} to {model}: Switchyard is now a model "
        "you select instead of a strategy toggle. This happens once; choose "
        f"another with 'ramp router configure model {_command_name(client)} "
        "--model MODEL'."
    )


_KEY_PROFILES_UNAVAILABLE = (
    "Named routing strategies aren't available for this key's account yet."
)


def _key_routing_profiles(api_key: str, *, base_url: str | None = None) -> list[dict]:
    """The key owner's named strategies, default first, marking the key's own."""
    payload = _router_key_request(
        api_key,
        "routing-profiles",
        base_url=base_url,
        errors={403: _KEY_PROFILES_UNAVAILABLE, 404: _KEY_PROFILES_UNAVAILABLE},
    )
    profiles = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(profiles, list) or any(
        not isinstance(profile, dict)
        or not isinstance(profile.get("name"), str)
        or not isinstance(profile.get("is_current"), bool)
        for profile in profiles
    ):
        raise click.ClickException(
            "Ramp Router returned an unexpected strategies response. Please try again."
        )
    return profiles


def _select_key_routing_profile(
    api_key: str, name: str, *, base_url: str | None = None
) -> dict:
    """Route the calling key by the owner's strategy of that name."""
    payload = _router_key_request(
        api_key,
        "routing-profile",
        method="PUT",
        body={"name": name},
        base_url=base_url,
        errors={
            403: _KEY_PROFILES_UNAVAILABLE,
            404: f"No routing strategy named {name!r} exists anymore. Reload and choose again.",
            409: "A workspace admin manages this key's routing strategy.",
        },
    )
    if not isinstance(payload, dict):
        raise click.ClickException(
            "Ramp Router returned an unexpected strategies response. Please try again."
        )
    return payload


def _strategy_states(payload: dict) -> dict[str, bool]:
    return {name: payload[field] for name, field in STRATEGY_SETTINGS.items()}


def _print_strategy_settings(fmt: str, payload: dict) -> None:
    settings = _strategy_states(payload)
    switchyard = payload.get("switchyard")
    if fmt == "json":
        result: dict[str, object] = {
            "strategies": [
                {"name": name, "enabled": enabled} for name, enabled in settings.items()
            ]
        }
        if isinstance(switchyard, dict):
            result["switchyard"] = {
                "config": switchyard.get("config"),
                "defaults": switchyard.get("defaults"),
                # Scripts discover valid --model and --sensitivity values
                # here; the interactive picker gets them the same way.
                "efficient_models": switchyard.get("efficient_models"),
                "sensitivity_configs": switchyard.get("sensitivity_configs"),
            }
        print_agent_json(result, pagination=None)
        return
    width = max(len(name) for name in settings)
    for name, enabled in settings.items():
        state = "enabled" if enabled else "disabled"
        click.echo(f"{name:<{width}}  {state:<8}  {STRATEGY_TITLES[name]}")
        if name == SWITCHYARD_STRATEGY and isinstance(switchyard, dict):
            click.echo(f"{'':<{width}}  {'':<8}  {_switchyard_summary(switchyard)}")


@router_strategy_group.command(
    "list", help="Show each routing strategy and whether it is enabled"
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key naming the account to read. Defaults to the key "
        "stored by 'ramp router configure'."
    ),
)
@click.option(
    "--account",
    is_flag=True,
    help="List profiles from the Router login account instead of stored-key settings.",
)
@click.pass_context
def router_strategy_list(
    ctx: click.Context, api_key: str | None, account: bool
) -> None:
    account = account or ctx.obj.get("strategies_account", False)
    if account and (
        api_key is not None or ctx.obj.get("strategies_api_key") is not None
    ):
        raise click.UsageError("--account cannot be combined with --api-key.")
    if (
        api_key is None
        and ctx.obj.get("strategies_api_key") is None
        and (account or use_account_strategies(ctx))
    ):
        output_user_strategies(ctx)
        return
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    key = _resolve_strategy_api_key(ctx, api_key, fmt)
    _print_strategy_settings(fmt, _strategy_settings_request(key))


def _run_strategy_update(
    ctx: click.Context,
    strategies: tuple[str, ...],
    api_key: str | None,
    *,
    enabled: bool,
    switchyard_config: object = _NO_SWITCHYARD_CONFIG_CHANGE,
) -> None:
    if not strategies:
        raise click.UsageError(
            "Name at least one strategy: " + ", ".join(STRATEGY_SETTINGS) + "."
        )
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    names = tuple(dict.fromkeys(name.lower() for name in strategies))
    key = _resolve_strategy_api_key(ctx, api_key, fmt)
    changes: dict[str, object] = {STRATEGY_SETTINGS[name]: enabled for name in names}
    if switchyard_config is not _NO_SWITCHYARD_CONFIG_CHANGE:
        changes["switchyard_config"] = switchyard_config
    payload = _strategy_settings_request(key, changes)
    settings = _strategy_states(payload)
    # Router answers with the effective state, which can decline a change:
    # Shadow models stay off for accounts whose content recording is off.
    withheld = [name for name in names if settings[name] != enabled]
    if fmt == "json":
        if withheld:
            raise click.ClickException(_withheld_strategy_message(withheld, enabled))
        _print_strategy_settings(fmt, payload)
        return
    verb = "Enabled" if enabled else "Disabled"
    for name in names:
        if name not in withheld:
            click.echo(f"{verb} {STRATEGY_TITLES[name]}.")
    if (
        switchyard_config is not _NO_SWITCHYARD_CONFIG_CHANGE
        and SWITCHYARD_STRATEGY not in withheld
        and isinstance(payload.get("switchyard"), dict)
    ):
        click.echo(f"Switchyard: {_switchyard_summary(payload['switchyard'])}")
    if withheld:
        raise click.ClickException(_withheld_strategy_message(withheld, enabled))


def _withheld_strategy_message(withheld: list[str], enabled: bool) -> str:
    titles = _human_join([STRATEGY_TITLES[name] for name in withheld])
    state = "enabled" if enabled else "disabled"
    return f"Ramp Router did not leave {titles} {state}. Please try again."


@router_strategy_group.command("enable", help="Enable one or more routing strategies")
@click.argument(
    "strategies",
    type=click.Choice(tuple(STRATEGY_SETTINGS), case_sensitive=False),
    nargs=-1,
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key naming the account to change. Defaults to the key "
        "stored by 'ramp router configure'."
    ),
)
@click.option(
    "--model",
    "switchyard_model",
    metavar="MODEL_ID",
    help=(
        "Switchyard efficient model as a catalog id such as "
        "openai:gpt-5.6-luna. Only with switchyard-routing; run 'ramp router "
        "strategies list -o json' to see the selectable models."
    ),
)
@click.option(
    "--thinking",
    "switchyard_thinking",
    metavar="EFFORT",
    help=(
        "Switchyard thinking effort for the efficient model (for example "
        "low, medium, or high; 'none' actively disables reasoning). Omit to "
        "keep each request's own settings. Only with switchyard-routing."
    ),
)
@click.option(
    "--sensitivity",
    "switchyard_sensitivity",
    type=click.Choice(SWITCHYARD_SENSITIVITY_NAMES, case_sensitive=False),
    help="Switchyard sensitivity preset. Only with switchyard-routing.",
)
@click.option(
    "--default-config",
    "switchyard_default_config",
    is_flag=True,
    help=(
        "Reset Switchyard to the Router defaults, discarding any stored "
        "model, thinking, or sensitivity overrides. Only with "
        "switchyard-routing."
    ),
)
@click.pass_context
def router_strategy_enable(
    ctx: click.Context,
    strategies: tuple[str, ...],
    api_key: str | None,
    switchyard_model: str | None,
    switchyard_thinking: str | None,
    switchyard_sensitivity: str | None,
    switchyard_default_config: bool,
) -> None:
    config_flags = bool(
        switchyard_model or switchyard_thinking or switchyard_sensitivity
    )
    if (config_flags or switchyard_default_config) and SWITCHYARD_STRATEGY not in {
        name.lower() for name in strategies
    }:
        raise click.UsageError(
            "--model, --thinking, --sensitivity, and --default-config configure "
            f"NVIDIA NeMo Switchyard; include {SWITCHYARD_STRATEGY}."
        )
    if switchyard_default_config and config_flags:
        raise click.UsageError(
            "--default-config cannot be combined with --model, --thinking, or "
            "--sensitivity."
        )
    switchyard_config: object = _NO_SWITCHYARD_CONFIG_CHANGE
    if switchyard_default_config:
        switchyard_config = None
    elif config_flags:
        config: dict[str, object] = {}
        if switchyard_model:
            config["efficient_model"] = switchyard_model
        if switchyard_thinking:
            config["effort"] = switchyard_thinking.lower()
        if switchyard_sensitivity:
            config["sensitivity_config_name"] = switchyard_sensitivity.lower()
        switchyard_config = config
    _run_strategy_update(
        ctx, strategies, api_key, enabled=True, switchyard_config=switchyard_config
    )


@router_strategy_group.command("disable", help="Disable one or more routing strategies")
@click.argument(
    "strategies",
    type=click.Choice(tuple(STRATEGY_SETTINGS), case_sensitive=False),
    nargs=-1,
)
@click.option(
    "--api-key",
    metavar="KEY",
    envvar=CONFIGURE_KEY_ENV,
    help=(
        "Ramp Router API key naming the account to change. Defaults to the key "
        "stored by 'ramp router configure'."
    ),
)
@click.pass_context
def router_strategy_disable(
    ctx: click.Context, strategies: tuple[str, ...], api_key: str | None
) -> None:
    _run_strategy_update(ctx, strategies, api_key, enabled=False)


@router_group.command(
    "unconfigure",
    help="Restore coding agents and desktop apps; omit names to choose interactively",
)
@click.argument(
    "clients",
    type=_AgentChoice(case_sensitive=False),
    nargs=-1,
)
@click.pass_context
def router_unconfigure(ctx: click.Context, clients: tuple[str, ...]) -> None:
    _run_unconfigure(ctx, clients=clients)


def _clear_agent_manifest_after_removal() -> None:
    """Drop removed setups' keys from the manifest the kept agent checks.

    A scheduled sync holds this lock from reading its connections to writing
    the manifest, so one already running cannot write the removed key back
    after this clears it.
    """
    with sync_lock(wait=router_schedule.REMOVE_WAIT_SECONDS) as acquired:
        if not acquired:
            raise click.ClickException(
                "Your previous settings were restored, but the Ramp Router "
                "agent manifest cleanup is incomplete: could not acquire "
                "the background sync lock. A running sync may still "
                "retain the removed Router key."
            )
        router_schedule.clear_manifest()


def _run_unconfigure(
    ctx: click.Context,
    *,
    clients: tuple[str, ...],
    legacy_cowork_alias: bool = False,
) -> None:
    if not clients and router_ui.launch(ctx, "disconnect"):
        return
    fmt = resolve_format(ctx.obj["format"], ctx.obj["config_format"])
    requested_clients = tuple(dict.fromkeys(clients))
    # The machine-readable output contract follows what the caller named, not
    # what the Claude expansion below grows the request into: a script that
    # names one client keeps reading one top-level result object.
    named_clients = requested_clients
    cowork_configured = claude_cowork.state_path().exists()
    if not requested_clients and _can_prompt(ctx, fmt):
        # Offered from the receipts rather than the installed agents: this
        # removes a setup, so the only meaningful choices are the setups that
        # exist. With none, the list would be empty and the command falls
        # through to saying Router is not configured anywhere.
        receipted = _clients_with_a_receipt()
        if _cursor_set_up():
            receipted = (*receipted, CURSOR_CLIENT)
        candidates = receipted
        if cowork_configured and "claude-code" not in candidates:
            # A Cowork receipt is the same kind of evidence: this CLI set
            # Cowork up, so removing that setup is a meaningful choice. The
            # Claude entry is the only interactive road to it, so the entry
            # is offered even where Claude Code itself holds no receipt.
            candidates = ("claude-code", *candidates)
        if candidates:
            # One Claude entry covers both Claude apps and the Codex entry
            # covers the Codex CLI and app, exactly as the configure picker
            # promises: the two menus show the same lines with the same
            # titles, so nobody meets Cowork as a separate thing to remove.
            titles = dict(AGENT_NAMES)
            titles["codex"] = "Codex (CLI + desktop app)"
            titles["claude-code"] = "Claude (CLI + desktop app)"
            requested_clients = _pick_clients(
                "Which coding agents do you want to remove Ramp Router from?",
                candidates,
                titles=titles,
            )
    clients = requested_clients or tuple(CLIENT_NAMES)
    if not requested_clients and _cursor_set_up():
        # Cursor's restore record lives in Cursor's own directory, not with
        # the other agents' receipts, so a bare run adds it here.
        clients = (*clients, CURSOR_CLIENT)
    if cowork_configured and "claude-code" in clients:
        # Unconfiguring Claude Code always unconfigures both Claude apps,
        # whether Claude was picked from the menu, named on the command line,
        # or reached by a bare run — but only the setups that exist: a named
        # Claude Code without a receipt has nothing to restore, and expanding
        # to it would end the run with a failure it did not earn. A bare run
        # keeps Claude Code in the list because the removal loop already
        # skips receiptless agents there.
        claude_targets = (
            ("claude-code", COWORK_CLIENT)
            if not requested_clients or "claude-code" in _clients_with_a_receipt()
            else (COWORK_CLIENT,)
        )
        clients = tuple(
            dict.fromkeys(
                expanded
                for client in clients
                for expanded in (
                    claude_targets if client == "claude-code" else (client,)
                )
            )
        )
    target_phrase = (
        "Claude Desktop"
        if clients == (COWORK_CLIENT,)
        else "your coding agent"
        if len(clients) == 1
        else "your coding agents"
    )
    results = []
    failures = []
    stop_spinner = (
        start_spinner(f"Restoring {target_phrase}")
        if fmt != "json" and not ctx.obj["quiet"]
        else (lambda: None)
    )
    try:
        for item in clients:
            if item == CURSOR_CLIENT:
                # Restore what configure wrote; a setup that was pasted by hand
                # can only be undone in Cursor. Transcript uploads stop unless
                # the restore failed, since Cursor then still sends to Router.
                try:
                    restored = cursor.unconfigure()
                except cursor.CursorSettingsError as exc:
                    failures.append(f"{AGENT_NAMES[item]}: {exc}")
                    continue
                # Before unbinding: the bound key is the one that made them.
                variants = _remove_cursor_effort_variants()
                router_repo.unbind_cursor()
                extra = {"effort_variants": variants} if variants else {}
                if restored:
                    results.append({"client": item, "removed": True, **extra})
                    continue
                results.append(
                    {
                        "client": item,
                        "removed": False,
                        "instructions": _cursor_removal_steps(),
                        **extra,
                    }
                )
                continue
            if item == COWORK_CLIENT:
                try:
                    claude_cowork.unconfigure()
                except click.ClickException as exc:
                    failures.append(f"{AGENT_NAMES[item]}: {exc.message}")
                    continue
                results.append(
                    {
                        "client": item,
                        "config_path": str(claude_cowork.state_path()),
                        "removed": True,
                    }
                )
                continue
            path = _client_config_path(item)
            if (
                not requested_clients
                and not (path.parent / "ramp-router-state.json").exists()
            ):
                continue
            try:
                _unconfigure_client(item, path)
            except click.ClickException as exc:
                failures.append(f"{AGENT_NAMES[item]}: {exc.message}")
                continue
            # The skills setup installed leave with the setup, unless a
            # harness that is still connected reads the same directory.
            router_skills.disconnect(item, configured_router_clients())
            results.append({"client": item, "config_path": str(path), "removed": True})
    finally:
        stop_spinner()

    # Cursor's transcript uploads need the agent too, so its setup counts.
    receipts_remain = (
        bool(_clients_with_a_receipt()) or claude_cowork.state_path().exists()
    )
    setup_remains = receipts_remain or _cursor_set_up()
    if results and not setup_remains:
        # Removes the agent too; the tagging setting stays, so a later
        # configure starts its listener again. A profile this CLI did not
        # write may still use the listener; keep the agent for it.
        if not clients_using_repo_helper():
            router_schedule.uninstall()
        else:
            _clear_agent_manifest_after_removal()
    elif results and not receipts_remain:
        # Only Cursor is left. The agent stays for its uploads, but must not
        # keep checking Router with the removed setups' keys until its daily
        # recheck; the sync this triggers writes an empty manifest.
        _clear_agent_manifest_after_removal()
    if results and not setup_remains:
        # Ramp-owned version-nudge state leaves with the last Router setup; a
        # failed removal keeps its receipt, so its state stays.
        for stale in (installed_version_path(), server_recommended_version_path()):
            try:
                stale.unlink(missing_ok=True)
            except OSError:
                pass
    if not results and not failures:
        raise click.ClickException("Ramp Router is not configured in any coding agent.")
    if failures and fmt == "json":
        raise click.ClickException("Could not unconfigure " + "; ".join(failures))
    if not failures:
        for result in results:
            if result["client"] == "antigravity" and antigravity.restart_running(
                action="removed"
            ):
                result["restarted"] = True
    if fmt == "json":
        if legacy_cowork_alias and results:
            # The deprecated alias is kept precisely for existing scripts, so
            # it keeps answering with the payload those scripts parse.
            payload = {"client": claude_cowork.GATEWAY_CLIENT, "restored": True}
        elif len(named_clients) == 1 and results:
            # One named client keeps its established single-result object even
            # when the Claude entry expanded to both Claude apps: the named
            # client's result answers, and the Cowork result stands in only
            # when it was the one Claude setup that existed to remove.
            payload = next(
                (result for result in results if result["client"] == named_clients[0]),
                results[0],
            )
        else:
            payload = {"clients": results}
        print_agent_json(payload, pagination=None)
    elif results:
        restored = [
            result
            for result in results
            if result["client"] != CURSOR_CLIENT or result["removed"]
        ]
        if restored:
            restored_names = _human_join(
                [AGENT_NAMES[result["client"]] for result in restored]
            )
            click.echo(
                "Removed Ramp Router and restored your previous settings for: "
                f"{restored_names}."
            )
        if any(result["client"] == COWORK_CLIENT for result in results):
            click.echo("Claude Desktop was restarted.")
        if any(
            result.get("restarted")
            for result in results
            if result["client"] == "antigravity"
        ):
            click.echo("Antigravity was restarted.")
        cursor_result = next(
            (result for result in results if result["client"] == CURSOR_CLIENT), None
        )
        if cursor_result and not cursor_result["removed"]:
            click.echo("Undo it in Cursor:")
            for number, step in enumerate(cursor_result["instructions"], start=1):
                click.echo(f"  {number}. {step}")
        for line in _unconfigure_variant_lines(
            (cursor_result or {}).get("effort_variants") or {}
        ):
            click.echo(line)
    if failures:
        raise click.ClickException("Could not unconfigure " + "; ".join(failures))


def _unconfigure_client(client: str, path: Path) -> None:
    # Whatever Router picked is gone with the setup; recorded as "no pick"
    # rather than deleted, so a later setup isn't read as an older one.
    router_picks.record(client, path, None)
    if client == "claude-code":
        _unconfigure_claude_code(path)
        return
    if client == "hermes":
        _unconfigure_hermes(path)
        return
    if client == "conductor":
        _unconfigure_conductor(path)
        return
    if client == "antigravity":
        _unconfigure_antigravity(path)
        return
    if client != "codex":
        _unconfigure_json_client(client, path)
        if client == "opencode":
            with contextlib.suppress(OSError):
                (_opencode_state_dir() / OPENCODE_PICK_SEEN_FILE).unlink()
        return
    with codex_config_lock(path):
        _unconfigure_codex(path)


def _configure_hermes(
    path: Path,
    api_key: str,
    default_model: str,
    base_url: str | None = None,
    require_receipt: bool = False,
) -> None:
    """Point Hermes at Ramp Router through its own config surface.

    Hermes resolves a provider named ``router`` from its bundled provider
    registry on versions that ship it, and from the ``providers.router``
    entry written here on versions that predate it — the entry pins the
    endpoint, the Responses-only wire (api.router.com serves no
    /chat/completions), and the .env variable carrying the key, so the same
    five keys configure every Hermes generation. The credential itself goes
    straight into .env rather than through ``hermes config set``, keeping it
    out of process listings.
    """
    with _hermes_config_lock():
        _configure_hermes_locked(
            path,
            api_key,
            default_model,
            base_url=base_url,
            require_receipt=require_receipt,
        )


def _configure_hermes_locked(
    path: Path,
    api_key: str,
    default_model: str,
    base_url: str | None = None,
    require_receipt: bool = False,
) -> None:
    state_path = path.parent / "ramp-router-state.json"
    endpoint = (base_url or router_base_url()).rstrip("/")
    if require_receipt and not state_path.exists():
        # The refresh path: a concurrent unconfigure finished between the
        # enrollment scan and this write lock, so re-applying the setup here
        # would resurrect what the user just removed.
        raise click.ClickException("Ramp Router is no longer configured in Hermes.")
    if require_receipt and not _hermes_receipt_enrolls(state_path):
        # Same guard for a teardown whose receipt could not be deleted and
        # for a first configure that never promoted: refresh must not
        # resurrect the one or complete the other.
        raise click.ClickException("Ramp Router is no longer configured in Hermes.")
    written_provider_entry = {
        "base_url": endpoint,
        "api_mode": "codex_responses",
        "key_env": hermes_agent.ROUTER_KEY_ENV,
    }
    if state_path.exists():
        # A repeat configure keeps the pre-Router snapshot but re-records
        # what this CLI is writing now, so the unconfigure ownership check
        # compares against the entry that is actually on disk.
        try:
            state = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                raise ValueError
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            ) from None
        if state.get("unconfigured") is True:
            # An explicit configure cannot safely re-enroll over a
            # torn-down receipt: its snapshot predates the completed
            # teardown, and the user may have reshaped Hermes since — a
            # later unconfigure restoring that obsolete snapshot would
            # destroy the intervening settings. The receipt's deletion is
            # what failed, so ask for it again instead of reusing it.
            # Manual deletion is offered only for a teardown that finished
            # its restores: an incomplete receipt is the only pre-Router
            # snapshot left, and deleting it would end the recovery.
            manual_hint = (
                " (or delete the file)" if state.get("restore_complete") is True else ""
            )
            raise click.ClickException(
                "A previous unconfigure could not delete its receipt at "
                f"{state_path}. Run 'ramp router unconfigure hermes' again"
                f"{manual_hint} before configuring Hermes."
            )
    else:
        # Snapshot before the first write so unconfigure can put back
        # exactly what this CLI found: the model selection (scalar or
        # mapping), any user-defined provider entry under our name, and the
        # .env line for the key variable.
        state = {
            # ``hermes config get`` answers from merged defaults, so a
            # never-configured model reads as an empty value rather than a
            # miss; recording it as absent makes the restore unset the key,
            # which reproduces the same default.
            "model": hermes_agent.read_config_json("model") or None,
            "provider_entry": hermes_agent.read_config_json(
                f"providers.{HERMES_ROUTER_PROVIDER}"
            ),
            # The raw assignment line, quoting and export prefix included:
            # the restore writes this back verbatim, and a decoded snapshot
            # would restore a line dotenv or a sourcing shell reads
            # differently.
            "env_key": hermes_agent.read_env_line(hermes_agent.ROUTER_KEY_ENV),
        }
        # Providers that already referenced the key variable expect the
        # snapshot credential back at teardown; ones the user creates later
        # are built around the CLI-written key and keep it. The distinction
        # only exists at snapshot time, so the full entries land in the
        # receipt — an entry the user later edits has been rebuilt around
        # the live key and no longer expects the snapshot one.
        providers_before = hermes_agent.read_config_json("providers")
        state["preexisting_key_env_providers"] = {
            name: entry
            for name, entry in (
                providers_before.items() if isinstance(providers_before, dict) else ()
            )
            if name != HERMES_ROUTER_PROVIDER
            and isinstance(entry, dict)
            and entry.get("key_env") == hermes_agent.ROUTER_KEY_ENV
        }
    # Ownership marks the last completed generation (``written_*``) plus the
    # not-yet-completed ones (``pending_*s``). The receipt lands before the
    # provider writes, so anything a failed attempt managed to write is only
    # recognizable through its pending marker — and consecutive failed
    # retries toward different endpoints must keep every unpromoted marker,
    # or the leaves an earlier attempt wrote would read as user edits. The
    # pending set is cleared when a configure completes, so a credential the
    # user later rotates back to an old *completed* CLI value is never
    # claimed by stale history.
    pending_entries = state.get("pending_provider_entries")
    if not isinstance(pending_entries, list):
        pending_entries = []
    if written_provider_entry not in pending_entries:
        pending_entries.append(written_provider_entry)
    state["pending_provider_entries"] = pending_entries
    # A fingerprint, not the credential: enough for unconfigure to tell the
    # key it wrote from one the user has since rotated, without duplicating
    # the active secret into the receipt.
    key_digest = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    pending_digests = state.get("pending_env_key_sha256s")
    if not isinstance(pending_digests, list):
        pending_digests = []
    if key_digest not in pending_digests:
        pending_digests.append(key_digest)
    state["pending_env_key_sha256s"] = pending_digests
    # The ownership marker tracks the default this CLI *chose*, so the
    # unconfigure check can tell a CLI selection from a user selection. A
    # refresh that merely echoes the user's live pick back (it passes the
    # current selection through as default_model) must not re-stamp that
    # pick as CLI-owned — that would defeat the check and let unconfigure
    # replace a selection the user made deliberately.
    live_model = hermes_agent.read_config_json("model")
    live_default = (
        live_model.get("default")
        if isinstance(live_model, dict)
        and live_model.get("provider") == HERMES_ROUTER_PROVIDER
        else None
    )
    prior_marker = state.get("written_model_default")
    preserving_user_selection = (
        live_default is not None
        and live_default == default_model
        and prior_marker is not None
        and prior_marker != default_model
    )
    if not preserving_user_selection:
        state["written_model_default"] = default_model
    # The receipt lands before the first write, so an interrupted setup is
    # already restorable; configured_router_clients still requires a
    # readable credential, so a receipt alone never enrolls in refresh. It
    # can carry the pre-existing key, so it gets the same owner-only
    # treatment as the .env it was read from.
    # Filesystem failures surface as ClickExceptions so a multi-client
    # configure reports Hermes as the failed client and finishes normally,
    # the same contract the other client writers follow.
    try:
        state_path.parent.mkdir(parents=True, exist_ok=True)
        _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
    except OSError as exc:
        raise click.ClickException(f"Could not write {state_path}: {exc}") from None
    hermes_agent.write_env_value(hermes_agent.ROUTER_KEY_ENV, api_key)
    hermes_agent.set_config_value(
        f"providers.{HERMES_ROUTER_PROVIDER}.base_url", endpoint
    )
    hermes_agent.set_config_value(
        f"providers.{HERMES_ROUTER_PROVIDER}.api_mode", "codex_responses"
    )
    hermes_agent.set_config_value(
        f"providers.{HERMES_ROUTER_PROVIDER}.key_env", hermes_agent.ROUTER_KEY_ENV
    )
    hermes_agent.set_config_value("model.provider", HERMES_ROUTER_PROVIDER)
    hermes_agent.set_config_value("model.default", default_model)
    # Every write above landed: promote the pending generation to the
    # written one. If this final receipt rewrite itself fails, unconfigure
    # still recognizes both generations — written and pending — as ours.
    state["written_provider_entry"] = written_provider_entry
    state["written_env_key_sha256"] = key_digest
    state.pop("pending_provider_entries", None)
    state.pop("pending_env_key_sha256s", None)
    try:
        _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
    except OSError as exc:
        raise click.ClickException(f"Could not write {state_path}: {exc}") from None


def _hermes_entry_is_ours(current: object, written: object, previous: object) -> bool:
    """Report whether the live ``providers.router`` entry belongs to this setup.

    True for the entry configure wrote, for an absent entry (a retry after
    the old unset-then-restore path failed), and for any per-leaf mix of
    configure-written and snapshot values (a retry after a partial restore).
    A leaf value that matches neither origin is a deliberate user edit, and
    the entry is theirs to keep. Receipts from before the ownership field
    default to the old always-restore behavior.

    ``written`` accepts one marker or a pair — the last successfully
    written generation plus a pending one from a reconfigure whose writes
    did not complete. A repeat configure toward a different endpoint
    records its new marker as pending before writing, and when those writes
    fail mid-flight the live entry still carries the prior CLI-written
    values — both generations must read as ours, or unconfigure would
    refuse to restore the CLI's own entry.
    """
    markers = written if isinstance(written, list) else [written]
    markers = [marker for marker in markers if marker is not None]
    if not markers or current is None:
        return True
    if not isinstance(current, dict):
        return any(current == marker for marker in markers)
    # A snapshot leaf missing from the live entry is a deliberate user
    # deletion (configure and restore only ever write leaves, never delete
    # them), but it does not surrender the rest: that one deletion sticks
    # in the restore below while every other managed leaf is still torn
    # down — abandoning them all would leave the credential and model
    # behind and report success.
    for leaf, value in current.items():
        candidates = []
        for marker in markers:
            if isinstance(marker, dict) and leaf in marker:
                candidates.append(marker[leaf])
        if isinstance(previous, dict) and leaf in previous:
            candidates.append(previous[leaf])
        if value not in candidates:
            return False
    return True


def _unconfigure_hermes(path: Path) -> None:
    with _hermes_config_lock():
        _unconfigure_hermes_locked(path)


def _unconfigure_hermes_locked(path: Path) -> None:
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.exists():
        raise click.ClickException("Ramp Router is not configured in Hermes.")
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError
        previous_model = state["model"]
        previous_provider_entry = state["provider_entry"]
        previous_env_key = state["env_key"]
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise click.ClickException(
            f"Could not read Ramp Router setup state from {state_path}."
        ) from None

    # The terminal mark lands before any restore write: should the receipt
    # survive this teardown (its deletion below can fail on a full or
    # read-only filesystem), it must never re-enroll Hermes — a detached
    # session-start refresh would otherwise read the restored key and
    # endpoint and reapply the setup the user just removed. A retry of this
    # unconfigure still proceeds normally from the marked receipt.
    retrying_teardown = state.get("unconfigured") is True
    if not retrying_teardown:
        state["unconfigured"] = True
        try:
            _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
        except OSError as exc:
            raise click.ClickException(f"Could not write {state_path}: {exc}") from None

    provider_key = f"providers.{HERMES_ROUTER_PROVIDER}"
    # The provider entry is restored only while this setup still owns it: a
    # user who has since re-pointed providers.router at another endpoint or
    # key keeps their edit, the same ownership rule the model restore below
    # applies. Ownership accepts any mix of configure-written and
    # snapshot-restored leaf values, so a retry after a partially failed
    # restore still recognizes the entry and finishes the job instead of
    # abandoning the snapshot.
    # The last successfully written marker plus every pending one left by
    # configures whose writes did not complete: all those generations are
    # ours — a failed retry may have replaced the endpoint an even earlier
    # failed attempt managed to write.
    pending_markers = state.get("pending_provider_entries")
    written_entry = [
        marker
        for marker in [
            state.get("written_provider_entry"),
            *(pending_markers if isinstance(pending_markers, list) else []),
        ]
        if marker is not None
    ]
    current_entry = hermes_agent.read_config_json(provider_key)
    # Ownership is judged leaf-scoped: only the leaves this CLI wrote
    # (base_url, api_mode, key_env) are managed. A custom field the user
    # added under providers.router is invisible to the check and never
    # touched — otherwise one unrelated edit would make unconfigure abandon
    # the whole Router teardown while reporting success.
    managed_leaves: set[str] = set()
    for marker in written_entry:
        if isinstance(marker, dict):
            managed_leaves.update(marker)
    if managed_leaves and isinstance(current_entry, dict):
        current_managed: object = {
            leaf: value
            for leaf, value in current_entry.items()
            if leaf in managed_leaves
        }
        unmanaged_leaves = {
            leaf for leaf in current_entry if leaf not in managed_leaves
        }
    else:
        current_managed = current_entry
        unmanaged_leaves = set()
    previous_managed: object = previous_provider_entry
    if managed_leaves and isinstance(previous_provider_entry, dict):
        previous_managed = {
            leaf: value
            for leaf, value in previous_provider_entry.items()
            if leaf in managed_leaves
        }
    if current_entry is None and previous_provider_entry is not None:
        # The user deleted the whole providers.router mapping after setup.
        # Nothing in this CLI produces that state — configure and the
        # per-leaf restore only ever write values — so absence alongside a
        # non-empty snapshot is a deliberate removal, and replaying the
        # snapshot would resurrect the entry. (With no pre-Router entry,
        # absence is just the completed teardown state and stays ours so a
        # retry can finish the no-op removal.)
        entry_is_ours = False
    else:
        entry_is_ours = _hermes_entry_is_ours(
            current_managed, written_entry, previous_managed
        )
    if entry_is_ours:
        if current_entry is not None and previous_provider_entry is None:
            if managed_leaves and unmanaged_leaves:
                # The user's own fields survive; only the managed leaves go.
                for leaf in sorted(managed_leaves):
                    if isinstance(current_entry, dict) and leaf in current_entry:
                        hermes_agent.unset_config_key(f"{provider_key}.{leaf}")
            else:
                hermes_agent.unset_config_key(provider_key)
        elif previous_provider_entry is not None:
            # Restore by overwriting leaves rather than unset-then-set: each
            # step is idempotent, so a transient failure leaves a state a
            # retry completes from, never one where the snapshot is gone. An
            # absent entry restores the full snapshot; a live one gets only
            # its managed leaves put back, so user-added fields and a
            # user-deleted snapshot field both keep their fate.
            if current_entry is None or not (
                managed_leaves and isinstance(previous_provider_entry, dict)
            ):
                hermes_agent.set_config_tree(provider_key, previous_provider_entry)
            else:
                for leaf in sorted(managed_leaves):
                    if not (isinstance(current_entry, dict) and leaf in current_entry):
                        # Deleted by the user after setup, or never present:
                        # deletions stick and absences need nothing.
                        continue
                    if leaf in previous_provider_entry:
                        hermes_agent.set_config_tree(
                            f"{provider_key}.{leaf}",
                            previous_provider_entry[leaf],
                        )
                    else:
                        hermes_agent.unset_config_key(f"{provider_key}.{leaf}")

    # The model selection is restored only while this setup still owns it: a
    # user who has since switched Hermes to another provider — or to another
    # Router model — keeps their choice, exactly as the OpenCode restore
    # leaves a foreign model alone. Receipts from before the field default
    # to matching any Router-provider model, the old behavior.
    current_model = hermes_agent.read_config_json("model")
    written_model_default = state.get("written_model_default")
    model_is_ours = (
        isinstance(current_model, dict)
        and current_model.get("provider") == HERMES_ROUTER_PROVIDER
        and (
            written_model_default is None
            or current_model.get("default") == written_model_default
        )
    )
    # A model the user re-picked — still on Router — is their selection, but
    # it cannot outlive the provider entry and credential it calls through.
    # Once the teardown above removed or restored providers.router, leaving
    # model.provider pointed at it would strand Hermes on a provider that no
    # longer exists, so the pre-Router selection comes back with it. When the
    # user instead re-pointed providers.router at their own endpoint, that
    # entry survives above, their model keeps working, and it stays.
    model_is_stranded = (
        not model_is_ours
        and entry_is_ours
        and isinstance(current_model, dict)
        and current_model.get("provider") == HERMES_ROUTER_PROVIDER
    )
    # The inverse of the strand rule, matching key_still_referenced below: a
    # surviving user-owned provider entry keeps every dependency it calls
    # through. Restoring the pre-Router model would disable the setup the
    # user deliberately kept while its provider and credential remain.
    model_retained_by_user_entry = (
        not entry_is_ours
        and isinstance(current_entry, dict)
        and isinstance(current_model, dict)
        and current_model.get("provider") == HERMES_ROUTER_PROVIDER
    )
    # An absent model during a marked-teardown retry is this command's own
    # unset-then-set window (the exact-shape restore below crashed between
    # its two steps), not a user deletion — configure always leaves a model
    # behind, and a pre-teardown user deletion arrives with no mark. The
    # retry must finish the restore or the snapshot is lost with the
    # receipt. Hermes answers an unset model with an empty default rather
    # than a miss, so any falsy read counts as absent — the same
    # normalization the setup snapshot applies.
    model_restore_interrupted = not current_model and retrying_teardown
    # A CLI-written default whose provider leaf the user deleted is still
    # ours to clean up: leaving it would point Hermes's fallback provider at
    # a Router model id. The deletion of the provider leaf itself sticks.
    # A CLI-written default whose provider leaf the user *deleted* is still
    # ours to clean up: nothing pairs with it deliberately, and it would
    # dangle under Hermes's implicit fallback. A provider *switched* to
    # another name is different — keeping the same model id under a new
    # provider is a deliberate user pairing, and value-equality with the
    # CLI's marker is not evidence of ownership there, so it stays (the
    # same rule as a surviving user-owned provider entry).
    model_default_is_cli = (
        isinstance(current_model, dict)
        and "provider" not in current_model
        and current_model.get("default") is not None
        and (
            written_model_default is None
            or current_model.get("default") == written_model_default
        )
    )
    # Restoration is leaf-scoped like the provider entry: this CLI wrote
    # exactly model.provider and model.default, so any other field the user
    # added under model survives the teardown instead of being discarded by
    # a whole-mapping unset-and-replay.
    model_managed = ("provider", "default")
    unmanaged_model_leaves = (
        {leaf for leaf in current_model if leaf not in model_managed}
        if isinstance(current_model, dict)
        else set()
    )
    if model_retained_by_user_entry:
        restore_model_leaves: tuple[str, ...] = ()
    elif model_is_ours or model_is_stranded or model_restore_interrupted:
        restore_model_leaves = model_managed
    elif model_default_is_cli:
        restore_model_leaves = ("default",)
    else:
        restore_model_leaves = ()
    if restore_model_leaves:
        if (
            restore_model_leaves != model_managed
            or isinstance(previous_model, dict)
            or unmanaged_model_leaves
        ):
            # Per-leaf restore whenever a whole-mapping replay could touch
            # anything beyond the leaves this teardown owns: a mapping
            # snapshot may hold an unrelated field the user has since
            # deleted (deletions stick, as in the provider restoration
            # path), live user fields must survive, and a user-switched
            # provider leaf is not ours to replace. Hermes promotes a
            # scalar model to {"default": scalar}, so a scalar snapshot
            # restores through the same leaf writes.
            if isinstance(previous_model, dict):
                previous_map = previous_model
            elif previous_model is not None:
                previous_map = {"default": previous_model}
            else:
                previous_map = {}
            for leaf in restore_model_leaves:
                leaf_live = isinstance(current_model, dict) and leaf in current_model
                if not leaf_live and not model_restore_interrupted:
                    # Deleted by the user after setup, or never present:
                    # deletions stick, matching the provider-entry path. An
                    # interrupted restore is the exception — the absence is
                    # this command's own unset, and the retry must finish.
                    continue
                if leaf in previous_map:
                    hermes_agent.set_config_tree(f"model.{leaf}", previous_map[leaf])
                elif leaf_live:
                    hermes_agent.unset_config_key(f"model.{leaf}")
        else:
            # A scalar or absent snapshot with no user fields in the live
            # mapping restores exactly, shape included.
            hermes_agent.unset_config_key("model")
            if previous_model is not None:
                hermes_agent.set_config_tree("model", previous_model)

    # The key line follows the same ownership rule as the model and the
    # provider entry: a credential the user has since rotated is theirs, and
    # overwriting it with the pre-configure snapshot would destroy the only
    # copy. Receipts from before the fingerprint field keep the old
    # always-restore behavior. Ownership covers the last successful write
    # plus digests of unpromoted pending writes — any of those keys can be
    # the one on disk after failed attempts. Completed generations never
    # accumulate (the pending set clears on promote), so a key the user
    # deliberately rotates back to an old completed CLI value stays theirs.
    pending_digests = state.get("pending_env_key_sha256s")
    written_key_digests = [
        digest
        for digest in [
            state.get("written_env_key_sha256"),
            *(pending_digests if isinstance(pending_digests, list) else []),
        ]
        if isinstance(digest, str)
    ]
    current_key = hermes_agent.read_env_value(hermes_agent.ROUTER_KEY_ENV)
    key_is_ours = (
        not written_key_digests
        # An absent value where the snapshot held a key is a deliberate user
        # deletion — restoring would resurrect the removed credential. When
        # the snapshot held none, absence is just the restored end state (or
        # a retry of it) and the removal below is a no-op.
        or (current_key is None and previous_env_key is None)
        or (
            current_key is not None
            and hashlib.sha256(current_key.encode("utf-8")).hexdigest()
            in written_key_digests
        )
    )
    # A provider entry the user now owns can still name our key variable —
    # they re-pointed base_url but kept key_env — and that surviving setup
    # is only functional while the credential exists. The key is the user's
    # own Router credential that this CLI merely wrote down, so it stays
    # with the entry that depends on it, exactly as a rotated key stays.
    # Any *other* provider entry naming the variable counts too: the user
    # may have built their own provider around the CLI-written credential.
    # The router entry itself is excluded when this teardown owns it — its
    # pairing with the snapshot key is exactly what the restore reproduces.
    # A reference that already existed at snapshot time does not block the
    # restore either: that provider's effective credential *was* the
    # snapshot key, and keeping the CLI's would leave it authenticated with
    # the wrong secret.
    preexisting_refs = state.get("preexisting_key_env_providers")
    if not isinstance(preexisting_refs, dict):
        preexisting_refs = {}

    def _connection_identity(entry: object) -> tuple[object, ...] | None:
        """The fields that decide which credential an entry expects.

        A pre-existing reference stops expecting the snapshot key only when
        its connection itself changes — endpoint, wire, or key variable. An
        unrelated edit such as a label keeps the dependency it always had.
        """
        if not isinstance(entry, dict):
            return None
        return tuple(entry.get(field) for field in ("base_url", "api_mode", "key_env"))

    providers_after_teardown = hermes_agent.read_config_json("providers")
    other_entry_references_key = isinstance(providers_after_teardown, dict) and any(
        isinstance(entry, dict) and entry.get("key_env") == hermes_agent.ROUTER_KEY_ENV
        for name, entry in providers_after_teardown.items()
        # A pre-existing reference counts only while its connection is
        # unchanged since the snapshot: one the user re-pointed after setup
        # was rebuilt around the live key and keeps it, exactly like a new
        # provider.
        if name != HERMES_ROUTER_PROVIDER
        and _connection_identity(preexisting_refs.get(name))
        != _connection_identity(entry)
    )
    key_still_referenced = other_entry_references_key or (
        not entry_is_ours
        and isinstance(current_entry, dict)
        and current_entry.get("key_env") == hermes_agent.ROUTER_KEY_ENV
    )
    if key_is_ours and not key_still_referenced:
        hermes_agent.write_env_line(hermes_agent.ROUTER_KEY_ENV, previous_env_key)
    # Hermes is fully restored at this point; a receipt that cannot be
    # removed is a per-client failure the unconfigure loop can report and
    # continue past, not an internal error that aborts later clients.
    try:
        state_path.unlink()
    except OSError as exc:
        # Distinguish this completed teardown from a mid-restore failure:
        # only a receipt marked complete is safe to clear by hand, since an
        # incomplete one still holds the only pre-Router snapshot. Best
        # effort — when this write fails too, the receipt conservatively
        # keeps reading as incomplete and the retry path stays the answer.
        state["restore_complete"] = True
        try:
            _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
        except OSError:
            pass
        raise click.ClickException(f"Could not remove {state_path}: {exc}") from None


def _unconfigure_codex(path: Path) -> None:
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.exists():
        raise click.ClickException("Ramp Router is not configured in Codex.")

    existing, _ = _read_codex_config(path)
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        root_values = state["root"]
        previous_provider = state["provider"]
        sessions = state.get("sessions", [])
        original_profile = state.get(CODEX_ORIGINAL_PROFILE_STATE_KEY)
        original_digest = state.get(CODEX_ORIGINAL_PROFILE_DIGEST_KEY)
        original_catalog = state.get(CODEX_ORIGINAL_CATALOG_STATE_KEY)
        original_catalog_digest = state.get(CODEX_ORIGINAL_CATALOG_DIGEST_KEY)
        router_catalog_managed = state.get(CODEX_ROUTER_CATALOG_MANAGED_KEY)
        router_catalog_digest = state.get(CODEX_ROUTER_CATALOG_DIGEST_KEY)
        original_instructions = state.get(CODEX_ORIGINAL_INSTRUCTIONS_STATE_KEY)
        original_instructions_digest = state.get(CODEX_ORIGINAL_INSTRUCTIONS_DIGEST_KEY)
        cost_hook_managed = state.get(CODEX_COST_HOOK_MANAGED_KEY)
        recorded_sync_hook = state.get(CODEX_SYNC_HOOK_STATE_KEY)
        recorded_stop_sync_hook = state.get(CODEX_STOP_SYNC_HOOK_STATE_KEY)
        preexisting_router_sessions = state.get(
            CODEX_PREEXISTING_ROUTER_SESSIONS_STATE_KEY
        )
        if not isinstance(root_values, dict) or not isinstance(previous_provider, list):
            raise ValueError
        if not isinstance(sessions, list) or (
            preexisting_router_sessions is not None
            and (
                not isinstance(preexisting_router_sessions, list)
                or not all(
                    isinstance(item, str) for item in preexisting_router_sessions
                )
            )
        ):
            raise ValueError
    except (OSError, UnicodeError, ValueError, KeyError, TypeError):
        raise click.ClickException(
            f"Could not read Ramp Router setup state from {state_path}."
        ) from None

    # The trust configure recorded goes with the hooks it was recorded for.
    existing = _without_codex_hook_trust(existing, _recorded_codex_hook_trust(state))
    chunks = _drop_recorded_sync_hook_chunk(
        _config_chunks(existing), recorded_sync_hook
    )
    chunks = _drop_recorded_sync_hook_chunk(
        chunks, recorded_stop_sync_hook, _CODEX_STOP_HOOK_TABLE
    )
    chunks[0] = [_render_root_config(chunks[0], root_values)]
    preserved = "".join(
        "".join(chunk)
        for chunk in chunks
        if not chunk
        or not (
            _OWNED_CODEX_TABLE.match(chunk[0])
            # Only the receipt makes a matching group ours to remove; the
            # sync group must match its recorded rendering exactly.
            or (cost_hook_managed is True and _is_owned_cost_hook_chunk(chunk))
        )
    ).rstrip()
    restored_provider = "".join(previous_provider).strip()
    updated = (
        f"{preserved}\n\n{restored_provider}\n"
        if restored_provider
        else f"{preserved}\n"
        if preserved
        else ""
    )

    if updated:
        try:
            tomllib.loads(updated)
        except tomllib.TOMLDecodeError as exc:
            raise click.ClickException(
                f"Could not restore Codex config {path}: {exc}"
            ) from None
    try:
        _restore_codex_sessions(path.parent, sessions)
    except (OSError, click.ClickException) as exc:
        _rollback_codex_sessions(path.parent, sessions)
        raise click.ClickException(
            f"Could not restore Codex config {path}: {exc}"
        ) from None
    try:
        _write_private_file(path, updated)
    except OSError as exc:
        _rollback_codex_sessions(path.parent, sessions)
        raise click.ClickException(
            f"Could not restore Codex config {path}: {exc}"
        ) from None
    try:
        if preexisting_router_sessions is None:
            # Receipts from before this snapshot existed cannot distinguish a
            # Router thread that predated configure from one created during it.
            # Preserve every unknown Router thread rather than risk silently
            # reassigning user-owned history.
            preexisting_router_sessions = _preexisting_codex_router_session_ids(
                path.parent
            )
        _reclaim_codex_router_sessions(
            path.parent,
            sessions,
            _codex_restored_provider(root_values),
            preexisting_router_sessions=preexisting_router_sessions,
        )
    except (OSError, sqlite3.Error, click.ClickException) as exc:
        # Raised rather than warned so the receipt below survives. A locked
        # session index is the ordinary cause and it clears on its own, but
        # without the receipt there is nothing left to retry from and those
        # conversations stay hidden for good.
        message = exc.message if isinstance(exc, click.ClickException) else exc
        raise click.ClickException(
            f"Restored the Codex configuration, but could not move the "
            f"conversations created while Ramp Router was configured: {message}. "
            "Close Codex and run this command again to finish."
        ) from None
    try:
        router_catalog = path.parent / CODEX_ROUTER_CATALOG
        if router_catalog_managed is not False and _is_unmodified(
            router_catalog, router_catalog_digest
        ):
            router_catalog.unlink(missing_ok=True)
        # The key outlives the config unless it is removed here, leaving a
        # live credential on disk after the user asked for it to be undone.
        (path.parent / "ramp-router-key").unlink(missing_ok=True)
        (path.parent / "ramp-router-instructions.md").unlink(missing_ok=True)
        # Keep the script while anything still references it. Substring on
        # purpose: false positives just keep a small file on disk.
        if cost_hook_managed is True and CODEX_COST_HOOK not in updated:
            (path.parent / CODEX_COST_HOOK).unlink(missing_ok=True)
        # The values it holds are back at the root, so the profile would only
        # be a stale duplicate of the default. Removed by the name recorded at
        # configure time, and only while it still holds what was written then:
        # a profile the user has since edited is theirs to keep, and the
        # instructions file it points at has to stay with it.
        if isinstance(original_profile, str) and original_profile:
            profile_path = path.parent / Path(original_profile).name
            if _is_unmodified(profile_path, original_digest):
                profile_path.unlink(missing_ok=True)
                if isinstance(original_instructions, str) and original_instructions:
                    original_instructions_path = (
                        path.parent / Path(original_instructions).name
                    )
                    if _is_unmodified(
                        original_instructions_path, original_instructions_digest
                    ):
                        original_instructions_path.unlink(missing_ok=True)
                if isinstance(original_catalog, str) and original_catalog:
                    catalog_path = path.parent / Path(original_catalog).name
                    if _is_unmodified(catalog_path, original_catalog_digest):
                        catalog_path.unlink(missing_ok=True)
        state_path.unlink()
    except OSError as exc:
        raise click.ClickException(
            f"Restored Codex config but could not remove Ramp Router state: {exc}"
        ) from None


def _codex_config_path() -> Path:
    codex_home = Path(os.environ.get("CODEX_HOME", Path.home() / ".codex"))
    return codex_home.expanduser() / "config.toml"


# The one credential copy both Conductor wrappers read at launch time.
CONDUCTOR_KEY_FILENAME = "ramp-router-key"
CONDUCTOR_CODEX_HOME = "codex-home"
# The wrapper parks the CODEX_HOME it found here before pointing Codex at the
# isolated home, so anything run inside a Conductor session — the sync hook
# above all — can still find the user's own Codex setup.
CONDUCTOR_ORIGINAL_CODEX_HOME_ENV = "RAMP_CONDUCTOR_ORIGINAL_CODEX_HOME"
# The launcher keys in Conductor's settings this setup owns. Everything else
# in settings.toml — the user's git, model, and script preferences — passes
# through untouched.
_CONDUCTOR_OWNED_SETTINGS_KEYS = (
    "claude_code_executable_path",
    "codex_executable_path",
)
_OWNED_CONDUCTOR_SETTINGS_LINE = re.compile(
    r"^\s*[\"']?(?:claude_code_executable_path|codex_executable_path)[\"']?\s*="
)


def _conductor_state_path(path: Path) -> Path:
    return path.parent / "ramp-router-state.json"


def _conductor_settings_target(path: Path) -> Path:
    """Resolve where a settings rewrite must land.

    A dotfiles-managed settings file is a symlink; the atomic replace would
    otherwise swap the link itself for a regular file and quietly detach
    Conductor from the managed target, which no restore would reconnect.
    """
    return path.resolve() if path.is_symlink() else path


def _conductor_receipt_enrolls(state_path: Path) -> bool:
    """Report whether a Conductor receipt describes a live, completed setup.

    Enrollment happens before any receipt parsing on the refresh path, so an
    optimistic answer would let refresh act on a receipt it cannot restore
    from: a terminal teardown mark (the restore may already have completed),
    a corrupt document, or one missing the snapshot or ownership records must
    all keep Conductor out of refresh and credential reuse. Explicit
    configure and unconfigure still read the receipt themselves and surface
    the corruption.
    """
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(state, dict) or state.get("unconfigured") is True:
        return False
    if state.get("pending"):
        # A generation is mid-write: configure publishes the receipt for the
        # new endpoint before the credential beside it is replaced, so a
        # refresh here could pair the old key with the new endpoint, or
        # rebuild the previous setup over the requested one. Explicit
        # configure and unconfigure are the recovery paths for an
        # interrupted attempt.
        return False
    base_url = state.get("base_url")
    written = state.get("written")
    return (
        isinstance(base_url, str)
        and bool(base_url.strip())
        and isinstance(state.get("settings"), dict)
        and isinstance(written, dict)
        and all(
            isinstance(written.get(key), str) for key in _CONDUCTOR_OWNED_SETTINGS_KEYS
        )
    )


@contextmanager
def _conductor_settings_lock(path: Path):
    """Serialize every Conductor setup transaction against one settings file.

    Configure, refresh, and unconfigure each read-check-write the settings
    and the Router artifacts beside them, so an unserialized overlap — a
    detached session-start refresh against an unconfigure, say — could
    resurrect a setup the user just removed or drop a concurrent edit.

    The lock file sits beside the settings and derives from nothing else,
    so every process targeting the same settings takes the same lock
    whatever its own config root is. It is never unlinked: replacing a lock
    file under a waiting transaction would split the lock across two
    inodes. Detection knows to ignore a directory holding only this file.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    with claude_code.advisory_lock(path.parent / conductor.LOCK_FILENAME):
        yield


def _conductor_claude_wrapper(key_path: Path, base_url: str | None) -> str:
    """Render the launcher that routes Conductor's Claude Code through Router.

    Conductor spawns its vendored Claude Code with the user's environment, so
    the endpoint and credential ride the same environment variables the
    Claude Code setup writes into settings.json — without touching the
    user's own ~/.claude. The credential is read at launch time, so a
    refresh that rewrites the key file needs no wrapper rewrite.
    """
    claude = conductor.vendored_binary("claude")
    custom_headers = (
        f"{GATEWAY_CLIENT_HEADER}: {claude_code.GATEWAY_CLIENT_HEADER_VALUE}\n"
        f"{claude_code.RAMP_CLI_VERSION_HEADER}: {__version__}"
    )
    return f"""#!/bin/sh
# Written by `ramp router configure conductor`.
# Routes Conductor's vendored Claude Code through Ramp Router.
# Remove with `ramp router unconfigure conductor`.
ANTHROPIC_AUTH_TOKEN="$(/bin/cat {shlex.quote(str(key_path))})" || exit 1
export ANTHROPIC_AUTH_TOKEN
export ANTHROPIC_BASE_URL={shlex.quote(_router_host(base_url))}
export ANTHROPIC_CUSTOM_HEADERS={shlex.quote(custom_headers)}
export CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1
unset ANTHROPIC_API_KEY
exec {shlex.quote(str(claude))} "$@"
"""


def _conductor_codex_wrapper(codex_home: Path) -> str:
    """Render the launcher that routes Conductor's Codex through Router.

    Codex reads its provider from CODEX_HOME, so the wrapper points the
    vendored binary at a Router-owned home whose config declares the Router
    provider — leaving the user's own ~/.codex setup untouched.
    """
    codex = conductor.vendored_binary("codex")
    return f"""#!/bin/sh
# Written by `ramp router configure conductor`.
# Routes Conductor's vendored Codex through Ramp Router by pointing it at a
# Router-owned CODEX_HOME.
# Remove with `ramp router unconfigure conductor`.
export {CONDUCTOR_ORIGINAL_CODEX_HOME_ENV}="${{CODEX_HOME:-}}"
export CODEX_HOME={shlex.quote(str(codex_home))}
exec {shlex.quote(str(codex))} "$@"
"""


def _conductor_codex_home_config(
    codex_home: Path,
    provider: str,
    default_model: str,
    instructions_path: Path | None = None,
    standalone_codex_home: Path | None = None,
) -> str:
    """Render the config for the Router-owned CODEX_HOME Conductor spawns.

    ``provider`` is the same block written into a user's own Codex, repository
    agent included, so Router answers with the catalog shape Codex expects and
    Conductor's turns get repository tags too; the catalog snapshot keeps the
    picker authoritative between refreshes, exactly as it does for the
    first-party Codex setup.
    """
    catalog_path = codex_home / CODEX_ROUTER_CATALOG
    root_lines = "".join(
        f"{key} = {json.dumps(value)}\n"
        for key, value in (
            ("model", default_model),
            ("model_provider", ROUTER_PROVIDER),
            ("model_catalog_json", str(catalog_path)),
            (
                "model_instructions_file",
                str(instructions_path) if instructions_path else None,
            ),
        )
        if value is not None
    )
    rendered = f"{root_lines}\n{provider}"
    # The same session-start sync the first-party Codex setup registers: the
    # vendored Codex hosts this home, so the codex-shaped hook output is the
    # right one, and the detached refresh it spawns covers every enrolled
    # client — including this setup's catalog, prompt, and default model.
    # The hook runs inside the wrapper's environment, where CODEX_HOME names
    # this isolated home; the sync is handed the user's own Codex home
    # instead, or the detached refresh would look for the standalone setup
    # here, find no receipt, and skip it while holding the cooldown.
    sync_command = _conductor_sync_hook_command(
        standalone_codex_home or Path.home() / ".codex"
    )
    if sync_command is not None:
        rendered += f"\n{_render_codex_sync_hook_group(sync_command)}"
    return rendered


def _standalone_codex_home(codex_home: Path, recorded: object) -> Path:
    """Locate the user's own Codex home for the sync hook to refresh.

    From a normal shell the environment answers, custom CODEX_HOME included.
    From inside a Conductor session the environment names this isolated home,
    so the receipt's earlier answer is carried forward; failing that, the
    original value the wrapper parked; failing that, the default.
    """
    from_environment = _codex_config_path().parent
    if not _same_path(from_environment, codex_home):
        return from_environment
    if isinstance(recorded, str) and recorded.strip():
        return Path(recorded)
    parked = os.environ.get(CONDUCTOR_ORIGINAL_CODEX_HOME_ENV, "").strip()
    if parked:
        return Path(parked).expanduser()
    return Path.home() / ".codex"


def _conductor_sync_hook_command(standalone_codex_home: Path) -> str | None:
    if os.name == "nt":
        return None
    executable = router_sync_module.ramp_executable()
    if executable is None:
        return None
    quoted = shlex.quote(str(executable))
    # Expanded when the hook runs: the wrapper parks the CODEX_HOME each
    # session was launched with, so a standalone home that differs from the
    # one recorded at configure time still gets refreshed.
    fallback = _double_quoted(str(standalone_codex_home))
    home_value = f'"${{{CONDUCTOR_ORIGINAL_CODEX_HOME_ENV}:-{fallback}}}"'
    return (
        f"[ -x {quoted} ] && CODEX_HOME={home_value} {quoted} "
        f"{router_sync_module.SYNC_HOOK_MARKER} --client {CODEX_CLIENT_NAME} || true"
    )


def _double_quoted(value: str) -> str:
    """Escape a value for use inside a POSIX double-quoted string."""
    return re.sub(r'([\\"$`])', r"\\\1", value)


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except OSError:
        return left == right


def _toml_lines(text: str) -> list[str]:
    """Split TOML text into lines, keeping their endings.

    Only LF (and CRLF) ends a TOML line. ``str.splitlines`` also breaks on
    U+2028, U+0085 and friends, which TOML treats as ordinary comment or
    string content, so splitting there would desync string tracking.
    """
    return _TOML_LINE.findall(text)


def _toml_line_string_state(line: str, open_string: str | None) -> str | None:
    """Return the multiline string still open after ``line``, if any.

    ``open_string`` is the triple-quote delimiter of a multiline string
    open at the start of the line. Tracks every TOML string form, so a
    delimiter inside another kind of string, or inside a comment, is
    content, not a boundary.
    """
    index, length = 0, len(line)
    while index < length:
        char = line[index]
        if open_string is not None:
            if open_string == '"""' and char == "\\":
                index += 2
            elif line.startswith(open_string, index):
                index += 3
                # Up to two adjacent quotes belong to the content: """a"""""
                extra = 0
                while extra < 2 and index < length and line[index] == open_string[0]:
                    index += 1
                    extra += 1
                open_string = None
            else:
                index += 1
        elif char == "#":
            break
        elif line.startswith('"""', index) or line.startswith("'''", index):
            open_string = line[index : index + 3]
            index += 3
        elif char in ('"', "'"):
            index += 1
            while index < length and line[index] not in (char, "\n"):
                index += 2 if char == '"' and line[index] == "\\" else 1
            index += 1
        else:
            index += 1
    return open_string


def _loads_toml_for_comparison(text: str) -> dict:
    """Parse TOML so that an unchanged value always compares equal.

    Floats keep their source text: two parses of ``nan`` are unequal as
    floats. The tag tuple is something TOML itself never produces, so a float
    cannot match a string that happens to spell it.
    """
    return tomllib.loads(text, parse_float=lambda raw: ("float", raw))


def _toml_root_span(lines: list[str]) -> tuple[set[int], int]:
    """Locate the root-scope lines a rewrite may touch.

    Returns the indexes of root lines that are not inside a multiline string,
    and the index of the first table header. A multiline string's body is
    user prose to the parser, so a line in it that looks like an owned key or
    a table header must neither be dropped nor end the root scope.
    """
    editable: set[int] = set()
    open_string: str | None = None
    for index, line in enumerate(lines):
        if open_string is None:
            if _TABLE_HEADER.match(line):
                return editable, index
            editable.add(index)
        open_string = _toml_line_string_state(line, open_string)
    return editable, len(lines)


def _render_conductor_settings(settings_text: str, values: dict[str, str]) -> str:
    """Rewrite Conductor's settings with the owned launcher keys replaced.

    Only root-scope lines for the two owned keys are dropped; every other
    byte — comments, formatting, tables — passes through unchanged, the same
    contract the Codex rewrite keeps for config.toml. TOML requires root
    keys before the first table header, so the owned lines land there.
    """
    lines = _toml_lines(settings_text)
    editable, header_index = _toml_root_span(lines)
    root = "".join(
        line
        for index, line in enumerate(lines[:header_index])
        if index not in editable or not _OWNED_CONDUCTOR_SETTINGS_LINE.match(line)
    )
    if root and not root.endswith("\n"):
        root += "\n"
    owned = "".join(f"{key} = {json.dumps(value)}\n" for key, value in values.items())
    return root + owned + "".join(lines[header_index:])


def _verified_conductor_settings(
    settings_text: str, values: dict[str, str], path: Path
) -> str:
    """Render the settings rewrite and prove it means what it says.

    The line filter is deliberately simple, so a document whose structure
    defeats it could drop or displace user content while still parsing.
    Proof comes from the parser, not the filter: the rendered document must
    carry exactly the owned launcher keys requested, and every value this
    setup does not own must parse identically to how it parsed before.
    Whatever a future TOML construct does to the filter, a silent change to
    the user's settings becomes a refusal.
    """
    rendered = _render_conductor_settings(settings_text, values)
    try:
        original = _loads_toml_for_comparison(settings_text)
        parsed = _loads_toml_for_comparison(rendered)
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(
            f"Rewriting the Conductor settings at {path} would produce "
            f"invalid TOML ({exc}); no changes were made."
        ) from None
    if any(
        parsed.get(key) != values.get(key) for key in _CONDUCTOR_OWNED_SETTINGS_KEYS
    ):
        raise click.ClickException(
            f"The structure of the Conductor settings at {path} defeated the "
            "launcher rewrite; no changes were made. Move any unusual "
            "root-level content below a table header and try again."
        )
    owned = set(_CONDUCTOR_OWNED_SETTINGS_KEYS)
    if {k: v for k, v in original.items() if k not in owned} != {
        k: v for k, v in parsed.items() if k not in owned
    }:
        raise click.ClickException(
            f"Rewriting the Conductor settings at {path} would alter settings "
            "this setup does not own; no changes were made. Move any unusual "
            "root-level content below a table header and try again."
        )
    return rendered


def _read_conductor_settings(path: Path) -> tuple[str, dict]:
    """Read Conductor's settings, refusing to edit a file TOML cannot parse."""
    try:
        settings_text = path.read_text(encoding="utf-8") if path.exists() else ""
    except (OSError, UnicodeError) as exc:
        raise click.ClickException(
            f"Could not read the Conductor settings at {path}: {exc}"
        ) from None
    try:
        return settings_text, tomllib.loads(settings_text)
    except tomllib.TOMLDecodeError as exc:
        raise click.ClickException(
            f"The Conductor settings at {path} are not valid TOML: {exc}"
        ) from None


def _configure_conductor(
    path: Path,
    api_key: str,
    default_model: str,
    base_url: str | None = None,
    require_receipt: bool = False,
    lock_held: bool = False,
    *,
    models: list[RouterModel],
) -> None:
    """Point Conductor's vendored agents at Ramp Router.

    Conductor is a launcher rather than a model client: each workspace spawns
    the Claude Code and Codex binaries it vendors, and its settings accept
    replacement executables for both. This writes two wrappers under the
    Router-owned ~/.conductor/ramp-router/ — Claude Code routed by
    environment, Codex through an isolated CODEX_HOME — and points the
    settings at them, so Conductor's Router setup is added and removed
    independently of the user's own Claude Code and Codex setups.
    """
    if not conductor.host_is_supported():
        raise click.ClickException("Conductor is only available on macOS.")
    # Everything slow happens before the settings lock is taken: a bad key or
    # unreachable Router leaves no partial setup behind, and the lock never
    # waits on the network.
    vendored_codex = conductor.vendored_binary("codex")
    router_catalog = _render_codex_catalog(
        _fetch_codex_catalog(api_key, base_url=base_url),
        default_model,
        models,
        native_windows=_codex_bundled_context_windows(
            vendored_codex if vendored_codex.is_file() else None
        ),
    )
    harness_prompt = _codex_harness_prompt_from(
        # Only the binary Conductor actually spawns: a standalone Codex on
        # PATH may be another version, and its prompt would then outlive the
        # preconfigure and mismatch the vendored binary once it arrives.
        vendored_codex if vendored_codex.is_file() else None,
        default_model,
        # The isolated home is fresh, so the native bundled prompt is the
        # right one — and the binary consulted may itself already be pointed
        # at Router, whose catalog carries no instructions at all.
        bundled=True,
        router_models=models,
    )
    artifacts = path.parent / "ramp-router"
    codex_home = artifacts / CONDUCTOR_CODEX_HOME
    key_path = artifacts / CONDUCTOR_KEY_FILENAME
    # The repository agent's endpoint and local credential, chosen like the
    # first-party Codex setup's. The direct endpoint and key file whenever
    # the agent is off or not answering, so this fails open.
    codex_provider = _codex_provider(
        key_path, base_url, repository_attribution=True, api_key=api_key
    )
    wrappers = {
        "claude_code_executable_path": (
            artifacts / "claude-code",
            _conductor_claude_wrapper(key_path, base_url),
        ),
        "codex_executable_path": (
            artifacts / "codex",
            _conductor_codex_wrapper(codex_home),
        ),
    }
    written = {key: str(wrapper) for key, (wrapper, _) in wrappers.items()}
    # Refresh already holds the settings lock around its reads and this
    # write; the advisory flock is per open file and not reentrant, so it
    # routes around a second acquisition instead of deadlocking on it.
    transaction = nullcontext() if lock_held else _conductor_settings_lock(path)
    with transaction:
        previous_state = _read_state_file(_conductor_state_path(path))
        if require_receipt and not _conductor_receipt_enrolls(
            _conductor_state_path(path)
        ):
            # A concurrent unconfigure finished between refresh's enrollment
            # scan and this lock: nothing is left to refresh, and rebuilding
            # the setup here would resurrect what the user just removed. A
            # receipt that survives but cannot vouch for a restore — torn
            # down, corrupt, or incomplete — backs refresh off the same way,
            # since a refresh over it could poison the restore snapshot.
            raise click.ClickException(
                "Ramp Router is no longer configured in Conductor."
            )
        # Read inside the lock and after the network work, so nothing edits
        # the settings between this read and the write below.
        settings_text, parsed = _read_conductor_settings(path)
        previous = previous_state.get("settings")
        if not isinstance(previous, dict):
            previous = {}
        # What the first configure found: the settings file may be this
        # command's own creation on a machine being preconfigured, and
        # unconfigure should not leave an empty one behind for detection to
        # read as an installed Conductor.
        created = previous_state.get("created")
        if not isinstance(created, dict):
            # lexists: a user's symlink whose target does not exist yet is
            # still the user's, and must never be unlinked as ours.
            created = {"settings_file": not os.path.lexists(path)}
        standalone_codex_home = _standalone_codex_home(
            codex_home, previous_state.get("standalone_codex_home")
        )
        recorded = previous_state.get("written")
        if not isinstance(recorded, dict):
            recorded = {}
        values = dict(written)
        for key in _CONDUCTOR_OWNED_SETTINGS_KEYS:
            if key not in previous:
                # The first configure records what stood here; repeat
                # configures carry it forward, so unconfigure restores the
                # pre-Router launchers rather than an earlier run's wrappers.
                # Our own wrapper path is never the user's launcher: a repair
                # configure over a lost receipt must not snapshot the active
                # Router setup as what unconfigure should restore.
                value = parsed.get(key)
                previous[key] = (
                    {"present": True, "value": value}
                    if isinstance(value, str) and value != written[key]
                    else {"present": False}
                )
            current = parsed.get(key)
            if require_receipt:
                if isinstance(current, str) and current != recorded.get(key):
                    # The user re-pointed this launcher since configure.
                    # Refresh keeps the artifacts fresh for whenever they
                    # point back, but re-imposing the wrapper would undo
                    # their choice; only an explicit configure does that.
                    values[key] = current
                elif current is None and isinstance(recorded.get(key), str):
                    # The user deleted this launcher line since configure;
                    # writing the wrapper back would reverse that removal.
                    values.pop(key, None)
        rendered = _verified_conductor_settings(settings_text, values, path)
        receipt = {
            "base_url": (base_url or router_base_url()).rstrip("/"),
            "settings": previous,
            "written": written,
            "created": created,
            "standalone_codex_home": str(standalone_codex_home),
        }
        # Conductor rewrites its own settings file, so the private-file
        # mode would be surprising here; the file holds no secret. An
        # existing file keeps whatever mode the user gave it.
        settings_target = _conductor_settings_target(path)
        try:
            settings_mode = stat.S_IMODE(settings_target.stat().st_mode)
        except OSError:
            settings_mode = 0o644
        try:
            codex_home.mkdir(parents=True, exist_ok=True)
            # The receipt lands first, marked pending: an interruption after
            # it leaves a setup unconfigure knows how to remove, while the
            # mark keeps refresh and credential reuse away from a generation
            # whose endpoint and key are not yet the same generation.
            _write_private_file(
                _conductor_state_path(path),
                json.dumps({**receipt, "pending": True}, indent=2) + "\n",
            )
            _write_private_file(key_path, api_key)
            for wrapper, content in wrappers.values():
                _write_private_file(wrapper, content)
                wrapper.chmod(0o755)
            instructions_path = codex_home / "ramp-router-instructions.md"
            if harness_prompt is not None:
                _write_private_file(instructions_path, harness_prompt)
            else:
                instructions_path.unlink(missing_ok=True)
            _write_private_file(
                codex_home / "config.toml",
                _conductor_codex_home_config(
                    codex_home,
                    codex_provider,
                    default_model,
                    instructions_path=(
                        instructions_path if harness_prompt is not None else None
                    ),
                    standalone_codex_home=standalone_codex_home,
                ),
            )
            _write_private_file(codex_home / CODEX_ROUTER_CATALOG, router_catalog)
            # The settings write is the activation step, so it lands last:
            # every artifact a wrapper references already exists once
            # Conductor can spawn one.
            _write_private_file(settings_target, rendered)
            settings_target.chmod(settings_mode)
            # Promotion: key, artifacts, and settings now all describe this
            # generation, so the receipt may enroll it.
            _write_private_file(
                _conductor_state_path(path), json.dumps(receipt, indent=2) + "\n"
            )
        except OSError as exc:
            raise click.ClickException(
                f"Could not write the Conductor Router setup: {exc}"
            ) from None


def _unconfigure_conductor(path: Path) -> None:
    state_path = _conductor_state_path(path)
    if not state_path.exists():
        raise click.ClickException("Ramp Router is not configured in Conductor.")
    with _conductor_settings_lock(path):
        state = _read_state_file(state_path)
        written = state.get("written")
        if not isinstance(written, dict) or any(
            not isinstance(written.get(key), str)
            for key in _CONDUCTOR_OWNED_SETTINGS_KEYS
        ):
            # An unreadable receipt cannot say which launcher values are
            # Router's, so a restore here could mistake the wrappers for user
            # replacements and keep them while deleting the files they run.
            # Failing closed leaves a working setup and a repair path.
            raise click.ClickException(
                f"The Conductor Router receipt at {state_path} is unreadable. "
                "Run 'ramp router configure conductor' to repair it, then "
                "unconfigure again."
            )
        previous = state.get("settings")
        if not isinstance(previous, dict):
            previous = {}
        created = state.get("created")
        if not isinstance(created, dict):
            created = {}
        # The teardown mark lands before anything is restored or removed: an
        # interruption anywhere past this point leaves a receipt refresh will
        # not enroll, while a rerun of unconfigure still finishes the
        # cleanup from the same records.
        try:
            _write_private_file(
                state_path, json.dumps({**state, "unconfigured": True}, indent=2) + "\n"
            )
        except OSError as exc:
            raise click.ClickException(
                f"Could not remove the Conductor Router setup: {exc}"
            ) from None
        settings_text, parsed = _read_conductor_settings(path)
        values: dict[str, str] = {}
        for key in _CONDUCTOR_OWNED_SETTINGS_KEYS:
            current = parsed.get(key)
            if isinstance(current, str) and current != written.get(key):
                # The user re-pointed this launcher since configure; their
                # edit outranks the restore, the same way the other agents
                # keep user changes to owned settings.
                values[key] = current
                continue
            prior = previous.get(key)
            if (
                isinstance(prior, dict)
                and prior.get("present")
                and isinstance(prior.get("value"), str)
            ):
                values[key] = prior["value"]
        artifacts = path.parent / "ramp-router"
        codex_home = artifacts / CONDUCTOR_CODEX_HOME
        # A file this command created is removed only while it still holds
        # nothing but the owned keys: preferences Conductor or the user added
        # since are theirs, and the file stays for them.
        remainder = _render_conductor_settings(settings_text, {}).strip()
        remove_created_file = (
            bool(created.get("settings_file")) and not values and not remainder
        )
        try:
            if remove_created_file:
                path.unlink(missing_ok=True)
            elif path.exists() or values:
                settings_target = _conductor_settings_target(path)
                try:
                    settings_mode = stat.S_IMODE(settings_target.stat().st_mode)
                except OSError:
                    settings_mode = 0o644
                _write_private_file(
                    settings_target,
                    _verified_conductor_settings(settings_text, values, path),
                )
                settings_target.chmod(settings_mode)
            for stale in (
                artifacts / "claude-code",
                artifacts / "codex",
                artifacts / CONDUCTOR_KEY_FILENAME,
                codex_home / "config.toml",
                codex_home / CODEX_ROUTER_CATALOG,
                codex_home / "ramp-router-instructions.md",
            ):
                stale.unlink(missing_ok=True)
            for directory in (codex_home, artifacts):
                # The isolated home accumulates Codex's own session state
                # while Conductor runs; that is the user's history, so the
                # directories leave only when nothing else lives in them.
                try:
                    directory.rmdir()
                except OSError:
                    pass
            state_path.unlink(missing_ok=True)
        except OSError as exc:
            raise click.ClickException(
                f"Could not remove the Conductor Router setup: {exc}"
            ) from None


@contextmanager
def codex_config_lock(path: Path):
    """Serialize every read-modify-write of the Codex config.toml.

    The file is rewritten whole from an in-memory snapshot, so every writer —
    `ramp router configure codex`/`refresh`/`unconfigure` and
    `ramp codex compaction` — must share this one lock or the last replacement
    silently drops the other writer's change.
    """
    with claude_code.advisory_lock(path.parent / ".ramp-codex-config.lock"):
        yield


@contextmanager
def _hermes_config_lock():
    """Serialize every Hermes setup transaction against one Hermes home.

    Configure, refresh, and unconfigure each read-check-write the Hermes
    config, the .env credential, and the receipt as one logical transaction;
    without the lock a session-start detached refresh interleaving with an
    unconfigure can re-enroll Hermes mid-restore or send the credential to a
    just-restored pre-Router endpoint.
    """
    lock_dir = hermes_agent.hermes_home()
    lock_dir.mkdir(parents=True, exist_ok=True)
    with claude_code.advisory_lock(lock_dir / ".ramp-router-hermes.lock"):
        yield


def _statusline_origin(base_url: str | None = None) -> str:
    """The origin serving the cost scripts and their session-usage endpoint.

    The data plane behind the agents' base URLs serves neither, which is why
    ROUTER_BASE_URL is written explicitly. An explicitly configured UI URL
    wins; otherwise known deployments map to their dashboard, and any other
    base URL names a single-origin deployment serving everything itself.
    """
    configured_ui = os.environ.get(ROUTER_UI_URL_ENV, "").strip()
    if configured_ui:
        return configured_ui.rstrip("/")
    base = (base_url or router_base_url()).rstrip("/")
    known = KNOWN_DEPLOYMENT_UI_URLS.get(base)
    if known:
        return known
    return base.removesuffix("/v1").rstrip("/")


def router_ui_url() -> str:
    """Return the browser origin paired with the configured Router.

    A key minted on one deployment's dashboard is not valid on another
    gateway, so the handoff follows the same resolution as dashboard links.
    """
    return _statusline_origin()


def _fetch_configure_summary(
    api_key: str, *, base_url: str | None = None
) -> RouterConfigureSummary | None:
    """Fetch the key owner's configure-time credits and strategy state.

    The summary is an extra, so every failure reads as "no lines" rather than
    an error at the end of an otherwise successful configure.
    """
    url = (
        f"{_statusline_origin(base_url)}/session-usage/usage/balance"
        "?include_strategy_settings=true"
    )
    try:
        response = httpx.get(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                **_router_telemetry_headers(),
            },
            timeout=5,
        )
        if response.status_code != 200:
            return None
        payload = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None

    remaining_credits = None
    balance = payload.get("balance")
    if isinstance(balance, dict):
        remaining = balance.get("remaining_credit_usd")
        if isinstance(remaining, str):
            try:
                parsed = Decimal(remaining)
            except InvalidOperation:
                pass
            else:
                if parsed.is_finite():
                    remaining_credits = parsed

    switchyard_enabled = payload.get("switchyard_routing_enabled")
    if not isinstance(switchyard_enabled, bool):
        switchyard_enabled = None
    cost_efficient_enabled = payload.get("cost_efficient_routing_enabled")
    if not isinstance(cost_efficient_enabled, bool):
        cost_efficient_enabled = None

    if (
        remaining_credits is None
        and switchyard_enabled is None
        and cost_efficient_enabled is None
    ):
        return None
    return RouterConfigureSummary(
        remaining_credits=remaining_credits,
        switchyard_routing_enabled=switchyard_enabled,
        cost_efficient_routing_enabled=cost_efficient_enabled,
    )


def _strategy_savings_notice(
    *,
    switchyard_routing_enabled: bool | None,
    cost_efficient_routing_enabled: bool | None,
) -> str | None:
    switchyard_missing = switchyard_routing_enabled is False
    cost_efficient_missing = cost_efficient_routing_enabled is False
    if switchyard_missing and cost_efficient_missing:
        return (
            "Enable Nvidia NeMo Switchyard and Cost-Efficient strategies with "
            "'ramp router strategies' for cost savings"
        )
    if switchyard_missing:
        return (
            "Enable the Nvidia NeMo Switchyard strategy with "
            "'ramp router strategies' for cost savings"
        )
    if cost_efficient_missing:
        return (
            "Enable the Cost-Efficient strategy with 'ramp router strategies' "
            "for cost savings"
        )
    return None


def _format_credits_usd(value: Decimal) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _install_claude_code_statusline(
    settings_file: Path, base_url: str | None = None
) -> str | None:
    """Install Router's cost status line for Claude Code, when possible.

    Returns the command to configure, or None when the status line cannot be
    installed here. A failure is a notice rather than an error: the status
    line is an extra, and it must never fail an otherwise working configure.
    """
    if not router_settings.harness_widget_enabled():
        return None
    # A Windows short form exists only for an existing folder, and first-time
    # setup may not have created the settings folder yet.
    with contextlib.suppress(OSError):
        claude_code.statusline_path(settings_file).parent.mkdir(
            parents=True, exist_ok=True
        )
    command = claude_code.statusline_command(settings_file)
    if command is None:
        _skip_statusline(_NO_WINDOWS_COMMAND)
        return None
    url = f"{_statusline_origin(base_url)}/claude-code-statusline"
    script_path = claude_code.statusline_path(settings_file)
    if not _install_cost_script(url, script_path, _skip_statusline):
        return None
    return command


def _skip_statusline(reason: str) -> None:
    # Written to stderr so agent-mode JSON on stdout stays parseable.
    click.echo(f"Skipping the Claude Code Router status line: {reason}.", err=True)


def _install_cost_script(
    url: str, script_path: Path, skip: Callable[[str], None]
) -> bool:
    """Download one Router cost script, refreshing it on every run.

    A failure warns through the caller's skip notice and keeps the old copy.
    """
    if not _cost_script_runtime_available(skip):
        return False
    try:
        response = httpx.get(
            url,
            headers={"Accept": "text/plain", **_router_telemetry_headers()},
            timeout=10,
        )
        response.raise_for_status()
        script = response.text
    except (httpx.HTTPError, ValueError):
        script = ""
    # The shebang check rejects WAF block pages and misrouted responses.
    if not script.startswith("#!"):
        skip(f"it could not be downloaded from {url}")
        return False
    return _write_cost_script(script, script_path, skip)


# Why a Windows cost-script command is None; see cost_script.
_NO_WINDOWS_COMMAND = (
    "the path to ramp or to the script cannot be written into a Windows command"
)


def _cost_script_runtime_available(skip: Callable[[str], None]) -> bool:
    """Report whether this platform can execute the bundled Python scripts."""
    if os.name == "nt":
        # The python3 shebang means nothing to Windows, so the agents run the
        # scripts through `ramp router run-cost-script` instead.
        return True
    if not shutil.which("python3"):
        skip("python3 was not found on PATH")
        return False
    return True


def _write_cost_script(
    script: str, script_path: Path, skip: Callable[[str], None]
) -> bool:
    """Atomically install a trusted cost script and make it executable."""
    try:
        script_path.parent.mkdir(parents=True, exist_ok=True)
        # Temp file + rename, so a partial download can't clobber a working script.
        _write_private_file(script_path, script)
        script_path.chmod(0o755)
    except OSError as exc:
        skip(str(exc))
        return False
    return True


def _install_codex_cost_hook(path: Path, base_url: str | None = None) -> str | None:
    """Download Router's Codex cost hook, when possible, and return its Stop command.

    Returns None when the hook cannot be installed here, which registers
    nothing and leaves any existing registration and installed copy alone: a
    refresh that cannot download keeps the working script, and a fresh
    configure that cannot download never registers a Stop hook pointing at a
    missing file — the next successful refresh completes the setup.

    Downloaded from the dashboard origin, same as the statusline installer.
    """
    if not router_settings.harness_widget_enabled():
        return None
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
    command = _codex_cost_hook_command(path.parent, base_url)
    if command is None:
        _skip_codex_cost_hook(_NO_WINDOWS_COMMAND)
        return None
    url = f"{_statusline_origin(base_url)}/codex-cost-hook"
    hook_path = path.parent / CODEX_COST_HOOK
    if not _install_cost_script(url, hook_path, _skip_codex_cost_hook):
        return None
    return command


def _skip_codex_cost_hook(reason: str) -> None:
    # Written to stderr so agent-mode JSON on stdout stays parseable.
    click.echo(f"Skipping the Codex Router cost hook: {reason}.", err=True)


def _codex_cost_hook_command(home: Path, base_url: str | None = None) -> str | None:
    """The shell command Codex runs on Stop, with Router credentials wired in.

    None on Windows when no command can be written; see cost_script.
    """
    if os.name == "nt":
        # Codex runs Windows hooks through cmd.exe or PowerShell, neither with
        # `$(...)`, and Windows ignores the script's shebang: ramp reads the key
        # and runs it.
        executable = cost_script.windows_executable()
        return executable and cost_script.hook_command(
            executable,
            home / CODEX_COST_HOOK,
            key_file=home / "ramp-router-key",
            base_url=_statusline_origin(base_url),
        )
    command, args = _codex_key_command(home / "ramp-router-key")
    read_key = " ".join(shlex.quote(part) for part in (command, *args))
    # The key is read at run time from the private key file, never written
    # into config.toml; a missing file degrades to the hook's silent path.
    return (
        f'ROUTER_API_KEY="$({read_key} 2>/dev/null)" '
        f"ROUTER_BASE_URL={shlex.quote(_statusline_origin(base_url))} "
        f"{shlex.quote(str(home / CODEX_COST_HOOK))}"
    )


def _render_codex_cost_hook_group(command: str) -> str:
    """Render the [[hooks.Stop]] matcher group that registers the cost hook."""
    return f"""[[hooks.Stop]]
hooks = [{{ type = "command", command = {json.dumps(command)}, statusMessage = {json.dumps(CODEX_COST_HOOK_LABEL)} }}]
"""


# A leading NAME= word is an environment assignment, not the executable.
_ENV_ASSIGNMENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")


def _command_runs_cost_hook(command: str) -> bool:
    """Report whether a hook command's executable is the managed script.

    On Windows that is `ramp router run-cost-script`, given the script.
    """
    invocation = cost_script.invocation(command)
    if invocation is not None:
        return ntpath.basename(invocation[1]) == CODEX_COST_HOOK
    try:
        tokens = shlex.split(command)
    except ValueError:
        return False
    for token in tokens:
        # Skip env wrappers and their assignments; an unparsed env option
        # bails out as not-ours rather than risk claiming a user hook.
        if _ENV_ASSIGNMENT.match(token) or os.path.basename(token) == "env":
            continue
        if token.startswith("-"):
            return False
        # Only the executable counts: a path passed as an argument, or a
        # wrapper that merely resembles the name, is a reference.
        return os.path.basename(token) == CODEX_COST_HOOK
    return False


def _hook_group_commands(group: object) -> Iterator[str | None]:
    """Yield each hook entry's command in one parsed hook group, None if unreadable."""
    entries = group.get("hooks") if isinstance(group, dict) else None
    if not isinstance(entries, list):
        return
    for entry in entries:
        command = entry.get("command") if isinstance(entry, dict) else None
        yield command if isinstance(command, str) else None


def _is_owned_cost_hook_chunk(chunk: list[str]) -> bool:
    """Report whether one config chunk is a Stop group holding only the hook.

    TODO(ramp-cli#519 review): receipt-record the rendering like the sync group.
    """
    if not chunk or not _CODEX_STOP_HOOK_TABLE.match(chunk[0]):
        return False
    try:
        # The header line makes the chunk standalone-valid TOML.
        parsed = tomllib.loads("".join(chunk))
    except tomllib.TOMLDecodeError:
        return False
    hooks = parsed.get("hooks")
    groups = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(groups, list) or len(groups) != 1:
        return False
    commands = list(_hook_group_commands(groups[0]))
    # Shared groups are the user's; solo ones are replaceable, ours or
    # hand-written, because a duplicate would answer every Stop event twice.
    return bool(commands) and all(
        command is not None and _command_runs_cost_hook(command) for command in commands
    )


def _without_managed_cost_hook(config: str, receipt: dict) -> str:
    """Drop the Stop group the receipt says is ours; shared groups stay."""
    if receipt.get(CODEX_COST_HOOK_MANAGED_KEY) is not True:
        return config
    chunks = _config_chunks(config)
    kept = [chunk for chunk in chunks if not _is_owned_cost_hook_chunk(chunk)]
    if len(kept) == len(chunks):
        return config
    return "".join("".join(chunk) for chunk in kept).rstrip() + "\n"


def _codex_cost_hook_registered(config: dict) -> bool:
    """Report whether any Stop hook in the parsed config runs the script."""
    hooks = config.get("hooks")
    groups = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return False
    return any(
        command is not None and _command_runs_cost_hook(command)
        for group in groups
        for command in _hook_group_commands(group)
    )


def _register_codex_cost_hook(path: Path, config: str, command: str) -> str:
    """Append the hook's Stop group unless something already registers it."""
    try:
        if _codex_cost_hook_registered(tomllib.loads(config)):
            return config
    except tomllib.TOMLDecodeError:
        # The caller validates and reports against the document it writes.
        return config
    registered = f"{config}\n{_render_codex_cost_hook_group(command)}"
    try:
        tomllib.loads(registered)
    except tomllib.TOMLDecodeError:
        # E.g. an inline hooks table cannot take another [[hooks.Stop]] group;
        # the hook is an extra, so the user's layout wins.
        _skip_codex_cost_hook(
            f"the existing hooks in {path} could not take another entry"
        )
        return config
    return registered


def _render_codex_sync_hook_group(command: str) -> str:
    """Render the [[hooks.SessionStart]] group that keeps artifacts fresh.

    Deliberately no feature flag: hooks are stable and enabled by default
    since Codex 0.124.0, and older builds ignore an unflagged [[hooks.*]]
    group — the same exposure as the [[hooks.Stop]] cost hook. Writing
    `features.codex_hooks` ourselves would opt pre-0.124 users into an engine
    Codex marked under development, so a too-old Codex simply ignores this.
    """
    return f"""[[hooks.SessionStart]]
matcher = "startup|resume"
hooks = [{{ type = "command", command = {json.dumps(command)}, statusMessage = {json.dumps(CODEX_SYNC_HOOK_LABEL)} }}]
"""


def _render_codex_stop_sync_hook_group(command: str) -> str:
    """Render the [[hooks.Stop]] group that resets the model after each turn.

    A session's own ``/model`` pick lands in config.toml, where the next new
    session would inherit it. Rerunning the sync in Stop mode after every
    turn puts the admin default back before that can happen; the live
    session keeps the model it holds in memory. Same flag-free exposure as
    the SessionStart group and the cost hook.
    """
    return f"""[[hooks.Stop]]
hooks = [{{ type = "command", command = {json.dumps(command)}, statusMessage = {json.dumps(CODEX_STOP_SYNC_HOOK_LABEL)} }}]
"""


def _command_runs_session_sync(command: str, event: str | None = None) -> bool:
    return command_runs_session_sync(command, event)


def _sync_hook_chunk_digest(chunk_text: str) -> str:
    """Digest one hook group, ignoring the blank lines chunking absorbs."""
    return _content_digest(chunk_text.strip() + "\n")


def _is_recorded_sync_hook_chunk(
    chunk: list[str],
    recorded: object,
    table: re.Pattern[str] = _CODEX_SESSION_START_HOOK_TABLE,
) -> bool:
    """Report whether one chunk is exactly the sync group the receipt records.

    Only that rendering is ours; user-authored or user-edited groups never
    match, and the user-managed sentinel matches nothing.
    """
    if not chunk or not table.match(chunk[0]):
        return False
    if not isinstance(recorded, str) or not recorded:
        return False
    return _sync_hook_chunk_digest("".join(chunk)) == recorded


def _drop_recorded_sync_hook_chunk(
    chunks: list[list[str]],
    recorded: object,
    table: re.Pattern[str] = _CODEX_SESSION_START_HOOK_TABLE,
) -> list[list[str]]:
    """Drop one receipt-owned group, preserving byte-identical user copies."""
    preserved = []
    consumed = False
    for chunk in chunks:
        if not consumed and _is_recorded_sync_hook_chunk(chunk, recorded, table):
            consumed = True
            continue
        preserved.append(chunk)
    return preserved


def _codex_sync_hook_registered(
    config: dict, event_table: str = "SessionStart", event: str | None = None
) -> bool:
    """Report whether any hook group for the event in the parsed config runs the sync."""
    hooks = config.get("hooks")
    groups = hooks.get(event_table) if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return False
    # Any command actually invoking the sync makes registration stand down.
    # Ownership is only the receipt-recorded rendering; see
    # _is_recorded_sync_hook_chunk.
    return any(
        command is not None and _command_runs_session_sync(command, event)
        for group in groups
        for command in _hook_group_commands(group)
    )


def _register_codex_sync_hook(
    path: Path,
    config: str,
    command: str,
    receipt: dict,
    *,
    state_key: str = CODEX_SYNC_HOOK_STATE_KEY,
    event_table: str = "SessionStart",
    event: str | None = None,
    render=_render_codex_sync_hook_group,
) -> tuple[str, bool]:
    """Register the managed SessionStart group; return (config, receipt changed).

    The recorded group was already dropped, so an ordinary run appends a fresh
    rendering and records its digest — which is what repairs a stale ramp
    path. A surviving group that already invokes the sync is user-authored (or
    user-edited): it is left untouched, nothing is added, and the skip is
    recorded as user-managed. The Stop group registers through the same path
    with its own receipt key, event, and rendering.
    """
    try:
        already_registered = _codex_sync_hook_registered(
            tomllib.loads(config), event_table, event
        )
    except tomllib.TOMLDecodeError:
        # The caller validates and reports against the document it writes.
        return config, False
    if already_registered:
        if receipt.get(state_key) == SYNC_HOOK_USER_MANAGED:
            return config, False
        receipt[state_key] = SYNC_HOOK_USER_MANAGED
        return config, True
    rendered = render(command)
    registered = f"{config}\n{rendered}"
    try:
        tomllib.loads(registered)
    except tomllib.TOMLDecodeError:
        # E.g. an inline hooks table cannot take another group; the hook is
        # an extra, so the user's layout wins. Stderr keeps agent-mode JSON
        # on stdout parseable.
        click.echo(
            f"Skipping the Codex {event_table} sync hook: the existing hooks in "
            f"{path} could not take another entry.",
            err=True,
        )
        return config, False
    digest = _sync_hook_chunk_digest(rendered)
    if receipt.get(state_key) == digest:
        return registered, False
    receipt[state_key] = digest
    return registered, True


def _configure_claude_code(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None = None,
    selected_model: str | None = None,
    model_view: str = "compact",
    preserve_model_view_ownership: bool = False,
    expected_connection: tuple[str, str] | None = None,
    explicit_model: bool = False,
) -> str | None:
    """Write Claude Code's gateway settings and record how to undo them.

    ``expected_connection`` (key, base URL) makes a model-only edit fail
    instead of writing when the saved connection changed since it was read.
    ``explicit_model`` writes ``selected_model`` as the user's own choice even
    while a workspace default is in effect (see _resolve_claude_code_model).

    The default model is read from Router's Claude Code view of /v1/models
    rather than derived locally, because that view is what Claude Code's picker
    shows and a model written here must be an id it will recognize.
    """
    _require_truthful_claude_code_model_names()
    picker_options = _claude_code_picker_options(
        api_key, models, view=model_view, base_url=base_url
    )
    statusline = _install_claude_code_statusline(path, base_url)
    # Router's workspace default for this connection, asked at the origin the
    # setup's session-usage calls go to. Another network read, so it stays
    # outside the lock; the mapping onto Claude Code's ids happens inside.
    harnesses = admin_defaults.coding_agent_settings(
        api_key, _statusline_origin(base_url)
    )
    # Starts the installed Claude Code once per version (cached after), so it
    # also stays outside the lock.
    builtin_default = claude_code_default.builtin_default_model()
    router_fallback = _router_fallback_model("claude-code", api_key, base_url)
    # Read after the network calls, not before. The settings are rewritten as a
    # whole document, so anything Claude Code or the user changed while the
    # requests were in flight would be silently discarded by a stale snapshot.
    # The lock covers the whole read-modify-write for the same reason: another
    # writer landing between this read and the writes below would be discarded,
    # or left paired with a state receipt describing a different setup.
    with claude_code.settings_lock(path):
        if (
            expected_connection is not None
            and (
                _stored_router_api_key("claude-code", path),
                _stored_router_base_url("claude-code", path),
            )
            != expected_connection
        ):
            raise click.ClickException(
                "The Claude Code connection changed during the update. "
                "Reload before saving."
            )
        settings = claude_code.read_settings(path)
        state_path = claude_code.state_path(path)
        previous_state = claude_code.read_state(path) if state_path.exists() else None
        if preserve_model_view_ownership:
            current_view = claude_code.model_view(settings, path)
            if current_view != model_view:
                # Foreground refresh must also honor a preference edited while
                # discovery was in flight. Fetch its lineup on the next run.
                model_view, picker_options = current_view, None
        endpoint, client_key = router_repo.client_credentials(
            base_url or router_base_url(), api_key
        )
        if not explicit_model:
            # A repeat configure keeps the model already chosen through the
            # app, `configure model` or `/model`; a model Router picked on its
            # own is reconsidered instead (see _claude_code_choice).
            current = settings.get("model")
            router_pick_before = _router_claude_code_pick(
                previous_state, current, models
            )
            # A cached workspace default isn't the user's choice either; it
            # may belong to the connection this configure is replacing.
            cached_default = (previous_state or {}).get(
                claude_code.ADMIN_DEFAULT_MODEL_STATE_KEY
            )
            if (
                selected_model is None
                and current != router_pick_before
                and current != cached_default
            ):
                selected_model = current if isinstance(current, str) else None
            elif selected_model is not None and selected_model == router_pick_before:
                selected_model = None
        model, default_records, router_pick = _resolve_claude_code_model(
            settings,
            previous_state,
            models,
            selected_model=selected_model,
            explicit_model=explicit_model,
            harnesses=harnesses,
            connection=_claude_code_default_connection(
                api_key, _statusline_origin(base_url)
            ),
            builtin_default=builtin_default,
            router_fallback=router_fallback,
        )
        updated, state = claude_code.plan_configuration(
            settings,
            path,
            _router_host(endpoint),
            client_key,
            model,
            usage_base_url=_statusline_origin(base_url),
            usage_api_key=api_key,
            statusline=statusline,
            model_view_all=model_view == "all",
            shell_environment=os.environ,
        )
        if not router_settings.harness_widget_enabled():
            updated = claude_code.without_router_statusline(updated, path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if previous_state is not None:
            # Keep the original snapshot, but advance the values that identify
            # what Router currently owns; keys that snapshot never captured
            # take the fresh one taken before this write.
            updated = claude_code.restore_legacy_connector_preference(
                updated, previous_state
            )
            state = claude_code.merge_states(
                previous_state,
                state,
                preserve_model_view_ownership=preserve_model_view_ownership,
            )
        if picker_options is not None:
            updated, state = claude_code.plan_model_picker_update(
                updated, state, picker_options
            )
        # Cache the enforced default for the hooks, which run without the
        # network, along with the model it displaced. A cleared default drops
        # both records so the hooks stand down.
        state = _with_claude_code_default_records(state, default_records)
        state = {**state, claude_code.ROUTER_DEFAULT_MODEL_STATE_KEY: router_pick}
        updated, state = claude_code.plan_automatic_subagent_cleanup(
            updated, path, state
        )
        # In the shared configure/refresh path so existing setups gain the
        # hooks and refresh repairs a stale ramp path. None (no resolvable
        # entrypoint, or none Windows can run as a bare command) registers
        # nothing. The Stop hook reruns the
        # sync after every turn so a session's own /model pick, which Claude
        # Code saves as the default for new sessions, is put back to the
        # workspace default before the next session starts.
        sync_hook_command = session_sync_hook_command("claude-code")
        if sync_hook_command is not None:
            updated, state = claude_code.plan_session_start_hook(
                updated, state, sync_hook_command
            )
        stop_hook_command = session_sync_hook_command(
            "claude-code", SYNC_HOOK_STOP_EVENT
        )
        if stop_hook_command is not None:
            updated, state = claude_code.plan_stop_hook(
                updated, state, stop_hook_command
            )
        # Rendered before the receipt is written so the receipt can record
        # what the overlay holds, which is what lets unconfigure tell its own
        # file from one the user has edited. Planned from the merged state, so
        # it describes what the user had before Router rather than what a
        # previous configure left behind.
        overlay = _prepare_claude_original_settings(path, state)
        # Written first so a successful settings write is always paired with
        # the managed values needed to undo it. A failed settings write puts
        # the prior state back below.
        try:
            _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
        except OSError as exc:
            raise click.ClickException(
                f"Could not save Claude Code setup state to {state_path}: {exc}"
            ) from None
        try:
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
        except OSError as exc:
            previous_state_contents = (
                None
                if previous_state is None
                else json.dumps(previous_state, indent=2) + "\n"
            )
            _restore_private_file(state_path, previous_state_contents)
            raise click.ClickException(
                f"Could not update Claude Code settings {path}: {exc}"
            ) from None
        _save_claude_original_settings(*overlay)
    # Outside the settings lock: this touches Claude Code's separate user
    # config, not the settings file the lock guards.
    _scrub_stale_fable_verdict()
    return model


def _prepare_claude_original_settings(
    path: Path, state: dict
) -> tuple[Path, str, str | None]:
    original_settings = claude_code.original_settings_path(path)
    body = json.dumps(claude_code.plan_original_settings(state), indent=2) + "\n"
    claim = _claim_escape_artifact(
        original_settings,
        state,
        claude_code.ORIGINAL_SETTINGS_STATE_KEY,
        claude_code.ORIGINAL_SETTINGS_DIGEST_KEY,
    )
    if claim is not None:
        state[claude_code.ORIGINAL_SETTINGS_STATE_KEY] = original_settings.name
        state[claude_code.ORIGINAL_SETTINGS_DIGEST_KEY] = _content_digest(body)
    return original_settings, body, claim


def _save_claude_original_settings(path: Path, body: str, claim: str | None) -> None:
    # Written only after the settings land. Preserve user-edited overlays and
    # don't fail an otherwise complete setup if this optional file cannot save.
    try:
        if claim == "create":
            _write_new_private_file(path, body)
        elif claim == "replace":
            _write_private_file(path, body)
    except OSError as exc:
        click.echo(
            f"Could not save your previous Claude Code settings to {path}: {exc}.",
            err=True,
        )


def _scrub_stale_fable_verdict() -> None:
    """Clear the cached first-party Fable denial that hides Router's Fable row."""
    claude_code.scrub_stale_fable_access(claude_code.user_config_path())


class HarnessOutdatedError(click.ClickException):
    """A harness too old for Router: `router update-harness` can update it."""

    exit_code = 5


@router_group.command("update-harness", hidden=True)
@click.argument("harness", type=click.Choice(["claude-code"]))
@click.pass_context
def router_update_harness(ctx: click.Context, harness: str) -> None:
    """Update Claude Code with the updater it was installed by."""
    executable = shutil.which("claude")
    if executable is None:
        raise click.ClickException("Claude Code isn't installed.")
    before = _claude_code_version(executable)
    # Homebrew's casks (claude-code or claude-code@latest) can't update themselves;
    # the native and npm installs can.
    real = os.path.realpath(executable)
    if "/Caskroom/" in real:
        cask = real.split("/Caskroom/", 1)[1].split("/", 1)[0]
        command = ["brew", "upgrade", "--cask", cask]
    else:
        command = [executable, "update"]
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=600, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise click.ClickException(f"Could not run {shlex.join(command)}: {error}")
    _claude_code_version.cache_clear()
    after = _claude_code_version(shutil.which("claude") or executable)
    if (
        result.returncode != 0
        or after is None
        or after < MINIMUM_TRUTHFUL_CLAUDE_CODE_VERSION
    ):
        output = (result.stderr or result.stdout).strip().splitlines()
        raise click.ClickException(
            f"{shlex.join(command)} did not update Claude Code"
            + (f": {output[-1]}" if output else ".")
        )
    data = {
        "harness": harness,
        "previous_version": ".".join(map(str, before)) if before else None,
        "version": ".".join(map(str, after)),
        "command": command,
    }
    if resolve_format(ctx.obj.get("format"), ctx.obj.get("config_format")) == "json":
        print_json(data)
    else:
        click.echo(f"Updated Claude Code to {data['version']}.")


def _require_truthful_claude_code_model_names() -> None:
    """Refuse a client that would label Router models as Anthropic models."""
    executable = shutil.which("claude")
    if executable is None:
        # Configuration may be prepared before Claude Code is installed. A
        # future install will get the current release, while there is no
        # executable here that can misreport a model now.
        return
    version = _claude_code_version(executable)
    minimum = MINIMUM_TRUTHFUL_CLAUDE_CODE_VERSION
    if version is None:
        raise click.ClickException(
            "Could not determine the installed Claude Code version. "
            f"Claude Code {'.'.join(map(str, minimum))} or newer is required "
            "to show Router models by their real names."
        )
    if version < minimum:
        raise HarnessOutdatedError(
            f"Claude Code {'.'.join(map(str, minimum))} or newer is required "
            "to show Router models by their real names. Update Claude Code, "
            "then run this command again."
        )


@lru_cache(maxsize=None)
def _claude_code_version(executable: str) -> tuple[int, int, int] | None:
    try:
        result = subprocess.run(
            [executable, "--version"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", result.stdout)
    if result.returncode != 0 or match is None:
        return None
    return tuple(int(part) for part in match.groups())


def _claude_code_supports_model_picker() -> bool:
    # This is the documented settings minimum, not a claim about the first
    # version to live-reload it. The terminal reopen flow was tested on 2.1.319.
    executable = shutil.which("claude")
    version = _claude_code_version(executable) if executable else None
    return version is not None and version >= (2, 1, 242)


def _claude_code_picker_options(
    api_key: str,
    models: list[RouterModel],
    *,
    view: str,
    base_url: str | None,
) -> list[dict[str, str]] | None:
    if not _claude_code_supports_model_picker():
        return None
    # The caller's exhaustive Claude-compatible list validates defaults. Ask
    # Router for its compact projection rather than guessing that policy here.
    picker_models = (
        _fetch_models(
            api_key, claude_code_view=True, model_view="compact", base_url=base_url
        )
        if view == "compact"
        else models
    )
    return _claude_code_picker_lineup(picker_models)


def _claude_code_picker_lineup(models: list[RouterModel]) -> list[dict[str, str]]:
    return [
        {"model": model.id, "label": model.metadata.display_name}
        for model in sorted(models, key=lambda model: model.metadata.listing_order)
    ]


def _claude_code_picker_note_lines(path: Path) -> list[str]:
    """Best-effort status only; a failed read must not undo a saved refresh."""
    try:
        return _read_claude_code_picker_note_lines(path)
    except Exception:
        # Optional post-save reporting must not stop later clients. Never echo
        # the exception: settings/state errors may contain private values.
        # BaseException is deliberately not caught so interruption propagates.
        return [
            "Claude Code picker status could not be checked. "
            "Reopen /model in the terminal to check the lineup."
        ]


def _read_claude_code_picker_note_lines(path: Path) -> list[str]:
    if not claude_code.state_path(path).is_file():
        return []
    if not _claude_code_supports_model_picker():
        return [
            "Saving a modelPicker lineup requires a known Claude Code version with "
            "settings support (2.1.242+). Update Claude Code and run 'ramp router refresh'.",
            "Live reload was verified on 2.1.319. Gateway discovery can be unavailable "
            "on older clients; restarting alone may not help.",
        ]
    settings = claude_code.read_settings(path)
    state = claude_code.read_state(path)
    picker = state.get("modelPicker")
    if not isinstance(picker, dict) or settings.get("modelPicker") != picker["written"]:
        return ["Your Claude Code modelPicker is user-managed and was left unchanged."]
    return [
        "Claude Code's user-settings picker lineup is saved. Reopen /model in the "
        "terminal to see it; this does not switch the current session model.",
        "Live reload was verified on 2.1.319 (exact minimum unknown). Managed or "
        "--settings lineups can override it; not every running session is confirmed. "
        "This does not refresh the outer Claude Desktop picker.",
    ]


def _unconfigure_claude_code(path: Path) -> None:
    # Read once before taking the lock: acquiring it creates the settings
    # directory and lock file, which a machine with no Claude Code setup
    # should not gain from a command that then refuses to run.
    claude_code.read_state(path)
    # Locked so a concurrent configure or tier update cannot land between the
    # restoration read and the receipt removal: it would either be discarded
    # by the restored document or survive with its receipt deleted, leaving
    # Router configured and impossible to restore. The receipt is re-read
    # under the lock; the preflight above cannot speak for this moment.
    with claude_code.settings_lock(path):
        state = claude_code.read_state(path)
        settings = claude_code.read_settings(path)
        restored = claude_code.plan_restoration(settings, path, state)
        restored = claude_code.plan_session_start_hook_removal(restored, state)
        restored = claude_code.plan_stop_hook_removal(restored, state)
        _write_private_file(path, json.dumps(restored, indent=2) + "\n")
        # The script lives under a name this command manages, so it goes even
        # when the statusLine setting itself was the user's and stays.
        claude_code.statusline_path(path).unlink(missing_ok=True)
        # These values are back in the settings file, so the overlay would only
        # be a stale duplicate. Removed by the name recorded at configure time,
        # and only while it still holds what was written then: an overlay the
        # user has since edited is theirs to keep.
        overlay = claude_code.original_settings_path(path)
        if state.get(claude_code.ORIGINAL_SETTINGS_STATE_KEY) and _is_unmodified(
            overlay, state.get(claude_code.ORIGINAL_SETTINGS_DIGEST_KEY)
        ):
            overlay.unlink(missing_ok=True)
        claude_code.state_path(path).unlink(missing_ok=True)


# Families to pin, in order, when nobody chose a model, Router cannot serve
# Claude Code's own default, and Router's preferred default isn't in Claude
# Code's view. Opus first, matching Claude Code's own default on API-billed
# setups; never just the first model listed, which sorts to Fable.
_CLAUDE_CODE_FALLBACK_FAMILIES = ("opus", "sonnet")


def _claude_code_model_key(model: str) -> str:
    """A model id as Router and Claude Code both match it: no [1m], no case."""
    return re.sub(r"\[1m\]$", "", model.strip(), flags=re.IGNORECASE).lower()


def _claude_code_serves(model: str, models: list[RouterModel]) -> bool:
    """Whether Router's Claude Code view can answer ``model``.

    Claude Code sends its built-in default as a canonical id
    (``claude-opus-5-5``), while the view lists ``claude-opus-5-5[1m]`` and
    names the canonical model each entry serves.
    """
    wanted = _claude_code_model_key(model)
    return any(
        wanted
        in (
            _claude_code_model_key(entry.id),
            _claude_code_model_key(entry.metadata.request_name),
        )
        for entry in models
    )


def _claude_code_fallback_model(
    models: list[RouterModel], router_fallback: str | None = None
) -> str:
    """The model to pin when Claude Code's own default cannot be used.

    Router's fallback for Claude Code (from its coding-agent settings), then
    the built-in ``DEFAULT_MODEL``, when Claude Code's view lists them (models
    whose ids aren't Claude-shaped appear there under compatibility aliases);
    otherwise a Claude family's ``-latest`` alias when Router lists one, or
    its highest version, so the pin tracks new releases.
    """
    for preferred in (router_fallback, DEFAULT_MODEL):
        match = _listed_model(models, preferred)
        if match is not None:
            return match

    def version(entry: RouterModel) -> tuple[int, ...]:
        return tuple(
            int(part) for part in re.findall(r"\d+", entry.metadata.request_name)
        )

    for family in _CLAUDE_CODE_FALLBACK_FAMILIES:
        prefix = f"claude-{family}-"
        candidates = [
            entry for entry in models if entry.metadata.request_name.startswith(prefix)
        ]
        latest = next(
            (
                entry.id
                for entry in candidates
                if entry.metadata.request_name == f"{prefix}latest"
            ),
            None,
        )
        if latest is not None:
            return latest
        if candidates:
            return max(candidates, key=version).id
    return models[0].id if models else DEFAULT_MODEL


def _claude_code_choice(
    models: list[RouterModel],
    selected_model: str | None,
    builtin_default: str | None,
    router_fallback: str | None = None,
) -> tuple[str | None, str | None]:
    """The model to save and, when Router picked it itself, that same model.

    Claude Code sends back the exact id from its picker, so a saved model must
    come from Router's Claude Code view of the list. A selection that view
    still lists is kept. With none, nothing is saved, so Claude Code starts
    on its own default (as picking Default in ``/model`` does), provided
    Router serves that default. When it doesn't, or the installed Claude Code
    couldn't say what it is, Router pins a Claude model and reports it as its
    own pick, so a later refresh may move it.
    """
    if selected_model and selected_model in {model.id for model in models}:
        return selected_model, None
    if builtin_default is not None and _claude_code_serves(builtin_default, models):
        return None, None
    fallback = _claude_code_fallback_model(models, router_fallback)
    return fallback, fallback


def _legacy_claude_code_default(models: list[RouterModel]) -> str | None:
    """The model older CLIs saved when nobody chose one: Router's first listing.

    Kept only to recognise that write in receipts made before
    ``ROUTER_DEFAULT_MODEL_STATE_KEY``, so those setups can move off it once.
    """
    if not models:
        return None
    canonical = [model.metadata.request_name for model in models]
    preferred = (
        _LEGACY_DEFAULT_MODEL if _LEGACY_DEFAULT_MODEL in canonical else canonical[0]
    )
    return next(
        (model.id for model in models if model.metadata.request_name == preferred),
        preferred,
    )


def _router_claude_code_pick(
    state: dict | None, current: object, models: list[RouterModel]
) -> str | None:
    """The saved model when Router picked it on its own, else None.

    A receipt carrying ``ROUTER_DEFAULT_MODEL_STATE_KEY`` says so directly.
    An older receipt can't, so a saved model counts as Router's pick when
    Router wrote it, no workspace default is cached, and it is the model the
    old "first listed" rule would have chosen. That rule could also match a
    user who picked that model through Router; they can pick it again.
    """
    if not isinstance(state, dict) or not isinstance(current, str):
        return None
    key = claude_code.ROUTER_DEFAULT_MODEL_STATE_KEY
    if key in state:
        return current if state[key] == current else None
    if state.get(claude_code.ADMIN_DEFAULT_MODEL_STATE_KEY):
        return None
    written = state.get("written", {}).get("top_level", {}).get("model")
    if current == written and current == _legacy_claude_code_default(models):
        return current
    return None


def _claude_code_admin_default_model(
    admin_default: str | None, models: list[RouterModel]
) -> str | None:
    """The Claude Code id for the workspace default, when its view lists it.

    ``admin_default`` is Router's answer (see ``admin_defaults``): a request
    name such as ``claude-fable-5``, never one of the ids Claude Code's view
    publishes (``claude-fable-5[1m]``). It is matched the way the ordinary
    default is, through the canonical model each entry names. A default the
    view does not list is ignored rather than written: Claude Code would
    otherwise start every new session on a model that cannot answer.
    """
    if admin_default is None:
        return None
    if any(model.id == admin_default for model in models):
        return admin_default
    return next(
        (model.id for model in models if model.metadata.request_name == admin_default),
        None,
    )


def _claude_code_default_connection(api_key: str, usage_origin: str) -> dict[str, str]:
    """The receipt's name for the workspace a cached default was read under.

    The Router key and the control-plane origin together name the workspace;
    a write under another key or Router is a new connection, whose cached
    default is not carried forward. The key is the upstream one Claude
    Code's usage calls carry, not the data-plane credential: toggling
    repository tagging swaps that for a local token on the same workspace
    (see router_repo.client_credentials). Only its fingerprint is recorded;
    the receipt already holds the key once, among the written values.
    """
    return {
        "router_api_key_sha256": hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
        "router_base_url": usage_origin.rstrip("/"),
    }


def _claude_code_receipt_matches_connection(
    state: dict | None, api_key: str, usage_origin: str
) -> bool:
    """Whether the receipt's cached default was read under this connection.

    Recorded alongside the default itself (not taken from the values
    configure wrote), so a default read under a key the user swapped in by
    hand is still recognised, and cleared, on the runs that follow.
    """
    if not isinstance(state, dict):
        return False
    return state.get(
        claude_code.ADMIN_DEFAULT_CONNECTION_STATE_KEY
    ) == _claude_code_default_connection(api_key, usage_origin)


def _recorded_claude_code_default(
    state: dict | None, connection: dict[str, str] | None = None
) -> tuple[str | None, str | None]:
    """The default the receipt caches for the hooks, and the model it displaced.

    With ``connection`` given, only a default read under that connection
    counts; one cached for another key or Router is another workspace's.
    """
    if not isinstance(state, dict):
        return None, None
    if (
        connection is not None
        and state.get(claude_code.ADMIN_DEFAULT_CONNECTION_STATE_KEY) != connection
    ):
        return None, None
    recorded = state.get(claude_code.ADMIN_DEFAULT_MODEL_STATE_KEY)
    displaced = state.get(claude_code.ADMIN_DEFAULT_DISPLACED_MODEL_STATE_KEY)
    return (
        recorded if isinstance(recorded, str) and recorded else None,
        displaced if isinstance(displaced, str) and displaced else None,
    )


def _resolve_claude_code_model(
    settings: dict,
    state: dict | None,
    models: list[RouterModel],
    *,
    selected_model: str | None,
    explicit_model: bool,
    harnesses: dict | None,
    connection: dict[str, str],
    builtin_default: str | None,
    router_fallback: str | None = None,
) -> tuple[str | None, dict[str, object], str | None]:
    """The model this write settles on, the receipt's default records, and
    the model Router picked on its own (None when someone else chose).

    A workspace default is what every new session starts on: it wins over
    the preferred model and over whatever a session's own pick left in the
    settings. Claude Code resolves a session's model when it starts and a
    resumed session keeps its own, so rewriting the saved model only reaches
    sessions started afterwards; between refreshes the SessionStart and Stop
    hooks keep it in place from the receipt's cached copy (see
    _apply_claude_code_admin_default).

    The model the default displaces is recorded alongside it, so a cleared
    default puts the user's own choice back instead of leaving them on a
    model they never picked; with no such choice, the setup goes back to
    Claude Code's own default. A model the user names explicitly is written
    as asked and becomes that choice; the next hook run puts the default back
    for the sessions after it. ``harnesses`` None means Router could not be
    asked: the recorded default stays in force rather than being dropped for
    a transient failure, but only when it was read under ``connection`` (see
    _claude_code_default_connection), as a default cached for another key or
    Router is another workspace's; a write onto a new connection starts from
    nothing. The records carry the connection they were read under.

    Without a workspace default, a model is saved only when someone chose
    one (see _claude_code_choice); a model ``None`` leaves Claude Code on its
    own default.
    """
    recorded, displaced = _recorded_claude_code_default(state, connection)
    admin_default = _claude_code_admin_default_model(
        admin_defaults.effective_model(harnesses, "claude-code")
        if harnesses is not None
        else recorded,
        models,
    )
    default_key = claude_code.ADMIN_DEFAULT_MODEL_STATE_KEY
    displaced_key = claude_code.ADMIN_DEFAULT_DISPLACED_MODEL_STATE_KEY
    connection_key = claude_code.ADMIN_DEFAULT_CONNECTION_STATE_KEY
    if explicit_model:
        model, router_pick = _claude_code_choice(
            models, selected_model, builtin_default, router_fallback
        )
        if admin_default is None:
            return model, {}, router_pick
        records: dict[str, object] = {
            default_key: admin_default,
            connection_key: connection,
        }
        if model is not None:
            records[displaced_key] = model
        return model, records, router_pick
    if admin_default is not None:
        if recorded is None:
            current = settings.get("model")
            displaced = (
                current
                if isinstance(current, str)
                and current
                and current != _router_claude_code_pick(state, current, models)
                else None
            )
        records = {
            default_key: admin_default,
            connection_key: connection,
        }
        if displaced is not None:
            records[displaced_key] = displaced
        return admin_default, records, None
    if recorded is not None:
        # Cleared: back to the displaced model while Router still lists it
        # (under today's id, should a Switchyard alias have been renamed
        # meanwhile), otherwise to Claude Code's own default.
        model, router_pick = _claude_code_choice(
            models,
            _follow_switchyard_rename(displaced, models),
            builtin_default,
            router_fallback,
        )
        return model, {}, router_pick
    model, router_pick = _claude_code_choice(
        models, selected_model, builtin_default, router_fallback
    )
    return model, {}, router_pick


def _with_claude_code_default_records(state: dict, records: dict[str, object]) -> dict:
    """The receipt with exactly ``records`` as its workspace-default entries."""
    updated = {
        key: value
        for key, value in state.items()
        if key not in claude_code.ADMIN_DEFAULT_STATE_KEYS
    }
    updated.update(records)
    return updated


def _claude_code_settings_match_default_connection(
    path: Path, settings: dict, state: dict
) -> bool:
    """Whether the saved settings still use the connection the default was read under.

    The same identity refresh checks, taken from the settings themselves:
    the upstream key behind ``ANTHROPIC_AUTH_TOKEN`` (a local tagging token
    resolves from disk, no network) and the usage origin in
    ``ROUTER_BASE_URL``. The data-plane endpoint must also still be the
    gateway configure wrote: another one is not a Router setup of ours.
    """
    environment = settings.get("env")
    if not isinstance(environment, dict):
        return False
    written = state["written"]["env"].get("ANTHROPIC_BASE_URL")
    if written is not None and environment.get("ANTHROPIC_BASE_URL") != written:
        return False
    origin = environment.get("ROUTER_BASE_URL")
    if not isinstance(origin, str) or not origin.strip():
        return False
    try:
        api_key = _stored_router_api_key("claude-code", path)
    except click.ClickException:
        return False
    return _claude_code_receipt_matches_connection(state, api_key, origin)


def _apply_claude_code_admin_default(path: Path) -> bool:
    """Put the saved Claude Code model back to the cached default; report a write.

    The hook half of enforcement: no network, one lock, and a no-op when the
    model already matches, which is the common case. Only the model moves,
    so a session's other edits survive, and only while the settings still
    use the connection the cached default was read under (see
    _claude_code_settings_match_default_connection): after an unconfigure
    the restored file is the user's, and a key swapped in by hand names
    another workspace, whose default a refresh caches under that key before
    the hooks enforce it, whatever a stale hook entry still says.

    Claude Code saves a ``/model`` pick as the default for new sessions and
    resolves a session's model before SessionStart runs, so this reset
    reaches the sessions started after it, not the one running it; a resumed
    session keeps the model it recorded. The Stop hook runs the same reset
    after every turn, so the next new session starts on the default.
    """
    if not claude_code.state_path(path).is_file():
        return False
    with claude_code.settings_lock(path):
        # Read under the lock: a refresh clearing the default while this
        # hook waited must not have its settings overwritten from a receipt
        # read before it ran.
        if not claude_code.state_path(path).is_file():
            return False
        state = claude_code.read_state(path)
        admin_default, _displaced = _recorded_claude_code_default(state)
        if admin_default is None:
            return False
        settings = claude_code.read_settings(path)
        if not _claude_code_settings_match_default_connection(path, settings, state):
            return False
        if settings.get("model") == admin_default:
            return False
        updated, new_state = claude_code.plan_model_update(
            settings, state, admin_default
        )
        state_path = claude_code.state_path(path)
        if new_state != state:
            _write_private_file(state_path, json.dumps(new_state, indent=2) + "\n")
        try:
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
        except OSError:
            if new_state != state:
                _restore_private_file(state_path, json.dumps(state, indent=2) + "\n")
            raise
        return True


def _router_host(base_url: str | None = None) -> str:
    """Return the host root, since Claude Code appends /v1 itself."""
    return (base_url or router_base_url()).removesuffix("/v1").rstrip("/")


def _configured_claude_code_router_url(path: Path) -> str:
    """Return the Router URL Claude Code was configured to use.

    An explicit environment override still wins. Otherwise follow the saved
    Claude Code gateway so commands after a non-production configure do not
    send that gateway's key to the production Router.
    """
    if any(os.environ.get(name, "").strip() for name in BASE_URL_ENVS):
        return router_base_url()
    settings = claude_code.read_settings(path)
    environment = settings.get("env")
    base_url = (
        environment.get("ANTHROPIC_BASE_URL") if isinstance(environment, dict) else None
    )
    if isinstance(base_url, str) and base_url.strip():
        host = base_url.strip().rstrip("/").removesuffix("/v1")
        return router_repo.unwrap_url(f"{host}/v1")
    return router_base_url()


def _configured_claude_model_view_all(path: Path) -> bool:
    """Use the expanded projection only for an existing explicit Claude setup."""
    if not claude_code.state_path(path).is_file():
        return False
    return claude_code.model_view(claude_code.read_settings(path), path) == "all"


def _json_config_path(client: str) -> Path:
    if client == "opencode":
        # Keep legacy provider discovery working when both files exist; only
        # connector registration requires an unambiguous MCP destination.
        return connector_harnesses.config_path(client, require_unambiguous=False)
    pi_home = Path(os.environ.get("PI_CODING_AGENT_DIR", Path.home() / ".pi" / "agent"))
    return pi_home.expanduser() / "settings.json"


def _opencode_tui_config_path() -> Path:
    """Locate the OpenCode v1 TUI plugin config, exactly as its TUI resolves it.

    Deliberately not derived from OPENCODE_CONFIG: the TUI does not consult
    that variable either, so following it would write a file the TUI never
    reads.
    """
    configured = os.environ.get("OPENCODE_TUI_CONFIG")
    if configured:
        return Path(configured).expanduser()
    config_home = Path(
        os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
    ).expanduser()
    return config_home / "opencode" / "tui.json"


def _opencode_cli_config_path() -> Path:
    """Locate OpenCode v2's single global terminal-client config.

    v2 replaced the layered tui.json files with one ``cli.json`` that only
    the terminal client reads; there is no project-local variant and no
    environment override for its location.
    """
    config_home = Path(
        os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
    ).expanduser()
    return config_home / "opencode" / "cli.json"


def _opencode_executable() -> str | None:
    return shutil.which("opencode")


def _opencode_major_version() -> int:
    """Report which OpenCode generation the plugin config must be written for.

    v1 reads ``plugin`` tuples from opencode.json and tui.json; v2 reads
    ``plugins`` objects from opencode.json and cli.json and ignores tui.json
    entirely. The installed binary is the authority when it can be asked. When
    it cannot (not on PATH, or the version call fails), a cli.json that v2
    itself created is the next best evidence, and otherwise the v1 layout is
    kept so an existing setup is never rewritten into a shape its OpenCode
    cannot read. RAMP_OPENCODE_MAJOR overrides detection for setups where
    the binary is not reachable from this shell.
    """
    override = os.environ.get("RAMP_OPENCODE_MAJOR", "").strip()
    if override in {"1", "2"}:
        return int(override)
    executable = _opencode_executable()
    if executable:
        try:
            result = subprocess.run(
                [executable, "--version"],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        if result is not None and result.returncode == 0:
            match = re.search(r"(\d+)\.\d+\.\d+", result.stdout)
            if match:
                return 2 if int(match.group(1)) >= 2 else 1
    return 2 if _opencode_cli_config_path().is_file() else 1


def _opencode_plugin_entries(config: dict) -> list[object]:
    """Every plugin registration in an OpenCode config, whichever generation.

    v1 wrote ``plugin`` and v2 reads ``plugins``; v2 also still normalizes a
    leftover v1 ``plugin`` array, so a config can legitimately carry both.
    """
    entries: list[object] = []
    for key in ("plugin", "plugins"):
        value = config.get(key)
        if isinstance(value, list):
            entries.extend(value)
    return entries


# Next to OpenCode's own model.json: the newest model picked in OpenCode that
# Router has already accounted for. The Router OpenCode plugin reads it too.
OPENCODE_PICK_SEEN_FILE = "ramp-router-model-pick.json"


def _opencode_state_dir() -> Path:
    """OpenCode's state directory, where its TUI keeps ``model.json``."""
    configured = os.environ.get("XDG_STATE_HOME", "").strip()
    base = Path(configured) if configured else Path.home() / ".local" / "state"
    return base.expanduser() / "opencode"


def _opencode_latest_pick() -> str | None:
    """The model last picked in OpenCode, as ``provider/model``, or None.

    OpenCode moves a model to the front of ``recent`` in ``model.json`` when
    the user picks it (the model dialog, ``--model``); switching agents or a
    model an agent names doesn't touch it.
    """
    try:
        data = json.loads((_opencode_state_dir() / "model.json").read_text("utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    recent = data.get("recent") if isinstance(data, dict) else None
    first = recent[0] if isinstance(recent, list) and recent else None
    if not isinstance(first, dict):
        return None
    provider, model = first.get("providerID"), first.get("modelID")
    if isinstance(provider, str) and provider and isinstance(model, str) and model:
        return f"{provider}/{model}"
    return None


def _opencode_seen_pick() -> tuple[bool, str | None]:
    """Whether Router has looked before, and the pick it saw then."""
    try:
        data = json.loads(
            (_opencode_state_dir() / OPENCODE_PICK_SEEN_FILE).read_text("utf-8")
        )
    except FileNotFoundError:
        return False, None
    except (OSError, UnicodeError, ValueError):
        return True, None
    seen = data.get("seen") if isinstance(data, dict) else None
    return True, seen if isinstance(seen, str) else None


def _record_opencode_seen_pick(latest: str | None) -> None:
    path = _opencode_state_dir() / OPENCODE_PICK_SEEN_FILE
    with contextlib.suppress(OSError):
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
        temporary.write_text(json.dumps({"seen": latest}) + "\n", encoding="utf-8")
        os.replace(temporary, path)


def _opencode_new_pick(latest: str | None) -> str | None:
    """The Router model the user picked in OpenCode since Router last looked.

    A setup Router hasn't looked at before (no record) takes its current pick
    as the baseline rather than replaying older history.
    """
    if latest is None:
        return None
    looked, seen = _opencode_seen_pick()
    if not looked or latest == seen:
        return None
    prefix = f"{ROUTER_PROVIDER}/"
    return latest.removeprefix(prefix) if latest.startswith(prefix) else None


def _opencode_plugin_options(entry: object) -> dict | None:
    """The options object of a v1 tuple or a v2 ``{package, options}`` entry."""
    if isinstance(entry, list) and len(entry) > 1 and isinstance(entry[1], dict):
        return entry[1]
    if isinstance(entry, dict) and isinstance(entry.get("options"), dict):
        return entry["options"]
    return None


def _is_router_model_setting(value: object) -> bool:
    """Whether an OpenCode top-level ``model`` names the Router provider."""
    if isinstance(value, str):
        return value.startswith(f"{ROUTER_PROVIDER}/")
    return isinstance(value, dict) and value.get("providerID") == ROUTER_PROVIDER


def _opencode_router_model_setting(value: object) -> str | None:
    """The Router model id an OpenCode top-level ``model`` selects, if any."""
    if not _is_router_model_setting(value):
        return None
    if isinstance(value, dict):
        model = value.get("model")
        return model if isinstance(model, str) and model else None
    return str(value)[len(ROUTER_PROVIDER) + 1 :] or None


def _opencode_user_model_note(path: Path) -> list[str]:
    """Explain a top-level ``model`` of the user's own that configure left alone.

    OpenCode's TUI starts new sessions on the agent model the Router plugin
    sets, but a session created without a model (``opencode run``) takes the
    config's ``model`` before the plugin's default.
    """
    try:
        model = _read_json_config("opencode", path).get("model")
    except click.ClickException:
        return []
    if model is None or _is_router_model_setting(model):
        return []
    setting = model if isinstance(model, str) else json.dumps(model)
    return [
        f'OpenCode keeps your own "model": {setting} in {path}. Sessions started '
        "with 'opencode run' use it instead of the Router default; remove it "
        "to let the Router default apply there too.",
    ]


def _client_config_path(client: str) -> Path:
    """Locate one client's configuration file."""
    if client == "claude-code":
        return claude_code.settings_path()
    if client == "hermes":
        return hermes_agent.config_path()
    if client == "conductor":
        return conductor.settings_path()
    if client == "antigravity":
        return antigravity.config_path()
    return _codex_config_path() if client == "codex" else _json_config_path(client)


def configured_router_clients() -> tuple[str, ...]:
    """Return only clients this CLI previously configured for Router.

    The receipt is stronger evidence than the presence of an agent directory,
    but a first-time configure can be interrupted after creating it and before
    writing the credential. Requiring both keeps updates from enrolling that
    partial setup and failing while trying to refresh it.
    """
    configured = []
    for client in CLIENT_NAMES:
        path = _client_config_path(client)
        if not (path.parent / "ramp-router-state.json").is_file():
            continue
        if client == "hermes" and not _hermes_receipt_enrolls(
            path.parent / "ramp-router-state.json"
        ):
            # A torn-down or never-promoted receipt: the key on disk is the
            # user's (restored or never replaced), and enrolling it would
            # let a background refresh apply a setup the user removed or
            # never completed.
            continue
        if client == "conductor" and not _conductor_receipt_enrolls(
            path.parent / "ramp-router-state.json"
        ):
            # Same reasoning as Hermes: a torn-down, corrupt, or incomplete
            # receipt must not enroll a refresh that could resurrect a
            # removed setup or poison the restore snapshot.
            continue
        if client == "antigravity" and not antigravity.receipt_enrolls(
            antigravity.state_path(path)
        ):
            continue
        try:
            _stored_router_api_key(client, path)
        except click.ClickException:
            continue
        configured.append(client)
    return tuple(configured)


def _hermes_receipt_enrolls(state_path: Path) -> bool:
    """Report whether a Hermes receipt describes a live, completed setup.

    Two receipt shapes must never enroll Hermes in refresh: one carrying
    the terminal teardown mark (the restore may already have completed),
    and one holding only pending ownership markers — a first configure
    that failed before promotion, where the key on disk can still be the
    untouched pre-Router credential that refresh would otherwise pair with
    whatever endpoint is configured. Unreadable and non-object receipts
    fail closed for the same reason: enrollment happens before any receipt
    parsing on the refresh path, so an optimistic answer would transmit
    the stored key before the corrupt state is ever reported. Explicit
    configure and unconfigure still read the receipt themselves and
    surface the corruption.
    """
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if not isinstance(state, dict):
        return False
    if state.get("unconfigured") is True:
        return False
    if state.get("pending_provider_entries") or state.get("pending_env_key_sha256s"):
        # A generation is mid-write: a reconfigure toward a new endpoint
        # writes the new key before the provider entry, so refresh here
        # could pair that credential with the previous generation's
        # endpoint. Explicit configure and unconfigure are the recovery
        # paths for an interrupted attempt.
        return False
    return state.get("written_provider_entry") is not None


def _same_router(first: str | None, second: str | None) -> bool:
    """Whether two base URLs reach one deployment, so share its keys."""
    first, second = (first or "").rstrip("/"), (second or "").rstrip("/")
    return first == second or {first, second} == {
        DEFAULT_ROUTER_BASE_URL,
        LEGACY_ROUTER_BASE_URL,
    }


def _stored_router_api_key_choices() -> list[tuple[str, tuple[str, ...]]]:
    """Group compatible receipt-backed credentials by the clients using them."""
    active_url = router_base_url().rstrip("/")
    api_keys: dict[str, list[str]] = {}
    for client in configured_router_clients():
        path = _client_config_path(client)
        try:
            # For Hermes, the receipt recheck, endpoint read, and key read
            # form one locked transaction: a concurrent unconfigure between
            # them could pair the old Router endpoint with the restored
            # pre-Router credential and offer it here for reuse.
            if client == "hermes":
                guard = _hermes_config_lock()
            elif client == "conductor":
                guard = _conductor_settings_lock(path)
            elif client == "antigravity":
                guard = _antigravity_config_lock(path)
            else:
                guard = nullcontext()
            with guard:
                if client == "hermes" and not _hermes_receipt_enrolls(
                    path.parent / "ramp-router-state.json"
                ):
                    continue
                if client == "conductor" and not _conductor_receipt_enrolls(
                    path.parent / "ramp-router-state.json"
                ):
                    continue
                if client == "antigravity" and not antigravity.receipt_enrolls(
                    antigravity.state_path(path)
                ):
                    continue
                saved_url = _stored_router_base_url(client, path)
                if not _same_router(saved_url, active_url):
                    continue
                api_key = _stored_router_api_key(client, path)
        except click.ClickException:
            continue
        api_keys.setdefault(api_key, []).append(client)
    if claude_cowork.state_path().is_file():
        try:
            api_key, gateway_url = claude_cowork.configured_router_connection()
        except click.ClickException:
            pass
        else:
            if _same_router(gateway_url.rstrip("/") + "/v1", active_url):
                api_keys.setdefault(api_key, []).append(COWORK_CLIENT)
    return [(api_key, tuple(clients)) for api_key, clients in api_keys.items()]


def _pick_stored_router_api_key() -> str | None:
    """Choose a compatible stored credential or request browser key creation."""
    credentials = _stored_router_api_key_choices()
    if not credentials:
        return None
    choices = [
        questionary.Choice(
            title=f"Reuse existing key used by {_human_join([AGENT_NAMES[item] for item in clients])}",
            value=index,
        )
        for index, (_, clients) in enumerate(credentials)
    ]
    choices.append(questionary.Choice(title="Create a new key", value="new"))
    selected = questionary.select(
        "Choose a Ramp Router API key",
        choices=choices,
        style=_picker_style(),
        pointer=_PICKER_POINTER,
        instruction="(enter to confirm)",
    ).ask()
    if selected is None:
        raise click.Abort()
    return None if selected == "new" else credentials[selected][0]


def _stored_router_base_url(client: str, path: Path) -> str | None:
    """Read the Router endpoint paired with a stored client credential."""
    base_url = None
    if client == "claude-code":
        settings = claude_code.read_settings(path)
        environment = settings.get("env")
        if isinstance(environment, dict):
            base_url = environment.get("ANTHROPIC_BASE_URL")
        if isinstance(base_url, str) and base_url.strip():
            base_url = f"{base_url.strip().rstrip('/').removesuffix('/v1')}/v1"
    elif client == "codex":
        _, config = _read_codex_config(path)
        providers = config.get("model_providers")
        provider = (
            providers.get(ROUTER_PROVIDER) if isinstance(providers, dict) else None
        )
        if isinstance(provider, dict):
            base_url = provider.get("base_url")
    elif client == "opencode":
        config = _read_json_config(client, path)
        package_path = _bundled_plugin_path(client)
        for entry in _opencode_plugin_entries(config):
            if _is_router_plugin_entry(client, entry, package_path):
                options = _opencode_plugin_options(entry)
                if options is not None:
                    base_url = options.get("baseURL")
                break
    elif client == "pi":
        config = _read_json_config(client, path.parent / PI_PLUGIN_CONFIG_FILE)
        base_url = config.get("baseUrl")
    elif client == "hermes":
        # Unreadable or missing must not degrade to None here: the refresh
        # caller answers None with the active/default Router endpoint, which
        # would transmit this setup's stored credential to a different
        # environment. Raising records a per-client failure instead.
        base_url = hermes_agent.read_config_json(
            f"providers.{HERMES_ROUTER_PROVIDER}.base_url"
        )
        if not isinstance(base_url, str) or not base_url.strip():
            raise click.ClickException(
                "Could not read the Router endpoint from the Hermes "
                "configuration. Run 'ramp router configure hermes' to repair it."
            )
    elif client == "conductor":
        # The wrappers derive both agents' endpoints from one recorded base,
        # so the receipt is the single authoritative copy. Unreadable or
        # missing must not degrade to None: the refresh caller answers None
        # with the active/default Router endpoint, which would transmit this
        # setup's stored credential to a different environment.
        state = _read_state_file(path.parent / "ramp-router-state.json")
        base_url = state.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise click.ClickException(
                "Could not read the Router endpoint from the Conductor "
                "setup. Run 'ramp router configure conductor' to repair it."
            )
    elif client == "antigravity":
        config = antigravity.read_config(path)
        gateway = config.get("gateway")
        base_url = gateway.get("url") if isinstance(gateway, dict) else None
        if not isinstance(base_url, str) or not base_url.strip():
            state = _read_state_file(antigravity.state_path(path))
            base_url = state.get("base_url")
        if not isinstance(base_url, str) or not base_url.strip():
            raise click.ClickException(
                "Could not read the Router endpoint from the Antigravity "
                "setup. Run 'ramp router configure antigravity' to repair it."
            )

    if isinstance(base_url, str) and base_url.strip():
        # Agent configs may point at the local repository helper. The rest of
        # the CLI must still reason about the real Router deployment behind it.
        return router_repo.unwrap_url(base_url.strip().rstrip("/"))
    return None


def clients_using_repo_helper() -> list[str]:
    """Return configured local clients whose endpoint is the helper."""
    clients: list[str] = []
    try:
        claude_path = _client_config_path("claude-code")
        settings = claude_code.read_settings(claude_path)
        environment = settings.get("env")
        if isinstance(environment, dict) and router_repo.is_wrapped(
            environment.get("ANTHROPIC_BASE_URL")
        ):
            clients.append("claude-code")
    except Exception:
        pass
    try:
        _, config = _read_codex_config(_codex_config_path())
        providers = config.get("model_providers")
        # Any provider on the helper keeps it alive, including ones this CLI
        # did not write: stopping the listener would strand that provider.
        if isinstance(providers, dict) and any(
            isinstance(provider, dict)
            and router_repo.is_wrapped(provider.get("base_url"))
            for provider in providers.values()
        ):
            clients.append("codex")
    except Exception:
        pass
    try:
        conductor_codex = _conductor_codex_config_path(conductor.settings_path())
        if conductor_codex.is_file():
            _, config = _read_codex_config(conductor_codex)
            providers = config.get("model_providers")
            if isinstance(providers, dict) and any(
                isinstance(provider, dict)
                and router_repo.is_wrapped(provider.get("base_url"))
                for provider in providers.values()
            ):
                clients.append("conductor")
    except Exception:
        pass
    try:
        # Any Desktop profile on the helper keeps it alive, not just ours.
        if any(map(router_repo.is_wrapped, claude_cowork.library_gateway_base_urls())):
            clients.append(COWORK_CLIENT)
    except click.ClickException:
        clients.append(COWORK_CLIENT)  # unreadable: it may still use the helper
    for client in ("opencode", "pi"):
        try:
            if client == "opencode":
                path = _client_config_path(client)
                config = _read_json_config(client, path)
                entries = []
                for key in ("plugin", "plugins"):
                    value = config.get(key)
                    if isinstance(value, list):
                        entries.extend(value)
                if any(
                    isinstance(options := _opencode_plugin_options(entry), dict)
                    and router_repo.is_wrapped(options.get("baseURL"))
                    for entry in entries
                ):
                    clients.append(client)
            else:
                path = _client_config_path(client).parent / PI_PLUGIN_CONFIG_FILE
                config = _read_json_config(client, path)
                if router_repo.is_wrapped(config.get("baseUrl")):
                    clients.append(client)
        except Exception:
            pass
    return clients


def _reconcile_helper_endpoints() -> None:
    """Point Claude Code and Codex at the path that works; never raises.

    The repository helper while it answers, direct Router while it does not, so
    a dead local listener cannot strand them. Only the endpoint and its paired
    credential change, and only in a setup this CLI still owns.
    """
    healthy = router_repo.answering()
    for client, reconcile in (
        ("claude-code", _reconcile_claude_code_endpoint),
        ("codex", _reconcile_codex_endpoint),
        ("conductor", _reconcile_conductor_codex_endpoint),
    ):
        try:
            reconcile(_client_config_path(client), healthy)
        except Exception as exc:
            log_failure(f"{CLIENT_NAMES[client]} endpoint check failed: {exc!r}")


def _helper_endpoint(current: str, healthy: bool) -> tuple[str, bool] | None:
    """The direct URL and whether to use the helper; None when nothing changes."""
    direct = router_repo.unwrap_url(current)
    wanted = healthy and router_repo.is_wrapped(
        router_repo.attribution_url(direct, start=False)
    )
    return None if router_repo.is_wrapped(current) == wanted else (direct, wanted)


def _reconcile_claude_code_endpoint(path: Path, healthy: bool) -> None:
    with claude_code.settings_lock(path):
        state_path = claude_code.state_path(path)
        if not state_path.is_file():
            return
        state = claude_code.read_state(path)
        settings = claude_code.read_settings(path)
        environment = settings.get("env")
        current = (
            environment.get("ANTHROPIC_BASE_URL")
            if isinstance(environment, dict)
            else None
        )
        written = state.get("written", {}).get("env", {})
        # An endpoint or token the user edited by hand is theirs.
        if (
            not isinstance(current, str)
            or written.get("ANTHROPIC_BASE_URL") != current
            or written.get("ANTHROPIC_AUTH_TOKEN")
            != environment.get("ANTHROPIC_AUTH_TOKEN")
        ):
            return
        if (change := _helper_endpoint(current, healthy)) is None:
            return
        direct, wanted = change
        api_key = _stored_router_api_key("claude-code", path)
        endpoint, token = (
            router_repo.client_credentials(direct, api_key)
            if wanted
            else (direct, api_key)
        )
        if router_repo.is_wrapped(endpoint) != wanted:
            return
        pair = {"ANTHROPIC_BASE_URL": endpoint, "ANTHROPIC_AUTH_TOKEN": token}
        state["written"]["env"].update(pair)
        settings["env"].update(pair)
        # State first, as everywhere else, so the settings can always be undone.
        previous_state = state_path.read_text(encoding="utf-8")
        _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
        try:
            _write_private_file(path, json.dumps(settings, indent=2) + "\n")
        except Exception:
            _restore_private_file(state_path, previous_state)
            raise


def _reconcile_codex_endpoint(
    path: Path,
    healthy: bool,
    *,
    key_path: Path | None = None,
    receipt: Path | None = None,
    lock: AbstractContextManager | None = None,
) -> None:
    """Move Codex's Router provider between the helper and direct Router.

    The defaults are the user's own Codex home; Conductor's isolated home
    keeps its key and receipt elsewhere and has its own lock.
    """
    key_path = key_path or path.parent / "ramp-router-key"
    receipt = receipt or path.parent / "ramp-router-state.json"
    transaction = lock if lock is not None else codex_config_lock(path)
    with transaction:
        existing, data = _read_codex_config(path)
        provider = data.get("model_providers", {}).get(ROUTER_PROVIDER)
        current = provider.get("base_url") if isinstance(provider, dict) else None
        if not isinstance(current, str) or not receipt.exists():
            return
        if (change := _helper_endpoint(current, healthy)) is None:
            return
        direct, wanted = change
        # Authentication the user changed by hand is theirs: only the managed
        # key file or a local token this CLI registered is swapped.
        auth = provider.get("auth", {})
        command, expected = _codex_key_command(key_path)
        current_args = auth.get("args")
        tokens = router_repo.config_dir() / "router-agent-credentials"
        if not (
            auth.get("command") == command
            and isinstance(current_args, list)
            and current_args
            and current_args[:-1] == expected[:-1]
            and isinstance(current_args[-1], str)
            and (
                Path(current_args[-1]) == key_path
                or Path(current_args[-1]).parent == tokens
            )
        ):
            return
        endpoint, token = (
            router_repo.client_credentials(
                direct, key_path.read_text(encoding="utf-8").strip()
            )
            if wanted
            else (direct, None)
        )
        if router_repo.is_wrapped(endpoint) != wanted:
            return
        if token is not None:
            key_path = router_repo.local_token_path(token)
        _, args = _codex_key_command(key_path)
        updated = []
        for chunk in _config_chunks(existing):
            if chunk and _OWNED_CODEX_TABLE.match(chunk[0]) and ".auth" in chunk[0]:
                # Rendered from the parsed table, so no hand-parsing of values.
                auth = {**provider.get("auth", {}), "args": args}
                blank = len(chunk) - len("".join(chunk).rstrip().splitlines())
                chunk = [
                    chunk[0],
                    *(f"{key} = {_toml_value(value)}\n" for key, value in auth.items()),
                    *["\n"] * blank,
                ]
            elif chunk and _OWNED_CODEX_TABLE.match(chunk[0]):
                chunk = [
                    f"base_url = {json.dumps(endpoint)}\n"
                    if re.match(r"\s*base_url\s*=", line)
                    else line
                    for line in chunk
                ]
            updated.extend(chunk)
        updated_text = "".join(updated)
        # Only the endpoint and its credential may differ; anything else means
        # the text rewrite touched a value it should not have, so nothing is saved.
        auth = {**provider.get("auth", {}), "args": args}
        expected = {**provider, "base_url": endpoint, "auth": auth}
        providers = {**data["model_providers"], ROUTER_PROVIDER: expected}
        if tomllib.loads(updated_text) != {**data, "model_providers": providers}:
            raise click.ClickException("Could not rewrite the Codex Router endpoint.")
        _write_private_file(path, updated_text)


def _conductor_codex_config_path(path: Path) -> Path:
    """Conductor's isolated Codex config, beside its settings at ``path``."""
    return path.parent / "ramp-router" / CONDUCTOR_CODEX_HOME / "config.toml"


def _reconcile_conductor_codex_endpoint(path: Path, healthy: bool) -> None:
    """The same move for the Codex home Conductor spawns, under its own lock.

    Checked before the lock too, so a machine without Conductor gets no
    ~/.conductor directory from this background check.
    """
    state_path = _conductor_state_path(path)
    if not _conductor_receipt_enrolls(state_path):
        return
    with _conductor_settings_lock(path):
        if not _conductor_receipt_enrolls(state_path):
            return
        _reconcile_codex_endpoint(
            _conductor_codex_config_path(path),
            healthy,
            key_path=path.parent / "ramp-router" / CONDUCTOR_KEY_FILENAME,
            receipt=state_path,
            lock=nullcontext(),
        )


def _toml_value(value: object) -> str:
    """A scalar or string array as TOML; JSON's string escapes are TOML's too."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | str) or (
        isinstance(value, list) and all(isinstance(item, str) for item in value)
    ):
        return json.dumps(value)
    raise click.ClickException("Could not rewrite the Codex Router credential.")


def _refresh_router_base_url(client: str, path: Path) -> str:
    """Migrate only a saved CLI-owned production alias, not other deployments.

    Enrollment in ``configured_router_clients`` requires our setup receipt
    and credential. A current deployment override suppresses this migration;
    refresh still uses the saved endpoint so it cannot repoint a QA or custom
    setup when invoked from a different shell.
    """
    stored = _stored_router_base_url(client, path)
    if stored == LEGACY_ROUTER_BASE_URL and not any(
        os.environ.get(name, "").strip() for name in BASE_URL_ENVS
    ):
        return DEFAULT_ROUTER_BASE_URL
    return stored or router_base_url()


@contextmanager
def _pinned_usage_origin(origin: str | None, *, keep_override: bool = False):
    """Pin the dashboard origin a setup rewrite derives, then restore the environment.

    With no recorded origin, a model-only edit derives it from the saved
    endpoint and never from an unrelated override; refresh (``keep_override``)
    leaves the environment alone instead, since it may legitimately select
    a deployment for a setup that recorded none.
    """
    previous = os.environ.get(ROUTER_UI_URL_ENV)
    if origin:
        os.environ[ROUTER_UI_URL_ENV] = origin
    elif not keep_override:
        os.environ.pop(ROUTER_UI_URL_ENV, None)
    try:
        yield
    finally:
        if previous is None:
            os.environ.pop(ROUTER_UI_URL_ENV, None)
        else:
            os.environ[ROUTER_UI_URL_ENV] = previous


def _stored_usage_origin(client: str, path: Path | None) -> str | None:
    """The dashboard origin a saved setup sends session-usage calls to.

    A model-only edit rewrites the whole setup, so it must keep this origin
    rather than derive a new one from the environment: the saved key would
    otherwise be sent as a bearer token to a different host.
    """
    if path is None:
        return None
    try:
        if client == "claude-code":
            environment = claude_code.read_settings(path).get("env")
            value = (
                environment.get("ROUTER_BASE_URL")
                if isinstance(environment, dict)
                else None
            )
        elif client == "opencode":
            config = _read_json_config(client, path)
            package_path = _bundled_plugin_path(client)
            value = next(
                (
                    (_opencode_plugin_options(entry) or {}).get("usageBaseURL")
                    for entry in _opencode_plugin_entries(config)
                    if _is_router_plugin_entry(client, entry, package_path)
                ),
                None,
            )
        elif client == "pi":
            plugin = json.loads(
                (path.parent / PI_PLUGIN_CONFIG_FILE).read_text(encoding="utf-8")
            )
            value = plugin.get("usageBaseUrl") if isinstance(plugin, dict) else None
        elif client == "codex":
            # Recorded in the receipt; setups from before that record carry
            # it only on the cost hook's command line, as the ROUTER_BASE_URL
            # assignment that precedes the script.
            value = _read_state_file(path.parent / "ramp-router-state.json").get(
                CODEX_USAGE_ORIGIN_KEY
            )
            if not isinstance(value, str) or not value.strip():
                _, config = _read_codex_config(path)
                value = _codex_cost_hook_origin(config)
        else:
            return None
    except (click.ClickException, OSError, UnicodeError, ValueError):
        return None
    return value.rstrip("/") if isinstance(value, str) and value.strip() else None


def _codex_cost_hook_origin(config: dict) -> str | None:
    """The ROUTER_BASE_URL the registered Codex cost hook is given, if any."""
    hooks = config.get("hooks")
    groups = hooks.get("Stop") if isinstance(hooks, dict) else None
    if not isinstance(groups, list):
        return None
    for group in groups:
        for command in _hook_group_commands(group):
            if command is None or not _command_runs_cost_hook(command):
                continue
            invocation = cost_script.invocation(command)
            if invocation is not None:
                return invocation[0].get(cost_script.BASE_URL_OPTION)
            for token in shlex.split(command):
                name, separator, assigned = token.partition("=")
                if separator and name == "ROUTER_BASE_URL":
                    return assigned
    return None


def _stored_router_api_key(client: str, path: Path) -> str:
    """Read the credential this CLI previously wrote without exposing it."""
    api_key = None
    try:
        if client == "claude-code":
            settings = claude_code.read_settings(path)
            environment = settings.get("env")
            if isinstance(environment, dict):
                api_key = environment.get("ANTHROPIC_AUTH_TOKEN")
        elif client == "codex":
            api_key = (path.parent / "ramp-router-key").read_text(encoding="utf-8")
        elif client == "opencode":
            config = _read_json_config(client, path)
            package_path = _bundled_plugin_path(client)
            for entry in _opencode_plugin_entries(config):
                if not _is_router_plugin_entry(client, entry, package_path):
                    continue
                options = _opencode_plugin_options(entry)
                if options is not None:
                    api_key = options.get("apiKey")
                    break
        elif client == "pi":
            auth = _read_json_config(client, path.parent / "auth.json")
            credential = auth.get(ROUTER_PROVIDER)
            if isinstance(credential, dict):
                api_key = credential.get("key")
        elif client == "hermes":
            # Read straight from Hermes's .env: no subprocess, so receipt
            # scans stay cheap and work even when the binary is missing.
            api_key = hermes_agent.read_env_value(hermes_agent.ROUTER_KEY_ENV)
        elif client == "conductor":
            api_key = (path.parent / "ramp-router" / CONDUCTOR_KEY_FILENAME).read_text(
                encoding="utf-8"
            )
        elif client == "antigravity":
            config = antigravity.read_config(path)
            gateway = config.get("gateway")
            api_key = gateway.get("apiKey") if isinstance(gateway, dict) else None
        else:
            raise click.ClickException(
                f"Refreshing {CLIENT_NAMES[client]} is not supported by this CLI."
            )
    except (OSError, UnicodeError):
        api_key = None

    if isinstance(api_key, str) and api_key.strip():
        api_key = api_key.strip()
        if api_key.startswith("ramp-local-"):
            return router_repo.upstream_api_key(
                api_key, _stored_router_base_url(client, path) or ""
            )
        return api_key
    raise click.ClickException(
        f"Could not read the existing Ramp Router API key for {CLIENT_NAMES[client]}. "
        f"Run 'ramp router configure {client}' to repair it."
    )


def _configured_model(client: str, path: Path) -> str | None:
    """Return the client's selected Router model when one is still selected."""
    if client == "claude-code":
        config = claude_code.read_settings(path)
        model = config.get("model")
    elif client == "codex":
        _, config = _read_codex_config(path)
        model = config.get("model")
    elif client == "hermes":
        # A read failure propagates to the per-client failure handler:
        # suppressing it here made refresh silently replace the user's
        # selected model with the preferred default.
        config = hermes_agent.read_config_json("model")
        model = (
            config.get("default")
            if isinstance(config, dict)
            and config.get("provider") == HERMES_ROUTER_PROVIDER
            else None
        )
    elif client == "conductor":
        # Conductor's own UI chooses a model per chat, so the setup pins
        # nothing a refresh could preserve.
        model = None
    elif client == "antigravity":
        config = antigravity.read_config(path)
        models_cfg = config.get("models")
        model = (
            models_cfg.get("defaultModelId") if isinstance(models_cfg, dict) else None
        )
    else:
        config = _read_json_config(client, path)
        if client == "opencode":
            # A top-level model from before configure recorded its choice as
            # a plugin option (or that the user pinned since) still counts.
            model = _opencode_router_model_setting(config.get("model"))
            if model is None:
                package_path = integration_package_path(client).resolve()
                for entry in _opencode_plugin_entries(config):
                    if not _is_router_plugin_entry(client, entry, package_path):
                        continue
                    options = _opencode_plugin_options(entry) or {}
                    model = options.get("defaultModel")
                    break
        elif client == "pi" and config.get("defaultProvider") == ROUTER_PROVIDER:
            model = config.get("defaultModel")
        else:
            model = None
    return model if isinstance(model, str) and model else None


def router_base_url() -> str:
    """Return the Router this command should point clients at.

    The environment wins, then the workspace's Router while it runs.
    Otherwise production, as before Router logins existed: a saved login
    never retargets API-key commands or the scripts that run them.
    """
    for name in BASE_URL_ENVS:
        configured = os.environ.get(name, "").strip()
        if configured:
            return configured.rstrip("/")
    # A UI URL alone keeps naming only the dashboard, as it always has.
    if os.environ.get(ROUTER_UI_URL_ENV, "").strip():
        return DEFAULT_ROUTER_BASE_URL
    origin = _session_origin
    return router_base_url_for(origin) if origin else DEFAULT_ROUTER_BASE_URL


def router_base_url_for(origin: str) -> str:
    """The data plane serving the Router whose dashboard is ``origin``."""
    origin = origin.rstrip("/")
    for base, ui in KNOWN_DEPLOYMENT_UI_URLS.items():
        if ui == origin:
            return base
    # Any other origin is a single-origin deployment serving both.
    return f"{origin}/v1"


# Set by the TUI, whose worker threads have no click context to read the
# profile from, and which may run against a Router it hasn't saved yet.
_session_origin: str | None = None


def use_router_origin(origin: str | None) -> None:
    """Point this process's Router resolution at ``origin`` (the TUI's)."""
    global _session_origin
    _session_origin = origin.rstrip("/") if origin else None


# The model a fresh setup starts on. Router publishes no recommendation, and
# its listing order is presentation rather than a ranking, so naming one here
# is the only way to avoid defaulting everybody to whichever model happens to
# sort first. That means this goes stale on its own and has to be moved when a
# better default ships.
DEFAULT_MODEL = "gpt-6.1-sol"
# Router's preferred default before gpt-6.1-sol; only for recognising older
# automatic picks, so it must not follow DEFAULT_MODEL.
_LEGACY_DEFAULT_MODEL = "gpt-5.6-sol"
CODEX_DEFAULT_MODEL = "gpt-6.1-sol"


def _preferred_model(
    models: list[RouterModel],
    selected_model: str | None = None,
    *,
    fallback: str | None = None,
) -> str:
    """Pick the model to configure as the default.

    A listed selection is kept. Otherwise Router's fallback (``fallback``,
    from Router's coding-agent settings) when this list serves it, then the
    built-in ``DEFAULT_MODEL``, then the first model listed.
    """
    identifiers = [model.id for model in models]
    if selected_model in identifiers:
        return selected_model
    for preferred in (fallback, DEFAULT_MODEL):
        match = _listed_model(models, preferred)
        if match is not None:
            return match
    return identifiers[0]


def _listed_model(models: list[RouterModel], model: str | None) -> str | None:
    """The listed id for ``model``, matched by id or by the model it requests."""
    if not model:
        return None
    return next(
        (
            entry.id
            for entry in models
            if model in (entry.id, entry.metadata.request_name)
        ),
        None,
    )


def _router_fallback_model(
    client: str, api_key: str, base_url: str | None
) -> str | None:
    """Router's fallback model for ``client``, from its coding-agent settings."""
    return admin_defaults.fallback_model(client, api_key, _statusline_origin(base_url))


def _harness_default_model(
    client: str,
    config_path: Path,
    models: list[RouterModel],
    selected_model: str | None,
    *,
    fallback: str | None,
    explicit: bool = False,
) -> tuple[str, str | None]:
    """The model to save for a harness without a default of its own, and
    Router's own pick (the same model) when nobody chose it.

    A selection is kept while Router lists it, unless it is the model Router
    picked earlier for this setup (see router_picks), which is reconsidered so
    the setup follows Router's current fallback. An explicit selection is never
    reconsidered: it becomes the user's, even when it matches Router's pick.
    """
    if (
        not explicit
        and selected_model is not None
        and selected_model
        == router_picks.router_pick(client, config_path, selected_model)
    ):
        selected_model = None
    if selected_model in {model.id for model in models}:
        return selected_model, None
    model = _preferred_model(models, fallback=fallback)
    return model, model


def _codex_admin_default_model(
    admin_default: str | None, models: list[RouterModel], router_catalog: dict
) -> str | None:
    """The Codex catalog slug for the admin default, when Router can serve it.

    ``admin_default`` is Router's answer (see ``admin_defaults``), read
    before the config lock is taken. Codex's config.toml names models by
    the slug of Router's Codex catalog, which mostly carries display names
    ("Claude Fable 5.1") rather than request ids ("claude-fable-5-1"). The
    admin setting may use either, so a request id is mapped through its
    display name the same way the explicit ``configure model`` command maps
    one. A default naming a model Router no longer offers is ignored rather
    than written: Codex would otherwise start every new session on a model
    that cannot answer.
    """
    if admin_default is None:
        return None
    entries = [
        entry
        for entry in router_catalog.get("models") or []
        if isinstance(entry, dict) and isinstance(entry.get("slug"), str)
    ]
    if any(entry["slug"] == admin_default for entry in entries):
        return admin_default
    display_name = next(
        (model.metadata.display_name for model in models if model.id == admin_default),
        None,
    )
    if not display_name:
        return None
    return next(
        (
            entry["slug"]
            for entry in entries
            if display_name in (entry["slug"], entry.get("display_name"))
        ),
        None,
    )


def _recorded_admin_default_model(state_path: Path) -> str | None:
    """The admin default the Codex setup caches for the hooks, if any.

    Read leniently: a missing or unreadable receipt is reported in full by
    the configure path itself; here it only means there is nothing to apply.
    """
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    recorded = state.get(CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY)
    return recorded if isinstance(recorded, str) and recorded else None


_CODEX_MODEL_LINE = re.compile(r"^\s*(?:model|\"model\"|'model')\s*=")


def _apply_codex_admin_default(path: Path) -> bool:
    """Put config.toml's model back to the cached admin default; report a write.

    The hook half of enforcement: no network, one lock, and a no-op when the
    model already matches, which is the common case. Only the root ``model``
    line changes, so a session's other edits survive, and only while this
    config is still the Router setup the receipt describes: after an
    unconfigure the restored file is the user's, whatever a stale hook group
    still says.

    Codex resolves a session's model before it runs SessionStart, so this
    reset reaches the sessions started after it, not the one running it. A
    pick made with ``/model`` and abandoned without a finished turn (``/new``
    or quit before the model answers) therefore starts exactly one more
    session on the pick; that session's own start puts the default back.
    """
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.is_file():
        return False
    with codex_config_lock(path):
        # Read under the lock: a refresh clearing the default while this
        # hook waited must not have its config overwritten from a receipt
        # read before it ran.
        admin_default = _recorded_admin_default_model(state_path)
        if admin_default is None:
            return False
        existing, existing_data = _read_codex_config(path)
        if existing_data.get("model_provider") != ROUTER_PROVIDER:
            return False
        if existing_data.get("model") == admin_default:
            return False
        updated = _rewrite_codex_root_model(existing, existing_data, admin_default)
        if updated is None:
            # A model set in a way this line rewrite cannot reach (a
            # dotted-key table, say) is left alone rather than guessed at.
            return False
        _write_private_file(path, updated)
        return True


def _rewrite_codex_root_model(
    existing: str, existing_data: dict, model: str
) -> str | None:
    """Return ``existing`` with only its root ``model`` set to ``model``, or None.

    Chunking splits on table headers only, so a root-level multiline string
    can carry lines that look like ``model = ...``. Each candidate line is
    tried in turn and accepted only when the result parses to the same
    document with just the root ``model`` changed; a line inside a string
    changes that string and is rejected. With no ``model`` key at all, the
    assignment is appended to the root table under the same check.
    """
    chunks = _config_chunks(existing)
    root = chunks[0]
    rest = "".join("".join(chunk) for chunk in chunks[1:])
    replacement = f"model = {json.dumps(model)}\n"
    expected = {**existing_data, "model": model}
    candidates = (
        [
            [*root[:index], replacement, *root[index + 1 :]]
            for index, line in enumerate(root)
            if _CODEX_MODEL_LINE.match(line)
        ]
        if "model" in existing_data
        else [[*root, replacement]]
    )
    for candidate in candidates:
        updated = "".join(candidate) + rest
        try:
            parsed = tomllib.loads(updated)
        except tomllib.TOMLDecodeError:
            continue
        if parsed == expected:
            return updated
    return None


def _codex_hooks_awaiting_trust(path: Path) -> list[str]:
    """Name the managed Codex hook events whose handlers Codex has not trusted.

    Codex skips a non-managed hook until the user reviews it, recording trust
    under ``hooks.state."<config path>:<event>:<group>:<handler>"``. Nothing
    here can grant that trust — the review is Codex's safeguard — but a setup
    whose hooks have never run is one the user needs to hear about, because
    the admin default reset and the session sync both live in those hooks.
    An entry present but stale (Codex re-flags a changed command) reads as
    trusted here; Codex itself warns about that case at startup.
    """
    try:
        _, config = _read_codex_config(path)
    except click.ClickException:
        return []
    hooks = config.get("hooks")
    if not isinstance(hooks, dict):
        return []
    state = hooks.get("state")
    state = state if isinstance(state, dict) else {}
    # Codex keys entries by the resolved path; a symlinked home differs.
    key_paths = dict.fromkeys((str(path), str(path.resolve())))
    awaiting = []
    for event_table, snake, event in (
        ("SessionStart", "session_start", None),
        ("Stop", "stop", SYNC_HOOK_STOP_EVENT),
    ):
        groups = hooks.get(event_table)
        if not isinstance(groups, list):
            continue
        for group_index, group in enumerate(groups):
            handlers = group.get("hooks") if isinstance(group, dict) else None
            if not isinstance(handlers, list):
                continue
            for handler_index, handler in enumerate(handlers):
                command = handler.get("command") if isinstance(handler, dict) else None
                if not isinstance(command, str) or not _command_runs_session_sync(
                    command, event
                ):
                    continue
                records = (
                    state.get(f"{key_path}:{snake}:{group_index}:{handler_index}")
                    for key_path in key_paths
                )
                if not any(
                    isinstance(record, dict) and record.get("trusted_hash")
                    for record in records
                ):
                    awaiting.append(event_table)
    return awaiting


def _trust_codex_router_hooks(
    path: Path,
    codex_executable: str | os.PathLike[str] | None,
    cost_hook_command: str | None,
    sync_hook_command: str | None,
) -> None:
    """Record Codex trust for the hooks this configure wrote. Caller holds the lock.

    Choosing to configure Router for Codex is the consent to its hooks, so
    they are trusted here rather than left for a review prompt in the Codex
    CLI or app. Only the exact commands Router wrote are trusted, and a
    user-authored sync group stays the user's to review. The entries are
    recorded so unconfigure removes them with the hooks; entries a previous
    configure recorded that no longer name a Router hook are removed now.
    Best effort: when Codex cannot be asked, the hooks keep their current
    trust and configure reports them as awaiting review.
    """
    state_path = path.parent / "ramp-router-state.json"
    try:
        receipt = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return
    if not isinstance(receipt, dict):
        return
    commands, retained = set(), set()
    if cost_hook_command is not None:
        commands.add(("stop", cost_hook_command))
    elif router_settings.harness_widget_enabled():
        # A skipped download keeps the registered hook, and the trust already
        # recorded for it, but grants none it did not have.
        retained = {("stop", c) for c in _retained_codex_cost_hook_commands(path)}
    if (
        sync_hook_command is not None
        and receipt.get(CODEX_SYNC_HOOK_STATE_KEY) != SYNC_HOOK_USER_MANAGED
    ):
        commands.add(("sessionStart", sync_hook_command))
    stop_sync_command = session_sync_hook_command(
        CODEX_CLIENT_NAME, SYNC_HOOK_STOP_EVENT
    )
    if (
        stop_sync_command is not None
        and receipt.get(CODEX_STOP_SYNC_HOOK_STATE_KEY) != SYNC_HOOK_USER_MANAGED
    ):
        commands.add(("stop", stop_sync_command))
    recorded = _recorded_codex_hook_trust(receipt)
    try:
        trusted = codex_hook_trust.trust_router_hooks(
            codex_executable, path, commands, retained, recorded
        )
    except codex_hook_trust.TrustUnavailable:
        return
    stale = {
        key: digest for key, digest in recorded.items() if trusted.get(key) != digest
    }
    if stale:
        try:
            config = path.read_text(encoding="utf-8")
            updated = _without_codex_hook_trust(config, stale)
            if updated != config:
                tomllib.loads(updated)
                _write_private_file(path, updated)
        except (OSError, UnicodeError, tomllib.TOMLDecodeError):
            # Kept in the receipt below, so unconfigure retries the removal.
            trusted = {**stale, **trusted}
    if trusted != recorded:
        receipt[CODEX_HOOK_TRUST_STATE_KEY] = trusted
        try:
            _write_private_file(state_path, json.dumps(receipt, indent=2) + "\n")
        except OSError:
            pass


def _retained_codex_cost_hook_commands(path: Path) -> set[str]:
    """The commands of the cost-hook Stop groups configure kept as they were."""
    try:
        config = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return set()
    return {
        command
        for chunk in _config_chunks(config)
        if _is_owned_cost_hook_chunk(chunk)
        for group in tomllib.loads("".join(chunk))["hooks"]["Stop"]
        for command in _hook_group_commands(group)
        if command is not None
    }


def _recorded_codex_hook_trust(receipt: dict) -> dict[str, str]:
    recorded = receipt.get(CODEX_HOOK_TRUST_STATE_KEY)
    if not isinstance(recorded, dict):
        return {}
    return {
        key: digest
        for key, digest in recorded.items()
        if isinstance(key, str) and isinstance(digest, str)
    }


_TRUSTED_HASH_LINE = re.compile(r"^\s*trusted_hash\s*=")


def _without_codex_hook_trust(config: str, recorded: dict[str, str]) -> str:
    """Drop the hooks.state tables configure trusted, and only those.

    A table goes only when its key is one configure recorded and its
    trusted_hash is still the one recorded: a hash the user re-trusted for a
    hook they changed is theirs. Other settings in the table, such as
    `enabled = false`, stay with just the trusted_hash removed. Codex writes
    each entry as its own [hooks.state."<key>"] table; an emptied
    [hooks.state] header goes too.
    """
    if not recorded:
        return config
    chunks = _config_chunks(config)
    kept = []
    removed = False
    for chunk in chunks:
        try:
            parsed = tomllib.loads("".join(chunk)) if chunk else {}
        except tomllib.TOMLDecodeError:
            kept.append(chunk)
            continue
        hooks = parsed.get("hooks")
        if not isinstance(hooks, dict):
            kept.append(chunk)
            continue
        state = hooks.get("state")
        if (
            set(parsed) == {"hooks"}
            and set(hooks) == {"state"}
            and isinstance(state, dict)
            and len(state) == 1
            and all(
                isinstance(entry, dict)
                and key in recorded
                and recorded[key] == entry.get("trusted_hash")
                for key, entry in state.items()
            )
        ):
            # Only the trust is ours; a user's `enabled = false` stays.
            ((key, entry),) = state.items()
            changed = True
            if set(entry) != {"trusted_hash"}:
                stripped = [
                    line for line in chunk if not _TRUSTED_HASH_LINE.match(line)
                ]
                rest = {k: v for k, v in entry.items() if k != "trusted_hash"}
                try:
                    ok = tomllib.loads("".join(stripped)) == {
                        "hooks": {"state": {key: rest}}
                    }
                except tomllib.TOMLDecodeError:
                    ok = False
                kept.append(stripped if ok else chunk)
                changed = ok
            removed = removed or changed
            continue
        kept.append(chunk)
    try:
        remaining = tomllib.loads("".join("".join(chunk) for chunk in kept) or "\n")
    except tomllib.TOMLDecodeError:
        return config
    remaining_hooks = remaining.get("hooks")
    if not (isinstance(remaining_hooks, dict) and remaining_hooks.get("state")):
        kept = [
            chunk
            for chunk in kept
            if not (chunk and _CODEX_HOOK_STATE_TABLE.match(chunk[0]))
        ]
    if not removed:
        return config
    return "".join("".join(chunk) for chunk in kept).rstrip() + "\n"


def _codex_hook_trust_note_lines(path: Path) -> list[str]:
    events = _codex_hooks_awaiting_trust(path)
    if not events:
        return []
    return [
        "Codex has not trusted Ramp's hooks yet, so they are not running:",
        *(f"  {event}" for event in dict.fromkeys(events)),
        "",
        "Until they are trusted, the admin default model is applied only by "
        "'ramp router refresh', and a model picked in one session carries over "
        "to the next.",
        "",
        'To trust them, start the Codex CLI and choose "Trust all and continue" '
        "at the hooks prompt, or run /hooks and press t. Codex asks again "
        "whenever a hook's command changes.",
    ]


def _configure_client(
    client: str,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None = None,
    selected_model: str | None = None,
    claude_model_view: str | None = None,
    codex_model_view: str | None = None,
    plugin_model_view: str | None = None,
    antigravity_model_view: str | None = None,
    preserve_model_view_ownership: bool = False,
    hermes_require_receipt: bool = False,
    hermes_lock_held: bool = False,
    conductor_require_receipt: bool = False,
    conductor_lock_held: bool = False,
    antigravity_require_receipt: bool = False,
    strict_model: bool = False,
    explicit_model: bool = False,
    replace_model: str | bool | None | object = _UNCHECKED,
    expected_connection: tuple[str, str] | None = None,
) -> tuple[Path, str, bool]:
    """Configure one client, reporting whether it replaced an outdated setup.

    ``explicit_model`` makes Codex and Claude Code write ``selected_model`` as
    given instead of re-reading their config for a selection or applying a
    workspace default; ``strict_model`` implies it. For the other harnesses it
    keeps ``selected_model`` as the user's choice even when it matches the model
    Router picked on its own, so a later fallback change doesn't move it.
    For Codex, ``replace_model`` does the same, but only while its config still holds
    that selection (None for no selection) when the write happens; a selection
    changed since is kept instead.
    For OpenCode, ``replace_model=True`` marks an explicit model change, which
    may displace a setting setup and refresh otherwise leave to the user.
    """
    if client == "claude-code":
        path = _client_config_path(client)
        return (
            path,
            _configure_claude_code(
                path,
                api_key,
                models,
                base_url=base_url,
                selected_model=selected_model,
                model_view=claude_model_view or "compact",
                preserve_model_view_ownership=preserve_model_view_ownership,
                expected_connection=expected_connection,
                explicit_model=strict_model or explicit_model,
            ),
            False,
        )

    if client == "codex":
        path = _codex_config_path()
        default_model, repaired = _configure_codex(
            path,
            api_key,
            models,
            base_url=base_url,
            selected_model=selected_model,
            **(
                {"model_view": codex_model_view} if codex_model_view is not None else {}
            ),
            **({"strict_model": True} if strict_model else {}),
            **({"explicit_model": True} if explicit_model else {}),
            **({} if replace_model is _UNCHECKED else {"replace_model": replace_model}),
        )
        return path, default_model, repaired

    if client == "antigravity":
        path = _client_config_path(client)
        default_model = _configure_antigravity(
            path,
            api_key,
            models,
            base_url=base_url,
            selected_model=selected_model,
            model_view=antigravity_model_view,
            require_receipt=antigravity_require_receipt,
            expected_connection=expected_connection,
            explicit_model=strict_model or explicit_model,
            replace_model=replace_model,
        )
        return path, default_model, False

    config_path = (
        _client_config_path(client)
        if client in ("hermes", "conductor")
        else _json_config_path(client)
    )
    if selected_model is None and not (strict_model or explicit_model):
        # A repeat configure keeps the model already chosen for this setup;
        # a model Router picked on its own is reconsidered instead.
        try:
            selected_model = _configured_model(client, config_path)
        except click.ClickException:
            selected_model = None
    explicit = strict_model or explicit_model
    opencode_latest = _opencode_latest_pick() if client == "opencode" else None
    picked = _opencode_new_pick(opencode_latest)
    if not explicit and picked in {model.id for model in models}:
        # Picked in OpenCode since Router last looked: the user's choice. A
        # pick this setup's Router doesn't serve (OpenCode keeps one recent
        # list for every setup) leaves the saved choice as it is.
        selected_model, explicit = picked, True
    default_model, router_pick = _harness_default_model(
        client,
        config_path,
        models,
        selected_model,
        fallback=_router_fallback_model(client, api_key, base_url),
        explicit=explicit,
    )
    if client == "hermes":
        path = _client_config_path(client)
        # Refresh already holds the Hermes config lock around its reads and
        # this write; the advisory flock is per open file and not reentrant,
        # so it routes around the lock-taking wrapper instead of deadlocking
        # on a second acquisition.
        hermes_configure = (
            _configure_hermes_locked if hermes_lock_held else _configure_hermes
        )
        hermes_configure(
            path,
            api_key,
            default_model,
            base_url=base_url,
            require_receipt=hermes_require_receipt,
        )
        router_picks.record(client, path, router_pick)
        return path, default_model, False

    if client == "conductor":
        path = _client_config_path(client)
        _configure_conductor(
            path,
            api_key,
            default_model,
            base_url=base_url,
            require_receipt=conductor_require_receipt,
            lock_held=conductor_lock_held,
            models=models,
        )
        router_picks.record(client, path, router_pick)
        return path, default_model, False

    path = _json_config_path(client)
    _configure_plugin_client(
        client,
        path,
        api_key,
        default_model,
        base_url=base_url,
        replace_model=replace_model is True,
        model_view=plugin_model_view,
    )
    router_picks.record(client, path, router_pick)
    if client == "opencode":
        _record_opencode_seen_pick(opencode_latest)
    return path, default_model, False


def _refresh_client_models(
    client: str,
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None,
    selected_model: str | None,
    replace_model: str | None | object = _UNCHECKED,
) -> str:
    """Write only one setup's model list and default model; return the default.

    The background refresh mode. Every other setting (endpoint, key, headers,
    hooks, status line, auto-compact window, plugin entries) stays as the user
    has it; configure and `ramp router refresh` are what rewrite those. Only a
    selection Router made is moved, never one the user chose outside Router.
    Refresh already holds the Hermes and Conductor locks around this call.
    """
    if client == "claude-code":
        return _refresh_claude_code_model(
            path, api_key, models, base_url=base_url, selected_model=selected_model
        )
    if client == "codex":
        return _refresh_codex_models(
            path,
            api_key,
            models,
            base_url=base_url,
            selected_model=selected_model,
            replace_model=replace_model,
        )
    if client == "antigravity":
        return _refresh_antigravity_models(
            path,
            api_key,
            models,
            base_url=base_url,
            selected_model=selected_model,
            replace_model=replace_model,
        )
    pick_path = path if client in ("hermes", "conductor") else _json_config_path(client)
    opencode_latest = _opencode_latest_pick() if client == "opencode" else None
    picked = _opencode_new_pick(opencode_latest)
    if picked not in {model.id for model in models}:
        # A pick this setup's Router doesn't serve leaves the saved choice.
        picked = None
    default_model, router_pick = _harness_default_model(
        client,
        pick_path,
        models,
        picked or selected_model,
        fallback=_router_fallback_model(client, api_key, base_url),
        # Picked in OpenCode since Router last looked: the user's choice.
        explicit=picked is not None,
    )
    if client == "hermes":
        effective = _refresh_hermes_model(path, default_model)
    elif client == "conductor":
        _refresh_conductor_models(
            path, api_key, default_model, models, base_url=base_url
        )
        effective = default_model
    else:
        effective = _refresh_plugin_model(
            client, _json_config_path(client), default_model
        )
    # A setup the user moved off Router's provider keeps its record as it was.
    if effective == default_model:
        router_picks.record(client, pick_path, router_pick)
    if client == "opencode":
        _record_opencode_seen_pick(opencode_latest)
    return effective


def _not_configured(client: str) -> click.ClickException:
    return click.ClickException(
        f"Ramp Router is no longer configured in {CLIENT_NAMES[client]}."
    )


def _refresh_claude_code_model(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None,
    selected_model: str | None,
) -> str | None:
    """Rewrite Claude Code's saved default and owned picker; return the default.

    The workspace default wins as it does in configure, and its cached copy
    in the receipt follows, so the hooks put back the current default. A
    cleared default puts the displaced model back. Without one, a model the
    user picked outside Router's list is theirs, and no saved model (Default
    in ``/model``) stays that way: Claude Code's own default applies. Only a
    model Router picked on its own is reconsidered (see _claude_code_choice).
    """
    # Discovery before the lock, as in _configure_claude_code. None when
    # Router did not answer: a background run then keeps the recorded
    # default instead of dropping it for a transient failure, provided it
    # was read under the saved connection; a key the user swapped in by hand
    # names a workspace whose default the receipt does not know, so a
    # default cached for the old one is dropped, not carried over.
    origin = _statusline_origin(base_url)
    picker_view = "all" if _configured_claude_model_view_all(path) else "compact"
    picker_options = _claude_code_picker_options(
        api_key, models, view=picker_view, base_url=base_url
    )
    harnesses = admin_defaults.coding_agent_settings(api_key, origin)
    connection = _claude_code_default_connection(api_key, origin)
    builtin_default = claude_code_default.builtin_default_model()
    router_fallback = _router_fallback_model("claude-code", api_key, base_url)
    with claude_code.settings_lock(path):
        if not claude_code.state_path(path).is_file():
            raise _not_configured("claude-code")
        if _stored_router_api_key(
            "claude-code", path
        ) != api_key or _refresh_router_base_url("claude-code", path) != (
            base_url or router_base_url()
        ):
            raise click.ClickException(
                "The Claude Code connection changed during the update. Reload before saving."
            )
        state = claude_code.read_state(path)
        settings = claude_code.read_settings(path)
        current = settings.get("model")
        if (
            selected_model is not None
            and selected_model == current
            and current == _router_claude_code_pick(state, current, models)
        ):
            # Router's own pick, not a choice to keep: reconsider it, so the
            # setup returns to Claude Code's default once Router serves it.
            selected_model = None
        model, default_records, router_pick = _resolve_claude_code_model(
            settings,
            state,
            models,
            selected_model=selected_model,
            explicit_model=False,
            harnesses=harnesses,
            connection=connection,
            builtin_default=builtin_default,
            router_fallback=router_fallback,
        )
        recorded, _displaced = _recorded_claude_code_default(state, connection)
        if (
            not default_records
            and recorded is None
            and not (
                current is None
                or current == state["written"]["top_level"].get("model")
                or claude_code._is_router_model(current)
            )
        ):
            # A model the user picked outside Router's list is theirs. Only
            # the receipt moves, and only to drop a default another
            # connection cached, which no longer applies to this one.
            model, updated = current, settings
            new_state = _with_claude_code_default_records(state, {})
            new_state[claude_code.ROUTER_DEFAULT_MODEL_STATE_KEY] = None
        else:
            updated, new_state = claude_code.plan_model_update(settings, state, model)
            new_state = _with_claude_code_default_records(new_state, default_records)
            new_state[claude_code.ROUTER_DEFAULT_MODEL_STATE_KEY] = router_pick
            updated, new_state = claude_code.plan_automatic_subagent_cleanup(
                updated, path, new_state
            )
        # A view edited during discovery wins; the next refresh can fetch it.
        if (
            picker_options is not None
            and claude_code.model_view(settings, path) == picker_view
        ):
            updated, new_state = claude_code.plan_model_picker_update(
                updated, new_state, picker_options
            )
        if not router_settings.harness_widget_enabled():
            updated = claude_code.without_router_statusline(updated, path)
        if updated == settings and new_state == state:
            return model
        state_path = claude_code.state_path(path)
        # State first, so a successful settings write is always paired with
        # the managed values needed to undo it.
        overlay = _prepare_claude_original_settings(path, new_state)
        try:
            _write_private_file(state_path, json.dumps(new_state, indent=2) + "\n")
        except OSError as exc:
            raise click.ClickException(
                f"Could not save Claude Code setup state to {state_path}: {exc}"
            ) from None
        if updated == settings:
            _save_claude_original_settings(*overlay)
            return model
        try:
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
        except OSError as exc:
            _restore_private_file(state_path, json.dumps(state, indent=2) + "\n")
            raise click.ClickException(
                f"Could not update Claude Code settings {path}: {exc}"
            ) from None
        _save_claude_original_settings(*overlay)
    return model


def _with_root_model(path: Path, config: str, data: dict, model: str) -> str:
    """The Codex config with only its root ``model`` set to ``model``.

    Quoted keys are matched too, and the result is parsed before it is
    returned, so a config this cannot rewrite is reported, not corrupted.
    """
    updated = _rewrite_codex_root_model(config, data, model)
    if updated is None:
        raise click.ClickException(f"Could not update the model in {path}.")
    return updated


def _write_model_files(writes: list[tuple[Path, str]], client: str) -> None:
    """Write each changed file in order, putting every one back if any fails."""
    previous = [
        (path, path.read_text(encoding="utf-8") if path.exists() else None)
        for path, _ in writes
    ]
    try:
        for path, content in writes:
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_private_file(path, content)
    except OSError as exc:
        for path, content in previous:
            _restore_private_file(path, content)
        raise click.ClickException(
            f"Could not update the {CLIENT_NAMES[client]} model list: {exc}"
        ) from None


def _changed(path: Path, content: str) -> bool:
    try:
        return path.read_text(encoding="utf-8") != content
    except (OSError, UnicodeError):
        return True


def _refresh_codex_models(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None,
    selected_model: str | None,
    replace_model: str | None | object = _UNCHECKED,
) -> str:
    """Rewrite Codex's Router catalog and root ``model``; nothing else.

    The harness prompt file follows the model it was read for, so it moves
    with a changed model when this setup already points Codex at it. The
    admin default wins as it does in configure, and its cached copy in the
    receipt follows, so the Codex hooks put back the current default.
    """
    # Discovery before the lock, as in _configure_codex.
    router_catalog = _fetch_codex_catalog(api_key, base_url=base_url)
    compact_models = (
        _fetch_models(api_key, model_view="compact", base_url=base_url)
        if _configured_codex_model_view(path) == "compact"
        else None
    )
    # None when Router did not answer: a background run then keeps the
    # recorded default instead of dropping it for a transient failure.
    harnesses = admin_defaults.coding_agent_settings(
        api_key, _statusline_origin(base_url)
    )
    codex_executable = shutil.which("codex") or _codex_app_bundled_cli()
    native_windows = _codex_bundled_context_windows(codex_executable)
    builtin_default = codex_default.builtin_default_model(codex_executable)
    router_fallback = _router_fallback_model(CODEX_CLIENT_NAME, api_key, base_url)
    with codex_config_lock(path):
        existing, existing_data = _read_codex_config(path)
        state_path = path.parent / "ramp-router-state.json"
        if (
            not state_path.exists()
            or existing_data.get("model_provider") != ROUTER_PROVIDER
        ):
            raise _not_configured("codex")
        if replace_model is not _UNCHECKED:
            if existing_data.get("model") != replace_model:
                selected_model = existing_data.get("model")
        elif selected_model is not None:
            # Read again after discovery, as _configure_codex_in_lock does.
            selected_model = existing_data.get("model")
            if selected_model == router_picks.router_pick(
                CODEX_CLIENT_NAME, path, selected_model
            ):
                # Router's own earlier pick, not a choice to keep.
                selected_model = None
        default_model, router_pick = _preferred_codex_model(
            models,
            router_catalog,
            selected_model,
            builtin_default=builtin_default,
            router_fallback=router_fallback,
        )
        try:
            receipt = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError) as exc:
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}: {exc}"
            ) from None
        if not isinstance(receipt, dict):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        recorded_default = receipt.get(CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY)
        admin_default = (
            _codex_admin_default_model(
                admin_defaults.effective_model(harnesses, CODEX_CLIENT_NAME),
                models,
                router_catalog,
            )
            if harnesses is not None
            else _codex_admin_default_model(
                recorded_default if isinstance(recorded_default, str) else None,
                models,
                router_catalog,
            )
        )
        if admin_default is not None:
            default_model, router_pick = admin_default, None
        picker_catalog = router_catalog
        if receipt.get(CODEX_MODEL_VIEW_KEY) != "all":
            if compact_models is None:
                raise click.ClickException(
                    "The Codex model view changed during discovery. Run the command again."
                )
            picker_catalog = _compact_codex_catalog(
                router_catalog, compact_models, default_model
            )
        catalog_body = _render_codex_catalog(
            picker_catalog, default_model, models, native_windows=native_windows
        )
        writes: list[tuple[Path, str]] = []
        original_receipt = dict(receipt)
        receipt[CODEX_ROUTER_CATALOG_DIGEST_KEY] = _content_digest(catalog_body)
        if admin_default is not None:
            receipt[CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY] = admin_default
        else:
            receipt.pop(CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY, None)
        if receipt != original_receipt:
            # The receipt first: unconfigure recognizes the catalog by it.
            writes.append((state_path, json.dumps(receipt, indent=2) + "\n"))
        catalog_path = path.parent / CODEX_ROUTER_CATALOG
        if _changed(catalog_path, catalog_body):
            writes.append((catalog_path, catalog_body))
        config = (
            existing
            if router_settings.harness_widget_enabled()
            else _without_managed_cost_hook(existing, receipt)
        )
        if existing_data.get("model") != default_model:
            config = _with_root_model(
                path, config, tomllib.loads(config), default_model
            )
        if config != existing:
            writes.append((path, config))
        if existing_data.get("model") != default_model:
            instructions_path = path.parent / "ramp-router-instructions.md"
            if existing_data.get("model_instructions_file") == str(
                instructions_path.resolve()
            ):
                prompt = _codex_harness_prompt(default_model, router_models=models)
                if prompt:
                    writes.append((instructions_path, prompt))
        _write_model_files(writes, "codex")
        router_picks.record(CODEX_CLIENT_NAME, path, router_pick)
    return default_model


def _refresh_conductor_models(
    path: Path,
    api_key: str,
    default_model: str,
    models: list[RouterModel],
    *,
    base_url: str | None,
) -> None:
    """Rewrite the isolated Codex home's catalog and ``model``; nothing else."""
    vendored_codex = conductor.vendored_binary("codex")
    router_catalog = _render_codex_catalog(
        _fetch_codex_catalog(api_key, base_url=base_url),
        default_model,
        models,
        native_windows=_codex_bundled_context_windows(
            vendored_codex if vendored_codex.is_file() else None
        ),
    )
    if not _conductor_receipt_enrolls(_conductor_state_path(path)):
        raise _not_configured("conductor")
    codex_home = path.parent / "ramp-router" / CONDUCTOR_CODEX_HOME
    config_path = codex_home / "config.toml"
    existing, data = _read_codex_config(config_path)
    if data.get("model_provider") != ROUTER_PROVIDER:
        raise _not_configured("conductor")
    writes: list[tuple[Path, str]] = []
    catalog_path = codex_home / CODEX_ROUTER_CATALOG
    if _changed(catalog_path, router_catalog):
        writes.append((catalog_path, router_catalog))
    if data.get("model") != default_model:
        writes.append(
            (config_path, _with_root_model(config_path, existing, data, default_model))
        )
        if data.get("model_instructions_file"):
            prompt = _codex_harness_prompt_from(
                vendored_codex if vendored_codex.is_file() else None,
                default_model,
                bundled=True,
                router_models=models,
            )
            if prompt:
                writes.append((codex_home / "ramp-router-instructions.md", prompt))
    _write_model_files(writes, "conductor")


def _refresh_hermes_model(path: Path, default_model: str) -> str:
    """Move Hermes's ``model.default`` off a model Router no longer serves.

    Returns the model in effect afterwards.
    """
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.exists() or not _hermes_receipt_enrolls(state_path):
        raise _not_configured("hermes")
    live = hermes_agent.read_config_json("model")
    if not (isinstance(live, dict) and live.get("provider") == HERMES_ROUTER_PROVIDER):
        # The user moved Hermes to another provider.
        current = live.get("default") if isinstance(live, dict) else None
        return current if isinstance(current, str) else ""
    if live.get("default") == default_model:
        return default_model
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError
    except (OSError, UnicodeError, ValueError):
        raise click.ClickException(
            f"Could not read Ramp Router setup state from {state_path}."
        ) from None
    # A default this CLI chose, so unconfigure may restore over it.
    state["written_model_default"] = default_model
    try:
        _write_private_file(state_path, json.dumps(state, indent=2) + "\n")
    except OSError as exc:
        raise click.ClickException(f"Could not write {state_path}: {exc}") from None
    hermes_agent.set_config_value("model.default", default_model)
    return default_model


def _refresh_plugin_model(client: str, path: Path, default_model: str) -> str:
    """Move OpenCode's or Pi's Router default model; return the one in effect."""
    if not (path.parent / "ramp-router-state.json").exists():
        raise _not_configured(client)
    text, config = _read_json_text(client, path)
    prefix = f"{ROUTER_PROVIDER}/"
    if client == "opencode" and _opencode_default_model_paths(config):
        return _refresh_opencode_plugin_model(path, text, config, default_model)
    if client == "opencode":
        key, value = "model", f"{prefix}{default_model}"
        current = config.get(key)
        ours = isinstance(current, str) and current.startswith(prefix)
    else:
        key, value = "defaultModel", default_model
        current = config.get(key)
        ours = config.get("defaultProvider") == ROUTER_PROVIDER
    if not ours:
        # The user moved this agent off Router's provider.
        return current.removeprefix(prefix) if isinstance(current, str) else ""
    if current == value:
        return default_model
    updated = _edit_json_values(text, [((key,), value)])
    if updated is None:
        raise _unedited(path)
    _write_model_files([(path, updated)], client)
    return default_model


def _read_json_text(client: str, path: Path) -> tuple[str, dict]:
    """A JSON config's text and its parsed value, read once."""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise click.ClickException(
            f"Could not read {CLIENT_NAMES[client]} config {path}: {exc}"
        ) from None
    try:
        config = json5.loads(text)
        if not isinstance(config, dict):
            raise ValueError("the top-level value must be an object")
    except ValueError as exc:
        raise click.ClickException(
            f"Could not read {CLIENT_NAMES[client]} config {path}: {exc}"
        ) from None
    return text, config


def _edit_json_values(
    text: str, edits: list[tuple[tuple[str | int, ...], object]]
) -> str | None:
    """``text`` with each value replaced in place, or None if that is unsafe.

    Comments, trailing commas, and layout stay as the user wrote them. The
    result must parse to the original with only those values changed. When
    the text cannot be edited that way, strict JSON is rewritten (it has no
    comments to lose); a JSON5 file is never reformatted, and None is returned.
    """
    expected = json5.loads(text)
    updated: str | None = text
    for keys, value in edits:
        target = expected
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
        if updated is not None:
            updated = json5_edit.replace_value(updated, keys, value)
    if updated is not None and json5.loads(updated) == expected:
        return updated
    try:
        json.loads(text)
    except ValueError:
        return None
    return json.dumps(expected, indent=2) + "\n"


def _unedited(path: Path) -> click.ClickException:
    """The failure for a model change that would reformat a JSON5 file.

    Raised, not just logged, so the refresh counts as failed and the
    scheduled job retries it on its backoff instead of acknowledging it.
    """
    return click.ClickException(
        f"Left the model in {path} as it is: it could not be changed without "
        "reformatting the file. Run 'ramp router refresh' to update it."
    )


def _opencode_default_model_paths(config: dict) -> list[tuple[str | int, ...]]:
    """Where the Router plugin options in one OpenCode config hold ``defaultModel``.

    Only a v2 setup writes that option; there it, not the config's ``model``,
    is the Router default.
    """
    package_path = _bundled_plugin_path("opencode")
    paths: list[tuple[str | int, ...]] = []
    for key in ("plugin", "plugins"):
        entries = config.get(key)
        if not isinstance(entries, list):
            continue
        for index, entry in enumerate(entries):
            if not _is_router_plugin_entry("opencode", entry, package_path):
                continue
            if isinstance(entry, list) and len(entry) > 1:
                options_key: str | int = 1
            elif isinstance(entry, dict):
                options_key = "options"
            else:
                continue
            options = _opencode_plugin_options(entry)
            if options is not None and "defaultModel" in options:
                paths.append((key, index, options_key, "defaultModel"))
    return paths


def _json_value_at(document: dict, keys: tuple[str | int, ...]) -> object:
    value: object = document
    for key in keys:
        if isinstance(value, dict):
            value = value.get(key)
        elif isinstance(value, list) and isinstance(key, int) and key < len(value):
            value = value[key]
        else:
            return None
    return value


def _refresh_opencode_plugin_model(
    path: Path, text: str, config: dict, default_model: str
) -> str:
    """Move the v2 plugin's ``defaultModel`` in opencode.json and cli.json.

    The config's own ``model`` is left as it is: a user's model there is
    theirs, and moving an earlier Router model into the option is the
    receipt-tracked change that configure and `ramp router refresh` make.
    """
    writes: list[tuple[Path, str]] = []
    cli_path = _opencode_cli_config_path()
    documents = [(path, text, config)]
    if cli_path.exists():
        documents.append((cli_path, *_read_json_text("opencode", cli_path)))
    for document_path, document_text, document in documents:
        paths = _opencode_default_model_paths(document)
        if all(_json_value_at(document, keys) == default_model for keys in paths):
            continue
        updated = _edit_json_values(
            document_text, [(keys, default_model) for keys in paths]
        )
        if updated is None:
            # Before any write, so the two files never disagree.
            raise _unedited(document_path)
        writes.append((document_path, updated))
    _write_model_files(writes, "opencode")
    return default_model


def _plugin_source(entry: object) -> str | None:
    if isinstance(entry, str):
        return entry
    if isinstance(entry, list) and entry and isinstance(entry[0], str):
        return entry[0]
    if isinstance(entry, dict):
        # OpenCode v2 registers plugins as {package, options}; Pi as {source}.
        for key in ("package", "source"):
            if isinstance(entry.get(key), str):
                return entry[key]
    return None


def _local_plugin_path(source: str | None) -> Path | None:
    if source is None:
        return None
    try:
        path = Path(source)
        if path.is_absolute():
            return path.resolve()
        url = urlsplit(source)
        if (
            url.scheme == "file"
            and url.netloc in {"", "localhost"}
            and not (url.query or url.fragment)
        ):
            path = Path(url2pathname(url.path))
            if path.is_absolute():
                return path.resolve()
    except (OSError, ValueError, RuntimeError):
        pass
    return None


def _read_plugin_state(state_path: Path) -> dict:
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            raise ValueError("expected an object")
        return state
    except (OSError, ValueError) as exc:
        raise click.ClickException(
            f"Could not read Ramp Router setup state from {state_path}: {exc}"
        ) from None


def _repair_moved_plugin(client: str, path: Path) -> None:
    """Relocate missing CLI-owned plugin sources, without full reconfiguration.

    New receipts record the installed directory. Legacy receipts can only be
    recovered conservatively: a missing path must have our exact bundled layout
    and must not be one of the registrations saved for restoration.
    """
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.is_file():
        return
    state = _read_plugin_state(state_path)
    package = _bundled_plugin_path(client)
    recorded = (
        _local_plugin_path(state.get("installed_plugin_path"))
        if isinstance(state.get("installed_plugin_path"), str)
        else None
    )
    previous = {
        _local_plugin_path(_plugin_source(entry))
        for key in (
            "plugin_entries",
            "plugins_entries",
            "tui_plugin_entries",
            "package_entries",
        )
        for entry in (state.get(key) if isinstance(state.get(key), list) else [])
    }
    documents = [path]
    if client == "opencode":
        documents.extend([_opencode_tui_config_path(), _opencode_cli_config_path()])
    writes = []
    for document in dict.fromkeys(documents):
        if not document.is_file():
            continue
        text, config = _read_json_text(client, document)
        edits = []
        for key in ("plugin", "plugins") if client == "opencode" else ("packages",):
            entries = config.get(key, [])
            if not isinstance(entries, list):
                continue
            for index, entry in enumerate(entries):
                source = _plugin_source(entry)
                old = _local_plugin_path(source)
                if old is None or old == package or old.exists():
                    continue
                if recorded is not None:
                    if old != recorded:
                        continue  # the user replaced the registration
                elif (
                    "installed_plugin_path" in state
                    or old.parts[-4:]
                    != ("ramp_cli", "router_integrations", "packages", package.name)
                    or old in previous
                ):
                    continue
                keys: tuple[str | int, ...] = (key, index)
                if isinstance(entry, list):
                    keys += (0,)
                elif isinstance(entry, dict):
                    keys += ("package" if entry.get("package") == source else "source",)
                replacement = (
                    package.as_uri() if source.startswith("file:") else str(package)
                )
                edits.append((keys, replacement))
        if edits:
            updated = _edit_json_values(text, edits)
            if updated is None:
                raise click.ClickException(
                    f"Could not repair Router plugin paths in {document} without reformatting it. Run 'ramp router refresh'."
                )
            writes.append((document, updated))
    if writes:
        state["installed_plugin_path"] = str(package)
        _write_model_files([*writes, (state_path, _dump_state(state))], client)


def _is_router_plugin_entry(client: str, entry: object, package_path: Path) -> bool:
    source = _plugin_source(entry)
    if source is None:
        return False
    package_name = (
        _OPENCODE_PLUGIN_PACKAGE if client == "opencode" else _PI_PLUGIN_PACKAGE
    )
    legacy_name = (
        "@llm-router/opencode-provider"
        if client == "opencode"
        else "@llm-router/pi-provider"
    )
    expected_sources = {str(package_path), package_path.as_uri()}
    if source in expected_sources or source in {package_name, f"npm:{package_name}"}:
        return True
    if source in {legacy_name, f"npm:{legacy_name}"}:
        return True
    package_dir = package_path.name
    # The bundled path moves on every CLI upgrade, so a stale entry is matched
    # by its directory name. Compared as a path rather than a string suffix,
    # because Pi records a native path and Windows separates with backslashes.
    if PurePath(source.rstrip("/\\")).name == package_dir:
        return True
    if client == "opencode":
        options = _opencode_plugin_options(entry)
        if options is not None and options.get("providerID") in {
            ROUTER_PROVIDER,
            "router",
        }:
            return True
    return False


def _bundled_plugin_path(client: str) -> Path:
    path = integration_package_path(client).resolve()
    if (
        not (path / "package.json").is_file()
        or not (path / "src" / "index.ts").is_file()
    ):
        raise click.ClickException(
            f"The bundled {CLIENT_NAMES[client]} Ramp Router plugin is missing. "
            "Reinstall ramp-cli and try again."
        )
    return path


def _dump_state(payload: dict) -> str:
    return json.dumps(payload, indent=2) + "\n"


def _opencode_layout(generation: int) -> tuple[str, Path, str]:
    """The plugin array key, terminal-client config, and its schema URL."""
    if generation >= 2:
        return "plugins", _opencode_cli_config_path(), "https://opencode.ai/v2/cli.json"
    return "plugin", _opencode_tui_config_path(), "https://opencode.ai/tui.json"


def _opencode_plugin_array(config: dict, key: str, path: Path) -> list:
    plugins = config.get(key, [])
    if not isinstance(plugins, list):
        raise click.ClickException(
            f"Could not update OpenCode config {path}: '{key}' must be an array."
        )
    return plugins


def _configure_opencode(
    path: Path,
    package_path: Path,
    state_path: Path,
    api_key: str,
    default_model: str,
    *,
    base_url: str | None,
    usage_base_url: str | None = None,
    usage_api_key: str | None = None,
    replace_model: bool = False,
    model_view: str = "all",
) -> tuple[str | None, list[tuple[Path, dict]]]:
    """Register the bundled plugin for whichever OpenCode generation is installed.

    Both generations load the server-side provider from opencode.json but only
    load the sidebar from their terminal-client config: v1 from tui.json (as a
    ``plugin`` tuple) and v2 from cli.json (as a ``plugins`` object, which is
    also the only way the sidebar receives its options, since a plugin v2
    auto-loads from the server list arrives without any). The same package
    and options therefore go into both files, in the shape the installed
    generation reads.
    """
    generation = _opencode_major_version()
    plugin_key, tui_path, tui_schema = _opencode_layout(generation)
    existing = _read_json_config("opencode", path)
    for key in ("plugin", "plugins"):
        _opencode_plugin_array(existing, key, path)
    for key in ("provider", "providers"):
        if not isinstance(existing.get(key, {}), dict):
            raise click.ClickException(
                f"Could not update OpenCode config {path}: '{key}' must be an object."
            )
    providers = existing.get("provider", {})
    providers_v2 = existing.get("providers", {})
    tui_existed = tui_path.exists()
    tui_config = _read_json_config("opencode", tui_path)
    tui_plugins = _opencode_plugin_array(tui_config, plugin_key, tui_path)

    def router_entries(entries: list) -> list:
        return [
            entry
            for entry in entries
            if _is_router_plugin_entry("opencode", entry, package_path)
        ]

    def foreign_entries(entries: list) -> list:
        return [
            entry
            for entry in entries
            if not _is_router_plugin_entry("opencode", entry, package_path)
        ]

    # v1 owns the config's ``model`` outright. v2 keeps the choice in the
    # plugin option and takes the top-level key only to move an earlier
    # Router model there, or to displace a user's own model on an explicit
    # model change, which would otherwise outrank the option for sessions
    # created without a model. The receipt records whether the key was
    # taken, so unconfigure restores only what this CLI removed.
    model_taken = generation < 2 or (
        "model" in existing
        and (_is_router_model_setting(existing.get("model")) or replace_model)
    )

    state = None
    if not state_path.exists():
        # A hand-written static entry for the same provider id is recorded
        # and removed, whichever key it lives under: v2 layers config
        # providers over plugin-registered ones, so leaving it would let a
        # stale static block shadow the discovered catalog.
        state = _dump_state(
            {
                "opencode_generation": generation,
                "provider_present": ROUTER_PROVIDER in providers,
                "provider": providers.get(ROUTER_PROVIDER),
                "providers_present": ROUTER_PROVIDER in providers_v2,
                "providers": providers_v2.get(ROUTER_PROVIDER),
                "model_present": "model" in existing,
                "model": existing.get("model"),
                "model_taken": model_taken,
                "plugin_present": "plugin" in existing,
                "plugin_entries": router_entries(existing.get("plugin", [])),
                "plugins_present": "plugins" in existing,
                "plugins_entries": router_entries(existing.get("plugins", [])),
                "tui_file_present": tui_existed,
                "tui_plugin_present": plugin_key in tui_config,
                "tui_plugin_entries": router_entries(tui_plugins),
            }
        )
    elif model_taken:
        # Taking the key now, after an earlier configure left it to the
        # user: the receipt comes to hold what is being removed (or its
        # absence, as when v1 takes over a v2 setup), so that is what
        # unconfigure brings back.
        recorded = _read_json_config("opencode", state_path)
        if not recorded.get("model_taken", True):
            state = _dump_state(
                {
                    **recorded,
                    "model_present": "model" in existing,
                    "model": existing.get("model"),
                    "model_taken": True,
                }
            )

    options = {
        "providerID": ROUTER_PROVIDER,
        "name": "Ramp Router",
        "baseURL": base_url or router_base_url(),
        # The dashboard origin serving /session-usage, which the data plane
        # behind baseURL does not. Written explicitly for the same reason
        # Claude Code gets ROUTER_BASE_URL: the plugin cannot know a
        # split-origin deployment's dashboard host from the data-plane URL
        # alone.
        "usageBaseURL": usage_base_url or _statusline_origin(base_url),
        "apiKey": api_key,
        **(
            {"usageApiKey": usage_api_key}
            if usage_api_key != api_key and usage_api_key
            else {}
        ),
        "rampCliVersion": __version__,
        "modelView": model_view,
        **(
            {"rampExecutable": str(executable)}
            if (executable := router_sync_module.ramp_executable()) is not None
            else {}
        ),
        # v2 starts new sessions on the model the plugin gives the agents
        # and the registry, so the choice travels with the plugin rather
        # than as the config's own ``model``, which would outrank the
        # organization default the plugin applies.
        **({"defaultModel": default_model} if generation >= 2 else {}),
    }
    plugin_entry: object = (
        {"package": package_path.as_uri(), "options": options}
        if generation >= 2
        else [package_path.as_uri(), options]
    )

    # Strip Router from both plugin keys so an upgrade between generations
    # never leaves the old shape behind alongside the new one.
    for key in ("plugin", "plugins"):
        if key in existing:
            existing[key] = foreign_entries(existing[key])
    existing.setdefault(plugin_key, []).append(plugin_entry)
    other_key = "plugins" if plugin_key == "plugin" else "plugin"
    if other_key in existing and not existing[other_key]:
        existing.pop(other_key)
    for key, mapping in (("provider", providers), ("providers", providers_v2)):
        mapping.pop(ROUTER_PROVIDER, None)
        if mapping:
            existing[key] = mapping
        else:
            existing.pop(key, None)
    if generation < 2:
        existing["model"] = f"{ROUTER_PROVIDER}/{default_model}"
    elif model_taken:
        existing.pop("model")

    if not tui_existed:
        tui_config["$schema"] = tui_schema
    tui_config[plugin_key] = foreign_entries(tui_plugins)
    tui_config[plugin_key].append(plugin_entry)
    return state, [(path, existing), (tui_path, tui_config)]


def _configure_plugin_client(
    client: str,
    path: Path,
    api_key: str,
    default_model: str,
    base_url: str | None = None,
    replace_model: bool = False,
    model_view: str | None = None,
) -> None:
    package_path = _bundled_plugin_path(client)
    state_path = path.parent / "ramp-router-state.json"
    model_view = model_view or _configured_plugin_model_view(path)
    state = None
    actual_base_url = base_url
    real_api_key = api_key
    base_url, api_key = router_repo.client_credentials(
        base_url or router_base_url(), api_key
    )

    if client == "opencode":
        state, writes = _configure_opencode(
            path,
            package_path,
            state_path,
            api_key,
            default_model,
            base_url=base_url,
            usage_base_url=_statusline_origin(actual_base_url),
            usage_api_key=real_api_key,
            replace_model=replace_model,
            model_view=model_view,
        )
    else:
        settings = _read_json_config(client, path)
        packages = settings.get("packages", [])
        if not isinstance(packages, list):
            raise click.ClickException(
                f"Could not update Pi config {path}: 'packages' must be an array."
            )
        models_path = path.parent / "models.json"
        models_config = _read_json_config(client, models_path)
        providers = models_config.get("providers", {})
        if not isinstance(providers, dict):
            raise click.ClickException(
                f"Could not update Pi config {models_path}: "
                "'providers' must be an object."
            )
        auth_path = path.parent / "auth.json"
        auth = _read_json_config(client, auth_path)
        previous_packages = [
            entry
            for entry in packages
            if _is_router_plugin_entry(client, entry, package_path)
        ]
        configured_auth = {"type": "api_key", "key": api_key}
        if state_path.exists():
            try:
                state_payload = json.loads(state_path.read_text(encoding="utf-8"))
                if not isinstance(state_payload, dict):
                    raise ValueError
            except (OSError, UnicodeError, json.JSONDecodeError, ValueError):
                raise click.ClickException(
                    f"Could not read Ramp Router setup state from {state_path}."
                ) from None
        else:
            state_payload = {
                "provider_present": ROUTER_PROVIDER in providers,
                "provider": providers.get(ROUTER_PROVIDER),
                "default_provider_present": "defaultProvider" in settings,
                "default_provider": settings.get("defaultProvider"),
                "default_model_present": "defaultModel" in settings,
                "default_model": settings.get("defaultModel"),
                "packages_present": "packages" in settings,
                "package_entries": previous_packages,
                "auth_present": ROUTER_PROVIDER in auth,
                "auth": auth.get(ROUTER_PROVIDER),
                # Receipts without this were written by a configure that
                # deleted the live overrides, so only the snapshot has them.
                PI_OVERRIDES_KEPT_LIVE_KEY: True,
            }
        # Preserve the original values across repeated configure calls, but
        # update the salted marker for the credential this invocation
        # installed. Unconfigure restores the original only while this marker
        # still matches, so a later Pi /login or manual rotation is never
        # overwritten. The installed secret itself is not duplicated into the
        # longer-lived setup-state file.
        state_payload["configured_auth_marker"] = _auth_marker(api_key)
        state = json.dumps(state_payload, indent=2) + "\n"

        settings["packages"] = [
            entry
            for entry in packages
            if not _is_router_plugin_entry(client, entry, package_path)
        ]
        settings["packages"].append(str(package_path))
        settings["defaultProvider"] = ROUTER_PROVIDER
        settings["defaultModel"] = default_model
        auth[ROUTER_PROVIDER] = configured_auth
        preserved = _pi_preserved_provider(providers.pop(ROUTER_PROVIDER, None))
        if preserved:
            providers[ROUTER_PROVIDER] = preserved
        # Keep the key even when it empties out. Pi's schema requires
        # "providers", so dropping it leaves {} on disk, which Pi rejects
        # wholesale: it discards the file and falls back to cached models
        # rather than reporting a missing provider.
        models_config["providers"] = providers
        # Pi hands an extension no configuration of its own, so the Router to
        # call is written beside the credential rather than left to the
        # environment, where it would have to be set again in every shell.
        writes = [
            (path, settings),
            (auth_path, auth),
            (
                path.parent / PI_PLUGIN_CONFIG_FILE,
                {
                    "baseUrl": base_url,
                    "usageBaseUrl": _statusline_origin(actual_base_url),
                    **(
                        {"usageApiKey": real_api_key, "localApiKey": api_key}
                        if real_api_key != api_key
                        else {}
                    ),
                    "rampCliVersion": __version__,
                    "modelView": model_view,
                },
            ),
        ]
        if models_path.exists():
            writes.append((models_path, models_config))

    # Record exactly which bundled path this configure owns. Future background
    # refreshes may relocate it if an upgrade removes that directory.
    installed_state = (
        json.loads(state) if state is not None else _read_plugin_state(state_path)
    )
    plugin_path_changed = installed_state.get("installed_plugin_path") != str(
        package_path
    )
    if (
        state is not None
        or plugin_path_changed
        or installed_state.get(PLUGIN_MODEL_VIEW_KEY) != model_view
    ):
        installed_state["installed_plugin_path"] = str(package_path)
        installed_state[PLUGIN_MODEL_VIEW_KEY] = model_view
        state = _dump_state(installed_state)
    try:
        # A path change and its receipt must roll back together. Otherwise keep
        # the existing partial-write behavior: Switchyard records a model push
        # that landed even if another setup file subsequently failed.
        serialized = [(state_path, state)] if state is not None else []
        serialized.extend(
            (output_path, json.dumps(payload, indent=2) + "\n")
            for output_path, payload in writes
        )
        if plugin_path_changed:
            _write_model_files(serialized, client)
        else:
            for output_path, content in serialized:
                output_path.parent.mkdir(parents=True, exist_ok=True)
                _write_private_file(output_path, content)
    except (OSError, click.ClickException) as exc:
        raise click.ClickException(
            f"Could not write {CLIENT_NAMES[client]} config {path}: {exc}"
        ) from None


def _unconfigure_opencode(
    path: Path,
    state: dict,
    state_path: Path,
    package_path: Path,
) -> list[tuple[Path, dict]]:
    """Undo the OpenCode registration this CLI wrote, whichever generation.

    Router entries are stripped from both plugin keys and from both terminal
    configs that exist, because the user may have moved between OpenCode
    generations since configure ran; the receipt says which file and key the
    original entries go back into.
    """

    def entries_from_state(key: str) -> list:
        previous = state.get(key, [])
        if not isinstance(previous, list):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        return previous

    def foreign_entries(entries: list) -> list:
        return [
            entry
            for entry in entries
            if not _is_router_plugin_entry("opencode", entry, package_path)
        ]

    def restore_array(config: dict, key: str, present_key: str, previous: list) -> None:
        recorded = present_key in state
        if key not in config and not previous and not recorded:
            return
        plugins = foreign_entries(
            _opencode_plugin_array(config, key, path) if key in config else []
        )
        plugins.extend(previous)
        if plugins or state.get(present_key) is True:
            config[key] = plugins
        elif recorded or key in config:
            # Either the receipt says the key was absent, or a receipt from
            # the other generation never recorded this key and it now holds
            # nothing but the Router entry just stripped.
            config.pop(key, None)

    existing = _read_json_config("opencode", path)
    restore_array(
        existing, "plugin", "plugin_present", entries_from_state("plugin_entries")
    )
    restore_array(
        existing, "plugins", "plugins_present", entries_from_state("plugins_entries")
    )

    for key, present_key, value_key in (
        ("provider", "provider_present", "provider"),
        ("providers", "providers_present", "providers"),
    ):
        mapping = existing.get(key, {})
        if not isinstance(mapping, dict):
            raise click.ClickException(
                f"Could not restore OpenCode config {path}: '{key}' must be an object."
            )
        if present_key not in state and key == "providers":
            # A v1-era receipt predates the v2 key; nothing was recorded for it.
            continue
        if ROUTER_PROVIDER in mapping:
            # Configure removed this entry, so one present now was written by
            # the user afterwards. Their current settings win over the
            # receipt's snapshot, exactly as a newer model selection does.
            continue
        _restore_json_value(
            mapping, ROUTER_PROVIDER, state.get(present_key), state.get(value_key)
        )
        if mapping:
            existing[key] = mapping
        else:
            existing.pop(key, None)
    # Only a model this CLI wrote (v1) or removed (v2) is undone; a receipt
    # from before the flag belongs to a configure that always took the key.
    # A different model present now was chosen by the user afterwards, and
    # an absent one that configure left in place was removed by them.
    if state.get("model_taken", True) and (
        "model" not in existing or _is_router_model_setting(existing.get("model"))
    ):
        _restore_json_value(
            existing,
            "model",
            state.get("model_present"),
            state.get("model"),
        )
    writes = [(path, existing)]

    # Undo the terminal-client registration too. The receipt names the file
    # configure wrote into; the other generation's file, if present, only
    # loses the Router entries this CLI recognizes. A receipt from before
    # configure wrote any terminal config has no record of it, so those
    # setups likewise only strip Router entries and leave the rest untouched.
    generation = state.get("opencode_generation", 1)
    recorded_key, recorded_path, _ = _opencode_layout(
        generation if isinstance(generation, int) else 1
    )
    for plugin_key, tui_path in (
        ("plugin", _opencode_tui_config_path()),
        ("plugins", _opencode_cli_config_path()),
    ):
        if not tui_path.exists():
            continue
        tui_config = _read_json_config("opencode", tui_path)
        tui_plugins = _opencode_plugin_array(tui_config, plugin_key, tui_path)
        recorded = tui_path == recorded_path and plugin_key == recorded_key
        previous = entries_from_state("tui_plugin_entries") if recorded else []
        if not recorded and not any(
            _is_router_plugin_entry("opencode", entry, package_path)
            for entry in tui_plugins
        ):
            continue
        tui_plugins = foreign_entries(tui_plugins)
        tui_plugins.extend(previous)
        if tui_plugins or (recorded and state.get("tui_plugin_present") is True):
            tui_config[plugin_key] = tui_plugins
        else:
            tui_config.pop(plugin_key, None)
        if (
            recorded
            and state.get("tui_file_present") is False
            and set(tui_config) <= {"$schema"}
        ):
            # Configure created this file and nothing else moved in, so
            # removing it restores exactly what the user had: no file.
            try:
                tui_path.unlink()
            except OSError as exc:
                raise click.ClickException(
                    f"Could not restore OpenCode config {tui_path}: {exc}"
                ) from None
        else:
            writes.append((tui_path, tui_config))
    return writes


def _unconfigure_json_client(client: str, path: Path) -> None:
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.exists():
        raise click.ClickException(
            f"Ramp Router is not configured in {CLIENT_NAMES[client]}."
        )
    try:
        state = json.loads(state_path.read_text(encoding="utf-8"))
        provider_present = state["provider_present"]
        if not isinstance(state, dict) or not isinstance(provider_present, bool):
            raise ValueError
    except (
        OSError,
        UnicodeError,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        ValueError,
    ):
        raise click.ClickException(
            f"Could not read Ramp Router setup state from {state_path}."
        ) from None

    package_path = integration_package_path(client).resolve()
    if client == "opencode":
        writes = _unconfigure_opencode(path, state, state_path, package_path)
    else:
        settings = _read_json_config(client, path)
        packages = settings.get("packages", [])
        if not isinstance(packages, list):
            raise click.ClickException(
                f"Could not restore Pi config {path}: 'packages' must be an array."
            )
        previous_packages = state.get("package_entries", [])
        if not isinstance(previous_packages, list):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        packages = [
            entry
            for entry in packages
            if not _is_router_plugin_entry(client, entry, package_path)
        ]
        packages.extend(previous_packages)
        if packages or state.get("packages_present") is True:
            settings["packages"] = packages
        else:
            settings.pop("packages", None)
        if settings.get("defaultProvider") == ROUTER_PROVIDER:
            _restore_json_value(
                settings,
                "defaultProvider",
                state.get("default_provider_present"),
                state.get("default_provider"),
            )
            _restore_json_value(
                settings,
                "defaultModel",
                state.get("default_model_present"),
                state.get("default_model"),
            )

        auth_path = path.parent / "auth.json"
        auth = _read_json_config(client, auth_path)
        if "configured_auth_marker" not in state:
            # Older setup state does not identify the credential installed by
            # Ramp. Restoring unconditionally could overwrite a later Pi
            # /login; leaving it silently would lose the only copy of the
            # original credential. Fail before writing anything so a repeated
            # configure can add a marker while preserving that original state.
            raise click.ClickException(
                "Could not safely restore legacy Pi credentials. Run "
                "'ramp router configure pi' once, then unconfigure again."
            )
        configured_auth_marker = state.get("configured_auth_marker")
        if not _valid_auth_marker(configured_auth_marker):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        if _auth_matches_marker(auth.get(ROUTER_PROVIDER), configured_auth_marker):
            _restore_json_value(
                auth,
                ROUTER_PROVIDER,
                state.get("auth_present"),
                state.get("auth"),
            )
        models_path = path.parent / "models.json"
        models_config = _read_json_config(client, models_path)
        providers = models_config.get("providers", {})
        if not isinstance(providers, dict):
            raise click.ClickException(
                f"Could not restore Pi config {models_path}: "
                "'providers' must be an object."
            )
        # Configure removes the legacy Router provider entry, keeping only the
        # user's modelOverrides. Restore it only if that state is still
        # intact; a provider added afterward belongs to the user or a newer Pi
        # flow and must survive unconfigure.
        current = providers.get(ROUTER_PROVIDER)
        snapshot = state.get("provider")
        if provider_present and isinstance(snapshot, dict):
            if current is None or (
                isinstance(current, dict)
                and set(current) <= set(PI_PRESERVED_PROVIDER_KEYS)
            ):
                restored = dict(snapshot)
                for key in PI_PRESERVED_PROVIDER_KEYS:
                    # Live overrides supersede the snapshot's, including an
                    # explicitly emptied value. Receipts from a configure that
                    # kept them live treat their absence as a deletion too.
                    if state.get(PI_OVERRIDES_KEPT_LIVE_KEY) is True or (
                        isinstance(current, dict) and key in current
                    ):
                        restored.pop(key, None)
                restored.update(_pi_preserved_provider(current))
                if restored:
                    providers[ROUTER_PROVIDER] = restored
                else:
                    providers.pop(ROUTER_PROVIDER, None)
        elif current is None:
            _restore_json_value(providers, ROUTER_PROVIDER, provider_present, snapshot)
        # Keep the key even when it empties out. Pi's schema requires
        # "providers", so dropping it leaves {} on disk, which Pi rejects
        # wholesale: it discards the file and falls back to cached models
        # rather than reporting a missing provider.
        models_config["providers"] = providers
        writes = [(path, settings), (auth_path, auth)]
        (path.parent / PI_PLUGIN_CONFIG_FILE).unlink(missing_ok=True)
        (path.parent / PI_PLUGIN_MODEL_CACHE_FILE).unlink(missing_ok=True)
        (path.parent / PI_PLUGIN_MODEL_CACHE_KEY_FILE).unlink(missing_ok=True)
        (path.parent / PI_PLUGIN_RUNTIME_MODELS_FILE).unlink(missing_ok=True)
        if models_path.exists() or provider_present:
            writes.append((models_path, models_config))

    try:
        for output_path, payload in writes:
            _write_private_file(output_path, json.dumps(payload, indent=2) + "\n")
        state_path.unlink()
    except OSError as exc:
        raise click.ClickException(
            f"Could not restore {CLIENT_NAMES[client]} config {path}: {exc}"
        ) from None


def _pi_preserved_provider(entry: object) -> dict:
    """The part of a Pi Router provider entry that configure keeps; may be empty."""
    if not isinstance(entry, dict):
        return {}
    return {
        key: entry[key]
        for key in PI_PRESERVED_PROVIDER_KEYS
        if isinstance(entry.get(key), dict) and entry[key]
    }


def _restore_json_value(data: dict, key: str, present: object, value: object) -> None:
    if present is True:
        data[key] = value
    else:
        data.pop(key, None)


def _auth_marker(api_key: str) -> dict[str, str]:
    salt = os.urandom(32)
    return {
        "salt": salt.hex(),
        "digest": hmac.new(salt, api_key.encode("utf-8"), hashlib.sha256).hexdigest(),
    }


def _valid_auth_marker(value: object) -> bool:
    return (
        isinstance(value, dict)
        and set(value) == {"salt", "digest"}
        and isinstance(value.get("salt"), str)
        and isinstance(value.get("digest"), str)
        and re.fullmatch(r"[0-9a-f]{64}", value["salt"]) is not None
        and re.fullmatch(r"[0-9a-f]{64}", value["digest"]) is not None
    )


def _auth_matches_marker(value: object, marker: object) -> bool:
    if (
        not _valid_auth_marker(marker)
        or not isinstance(value, dict)
        or set(value) != {"type", "key"}
        or value.get("type") != "api_key"
        or not isinstance(value.get("key"), str)
    ):
        return False
    salt = bytes.fromhex(marker["salt"])
    actual = hmac.new(
        salt,
        value["key"].encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(actual, marker["digest"])


def _read_json_config(client: str, path: Path) -> dict:
    try:
        if not path.exists():
            return {}
        data = json5.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("the top-level value must be an object")
        return data
    except (OSError, UnicodeError, ValueError) as exc:
        raise click.ClickException(
            f"Could not read {CLIENT_NAMES[client]} config {path}: {exc}"
        ) from None


def _router_telemetry_headers() -> dict[str, str]:
    """Headers naming this CLI on the requests it makes to Router itself."""
    return {
        claude_code.RAMP_CLI_VERSION_HEADER: __version__,
        "User-Agent": f"ramp-cli/{__version__}",
    }


class RouterKeyRejectedError(click.ClickException):
    """Router answered 401 or 403 for the key."""

    exit_code = EXIT_AUTH_REQUIRED


def _fetch_models(
    api_key: str,
    claude_code_view: bool = False,
    *,
    gateway_client: str | None = None,
    model_view: str | None = None,
    base_url: str | None = None,
    wait_for_key: bool = False,
) -> list[RouterModel]:
    if claude_code_view and gateway_client is not None:
        raise ValueError("Choose one Router client projection.")
    requested_client = "claude-code" if claude_code_view else gateway_client
    try:
        for retry in range(len(NEW_KEY_RETRY_DELAYS) + 1):
            response = httpx.get(
                f"{(base_url or router_base_url()).rstrip('/')}/models",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    **_router_telemetry_headers(),
                    # Ask for the projection whose ids the named client accepts.
                    **(
                        {GATEWAY_CLIENT_HEADER: requested_client}
                        if requested_client is not None
                        else {}
                    ),
                    **(
                        {claude_code.MODEL_VIEW_HEADER: model_view}
                        if model_view is not None
                        else {}
                    ),
                },
                timeout=10,
            )
            if (
                wait_for_key
                and response.status_code == 401
                and retry < len(NEW_KEY_RETRY_DELAYS)
            ):
                time.sleep(NEW_KEY_RETRY_DELAYS[retry])
                continue
            break
        response.raise_for_status()
        payload = response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise RouterKeyRejectedError(
                "That API key wasn't accepted by Ramp Router. "
                f"Create or copy a key at {_statusline_origin(base_url)} and try again."
            ) from None
        raise click.ClickException(
            "Ramp Router couldn't validate the key "
            f"(HTTP {exc.response.status_code}). Please try again."
        ) from None
    except (httpx.HTTPError, ValueError):
        raise click.ClickException(
            "We couldn't reach Ramp Router. Check your connection and try again."
        ) from None

    models = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        raise click.ClickException(
            "Ramp Router returned an unexpected response. Please try again."
        )
    discovered: dict[str, RouterModel] = {}
    for model in models:
        identifier = model.get("id", "").strip() if isinstance(model, dict) else ""
        if not identifier:
            # The plugins abort on a nameless entry rather than skipping it, so
            # skipping here would let configure claim success for a list they
            # will refuse.
            raise click.ClickException(
                "Ramp Router returned a model without an id. Please try again."
            )
        if identifier in discovered or not _serves_responses(model):
            continue
        discovered[identifier] = RouterModel(
            id=identifier,
            metadata=_with_router_alias(
                _model_metadata(model.get("router"), identifier),
                model.get("router_alias"),
            ),
            created=_created(model.get("created")),
            pricing=_pricing(model.get("router")),
        )
    if not discovered:
        raise click.ClickException("No models are available for this Ramp Router key.")
    return list(discovered.values())


def _with_router_alias(
    metadata: RouterModelMetadata, alias: object
) -> RouterModelMetadata:
    """Mark a caller alias row: its candidates' models, and any pinned effort."""
    if not isinstance(alias, dict):
        return metadata
    candidates = alias.get("candidates")
    if not isinstance(candidates, list):
        candidates = []
    names: list[str] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        model, provider, provider_model = (
            value if isinstance(value, str) else ""
            for value in (
                candidate.get("model"),
                candidate.get("provider"),
                candidate.get("provider_model"),
            )
        )
        if model:
            names.append(model)
        if provider and provider_model:
            names.append(f"{provider}:{provider_model}")
    names = list(dict.fromkeys(names))
    pinned = alias.get("reasoning_effort")
    return dataclass_replace(
        metadata,
        alias_candidates=tuple(names),
        pinned_effort=pinned if isinstance(pinned, str) else "",
    )


def _pricing(metadata: object) -> tuple[str | None, str | None, str | None]:
    pricing = metadata.get("pricing") if isinstance(metadata, dict) else None
    if not isinstance(pricing, dict):
        return (None, None, None)
    rates = [pricing.get(key) for key in ("input", "output", "cache_read_input")]
    return tuple(rate if isinstance(rate, str) else None for rate in rates)


def _created(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return int(value)


def _serves_responses(model: dict) -> bool:
    """Keep only models a coding agent can call for chat/Responses traffic.

    Router also lists non-LLM tools (TypeSafe answers only on /v1/systemone);
    a Router without the ``surfaces`` field predates the distinction, so its
    rows pass unless the owner identifies them.
    """
    if model.get("owned_by") == "typesafe":
        return False
    metadata = model.get("router")
    surfaces = metadata.get("surfaces") if isinstance(metadata, dict) else None
    return not isinstance(surfaces, list) or "responses" in surfaces


def _fetch_codex_catalog(api_key: str, *, base_url: str | None = None) -> dict:
    """Fetch Router's exact provider-specific catalog for Codex Desktop.

    Codex stores every provider in one shared cache. Saving the same catalog
    Router serves dynamically makes the active provider authoritative, so a
    first-party refresh cannot replace Router's model picker with OpenAI's.
    ``ramp router refresh`` rewrites this snapshot whenever Router changes.
    """
    url = f"{(base_url or router_base_url()).rstrip('/')}/models"
    try:
        response = httpx.get(
            url,
            headers={
                "Authorization": f"Bearer {api_key}",
                GATEWAY_CLIENT_HEADER: CODEX_CLIENT_NAME,
                **_router_telemetry_headers(),
            },
            timeout=10,
        )
        response.raise_for_status()
        catalog = response.json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403):
            raise RouterKeyRejectedError(
                "That API key wasn't accepted by Ramp Router. "
                f"Create or copy a key at {_statusline_origin(base_url)} and try again."
            ) from None
        raise click.ClickException(
            "Ramp Router couldn't load the Codex model catalog "
            f"(HTTP {exc.response.status_code}). Please try again."
        ) from None
    except (httpx.HTTPError, ValueError):
        raise click.ClickException(
            "We couldn't load the Codex model catalog from Ramp Router. "
            "Check your connection and try again."
        ) from None

    models = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(models, list) or not models:
        raise click.ClickException(
            "Ramp Router returned an unexpected Codex model catalog. Please try again."
        )
    if any(
        not isinstance(model, dict)
        or not isinstance(model.get("slug"), str)
        or not model["slug"].strip()
        for model in models
    ):
        raise click.ClickException(
            "Ramp Router returned an invalid Codex model catalog. Please try again."
        )
    return catalog


@contextmanager
def _antigravity_config_lock(path: Path):
    """Serialize Antigravity config reads and writes against ``config.json``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with claude_code.advisory_lock(path.parent / antigravity.LOCK_FILENAME):
        yield


def _configured_antigravity_model_view(path: Path) -> str:
    """Use compact recommendations unless the user explicitly chose all."""
    return (
        "all"
        if _saved_model_view(path, antigravity.MODEL_VIEW_KEY) == "all"
        else "compact"
    )


def _antigravity_note_lines(model_view: str, *, configured_count: int) -> list[str]:
    lines: list[str] = []
    if model_view == "all" and configured_count > antigravity.CUSTOM_PLACEHOLDER_LIMIT:
        lines.append(
            f"Antigravity lists up to {antigravity.CUSTOM_PLACEHOLDER_LIMIT} custom "
            "gateway models alongside built-in catalog matches; recommended models "
            "are ordered first so they stay visible. To test any other Router model, "
            "pin it with 'ramp router configure model antigravity --model <id>'."
        )
    if antigravity.is_running():
        lines.append(
            "Restart Antigravity so it reloads the updated Router gateway and model list."
        )
    return lines


def _antigravity_live_model(config: dict) -> str | None:
    models_cfg = config.get("models")
    if isinstance(models_cfg, dict):
        value = models_cfg.get("defaultModelId")
        if isinstance(value, str) and value:
            return value
    return None


def _resolve_antigravity_model_in_lock(
    path: Path,
    existing: dict,
    models: list[RouterModel],
    *,
    selected_model: str | None,
    fallback: str | None,
    explicit_model: bool = False,
    replace_model: str | bool | None | object = _UNCHECKED,
) -> tuple[str, str | None]:
    """Resolve Antigravity's default model and Router-pick ownership under the lock.

    Re-reads the live ``defaultModelId`` after network discovery so a model
    saved by a concurrent CLI or UI action while discovery was in flight is
    never overwritten.
    """
    live_model = _antigravity_live_model(existing)
    if explicit_model:
        candidate = selected_model
    elif replace_model is not _UNCHECKED:
        # A pushed model replaces only the selection it was planned against;
        # if the user saved another model in the meantime, keep theirs.
        candidate = (
            selected_model
            if live_model == replace_model
            else _follow_switchyard_rename(live_model, models)
        )
    else:
        candidate = _follow_switchyard_rename(live_model, models)
    return _harness_default_model(
        "antigravity",
        path,
        models,
        candidate,
        fallback=fallback,
        explicit=explicit_model,
    )


def _configure_antigravity(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None = None,
    selected_model: str | None = None,
    model_view: str | None = None,
    require_receipt: bool = False,
    expected_connection: tuple[str, str | None] | None = None,
    explicit_model: bool = False,
    replace_model: str | bool | None | object = _UNCHECKED,
) -> str:
    """Configure Antigravity's LLM gateway and model catalog for Ramp Router."""
    effective_base_url = (base_url or router_base_url()).rstrip("/")
    # Fetch compact recommendations and fallback before taking the config lock
    # so slow network calls never block concurrent configure/unconfigure.
    compact_models = _fetch_models(
        api_key,
        model_view="compact",
        base_url=effective_base_url,
    )
    router_fallback = _router_fallback_model("antigravity", api_key, effective_base_url)
    with _antigravity_config_lock(path):
        state_file = antigravity.state_path(path)
        if require_receipt and not antigravity.receipt_enrolls(state_file):
            raise _not_configured("antigravity")
        if (
            expected_connection is not None
            and (
                _stored_router_api_key("antigravity", path),
                _stored_router_base_url("antigravity", path),
            )
            != expected_connection
        ):
            raise click.ClickException(
                "The Antigravity connection changed during the update. "
                "Reload before saving."
            )
        existing = antigravity.read_config(path)
        previous_state = _read_state_file(state_file)
        effective_view = (
            model_view
            if model_view is not None
            else (
                "all"
                if previous_state.get(antigravity.MODEL_VIEW_KEY) == "all"
                else "compact"
            )
        )
        default_model, router_pick = _resolve_antigravity_model_in_lock(
            path,
            existing,
            models,
            selected_model=selected_model,
            fallback=router_fallback,
            explicit_model=explicit_model,
            replace_model=replace_model,
        )
        ordered = antigravity.select_models(
            models,
            compact_models=compact_models,
            model_view=effective_view,
            default_model=default_model,
        )
        previous_keys = previous_state.get("previous")
        if not isinstance(previous_keys, dict):
            existing_gateway = existing.get("gateway")
            # A repair configure over a lost or corrupt receipt must never
            # snapshot Router's own gateway/models as the pre-Router state to
            # restore on unconfigure.
            already_router = antigravity.is_router_gateway(
                existing_gateway, base_url=effective_base_url
            ) or (
                isinstance(existing_gateway, dict)
                and isinstance(existing_gateway.get("url"), str)
                and _same_router(existing_gateway["url"], effective_base_url)
            )
            previous_keys = {}
            for key in ("gateway", "models"):
                if not already_router and key in existing:
                    previous_keys[key] = {"present": True, "value": existing[key]}
                else:
                    previous_keys[key] = {"present": False}
        created = previous_state.get("created")
        if not isinstance(created, dict):
            created = {"config_file": not os.path.lexists(path)}

        written_gateway = antigravity.gateway_config(effective_base_url, api_key)
        written_models = {
            "list": antigravity.build_model_entries(ordered),
            "defaultModelId": default_model,
            "tiers": antigravity.build_tiers(ordered, default_model),
        }
        updated = dict(existing)
        updated["gateway"] = written_gateway
        updated["models"] = written_models
        receipt = {
            "base_url": effective_base_url,
            antigravity.MODEL_VIEW_KEY: effective_view,
            "previous": previous_keys,
            "written": {
                "gateway": written_gateway,
                "models": written_models,
            },
            "created": created,
            "usage_origin": _statusline_origin(effective_base_url),
        }
        try:
            previous_state_raw: str | None = (
                state_file.read_text(encoding="utf-8") if state_file.exists() else None
            )
        except (OSError, UnicodeError):
            previous_state_raw = None
        config_written = False
        try:
            _write_private_file(
                state_file, json.dumps({**receipt, "pending": True}, indent=2) + "\n"
            )
            _write_private_file(path, json.dumps(updated, indent=2) + "\n")
            config_written = True
            _write_private_file(state_file, json.dumps(receipt, indent=2) + "\n")
        except OSError as exc:
            if not config_written:
                _restore_private_file(state_file, previous_state_raw)
            raise click.ClickException(
                f"Could not write Antigravity Router config {path}: {exc}"
            ) from None
        router_picks.record("antigravity", path, router_pick)
    return default_model


def _refresh_antigravity_models(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None = None,
    selected_model: str | None = None,
    replace_model: str | bool | None | object = _UNCHECKED,
) -> str:
    """Rewrite Antigravity's model catalog and default model while keeping its gateway."""
    effective_base_url = (base_url or router_base_url()).rstrip("/")
    # Discovery before the lock, as in _configure_antigravity and
    # _refresh_claude_code_model.
    compact_models = _fetch_models(
        api_key,
        model_view="compact",
        base_url=effective_base_url,
    )
    router_fallback = _router_fallback_model("antigravity", api_key, effective_base_url)
    with _antigravity_config_lock(path):
        state_file = antigravity.state_path(path)
        if not antigravity.receipt_enrolls(state_file):
            raise _not_configured("antigravity")
        if (
            _stored_router_api_key("antigravity", path) != api_key
            or _refresh_router_base_url("antigravity", path).rstrip("/")
            != effective_base_url
        ):
            raise click.ClickException(
                "The Antigravity connection changed during the update. "
                "Reload before saving."
            )
        existing = antigravity.read_config(path)
        gateway = existing.get("gateway")
        if not (isinstance(gateway, dict) and gateway.get("enabled") is True):
            raise _not_configured("antigravity")
        previous_state = _read_state_file(state_file)
        effective_view = (
            "all"
            if previous_state.get(antigravity.MODEL_VIEW_KEY) == "all"
            else "compact"
        )
        default_model, router_pick = _resolve_antigravity_model_in_lock(
            path,
            existing,
            models,
            selected_model=selected_model,
            fallback=router_fallback,
            explicit_model=False,
            replace_model=replace_model,
        )
        ordered = antigravity.select_models(
            models,
            compact_models=compact_models,
            model_view=effective_view,
            default_model=default_model,
        )
        written_models = {
            "list": antigravity.build_model_entries(ordered),
            "defaultModelId": default_model,
            "tiers": antigravity.build_tiers(ordered, default_model),
        }
        updated = dict(existing)
        updated["models"] = written_models
        rendered = json.dumps(updated, indent=2) + "\n"
        writes: list[tuple[Path, str]] = []
        if _changed(path, rendered):
            writes.append((path, rendered))
        written = previous_state.get("written")
        if isinstance(written, dict):
            updated_state = {
                **previous_state,
                "written": {**written, "models": written_models},
            }
            rendered_state = json.dumps(updated_state, indent=2) + "\n"
            if _changed(state_file, rendered_state):
                writes.append((state_file, rendered_state))
        if writes:
            _write_model_files(writes, "antigravity")
        router_picks.record("antigravity", path, router_pick)
    return default_model


def _unconfigure_antigravity(path: Path) -> None:
    """Restore Antigravity's ``config.json`` to its pre-Router state."""
    state_file = antigravity.state_path(path)
    if not state_file.exists():
        raise click.ClickException("Ramp Router is not configured in Antigravity.")
    with _antigravity_config_lock(path):
        state = _read_state_file(state_file)
        previous = state.get("previous")
        if not isinstance(previous, dict):
            raise click.ClickException(
                f"The Antigravity Router receipt at {state_file} is unreadable. "
                "Run 'ramp router configure antigravity' to repair it, then "
                "unconfigure again."
            )
        created = state.get("created")
        if not isinstance(created, dict):
            created = {}
        written = state.get("written")
        if not isinstance(written, dict):
            written = {}
        try:
            _write_private_file(
                state_file,
                json.dumps({**state, "unconfigured": True}, indent=2) + "\n",
            )
        except OSError as exc:
            raise click.ClickException(
                f"Could not remove the Antigravity Router setup: {exc}"
            ) from None
        existing = antigravity.read_config(path)
        restored = dict(existing)
        recorded_base = (
            state.get("base_url") if isinstance(state.get("base_url"), str) else None
        )
        gateway_is_ours = "gateway" in existing and (
            existing["gateway"] == written["gateway"]
            if "gateway" in written
            else antigravity.is_router_gateway(
                existing["gateway"], base_url=recorded_base
            )
        )
        models_is_ours = "models" in existing and (
            ("models" in written and existing["models"] == written["models"])
            or ("models" not in written and gateway_is_ours)
        )
        # Only restore or remove blocks that still match Router's setup; if the
        # user replaced gateway or models with another provider's configuration,
        # preserve those edits and never delete the file.
        for key, still_ours in (
            ("gateway", gateway_is_ours),
            ("models", models_is_ours),
        ):
            if not still_ours:
                continue
            entry = previous.get(key)
            if isinstance(entry, dict) and entry.get("present") is True:
                restored[key] = entry.get("value")
            else:
                restored.pop(key, None)
        try:
            if not restored and created.get("config_file") is True:
                path.unlink(missing_ok=True)
            else:
                _write_private_file(path, json.dumps(restored, indent=2) + "\n")
            state_file.unlink(missing_ok=True)
        except OSError as exc:
            raise click.ClickException(
                f"Could not restore Antigravity config {path}: {exc}"
            ) from None


def _configured_codex_model_view(path: Path) -> str:
    """Use compact recommendations unless the user explicitly chose all."""
    return (
        "all" if _saved_model_view(path, CODEX_MODEL_VIEW_KEY) == "all" else "compact"
    )


def _configured_plugin_model_view(path: Path) -> str:
    """Show all models unless the user explicitly chose compact."""
    return (
        "compact"
        if _saved_model_view(path, PLUGIN_MODEL_VIEW_KEY) == "compact"
        else "all"
    )


def _saved_model_view(path: Path, key: str) -> str | None:
    state_path = path.parent / "ramp-router-state.json"
    if not state_path.exists():
        return None
    return _read_plugin_state(state_path).get(key)


def _compact_codex_catalog(
    catalog: dict, recommended: list[RouterModel], selected_model: str
) -> dict:
    """Apply Router's curated discovery view and order to Codex's own metadata.

    Claude's projection carries the canonical request name and display name
    alongside its Claude-shaped id. Codex promotes unambiguous display names
    to slugs, retaining canonical names as hidden rows. Match exact slugs, not
    display labels: two different provider routes can share a label.
    Keep other entries hidden so existing chats still resolve their metadata.
    """
    by_slug = {model["slug"]: model for model in catalog["models"]}
    ranks: dict[str, int] = {}
    for rank, model in enumerate(recommended):
        request_name = model.metadata.request_name
        canonical = by_slug.get(request_name)
        ranks.setdefault(request_name, rank)
        # When the canonical row is visible, Router did not promote its
        # display name. That name may instead be another model's slug.
        if canonical is None or canonical.get("visibility", "list") == "hide":
            ranks.setdefault(model.metadata.display_name, rank)
    visible = sorted(
        (
            model
            for model in catalog["models"]
            if model["slug"] in ranks and model.get("visibility", "list") == "list"
        ),
        key=lambda model: ranks[model["slug"]],
    )
    if not visible:
        raise click.ClickException(
            "Router's recommended models did not match its Codex catalog. "
            "The existing picker was preserved; try refreshing or use --codex-models all."
        )
    visible_slugs = {model["slug"] for model in visible}
    # Keep a current selection that is outside the recommendations reachable
    # in the picker, without unhiding canonical duplicates of readable rows.
    selected = next(
        (model for model in catalog["models"] if model["slug"] == selected_model), None
    )
    if (
        selected
        and selected.get("visibility", "list") == "list"
        and selected_model not in visible_slugs
    ):
        visible.append(selected)
        visible_slugs.add(selected_model)
    hidden = [
        {**model, "visibility": "hide"}
        for model in catalog["models"]
        if model["slug"] not in visible_slugs
    ]
    # Visible rows precede hidden rows before Desktop's catalog-size bound.
    # Codex sorts its picker by priority, so renumber to keep this order.
    models = [*visible, *hidden]
    return {
        **catalog,
        "models": [{**model, "priority": index} for index, model in enumerate(models)],
    }


def _render_codex_catalog(
    catalog: dict,
    selected_model: str,
    router_models: list[RouterModel],
    *,
    native_windows: dict[str, int] | None = None,
) -> str:
    """Render every catalog row, keeping Codex's selection in Desktop's page.

    Hidden rows past Desktop's limit still matter: Codex core resolves saved
    chats' models, including their context windows, against the whole file.
    """
    models = catalog["models"]
    limited = list(models)
    selected = next(
        (model for model in models if model["slug"] == selected_model), None
    )
    if selected is None:
        raise click.ClickException(
            f"Ramp Router's Codex catalog does not include the selected model "
            f"{selected_model!r}. Update the Ramp CLI and try again."
        )
    if selected not in models[:CODEX_CATALOG_MODEL_LIMIT]:
        # Codex sorts by priority, so a lower one lifts it into Desktop's page.
        limited[limited.index(selected)] = {**selected, "priority": -1}

    # Codex's projection omits pricing. Reuse discovery rather than fetching
    # it again, matching canonical names before unambiguous promoted slugs.
    by_name = {
        name: model
        for model in router_models
        for name in (model.id, model.metadata.request_name)
        if name
    }
    by_display: dict[str, list[RouterModel]] = {}
    for model in router_models:
        by_display.setdefault(model.metadata.display_name, []).append(model)
    for name, matches in by_display.items():
        if name and len(matches) == 1:
            by_name.setdefault(name, matches[0])
    capped = []
    for row in limited:
        model = by_name.get(row["slug"])
        threshold = model.metadata.long_context_token_threshold if model else None
        overrides = {}
        if model is not None:
            identity = (
                model.metadata.provider_model or model.metadata.request_name or model.id
            )
            is_gpt = _GPT_MODEL_ID.search(identity) is not None
            native_max = None
            if is_gpt:
                native_max = next(
                    (
                        native_windows[name]
                        for name in (
                            model.metadata.provider_model,
                            model.metadata.request_name,
                            model.id,
                        )
                        if native_windows and name in native_windows
                    ),
                    None,
                )
                if native_max is None and threshold is None:
                    capped.append(row)
                    continue
            reported = row.get("max_context_window")
            if (
                not isinstance(reported, int)
                or isinstance(reported, bool)
                or reported <= 0
            ):
                reported = model.metadata.context_window
            if is_gpt:
                # GPT fallbacks reserve output plus 50k headroom tokens while
                # retaining the whole standard-price window.
                maximum = (
                    native_max
                    if native_max is not None
                    else max(
                        threshold, reported - model.metadata.max_output_tokens - 50_000
                    )
                )
                maximum = min(maximum, reported, model.metadata.context_window)
                overrides["max_context_window"] = maximum
                threshold = (
                    min(threshold, maximum) if threshold is not None else maximum
                )
            else:
                # Other families retain their full override ceiling and reserve
                # 20% by default instead of using GPT's pricing/output budgets.
                maximum = min(reported, model.metadata.context_window)
                overrides["max_context_window"] = maximum
                threshold = max(1, maximum * 4 // 5)
        if threshold is not None:
            # Cap defaults without removing explicit extended-context overrides.
            # GPT pricing thresholds are inclusive; other families reserve 20%.
            window = row.get("context_window")
            if isinstance(window, int) and window > threshold:
                overrides["context_window"] = threshold
        capped.append({**row, **overrides} if overrides else row)
    return json.dumps({**catalog, "models": capped}, indent=2) + "\n"


def _codex_provider_is_out_of_date(existing: dict) -> bool:
    """Report an existing Router block missing a current header.

    Router answers with Codex's own catalog shape only for a client that asks
    by name. A block written before that will keep receiving the OpenAI model
    list, which Codex ignores entirely, so its picker simply comes up empty
    with nothing said. Rewriting the block fixes it, and saying so is what
    tells someone why they had to. A version header from an earlier install
    is the same kind of staleness: Codex reads the block, not this CLI, so
    only a rewrite brings the reported version up to date.
    """
    providers = existing.get("model_providers")
    if not isinstance(providers, dict):
        return False
    router = providers.get(ROUTER_PROVIDER)
    if not isinstance(router, dict):
        return False
    headers = router.get("http_headers")
    if not isinstance(headers, dict):
        return True
    return (
        headers.get(GATEWAY_CLIENT_HEADER) != CODEX_CLIENT_NAME
        or headers.get(claude_code.RAMP_CLI_VERSION_HEADER) != __version__
    )


def _preferred_codex_model(
    models: list[RouterModel],
    router_catalog: dict,
    selected_model: str | None,
    *,
    builtin_default: str | None = None,
    router_fallback: str | None = None,
) -> tuple[str, str | None]:
    """The model to save for Codex, and Router's own pick when nobody chose it.

    A selection Codex itself made is kept: Codex writes the slug from its
    picker back to config.toml, and Router's Codex projection names most
    models by display name ("Claude Fable 5.1") rather than by request id
    ("claude-fable-5-1"). Checking that slug against the generic id list
    alone reset such selections on every refresh.

    With no selection, Codex's own default for the installed version
    (``builtin_default``, see codex_default) while Router's catalog lists it,
    so the setup follows Codex releases; then Router's fallback; then the
    built-in ``CODEX_DEFAULT_MODEL``; then the shared choice. Any of those is
    Router's pick, which a later refresh may move.
    """
    if selected_model in {model["slug"] for model in router_catalog["models"]}:
        return selected_model, None
    if selected_model in {model.id for model in models}:
        return selected_model, None
    for candidate in (builtin_default, router_fallback, CODEX_DEFAULT_MODEL):
        slug = _codex_catalog_slug(candidate, models, router_catalog)
        if slug is not None:
            return slug, slug
    model = _preferred_model(models, fallback=router_fallback)
    return model, model


def _codex_catalog_slug(
    model: str | None, models: list[RouterModel], router_catalog: dict
) -> str | None:
    """The slug of Router's Codex catalog that serves ``model``, if any."""
    if not model:
        return None
    if model in {entry["slug"] for entry in router_catalog["models"]}:
        return model
    for entry in models:
        if model in (
            entry.id,
            entry.metadata.request_name,
            entry.metadata.provider_model,
        ):
            slug = _codex_admin_default_model(entry.id, models, router_catalog)
            if slug is not None:
                return slug
    return None


def _configure_codex(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    *,
    base_url: str | None = None,
    selected_model: str | None = None,
    model_view: str | None = None,
    strict_model: bool = False,
    explicit_model: bool = False,
    replace_model: str | None | object = _UNCHECKED,
) -> tuple[str, bool]:
    """Point the Codex CLI and Desktop app at Ramp Router."""
    # Finish remote discovery before taking the lock and the local config
    # snapshot used by the read-modify-write below. Otherwise a slow request
    # would stall every other config.toml writer, and a user or Codex edit
    # made while this request is in flight can be replaced by the stale
    # pre-request copy.
    router_catalog = _fetch_codex_catalog(api_key, base_url=base_url)
    if strict_model and selected_model not in {
        *(model.id for model in models),
        *(model["slug"] for model in router_catalog["models"]),
    }:
        raise click.BadParameter(
            "This model is no longer available. Reload before saving.",
            param_hint="--model",
        )
    effective_view = model_view or _configured_codex_model_view(path)
    compact_models = (
        _fetch_models(api_key, model_view="compact", base_url=base_url)
        if effective_view == "compact"
        else None
    )
    # None means nothing to (re)register; existing registrations stay as-is.
    cost_hook_command = (
        None if strict_model else _install_codex_cost_hook(path, base_url)
    )
    # None (no ramp entrypoint the hook can run) registers nothing.
    sync_hook_command = None if strict_model else session_sync_hook_command("codex")
    # Router's answer for this connection, asked at the same origin the
    # setup's session-usage calls go to (and that the receipt records).
    # Another network read, so it too stays outside the lock; the mapping
    # onto Codex's catalog happens inside, against the catalog just fetched.
    admin_default = admin_defaults.admin_default_model(
        CODEX_CLIENT_NAME, api_key, _statusline_origin(base_url)
    )
    codex_executable = shutil.which("codex") or _codex_app_bundled_cli()
    native_windows = _codex_bundled_context_windows(codex_executable)
    # Starts the installed Codex once per version (cached after).
    builtin_default = codex_default.builtin_default_model(codex_executable)
    router_fallback = _router_fallback_model(CODEX_CLIENT_NAME, api_key, base_url)
    with codex_config_lock(path):
        if strict_model and (
            _stored_router_api_key("codex", path) != api_key
            or _stored_router_base_url("codex", path) != base_url
        ):
            raise click.ClickException(
                "The Codex connection changed during model discovery. Reload before saving."
            )
        configured = _configure_codex_in_lock(
            path,
            api_key,
            models,
            router_catalog,
            base_url=base_url,
            selected_model=selected_model,
            cost_hook_command=cost_hook_command,
            sync_hook_command=sync_hook_command,
            explicit_model=strict_model or explicit_model,
            replace_model=replace_model,
            admin_default=admin_default,
            model_view=model_view,
            compact_models=compact_models,
            native_windows=native_windows,
            builtin_default=builtin_default,
            router_fallback=router_fallback,
        )
        if not strict_model:
            # A model-only change leaves Router's hooks as they were, so
            # their trust stays as it was too. Reconciling here would see
            # no cost or SessionStart hook and drop their trust as stale.
            _trust_codex_router_hooks(
                path, codex_executable, cost_hook_command, sync_hook_command
            )
        return configured


def _configure_codex_in_lock(
    path: Path,
    api_key: str,
    models: list[RouterModel],
    router_catalog: dict,
    *,
    base_url: str | None,
    selected_model: str | None,
    cost_hook_command: str | None,
    sync_hook_command: str | None,
    explicit_model: bool = False,
    replace_model: str | None | object = _UNCHECKED,
    admin_default: str | None = None,
    model_view: str | None = None,
    compact_models: list[RouterModel] | None = None,
    native_windows: dict[str, int] | None = None,
    builtin_default: str | None = None,
    router_fallback: str | None = None,
) -> tuple[str, bool]:
    # Rechecked under the lock: a disable may have landed during the download.
    if not router_settings.harness_widget_enabled():
        cost_hook_command = None
    existing, existing_data = _read_codex_config(path)
    if selected_model is None:
        # A picker preference is not a request to reset the current model.
        # Read under the lock so a selection made during discovery wins.
        selected_model = existing_data.get("model")
    if replace_model is not _UNCHECKED:
        # A pushed default, or the fallback from one, replaces the selection
        # refresh planned against. One the user changed meanwhile (say,
        # 'configure model codex' while a detached session-start refresh ran
        # discovery) is theirs to keep.
        if existing_data.get("model") != replace_model:
            selected_model = existing_data.get("model")
        explicit_model = True
    if selected_model is not None and not explicit_model:
        # Refresh captures a selection before discovery starts. Read it again
        # from the post-discovery snapshot so a model change made while the
        # request was in flight is preserved. A model the user just chose is
        # the change itself, so it is kept as given.
        selected_model = existing_data.get("model")
    if (
        not explicit_model
        and selected_model is not None
        and selected_model
        == router_picks.router_pick(CODEX_CLIENT_NAME, path, selected_model)
    ):
        # Router's own earlier pick, not a choice to keep: reconsider it.
        selected_model = None
    default_model, router_pick = _preferred_codex_model(
        models,
        router_catalog,
        selected_model,
        builtin_default=builtin_default,
        router_fallback=router_fallback,
    )
    state_path = path.parent / "ramp-router-state.json"
    # An admin default is what every new session starts on: it wins over the
    # preferred model and over whatever a session's own pick left in
    # config.toml. Codex pins the model per thread in its own index and a
    # running CLI session holds its model in memory, so rewriting the config
    # default only reaches sessions started afterwards. Between refreshes the
    # SessionStart and Stop hooks keep it in place from the receipt's cached
    # copy (see _apply_codex_admin_default). A model the user names
    # explicitly is written as asked; the next hook run puts the default back
    # for the sessions after it.
    admin_default = _codex_admin_default_model(admin_default, models, router_catalog)
    if admin_default is not None and not explicit_model:
        default_model, router_pick = admin_default, None
    # Resolve the saved preference under the same lock as the write. An
    # explicit choice wins; refresh and model changes preserve newer choices.
    effective_view = model_view or _configured_codex_model_view(path)
    picker_catalog = router_catalog
    if effective_view == "compact":
        if compact_models is None:
            raise click.ClickException(
                "The Codex model view changed during discovery. Run the command again."
            )
        picker_catalog = _compact_codex_catalog(
            router_catalog, compact_models, default_model
        )
    router_catalog_body = _render_codex_catalog(
        picker_catalog, default_model, models, native_windows=native_windows
    )
    chunks = _config_chunks(existing)
    repaired = _codex_provider_is_out_of_date(existing_data)

    # Read before the receipt is assembled, because the escape profile is
    # recorded there along with what it was written to hold, and both depend
    # on the model this run settles on.
    instructions_path = path.parent / "ramp-router-instructions.md"
    harness_prompt = _codex_harness_prompt(default_model, router_models=models)
    if (
        harness_prompt is None
        and existing_data.get("model_provider") == ROUTER_PROVIDER
        and instructions_path.exists()
    ):
        try:
            harness_prompt = instructions_path.read_text(encoding="utf-8") or None
        except (OSError, UnicodeError):
            harness_prompt = None
    previous_state = None
    # The receipt as it will be written, or None when this run changes nothing
    # in it.
    state_document: dict | None = None
    if not state_path.exists():
        previous_provider = [
            "".join(chunk)
            for chunk in chunks
            if chunk and _OWNED_CODEX_TABLE.match(chunk[0])
        ]
        sessions = _prepare_codex_sessions(path.parent)
        saved_sessions = sessions
        root_values = {
            key: existing_data[key] for key in _OWNED_ROOT_KEYS if key in existing_data
        }
        receipt = {
            "root": root_values,
            "provider": previous_provider,
            "sessions": sessions,
            CODEX_PREEXISTING_ROUTER_SESSIONS_STATE_KEY: (
                _preexisting_codex_router_session_ids(path.parent)
            ),
        }
        state_document = receipt
    else:
        try:
            previous_state = state_path.read_text(encoding="utf-8")
            existing_state = json.loads(previous_state)
        except (OSError, UnicodeError, ValueError) as exc:
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}: {exc}"
            ) from None
        if not isinstance(existing_state, dict):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        existing_sessions = existing_state.get("sessions", [])
        if not isinstance(existing_sessions, list):
            raise click.ClickException(
                f"Could not read Ramp Router setup state from {state_path}."
            )
        sessions = _prepare_codex_sessions(path.parent)
        saved_sessions = existing_sessions
        receipt = existing_state
        recorded_root = existing_state.get("root")
        root_values = recorded_root if isinstance(recorded_root, dict) else {}
        if sessions or "sessions" not in existing_state:
            existing_state["sessions"] = _merge_codex_receipt_sessions(
                existing_sessions, sessions
            )
            saved_sessions = existing_state["sessions"]
            state_document = existing_state

    # Codex 0.147+ still shares one cache across every provider. This snapshot
    # prevents OpenAI's catalog refresh from replacing Router's Desktop picker;
    # configure and refresh both rewrite it from Router's live response.
    router_catalog_path = path.parent / CODEX_ROUTER_CATALOG
    if receipt.get(CODEX_MODEL_VIEW_KEY) != effective_view:
        receipt[CODEX_MODEL_VIEW_KEY] = effective_view
        state_document = receipt
    catalog_digest = _content_digest(router_catalog_body)
    if receipt.get(CODEX_ROUTER_CATALOG_MANAGED_KEY) is not True:
        receipt[CODEX_ROUTER_CATALOG_MANAGED_KEY] = True
        state_document = receipt
    if receipt.get(CODEX_ROUTER_CATALOG_DIGEST_KEY) != catalog_digest:
        receipt[CODEX_ROUTER_CATALOG_DIGEST_KEY] = catalog_digest
        state_document = receipt
    usage_origin = _statusline_origin(base_url)
    if receipt.get(CODEX_USAGE_ORIGIN_KEY) != usage_origin:
        receipt[CODEX_USAGE_ORIGIN_KEY] = usage_origin
        state_document = receipt
    # Cache the enforced default for the hooks, which run without the
    # network. A cleared admin default drops the record so the hooks stand
    # down. The receipt is written before config.toml and restored on
    # failure (below), and a stale cache is self-correcting: the next hook
    # run or refresh applies whatever is current.
    if admin_default is not None:
        if receipt.get(CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY) != admin_default:
            receipt[CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY] = admin_default
            state_document = receipt
    elif CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY in receipt:
        del receipt[CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY]
        state_document = receipt
    # Lets unconfigure know the script and its Stop group are ours to remove.
    if (
        cost_hook_command is not None
        and receipt.get(CODEX_COST_HOOK_MANAGED_KEY) is not True
    ):
        receipt[CODEX_COST_HOOK_MANAGED_KEY] = True
        state_document = receipt
    # Read before registration advances it; identifies the one group a
    # previous run wrote and may now replace.
    recorded_sync_hook = receipt.get(CODEX_SYNC_HOOK_STATE_KEY)
    key_path = path.parent / "ramp-router-key"

    # Router sets model_instructions_file only when it could read Codex's own
    # prompt, so exactly when the key needs answering in the profile, the
    # prompt for the profile's own model can be read the same way.
    original_instructions = None
    original_prompt = None
    instructions_claim = None
    if harness_prompt and not root_values.get("model_instructions_file"):
        original_prompt = _codex_harness_prompt(
            root_values.get("model") or default_model
        )
        if original_prompt:
            instructions_path_candidate = path.parent / CODEX_ORIGINAL_INSTRUCTIONS
            instructions_claim = _claim_escape_artifact(
                instructions_path_candidate,
                receipt,
                CODEX_ORIGINAL_INSTRUCTIONS_STATE_KEY,
                CODEX_ORIGINAL_INSTRUCTIONS_DIGEST_KEY,
            )
            if instructions_claim is not None:
                original_instructions = instructions_path_candidate

    original_catalog = None
    catalog_body = _codex_original_catalog(root_values)
    catalog_claim = None
    if catalog_body is not None:
        catalog_path = path.parent / CODEX_ORIGINAL_CATALOG
        catalog_claim = _claim_escape_artifact(
            catalog_path,
            receipt,
            CODEX_ORIGINAL_CATALOG_STATE_KEY,
            CODEX_ORIGINAL_CATALOG_DIGEST_KEY,
        )
        if catalog_claim is not None:
            original_catalog = catalog_path

    root_catalog = root_values.get("model_catalog_json")
    profile_path = _codex_original_profile_path(path.parent)
    profile_body = _render_codex_original_profile(
        root_values,
        original_instructions,
        original_catalog,
    )
    needs_generated_catalog = not _codex_catalog_is_usable(root_catalog)
    needs_generated_instructions = bool(
        harness_prompt and not root_values.get("model_instructions_file")
    )
    if (needs_generated_catalog and original_catalog is None) or (
        needs_generated_instructions and original_instructions is None
    ):
        # Without both provider-specific artifacts the profile would inherit
        # Router's shared model cache or harness prompt. Do not create or
        # advertise an escape command that does not actually escape Router.
        profile_claim = None
    else:
        profile_claim = _claim_escape_artifact(
            profile_path,
            receipt,
            CODEX_ORIGINAL_PROFILE_STATE_KEY,
            CODEX_ORIGINAL_PROFILE_DIGEST_KEY,
        )
    original_profile = profile_path if profile_claim is not None else None
    if original_profile is not None:
        if _record_escape_artifact(
            receipt,
            original_profile,
            profile_body,
            CODEX_ORIGINAL_PROFILE_STATE_KEY,
            CODEX_ORIGINAL_PROFILE_DIGEST_KEY,
        ):
            state_document = receipt
        if original_catalog is not None and _record_escape_artifact(
            receipt,
            original_catalog,
            catalog_body,
            CODEX_ORIGINAL_CATALOG_STATE_KEY,
            CODEX_ORIGINAL_CATALOG_DIGEST_KEY,
        ):
            state_document = receipt
        if original_instructions is not None and _record_escape_artifact(
            receipt,
            original_instructions,
            original_prompt,
            CODEX_ORIGINAL_INSTRUCTIONS_STATE_KEY,
            CODEX_ORIGINAL_INSTRUCTIONS_DIGEST_KEY,
        ):
            state_document = receipt
    chunks[0] = [
        _render_root_config(
            chunks[0],
            # A None is not written, and every owned root key is stripped
            # before these go back, so None is also how an existing one is
            # dropped.
            {
                "model": default_model,
                "model_provider": "ramp-router",
                "model_catalog_json": str(router_catalog_path.resolve()),
                # Restores the harness prompt Router cannot supply. Absent when
                # Codex is not installed to read it from.
                "model_instructions_file": str(instructions_path.resolve())
                if harness_prompt
                else None,
            },
        )
    ]

    # The Stop group is registered under the same conditions as the
    # SessionStart group: it is the other half of keeping the admin default
    # in place between sessions.
    stop_sync_hook_command = (
        session_sync_hook_command(CODEX_CLIENT_NAME, SYNC_HOOK_STOP_EVENT)
        if sync_hook_command is not None
        else None
    )
    if sync_hook_command is not None:
        chunks = _drop_recorded_sync_hook_chunk(chunks, recorded_sync_hook)
    if stop_sync_hook_command is not None:
        chunks = _drop_recorded_sync_hook_chunk(
            chunks,
            receipt.get(CODEX_STOP_SYNC_HOOK_STATE_KEY),
            _CODEX_STOP_HOOK_TABLE,
        )
    preserved = "".join(
        "".join(chunk)
        for chunk in chunks
        if not chunk
        or not (
            _OWNED_CODEX_TABLE.match(chunk[0])
            # Dropped only when a fresh registration is about to replace it,
            # which is also what repairs a stale ramp path. For the sync group
            # only the receipt-recorded rendering is dropped.
            or (cost_hook_command is not None and _is_owned_cost_hook_chunk(chunk))
        )
    ).rstrip()
    provider = _codex_provider(
        key_path, base_url, repository_attribution=True, api_key=api_key
    )
    updated = f"{preserved}\n\n{provider}" if preserved else provider
    if cost_hook_command is not None:
        updated = _register_codex_cost_hook(path, updated, cost_hook_command)
    elif not router_settings.harness_widget_enabled():
        updated = _without_managed_cost_hook(updated, receipt)
    if sync_hook_command is not None:
        updated, receipt_changed = _register_codex_sync_hook(
            path, updated, sync_hook_command, receipt
        )
        if receipt_changed:
            state_document = receipt
    if stop_sync_hook_command is not None:
        updated, receipt_changed = _register_codex_sync_hook(
            path,
            updated,
            stop_sync_hook_command,
            receipt,
            state_key=CODEX_STOP_SYNC_HOOK_STATE_KEY,
            event_table="Stop",
            event=SYNC_HOOK_STOP_EVENT,
            render=_render_codex_stop_sync_hook_group,
        )
        if receipt_changed:
            state_document = receipt
    # Serialized after the sync registration, the receipt's last write.
    state = (
        json.dumps(state_document, indent=2) + "\n"
        if state_document is not None
        else None
    )

    # Kept so a failure can put the file back. Without it the undo below
    # deletes the key this config points at and leaves Codex configured for a
    # provider it can no longer authenticate to.
    # Read alongside the config so a failure can put back exactly what was
    # here. On a repeat configure these already exist and the restored config
    # still points at them, so deleting them would leave a setup that worked a
    # moment ago unable to authenticate.
    previous_files = []
    for snapshot_path in (path, key_path, instructions_path, router_catalog_path):
        try:
            previous_files.append(
                snapshot_path.read_text(encoding="utf-8")
                if snapshot_path.exists()
                else None
            )
        except (OSError, UnicodeError) as exc:
            raise click.ClickException(
                f"Could not read Codex setup snapshot {snapshot_path}: {exc}"
            ) from None
    previous_config, previous_key, previous_instructions, previous_router_catalog = (
        previous_files
    )

    previous_profile_body = None
    created_profile = False
    previous_catalog_body = None
    created_catalog = False
    previous_original_instructions_body = None
    created_instructions = False
    try:
        tomllib.loads(updated)
        path.parent.mkdir(parents=True, exist_ok=True)
        if state is not None:
            _write_private_file(state_path, state)
        _write_private_file(router_catalog_path, router_catalog_body)
        # Written before the session rewrite because this is the write that
        # fails on a full or read-only disk. Succeeding here means a partial
        # failure afterwards still leaves a usable configuration.
        _write_private_file(path, updated)
        if original_profile is not None:
            if original_catalog is not None:
                if catalog_claim == "create":
                    _write_new_private_file(original_catalog, catalog_body)
                    created_catalog = True
                elif catalog_claim == "replace":
                    previous_catalog_body = original_catalog.read_text(encoding="utf-8")
                    _write_private_file(original_catalog, catalog_body)
            # Keep each receipt-provenanced dependency current before writing
            # the profile that points at it.
            if original_instructions is not None:
                if instructions_claim == "create":
                    _write_new_private_file(original_instructions, original_prompt)
                    created_instructions = True
                elif instructions_claim == "replace":
                    previous_original_instructions_body = (
                        original_instructions.read_text(encoding="utf-8")
                    )
                    _write_private_file(original_instructions, original_prompt)
            if profile_claim == "create":
                # Exclusive: a file that appeared under this name since the
                # check above is the user's, and failing here leaves it alone
                # rather than replacing it and deleting it at unconfigure.
                _write_new_private_file(original_profile, profile_body)
                created_profile = True
            elif profile_claim == "replace":
                previous_profile_body = original_profile.read_text(encoding="utf-8")
                _write_private_file(original_profile, profile_body)
        _write_private_file(key_path, api_key)
        if harness_prompt:
            _write_private_file(instructions_path, harness_prompt)
        else:
            instructions_path.unlink(missing_ok=True)
        _sync_codex_sessions(path.parent, saved_sessions)
        _update_codex_session_index(path.parent, saved_sessions, restore=False)
    except (
        OSError,
        UnicodeError,
        tomllib.TOMLDecodeError,
        click.ClickException,
    ) as exc:
        # Only sessions discovered by this invocation can have changed here.
        # Restoring the cumulative receipt would retag sessions that belonged
        # to the previously working Router setup.
        try:
            _restore_codex_sessions(path.parent, sessions)
        except (OSError, click.ClickException):
            # Already failing; a failed undo must not replace the real cause.
            pass
        _restore_private_file(path, previous_config)
        _restore_private_file(router_catalog_path, previous_router_catalog)
        # Removed only when this run is what created them, so a file that
        # turned out to be the user's survives the failure it caused.
        if created_profile:
            _restore_private_file(original_profile, None)
        elif previous_profile_body is not None:
            _restore_private_file(original_profile, previous_profile_body)
        if created_catalog:
            _restore_private_file(original_catalog, None)
        elif previous_catalog_body is not None:
            _restore_private_file(original_catalog, previous_catalog_body)
        if created_instructions:
            _restore_private_file(original_instructions, None)
        elif previous_original_instructions_body is not None:
            _restore_private_file(
                original_instructions, previous_original_instructions_body
            )
        _restore_private_file(key_path, previous_key)
        _restore_private_file(instructions_path, previous_instructions)
        _restore_private_file(state_path, previous_state)
        message = exc.message if isinstance(exc, click.ClickException) else str(exc)
        raise click.ClickException(
            f"Could not write Codex config {path}: {message}"
        ) from None
    router_picks.record(CODEX_CLIENT_NAME, path, router_pick)
    return default_model, repaired


def _write_new_private_file(path: Path, content: str) -> None:
    """Create a file this command owns, refusing to replace an existing one.

    The escape artifacts are the only files here written under names a user
    could plausibly have chosen, and unconfigure deletes what it wrote, so
    creation has to fail rather than clobber.
    """
    descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as output:
        output.write(content)
        output.flush()
        os.fsync(output.fileno())


def _content_digest(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _is_unmodified(path: Path, digest: object) -> bool:
    """Report whether a file still holds exactly what this command wrote.

    A receipt without a digest predates them being recorded, and its file is
    treated as ours: that was the behavior when it was written.
    """
    if not isinstance(digest, str) or not digest:
        return True
    try:
        return _content_digest(path.read_text(encoding="utf-8")) == digest
    except (OSError, UnicodeError):
        return False


def _restore_private_file(path: Path, previous: str | None) -> None:
    """Put a file back as it was, or remove one this run created."""
    try:
        if previous is None:
            path.unlink(missing_ok=True)
        else:
            _write_private_file(path, previous)
    except OSError:
        # Already failing; a failed undo must not replace the real cause.
        pass


def _codex_transcripts(home: Path) -> Iterator[Path]:
    """Every regular-file Codex transcript under home, live and archived.

    Symlinks are skipped, each directory is walked in sorted order, and a file
    reached through a symlinked directory that resolves outside home is left
    alone: the receipt only ever names paths inside CODEX_HOME, and recording
    one it cannot restore would fail the whole configure later.
    """
    resolved_home = home.resolve()
    inside: dict[Path, bool] = {}
    for directory in CODEX_SESSION_DIRECTORIES:
        root = home / directory
        if not root.is_dir():
            continue
        for transcript in sorted(root.rglob("*")):
            if transcript.is_symlink() or not transcript.is_file():
                continue
            if not transcript.name.endswith((".jsonl", ".jsonl.zst")):
                continue
            parent = transcript.parent
            if parent not in inside:
                try:
                    parent.resolve().relative_to(resolved_home)
                except (OSError, RuntimeError, ValueError):
                    inside[parent] = False
                else:
                    inside[parent] = True
            if inside[parent]:
                yield transcript


def _preexisting_codex_router_session_ids(home: Path) -> list[str]:
    """Snapshot Router threads that predate this CLI-managed configuration."""
    identifiers: set[str] = set()
    for transcript in _codex_transcripts(home):
        try:
            item = _read_codex_session_meta(transcript)
        except (OSError, UnicodeError, zstandard.ZstdError):
            continue
        if item is None or item["payload"].get("model_provider") != ROUTER_PROVIDER:
            continue
        identifier = item["payload"].get("id")
        if isinstance(identifier, str):
            identifiers.add(identifier)

    database_path = home / "state_5.sqlite"
    if database_path.is_file():
        try:
            with sqlite3.connect(database_path, timeout=1) as database:
                columns = {
                    row[1]
                    for row in database.execute("PRAGMA table_info(threads)").fetchall()
                }
                if {"id", "model_provider"}.issubset(columns):
                    identifiers.update(
                        identifier
                        for (identifier,) in database.execute(
                            "SELECT id FROM threads WHERE model_provider = ?",
                            (ROUTER_PROVIDER,),
                        )
                        if isinstance(identifier, str)
                    )
        except sqlite3.Error as exc:
            raise click.ClickException(
                f"Could not read Codex session index {database_path}: {exc}"
            ) from None
    return sorted(identifiers)


def _prepare_codex_sessions(home: Path) -> list[dict]:
    # Codex hides sessions whose provider differs from the active provider.
    # See https://github.com/openai/codex/issues/15494.
    # Archived transcripts are covered too: the Archived chats list applies the
    # same provider filter, and unconfigure reclaims archived threads back to
    # the restored provider, so leaving them out here strands every archived
    # thread on the old provider after an unconfigure/configure round trip.
    sessions = []
    for session_path in _codex_transcripts(home):
        try:
            item = _read_codex_session_meta(session_path)
        except (OSError, UnicodeError, zstandard.ZstdError):
            continue
        if item is None:
            continue
        payload = item["payload"]
        item_session_id = payload.get("id")
        provider = payload.get("model_provider")
        if (
            not isinstance(item_session_id, str)
            or (provider is not None and not isinstance(provider, str))
            or provider == ROUTER_PROVIDER
        ):
            continue
        sessions.append(
            {
                "path": str(session_path.relative_to(home)),
                "id": item_session_id,
                "transcript_updated": True,
                "had_model_provider": "model_provider" in payload,
                "model_provider": provider,
            }
        )

    _record_codex_index_providers(home, sessions)
    return sessions


def _merge_codex_receipt_sessions(
    existing_sessions: list, discovered: list[dict]
) -> list[dict]:
    """Fold newly discovered transcripts into the cumulative receipt.

    A thread already on the receipt keeps its entry, except when that entry was
    recorded from the index alone because its transcript was missing at the
    time: a transcript found for it now replaces the entry, keeping the index
    provider recorded back then, so the transcript is retagged with this pass
    and both it and the row are restored at unconfigure.
    """
    upgrades = {
        session["id"]: session
        for session in discovered
        if session.get("transcript_updated", True)
    }
    merged: list[dict] = []
    recorded_ids: set = set()
    for existing in existing_sessions:
        if not isinstance(existing, dict):
            merged.append(existing)
            continue
        identifier = existing.get("id")
        recorded_ids.add(identifier)
        upgrade = upgrades.get(identifier)
        if upgrade is None or existing.get("transcript_updated", True):
            merged.append(existing)
            continue
        replacement = dict(upgrade)
        if "index_model_provider" in existing:
            replacement["index_model_provider"] = existing["index_model_provider"]
        merged.append(replacement)
    merged.extend(
        session for session in discovered if session.get("id") not in recorded_ids
    )
    return merged


def _record_codex_index_providers(home: Path, sessions: list[dict]) -> None:
    database_path = home / "state_5.sqlite"
    if not database_path.is_file():
        return
    try:
        with sqlite3.connect(database_path, timeout=1) as database:
            columns = {
                row[1]
                for row in database.execute("PRAGMA table_info(threads)").fetchall()
            }
            if not {"id", "model_provider"}.issubset(columns):
                return
            sessions_by_id: dict[str, list[dict]] = {}
            for session in sessions:
                sessions_by_id.setdefault(session["id"], []).append(session)
            has_rollout_path = "rollout_path" in columns
            selected_columns = (
                "id, model_provider, rollout_path"
                if has_rollout_path
                else "id, model_provider"
            )
            for row in database.execute(f"SELECT {selected_columns} FROM threads"):
                session_id, provider, *rollout_path = row
                transcript_sessions = sessions_by_id.get(session_id)
                if transcript_sessions:
                    for session in transcript_sessions:
                        session["index_model_provider"] = provider
                    continue
                if (
                    not has_rollout_path
                    or provider is None
                    or provider == ROUTER_PROVIDER
                ):
                    continue
                try:
                    relative_path = (
                        Path(rollout_path[0]).resolve().relative_to(home.resolve())
                    )
                except (TypeError, ValueError):
                    continue
                if (
                    not relative_path.parts
                    or relative_path.parts[0] not in CODEX_SESSION_DIRECTORIES
                ):
                    continue
                session = {
                    "path": str(relative_path),
                    "id": session_id,
                    "transcript_updated": False,
                    "index_model_provider": provider,
                }
                sessions.append(session)
                sessions_by_id[session_id] = [session]
    except sqlite3.Error as exc:
        raise click.ClickException(
            f"Could not read Codex session index {database_path}: {exc}"
        ) from None


def _update_codex_session_index(
    home: Path, sessions: list[dict], *, restore: bool
) -> None:
    database_path = home / "state_5.sqlite"
    if not database_path.is_file() or not sessions:
        return
    try:
        with sqlite3.connect(database_path, timeout=1) as database:
            columns = {
                row[1]
                for row in database.execute("PRAGMA table_info(threads)").fetchall()
            }
            if not {"id", "model_provider"}.issubset(columns):
                return
            for session in sessions:
                if restore:
                    if "index_model_provider" not in session:
                        continue
                    provider = session["index_model_provider"]
                    expected_provider = ROUTER_PROVIDER
                else:
                    provider = ROUTER_PROVIDER
                    expected_provider = session.get(
                        "index_model_provider", session.get("model_provider")
                    )
                    if expected_provider is None:
                        continue
                database.execute(
                    "UPDATE threads SET model_provider = ? "
                    "WHERE id = ? AND model_provider = ?",
                    (provider, session["id"], expected_provider),
                )
    except (KeyError, TypeError, sqlite3.Error) as exc:
        raise click.ClickException(
            f"Could not update Codex session index {database_path}: {exc}"
        ) from None


def _codex_restored_provider(root_values: dict) -> str:
    """The provider Codex answers to once Router's root keys are gone.

    An absent model_provider means Codex falls back to its built-in one, which
    is also what the threads predating Router are tagged with.
    """
    configured = root_values.get("model_provider")
    if isinstance(configured, str) and configured.strip():
        return configured.strip()
    return "openai"


def _reclaim_codex_router_sessions(
    home: Path,
    sessions: list[dict],
    provider: str,
    *,
    preexisting_router_sessions: list[str] | tuple[str, ...] = (),
) -> None:
    """Move conversations Router itself created onto the restored provider.

    Codex hides a thread whose provider is not the active one, so a session
    started while Router was configured disappears the moment Router is
    removed. The receipt cannot account for these: it lists what existed
    before configure, and these were born after it.

    A session the receipt does know about is skipped. One still on Router here
    is one whose restoration was declined because the user had changed it, and
    reclaiming it would override exactly the choice that declining protected.
    An entry recorded from the index alone never had a transcript to protect:
    a Router-tagged transcript that later appears for it was born on Router or
    already snapshotted as preexisting, so it is reclaimed like any other,
    onto the provider its index row is restored to so the two keep agreeing.
    """
    recorded: set = set(preexisting_router_sessions)
    index_only_providers: dict[str, str] = {}
    for session in sessions:
        if not isinstance(session, dict):
            continue
        identifier = session.get("id")
        if session.get("transcript_updated", True):
            recorded.add(identifier)
            continue
        index_provider = session.get("index_model_provider")
        if isinstance(identifier, str) and isinstance(index_provider, str):
            index_only_providers.setdefault(identifier, index_provider)
    for transcript in _codex_transcripts(home):
        try:
            item = _read_codex_session_meta(transcript)
        except (OSError, UnicodeError, zstandard.ZstdError):
            continue
        if item is None:
            continue
        payload = item["payload"]
        identifier = payload.get("id")
        if (
            not isinstance(identifier, str)
            or identifier in recorded
            or payload.get("model_provider") != ROUTER_PROVIDER
        ):
            continue
        _rewrite_codex_session_provider(
            home,
            {"path": str(transcript.relative_to(home)), "id": identifier},
            expected_provider=ROUTER_PROVIDER,
            provider_present=True,
            provider=index_only_providers.get(identifier, provider),
        )
    _reclaim_codex_index_rows(home, recorded, provider)


def _reclaim_codex_index_rows(home: Path, recorded: set, provider: str) -> None:
    """Point index rows Router still owns at the restored provider.

    The index is what the pickers read, and it holds rows for threads whose
    transcript is gone or unreadable, so it is swept in its own right rather
    than only alongside a rewritten file.
    """
    database_path = home / "state_5.sqlite"
    if not database_path.is_file():
        return
    with sqlite3.connect(database_path, timeout=1) as database:
        columns = {
            row[1] for row in database.execute("PRAGMA table_info(threads)").fetchall()
        }
        if not {"id", "model_provider"}.issubset(columns):
            return
        stranded = database.execute(
            "SELECT id FROM threads WHERE model_provider = ?", (ROUTER_PROVIDER,)
        ).fetchall()
        for (identifier,) in stranded:
            if identifier in recorded:
                continue
            database.execute(
                "UPDATE threads SET model_provider = ? "
                "WHERE id = ? AND model_provider = ?",
                (provider, identifier, ROUTER_PROVIDER),
            )


def _restore_codex_sessions(home: Path, sessions: list[dict]) -> None:
    def restore(session: dict, locate: _CodexTranscriptLocator) -> bool:
        if not session.get("transcript_updated", True):
            return True
        try:
            had_provider = session["had_model_provider"]
            provider = session.get("model_provider")
        except (KeyError, TypeError):
            raise click.ClickException(
                "Codex session setup state is invalid."
            ) from None
        return _rewrite_codex_session_provider(
            home,
            session,
            expected_provider=ROUTER_PROVIDER,
            provider_present=had_provider,
            provider=provider,
            locate=locate,
        )

    _rewrite_codex_sessions_reconciled(home, sessions, restore)
    _update_codex_session_index(home, sessions, restore=True)


def _sync_codex_sessions(home: Path, sessions: list[dict]) -> None:
    def sync(session: dict, locate: _CodexTranscriptLocator) -> bool:
        if not session.get("transcript_updated", True):
            return True
        try:
            expected_provider = session.get("model_provider")
            provider_present = session["had_model_provider"]
        except (KeyError, TypeError):
            raise click.ClickException(
                "Codex session setup state is invalid."
            ) from None
        return _rewrite_codex_session_provider(
            home,
            session,
            expected_provider=expected_provider,
            expected_present=provider_present,
            provider_present=True,
            provider=ROUTER_PROVIDER,
            locate=locate,
        )

    _rewrite_codex_sessions_reconciled(home, sessions, sync)


def _rollback_codex_sessions(home: Path, sessions: list[dict]) -> None:
    try:
        _sync_codex_sessions(home, sessions)
        _update_codex_session_index(home, sessions, restore=False)
    except (OSError, click.ClickException):
        pass


def _read_codex_config(path: Path) -> tuple[str, dict]:
    try:
        existing = path.read_text(encoding="utf-8") if path.exists() else ""
        data = tomllib.loads(existing) if existing else {}
        return existing, data
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise click.ClickException(
            f"Could not read Codex config {path}: {exc}"
        ) from None


def _config_chunks(config: str) -> list[list[str]]:
    chunks: list[list[str]] = [[]]
    open_string: str | None = None
    for line in _toml_lines(config):
        # A header-shaped line inside a multiline string is prose.
        if open_string is None and _TABLE_HEADER.match(line):
            chunks.append([])
        chunks[-1].append(line)
        open_string = _toml_line_string_state(line, open_string)
    return chunks


def _render_root_config(lines: list[str], values: dict) -> str:
    # A line inside a multiline string (say, developer_instructions quoting
    # a config) is user prose, not an owned key, and must survive.
    editable, _ = _toml_root_span(lines)
    root = "".join(
        line
        for index, line in enumerate(lines)
        if index not in editable or not _OWNED_CODEX_ROOT_KEY.match(line)
    )
    root = root.rstrip()
    settings = "\n".join(
        # A None would render as the JSON null, which is not valid TOML and
        # would leave Codex unable to read its own config at all.
        f"{key} = {json.dumps(value)}"
        for key, value in values.items()
        if value is not None
    )
    if root and settings:
        rendered = f"{root}\n{settings}\n"
    elif settings:
        rendered = f"{settings}\n"
    else:
        rendered = f"{root}\n" if root else ""
    _verify_root_config("".join(lines), rendered, values)
    return rendered


def _verify_root_config(original: str, rendered: str, values: dict) -> None:
    """Refuse a root rewrite that changes anything but the owned keys.

    The line filter is deliberately simple; the parser is the proof. If the
    original root parses, the rendered one must carry exactly the requested
    owned values and every other value unchanged. An original that does not
    parse on its own is left to the full-document validation callers run.
    """
    try:
        before = _loads_toml_for_comparison(original)
        after = _loads_toml_for_comparison(rendered)
    except tomllib.TOMLDecodeError:
        return
    owned = set(_OWNED_ROOT_KEYS)
    expected = {key: value for key, value in values.items() if value is not None}
    if {key: after[key] for key in owned if key in after} != expected or {
        key: value for key, value in before.items() if key not in owned
    } != {key: value for key, value in after.items() if key not in owned}:
        raise click.ClickException(
            "Could not update the Codex config without changing settings Ramp "
            "Router does not own; no changes were made. Move any unusual "
            "root-level content below a table header and try again."
        )


def _write_private_file(path: Path, content: str) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            output.write(content)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _open_codex_session(path: Path):
    if path.suffix != ".zst":
        with path.open(encoding="utf-8") as session:
            yield session
        return
    with path.open("rb") as compressed:
        with zstandard.ZstdDecompressor().stream_reader(compressed) as reader:
            with io.TextIOWrapper(reader, encoding="utf-8") as text:
                yield text


def _read_codex_session_meta(path: Path) -> dict | None:
    with _open_codex_session(path) as session:
        for line in session:
            try:
                item = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(item, dict):
                continue
            payload = item.get("payload")
            if item.get("type") == "session_meta" and isinstance(payload, dict):
                return item
    return None


def _session_path(home: Path, session: dict) -> Path:
    try:
        path = home / Path(session["path"])
        path.resolve().relative_to(home.resolve())
    except (KeyError, TypeError, ValueError):
        raise click.ClickException("Codex session setup state is invalid.") from None
    return path


class _CodexTranscriptLocator:
    """Resolve receipt transcripts that Codex has moved since they were recorded.

    Archiving moves a transcript from sessions/ into archived_sessions/ and
    unarchiving moves it back, both keeping the file name. The receipt only
    knows where the file was at configure time, so a missing path is looked
    up by name across both directories, with or without the .zst compression
    suffix, and accepted only when the transcript still carries the recorded
    session id. Candidates come from _codex_transcripts, so they already
    resolve inside CODEX_HOME like the recorded path had to.

    The name index is built on the first stale path and shared by every lookup
    in one pass, so a teardown after a large archive sweep walks the tree once
    rather than once per moved transcript. A pass that had misses calls
    refresh() once at its end and retries only those entries, which catches a
    transcript Codex moved while the pass ran without paying a walk per file
    that is truly gone.
    """

    def __init__(self, home: Path) -> None:
        self._home = home
        self._by_name: dict[str, list[Path]] | None = None

    @staticmethod
    def _logical_name(name: str) -> str:
        return name.removesuffix(".zst")

    def refresh(self) -> None:
        by_name: dict[str, list[Path]] = {}
        for transcript in _codex_transcripts(self._home):
            by_name.setdefault(self._logical_name(transcript.name), []).append(
                transcript
            )
        self._by_name = by_name

    def __call__(self, session: dict, recorded: Path) -> Path | None:
        if self._by_name is None:
            self.refresh()
        assert self._by_name is not None
        session_id = session.get("id")
        for candidate in self._by_name.get(self._logical_name(recorded.name), ()):
            try:
                meta = _read_codex_session_meta(candidate)
            except (OSError, UnicodeError, zstandard.ZstdError):
                continue
            if meta is not None and meta["payload"].get("id") == session_id:
                return candidate
        return None


def _rewrite_codex_sessions_reconciled(
    home: Path,
    sessions: list[dict],
    rewrite: Callable[[dict, _CodexTranscriptLocator], bool],
) -> None:
    """Run one rewrite pass, then retry the entries whose transcript was missing.

    Codex may move a transcript while the pass runs; the retry sees the tree as
    it stands at the end of the pass, at the cost of one extra walk and only
    when something was missing at all.
    """
    locator = _CodexTranscriptLocator(home)
    missing = [session for session in sessions if not rewrite(session, locator)]
    if not missing:
        return
    locator.refresh()
    for session in missing:
        rewrite(session, locator)


def _rewrite_codex_session_provider(
    home: Path,
    session: dict,
    *,
    expected_provider: str | None,
    provider_present: bool,
    provider: str | None,
    expected_present: bool = True,
    locate: Callable[[dict, Path], Path | None] | None = None,
) -> bool:
    """Retag one receipt transcript; report whether its file was found at all.

    False means the recorded path is gone and no relocation matched, so the
    caller may retry after refreshing its view of the tree. Every other early
    return is a transcript that exists but needs no change.
    """
    path = _session_path(home, session)
    if not path.is_file() or path.is_symlink():
        relocated = locate(session, path) if locate is not None else None
        if relocated is None:
            return False
        path = relocated
    try:
        meta = _read_codex_session_meta(path)
    except (OSError, UnicodeError, zstandard.ZstdError) as exc:
        raise click.ClickException(
            f"Could not read Codex session {path}: {exc}"
        ) from None
    if meta is None or meta["payload"].get("id") != session.get("id"):
        return True
    payload = meta["payload"]
    current_present = "model_provider" in payload
    current_provider = payload.get("model_provider")
    if current_present == provider_present and current_provider == provider:
        return True
    if current_present != expected_present or current_provider != expected_provider:
        return True

    original = path.stat()
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with _open_codex_session(path) as source:
            if path.suffix == ".zst":
                with os.fdopen(fd, "wb") as raw_output:
                    with zstandard.ZstdCompressor(level=3).stream_writer(
                        raw_output, closefd=False
                    ) as output:
                        _copy_codex_session(
                            source,
                            output.write,
                            session["id"],
                            provider_present,
                            provider,
                            encode=True,
                        )
                    raw_output.flush()
                    os.fsync(raw_output.fileno())
            else:
                with os.fdopen(fd, "w", encoding="utf-8") as output:
                    _copy_codex_session(
                        source,
                        output.write,
                        session["id"],
                        provider_present,
                        provider,
                    )
                    output.flush()
                    os.fsync(output.fileno())
        os.chmod(tmp_name, 0o600)
        current = path.stat()
        if (
            current.st_dev,
            current.st_ino,
            current.st_size,
            current.st_mtime_ns,
        ) != (
            original.st_dev,
            original.st_ino,
            original.st_size,
            original.st_mtime_ns,
        ):
            raise click.ClickException(
                f"Codex session changed while updating {path}. Close Codex and try again."
            )
        os.replace(tmp_name, path)
        os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return True


def _copy_codex_session(
    source,
    write,
    session_id: str,
    provider_present: bool,
    provider: str | None,
    *,
    encode: bool = False,
) -> None:
    replaced = False
    for line in source:
        rendered = line
        if not replaced:
            try:
                item = json.loads(line)
            except (ValueError, TypeError):
                item = None
            payload = item.get("payload") if isinstance(item, dict) else None
            if (
                isinstance(payload, dict)
                and item.get("type") == "session_meta"
                and payload.get("id") == session_id
            ):
                if provider_present:
                    payload["model_provider"] = provider
                else:
                    payload.pop("model_provider", None)
                newline = "\n" if line.endswith("\n") else ""
                rendered = json.dumps(item, separators=(",", ":")) + newline
                replaced = True
        write(rendered.encode("utf-8") if encode else rendered)


@click.command("model", help="Change a connected harness's default Router model.")
@click.argument("client", type=click.Choice(tuple(CLIENT_NAMES), case_sensitive=False))
@click.option(
    "--model",
    required=True,
    help="An available model ID (Codex also accepts its catalog slug).",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Validate and show the change without writing local settings.",
)
@click.option("--expected-connection", hidden=True)
@click.pass_context
def router_set_model(
    ctx: click.Context,
    client: str,
    model: str,
    dry_run: bool,
    expected_connection: str | None,
):
    from ramp_cli.router_ui.harness import set_model  # noqa: PLC0415

    result = set_model(client, model, expected=expected_connection, dry_run=dry_run)
    if client == "antigravity" and not dry_run:
        if antigravity.restart_running(action="updated"):
            result["restarted"] = True
    fmt = resolve_format(ctx.obj.get("format"), ctx.obj.get("config_format"))
    if ctx.obj.get("agent_mode"):
        print_agent_json(result)
    elif fmt == "json":
        print_json(result)
    else:
        click.echo(
            f"{'Would set' if dry_run else 'Set'} {CLIENT_NAMES[client]} default model to {model}."
        )
        if result.get("restarted"):
            click.echo("Antigravity was restarted.")
        desktop = _DESKTOP_FOLLOW_MESSAGES.get(result.get("desktop", {}).get("status"))
        if desktop:
            click.echo(desktop)


_DESKTOP_FOLLOW_MESSAGES = {
    "applied": "Claude Desktop now uses it too.",
    "unchanged": "Claude Desktop already uses it.",
    "pending": "Claude Desktop will switch to it the next time it's closed and Router refreshes.",
    "unavailable": "Claude Desktop's Router models don't include it, so Desktop keeps its own choice.",
    "error": "Claude Desktop's model was not changed.",
}


@click.command(
    "list",
    help="List harnesses and how they connect to Router.",
)
@click.pass_context
def router_configure_list(ctx: click.Context):
    from ramp_cli.router_ui.harness import summaries  # noqa: PLC0415

    rows = summaries()
    fmt = resolve_format(ctx.obj.get("format"), ctx.obj.get("config_format"))
    if ctx.obj.get("agent_mode"):
        print_agent_json(rows)
    elif fmt == "json":
        print_json(rows)
    else:
        print_table(
            ["Harness", "Installed", "Connected", "Model", "Endpoint", "Key"],
            [
                {
                    "Harness": row["harness"],
                    "Installed": "yes" if row["installed"] else "no",
                    "Connected": "yes" if row["connected"] else "no",
                    "Model": row["model"]
                    or (
                        "(unreadable)"
                        if row.get("error")
                        else "(set in app)"
                        if row["connected"] and row["model_managed_by_app"]
                        else "-"
                    ),
                    "Endpoint": row["endpoint"]
                    or ("(unreadable)" if row.get("error") else "-"),
                    "Key": row["api_key"]
                    or ("(unreadable)" if row.get("error") else "-"),
                }
                for row in rows
            ],
        )


@click.command(
    "models",
    help="List models a connected harness can switch to.",
)
@click.argument("client", type=click.Choice(tuple(CLIENT_NAMES), case_sensitive=False))
@click.pass_context
def router_configure_models(ctx: click.Context, client: str):
    from ramp_cli.router_ui.harness import catalog  # noqa: PLC0415

    result = catalog(client.lower())
    fmt = resolve_format(ctx.obj.get("format"), ctx.obj.get("config_format"))
    if ctx.obj.get("agent_mode"):
        print_agent_json(result)
    elif fmt == "json":
        print_json(result)
    else:
        print_table(
            ["Model", "Name", "Default"],
            [
                {
                    "Model": model["id"],
                    "Name": model["name"],
                    "Default": "yes" if model["is_default"] else "",
                }
                for model in result["models"]
            ],
        )


class ConfigureMenuGroup(click.Group):
    """Expose setup actions while preserving legacy configure arguments."""

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        if args and args[0] not in (*self.commands, "--help", "-h"):
            # configure CLIENTS/--OPTIONS is the existing connect command.
            args = ["connect", *args]
        elif not args and (
            CONFIGURE_KEY_ENV in os.environ or not router_ui.can_launch(ctx)
        ):
            # Without the workspace, bare configure starts configuration as it
            # always has rather than printing a menu. The connect callback
            # removes an environment key before any child-app probes run.
            args = ["connect"]
        return super().parse_args(ctx, args)


def router_desktop_credential(verify: bool) -> None:
    """Native app credential handshake. Never opens Keychain or prints a key."""
    if verify:
        try:
            raw = click.get_text_stream("stdin").read(65537)
            if len(raw) > 65536:
                raise ValueError
            proof = json.loads(raw)
            if not isinstance(proof, dict):
                raise ValueError
        except (ValueError, UnicodeError):
            raise click.ClickException(
                "Invalid desktop credential verification request."
            ) from None
        result = claude_cowork.verify_desktop_credential(proof)
    else:
        result = claude_cowork.desktop_credential_request()
    print_json(result)


def _organize_router_menu() -> None:
    """Group setup/account actions; keep refresh and subagents at the root."""
    legacy: dict[str, click.Command] = {}
    router_group._legacy_commands = legacy

    def move(name: str, destination: click.Group, nested_name: str | None = None):
        command = router_group.commands.pop(name)
        alias = copy(command)
        alias.hidden = True
        legacy[name] = alias
        destination.add_command(command, nested_name or name)
        return command

    @click.group(
        "configure",
        cls=ConfigureMenuGroup,
        invoke_without_command=True,
        no_args_is_help=False,
        help="Connect or disconnect coding harnesses.",
        epilog="Use 'ramp router configure --connectors' for connector and harness setup. "
        "Existing shortcuts still work: configure CLIENTS [OPTIONS]. "
        "For connection options, use 'configure connect --help'. "
        "For guided Cursor setup, use 'ramp router cursor'.",
    )
    @click.pass_context
    def configure(ctx: click.Context):
        if ctx.invoked_subcommand is None:
            if not router_ui.launch(ctx, "harnesses"):
                click.echo(ctx.get_help())

    connect = router_group.commands.pop("configure")
    connect.short_help = "Connect coding harnesses."
    configure.add_command(connect, "connect")
    configure.add_command(router_configure_list)
    configure.add_command(router_configure_models)
    configure.add_command(router_set_model)
    # 'configure cursor [CLIENTS] [OPTIONS]' stays the connect command it has
    # always been; guided Cursor setup stays 'ramp router cursor', which the
    # epilog names rather than the root menu.
    router_group.commands["cursor"].hidden = True
    move(
        "unconfigure", configure, "disconnect"
    ).short_help = "Disconnect coding harnesses."
    router_group.add_command(configure)

    @click.group(
        "account",
        invoke_without_command=True,
        no_args_is_help=False,
        help="Sign in, sign out, or check your Router account.",
    )
    @click.pass_context
    def account(ctx: click.Context):
        if ctx.invoked_subcommand is None:
            if router_ui.launch(ctx, "account"):
                return
            if (
                ctx.obj.get("agent_mode")
                or resolve_format(ctx.obj.get("format"), ctx.obj.get("config_format"))
                == "json"
            ):
                ctx.invoke(account.commands["status"])
            else:
                click.echo(ctx.get_help())

    for name, description in (
        ("login", "Sign in to Router."),
        ("logout", "Sign out of this CLI."),
        ("status", "Show your account and login."),
        ("usage", "Show spend, savings, tokens, and credits."),
        ("ai-spend", "Show your AI spend and limit."),
    ):
        move(name, account).short_help = description
    router_group.add_command(account)

    for name, description in {
        "account": "Manage your Router login.",
        "agent": "Manage the Router agent.",
        "configure": "Connect or disconnect harnesses.",
        "keys": "Create/edit keys (Router login).",
        "refresh": "Update connected harnesses.",
        "strategies": "Manage routing strategies.",
        "subagents": "Choose subagent models.",
    }.items():
        router_group.commands[name].short_help = description


_organize_router_menu()
