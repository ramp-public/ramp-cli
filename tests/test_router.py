"""Tests for Ramp Router coding-agent configuration."""

from __future__ import annotations

import contextlib
import copy
import io
import itertools
import json
import os
import re
import sqlite3
import stat
import subprocess
import sys
import tomllib
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import click
import httpx
import json5
import pytest
import zstandard
from click.testing import CliRunner
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

import ramp_cli.commands.router as router_module
from ramp_cli import (
    __version__,
    claude_cowork,
    codex_desktop,
    cost_script,
    router_skills,
)
from ramp_cli.client.router_user import RouterUserClient
from ramp_cli.codex_desktop import restart_running
from ramp_cli.commands import claude_code, cursor, router_repo, router_settings
from ramp_cli.commands import router_sync as sync_module
from ramp_cli.commands.router import DEFAULT_ROUTER_BASE_URL as ROUTER_BASE_URL
from ramp_cli.config.settings import config_dir
from ramp_cli.errors import RampCLIError
from ramp_cli.main import cli
from ramp_cli.router_connectors import auth as connector_auth
from ramp_cli.router_connectors import harnesses as connector_harnesses
from ramp_cli.router_connectors import skill as connector_skill
from ramp_cli.router_connectors.skill import refresh as refresh_connector_catalog
from ramp_cli.skills import managed_skill_names, record_receipt
from ramp_cli.skills.remote import active_skills_dir
from tests.platform_support import WINDOWS, assert_mode

_DESKTOP_NEEDS_FCNTL = pytest.mark.posix_only(
    reason="Claude Desktop setup needs macOS file locking (fcntl)"
)

_HOOKS_ARE_POSIX_ONLY = pytest.mark.posix_only(
    reason="checks the POSIX hook and status line commands; Windows writes its own, tested separately"
)

# Every connector harness, with Claude Desktop's case skipped where its setup
# can't run, and the harnesses this host can actually set up together.
_CONNECTOR_HARNESS_PARAMS = [
    pytest.param(h, marks=_DESKTOP_NEEDS_FCNTL) if h == "desktop" else h
    for h in connector_harnesses.HARNESSES
]
_HOST_CONNECTOR_HARNESSES = tuple(
    h for h in connector_harnesses.HARNESSES if not WINDOWS or h != "desktop"
)
_DESKTOP_AVAILABLE_PARAMS = [False, pytest.param(True, marks=_DESKTOP_NEEDS_FCNTL)]

# conftest's stand-in for the resolved ramp entrypoint, as a native path.
_RAMP_EXECUTABLE = str(Path("/opt/ramp-cli/bin/ramp"))

_WIDGET_SKIP_PREFIXES = (
    "Skipping the Claude Code Router status line: ",
    "Skipping the Codex Router cost hook: ",
)


def _without_windows_widget_skips(lines: list[str]) -> list[str]:
    """Drop the usage-widget skip notices, on Windows only.

    The status line and cost hook are POSIX scripts, so Windows setup skips
    both and says so; everywhere else the lines are compared as written.
    """
    if not WINDOWS:
        return lines
    return [line for line in lines if not line.startswith(_WIDGET_SKIP_PREFIXES)]


def _codex_key_auth(key_path: Path) -> dict:
    """The auth command Codex runs to read the Router key on this platform."""
    if WINDOWS:
        return {"command": "cmd", "args": ["/c", "type", str(key_path)]}
    return {"command": "/bin/cat", "args": [str(key_path)]}


# The real host check, kept before the autouse fixture below replaces it.
_REAL_COWORK_PREFLIGHT = claude_cowork.preflight


@pytest.fixture(autouse=True)
def _complete_browser_key_setup(monkeypatch, tmp_path_factory):
    """Keep configuration tests focused beyond host-only setup boundaries."""
    monkeypatch.setattr(
        router_module,
        "acquire_router_api_key",
        lambda _url, *, no_browser: "router-secret",
    )
    monkeypatch.setattr(claude_cowork, "preflight", lambda: None)
    # Cowork is offered and acted on only through explicit test doubles.
    # Detection is host state, and the state path must never resolve to the
    # developer's real Claude Desktop, which unconfigure would restart.
    monkeypatch.setattr(claude_cowork, "is_available", lambda: False)
    monkeypatch.setenv(
        "RAMP_CLAUDE_DESKTOP_APP_SUPPORT",
        str(tmp_path_factory.mktemp("claude-app-support")),
    )
    connector_skill.refresh()


# What every request the CLI itself makes to Router carries.
_TELEMETRY_HEADERS = {
    "X-Gateway-Ramp-Cli-Version": __version__,
    "User-Agent": f"ramp-cli/{__version__}",
}


def _router_metadata(identifier, **overrides):
    """The description Router publishes for every model it serves."""
    metadata = {
        "schema_version": 1,
        "request_name": identifier,
        "display_name": identifier,
        "description": "",
        "listing": {"order": 0},
        "limits": {"context_window": 128000, "max_output_tokens": 16384},
        "capabilities": {
            "modalities": {"input": ["text", "image"]},
            "tools": {"supported": True},
            "reasoning": {"efforts": [], "default_effort": ""},
        },
    }
    metadata.update(overrides)
    return metadata


# What the mocked dashboard origin serves at /codex-cost-hook. The script's
# own behavior belongs to the router repo; the CLI only installs what is
# served, so the tests only care that this exact content lands on disk.
_COST_HOOK_SCRIPT = "#!/usr/bin/env python3\nprint('served cost hook')\n"


def _mock_models(
    monkeypatch,
    models=None,
    key="router-secret",
    base_url=ROUTER_BASE_URL,
    cost_hook=_COST_HOOK_SCRIPT,
    coding_agent_settings=None,
    switchyard_offered=None,
    codex_gateway=False,
):
    models = models or [{"id": "gpt-5.4"}]
    if switchyard_offered is not None and coding_agent_settings is None:
        coding_agent_settings = {}
    models = [
        {**m, "router": m.get("router", _router_metadata(m["id"]))} for m in models
    ]

    def get(url, *, headers, timeout, params=None):
        get.params_requests.append(params)
        if url.endswith("/self-service/coding-agent-settings"):
            # Older Routers without the endpoint leave selections alone.
            assert headers["Authorization"] == f"Bearer {key}"
            if coding_agent_settings is not None:
                get.settings_requests.append(url)
                body = {"harnesses": coding_agent_settings}
                if switchyard_offered is not None:
                    body["switchyard_offered"] = switchyard_offered
                return httpx.Response(200, json=body, request=httpx.Request("GET", url))
            return httpx.Response(404, request=httpx.Request("GET", url))
        if url.endswith("/claude-code-statusline"):
            # The status line asset has its own tests in test_claude_code.py;
            # here it is simply unavailable, so configure skips it.
            return httpx.Response(404, request=httpx.Request("GET", url))
        if url.endswith("/codex-cost-hook"):
            # The Codex cost hook downloads from the same dashboard origin;
            # cost_hook=None makes the download fail so configure skips it.
            if cost_hook is None:
                return httpx.Response(404, request=httpx.Request("GET", url))
            return httpx.Response(
                200, text=cost_hook, request=httpx.Request("GET", url)
            )
        if url.endswith("/session-usage/usage/balance?include_strategy_settings=true"):
            # The credits line has its own tests; here the endpoint is simply
            # unavailable, so configure skips the line.
            return httpx.Response(404, request=httpx.Request("GET", url))
        assert url == f"{base_url}/models"
        assert headers["Authorization"] == f"Bearer {key}"
        assert headers.items() >= _TELEMETRY_HEADERS.items()
        assert set(headers) <= {
            "Authorization",
            "X-Gateway-Client",
            "X-Gateway-Model-View",
            *_TELEMETRY_HEADERS,
        }
        if "X-Gateway-Client" in headers:
            assert headers["X-Gateway-Client"] in {
                "claude-code",
                "claude-cowork",
                "codex",
            }
        if "X-Gateway-Model-View" in headers:
            assert headers["X-Gateway-Model-View"] == (
                "all" if "X-Gateway-Client" in headers else "compact"
            )
        assert timeout == 10
        # A model naming "views" is listed only in those projections (None
        # is the generic one); every other model is listed in all of them.
        view = headers.get("X-Gateway-Client")
        listed = [
            {key: value for key, value in model.items() if key != "views"}
            for model in models
            if view in model.get("views", (view,))
        ]
        if view == "codex":
            return httpx.Response(
                200,
                headers={"X-Router-Codex-Gateway": "1"} if codex_gateway else {},
                json={
                    "models": [
                        {
                            # Router names most Codex rows by display name,
                            # not by the request id the generic view uses.
                            "slug": model.get("codex_slug", model["id"]),
                            "display_name": model["router"]["display_name"],
                            "base_instructions": "",
                        }
                        for model in listed
                    ]
                },
                request=httpx.Request("GET", url),
            )
        return httpx.Response(
            200, json={"data": listed}, request=httpx.Request("GET", url)
        )

    get.settings_requests = []
    get.params_requests = []
    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)
    return get


def _mock_codex_catalog(monkeypatch, slugs=("gpt-5.4",)):
    catalog = {
        "models": [
            {"slug": slug, "base_instructions": f"NATIVE PROMPT FOR {slug}"}
            for slug in slugs
        ]
    }
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"codex", "python3"} else None,
    )
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(
            args, 0, json.dumps(catalog), ""
        ),
    )
    return catalog


def _router_model(identifier, *, request_name=None, display_name=None):
    metadata = _router_metadata(
        identifier,
        request_name=request_name or identifier,
        display_name=display_name or identifier,
    )
    return router_module.RouterModel(
        id=identifier,
        metadata=router_module._model_metadata(metadata, identifier),
    )


def _fake_ramp_executable(tmp_path: Path) -> Path:
    """An absolute ramp path on every OS; /usr/bin/ramp is relative on Windows."""
    executable = tmp_path / "bin" / "ramp"
    executable.parent.mkdir(parents=True, exist_ok=True)
    executable.write_text("")
    return executable


@pytest.fixture
def connector_setup(monkeypatch, tmp_path):
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    monkeypatch.setattr(claude_cowork, "_quit_claude", lambda: None)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    def launch(**kwargs):
        assert connector_harnesses.status("desktop")["state"] == "enabled"

    monkeypatch.setattr(claude_cowork, "_launch_claude", launch)
    ramp_executable = str(_fake_ramp_executable(tmp_path))
    monkeypatch.setattr(connector_harnesses, "_executable", lambda: ramp_executable)
    monkeypatch.setattr(connector_auth, "issue", lambda *a, **kw: "mcp-secret")
    monkeypatch.setattr(router_module, "_can_prompt", lambda *a: True)
    monkeypatch.setattr(router_module, "_pick_claude_models", lambda *a: "compact")
    monkeypatch.setattr(
        router_module.router_ui,
        "launch",
        lambda *a, **kw: pytest.fail("Connector setup must not open the workspace"),
    )
    monkeypatch.setattr(
        router_module,
        "acquire_router_api_key",
        lambda *a, **kw: pytest.fail("Create keys through the Router user API"),
    )
    calls = []
    sessions = itertools.count()

    def login(client, **options):
        calls.append(("login", options))
        client._save(
            {
                "refresh_token": "cli-refresh-secret",
                "issued_at": 0,
                "refresh_token_expires_in": 10**12,
                "connector_authorization": {
                    "resource": connector_auth.resource_for_origin(client.origin),
                    "client_id": connector_auth.CLIENT_ID,
                    "scope": "connectors:execute",
                    "user_id": "user",
                    "business_uuid": "business",
                    "core_user_uuid": "core-user",
                    "session_id": f"session-{next(sessions)}",
                },
            }
        )
        return client.status()

    def get(client, path, **kwargs):
        pytest.fail(f"Key setup must not read {path}")

    def post(client, path, **kwargs):
        assert path == "/client/api-keys"
        assert kwargs["json"] == {"name": "Ramp CLI"}
        assert kwargs["idempotency_key"]
        calls.append(("create", kwargs["json"]))
        return {"id": "created-key", "secret": "router-secret"}

    monkeypatch.setattr(RouterUserClient, "login", login)
    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(RouterUserClient, "post", post)
    return calls


def _desktop_host_is_unsupported(monkeypatch):
    """Run Claude Desktop setup where it has no file lock and no host check."""
    monkeypatch.setattr(claude_cowork, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(claude_cowork, "fcntl", None)
    monkeypatch.setattr(claude_cowork, "msvcrt", None)
    monkeypatch.setattr(claude_cowork, "preflight", _REAL_COWORK_PREFLIGHT)


@pytest.mark.parametrize("connectors", [False, True])
def test_naming_desktop_on_an_unsupported_host_fails_before_any_agent_is_configured(
    monkeypatch, connector_setup, connectors
):
    _desktop_host_is_unsupported(monkeypatch)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "desktop",
            *(["--connectors"] if connectors else ["--api-key", "router-secret"]),
        ],
    )

    assert result.exit_code == 1, result.output
    assert (
        "Automatic Claude Desktop setup currently supports macOS and Windows only."
        in result.output
    )
    assert ".." not in result.output
    assert not router_module._client_config_path("codex").exists()
    assert connector_harnesses.status("codex")["state"] == "disabled"
    assert connector_setup == []


def test_a_desktop_failure_after_the_preflight_reads_as_one_sentence(
    monkeypatch, connector_setup
):
    # The autouse fixture skips the preflight, so an unsupported host's answer
    # comes from the Desktop lock once Codex is already written.
    monkeypatch.setattr(claude_cowork, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(claude_cowork, "fcntl", None)
    monkeypatch.setattr(claude_cowork, "msvcrt", None)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "desktop", "--connectors"]
    )

    assert result.exit_code == 1, result.output
    assert (
        "Could not configure Claude Desktop: Automatic Claude Desktop setup "
        "currently supports macOS and Windows only. Run 'ramp router unconfigure"
    ) in " ".join(result.output.split())


@pytest.mark.posix_only(
    reason="--enable-agent needs the launchd or systemd background agent"
)
@pytest.mark.parametrize("connectors", [False, True])
def test_configure_agent_composes_with_optional_connectors(
    monkeypatch, connector_setup, connectors
):
    monkeypatch.setattr(router_module.router_repo, "service_supported", lambda: True)
    monkeypatch.setattr(router_module.router_repo, "status", lambda: {"healthy": True})
    monkeypatch.setattr(
        router_module.router_schedule, "background_status", lambda: {"state": "running"}
    )
    monkeypatch.setattr(
        router_module,
        "_pick_claude_models",
        lambda *_: pytest.fail("Agent configuration must not add a model-view prompt"),
    )

    @click.command()
    @click.option("--port", "helper_port", default=None)
    def enable(helper_port):
        assert (
            router_module._stored_router_api_key(
                "claude-code", router_module._client_config_path("claude-code")
            )
            == "router-secret"
        )
        connector_setup.append(("agent",))

    monkeypatch.setattr(router_module, "router_agent_enable", enable)
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--enable-agent",
            "--api-key",
            "router-secret",
            *(["--connectors"] if connectors else []),
        ],
    )
    assert result.exit_code == 0, result.output
    assert connector_setup[-1] == ("agent",)
    assert any(call[0] == "login" for call in connector_setup) == connectors
    assert connector_harnesses.status("claude-code")["state"] == (
        "enabled" if connectors else "disabled"
    )


@pytest.mark.parametrize(
    "clients",
    [
        pytest.param((h,), marks=_DESKTOP_NEEDS_FCNTL) if h == "desktop" else (h,)
        for h in connector_harnesses.HARNESSES
    ]
    + [_HOST_CONNECTOR_HARNESSES],
)
@pytest.mark.parametrize("quiet", [False, True])
def test_configure_connectors_shows_setup_progress_then_notice(
    monkeypatch, connector_setup, clients, quiet
):
    if "desktop" in clients:
        desktop_config = connector_harnesses.config_path("desktop")
        desktop_config.parent.mkdir(parents=True)
        desktop_config.write_text(
            json.dumps({"mcpServers": {"slack": {"command": "slack"}}})
        )

        def quit_and_flush():
            desktop_config.write_text(
                json.dumps(
                    {
                        "mcpServers": {"slack": {"command": "slack"}},
                        "flushedOnQuit": True,
                    }
                )
            )

        monkeypatch.setattr(claude_cowork, "_quit_claude", quit_and_flush)
    if "opencode" in clients:
        monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
        opencode_config = router_module._client_config_path("opencode")
        opencode_config.parent.mkdir(parents=True)
        opencode_config.write_text(json.dumps({"model": "anthropic/claude-opus-4"}))
    login = RouterUserClient.login

    def complete_login(client, **options):
        session = login(client, **options)
        click.echo("OAuth complete")
        return session

    monkeypatch.setattr(RouterUserClient, "login", complete_login)
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            *clients,
            "--connectors",
            *(["--quiet"] if quiet else []),
        ],
    )

    assert result.exit_code == 0, result.output
    after_login = result.output.split("OAuth complete\n", 1)[1]
    lines = after_login.splitlines()
    if not quiet:
        assert lines[:3] == ["", "Setting up agents...", "Configured agents."]
        lines = lines[3:]
    separator, *lines = lines
    assert separator == ""
    assert lines[0].startswith("┌─── NOTICE")
    assert lines[-1].startswith("└")
    assert all(line.startswith("│") and line.endswith("│") for line in lines[1:-1])
    notice = _notice_lines(after_login)
    for client in clients:
        assert f"ramp router connectors disable --harness {client}" in notice
        assert connector_harnesses.status(client)["state"] == "enabled"
        if client != "desktop":
            target = connector_skill.target_dir(client)
            installed = target / connector_skill.NAME / "SKILL.md"
            assert "name: ramp-prefer-ramp-connectors\n" in installed.read_text()
            assert connector_skill.NAME in managed_skill_names(target)
    expected_notes = []
    if "desktop" in clients:
        assert json.loads(desktop_config.read_text())["flushedOnQuit"] is True
        assert json.loads(desktop_config.read_text())["mcpServers"]["slack"] == {
            "command": "slack"
        }
        assert claude_cowork.desktop_status() == "connected"
        expected_notes.append("Claude Desktop was restarted.")
    if "opencode" in clients:
        assert (
            json.loads(opencode_config.read_text())["model"]
            == "anthropic/claude-opus-4"
        )
        model_notes = router_module._opencode_user_model_note(opencode_config)
        assert model_notes
        expected_notes.extend(model_notes)
    if "codex" in clients:
        trust_notes = router_module._codex_hook_trust_note_lines(
            router_module._client_config_path("codex")
        )
        # Windows installs no Codex hooks yet, so there is nothing to trust.
        assert trust_notes or WINDOWS
        expected_notes.extend(trust_notes)
    text = " ".join(" ".join(notice).split())
    for note in expected_notes:
        assert " ".join(note.split()) in text


@_DESKTOP_NEEDS_FCNTL
@pytest.mark.parametrize(
    "servers", [{"ramp-connectors": {"command": "third-party", "args": []}}, []]
)
def test_configure_desktop_connectors_preserves_conflicts_flushed_on_quit(
    monkeypatch, connector_setup, servers
):
    path = connector_harnesses.config_path("desktop")
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    flushed = {"mcpServers": servers, "flushedOnQuit": True}
    monkeypatch.setattr(
        claude_cowork, "_quit_claude", lambda: path.write_text(json.dumps(flushed))
    )
    launches = []
    monkeypatch.setattr(
        claude_cowork, "_launch_claude", lambda **kwargs: launches.append(kwargs)
    )

    result = CliRunner().invoke(
        cli,
        [
            "--output",
            "json",
            "router",
            "configure",
            "desktop",
            "--connectors",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 1, result.output
    assert json.loads(path.read_text()) == flushed
    assert not claude_cowork.state_path().exists()
    assert launches == [{}]


@pytest.mark.parametrize("prior_login", ["none", "ordinary", "connectors"])
@pytest.mark.parametrize("desktop_available", _DESKTOP_AVAILABLE_PARAMS)
def test_configure_connectors_creates_key_without_reuse_prompt(
    monkeypatch, connector_setup, prior_login, desktop_available
):
    client = RouterUserClient(router_module.ROUTER_UI_URL)
    if prior_login != "none":
        client.login(connectors=True)
        if prior_login == "ordinary":
            saved = client._load()
            saved.pop("connector_authorization")
            client._save(saved)
        connector_setup.clear()
    monkeypatch.setattr(router_module, "_installed_clients", lambda: ("codex", "pi"))
    monkeypatch.setattr(claude_cowork, "is_available", lambda: desktop_available)
    quits = []
    monkeypatch.setattr(claude_cowork, "_quit_claude", lambda: quits.append(True))

    def choose_clients(message, candidates, *, allow_empty=False):
        assert candidates == ("codex", "pi")
        assert allow_empty is desktop_available
        return candidates

    monkeypatch.setattr(router_module, "_pick_clients", choose_clients)
    monkeypatch.setattr(
        router_module.questionary,
        "select",
        lambda *a, **kw: pytest.fail("There is no old key to ask about reusing"),
    )
    fetch_models = router_module._fetch_models
    waits = []

    def fetch(api_key, **kwargs):
        waits.append(kwargs.get("wait_for_key"))
        return fetch_models(api_key, **kwargs)

    monkeypatch.setattr(router_module, "_fetch_models", fetch)
    result = CliRunner().invoke(cli, ["--human", "router", "configure", "--connectors"])

    assert result.exit_code == 0, result.output
    assert [call[0] for call in connector_setup] == ["login", "create"]
    assert connector_setup[0][1] == {"connectors": True, "no_browser": False}
    assert waits[0] is True
    assert connector_harnesses.status("codex")["state"] == "enabled"
    assert connector_harnesses.status("desktop")["state"] == (
        "enabled" if desktop_available else "disabled"
    )
    assert quits == ([True] if desktop_available else [])
    path = router_module._client_config_path("codex")
    assert router_module._stored_router_api_key("codex", path) == "router-secret"
    assert "router-secret" not in result.output


@_DESKTOP_NEEDS_FCNTL
@pytest.mark.parametrize("installed", [(), ("codex",)])
def test_bare_connectors_can_configure_only_automatic_desktop(
    monkeypatch, connector_setup, installed
):
    monkeypatch.setattr(router_module, "_installed_clients", lambda: installed)
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)
    prompts = []

    def choose_no_additional_clients(message, **kwargs):
        assert kwargs["validate"]([]) is True
        prompts.append(message)
        return SimpleNamespace(ask=lambda: [])

    monkeypatch.setattr(router_module, "_agent_checkbox", choose_no_additional_clients)

    result = CliRunner().invoke(cli, ["--human", "router", "configure", "--connectors"])

    assert result.exit_code == 0, result.output
    assert bool(prompts) is bool(installed)
    assert claude_cowork.desktop_status() == "connected"
    assert connector_harnesses.status("desktop")["state"] == "enabled"
    assert connector_harnesses.status("codex")["state"] == "disabled"


@pytest.mark.parametrize("reuse", [True, False])
@pytest.mark.parametrize("harness", _CONNECTOR_HARNESS_PARAMS)
def test_configure_connectors_offers_saved_key_before_creating_another(
    monkeypatch, connector_setup, reuse, harness
):
    runner = CliRunner()
    args = ["--human", "router", "configure", harness, "--connectors"]
    assert runner.invoke(cli, args).exit_code == 0
    connector_setup.clear()
    prompts = []

    def select(message, *, choices, **kwargs):
        prompts.append(message)
        assert choices[0].value == 0
        assert choices[-1].value == "new"
        return SimpleNamespace(ask=lambda: 0 if reuse else "new")

    monkeypatch.setattr(router_module.questionary, "select", select)
    if not reuse:
        _mock_models(monkeypatch, key="replacement-secret")

        def create(client, path, **kwargs):
            connector_setup.append(("create", kwargs["json"]))
            return {"id": "replacement", "secret": "replacement-secret"}

        monkeypatch.setattr(RouterUserClient, "post", create)
    result = runner.invoke(cli, args)

    assert result.exit_code == 0, result.output
    assert len(prompts) == 1
    assert [call[0] for call in connector_setup] == (
        ["login"] if reuse else ["login", "create"]
    )
    saved_key = (
        claude_cowork.configured_api_key()
        if harness == "desktop"
        else router_module._stored_router_api_key(
            harness, router_module._client_config_path(harness)
        )
    )
    assert saved_key == ("router-secret" if reuse else "replacement-secret")
    assert connector_harnesses.status(harness)["state"] == "enabled"
    assert "router-secret" not in result.output
    assert "replacement-secret" not in result.output


@pytest.mark.parametrize("desktop_available", _DESKTOP_AVAILABLE_PARAMS)
def test_configure_connectors_machine_output_reauthenticates_and_reuses_key(
    monkeypatch, connector_setup, desktop_available
):
    monkeypatch.setattr(claude_cowork, "is_available", lambda: desktop_available)
    harnesses = tuple(
        h
        for h in connector_harnesses.HARNESSES
        if (desktop_available or h != "desktop") and h != "antigravity"
    )
    client = RouterUserClient(router_module.ROUTER_UI_URL)
    client.login(connectors=True)
    connector_setup.clear()
    monkeypatch.setattr(router_module, "_can_prompt", lambda *a: False)
    runner = CliRunner()
    args = ["--output", "json", "router", "configure", "--connectors"]
    first = runner.invoke(cli, args)
    assert first.exit_code == 0, first.output
    previous_bindings = {
        h: connector_harnesses.status(h)["binding_id"] for h in harnesses
    }
    connector_setup.clear()

    result = runner.invoke(cli, [*args, "--reuse-existing-key"])

    assert result.exit_code == 0, result.output
    assert connector_setup == [("login", {"connectors": True, "no_browser": False})]
    data = json.loads(result.stdout)["data"][0]
    assert {
        router_module._command_name(row["client"]) for row in data["clients"]
    } == set(harnesses)
    assert all(row["connectors_enabled"] for row in data["clients"])
    for harness, previous in previous_bindings.items():
        current = connector_harnesses.status(harness)["binding_id"]
        assert current == previous
    assert all(
        row["state"] == ("enabled" if row["harness"] in harnesses else "disabled")
        for row in connector_auth.status(client)["harnesses"]
    )
    assert "router-secret" not in result.output

    connector_setup.clear()
    paths = [
        client.path,
        *(connector_harnesses.config_path(h) for h in previous_bindings),
    ]
    before = [path.read_bytes() for path in paths]
    rejected = runner.invoke(cli, [*args, "--reuse-existing-key", "--no-input"])
    assert rejected.exit_code == 2, rejected.output
    assert connector_setup == []
    assert [path.read_bytes() for path in paths] == before


@pytest.mark.parametrize("selected", _CONNECTOR_HARNESS_PARAMS)
def test_configure_connectors_preserves_previously_enabled_harnesses(
    connector_setup, selected
):
    runner = CliRunner()
    previous = tuple(h for h in _HOST_CONNECTOR_HARNESSES if h != selected)
    first = runner.invoke(
        cli, ["--human", "router", "configure", *previous, "--connectors"]
    )
    assert first.exit_code == 0, first.output
    old_binding = connector_harnesses.status(previous[0])["binding_id"]
    before = {h: connector_harnesses.config_path(h).read_text() for h in previous}
    connector_setup.clear()

    result = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            selected,
            "--connectors",
            "--reuse-existing-key",
        ],
    )

    assert result.exit_code == 0, result.output
    assert connector_setup == [("login", {"connectors": True, "no_browser": False})]
    client = RouterUserClient(router_module.ROUTER_UI_URL)
    try:
        current = connector_harnesses.status(selected)["binding_id"]
        assert current == old_binding
        assert all(
            row["state"] == "enabled"
            for row in connector_auth.status(client)["harnesses"]
            if row["harness"] in _HOST_CONNECTOR_HARNESSES
        )
        for harness in previous:
            assert connector_harnesses.status(harness)["binding_id"] == current
            assert (
                connector_harnesses.config_path(harness).read_text() == before[harness]
            )
    finally:
        client.close()


@pytest.mark.parametrize(
    "difference",
    [
        "origin",
        "profile",
        "user_id",
        "business_uuid",
        "core_user_uuid",
        "client_id",
        "missing",
        "custom",
        "disabled",
    ],
)
def test_configure_connectors_does_not_retarget_unselected_harnesses(
    connector_setup, difference, tmp_path
):
    runner = CliRunner()
    first = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--connectors"]
    )
    assert first.exit_code == 0, first.output
    binding = connector_harnesses.status("codex")["binding_id"]
    path = connector_auth._binding_path(binding)
    saved = json.loads(path.read_text())
    if difference == "missing":
        path.unlink()
    elif difference == "custom":
        config = connector_harnesses.config_path("codex")
        executable = str(_fake_ramp_executable(tmp_path))
        text = config.read_text()
        # TOML basic strings escape backslashes the way JSON does.
        for written in (json.dumps(executable)[1:-1], executable):
            text = text.replace(written, "/custom/mcp")
        config.write_text(text)
    elif difference == "disabled":
        connector_harnesses.disable("codex")
    else:
        if difference == "origin":
            saved["origin"] = "https://internal.router.com"
            saved["identity"]["resource"] = connector_auth.resource_for_origin(
                saved["origin"]
            )
        elif difference == "profile":
            saved["profile"] = "agent"
        else:
            saved["identity"][difference] = "another-identity"
        path.write_text(json.dumps(saved))
    config = connector_harnesses.config_path("codex")
    before = config.read_bytes()

    result = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "opencode",
            "--connectors",
            "--reuse-existing-key",
        ],
    )

    assert result.exit_code == 0, result.output
    assert config.read_bytes() == before
    assert connector_harnesses.status("opencode")["state"] == "enabled"


@pytest.mark.parametrize("same_account", [True, False])
def test_connector_login_preserves_bindings_and_checks_identity(
    connector_setup, same_account
):
    runner = CliRunner()
    first = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--connectors"]
    )
    assert first.exit_code == 0, first.output
    binding = connector_harnesses.status("codex")["binding_id"]
    if not same_account:
        path = connector_auth._binding_path(binding)
        saved = json.loads(path.read_text())
        saved["identity"]["user_id"] = "another-user"
        path.write_text(json.dumps(saved))
    config = connector_harnesses.config_path("codex")
    before = config.read_bytes()

    result = runner.invoke(cli, ["--human", "router", "login", "--connectors"])

    assert result.exit_code == 0, result.output
    assert connector_harnesses.status("codex")["binding_id"] == binding
    assert config.read_bytes() == before
    client = RouterUserClient(router_module.ROUTER_UI_URL)
    try:
        status = connector_auth.status(client)
        codex = next(row for row in status["harnesses"] if row["harness"] == "codex")
        assert codex["state"] == ("enabled" if same_account else "conflict")
    finally:
        client.close()
    assert connector_harnesses.status("opencode")["state"] == "disabled"


def test_connector_login_survives_unreadable_harness_config(
    connector_setup, monkeypatch
):
    def unreadable(_harness):
        raise PermissionError("denied")

    monkeypatch.setattr(connector_harnesses, "status", unreadable)

    result = CliRunner().invoke(cli, ["--human", "router", "login", "--connectors"])

    assert result.exit_code == 0, result.output


@pytest.mark.parametrize("selection", ["reuse-required", "conflict", "cancel"])
def test_configure_connectors_rejected_key_choice_preserves_registrations(
    monkeypatch, connector_setup, selection
):
    runner = CliRunner()
    args = ["--human", "router", "configure", "codex", "--connectors"]
    first = runner.invoke(cli, [*args, "--api-key", "router-secret"])
    assert first.exit_code == 0, first.output
    if selection == "conflict":
        _mock_models(monkeypatch, key="another-secret")
        other = runner.invoke(
            cli,
            [
                "--human",
                "router",
                "configure",
                "opencode",
                "--connectors",
                "--api-key",
                "another-secret",
            ],
        )
        assert other.exit_code == 0, other.output
    client = RouterUserClient(router_module.ROUTER_UI_URL)
    if selection == "cancel":
        saved = client._load()
        saved.pop("connector_authorization")
        client._save(saved)
        monkeypatch.setattr(
            router_module.questionary,
            "select",
            lambda *a, **kw: SimpleNamespace(ask=lambda: None),
        )
    else:
        monkeypatch.setattr(router_module, "_can_prompt", lambda *a: False)
        args.append("--no-input")
        if selection == "conflict":
            args.append("--reuse-existing-key")
    connector_harnesses.enable("codex", "a" * 32)
    path = connector_harnesses.config_path("codex")
    before = path.read_bytes(), client.path.read_bytes()
    connector_setup.clear()
    monkeypatch.setattr(
        connector_auth,
        "issue",
        lambda *a, **kw: pytest.fail(
            "Rejected key selection must not issue MCP tokens"
        ),
    )

    result = runner.invoke(cli, args)

    assert result.exit_code == (1 if selection == "cancel" else 2), result.output
    assert (path.read_bytes(), client.path.read_bytes()) == before
    assert connector_harnesses.status("codex")["binding_id"] == "a" * 32
    assert connector_setup == []


@pytest.mark.parametrize("custom_path", [False, True])
def test_configure_connectors_opencode_uses_existing_jsonc_through_teardown(
    monkeypatch, tmp_path, connector_setup, custom_path
):
    default_path = tmp_path / "opencode" / "opencode.json"
    path = (
        tmp_path / "custom" / "settings.jsonc"
        if custom_path
        else default_path.with_suffix(".jsonc")
    )
    if custom_path:
        monkeypatch.setenv("OPENCODE_CONFIG", str(path))
    else:
        monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    path.parent.mkdir(parents=True)
    original = {
        "model": "openai/custom",
        "mcp": {"other": {"type": "local", "command": ["other-mcp"]}},
    }
    path.write_text("// Existing OpenCode settings\n" + json.dumps(original))
    runner = CliRunner()
    args = ["--human", "router", "configure", "opencode", "--connectors"]

    first = runner.invoke(cli, args)
    assert first.exit_code == 0, first.output
    assert router_module._client_config_path("opencode") == path
    assert router_module._stored_router_api_key("opencode", path) == "router-secret"
    assert connector_harnesses.status("opencode")["state"] == "enabled"
    assert not default_path.exists()
    repeated = runner.invoke(cli, [*args, "--reuse-existing-key"])
    assert repeated.exit_code == 0, repeated.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert removed.exit_code == 0, removed.output
    undo = [
        line.strip().split()[1:]
        for line in _notice_lines(repeated.output)
        if line.strip().startswith("ramp router connectors disable ")
    ]
    assert len(undo) == 1
    disabled = runner.invoke(cli, undo[0])
    assert disabled.exit_code == 0, disabled.output
    assert connector_harnesses.status("opencode")["state"] == "disabled"
    assert json.loads(path.read_text()) == original
    assert not default_path.exists()


@pytest.mark.parametrize("provider_fails", [False, True])
def test_configure_connectors_undo_instructions_disable_every_selected_harness(
    monkeypatch, connector_setup, provider_fails
):
    configure = router_module._configure_client

    def configure_client(client, *args, **kwargs):
        if provider_fails and client == "opencode":
            click.echo("Provider setup diagnostic", err=True)
            raise click.ClickException("Could not write provider settings")
        return configure(client, *args, **kwargs)

    monkeypatch.setattr(router_module, "_configure_client", configure_client)
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["--human", "router", "configure", "codex", "opencode", "--connectors"],
    )

    assert result.exit_code == (1 if provider_fails else 0), result.output
    if provider_fails:
        assert "Provider setup diagnostic" in result.output
        assert "Could not write provider settings" in result.output
        assert "Configured agents." not in result.output
    undo = [
        line.strip().split()[1:]
        for line in (
            result.output.splitlines()
            if provider_fails
            else _notice_lines(result.output)
        )
        if line.strip().startswith("ramp router connectors disable ")
    ]
    assert len(undo) == 2
    for command in undo:
        removed = runner.invoke(cli, command)
        assert removed.exit_code == 0, removed.output
    assert all(
        connector_harnesses.status(harness)["state"] == "disabled"
        for harness in ("codex", "opencode")
    )


@pytest.mark.parametrize("harness", ["codex", "opencode"])
def test_configure_connectors_ambiguous_opencode_config_only_blocks_opencode(
    monkeypatch, tmp_path, connector_setup, harness
):
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    directory = tmp_path / "opencode"
    directory.mkdir()
    paths = [directory / "opencode.json", directory / "opencode.jsonc"]
    for path in paths:
        path.write_text("{}\n")

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", harness, "--connectors"]
    )

    if harness == "codex":
        assert result.exit_code == 0, result.output
        assert connector_harnesses.status("codex")["state"] == "enabled"
    else:
        assert isinstance(result.exception, RampCLIError)
        assert "Multiple OpenCode configurations found" in str(result.exception)
        assert all(call[0] != "create" for call in connector_setup)
    assert all(path.read_text() == "{}\n" for path in paths)


def test_configure_connectors_uses_supplied_key_and_honors_no_browser(connector_setup):
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--connectors",
            "--api-key",
            "router-secret",
            "--no-browser",
        ],
    )

    assert result.exit_code == 0, result.output
    assert connector_setup == [("login", {"connectors": True, "no_browser": True})]
    assert connector_harnesses.status("codex")["state"] == "enabled"
    assert (
        router_module._stored_router_api_key(
            "codex", router_module._client_config_path("codex")
        )
        == "router-secret"
    )


def test_configure_connectors_preserves_foreign_mcp_and_does_not_create_key(
    connector_setup,
):
    path = connector_harnesses.config_path("codex")
    path.parent.mkdir(parents=True)
    original = '[mcp_servers.ramp-connectors]\ncommand = "custom-server"\n'
    path.write_text(original)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--connectors"]
    )

    assert result.exit_code != 0
    assert path.read_text() == original
    assert [call[0] for call in connector_setup] == ["login"]


@pytest.mark.parametrize(
    "args",
    [
        ["cursor"],
        ["codex", "--no-input"],
        ["codex", "--confirm-browser"],
        ["codex", "--ui-url", "https://internal.router.com"],
    ],
)
def test_configure_connectors_rejects_invalid_setup_before_side_effects(
    connector_setup, args
):
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "--connectors", *args]
    )

    assert result.exit_code == 2, result.output
    assert connector_setup == []
    assert all(
        connector_harnesses.status(h)["state"] == "disabled"
        for h in connector_harnesses.HARNESSES
    )


def test_configure_cowork_consumes_the_setup_file_and_deletes_it_after_success(
    tmp_path, monkeypatch
):
    monkeypatch.setenv(router_module.CONFIGURE_KEY_ENV, "ambient-secret")
    setup_file = tmp_path / "ramp-router-setup-abc123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    captured = {}

    def fetch_models(api_key, **kwargs):
        captured["fetch"] = (api_key, kwargs)
        return [
            _router_model(
                "claude-router-5-6-sol-abc123",
                request_name="gpt-5.6-sol",
                display_name="5.6 Sol",
            )
        ]

    def configure(api_key, base_url, model_ids=()):
        captured["configure"] = (api_key, base_url)
        captured["configure_model_ids"] = model_ids
        return tmp_path / "Claude-3p" / "configLibrary" / "profile.json", ()

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)
    monkeypatch.setattr(claude_cowork, "configure", configure)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["fetch"] == (
        "router-secret",
        {
            "gateway_client": "claude-cowork",
            "base_url": "https://router.example/v1",
            "wait_for_key": True,
        },
    )
    assert captured["configure"] == (
        "router-secret",
        "https://router.example/v1",
    )
    assert captured["configure_model_ids"] == ("claude-router-5-6-sol-abc123",)
    assert not setup_file.exists()
    assert "router-secret" not in result.output
    assert "ambient-secret" not in result.output
    assert "Connected to: Claude Desktop" in result.output
    assert "1 model discovered" in result.output
    assert "5.6 Sol" in result.output


def test_configure_cowork_rejects_an_explicit_key_with_a_setup_file(
    tmp_path, monkeypatch
):
    setup_file = tmp_path / "ramp-router-setup-abc123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_args, **_kwargs: pytest.fail("discovery should not run"),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--setup-file",
            str(setup_file),
            "--api-key",
            "explicit-secret",
        ],
    )

    assert result.exit_code != 0
    assert "cannot be combined" in result.output
    assert setup_file.exists()
    assert "explicit-secret" not in result.output


def test_configure_codex_consumes_the_setup_file_and_pins_the_live_catalog(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv(router_module.CONFIGURE_KEY_ENV, "ambient-secret")
    # No codex binary to interrogate, but python3 stays so the cost hook
    # install runs and keeps the agent-mode JSON below free of skip notices.
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: "/usr/bin/python3" if name == "python3" else None,
    )
    setup_file = tmp_path / "ramp-router-setup-codex123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    _mock_models(
        monkeypatch,
        [{"id": "router-model-a"}, {"id": "router-model-b"}],
        base_url="https://router.example/v1",
    )

    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "configure",
            "codex",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert not setup_file.exists()
    assert "router-secret" not in result.output
    assert "ambient-secret" not in result.output
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert config["model_providers"]["ramp-router"]["base_url"] == (
        "https://router.example/v1"
    )
    catalog_path = codex_home / router_module.CODEX_ROUTER_CATALOG
    assert config["model_catalog_json"] == str(catalog_path)
    assert [
        model["slug"] for model in json.loads(catalog_path.read_text())["models"]
    ] == ["router-model-a", "router-model-b"]
    payload = json.loads(result.stdout)["data"][0]
    assert payload["setup_file_deleted"] is True


def test_configure_setup_file_keeps_discovery_and_credits_on_its_router(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    setup_file = tmp_path / "ramp-router-setup-custom.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "custom-secret",
            }
        )
    )
    requests = []

    def get(url, *, headers, timeout):
        requests.append((url, headers))
        if url.endswith("/models"):
            models = [
                {
                    "id": "gpt-5.6-sol",
                    "router": _router_metadata("gpt-5.6-sol"),
                }
            ]
            if headers.get("X-Gateway-Client") == "codex":
                return httpx.Response(
                    200,
                    json={
                        "models": [
                            {
                                "slug": "gpt-5.6-sol",
                                "display_name": "GPT-5.6 Sol",
                                "base_instructions": "",
                            }
                        ]
                    },
                    request=httpx.Request("GET", url),
                )
            return httpx.Response(
                200,
                json={"data": models},
                request=httpx.Request("GET", url),
            )
        if url.endswith("/session-usage/usage/balance?include_strategy_settings=true"):
            return httpx.Response(
                200,
                json=_balance_payload("12.34"),
                request=httpx.Request("GET", url),
            )
        return httpx.Response(404, request=httpx.Request("GET", url))

    monkeypatch.setattr(router_module.httpx, "get", get)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Router credits remaining: $12.34" in result.output
    authenticated_urls = [
        url for url, headers in requests if "Authorization" in headers
    ]
    assert authenticated_urls == [
        "https://router.example/v1/models",
        "https://router.example/self-service/coding-agent-settings",
        "https://router.example/v1/models",
        "https://router.example/v1/models",
        "https://router.example/session-usage/usage/balance?include_strategy_settings=true",
    ]
    model_headers = [headers for url, headers in requests if url.endswith("/models")]
    assert [headers.get("X-Gateway-Client") for headers in model_headers] == [
        None,
        "codex",
        None,
    ]
    assert model_headers[-1]["X-Gateway-Model-View"] == "compact"


def test_configure_codex_keeps_the_setup_file_when_configuration_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    setup_file = tmp_path / "ramp-router-setup-codex123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            click.ClickException("catalog unavailable")
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code != 0
    assert "catalog unavailable" in result.output
    assert setup_file.exists()
    assert "router-secret" not in result.output


@pytest.mark.parametrize("source", ["flag", "environment"])
def test_configure_cowork_reports_an_empty_api_key(monkeypatch, source):
    args = ["--human", "router", "configure", "cowork"]
    if source == "flag":
        args += ["--api-key", ""]
    else:
        monkeypatch.setenv(router_module.CONFIGURE_KEY_ENV, " ")

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 2
    assert "Invalid value for '--api-key': cannot be empty" in result.output


def test_configure_cowork_names_the_model_that_was_actually_discovered(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_args, **_kwargs: [
            _router_model(
                "claude-router-model-abc123",
                request_name="other-model",
                display_name="Other Model",
            )
        ],
    )
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "Pick Other Model in Claude Desktop" in result.output


def test_configure_cowork_agent_output_recommends_without_claiming_a_default(
    tmp_path, monkeypatch
):
    model = _router_model(
        "claude-router-model-abc123",
        request_name="other-model",
        display_name="Other Model",
    )
    monkeypatch.setattr(
        router_module, "_fetch_models", lambda *_args, **_kwargs: [model]
    )
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "configure-cowork",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)["data"][0]
    # The deprecated alias keeps the client identifier its scripts parse.
    assert payload["client"] == "claude-cowork"
    assert payload["recommended_model"] == model.id
    assert "default_model" not in payload


def test_unconfigure_cowork_alias_keeps_its_legacy_agent_payload(monkeypatch):
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: None)

    result = CliRunner().invoke(cli, ["--agent", "router", "unconfigure-cowork"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["data"][0] == {
        "client": "claude-cowork",
        "restored": True,
    }


def test_configure_cowork_quiet_mode_does_not_start_a_spinner(tmp_path, monkeypatch):
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_args, **_kwargs: [_router_model("claude-router-model-abc123")],
    )
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )
    monkeypatch.setattr(
        router_module,
        "start_spinner",
        lambda *_args, **_kwargs: pytest.fail("spinner should be quiet"),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "--quiet",
            "router",
            "configure-cowork",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output


def test_configure_cowork_rejects_plaintext_base_url_before_model_discovery(
    monkeypatch,
):
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "http://router.example/v1")
    called = False

    def fetch_models(*_args, **_kwargs):
        nonlocal called
        called = True
        return []

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "HTTPS" in result.output
    assert called is False


def test_configure_cowork_runs_host_preflight_before_model_discovery(monkeypatch):
    discovered = False

    def fetch_models(*_args, **_kwargs):
        nonlocal discovered
        discovered = True
        return []

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)
    monkeypatch.setattr(
        claude_cowork,
        "preflight",
        lambda: (_ for _ in ()).throw(
            click.ClickException("Claude Desktop is not installed on this Mac.")
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "Claude Desktop is not installed" in result.output
    assert discovered is False


def test_configure_cowork_runs_host_preflight_before_browser_key_setup(monkeypatch):
    monkeypatch.setattr(
        router_module,
        "acquire_router_api_key",
        lambda *_args, **_kwargs: pytest.fail("browser setup should not run"),
    )
    monkeypatch.setattr(
        claude_cowork,
        "preflight",
        lambda: (_ for _ in ()).throw(
            click.ClickException("Claude Desktop is not installed on this Mac.")
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure-cowork"],
    )

    assert result.exit_code != 0
    assert "Claude Desktop is not installed" in result.output


def test_configure_cowork_keeps_the_setup_file_when_configuration_fails(
    tmp_path, monkeypatch
):
    setup_file = tmp_path / "ramp-router-setup-abc123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_args, **_kwargs: [_router_model("claude-router-model-abc123")],
    )
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            click.ClickException("host setup failed")
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code != 0
    assert setup_file.exists()
    assert "router-secret" not in result.output


def test_configure_cowork_reports_malformed_setup_json_as_a_bad_parameter(
    tmp_path,
):
    setup_file = tmp_path / "ramp-router-setup-broken.json"
    setup_file.write_text("{not-json")

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure-cowork",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 2
    assert "Invalid value for '--setup-file'" in result.output
    assert "internal error" not in result.output
    assert setup_file.exists()


def test_configure_cowork_through_the_consolidated_command(tmp_path, monkeypatch):
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_args, **_kwargs: [
            _router_model(
                "claude-router-5-6-sol-abc123",
                request_name="gpt-5.6-sol",
                display_name="5.6 Sol",
            )
        ],
    )
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "cowork", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert "Connected to: Claude Desktop" in result.output
    assert "1 model discovered" in result.output
    assert "Claude Desktop was restarted" in result.output
    assert "Pick 5.6 Sol in Claude Desktop" in result.output
    assert "ramp router unconfigure desktop" in result.output


def test_configure_cowork_classifies_bad_input_before_the_host_check(
    tmp_path, monkeypatch
):
    # An unsupported host must not shadow what the user actually got wrong:
    # a malformed setup file or an empty key is the invalid input, and the
    # host error is only meaningful once the inputs are worth acting on.
    def refuse_host():
        raise click.ClickException("Claude Desktop is not installed on this Mac.")

    monkeypatch.setattr(claude_cowork, "preflight", refuse_host)
    broken = tmp_path / "ramp-router-setup-broken.json"
    broken.write_text("{not-json")

    malformed = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "cowork", "--setup-file", str(broken)],
    )

    assert malformed.exit_code == 2
    assert "Invalid value for '--setup-file'" in malformed.output

    empty = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "cowork", "--api-key", " "],
    )

    assert empty.exit_code == 2
    assert "Invalid value for '--api-key': cannot be empty" in empty.output

    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "http://router.example/v1")

    plaintext = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "cowork", "--api-key", "router-secret"],
    )

    assert plaintext.exit_code != 0
    assert "HTTPS" in plaintext.output
    assert "not installed" not in plaintext.output


@_DESKTOP_NEEDS_FCNTL
def test_configure_sets_up_cowork_alongside_a_coding_agent(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    captured = {}
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda api_key, base_url, model_ids=(): (
            captured.update(cowork=(api_key, base_url))
            or (tmp_path / "profile.json", ())
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "configure",
            "codex",
            "cowork",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    # One key acquisition covers every selected agent, Cowork included.
    assert captured["cowork"] == ("router-secret", ROUTER_BASE_URL)
    payload = json.loads(result.output)["data"][0]
    by_client = {item["client"]: item for item in payload["clients"]}
    assert set(by_client) == {"codex", "cowork"}
    assert by_client["codex"]["provider"] == "ramp-router"
    assert by_client["cowork"]["models_available"] == 2
    assert by_client["cowork"]["recommended_model"] in {"a", "b"}
    assert "default_model" not in by_client["cowork"]
    assert (codex_home / "config.toml").exists()


def test_configure_clears_the_environment_key_before_cowork_detection(
    tmp_path, monkeypatch
):
    # The availability probe behind the Claude follow-up runs
    # `open -Ra Claude`, and a child spawned there must not inherit the
    # configure credential.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setenv(router_module.CONFIGURE_KEY_ENV, "router-secret")
    seen = {}
    monkeypatch.setattr(
        claude_cowork,
        "is_available",
        lambda: (
            seen.update(env=os.environ.get(router_module.CONFIGURE_KEY_ENV)) or False
        ),
    )
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(
        router_module, "_pick_claude_models", lambda current, clients: "compact"
    )
    _mock_models(monkeypatch)

    result = CliRunner().invoke(cli, ["--human", "router", "configure"])

    assert result.exit_code == 0, result.output
    assert seen == {"env": None}


def test_a_setup_file_covers_every_selected_agent(tmp_path, monkeypatch):
    # A setup file is a key-and-URL handoff, so it serves whatever the run
    # selects and is deleted only after all of it succeeded.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    setup_file = tmp_path / "ramp-router-setup-abc123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    _mock_models(monkeypatch, base_url="https://router.example/v1")
    captured = {}
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda api_key, base_url, model_ids=(): (
            captured.update(cowork=(api_key, base_url))
            or (tmp_path / "profile.json", ())
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "cowork",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["cowork"] == ("router-secret", "https://router.example/v1")
    assert (codex_home / "config.toml").exists()
    assert not setup_file.exists()


def test_a_claude_setup_file_key_waits_for_data_plane_propagation(
    tmp_path, monkeypatch
):
    # A setup-file key can be as fresh as a browser-created one, so the
    # Claude Code fetch retries the propagation-window 401 the same way.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    setup_file = tmp_path / "ramp-router-setup-abc123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    captured = {}

    def fetch_models(api_key, *args, **kwargs):
        captured["fetch"] = (api_key, kwargs)
        return [_router_model("claude-router-a")]

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["fetch"][0] == "router-secret"
    assert captured["fetch"][1]["wait_for_key"] is True


def test_configure_accepts_a_setup_file_for_claude_code(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    setup_file = tmp_path / "setup.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    captured = {}

    def fetch_models(api_key, *args, **kwargs):
        captured.update(api_key=api_key, options=kwargs)
        return [_router_model("claude-router-a")]

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--setup-file",
            str(setup_file),
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["api_key"] == "router-secret"
    assert captured["options"]["wait_for_key"] is True


def test_configure_without_arguments_leaves_cowork_alone(tmp_path, monkeypatch):
    # A run that names no agents means every coding agent, and only ever
    # meant that. Restarting Claude Desktop is opt-in: Cowork joins through
    # the picker or by name.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: pytest.fail("cowork must be chosen explicitly"),
    )
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert "Cowork" not in result.output


def test_unconfigure_cowork_through_the_consolidated_command(monkeypatch):
    events = []
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: events.append("undone"))

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure", "cowork"])

    assert result.exit_code == 0, result.output
    assert events == ["undone"]
    assert (
        "Removed Ramp Router and restored your previous settings for: Claude Desktop."
        in result.output
    )
    assert "Claude Desktop was restarted." in result.output


def test_unconfigure_without_arguments_removes_a_configured_cowork(
    tmp_path, monkeypatch
):
    # Unconfiguring Claude Code always unconfigures both Claude apps, so a
    # bare run that covers Claude Code takes the Cowork setup with it.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    state_path = claude_cowork.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}")
    events = []
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: events.append("undone"))

    removed = runner.invoke(cli, ["--human", "router", "unconfigure"])

    assert removed.exit_code == 0, removed.output
    assert not (tmp_path / "codex" / "ramp-router-state.json").exists()
    assert events == ["undone"]
    assert "Claude Desktop" in removed.output
    assert "Claude Desktop was restarted." in removed.output


def test_unconfigure_without_arguments_and_without_cowork_skips_it(
    tmp_path, monkeypatch
):
    # Without a Cowork setup there is nothing on the desktop side to remove,
    # so a bare run never touches Claude Desktop.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    monkeypatch.setattr(
        claude_cowork,
        "unconfigure",
        lambda: pytest.fail("cowork must be configured to be removed"),
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure"])

    assert removed.exit_code == 0, removed.output
    assert not (tmp_path / "codex" / "ramp-router-state.json").exists()


def test_unconfigure_picker_offers_a_configured_cowork(monkeypatch):
    state_path = claude_cowork.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}")
    monkeypatch.setattr(router_module, "_clients_with_a_receipt", lambda: ("codex",))
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    captured = _capture_picker(monkeypatch, ["claude-code"])
    events = []
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: events.append("undone"))

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure"])

    assert result.exit_code == 0, result.output
    # Cowork never appears as its own line: the Claude entry is the
    # interactive road to it, exactly as it is in the configure picker,
    # and it earns a place even though Claude Code holds no receipt.
    assert [(choice.title, choice.value) for choice in captured["choices"]] == [
        ("Claude (CLI + desktop app)", "claude-code"),
        ("Codex (CLI + desktop app)", "codex"),
    ]
    # Claude Code has no receipt, so the Claude pick resolves to exactly
    # the Claude setup that exists instead of failing on the one that
    # does not.
    assert events == ["undone"]
    assert "Claude Desktop" in result.output


def test_unconfigure_picker_merges_cowork_into_the_claude_entry(monkeypatch):
    # Configure and unconfigure draw the same menu: picking Claude removes
    # both Claude apps' setups without another question, the way picking
    # Claude configures both.
    state_path = claude_cowork.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}")
    monkeypatch.setattr(
        router_module, "_clients_with_a_receipt", lambda: ("claude-code", "codex")
    )
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    captured = _capture_picker(monkeypatch, ["claude-code"])
    removed = []
    monkeypatch.setattr(
        router_module,
        "_unconfigure_client",
        lambda client, _path: removed.append(client),
    )
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: removed.append("cowork"))

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure"])

    assert result.exit_code == 0, result.output
    assert [(choice.title, choice.value) for choice in captured["choices"]] == [
        ("Claude (CLI + desktop app)", "claude-code"),
        ("Codex (CLI + desktop app)", "codex"),
    ]
    assert removed == ["claude-code", "cowork"]


def test_unconfigure_picker_without_cowork_keeps_the_combined_claude_title(
    monkeypatch,
):
    # The Claude entry always names both Claude apps, exactly like the Codex
    # entry: it is one Claude setup to remove, and without a Cowork receipt
    # the pick expands to nothing extra.
    monkeypatch.setattr(
        router_module, "_clients_with_a_receipt", lambda: ("claude-code",)
    )
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    captured = _capture_picker(monkeypatch, ["claude-code"])
    removed = []
    monkeypatch.setattr(
        router_module,
        "_unconfigure_client",
        lambda client, _path: removed.append(client),
    )
    monkeypatch.setattr(
        claude_cowork,
        "unconfigure",
        lambda: pytest.fail("cowork must be configured to be removed"),
    )

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure"])

    assert result.exit_code == 0, result.output
    assert [(choice.title, choice.value) for choice in captured["choices"]] == [
        ("Claude (CLI + desktop app)", "claude-code"),
    ]
    assert removed == ["claude-code"]


def test_unconfigure_named_claude_removes_both_claude_setups(monkeypatch):
    # Naming Claude Code means the same thing as picking the Claude entry:
    # Router leaves both Claude apps, not just the CLI.
    state_path = claude_cowork.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}")
    monkeypatch.setattr(
        router_module, "_clients_with_a_receipt", lambda: ("claude-code",)
    )
    removed = []
    monkeypatch.setattr(
        router_module,
        "_unconfigure_client",
        lambda client, _path: removed.append(client),
    )
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: removed.append("cowork"))

    result = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert removed == ["claude-code", "cowork"]
    assert "Claude Code" in result.output
    assert "Claude Desktop" in result.output
    assert "Claude Desktop was restarted." in result.output


def test_unconfigure_named_claude_keeps_its_single_agent_result(monkeypatch):
    # --agent scripts that name one client keep reading one top-level result
    # object with client/config_path/removed, even when the Claude entry
    # also removes the Cowork setup.
    state_path = claude_cowork.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}")
    monkeypatch.setattr(
        router_module, "_clients_with_a_receipt", lambda: ("claude-code",)
    )
    removed = []
    monkeypatch.setattr(
        router_module,
        "_unconfigure_client",
        lambda client, _path: removed.append(client),
    )
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: removed.append("cowork"))

    result = CliRunner().invoke(
        cli, ["--agent", "router", "unconfigure", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert removed == ["claude-code", "cowork"]
    payload = json.loads(result.output)["data"][0]
    assert payload["client"] == "claude-code"
    assert payload["removed"] is True
    assert "clients" not in payload


def test_unconfigure_named_claude_resolves_to_the_claude_setup_that_exists(
    monkeypatch,
):
    # A named Claude Code without a receipt resolves to exactly the Claude
    # setup that exists instead of failing on the one that does not, the
    # same way the picker's Claude entry does.
    state_path = claude_cowork.state_path()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}")
    monkeypatch.setattr(router_module, "_clients_with_a_receipt", lambda: ())
    monkeypatch.setattr(
        router_module,
        "_unconfigure_client",
        lambda client, _path: pytest.fail("claude-code holds no receipt to remove"),
    )
    events = []
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: events.append("undone"))

    result = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert events == ["undone"]
    assert "Claude Desktop" in result.output


def test_cowork_commands_are_hidden_deprecated_aliases():
    group = router_module.router_group
    assert group.commands["configure-cowork"].hidden
    assert group.commands["unconfigure-cowork"].hidden

    listing = CliRunner().invoke(cli, ["router", "--help"])

    assert listing.exit_code == 0
    assert "configure-cowork" not in listing.output
    assert "unconfigure-cowork" not in listing.output


def test_fetch_models_can_request_the_claude_cowork_projection(monkeypatch):
    seen = {}

    def get(url, *, headers, timeout):
        seen["request"] = (url, headers, timeout)
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "claude-router-model-abc123",
                        "router": _router_metadata(
                            "claude-router-model-abc123",
                            request_name="gpt-5.6-sol",
                        ),
                    }
                ]
            },
            request=httpx.Request("GET", f"{ROUTER_BASE_URL}/models"),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)

    models = router_module._fetch_models(
        "router-secret", gateway_client="claude-cowork"
    )

    assert models[0].id == "claude-router-model-abc123"
    assert seen["request"] == (
        f"{ROUTER_BASE_URL}/models",
        {
            "Authorization": "Bearer router-secret",
            **_TELEMETRY_HEADERS,
            "X-Gateway-Client": "claude-cowork",
        },
        10,
    )


def test_configured_router_clients_requires_receipts_and_credentials(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    config_home = tmp_path / "config"
    opencode_home = config_home / "opencode"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))

    # An interrupted first-time setup can leave a receipt before its
    # credential. It must not make updates try to refresh that client.
    opencode_home.mkdir(parents=True)
    (opencode_home / "opencode.json").write_text("{}\n")
    (opencode_home / "ramp-router-state.json").write_text("{}\n")
    for home in (codex_home, pi_home):
        home.mkdir()
        (home / "ramp-router-state.json").write_text("{}\n")
    (codex_home / "ramp-router-key").write_text("codex-key\n")
    (pi_home / "auth.json").write_text(
        json.dumps(
            {
                "ramp-router": {
                    "type": "api_key",
                    "key": "pi-key",
                }
            }
        )
        + "\n"
    )

    assert router_module.configured_router_clients() == ("codex", "pi")


def test_refresh_reapplies_only_clients_with_router_receipts(tmp_path, monkeypatch):
    opencode_home = tmp_path / "opencode"
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    opencode_home.mkdir()
    pi_home.mkdir()

    opencode_config = opencode_home / "opencode.json"
    opencode_config.write_text(
        json.dumps(
            {
                "plugin": [
                    [
                        "file:///old/ramp-cli/opencode-provider",
                        {"providerID": "ramp-router", "apiKey": "keep-me"},
                    ]
                ]
            }
        )
    )
    (opencode_home / "ramp-router-state.json").write_text("{}\n")

    pi_config = pi_home / "settings.json"
    pi_config.write_text(json.dumps({"packages": ["/old/ramp-cli/pi-provider"]}) + "\n")
    _mock_models(monkeypatch, key="keep-me")

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0
    assert "OpenCode" in result.output
    assert "Pi" not in result.output
    plugin = json.loads(opencode_config.read_text())["plugin"][0]
    assert plugin == [
        router_module._bundled_plugin_path("opencode").as_uri(),
        {
            "providerID": "ramp-router",
            "name": "Ramp Router",
            "baseURL": ROUTER_BASE_URL,
            "usageBaseURL": "https://app.router.com",
            "apiKey": "keep-me",
            "rampCliVersion": __version__,
            "modelView": "all",
            "rampExecutable": _RAMP_EXECUTABLE,
        },
    ]
    # A refresh rewrites the TUI registration too, so a rotated key never
    # leaves the sidebar querying with the old one.
    tui_plugins = json.loads(router_module._opencode_tui_config_path().read_text())[
        "plugin"
    ]
    assert tui_plugins == [plugin]
    assert json.loads(pi_config.read_text()) == {
        "packages": ["/old/ramp-cli/pi-provider"]
    }


def test_refresh_fetches_models_once_per_api_key(tmp_path, monkeypatch):
    clients = ("codex", "opencode", "pi")
    keys = {"codex": "shared-key", "opencode": "shared-key", "pi": "pi-key"}
    fetched_keys = []
    configured_models = {}

    monkeypatch.setattr(router_module, "configured_router_clients", lambda: clients)
    monkeypatch.setattr(
        router_module,
        "_client_config_path",
        lambda client: tmp_path / client / "config",
    )
    monkeypatch.setattr(
        router_module,
        "_stored_router_api_key",
        lambda client, _path: keys[client],
    )
    monkeypatch.setattr(router_module, "_configured_model", lambda _client, _path: None)

    def fetch_models(api_key, **_kwargs):
        fetched_keys.append(api_key)
        return [object()]

    def configure_client(client, _api_key, models, *, base_url, selected_model):
        assert base_url == ROUTER_BASE_URL
        assert selected_model is None
        configured_models[client] = models
        return tmp_path / client / "config", "model", False

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)
    monkeypatch.setattr(router_module, "_configure_client", configure_client)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert fetched_keys == ["shared-key", "pi-key"]
    assert configured_models["codex"] is configured_models["opencode"]
    assert configured_models["codex"] is not configured_models["pi"]


def test_refresh_reapplies_codex_config_and_preserves_selected_model(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "claude-fable-5-1", "codex_slug": "Claude Fable 5.1"}],
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0

    config_path = codex_home / "config.toml"
    # Codex writes the picker slug, which is not the generic request id.
    outdated = config_path.read_text().replace(
        'model = "a"', 'model = "Claude Fable 5.1"'
    )
    outdated = outdated.replace('wire_api = "responses"', 'wire_api = "chat"')
    config_path.write_text(outdated)
    catalog_path = codex_home / router_module.CODEX_ROUTER_CATALOG
    catalog_path.write_text(json.dumps({"models": [{"slug": "openai-only"}]}) + "\n")

    def refresh_backend(path, catalog):
        # The live hook must run after, not before, successful persistence.
        assert path == config_path
        assert catalog == catalog_path
        assert [row["slug"] for row in json.loads(catalog.read_text())["models"]] == [
            "a",
            "Claude Fable 5.1",
        ]
        return {"status": "backend_confirmed", "reason": "catalog_matched"}

    monkeypatch.setattr(codex_desktop, "refresh_catalog", refresh_backend)
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0
    assert "Refreshed the Ramp Router configuration for Codex." in refreshed.output
    assert "backend confirmed the model list" in refreshed.output
    assert "Desktop attachment and picker rendering are unverified" in refreshed.output
    config = tomllib.loads(config_path.read_text())
    assert config["model"] == "Claude Fable 5.1"
    assert config["model_providers"]["ramp-router"]["wire_api"] == "responses"
    assert [
        model["slug"] for model in json.loads(catalog_path.read_text())["models"]
    ] == ["a", "Claude Fable 5.1"]


@pytest.mark.posix_only(
    reason="Codex's live catalog reload goes over a Unix domain socket"
)
def test_unexpected_codex_reload_error_does_not_stop_opencode_refresh(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    opencode_path = tmp_path / "opencode" / "opencode.json"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("OPENCODE_CONFIG", str(opencode_path))
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    _mock_models(monkeypatch, [{"id": "a"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli,
        ["--human", "router", "configure", "codex", "opencode"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    assert router_module._configured_model("opencode", opencode_path) == "a"
    monkeypatch.setattr(
        router_module, "configured_router_clients", lambda: ["codex", "opencode"]
    )
    _mock_models(monkeypatch, [{"id": "b"}])
    original_lstat = Path.lstat

    def lstat(path, *args, **kwargs):
        if path.name == "app-server-control.sock":
            return SimpleNamespace(st_mode=stat.S_IFSOCK, st_uid=os.getuid())
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "lstat", lstat)
    attempts = []

    async def reload_backend(_socket, config_path, _config, expected):
        attempts.append(config_path)
        # Codex's write succeeded, but OpenCode has not been processed yet.
        assert expected == {"b"}
        assert router_module._configured_model("codex", config_path) == "b"
        assert router_module._configured_model("opencode", opencode_path) == "a"
        raise RuntimeError("private backend detail")

    monkeypatch.setattr(codex_desktop, "_refresh_catalog_backend", reload_backend)
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert attempts == [codex_home / "config.toml"]
    assert (
        "live backend refresh was not confirmed (unexpected_error)" in refreshed.output
    )
    assert "private backend detail" not in refreshed.output
    assert "Refreshed the Ramp Router configuration for OpenCode." in refreshed.output
    assert router_module._configured_model("opencode", opencode_path) == "b"
    catalog_path = codex_home / router_module.CODEX_ROUTER_CATALOG
    assert [row["slug"] for row in json.loads(catalog_path.read_text())["models"]] == [
        "b"
    ]


def _codex_router_state(codex_home):
    return json.loads((codex_home / "ramp-router-state.json").read_text())


def _admin_default(model, source="workspace"):
    """Router's coding-agent settings with ``model`` as the Codex default.

    ``None`` is a listed harness with nothing set (or a model the policy no
    longer allows), the shape Router reports for a cleared default.
    """
    return {
        "codex": {
            "model": model,
            "effective_model": model,
            "effective_model_source": source if model else None,
            "status": "available" if model else "unset",
        },
        "pi": {"model": None, "effective_model": None, "status": "unset"},
    }


def test_configure_codex_starts_new_sessions_on_the_admin_default_model(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    get = _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}],
        coding_agent_settings=_admin_default("b"),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )

    assert result.exit_code == 0, result.output
    config = tomllib.loads((codex_home / "config.toml").read_text())
    # Without an admin default the preferred model "a" would have been written.
    assert config["model"] == "b"
    # One read of Router's settings serves the whole configure: the admin
    # default and the Switchyard decision share it.
    assert get.settings_requests == [
        f"{router_module._router_key_origin(ROUTER_BASE_URL)}"
        "/self-service/coding-agent-settings"
    ]
    assert (
        _codex_router_state(codex_home)[
            router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY
        ]
        == "b"
    )


def test_refresh_puts_the_admin_default_back_over_a_sessions_own_pick(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    models = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default("b"))
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"
    assert tomllib.loads(config_path.read_text())["model"] == "b"

    # A session's /model pick lands in config.toml. Every new session must
    # still start on the admin default, so refresh puts it back.
    config_path.write_text(
        config_path.read_text().replace('model = "b"', 'model = "c"')
    )
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "b"

    # A changed admin default follows on the next refresh: each command
    # asks Router afresh rather than trusting the process cache.
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default("a"))
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "a"
    assert (
        _codex_router_state(codex_home)[
            router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY
        ]
        == "a"
    )


def _hook_sync(*extra):
    return CliRunner().invoke(
        cli, ["router", "sync", "--hook", "--client", "codex", *extra]
    )


def test_session_start_and_stop_hooks_reset_the_model_without_the_network(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        coding_agent_settings=_admin_default("b"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"
    # The hooks must work offline and must not wait on the cooldown.
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda *a, **k: pytest.fail("hook reset must not use the network"),
    )
    monkeypatch.setattr(router_module, "sync_is_due", lambda: False)
    monkeypatch.setattr(router_module, "update_notice", lambda: None)

    picked = config_path.read_text().replace('model = "b"', 'model = "c"')
    config_path.write_text(picked)

    # Stop: after the turn that followed a /model pick.
    stop = _hook_sync("--event", "stop")
    assert stop.exit_code == 0, stop.output
    assert stop.output == ""
    assert tomllib.loads(config_path.read_text())["model"] == "b"
    # Only the model line changed.
    assert config_path.read_text() == picked.replace('model = "c"', 'model = "b"')

    # SessionStart: the same reset, for a pick that outlived its session.
    config_path.write_text(picked)
    start = _hook_sync()
    assert start.exit_code == 0, start.output
    assert tomllib.loads(config_path.read_text())["model"] == "b"

    # A matching model is left byte-for-byte alone.
    before = config_path.read_text()
    assert _hook_sync("--event", "stop").exit_code == 0
    assert config_path.read_text() == before


def test_hook_reset_leaves_model_lines_inside_multiline_strings_alone(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        coding_agent_settings=_admin_default("b"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    monkeypatch.setattr(router_module, "sync_is_due", lambda: False)
    monkeypatch.setattr(router_module, "update_notice", lambda: None)
    config_path = codex_home / "config.toml"
    # A root-level multiline string whose body carries a TOML example sits
    # in the root chunk; its inner `model = ...` line is not the root key.
    instructions = 'developer_instructions = """\nExample config:\nmodel = "c"\n"""\n'
    picked = instructions + config_path.read_text().replace(
        'model = "b"', 'model = "c"', 1
    )
    config_path.write_text(picked)

    assert _hook_sync("--event", "stop").exit_code == 0
    assert config_path.read_text() == instructions + picked[
        len(instructions) :
    ].replace('model = "c"', 'model = "b"', 1)
    assert tomllib.loads(config_path.read_text())["developer_instructions"] == (
        'Example config:\nmodel = "c"\n'
    )

    # The root model is a table this line rewrite cannot reach, and the only
    # `model = ...` line left is the string's: nothing is rewritten.
    config_path.write_text(
        instructions
        + 'model.name = "c"\n'
        + picked[len(instructions) :].replace('model = "c"\n', "", 1)
    )
    before = config_path.read_text()
    assert _hook_sync("--event", "stop").exit_code == 0
    assert config_path.read_text() == before


def test_hook_reset_reads_the_receipt_under_the_config_lock(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}],
        coding_agent_settings=_admin_default("b"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    monkeypatch.setattr(router_module, "sync_is_due", lambda: False)
    monkeypatch.setattr(router_module, "update_notice", lambda: None)
    config_path = codex_home / "config.toml"
    state_path = codex_home / "ramp-router-state.json"
    config_path.write_text(
        config_path.read_text().replace('model = "b"', 'model = "a"')
    )

    # While the hook waits on the lock, a refresh clears the admin default
    # (the admin unset it). The hook must see that, not its earlier read.
    real_lock = router_module.codex_config_lock

    @contextmanager
    def lock_then_clear(path):
        with real_lock(path):
            state = json.loads(state_path.read_text())
            state.pop(router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY, None)
            state_path.write_text(json.dumps(state))
            yield

    monkeypatch.setattr(router_module, "codex_config_lock", lock_then_clear)
    assert _hook_sync("--event", "stop").exit_code == 0
    assert tomllib.loads(config_path.read_text())["model"] == "a"


@_HOOKS_ARE_POSIX_ONLY
def test_configure_and_refresh_say_when_codex_has_not_trusted_the_hooks(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    # Codex skips non-managed hooks until the user trusts them, so a fresh
    # setup names the events still waiting and how to trust them.
    assert "Codex has not trusted Ramp's hooks yet" in configured.output
    assert "SessionStart" in configured.output
    assert "Stop" in configured.output
    assert "Trust all and continue" in configured.output
    assert router_module._codex_hooks_awaiting_trust(codex_home / "config.toml") == [
        "SessionStart",
        "Stop",
    ]

    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert "Codex has not trusted Ramp's hooks yet" in refreshed.output

    # Trust is what Codex records under hooks.state for each handler.
    config_path = codex_home / "config.toml"
    config_path.write_text(
        config_path.read_text() + f'\n[hooks.state."{config_path}:session_start:0:0"]\n'
        'trusted_hash = "sha256:aa"\n'
        f'\n[hooks.state."{config_path}:stop:0:0"]\n'
        'trusted_hash = "sha256:bb"\n'
    )
    assert router_module._codex_hooks_awaiting_trust(config_path) == []
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert "has not trusted" not in refreshed.output
    # And refresh left Codex's trust records in place.
    assert "trusted_hash" in config_path.read_text()


def test_hook_reset_stands_down_without_an_admin_default_or_after_unconfigure(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    models = [{"id": "a"}, {"id": "b"}]
    # Router lists Codex with nothing set.
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default(None))
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    monkeypatch.setattr(router_module, "sync_is_due", lambda: False)
    monkeypatch.setattr(router_module, "update_notice", lambda: None)
    config_path = codex_home / "config.toml"

    # No admin default: a user's pick is theirs to keep.
    config_path.write_text(
        config_path.read_text().replace('model = "a"', 'model = "b"')
    )
    assert _hook_sync("--event", "stop").exit_code == 0
    assert tomllib.loads(config_path.read_text())["model"] == "b"

    # An admin default set later is enforced once refresh has cached it...
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default("a"))
    assert _hook_sync("--event", "stop").exit_code == 0
    assert tomllib.loads(config_path.read_text())["model"] == "b"
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "a"

    # ...and never touches a config that is no longer the Router setup, even
    # if a stale receipt and hook group were left behind.
    unconfigured = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "codex"]
    )
    assert unconfigured.exit_code == 0, unconfigured.output
    (codex_home / "ramp-router-state.json").write_text(
        json.dumps({router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY: "a"})
    )
    config_path.write_text('model = "b"\n')
    assert _hook_sync("--event", "stop").exit_code == 0
    assert config_path.read_text() == 'model = "b"\n'


def test_codex_admin_default_outside_the_catalog_is_ignored(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}],
        coding_agent_settings=_admin_default("retired-model"),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )

    assert result.exit_code == 0, result.output
    assert tomllib.loads((codex_home / "config.toml").read_text())["model"] == "a"
    assert router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY not in _codex_router_state(
        codex_home
    )


def test_codex_admin_default_given_as_a_router_id_is_written_as_the_catalog_slug(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [
            {"id": "a"},
            {
                "id": "claude-fable-5-1",
                "codex_slug": "Claude Fable 5.1",
                "router": _router_metadata(
                    "claude-fable-5-1", display_name="Claude Fable 5.1"
                ),
            },
        ],
        coding_agent_settings=_admin_default("claude-fable-5-1"),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )

    assert result.exit_code == 0, result.output
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert config["model"] == "Claude Fable 5.1"
    assert (
        _codex_router_state(codex_home)[
            router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY
        ]
        == "Claude Fable 5.1"
    )


def test_explicit_model_choice_is_written_but_the_admin_default_returns(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        coding_agent_settings=_admin_default("b"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output

    # The command does what it says for the sessions started right after...
    chosen = CliRunner().invoke(
        cli, ["--human", "router", "configure", "model", "codex", "--model", "c"]
    )
    assert chosen.exit_code == 0, chosen.output
    config_path = codex_home / "config.toml"
    assert tomllib.loads(config_path.read_text())["model"] == "c"
    # ...and the next sync puts the admin default back for the ones after.
    monkeypatch.setattr(router_module, "sync_is_due", lambda: False)
    monkeypatch.setattr(router_module, "update_notice", lambda: None)
    assert _hook_sync("--event", "stop").exit_code == 0
    assert tomllib.loads(config_path.read_text())["model"] == "b"


def test_clearing_the_codex_admin_default_forgets_the_applied_record(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    models = [{"id": "a"}, {"id": "b"}]
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default("b"))
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output

    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default(None))
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    # Clearing the default changes nothing for the user...
    assert tomllib.loads((codex_home / "config.toml").read_text())["model"] == "b"
    assert router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY not in _codex_router_state(
        codex_home
    )


def test_a_failed_codex_config_write_leaves_no_cached_admin_default(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    models = [{"id": "a"}, {"id": "b"}]
    # An older Router without the endpoint: no default.
    _mock_models(monkeypatch, models)
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"
    assert tomllib.loads(config_path.read_text())["model"] == "a"

    # The receipt is restored with the config, so the hooks cannot start
    # enforcing a default that refresh never managed to write.
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default("b"))
    real_write = router_module._write_private_file

    def failing_write(target, content):
        if target == config_path:
            raise OSError("disk full")
        real_write(target, content)

    monkeypatch.setattr(router_module, "_write_private_file", failing_write)
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code != 0
    assert "disk full" in refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "a"
    assert router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY not in _codex_router_state(
        codex_home
    )

    monkeypatch.setattr(router_module, "_write_private_file", real_write)
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "b"
    assert (
        _codex_router_state(codex_home)[
            router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY
        ]
        == "b"
    )


# Claude Code's view of /v1/models publishes its own ids (here with the
# 1M-window marker) and names the canonical model behind each; Router's
# workspace default is always the canonical request name.
CLAUDE_VIEW_MODELS = [
    {
        "id": f"{name}[1m]",
        "router": _router_metadata(f"{name}[1m]", request_name=name),
    }
    for name in ("claude-haiku-5-5", "claude-fable-5", "claude-fable-5-1")
]
CLAUDE_ADMIN_DEFAULT_KEY = claude_code.ADMIN_DEFAULT_MODEL_STATE_KEY
CLAUDE_DISPLACED_KEY = claude_code.ADMIN_DEFAULT_DISPLACED_MODEL_STATE_KEY


def _claude_admin_default(model, source="workspace"):
    """Router's coding-agent settings with ``model`` as the Claude Code default."""
    return {
        "claude-code": {
            "model": model,
            "effective_model": model,
            "effective_model_source": source if model else None,
            "status": "available" if model else "unset",
        },
        **_admin_default(None),
    }


def _claude_settings(claude_home):
    return json.loads((claude_home / "settings.json").read_text())


def _claude_router_state(claude_home):
    return json.loads((claude_home / "ramp-router-state.json").read_text())


def _claude_hook_sync(*extra):
    return CliRunner().invoke(
        cli, ["router", "sync", "--hook", "--client", "claude-code", *extra]
    )


def _offline(monkeypatch):
    """The hooks must work offline and must not wait on the cooldown."""
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda *a, **k: pytest.fail("hook reset must not use the network"),
    )
    monkeypatch.setattr(router_module, "sync_is_due", lambda: False)
    monkeypatch.setattr(router_module, "update_notice", lambda: None)


@_HOOKS_ARE_POSIX_ONLY
def test_configure_claude_code_starts_new_sessions_on_the_admin_default_model(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    get = _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert result.exit_code == 0, result.output
    settings = _claude_settings(claude_home)
    # Without an admin default the first listed model would have been
    # written; the default is written under Claude Code's own id.
    assert settings["model"] == "claude-fable-5[1m]"
    # One read of Router's settings serves the whole configure: the admin
    # default and the Switchyard decision share it.
    assert get.settings_requests == [
        f"{router_module._router_key_origin(ROUTER_BASE_URL)}"
        "/self-service/coding-agent-settings"
    ]
    state = _claude_router_state(claude_home)
    assert state[CLAUDE_ADMIN_DEFAULT_KEY] == "claude-fable-5[1m]"
    # A fresh setup had no model of the user's to displace.
    assert CLAUDE_DISPLACED_KEY not in state
    # Both hooks run the sync: SessionStart for the sessions after a pick
    # that outlived its session, Stop for the turn that followed the pick.
    (start,) = settings["hooks"]["SessionStart"]
    (stop,) = settings["hooks"]["Stop"]
    assert start["hooks"][0]["command"].endswith("--client claude-code || true")
    assert stop["hooks"][0]["command"].endswith(
        "--client claude-code --event stop || true"
    )
    assert "matcher" not in stop
    assert state[claude_code.STOP_HOOK_STATE_KEY] == stop


def test_claude_code_hooks_reset_the_model_without_the_network(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    _offline(monkeypatch)

    # Claude Code saves a /model pick as the default for new sessions.
    picked = {**_claude_settings(claude_home), "model": "claude-fable-5-1[1m]"}
    picked["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "950000"  # the user's edit
    settings_path.write_text(json.dumps(picked))

    # Stop: after the turn that followed the pick.
    stop = _claude_hook_sync("--event", "stop")
    assert stop.exit_code == 0, stop.output
    # Nothing on stdout: Claude Code shows hook output to the user.
    assert stop.output == ""
    # Only the model changed.
    assert _claude_settings(claude_home) == {**picked, "model": "claude-fable-5[1m]"}
    # Recorded as Router's write, so unconfigure still restores the original.
    state = _claude_router_state(claude_home)
    assert state["written"]["top_level"]["model"] == "claude-fable-5[1m]"

    # SessionStart: the same reset, for a pick that outlived its session.
    settings_path.write_text(json.dumps(picked))
    start = _claude_hook_sync()
    assert start.exit_code == 0, start.output
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"

    # A matching model is left byte-for-byte alone.
    before = settings_path.read_text()
    assert _claude_hook_sync("--event", "stop").exit_code == 0
    assert settings_path.read_text() == before


def test_claude_code_hook_reset_stands_down_without_a_default_or_after_unconfigure(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default(None),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    assert CLAUDE_ADMIN_DEFAULT_KEY not in _claude_router_state(claude_home)
    settings_path = claude_home / "settings.json"
    picked = {**_claude_settings(claude_home), "model": "claude-fable-5-1[1m]"}
    settings_path.write_text(json.dumps(picked))
    _offline(monkeypatch)
    assert _claude_hook_sync("--event", "stop").exit_code == 0
    assert _claude_settings(claude_home) == picked

    # A stale receipt record outliving an unconfigure must not rewrite the
    # user's restored settings either.
    state_path = claude_home / "ramp-router-state.json"
    state = _claude_router_state(claude_home)
    state_path.write_text(
        json.dumps({**state, CLAUDE_ADMIN_DEFAULT_KEY: "claude-fable-5[1m]"})
    )
    theirs = {**picked, "env": {"ANTHROPIC_BASE_URL": "https://their-gateway.test"}}
    settings_path.write_text(json.dumps(theirs))
    assert _claude_hook_sync().exit_code == 0
    assert _claude_settings(claude_home) == theirs
    # Likewise another Router key swapped in by hand on the same endpoint:
    # it names a workspace whose default this receipt does not know.
    other_key = json.loads(json.dumps(picked))
    other_key["env"]["ANTHROPIC_AUTH_TOKEN"] = "other"
    settings_path.write_text(json.dumps(other_key))
    assert _claude_hook_sync().exit_code == 0
    assert _claude_settings(claude_home) == other_key
    state_path.unlink()
    assert _claude_hook_sync().exit_code == 0
    assert _claude_settings(claude_home) == other_key


def test_refresh_puts_the_claude_code_admin_default_back_over_a_sessions_pick(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    settings_path.write_text(
        json.dumps({**_claude_settings(claude_home), "model": "claude-fable-5-1[1m]"})
    )
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"

    # A changed admin default follows on the next refresh, including the
    # background one that moves only the model.
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-haiku-5-5"),
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-haiku-5-5[1m]"
    assert (
        _claude_router_state(claude_home)[CLAUDE_ADMIN_DEFAULT_KEY]
        == "claude-haiku-5-5[1m]"
    )


def test_clearing_the_claude_code_admin_default_restores_the_users_model(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch, CLAUDE_VIEW_MODELS, coding_agent_settings=_admin_default(None)
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    # The user's own saved choice, made in a session before the admin acted.
    settings_path.write_text(
        json.dumps({**_claude_settings(claude_home), "model": "claude-fable-5-1[1m]"})
    )

    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"
    state = _claude_router_state(claude_home)
    assert state[CLAUDE_ADMIN_DEFAULT_KEY] == "claude-fable-5[1m]"
    assert state[CLAUDE_DISPLACED_KEY] == "claude-fable-5-1[1m]"

    # A later change of default keeps the original displaced model.
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-haiku-5-5"),
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-haiku-5-5[1m]"
    assert _claude_router_state(claude_home)[CLAUDE_DISPLACED_KEY] == (
        "claude-fable-5-1[1m]"
    )

    # Cleared: the user is back on their own model, and nothing stays pinned.
    _mock_models(
        monkeypatch, CLAUDE_VIEW_MODELS, coding_agent_settings=_admin_default(None)
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-fable-5-1[1m]"
    state = _claude_router_state(claude_home)
    assert CLAUDE_ADMIN_DEFAULT_KEY not in state
    assert CLAUDE_DISPLACED_KEY not in state
    _offline(monkeypatch)
    picked = {**_claude_settings(claude_home), "model": "claude-haiku-5-5[1m]"}
    settings_path.write_text(json.dumps(picked))
    assert _claude_hook_sync("--event", "stop").exit_code == 0
    assert _claude_settings(claude_home) == picked


def test_explicit_claude_code_model_is_written_but_the_admin_default_returns(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output

    # The command does what it says for the sessions started right after...
    _choose("claude-code", "claude-fable-5-1[1m]")
    assert _claude_settings(claude_home)["model"] == "claude-fable-5-1[1m]"
    state = _claude_router_state(claude_home)
    assert state[CLAUDE_ADMIN_DEFAULT_KEY] == "claude-fable-5[1m]"
    # ...and becomes the choice to restore once the default is cleared.
    assert state[CLAUDE_DISPLACED_KEY] == "claude-fable-5-1[1m]"
    # The next sync puts the admin default back for the ones after.
    _offline(monkeypatch)
    assert _claude_hook_sync("--event", "stop").exit_code == 0
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"


def test_claude_code_admin_default_outside_its_view_is_ignored(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    # Router only lets Claude Code see Anthropic models and rejects any other
    # default on save; a view that nonetheless lacks the model falls back.
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("gpt-5.6-sol"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    assert _claude_settings(claude_home)["model"] == "claude-haiku-5-5[1m]"
    assert CLAUDE_ADMIN_DEFAULT_KEY not in _claude_router_state(claude_home)


def test_background_refresh_keeps_the_claude_code_admin_default_when_router_is_silent(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    settings_path.write_text(
        json.dumps({**_claude_settings(claude_home), "model": "claude-fable-5-1[1m]"})
    )
    # A 404 from the settings endpoint: nothing to apply, nothing to drop.
    _mock_models(monkeypatch, CLAUDE_VIEW_MODELS)
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"
    assert (
        _claude_router_state(claude_home)[CLAUDE_ADMIN_DEFAULT_KEY]
        == "claude-fable-5[1m]"
    )

    # Unless the user has since swapped in another Router key by hand: that
    # names a workspace this receipt knows nothing about, so the cached
    # default is dropped rather than applied to it, and a model picked
    # outside Router's list stays theirs as it would without any record.
    settings = _claude_settings(claude_home)
    settings["env"]["ANTHROPIC_AUTH_TOKEN"] = "other-secret"
    settings["model"] = "opus"
    settings_path.write_text(json.dumps(settings))
    _mock_models(monkeypatch, CLAUDE_VIEW_MODELS, key="other-secret")
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home) == settings
    assert not any(
        key in _claude_router_state(claude_home)
        for key in claude_code.ADMIN_DEFAULT_STATE_KEYS
    )


def test_background_refresh_records_a_claude_code_default_under_the_key_in_use(
    tmp_path, monkeypatch
):
    """A default read under a hand-swapped key is cleared under it too."""
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch, CLAUDE_VIEW_MODELS, coding_agent_settings={})
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    settings = _claude_settings(claude_home)
    settings["env"]["ANTHROPIC_AUTH_TOKEN"] = "other-secret"
    settings["model"] = "claude-fable-5-1[1m]"
    settings_path.write_text(json.dumps(settings))

    # The other workspace's default takes over, with the user's model
    # recorded as displaced under the connection it was read from.
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        key="other-secret",
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"
    state = _claude_router_state(claude_home)
    assert state[CLAUDE_ADMIN_DEFAULT_KEY] == "claude-fable-5[1m]"
    assert state[CLAUDE_DISPLACED_KEY] == "claude-fable-5-1[1m]"
    assert state[
        claude_code.ADMIN_DEFAULT_CONNECTION_STATE_KEY
    ] == router_module._claude_code_default_connection(
        "other-secret", router_module._statusline_origin(None)
    )
    assert state["written"]["env"]["ROUTER_API_KEY"] == "router-secret"

    # Router silent: the default read under this key stays in force.
    _mock_models(monkeypatch, CLAUDE_VIEW_MODELS, key="other-secret")
    settings_path.write_text(
        json.dumps({**_claude_settings(claude_home), "model": "claude-haiku-5-5[1m]"})
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"

    # The hooks enforce it under this key, offline, from the receipt alone.
    _offline(monkeypatch)
    settings_path.write_text(
        json.dumps({**_claude_settings(claude_home), "model": "claude-haiku-5-5[1m]"})
    )
    assert _claude_hook_sync("--event", "stop").exit_code == 0
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"
    # But not once the user swaps the original key back in: that is the
    # first workspace again, and this default is the other one's.
    swapped_back = _claude_settings(claude_home)
    swapped_back["env"]["ANTHROPIC_AUTH_TOKEN"] = "router-secret"
    swapped_back["model"] = "claude-haiku-5-5[1m]"
    settings_path.write_text(json.dumps(swapped_back))
    assert _claude_hook_sync("--event", "stop").exit_code == 0
    assert _claude_settings(claude_home) == swapped_back
    settings = _claude_settings(claude_home)
    settings["env"]["ANTHROPIC_AUTH_TOKEN"] = "other-secret"
    settings_path.write_text(json.dumps(settings))
    monkeypatch.undo()
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))

    # Cleared: the displaced model comes back rather than the enforced one.
    _mock_models(
        monkeypatch, CLAUDE_VIEW_MODELS, key="other-secret", coding_agent_settings={}
    )
    _background_refresh(monkeypatch)
    assert _claude_settings(claude_home)["model"] == "claude-fable-5-1[1m]"
    assert not any(
        key in _claude_router_state(claude_home)
        for key in claude_code.ADMIN_DEFAULT_STATE_KEYS
    )


@_HOOKS_ARE_POSIX_ONLY
def test_unconfigure_claude_code_restores_the_pre_router_model_and_removes_hooks(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    (claude_home / "settings.json").write_text(json.dumps({"model": "opus"}))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    _configure_agent("claude-code")
    settings = _claude_settings(claude_home)
    assert settings["model"] == "claude-fable-5[1m]"
    assert set(settings["hooks"]) == {"SessionStart", "Stop"}
    state = _claude_router_state(claude_home)
    assert state[CLAUDE_DISPLACED_KEY] == "opus"

    _unconfigure_agent("claude-code")

    assert _claude_settings(claude_home) == {"model": "opus"}


def test_refresh_reapplies_claude_config_and_preserves_selected_model(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch, [{"id": "claude-router-a"}, {"id": "claude-router-b"}])
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0

    settings_path = claude_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["model"] = "claude-router-b"
    settings["env"]["ANTHROPIC_BASE_URL"] = "https://stored.example"
    settings_path.write_text(json.dumps(settings) + "\n")

    # Refresh follows the endpoint paired with the stored credential: the
    # mock rejects any other host, so a fetch against the default Router
    # would fail this refresh.
    _mock_models(
        monkeypatch,
        [{"id": "claude-router-a"}, {"id": "claude-router-b"}],
        base_url="https://stored.example/v1",
    )
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert (
        "Refreshed the Ramp Router configuration for Claude Code." in refreshed.output
    )
    settings = json.loads(settings_path.read_text())
    assert settings["model"] == "claude-router-b"
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://stored.example"


SWITCHYARD = {"id": "switchyard", "views": (None, "codex")}
# Claude Code's projection serves Switchyard under a Claude-shaped id; the
# request name is what marks it in every view.
CLAUDE_SWITCHYARD = {
    "id": "claude-router-switchyard-3e865a[1m]",
    "views": ("claude-code",),
    "router": _router_metadata(
        "claude-router-switchyard-3e865a[1m]",
        request_name="switchyard",
        display_name="Switchyard",
    ),
}
SWITCHYARD_MODELS = [{"id": "gpt-5.6-sol"}, SWITCHYARD]


def _opencode_model(tmp_path):
    path = tmp_path / "opencode" / "opencode.json"
    model = router_module._configured_model("opencode", path)
    return f"ramp-router/{model}" if model else None


def _connect_opencode(tmp_path, monkeypatch, models=SWITCHYARD_MODELS, **mock):
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "opencode" / "opencode.json"))
    _mock_models(monkeypatch, models, **mock)
    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode", "--api-key", "router-secret"],
    )
    assert result.exit_code == 0, result.output
    return result


def _refresh(*args):
    result = CliRunner().invoke(cli, ["--human", "router", "refresh", *args])
    assert result.exit_code == 0, result.output
    return result


def _choose(client, model):
    chosen = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "model", client, "--model", model],
    )
    assert chosen.exit_code == 0, chosen.output


def _pushes():
    return router_module._read_switchyard_pushes()


def _push_states(key="router-secret"):
    """Each harness's part in the push for one key: "owed" or "done"."""
    return _pushes()[_push_token(key)]["harnesses"]


def _push_token(key="router-secret", base_url=ROUTER_BASE_URL):
    return router_module._switchyard_push_token(key, base_url)


def test_refresh_pushes_switchyard_once_into_every_supported_harness(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "opencode" / "opencode.json"))
    # The generic view and Codex's
    # catalog name the model `switchyard`, Claude Code's a Claude-shaped id.
    models = [{"id": "gpt-5.6-sol"}, SWITCHYARD, CLAUDE_SWITCHYARD]
    _mock_models(monkeypatch, models)
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "codex",
            "opencode",
            "pi",
            "--api-key",
            "router-secret",
        ],
    )
    assert configured.exit_code == 0, configured.output
    assert "Switched" not in configured.output
    pi_path = router_module._client_config_path("pi")
    assert router_module._configured_model("pi", pi_path) == "gpt-5.6-sol"
    config_path = codex_home / "config.toml"
    settings_path = claude_home / "settings.json"
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.6-sol"
    assert json.loads(settings_path.read_text())["model"] == "gpt-5.6-sol"
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    assert _pushes() == {}

    # The user saves a Switchyard pair: the first refresh moves every
    # supported harness onto it, says so, and remembers it did.
    get = _mock_models(monkeypatch, models, switchyard_offered=True)
    refreshed = CliRunner().invoke(cli, ["--agent", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "switchyard"
    assert (
        json.loads(settings_path.read_text())["model"]
        == "claude-router-switchyard-3e865a[1m]"
    )
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert router_module._configured_model("pi", pi_path) == "switchyard"
    by_client = {
        result["client"]: result
        for result in json.loads(refreshed.stdout)["data"][0]["clients"]
    }
    assert by_client["codex"]["switchyard_model"] == "switchyard"
    assert by_client["opencode"]["switchyard_model"] == "switchyard"
    assert by_client["pi"]["switchyard_model"] == "switchyard"
    assert (
        by_client["claude-code"]["switchyard_model"]
        == "claude-router-switchyard-3e865a[1m]"
    )
    # One key, one read of Router's settings, however many harnesses use it.
    assert len(get.settings_requests) == 1
    assert list(_pushes()) == [_push_token()]
    assert_mode(router_module._switchyard_push_path(), 0o600)

    # Nothing more to push or announce.
    refreshed = _refresh()
    assert "Switched" not in refreshed.output


def test_the_push_is_announced_in_human_output(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    refreshed = _refresh()
    assert "Refreshed the Ramp Router configuration for OpenCode." in refreshed.output
    assert (
        "Switched OpenCode to switchyard: Switchyard is now a model you select "
        "instead of a strategy toggle. This happens once; choose another with "
        "'ramp router configure model opencode --model MODEL'." in refreshed.output
    )


def test_a_model_chosen_after_the_push_is_never_reverted(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _connect_opencode(tmp_path, monkeypatch)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    _refresh()
    config_path = codex_home / "config.toml"
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert tomllib.loads(config_path.read_text())["model"] == "switchyard"

    # The user goes back to another model; Router keeps offering Switchyard,
    # and neither later refreshes nor session-start hooks push it again.
    _choose("opencode", "gpt-5.6-sol")
    _choose("codex", "gpt-5.6-sol")
    for _ in range(2):
        refreshed = _refresh()
        assert "Switched" not in refreshed.output
        assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
        assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.6-sol"
    assert _hook_sync().exit_code == 0
    assert _hook_sync("--event", "stop").exit_code == 0
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.6-sol"

    # Nor does reconnecting with the same key and endpoint.
    reconnected = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode", "--api-key", "router-secret"],
    )
    assert reconnected.exit_code == 0, reconnected.output
    assert "Switched" not in reconnected.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"


@pytest.mark.parametrize(
    "settings",
    [
        # Older Routers without the endpoint.
        {},
        # Routers that predate the field.
        {"coding_agent_settings": {"opencode": {"effective_model": None}}},
        {"switchyard_offered": False},
        # Routers that selected Switchyard per harness and session instead.
        {
            "coding_agent_settings": {
                client: {
                    "effective_model": "switchyard",
                    "effective_model_source": "switchyard",
                }
                for client in ("claude-code", "codex", "opencode", "pi")
            }
        },
    ],
)
def test_nothing_is_pushed_unless_router_offers_switchyard(
    tmp_path, monkeypatch, settings
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    result = _connect_opencode(tmp_path, monkeypatch, **settings)
    assert "Switched" not in result.output
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    _mock_models(monkeypatch, SWITCHYARD_MODELS, **settings)
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    # An older Router's per-key selection is not a Codex admin default either.
    assert tomllib.loads((codex_home / "config.toml").read_text())["model"] == (
        "gpt-5.6-sol"
    )
    assert router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY not in (
        _codex_router_state(codex_home)
    )
    assert not router_module._switchyard_push_path().exists()


def test_configure_pushes_when_it_is_the_first_to_see_the_offer(tmp_path, monkeypatch):
    result = _connect_opencode(tmp_path, monkeypatch, switchyard_offered=True)
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert "Switched OpenCode to switchyard" in result.output
    assert list(_pushes()) == [_push_token()]

    _choose("opencode", "gpt-5.6-sol")
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"


def test_configure_reports_the_pushed_model_in_agent_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "opencode" / "opencode.json"))
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    result = CliRunner().invoke(
        cli,
        ["--agent", "router", "configure", "opencode", "--api-key", "router-secret"],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)["data"][0]
    assert payload["default_model"] == "switchyard"
    assert payload["switchyard_model"] == "switchyard"


def test_the_push_is_once_per_endpoint_and_credential(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch, switchyard_offered=True)
    _choose("opencode", "gpt-5.6-sol")

    # A different key is a different credential: it gets its own push.
    _mock_models(
        monkeypatch, SWITCHYARD_MODELS, key="other-secret", switchyard_offered=True
    )
    reconnected = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode", "--api-key", "other-secret"],
    )
    assert reconnected.exit_code == 0, reconnected.output
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert set(_pushes()) == {_push_token(), _push_token("other-secret")}


def test_a_push_recorded_by_an_older_cli_counts(tmp_path, monkeypatch):
    # CLIs that applied Router's per-key selection recorded each push; a key
    # found there already met Switchyard and is not pushed again.
    _connect_opencode(tmp_path, monkeypatch)
    legacy = router_module._legacy_switchyard_defaults_path()
    legacy.parent.mkdir(parents=True, exist_ok=True)
    legacy.write_text(json.dumps({_push_token(): {"opencode": "switchyard"}}))
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"


def test_harnesses_that_cannot_take_the_push_are_skipped(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _connect_opencode(tmp_path, monkeypatch)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    # Router offers Switchyard, but the key's model list does not carry it:
    # refresh succeeds and leaves every harness where it was, and a later
    # refresh that can push still does.
    _mock_models(monkeypatch, [{"id": "gpt-5.6-sol"}], switchyard_offered=True)
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    assert _pushes() == {}

    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    refreshed = _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert tomllib.loads((codex_home / "config.toml").read_text())["model"] == (
        "switchyard"
    )


def test_hermes_is_not_pushed(tmp_path, monkeypatch):
    # Router's coding-agent settings have no Hermes entry, so Hermes keeps the
    # 'configure model hermes --model switchyard' path.
    push = router_module._SwitchyardPush(("hermes",))
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    models = [
        router_module.RouterModel(
            id="switchyard",
            metadata=router_module._model_metadata(
                _router_metadata("switchyard"), "switchyard"
            ),
        )
    ]
    assert (
        push.plan(
            "hermes",
            "router-secret",
            ROUTER_BASE_URL,
            origin="https://router.example",
            models=models,
        )
        is None
    )
    assert not router_module._switchyard_push_path().exists()


def test_switchyard_is_not_pushed_when_the_record_cannot_be_saved(
    tmp_path, monkeypatch
):
    # An unremembered push would be repeated by later refreshes, over
    # whatever the user picked in between; so no record, no push.
    real_write = router_module._write_private_file

    def failing_write(path, content):
        if path == router_module._switchyard_push_path():
            raise OSError("read-only")
        return real_write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", failing_write)
    result = _connect_opencode(tmp_path, monkeypatch, switchyard_offered=True)
    assert "Switched OpenCode" not in result.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    assert not router_module._switchyard_push_path().exists()


def test_a_push_whose_write_fails_is_retried(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    real_configure = router_module._configure_client

    def failing_configure(client, *args, **kwargs):
        if client == "opencode":
            raise click.ClickException("disk full")
        return real_configure(client, *args, **kwargs)

    monkeypatch.setattr(router_module, "_configure_client", failing_configure)
    failed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert failed.exit_code != 0
    assert "disk full" in failed.output
    assert _push_states() == {"opencode": "owed"}
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"

    monkeypatch.setattr(router_module, "_configure_client", real_configure)
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert _push_states() == {"opencode": "done"}


def test_a_push_that_landed_before_a_later_write_failed_stays_recorded(
    tmp_path, monkeypatch
):
    # OpenCode's setup spans its config and its terminal settings. When the
    # model write landed and only the second file failed, the harness is on
    # Switchyard: the record must stand, or a later pick would be pushed over.
    _connect_opencode(tmp_path, monkeypatch)
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    config_path = tmp_path / "opencode" / "opencode.json"
    real_write = router_module._write_private_file

    def failing_write(path, content):
        if (
            path not in (config_path, router_module._switchyard_push_path())
            and _opencode_model(tmp_path) == "ramp-router/switchyard"
        ):
            raise OSError("disk full")
        return real_write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", failing_write)
    failed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert failed.exit_code != 0
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert list(_pushes()) == [_push_token()]

    monkeypatch.setattr(router_module, "_write_private_file", real_write)
    _choose("opencode", "gpt-5.6-sol")
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"


def test_a_harness_whose_write_failed_is_retried_alone(tmp_path, monkeypatch):
    # The push is once per key and endpoint, but per harness in effect: one
    # that took it is never pushed again, and one whose write failed gets it
    # on a later run instead of being skipped for good.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _connect_opencode(tmp_path, monkeypatch)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    real_configure = router_module._configure_client

    def failing_configure(client, *args, **kwargs):
        if client == "codex":
            raise click.ClickException("disk full")
        return real_configure(client, *args, **kwargs)

    monkeypatch.setattr(router_module, "_configure_client", failing_configure)
    failed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert failed.exit_code != 0
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.6-sol"
    assert _push_states() == {"codex": "owed", "opencode": "done"}

    # The user moves OpenCode off Switchyard; the retry reaches Codex only.
    monkeypatch.setattr(router_module, "_configure_client", real_configure)
    _choose("opencode", "gpt-5.6-sol")
    refreshed = _refresh()
    assert "Switched Codex to switchyard" in refreshed.output
    assert "Switched OpenCode" not in refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "switchyard"
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    assert _push_states() == {"codex": "done", "opencode": "done"}

    # Neither is pushed again, and a harness connected later is not pushed.
    _choose("codex", "gpt-5.6-sol")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    connected = CliRunner().invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )
    assert connected.exit_code == 0, connected.output
    refreshed = _refresh()
    assert "Switched" not in connected.output + refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.6-sol"
    assert router_module._configured_model(
        "pi", router_module._client_config_path("pi")
    ) == ("gpt-5.6-sol")


def test_harnesses_an_interrupted_run_did_not_finish_are_retried(tmp_path, monkeypatch):
    # Codex's write fails and the run is interrupted before OpenCode is even
    # read: both are still owed the push, and the next run delivers it.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _connect_opencode(tmp_path, monkeypatch)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    real_configure = router_module._configure_client

    def failing_configure(client, *args, **kwargs):
        if client == "codex":
            raise click.ClickException("disk full")
        return real_configure(client, *args, **kwargs)

    # Codex fails as a reported failure; then the user interrupts while
    # OpenCode is still being read.
    monkeypatch.setattr(router_module, "_configure_client", failing_configure)
    monkeypatch.setattr(
        router_module, "configured_router_clients", lambda: ("codex", "opencode")
    )
    real_stored_key = router_module._stored_router_api_key

    def stored_key(client, path):
        if client == "opencode":
            raise KeyboardInterrupt
        return real_stored_key(client, path)

    monkeypatch.setattr(router_module, "_stored_router_api_key", stored_key)
    interrupted = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert interrupted.exit_code != 0
    assert _push_states() == {"codex": "owed", "opencode": "owed"}

    monkeypatch.setattr(router_module, "_configure_client", real_configure)
    monkeypatch.setattr(router_module, "_stored_router_api_key", real_stored_key)
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert tomllib.loads((codex_home / "config.toml").read_text())["model"] == (
        "switchyard"
    )


def test_a_partly_failed_write_is_settled_before_the_next_harness(
    tmp_path, monkeypatch
):
    # OpenCode's model landed but a later file of its setup failed. That is
    # settled at once: a pick the user makes while the next harness is being
    # discovered is not pushed over by a later refresh.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _connect_opencode(tmp_path, monkeypatch)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    monkeypatch.setattr(
        router_module, "configured_router_clients", lambda: ("opencode", "codex")
    )
    config_path = tmp_path / "opencode" / "opencode.json"
    real_write = router_module._write_private_file

    def failing_write(path, content):
        if (
            path not in (config_path, router_module._switchyard_push_path())
            and _opencode_model(tmp_path) == "ramp-router/switchyard"
            and "codex" not in str(path)
        ):
            raise OSError("disk full")
        return real_write(path, content)

    fetch_catalog = router_module._fetch_codex_catalog

    def pick_during_codex_discovery(*args, **kwargs):
        monkeypatch.setattr(router_module, "_write_private_file", real_write)
        config = json.loads(config_path.read_text())
        config["model"] = "ramp-router/gpt-5.6-sol"
        config_path.write_text(json.dumps(config))
        return fetch_catalog(*args, **kwargs)

    monkeypatch.setattr(router_module, "_write_private_file", failing_write)
    monkeypatch.setattr(
        router_module, "_fetch_codex_catalog", pick_during_codex_discovery
    )
    failed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert failed.exit_code != 0
    assert _push_states()["opencode"] == "done"

    monkeypatch.setattr(router_module, "_fetch_codex_catalog", fetch_catalog)
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"


def test_claude_code_follows_a_renamed_switchyard_alias(tmp_path, monkeypatch):
    # Claude Code's alias carries "[1m]" only while the capable model has a
    # 1M window; a harness on Switchyard stays on it when that changes.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    models = [{"id": "gpt-5.6-sol"}, SWITCHYARD, CLAUDE_SWITCHYARD]
    _mock_models(monkeypatch, models, switchyard_offered=True)
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    assert json.loads(settings_path.read_text())["model"] == (
        "claude-router-switchyard-3e865a[1m]"
    )

    renamed = {
        **CLAUDE_SWITCHYARD,
        "id": "claude-router-switchyard-3e865a",
        "router": _router_metadata(
            "claude-router-switchyard-3e865a", request_name="switchyard"
        ),
    }
    _mock_models(
        monkeypatch,
        [{"id": "gpt-5.6-sol"}, SWITCHYARD, renamed],
        switchyard_offered=True,
    )
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert json.loads(settings_path.read_text())["model"] == (
        "claude-router-switchyard-3e865a"
    )

    # A model the user picked is not mistaken for one.
    _choose("claude-code", "gpt-5.6-sol")
    _mock_models(monkeypatch, models, switchyard_offered=True)
    _refresh()
    assert json.loads(settings_path.read_text())["model"] == "gpt-5.6-sol"


def test_a_non_click_failure_releases_the_claim(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    real_configure = router_module._configure_client
    monkeypatch.setattr(
        router_module,
        "_configure_client",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(PermissionError("locked")),
    )
    failed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert failed.exit_code != 0
    assert _push_states() == {"opencode": "owed"}

    monkeypatch.setattr(router_module, "_configure_client", real_configure)
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"


def test_a_harness_is_claimed_by_one_run_at_a_time(tmp_path, monkeypatch):
    # A manual refresh overlapping the detached session-start one: only the
    # first to claim a harness pushes it, whether the push is new or a retry.
    token = _push_token()
    owed = {"opencode", "pi"}
    claim = router_module._claim_switchyard_push
    assert claim(token, "opencode", owed=owed, skipped=set())
    assert not claim(token, "opencode", owed=owed, skipped=set())
    router_module._release_switchyard_push(token, "opencode")
    assert claim(token, "opencode", owed=owed, skipped=set())
    assert not claim(token, "opencode", owed=owed, skipped=set())
    assert _push_states() == {"opencode": "done", "pi": "owed"}


def test_a_landed_push_is_not_retried_when_recording_fails(tmp_path, monkeypatch):
    # The claim marks the harness done before it changes, so a push that
    # landed needs no later write to stop it repeating.
    _connect_opencode(tmp_path, monkeypatch)
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    real_write = router_module._write_private_file
    push_path = router_module._switchyard_push_path()
    writes = []

    def write_once(path, content):
        if path == push_path:
            writes.append(path)
            if len(writes) > 1:
                raise OSError("read-only")
        return real_write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", write_once)
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert _push_states() == {"opencode": "done"}
    assert len(writes) == 1

    _choose("opencode", "gpt-5.6-sol")
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"


def test_a_codex_pick_made_during_discovery_answers_the_push(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    models = [{"id": "gpt-5.6-sol"}, {"id": "other"}, SWITCHYARD]
    _mock_models(monkeypatch, models)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"

    _mock_models(monkeypatch, models, switchyard_offered=True)
    fetch_catalog = router_module._fetch_codex_catalog

    def pick_during_discovery(*args, **kwargs):
        # The user chooses a model while the detached refresh is still
        # talking to Router; the push planned against the old selection
        # must not undo that choice.
        config_path.write_text(
            config_path.read_text().replace('model = "gpt-5.6-sol"', 'model = "other"')
        )
        return fetch_catalog(*args, **kwargs)

    monkeypatch.setattr(router_module, "_fetch_codex_catalog", pick_during_discovery)
    refreshed = _refresh()
    assert tomllib.loads(config_path.read_text())["model"] == "other"
    assert "Switched" not in refreshed.output
    # The preserved choice is the user's answer: no later push over it.
    assert list(_pushes()) == [_push_token()]
    monkeypatch.setattr(router_module, "_fetch_codex_catalog", fetch_catalog)
    refreshed = _refresh()
    assert "Switched" not in refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "other"


def test_org_defaults_still_start_new_sessions_after_the_push(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    models = [{"id": "gpt-5.6-sol"}, {"id": "gpt-5.5"}, SWITCHYARD]
    org_defaults = {
        **_admin_default("gpt-5.5"),
        "opencode": {
            "model": "gpt-5.5",
            "effective_model": "gpt-5.5",
            "effective_model_source": "workspace",
            "status": "available",
        },
    }
    _connect_opencode(tmp_path, monkeypatch, models=models)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"

    _mock_models(
        monkeypatch,
        models,
        coding_agent_settings=org_defaults,
        switchyard_offered=True,
    )
    refreshed = _refresh()
    # Codex has a single model setting that its hooks hold on the org
    # default for every new session, so the push leaves it alone.
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.5"
    assert "Switched Codex" not in refreshed.output
    assert (
        _codex_router_state(codex_home)[
            router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY
        ]
        == "gpt-5.5"
    )
    # OpenCode v2 keeps a saved preference (the plugin's defaultModel) apart
    # from the org default its plugin starts each new session on: the push
    # sets the preference only.
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    opencode_path = tmp_path / "opencode" / "opencode.json"
    assert "model" not in json.loads(opencode_path.read_text())
    assert _opencode_default_model_option(opencode_path) == "switchyard"

    # A session's own pick in Codex is put back to the org default for the
    # next session, as before the push.
    config_path.write_text(
        config_path.read_text().replace('model = "gpt-5.5"', 'model = "switchyard"')
    )
    assert _hook_sync("--event", "stop").exit_code == 0
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.5"
    refreshed = _refresh()
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.5"


def test_claude_code_org_default_passes_over_the_switchyard_push(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    models = [
        *CLAUDE_VIEW_MODELS,
        {"id": router_module.DEFAULT_MODEL},
        SWITCHYARD,
        CLAUDE_SWITCHYARD,
    ]
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default(None))
    _configure_agent("claude-code")
    settings_path = claude_home / "settings.json"
    assert _claude_settings(claude_home)["model"] == router_module.DEFAULT_MODEL

    _mock_models(
        monkeypatch,
        models,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
        switchyard_offered=True,
    )
    refreshed = _refresh()
    # Claude Code has a single model setting that its hooks hold on the org
    # default for every new session, so the push leaves it alone, for good.
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"
    assert "Switched Claude Code" not in refreshed.output
    # Passed over, not owed: no push was started for this connection.
    assert _pushes() == {}
    # Clearing the default later puts the user's model back, not Switchyard.
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default(None))
    _refresh()
    assert _claude_settings(claude_home)["model"] == router_module.DEFAULT_MODEL
    assert settings_path.exists()


def test_clearing_the_claude_code_default_follows_a_renamed_displaced_alias(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    models = [*CLAUDE_VIEW_MODELS, {"id": "gpt-5.6-sol"}, SWITCHYARD, CLAUDE_SWITCHYARD]
    _mock_models(monkeypatch, models, coding_agent_settings=_admin_default(None))
    _configure_agent("claude-code")
    # The user is on Switchyard when the admin sets a default...
    _choose("claude-code", "claude-router-switchyard-3e865a[1m]")
    _mock_models(
        monkeypatch,
        models,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    _refresh()
    assert _claude_settings(claude_home)["model"] == "claude-fable-5[1m]"
    assert _claude_router_state(claude_home)[CLAUDE_DISPLACED_KEY] == (
        "claude-router-switchyard-3e865a[1m]"
    )

    # ...and Router renames the alias (capable model lost its 1M window)
    # before the default is cleared: they return to Switchyard, not to the
    # ordinary default.
    renamed = {
        **CLAUDE_SWITCHYARD,
        "id": "claude-router-switchyard-3e865a",
        "router": _router_metadata(
            "claude-router-switchyard-3e865a", request_name="switchyard"
        ),
    }
    _mock_models(
        monkeypatch,
        [*CLAUDE_VIEW_MODELS, {"id": "gpt-5.6-sol"}, SWITCHYARD, renamed],
        coding_agent_settings=_admin_default(None),
    )
    _refresh()
    assert _claude_settings(claude_home)["model"] == "claude-router-switchyard-3e865a"
    assert CLAUDE_DISPLACED_KEY not in _claude_router_state(claude_home)


def test_reconfiguring_claude_code_onto_another_router_drops_the_cached_default(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    _configure_agent("claude-code")
    assert _claude_router_state(claude_home)[CLAUDE_ADMIN_DEFAULT_KEY] == (
        "claude-fable-5[1m]"
    )

    # Another key on another Router whose settings endpoint does not answer
    # (an older Router, say): the first workspace's default is not carried
    # over, and nothing is left for the hooks to enforce.
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        key="other-secret",
        base_url="https://other.router.example/v1",
    )
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "other-secret",
            "--base-url",
            "https://other.router.example/v1",
        ],
    )
    assert result.exit_code == 0, result.output
    assert _claude_settings(claude_home)["model"] == "claude-haiku-5-5[1m]"
    state = _claude_router_state(claude_home)
    assert CLAUDE_ADMIN_DEFAULT_KEY not in state
    assert CLAUDE_DISPLACED_KEY not in state

    # The same connection, though, keeps it through a silent Router.
    other = [
        "--api-key",
        "other-secret",
        "--base-url",
        "https://other.router.example/v1",
    ]
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        key="other-secret",
        base_url="https://other.router.example/v1",
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", *other]
    )
    assert result.exit_code == 0, result.output
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        key="other-secret",
        base_url="https://other.router.example/v1",
    )
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", *other]
    )
    assert result.exit_code == 0, result.output
    assert _claude_router_state(claude_home)[CLAUDE_ADMIN_DEFAULT_KEY] == (
        "claude-fable-5[1m]"
    )


def test_repository_tagging_toggle_keeps_the_claude_code_displaced_model(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch, CLAUDE_VIEW_MODELS, coding_agent_settings=_admin_default(None)
    )
    _configure_agent("claude-code")
    _choose("claude-code", "claude-fable-5-1[1m]")
    _mock_models(
        monkeypatch,
        CLAUDE_VIEW_MODELS,
        coding_agent_settings=_claude_admin_default("claude-fable-5"),
    )
    _refresh()
    assert _claude_router_state(claude_home)[CLAUDE_DISPLACED_KEY] == (
        "claude-fable-5-1[1m]"
    )

    # Turning repository tagging on swaps the data-plane credential for a
    # local token on the same workspace. That is not a new connection: the
    # record of the user's own model survives the refresh...
    local_token = "ramp-local-token"
    monkeypatch.setattr(
        router_module.router_repo,
        "client_credentials",
        lambda base_url, api_key: (
            router_module.router_repo.wrap_url(base_url, 7777),
            local_token,
        ),
    )
    monkeypatch.setattr(
        router_module.router_repo,
        "upstream_api_key",
        lambda token, base_url: "router-secret" if token == local_token else token,
    )
    _refresh()
    state = _claude_router_state(claude_home)
    assert state["written"]["env"]["ANTHROPIC_AUTH_TOKEN"] == local_token
    assert state[CLAUDE_DISPLACED_KEY] == "claude-fable-5-1[1m]"
    # ...so clearing the default still puts them back on it.
    _mock_models(
        monkeypatch, CLAUDE_VIEW_MODELS, coding_agent_settings=_admin_default(None)
    )
    _refresh()
    assert _claude_settings(claude_home)["model"] == "claude-fable-5-1[1m]"


def test_switchyard_offer_is_read_from_the_setups_dashboard_origin(
    tmp_path, monkeypatch
):
    # A split deployment serves the control plane on a host that is not the
    # data plane minus /v1; configure is told that host with --ui-url and
    # records it in each setup, so refresh must ask there, not derive one.
    monkeypatch.setenv("OPENCODE_CONFIG", str(tmp_path / "opencode" / "opencode.json"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    get = _mock_models(
        monkeypatch,
        SWITCHYARD_MODELS,
        base_url="https://gw.example/v1",
        coding_agent_settings={},
    )
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "opencode",
            "codex",
            "--api-key",
            "router-secret",
            "--base-url",
            "https://gw.example/v1",
            "--ui-url",
            "https://dash.example",
        ],
    )
    assert configured.exit_code == 0, configured.output
    assert get.settings_requests == [
        "https://dash.example/self-service/coding-agent-settings"
    ]

    # Without the configure-time override in the environment, refresh still
    # finds the recorded origin in both setups and reads it once per key.
    get = _mock_models(
        monkeypatch,
        SWITCHYARD_MODELS,
        base_url="https://gw.example/v1",
        switchyard_offered=True,
    )
    # ...and every refresh keeps that origin in the rewritten setups, even
    # under an unrelated override, so the next one still asks there.
    monkeypatch.setenv("RAMP_ROUTER_UI_URL", "https://other.example")
    for _ in range(2):
        _refresh()
    assert (
        get.settings_requests
        == ["https://dash.example/self-service/coding-agent-settings"] * 2
    )
    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert tomllib.loads((tmp_path / "codex" / "config.toml").read_text())["model"] == (
        "switchyard"
    )
    assert router_module._stored_usage_origin(
        "codex", tmp_path / "codex" / "config.toml"
    ) == ("https://dash.example")
    assert router_module._stored_usage_origin(
        "opencode", tmp_path / "opencode" / "opencode.json"
    ) == ("https://dash.example")


def test_refresh_writes_back_a_model_saved_during_its_settings_request(
    tmp_path, monkeypatch
):
    # The settings round trip is new network time between reading OpenCode's
    # selection and writing it back; a model saved meanwhile must win.
    models = [{"id": "gpt-5.6-sol"}, {"id": "gpt-5.5"}, SWITCHYARD]
    _connect_opencode(tmp_path, monkeypatch)
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    real_get = _mock_models(monkeypatch, models, switchyard_offered=False)

    def racing_get(url, **kwargs):
        response = real_get(url, **kwargs)
        if url.endswith("/self-service/coding-agent-settings"):
            config_path = tmp_path / "opencode" / "opencode.json"
            config = json.loads(config_path.read_text())
            config["model"] = "ramp-router/gpt-5.5"
            config_path.write_text(json.dumps(config))
        return response

    monkeypatch.setattr(router_module.httpx, "get", racing_get)
    _refresh()
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.5"


@_HOOKS_ARE_POSIX_ONLY
def test_codex_keeps_its_dashboard_origin_without_the_cost_hook(tmp_path, monkeypatch):
    # The hook is optional (Windows, failed download), so the origin it
    # carries is also recorded in the receipt and read back from there.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    models = SWITCHYARD_MODELS
    _mock_models(monkeypatch, models, base_url="https://gw.example/v1", cost_hook=None)
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--api-key",
            "router-secret",
            "--base-url",
            "https://gw.example/v1",
            "--ui-url",
            "https://dash.example",
        ],
    )
    assert configured.exit_code == 0, configured.output
    assert "Skipping the Codex Router cost hook" in configured.output
    config_path = codex_home / "config.toml"
    # The Stop table still carries the admin-default sync group; only the
    # cost hook (the one reading the key file) is missing.
    stop_commands = [
        hook["command"]
        for group in tomllib.loads(config_path.read_text())["hooks"].get("Stop", [])
        for hook in group["hooks"]
    ]
    assert stop_commands
    assert not any("ROUTER_API_KEY=" in command for command in stop_commands)
    assert router_module._stored_usage_origin("codex", config_path) == (
        "https://dash.example"
    )

    get = _mock_models(
        monkeypatch,
        models,
        base_url="https://gw.example/v1",
        cost_hook=None,
        switchyard_offered=True,
    )
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert get.settings_requests == [
        "https://dash.example/self-service/coding-agent-settings"
    ]
    assert tomllib.loads(config_path.read_text())["model"] == "switchyard"


def _stale_cowork_selection(tmp_path, monkeypatch):
    """A configured Cowork whose persisted selection predates a model rename."""
    monkeypatch.setattr(claude_cowork.sys, "platform", "darwin")
    monkeypatch.setenv("RAMP_CLAUDE_DESKTOP_APP_SUPPORT", str(tmp_path))
    state_path = tmp_path / "Claude" / "ramp-router-cowork-state.json"
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text("{}\n")
    settings_path = (
        tmp_path
        / "Claude-3p"
        / "local-agent-mode-sessions"
        / "1bcd7467"
        / "00000000"
        / "cowork_account_settings.json"
    )
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(
        json.dumps(
            {
                "__model_selector_state": {
                    "cowork": {"model": "claude-router-5-6-sol-419255"}
                }
            }
        )
    )
    monkeypatch.setattr(
        claude_cowork, "configured_api_key", lambda **_kw: "cowork-secret"
    )
    monkeypatch.setattr(
        claude_cowork,
        "configured_gateway_base_url",
        lambda: "https://router.example",
    )
    return settings_path


@_DESKTOP_NEEDS_FCNTL
def test_refresh_migrates_stale_cowork_model_selections(tmp_path, monkeypatch):
    settings_path = _stale_cowork_selection(tmp_path, monkeypatch)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    captured = {}

    def fetch_models(api_key, **kwargs):
        captured["fetch"] = (api_key, kwargs)
        return [
            _router_model(
                "claude-fable-router-5-6-sol-419255[1m]",
                request_name="gpt-5.6-sol",
                display_name="5.6 Sol",
            )
        ]

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    # Refresh asks for Cowork's own id projection at the configured origin.
    assert captured["fetch"] == (
        "cowork-secret",
        {
            "gateway_client": "claude-cowork",
            "base_url": "https://router.example/v1",
        },
    )
    assert (
        "Updated 1 saved Claude Desktop model selection to the ids Router "
        "serves today." in result.output
    )
    selector = json.loads(settings_path.read_text())["__model_selector_state"]
    assert selector["cowork"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"


@_DESKTOP_NEEDS_FCNTL
def test_refresh_migrates_a_closed_cli_owned_cowork_profile(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_cowork.sys, "platform", "darwin")
    monkeypatch.setenv("RAMP_CLAUDE_DESKTOP_APP_SUPPORT", str(tmp_path))
    monkeypatch.setattr(claude_cowork, "_ensure_claude_installed", lambda: None)
    monkeypatch.setattr(claude_cowork, "_quit_claude", lambda: None)
    monkeypatch.setattr(claude_cowork, "_launch_claude", lambda **_kwargs: None)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    profile_path, _ = claude_cowork.configure(
        "router-secret", router_module.LEGACY_ROUTER_BASE_URL
    )
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", router_module.LEGACY_ROUTER_BASE_URL)
    _mock_models(monkeypatch, base_url=router_module.LEGACY_ROUTER_BASE_URL)
    overridden = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert overridden.exit_code == 0, overridden.output
    assert claude_cowork.configured_gateway_base_url() == (
        "https://router-api.ramp.com"
    )

    monkeypatch.delenv("RAMP_ROUTER_BASE_URL")
    _mock_models(monkeypatch)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert "Moved Claude Desktop's Router profile to api.router.com" in result.output
    assert claude_cowork.configured_gateway_base_url() == "https://api.router.com"
    assert json.loads(profile_path.read_text())["inferenceGatewayBaseUrl"] == (
        "https://api.router.com"
    )


@pytest.mark.parametrize(
    ("migration_completed", "expected_connection"),
    [
        (True, ("legacy-key", "https://api.router.com/v1")),
        (False, ("custom-key", "https://custom.example/v1")),
    ],
)
def test_cowork_refresh_keeps_key_and_endpoint_paired_across_reconfigure(
    tmp_path, monkeypatch, migration_completed, expected_connection
):
    _stale_cowork_selection(tmp_path, monkeypatch)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    connection = ["legacy-key", "https://router-api.ramp.com"]

    def read_connection(**_kw):
        return tuple(connection)

    def migrate(_previous, _replacement):
        # A configure from another process changes both values immediately
        # after the migration lock is released.
        connection[:] = ["custom-key", "https://custom.example"]
        return migration_completed

    monkeypatch.setattr(claude_cowork, "configured_router_connection", read_connection)
    monkeypatch.setattr(claude_cowork, "migrate_gateway_base_url", migrate)
    captured = []

    def fetch_models(key, **kwargs):
        captured.append((key, kwargs["base_url"]))
        return [_router_model("claude-router-5-6-sol-419255")]

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)
    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert captured == [expected_connection]


@_DESKTOP_NEEDS_FCNTL
def test_refresh_leaves_cowork_selections_alone_while_claude_runs(
    tmp_path, monkeypatch
):
    settings_path = _stale_cowork_selection(tmp_path, monkeypatch)
    before = settings_path.read_text()
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)

    def fetch_models(*_args, **_kwargs):
        raise AssertionError("a running Claude Desktop must skip discovery")

    monkeypatch.setattr(router_module, "_fetch_models", fetch_models)

    result = CliRunner().invoke(cli, ["--agent", "router", "refresh"])

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)["data"][0]["clients"]
    assert payload == [
        {
            "client": "cowork",
            "migrated_model_selections": 0,
            "skipped_while_running": True,
        }
    ]
    assert settings_path.read_text() == before


@_DESKTOP_NEEDS_FCNTL
def test_refresh_reports_an_unusable_cowork_setup_without_failing(
    tmp_path, monkeypatch
):
    # A receipt can outlive its profile (the app owns that directory), and a
    # broken Cowork setup must not fail refreshes for healthy clients.
    settings_path = _stale_cowork_selection(tmp_path, monkeypatch)
    before = settings_path.read_text()
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    def raise_credential_changed(**_kw):
        raise click.ClickException(
            "The Claude Desktop Router credential changed after setup."
        )

    monkeypatch.setattr(claude_cowork, "configured_api_key", raise_credential_changed)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert (
        "Claude Desktop's saved model selections were not checked: "
        "The Claude Desktop Router credential changed after setup."
    ) in result.output
    assert settings_path.read_text() == before


@_DESKTOP_NEEDS_FCNTL
def test_refresh_syncs_cowork_models_when_its_route_cannot_change(
    tmp_path, monkeypatch
):
    settings_path = _stale_cowork_selection(tmp_path, monkeypatch)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    def route_unchanged(**_kwargs):
        raise click.ClickException("Claude Desktop's route was left unchanged.")

    monkeypatch.setattr(claude_cowork, "refresh_agent_routing", route_unchanged)
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda *_a, **_kw: [
            _router_model(
                "claude-fable-router-5-6-sol-419255[1m]",
                request_name="gpt-5.6-sol",
                display_name="5.6 Sol",
            )
        ],
    )

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert "Claude Desktop's route was left unchanged." in result.output
    assert "Updated 1 saved Claude Desktop model selection" in result.output
    selector = json.loads(settings_path.read_text())["__model_selector_state"]
    assert selector["cowork"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"


def test_refresh_without_the_configure_environment_keeps_stored_endpoints(
    tmp_path, monkeypatch
):
    # The session-sync hook spawns `router refresh` with whatever environment
    # the agent happened to have, so a setup configured against a non-default
    # Router must be refreshed from its stored endpoint, never rewritten to
    # production.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://qa-router.example/v1")
    _mock_models(monkeypatch, base_url="https://qa-router.example/v1")
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "opencode",
            "--api-key",
            "router-secret",
        ],
    )
    assert configured.exit_code == 0, configured.output

    monkeypatch.delenv("RAMP_ROUTER_BASE_URL")
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    settings = json.loads((claude_home / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://qa-router.example"
    opencode_config = json.loads((tmp_path / "opencode" / "opencode.json").read_text())
    (entry,) = [
        item
        for item in opencode_config["plugin"]
        if isinstance(item, list) and len(item) > 1
    ]
    assert entry[1]["baseURL"] == "https://qa-router.example/v1"


def test_refresh_migrates_cli_owned_legacy_production_endpoints(tmp_path, monkeypatch):
    legacy_url = router_module.LEGACY_ROUTER_BASE_URL
    claude_home = tmp_path / "claude"
    codex_home = tmp_path / "codex"
    opencode_config = tmp_path / "opencode" / "opencode.json"
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("OPENCODE_CONFIG", str(opencode_config))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", legacy_url)
    _mock_models(monkeypatch, base_url=legacy_url)
    runner = CliRunner()

    configured = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "codex",
            "opencode",
            "pi",
            "--api-key",
            "router-secret",
        ],
    )
    assert configured.exit_code == 0, configured.output

    # A current override explicitly selecting the legacy host takes precedence
    # over automatic migration of previously written configurations.
    overridden = runner.invoke(cli, ["--human", "router", "refresh"])
    assert overridden.exit_code == 0, overridden.output
    settings_path = claude_home / "settings.json"
    assert json.loads(settings_path.read_text())["env"]["ANTHROPIC_BASE_URL"] == (
        "https://router-api.ramp.com"
    )

    monkeypatch.delenv("RAMP_ROUTER_BASE_URL")
    _mock_models(monkeypatch)
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert json.loads(settings_path.read_text())["env"]["ANTHROPIC_BASE_URL"] == (
        "https://api.router.com"
    )
    assert (
        tomllib.loads((codex_home / "config.toml").read_text())["model_providers"][
            "ramp-router"
        ]["base_url"]
        == ROUTER_BASE_URL
    )
    plugins = json.loads(opencode_config.read_text())["plugin"]
    assert (
        next(entry[1] for entry in plugins if isinstance(entry, list))["baseURL"]
        == ROUTER_BASE_URL
    )
    assert (
        json.loads((pi_home / "ramp-router-config.json").read_text())["baseUrl"]
        == ROUTER_BASE_URL
    )


def test_refresh_does_not_migrate_unmanaged_legacy_router_config(tmp_path, monkeypatch):
    config_path = tmp_path / "opencode.json"
    original = {
        "plugin": [
            [
                "file:///user/plugin",
                {
                    "providerID": "ramp-router",
                    "baseURL": "https://router-api.ramp.com/v1",
                },
            ]
        ],
        "theme": "user-choice",
    }
    config_path.write_text(json.dumps(original))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))

    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert json.loads(config_path.read_text()) == original


def test_refresh_does_not_claim_a_user_selected_claude_model_view(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "router-secret",
        ],
    )
    assert configured.exit_code == 0, configured.output
    settings_path = claude_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] += "\nX-Gateway-Model-View: all"
    settings_path.write_text(json.dumps(settings))

    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    removed = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert removed.exit_code == 0, removed.output

    restored = json.loads(settings_path.read_text())
    assert restored["env"]["ANTHROPIC_CUSTOM_HEADERS"] == ("X-Gateway-Model-View: all")


def test_refresh_does_not_add_subagent_overrides(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        [
            {
                "id": "claude-router-retired",
                "router": _router_metadata(
                    "retired-model", display_name="Retired Model"
                ),
            }
        ],
    )
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output

    _mock_models(
        monkeypatch,
        [
            {
                "id": "claude-router-current",
                "router": _router_metadata(
                    "current-model", display_name="Current Model"
                ),
            }
        ],
    )
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    environment = json.loads((claude_home / "settings.json").read_text())["env"]
    assert not set(claude_code.SUBAGENT_ENV_KEYS) & environment.keys()


def test_configure_claude_fetches_exhaustive_view_but_writes_compact(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    requests = []

    def get(url, *, headers, timeout):
        requests.append((url, headers))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "claude-router-a",
                        "router": _router_metadata("a"),
                    }
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)

    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert configured.exit_code == 0, configured.output
    # The status line download and the credits fetch share the mocked
    # transport; only the authenticated model fetch matters here. The fetch
    # asks for the exhaustive view even though the user kept the compact
    # picker: the compact view can omit callable models, and the default model
    # must be chosen from everything the key can call.
    assert [headers for url, headers in requests if url.endswith("/models")] == [
        {
            "Authorization": "Bearer router-secret",
            **_TELEMETRY_HEADERS,
            "X-Gateway-Client": "claude-code",
            "X-Gateway-Model-View": "all",
        }
    ]
    # The picker preference is Claude Code's, not the fetch's: a compact
    # configure leaves the settings without the expanded-view header.
    environment = json.loads((claude_home / "settings.json").read_text())["env"]
    assert environment["ANTHROPIC_BASE_URL"] == "https://api.router.com"
    assert "X-Gateway-Model-View" not in environment.get("ANTHROPIC_CUSTOM_HEADERS", "")


def test_configure_claude_all_models_sets_wire_header(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    requests = []

    def get(url, *, headers, timeout):
        requests.append((url, headers))
        return httpx.Response(
            200,
            json={"data": [{"id": "claude-router-a", "router": _router_metadata("a")}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "router-secret",
            "--claude-models",
            "all",
        ],
    )

    assert configured.exit_code == 0, configured.output
    assert [headers for url, headers in requests if url.endswith("/models")] == [
        {
            "Authorization": "Bearer router-secret",
            **_TELEMETRY_HEADERS,
            "X-Gateway-Client": "claude-code",
            "X-Gateway-Model-View": "all",
        }
    ]
    headers = json.loads((claude_home / "settings.json").read_text())["env"][
        "ANTHROPIC_CUSTOM_HEADERS"
    ]
    assert "X-Gateway-Model-View: all" in headers

    requests.clear()
    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert [headers for url, headers in requests if url.endswith("/models")] == [
        {
            "Authorization": "Bearer router-secret",
            **_TELEMETRY_HEADERS,
            "X-Gateway-Client": "claude-code",
            "X-Gateway-Model-View": "all",
        }
    ]


def test_configure_updates_connector_skill_without_connector_consent(
    connector_setup, monkeypatch
):
    target = connector_skill.target_dir("codex")
    installed = target / connector_skill.NAME
    installed.mkdir(parents=True)
    (installed / "SKILL.md").write_text("old connector preference")
    (installed / "notes.md").write_text("user notes")
    record_receipt(target, connector_skill.NAME)

    runner = CliRunner()
    args = [
        "--agent",
        "router",
        "configure",
        "codex",
        "--api-key",
        "router-secret",
        "--no-browser",
    ]
    configured = runner.invoke(cli, args)
    assert configured.exit_code == 0, configured.output
    assert (installed / "SKILL.md").read_text() == connector_skill.content()
    assert (installed / "notes.md").read_text() == "user notes"
    assert connector_skill.NAME in managed_skill_names(target)
    assert not connector_setup

    (installed / "SKILL.md").write_text("outdated preference")
    revised_policy = connector_skill.content().replace(
        "Use published connector capabilities",
        "Use newly published connector capabilities",
    )

    def refresh_published_catalog():
        (active_skills_dir() / connector_skill.CLI_NAME / "SKILL.md").write_text(
            revised_policy
        )
        return True

    monkeypatch.setattr(connector_skill, "refresh", refresh_published_catalog)
    repeated = runner.invoke(cli, args)
    assert repeated.exit_code == 0, repeated.output
    assert (installed / "SKILL.md").read_text() == revised_policy
    assert (installed / "notes.md").read_text() == "user notes"


def test_configure_reports_unmanaged_connector_skill_without_overwriting(
    connector_setup,
):
    target = connector_skill.target_dir("codex")
    installed = target / connector_skill.NAME / "SKILL.md"
    installed.parent.mkdir(parents=True)
    installed.write_text("user-owned preference")

    result = CliRunner().invoke(
        cli, ["--agent", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert "no installation receipt" in result.stderr
    assert json.loads(result.stdout)["data"][0]["client"] == "codex"
    assert installed.read_text() == "user-owned preference"
    assert connector_skill.NAME not in managed_skill_names(target)


@pytest.mark.parametrize(
    "download_fails", [True, False], ids=["offline", "missing-skill"]
)
def test_configure_continues_without_optional_connector_skill(
    monkeypatch, download_fails
):
    _mock_models(monkeypatch)
    (active_skills_dir() / connector_skill.CLI_NAME / "SKILL.md").unlink()

    def download(version):
        if download_fails:
            raise RuntimeError("GitHub unavailable")

    monkeypatch.setattr("ramp_cli.skills.remote.download_skills", download)
    monkeypatch.setattr(connector_skill, "refresh", refresh_connector_catalog)
    runner = CliRunner()
    args = ["--agent", "--no-input", "router", "configure", "claude-code"]
    for options in (["--api-key", "router-secret"], ["--claude-models", "all"]):
        result = runner.invoke(cli, [*args, *options])

        assert result.exit_code == 0, result.output
        assert "Warning: Skipping optional" in result.stderr
        payload = json.loads(result.stdout)["data"][0]
        settings = json.loads(Path(payload["config_path"]).read_text())
        assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "router-secret"
        assert connector_skill.NAME not in managed_skill_names(
            connector_skill.target_dir("claude-code")
        )
    assert payload["model_view"] == "all"


@pytest.mark.parametrize(
    "harness, override, relative_target",
    [
        ("claude-code", "CLAUDE_CONFIG_DIR", ".claude/skills"),
        ("pi", "PI_CODING_AGENT_DIR", ".pi/agent/skills"),
        ("opencode", "XDG_CONFIG_HOME", ".config/opencode/skills"),
    ],
)
def test_connector_skill_install_uses_home_when_override_is_empty(
    monkeypatch, tmp_path, harness, override, relative_target
):
    monkeypatch.setenv(override, "")
    monkeypatch.chdir(tmp_path)
    connector_skill.refresh()

    connector_skill.install(harness)

    target = Path.home() / relative_target
    assert (target / connector_skill.NAME / "SKILL.md").is_file()
    assert managed_skill_names(target) == [connector_skill.NAME]


def test_configure_refresh_and_disconnect_manage_the_router_skill(monkeypatch):
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()
    skill = connector_skill.target_dir("codex") / "ramp-add-router"
    script = skill / "scripts/add_router.py"

    configured = runner.invoke(
        cli,
        ["--human", "--no-input", "router", "configure", "codex"]
        + ["--api-key", "router-secret", "--no-browser"],
    )

    assert configured.exit_code == 0, configured.output
    assert (
        "Router skills installed: ramp-add-router and ramp-choose-model."
        in configured.output
    )
    assert "name: ramp-add-router\n" in (skill / "SKILL.md").read_text()
    choose_skill = connector_skill.target_dir("codex") / "ramp-choose-model"
    assert "name: ramp-choose-model\n" in (choose_skill / "SKILL.md").read_text()
    shipped = script.read_bytes()

    # A CLI upgrade ships a newer skill; refresh brings the copy up to date.
    script.write_text("an older release")
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert script.read_bytes() == shipped

    removed = runner.invoke(cli, ["--agent", "router", "unconfigure", "codex"])
    assert removed.exit_code == 0, removed.output
    assert not skill.exists()
    assert "ramp-add-router" not in managed_skill_names(skill.parent)


def test_refresh_says_when_it_adds_the_router_skill_to_an_existing_setup(monkeypatch):
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()
    configure = ["--agent", "--no-input", "router", "configure", "codex"]
    assert runner.invoke(cli, [*configure, "--api-key", "router-secret"]).exit_code == 0
    # A setup made by a CLI from before the skills shipped has no copy of them.
    assert router_skills.remove("codex", tombstone=False) == [
        "ramp-add-router",
        "ramp-choose-model",
    ]

    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    # 'ramp update' runs this refresh, so it is where an upgrade adds the skills.
    assert refreshed.exit_code == 0, refreshed.output
    assert (
        "Router skills installed: ramp-add-router and ramp-choose-model. "
        "Leave them out with 'ramp router configure --no-skills'." in refreshed.output
    )

    again = runner.invoke(cli, ["--human", "router", "refresh"])
    assert again.exit_code == 0, again.output
    assert "Router skills installed" not in again.output


def test_configure_no_skills_removes_the_router_skill_and_refresh_keeps_it_off(
    monkeypatch,
):
    _mock_models(monkeypatch)
    runner = CliRunner()
    skill = connector_skill.target_dir("claude-code") / "ramp-add-router"
    configure = ["--agent", "--no-input", "router", "configure", "claude-code"]
    configure += ["--api-key", "router-secret"]
    assert runner.invoke(cli, configure).exit_code == 0
    assert (skill / "scripts/add_router.py").is_file()

    opted_out = runner.invoke(cli, [*configure, "--no-skills"])
    assert opted_out.exit_code == 0, opted_out.output
    assert not skill.exists()

    # The flag is not passed again: the recorded removal is what keeps it off.
    monkeypatch.delenv("RAMP_ROUTER_NO_SKILLS", raising=False)
    assert runner.invoke(cli, ["--human", "router", "refresh"]).exit_code == 0
    assert runner.invoke(cli, configure).exit_code == 0
    assert not skill.exists()


def test_reconfigure_claude_only_updates_model_view(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    configured = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "router-secret",
        ],
    )
    assert configured.exit_code == 0, configured.output
    skill_path = (
        connector_skill.target_dir("claude-code") / connector_skill.NAME / "SKILL.md"
    )
    skill_path.write_text("outdated preference")
    settings_path = claude_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings["userSetting"] = "keep"
    settings["env"]["ANTHROPIC_CUSTOM_HEADERS"] += "\nX-Unrelated: keep"
    settings_path.write_text(json.dumps(settings))

    monkeypatch.setattr(
        router_module.httpx,
        "get",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("local preference update must not call Router")
        ),
    )
    expanded = CliRunner().invoke(
        cli,
        [
            "--human",
            "--no-input",
            "router",
            "configure",
            "claude-code",
            "--claude-models",
            "all",
        ],
    )

    assert expanded.exit_code == 0, expanded.output
    assert "name: ramp-prefer-ramp-connectors\n" in skill_path.read_text()
    updated = json.loads(settings_path.read_text())
    assert updated["userSetting"] == "keep"
    assert updated["env"]["ANTHROPIC_AUTH_TOKEN"] == "router-secret"
    assert "X-Unrelated: keep" in updated["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    assert "X-Gateway-Model-View: all" in updated["env"]["ANTHROPIC_CUSTOM_HEADERS"]

    machine = CliRunner().invoke(
        cli,
        [
            "--agent",
            "--no-input",
            "router",
            "configure",
            "claude-code",
            "--claude-models",
            "all",
        ],
    )
    assert machine.exit_code == 0, machine.output
    payload = json.loads(machine.output)["data"][0]
    original_setup_command = payload.pop("original_setup_command")
    assert original_setup_command.startswith("claude --settings ")
    assert "2.1.242" in " ".join(payload.pop("note_lines"))
    assert payload == {
        "client": "claude-code",
        "config_path": str(settings_path),
        "provider": "ramp-router",
        "default_model": updated["model"],
        "models_available": None,
        "setup_file_deleted": False,
        "replaced_outdated_setup": False,
        "model_view": "all",
    }

    compact = CliRunner().invoke(
        cli,
        [
            "--human",
            "--no-input",
            "router",
            "configure",
            "claude-code",
            "--claude-models",
            "compact",
        ],
    )
    assert compact.exit_code == 0, compact.output
    headers = json.loads(settings_path.read_text())["env"]["ANTHROPIC_CUSTOM_HEADERS"]
    assert "X-Unrelated: keep" in headers
    assert "X-Gateway-Model-View" not in headers


def test_configure_claude_rejects_versions_that_mislabel_gateway_models(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    _mock_models(monkeypatch)
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: "/fake/claude" if name == "claude" else None,
    )
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            args=["claude", "--version"],
            returncode=0,
            stdout="2.1.117 (Claude Code)\n",
            stderr="",
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert result.exit_code != 0
    assert "2.1.118 or newer is required" in result.output
    assert not (tmp_path / "claude" / "settings.json").exists()


def test_update_harness_runs_claude_update_until_new_enough(monkeypatch):
    version = ["2.1.117"]
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        if command[1:] == ["update"]:
            version[0] = "2.1.325"
        return subprocess.CompletedProcess(
            command, 0, f"{version[0]} (Claude Code)\n", ""
        )

    monkeypatch.setattr(
        router_module.shutil, "which", lambda name: "/fake/updating-claude"
    )
    monkeypatch.setattr(router_module.subprocess, "run", run)

    result = CliRunner().invoke(
        cli, ["--output", "json", "router", "update-harness", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert ["/fake/updating-claude", "update"] in commands
    assert json.loads(result.output)["version"] == "2.1.325"


def test_update_harness_upgrades_the_installed_homebrew_cask(monkeypatch):
    commands = []

    def run(command, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 1, "", "Error: cask not installed")

    monkeypatch.setattr(router_module.shutil, "which", lambda name: "/fake/cask/claude")
    monkeypatch.setattr(
        router_module.os.path,
        "realpath",
        lambda path: "/opt/homebrew/Caskroom/claude-code@latest/2.1.325/claude",
    )
    monkeypatch.setattr(router_module.subprocess, "run", run)

    result = CliRunner().invoke(
        cli, ["--output", "json", "router", "update-harness", "claude-code"]
    )

    # A failed updater fails the command, even when the version is already new enough.
    assert result.exit_code != 0
    assert ["brew", "upgrade", "--cask", "claude-code@latest"] in commands


def test_configure_claude_does_not_set_subagent_defaults(tmp_path, monkeypatch):
    settings_path = _configure_claude_for_subagents(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "claude-router-terra",
                "router": _router_metadata(
                    "gpt-5.6-terra",
                    display_name="GPT-5.6 Terra",
                    description="Balanced GPT-5.6 model",
                ),
            },
            {
                "id": "claude-router-luna",
                "router": _router_metadata(
                    "gpt-5.6-luna",
                    display_name="GPT-5.6 Luna",
                    description="Fast GPT-5.6 model",
                ),
            },
            {
                "id": "claude-router-sol",
                "router": _router_metadata(
                    "gpt-5.6-sol",
                    display_name="GPT-5.6 Sol",
                    description="Most capable GPT-5.6 model",
                ),
            },
        ],
    )

    environment = json.loads(settings_path.read_text())["env"]
    assert not set(claude_code.SUBAGENT_ENV_KEYS) & environment.keys()

    removed = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert removed.exit_code == 0, removed.output
    restored = json.loads(settings_path.read_text())
    assert not set(claude_code.SUBAGENT_ENV_KEYS) & restored.get("env", {}).keys()


def test_configure_claude_preserves_existing_tiers_then_restores_them(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    claude_home.mkdir()
    settings_path = claude_home / "settings.json"
    settings_path.write_text(
        json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "user-selected-model"}})
    )
    _mock_models(monkeypatch)

    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert configured.exit_code == 0, configured.output
    environment = json.loads(settings_path.read_text())["env"]
    assert environment["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "user-selected-model"
    assert (
        not (set(claude_code.SUBAGENT_ENV_KEYS) - {"ANTHROPIC_DEFAULT_SONNET_MODEL"})
        & environment.keys()
    )

    removed = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert removed.exit_code == 0, removed.output
    assert json.loads(settings_path.read_text()) == {
        "env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "user-selected-model"}
    }


def test_configure_claude_keeps_an_existing_router_tier_choice(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    claude_home.mkdir()
    settings_path = claude_home / "settings.json"
    settings_path.write_text(
        json.dumps({"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "claude-router-custom"}})
    )
    _mock_models(
        monkeypatch,
        [
            {
                "id": "claude-router-custom",
                "router": _router_metadata("custom-model"),
            }
        ],
    )

    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert configured.exit_code == 0, configured.output
    settings = json.loads(settings_path.read_text())
    assert settings["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-router-custom"
    state = json.loads((claude_home / "ramp-router-state.json").read_text())
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in state["written"]["env"]
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME" not in settings["env"]


def _with_legacy_subagent_tiers(
    settings: dict,
    state: dict,
    tiers: dict[str, str],
    *,
    display_names: dict[str, str] | None = None,
    automatic_tiers: set[str] | None = None,
) -> tuple[dict, dict]:
    """Simulate settings and state written by an earlier CLI with subagent tiers."""
    environment = dict(settings.get("env") or {})
    updated_state = {
        **state,
        "env": dict(state["env"]),
        "written": {**state["written"], "env": dict(state["written"]["env"])},
    }
    display_names = display_names or {}
    for tier, model in tiers.items():
        model_key = claude_code.SUBAGENT_TIER_ENV_KEYS[tier]
        if model_key not in updated_state["written"]["env"]:
            updated_state["env"][model_key] = {
                "present": model_key in environment,
                "value": environment.get(model_key),
            }
        environment[model_key] = model
        updated_state["written"]["env"][model_key] = model
        if tier in display_names:
            name_key = claude_code.SUBAGENT_TIER_NAME_ENV_KEYS[tier]
            if name_key not in environment:
                updated_state["env"][name_key] = {"present": False, "value": None}
                environment[name_key] = display_names[tier]
                updated_state["written"]["env"][name_key] = display_names[tier]
    if automatic_tiers is not None:
        updated_state[claude_code.SUBAGENT_DEFAULTS_STATE_KEY] = {
            tier: model for tier, model in tiers.items() if tier in automatic_tiers
        }
    return {**settings, "env": environment}, updated_state


def test_reconfigure_preserves_legacy_manual_tier_overrides(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    claude_home.mkdir()
    settings_path = claude_home / "settings.json"
    configured, state = claude_code.plan_configuration(
        {},
        settings_path,
        "https://router-api.ramp.com",
        "router-secret",
        "claude-router-terra",
    )
    configured, state = _with_legacy_subagent_tiers(
        configured,
        state,
        {
            "sonnet": "claude-router-terra",
            "opus": "claude-router-terra",
            "haiku": "claude-router-mini",
        },
    )
    # State from the prior CLI release had model overrides but none of the
    # truthful presentation settings and knew nothing about the fable tier.
    for key in (
        *claude_code.SUBAGENT_TIER_NAME_ENV_KEYS.values(),
        *claude_code.SUBAGENT_TIER_DESCRIPTION_ENV_KEYS.values(),
        claude_code.SUBAGENT_TIER_ENV_KEYS["fable"],
    ):
        configured["env"].pop(key, None)
        state["env"].pop(key, None)
        state["written"]["env"].pop(key, None)
    settings_path.write_text(json.dumps(configured))
    claude_code.state_path(settings_path).write_text(json.dumps(state))
    _mock_models(
        monkeypatch,
        [
            {
                "id": "claude-router-terra",
                "router": _router_metadata(
                    "gpt-5.6-terra", display_name="GPT-5.6 Terra"
                ),
            },
            {
                "id": "claude-router-mini",
                "router": _router_metadata("gpt-5-mini", display_name="GPT-5 Mini"),
            },
        ],
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert result.exit_code == 0, result.output
    environment = json.loads(settings_path.read_text())["env"]
    assert environment["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-router-terra"
    assert environment["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-router-mini"
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME" not in environment
    assert "ANTHROPIC_DEFAULT_FABLE_MODEL" not in environment


def test_reconfigure_migrates_unchanged_router_owned_tier_defaults(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    claude_home.mkdir()
    settings_path = claude_home / "settings.json"
    configured, state = claude_code.plan_configuration(
        {},
        settings_path,
        "https://router-api.ramp.com",
        "router-secret",
        "claude-router-terra",
    )
    configured, state = _with_legacy_subagent_tiers(
        configured,
        state,
        {
            "sonnet": "claude-router-terra",
            "opus": "claude-router-terra",
            "haiku": "claude-router-mini",
            "fable": "claude-router-terra",
        },
        display_names={
            "sonnet": "GPT-5.6 Terra",
            "opus": "GPT-5.6 Terra",
            "haiku": "GPT-5 Mini",
            "fable": "GPT-5.6 Terra",
        },
        automatic_tiers=set(claude_code.SUBAGENT_TIER_ENV_KEYS),
    )
    # Persist the presentation metadata written by the previous CLI release.
    for tier in claude_code.SUBAGENT_TIER_ENV_KEYS:
        description_key = claude_code.SUBAGENT_TIER_DESCRIPTION_ENV_KEYS[tier]
        configured["env"][description_key] = "Old automatic default"
        state["written"]["env"][description_key] = "Old automatic default"
    for tier in ("opus", "fable"):
        name_key = claude_code.SUBAGENT_TIER_NAME_ENV_KEYS[tier]
        configured["env"][name_key] += f" ({tier.title()} tier)"
        state["written"]["env"][name_key] = configured["env"][name_key]
    settings_path.write_text(json.dumps(configured))
    claude_code.state_path(settings_path).write_text(json.dumps(state))
    _mock_models(
        monkeypatch,
        [
            {
                "id": "claude-router-terra",
                "router": _router_metadata(
                    "gpt-5.6-terra", display_name="GPT-5.6 Terra"
                ),
            },
            {
                "id": "claude-router-sol",
                "router": _router_metadata("gpt-5.6-sol", display_name="GPT-5.6 Sol"),
            },
            {
                "id": "claude-router-luna",
                "router": _router_metadata("gpt-5.6-luna", display_name="GPT-5.6 Luna"),
            },
            {
                "id": "claude-router-mini",
                "router": _router_metadata("gpt-5-mini", display_name="GPT-5 Mini"),
            },
        ],
    )

    # Values changed after configure are no longer Router-owned and must stay.
    opus_name_key = claude_code.SUBAGENT_TIER_NAME_ENV_KEYS["opus"]
    opus_description_key = claude_code.SUBAGENT_TIER_DESCRIPTION_ENV_KEYS["opus"]
    configured["env"][opus_name_key] = "My custom Opus name"
    configured["env"][opus_description_key] = "My custom Opus description"
    settings_path.write_text(json.dumps(configured))

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert result.exit_code == 0, result.output
    environment = json.loads(settings_path.read_text())["env"]
    automatic_keys = {
        key
        for tier in claude_code.SUBAGENT_TIER_ENV_KEYS
        for key in (
            claude_code.SUBAGENT_TIER_ENV_KEYS[tier],
            claude_code.SUBAGENT_TIER_NAME_ENV_KEYS[tier],
            claude_code.SUBAGENT_TIER_DESCRIPTION_ENV_KEYS[tier],
        )
    }
    assert (
        not (automatic_keys - {opus_name_key, opus_description_key})
        & environment.keys()
    )
    assert environment["ANTHROPIC_DEFAULT_OPUS_MODEL_NAME"] == "My custom Opus name"
    assert environment[opus_description_key] == "My custom Opus description"
    state = json.loads(claude_code.state_path(settings_path).read_text())
    assert state[claude_code.SUBAGENT_DEFAULTS_STATE_KEY] == {}


def test_reconfigure_preserves_a_manually_pinned_previous_default(
    tmp_path, monkeypatch
):
    models = [
        {
            "id": "claude-router-terra",
            "router": _router_metadata("gpt-5.6-terra", display_name="GPT-5.6 Terra"),
        },
        {
            "id": "claude-router-sol",
            "router": _router_metadata("gpt-5.6-sol", display_name="GPT-5.6 Sol"),
        },
        {
            "id": "claude-router-luna",
            "router": _router_metadata("gpt-5.6-luna", display_name="GPT-5.6 Luna"),
        },
    ]
    settings_path = _configure_claude_for_subagents(monkeypatch, tmp_path, models)
    state_path = claude_code.state_path(settings_path)
    updated, state = _with_legacy_subagent_tiers(
        json.loads(settings_path.read_text()),
        json.loads(state_path.read_text()),
        {"opus": "claude-router-terra"},
        display_names={"opus": "GPT-5.6 Terra"},
        automatic_tiers=set(),
    )
    settings_path.write_text(json.dumps(updated))
    state_path.write_text(json.dumps(state))

    reconfigured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )

    assert reconfigured.exit_code == 0, reconfigured.output
    environment = json.loads(settings_path.read_text())["env"]
    assert environment["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "claude-router-terra"
    state = json.loads(state_path.read_text())
    assert "opus" not in state[claude_code.SUBAGENT_DEFAULTS_STATE_KEY]


def _configure_claude_for_subagents(monkeypatch, tmp_path, models):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch, models)
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    return claude_home / "settings.json"


def test_unconfigure_without_a_setup_creates_nothing(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))

    result = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert result.exit_code != 0
    assert not claude_home.exists()


def test_legacy_subagents_survive_a_refresh_then_unconfigure_restores(
    tmp_path, monkeypatch
):
    settings_path = _configure_claude_for_subagents(
        monkeypatch,
        tmp_path,
        [
            {
                "id": "claude-router-gpt-5-4-aaaaaa",
                "router": _router_metadata("gpt-5.4", display_name="GPT-5.4"),
            }
        ],
    )
    state_path = claude_code.state_path(settings_path)
    updated, state = _with_legacy_subagent_tiers(
        json.loads(settings_path.read_text()),
        json.loads(state_path.read_text()),
        {"haiku": "claude-router-gpt-5-4-aaaaaa"},
        display_names={"haiku": "GPT-5.4"},
        automatic_tiers=set(),
    )
    settings_path.write_text(json.dumps(updated))
    state_path.write_text(json.dumps(state))

    refreshed = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    settings = json.loads(settings_path.read_text())
    assert (
        settings["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"]
        == "claude-router-gpt-5-4-aaaaaa"
    )

    removed = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert removed.exit_code == 0, removed.output
    restored = json.loads(settings_path.read_text())
    assert "ANTHROPIC_DEFAULT_HAIKU_MODEL" not in restored.get("env", {})


def test_every_claude_code_writer_holds_the_settings_lock(tmp_path, monkeypatch):
    """Configure and unconfigure both rewrite the same two files.

    Either running outside the shared lock reintroduces the lost-update
    race: a concurrent writer's settings land unpaired with its receipt, or a
    receipt is deleted for a setup that just re-wrote itself.
    """
    entered = []
    real_lock = claude_code.settings_lock

    @contextlib.contextmanager
    def recording_lock(path):
        entered.append(path)
        with real_lock(path):
            yield

    monkeypatch.setattr(claude_code, "settings_lock", recording_lock)
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(
        monkeypatch,
        [
            {
                "id": "claude-router-gpt-5-4-aaaaaa",
                "router": _router_metadata("gpt-5.4", display_name="GPT-5.4"),
            }
        ],
    )

    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output
    assert len(entered) == 1

    removed = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert removed.exit_code == 0, removed.output
    assert len(entered) == 2


def test_refresh_agent_mode_does_not_emit_success_before_partial_failure(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        router_module, "configured_router_clients", lambda: ("codex", "pi")
    )

    def stored_key(client, _path):
        if client == "pi":
            raise click.ClickException("expired credential")
        return "router-secret"

    monkeypatch.setattr(router_module, "_stored_router_api_key", stored_key)
    monkeypatch.setattr(
        router_module,
        "_fetch_models",
        lambda _api_key, **_kwargs: [
            router_module.RouterModel(id="model", metadata=None)
        ],
    )
    monkeypatch.setattr(router_module, "_configured_model", lambda _client, _path: None)
    monkeypatch.setattr(
        router_module,
        "_configure_client",
        lambda client, _api_key, _models, base_url=None, selected_model=None: (
            tmp_path / client,
            "model",
            False,
        ),
    )

    result = CliRunner().invoke(cli, ["--agent", "router", "refresh"])

    assert result.exit_code != 0
    assert result.output == "Error: Could not refresh Pi: expired credential\n"
    assert '"clients"' not in result.output


def test_refresh_groups_rejected_key_failures_and_caches_rejection(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        router_module,
        "configured_router_clients",
        lambda: ("opencode", "pi", "conductor"),
    )
    monkeypatch.setattr(router_module, "_conductor_receipt_enrolls", lambda _path: True)
    monkeypatch.setattr(
        router_module, "_stored_router_api_key", lambda _client, _path: "revoked-key"
    )
    monkeypatch.setattr(
        router_module,
        "_refresh_router_base_url",
        lambda _client, _path: "https://internal-api.router.com/v1",
    )
    monkeypatch.setattr(
        router_module, "_stored_usage_origin", lambda _client, _path: None
    )
    monkeypatch.setattr(
        router_module, "_refresh_cowork_model_selections", lambda **_kw: None
    )
    requests = []

    def get(url, **kwargs):
        requests.append(url)
        return httpx.Response(401, request=httpx.Request("GET", url))

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 4
    assert len(requests) == 1
    # The skill comes from this CLI, not the network, so a rejected key does
    # not stop it, and what was installed is still reported.
    assert result.output == (
        "Router skills installed: ramp-add-router and ramp-choose-model. "
        "Leave them out with 'ramp router configure --no-skills'.\n"
        "Error: Could not refresh OpenCode, Pi, Conductor: "
        "the saved Ramp Router API key was rejected (expired or revoked). "
        "Run 'ramp router configure' to reconnect with a new key "
        "(https://internal.router.com), or 'ramp router unconfigure' to remove Router.\n"
    )


def test_refresh_mixed_rejected_key_and_other_failure_exits_runtime(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(
        router_module,
        "configured_router_clients",
        lambda: ("opencode", "pi"),
    )
    monkeypatch.setattr(
        router_module,
        "_stored_router_api_key",
        lambda client, _path: (
            "revoked-key"
            if client == "opencode"
            else (_ for _ in ()).throw(click.ClickException("corrupt config"))
        ),
    )
    monkeypatch.setattr(
        router_module,
        "_refresh_router_base_url",
        lambda _client, _path: "https://api.router.com/v1",
    )
    monkeypatch.setattr(
        router_module, "_stored_usage_origin", lambda _client, _path: None
    )
    monkeypatch.setattr(
        router_module, "_refresh_cowork_model_selections", lambda **_kw: None
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, **_kw: httpx.Response(401, request=httpx.Request("GET", url)),
    )

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 1
    assert "OpenCode: the saved Ramp Router API key was rejected" in result.output
    assert "; Pi: corrupt config" in result.output


@pytest.mark.parametrize("restarted_apps", [[], ["Codex"]])
def test_configure_codex_writes_router_provider(tmp_path, monkeypatch, restarted_apps):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    monkeypatch.setattr(codex_desktop, "restart_running", lambda: restarted_apps)

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex"],
        input="router-secret\n",
    )

    assert result.exit_code == 0
    config_path = codex_home / "config.toml"
    config = tomllib.loads(config_path.read_text())
    key_path = codex_home / "ramp-router-key"
    provider = config["model_providers"]["ramp-router"]
    assert provider == {
        "name": "Ramp Router",
        "base_url": "https://api.router.com/v1",
        "wire_api": "responses",
        "supports_websockets": False,
        # Command auth, not experimental_bearer_token: Codex only refreshes its
        # model list for providers using a command or a ChatGPT account.
        "auth": {**_codex_key_auth(key_path), "timeout_ms": 5000},
        # Router answers with Codex's own catalog shape only for a client that
        # declares itself. That shape carries no harness prompt, so it must
        # arrive with the model_instructions_file written below and never on
        # its own. Codex talks to Router directly, so the CLI version it
        # reports is the one that wrote this block.
        "http_headers": {
            "X-Gateway-Client": "codex",
            "X-Gateway-Ramp-Cli-Version": __version__,
        },
    }
    assert config["model_provider"] == "ramp-router"
    assert config["model"] == "a"
    catalog_path = codex_home / "ramp-router-models.json"
    assert config["model_catalog_json"] == str(catalog_path)
    assert [
        model["slug"] for model in json.loads(catalog_path.read_text())["models"]
    ] == [
        "a",
        "b",
    ]
    assert key_path.read_text() == "router-secret"
    assert "Connecting Ramp Router to your coding agent" in result.output
    assert "Connected to: Codex" in result.output
    restart_advice = (
        "Restart any running Codex CLI sessions, then pick a model."
        if restarted_apps
        else "Restart any running agents, then pick a model."
    )
    assert f"2 models added. {restart_advice}" in result.output
    if restarted_apps:
        assert "Reopened: Codex." in result.output
    assert "Create or copy an API key" not in result.output
    assert "router-secret" not in result.output
    assert_mode(config_path, 0o600)
    assert_mode(key_path, 0o600)
    assert_mode(catalog_path, 0o600)


_CODEX_APP_RESTART_NEEDS_MACOS = pytest.mark.posix_only(
    reason="the Codex app restart drives osascript, and pgrep -u with this user's uid, on macOS"
)


@pytest.mark.parametrize(
    ("platform", "app", "state"),
    [
        *(
            pytest.param("darwin", app, state, marks=_CODEX_APP_RESTART_NEEDS_MACOS)
            for app, state in [
                ("Codex", "running"),
                ("ChatGPT", "running"),
                ("Codex", "stopped"),
                ("Codex", "quit-failed"),
                ("Codex", "quit-pending"),
                ("Codex", "open-failed"),
                ("Codex", "probe-failed"),
                ("Codex", "quit-timeout"),
                ("Codex", "missing-helper"),
            ]
        ),
        ("linux", "Codex", "running"),
        ("win32", "Codex", "running"),
    ],
)
def test_configure_reopens_codex_after_saving(
    tmp_path, monkeypatch, platform, app, state
):
    _mock_models(monkeypatch)
    monkeypatch.setattr(
        router_module, "_codex_harness_prompt", lambda _model, **_k: None
    )
    monkeypatch.setattr(codex_desktop, "restart_running", restart_running)
    monkeypatch.setattr(codex_desktop, "sys", SimpleNamespace(platform=platform))
    clock = itertools.count(step=5)
    monkeypatch.setattr(
        codex_desktop,
        "time",
        SimpleNamespace(monotonic=lambda: next(clock), sleep=lambda _delay: None),
    )
    calls = []
    probes_after_quit = 0
    quit_command = ["osascript", "-e", f'tell application "{app}" to quit']
    open_command = ["open", "-a", app]
    config_path = tmp_path / "codex/config.toml"

    def run(command, **kwargs):
        nonlocal probes_after_quit
        assert tomllib.loads(config_path.read_text())["model_provider"] == "ramp-router"
        assert router_module.CONFIGURE_KEY_ENV not in os.environ
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.DEVNULL
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["timeout"] > 0
        calls.append(command)
        if command[0] == "pgrep":
            assert command[1:4] == ["-u", str(os.getuid()), "-x"]
            if command[-1] != app or state == "stopped":
                status = 1
            elif state == "probe-failed":
                status = 2
            elif quit_command in calls:
                probes_after_quit += 1
                status = 0 if state == "quit-pending" or probes_after_quit == 1 else 1
            else:
                status = 0
        elif command == quit_command:
            if state == "quit-timeout":
                raise subprocess.TimeoutExpired(command, kwargs["timeout"])
            if state == "missing-helper":
                raise FileNotFoundError(command[0])
            status = 1 if state == "quit-failed" else 0
        else:
            assert command == open_command
            assert probes_after_quit == 2
            status = 1 if state == "open-failed" else 0
        return subprocess.CompletedProcess(command, status)

    # Scope the fake to desktop restarts; Router also probes the background
    # service through subprocess during refresh.
    monkeypatch.setattr(
        codex_desktop, "subprocess", SimpleNamespace(**{**vars(subprocess), "run": run})
    )
    # The workspace uses this same connect alias in a noninteractive child.
    result = CliRunner().invoke(
        cli,
        ["--agent", "--no-input", "router", "configure", "connect", "codex"],
        env={router_module.CONFIGURE_KEY_ENV: "router-secret"},
    )

    failed = platform == "darwin" and state not in {"running", "stopped"}
    assert (result.exit_code != 0) == failed, result.output
    assert config_path.exists()
    if platform != "darwin":
        assert not calls
    else:
        assert (quit_command in calls) == (state not in {"stopped", "probe-failed"})
        assert (open_command in calls) == (state in {"running", "open-failed"})
    if failed:
        assert "Ramp Router was configured, but" in result.output
        assert "manually" in result.output
    else:
        # stdout alone: Windows setup adds skip notices on stderr.
        assert json.loads(result.stdout)["data"][0]["restarted_apps"] == (
            [app] if platform == "darwin" and state == "running" else []
        )

    # Session-start refreshes share the writer, but must not restart their host.
    calls.clear()
    refreshed = CliRunner().invoke(cli, ["--agent", "router", "refresh"])
    assert refreshed.exit_code == 0, refreshed.output
    assert not calls


@pytest.mark.parametrize("failure", [False, True])
def test_mdm_and_failed_codex_configure_leave_restart_to_the_caller(
    monkeypatch, failure
):
    _mock_models(monkeypatch)

    def unexpected_restart():
        pytest.fail("Apps must not restart during MDM setup or after a failed write")

    monkeypatch.setattr(codex_desktop, "restart_running", unexpected_restart)
    arguments = [
        "--agent",
        "router",
        "configure",
        "codex",
        "--api-key",
        "router-secret",
    ]
    if failure:

        def failed_write(*args, **kwargs):
            raise click.ClickException("Could not save Codex configuration")

        monkeypatch.setattr(router_module, "_configure_codex", failed_write)
    else:
        arguments.append("--confirm-browser")
    result = CliRunner().invoke(cli, arguments)
    assert (result.exit_code != 0) == failure, result.output


def test_listing_order_does_not_choose_the_default_model():
    def model(identifier, order):
        return router_module.RouterModel(
            id=identifier,
            metadata=router_module.RouterModelMetadata(
                request_name=identifier,
                provider_model=identifier,
                display_name=identifier,
                description="",
                listing_order=order,
                efforts=(),
                default_effort="",
                input_modalities=("text",),
                context_window=128000,
                max_output_tokens=16384,
                tool_calls=True,
            ),
        )

    # Router's order is alphabetical-ish presentation, so the earliest entry is
    # whatever sorts first, not the best model to hand a coding agent.
    models = [
        model("accounts/fireworks/models/deepseek-v4-flash", 0),
        model(router_module.DEFAULT_MODEL, 40),
        model(router_module.CODEX_DEFAULT_MODEL, 41),
    ]

    assert router_module._preferred_model(models) == router_module.DEFAULT_MODEL
    catalog = {"models": [{"slug": model.id} for model in models]}
    assert router_module._preferred_codex_model(models, catalog, None) == (
        router_module.CODEX_DEFAULT_MODEL,
        router_module.CODEX_DEFAULT_MODEL,
    )
    assert router_module._preferred_codex_model(
        models, catalog, router_module.DEFAULT_MODEL
    ) == (router_module.DEFAULT_MODEL, None)


def test_a_router_without_the_default_still_configures_something():
    # The default is named here rather than published by Router, so a stack
    # that does not serve it must not leave the agent with no model at all.
    def model(identifier):
        return router_module.RouterModel(
            id=identifier,
            metadata=router_module.RouterModelMetadata(
                request_name=identifier,
                provider_model=identifier,
                display_name=identifier,
                description="",
                listing_order=0,
                efforts=(),
                default_effort="",
                input_modalities=("text",),
                context_window=128000,
                max_output_tokens=16384,
                tool_calls=True,
            ),
        )

    assert (
        router_module._preferred_model([model("some-other-model")])
        == "some-other-model"
    )


def test_fetch_models_reads_the_router_metadata_extension(monkeypatch):
    payload = {
        "data": [
            {
                "id": "gpt-5.6-sol",
                "owned_by": "openai",
                "router": {
                    "schema_version": 1,
                    "request_name": "gpt-5.6-sol",
                    "display_name": "GPT-5.6 Sol",
                    "description": "A fast frontier model.",
                    "listing": {"order": 5},
                    "limits": {"context_window": 1050000, "max_output_tokens": 128000},
                    "capabilities": {
                        "modalities": {"input": ["text", "image"]},
                        "reasoning": {
                            "efforts": [
                                {"value": "low", "description": "Fast"},
                                {"value": "high", "description": "Deep"},
                            ],
                            "default_effort": "low",
                        },
                    },
                },
            },
        ]
    }

    class _Response:
        status_code = 200

        headers: dict = {}

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    monkeypatch.setattr(router_module.httpx, "get", lambda *a, **k: _Response())

    models = router_module._fetch_models("router-secret")

    assert [model.id for model in models] == ["gpt-5.6-sol"]
    described = models[0].metadata
    assert described.display_name == "GPT-5.6 Sol"
    assert described.listing_order == 5
    assert described.efforts == (("low", "Fast"), ("high", "Deep"))
    assert described.default_effort == "low"


def test_codex_catalog_keeps_every_row_and_lifts_the_selected_model(
    monkeypatch,
):
    models = [
        {"slug": f"model-{number:03d}", "base_instructions": ""}
        for number in range(101)
    ]

    def get(url, *, headers, timeout):
        assert url == f"{ROUTER_BASE_URL}/models"
        assert headers["X-Gateway-Client"] == "codex"
        assert timeout == 10
        return httpx.Response(
            200,
            json={"models": models},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)

    catalog = json.loads(
        router_module._render_codex_catalog(
            router_module._fetch_codex_catalog("router-secret", client_version=None),
            "model-100",
            [],
        )
    )

    # Codex core needs rows past Desktop's limit to resolve saved chats' models.
    assert [model["slug"] for model in catalog["models"]] == [
        model["slug"] for model in models
    ]
    # Desktop reads only its first page by priority, so the selection moves up.
    assert catalog["models"][-1]["priority"] == -1
    assert all("priority" not in model for model in catalog["models"][:-1])


def test_codex_catalog_refuses_a_selected_model_missing_from_its_projection(
    monkeypatch,
):
    def get(url, *, headers, timeout):
        return httpx.Response(
            200,
            json={"models": [{"slug": "codex-only", "base_instructions": ""}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)

    with pytest.raises(click.ClickException, match="generic-only"):
        router_module._render_codex_catalog(
            router_module._fetch_codex_catalog("router-secret", client_version=None),
            "generic-only",
            [],
        )


def _mock_codex_client_versions(monkeypatch, versions):
    """PATH/bundled Codex doubles: keys present are installed, values report.

    A present key with a None value is an installed binary whose version
    cannot be read; an absent key is a binary that does not exist here.
    """
    path_executable = "/fake/codex"
    bundled_executable = Path("/fake/Codex.app/Contents/Resources/codex")
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: (
            path_executable if name == "codex" and "path" in versions else None
        ),
    )
    monkeypatch.setattr(
        router_module,
        "_codex_app_bundled_clis",
        lambda: [bundled_executable] if "bundled" in versions else [],
    )
    monkeypatch.setattr(
        router_module.codex_default,
        "version",
        lambda executable: {
            path_executable: versions.get("path"),
            str(bundled_executable): versions.get("bundled"),
        }[executable],
    )


def _mock_catalog_get(monkeypatch):
    calls = []

    def get(url, *, headers, timeout, **kwargs):
        calls.append(kwargs)
        return httpx.Response(
            200,
            json={"models": [{"slug": "gpt-5.4", "base_instructions": ""}]},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)
    return calls


def test_codex_catalog_sends_the_lowest_client_version(monkeypatch):
    # 0.99.0 < 0.178.0 numerically, though not lexically, and it comes from
    # the second candidate: the lowest wins, not the first one found.
    _mock_codex_client_versions(monkeypatch, {"path": "0.178.0", "bundled": "0.99.0"})
    calls = _mock_catalog_get(monkeypatch)
    client_version = router_module._codex_catalog_client_version()
    router_module._fetch_codex_catalog("router-secret", client_version=client_version)
    assert calls == [{"params": {"client_version": "0.99.0"}}]


@pytest.mark.parametrize(
    "versions",
    [
        {"path": "0.178.0", "bundled": None},
        {"path": None, "bundled": "0.178.0"},
    ],
)
def test_codex_catalog_omits_client_version_when_one_binary_is_unreadable(
    monkeypatch, versions
):
    _mock_codex_client_versions(monkeypatch, versions)
    calls = _mock_catalog_get(monkeypatch)
    client_version = router_module._lowest_codex_version(
        router_module._codex_catalog_executables()
    )
    router_module._fetch_codex_catalog("router-secret", client_version=client_version)
    assert calls == [{}]


def test_codex_catalog_omits_client_version_when_no_codex_exists(monkeypatch):
    _mock_codex_client_versions(monkeypatch, {})
    calls = _mock_catalog_get(monkeypatch)
    client_version = router_module._lowest_codex_version(
        router_module._codex_catalog_executables()
    )
    router_module._fetch_codex_catalog("router-secret", client_version=client_version)
    assert calls == [{}]


def test_codex_catalog_uses_the_callers_client_version(monkeypatch):
    _mock_codex_client_versions(monkeypatch, {"path": "0.99.0"})
    calls = _mock_catalog_get(monkeypatch)
    router_module._fetch_codex_catalog("router-secret", client_version="0.177.0")
    assert calls == [{"params": {"client_version": "0.177.0"}}]


def test_codex_catalog_explicit_none_omits_the_client_version(monkeypatch):
    _mock_codex_client_versions(monkeypatch, {"path": "0.178.0"})
    calls = _mock_catalog_get(monkeypatch)
    router_module._fetch_codex_catalog("router-secret", client_version=None)
    assert calls == [{}]


def test_codex_version_reads_once_per_executable(monkeypatch):
    calls = []

    def run(args, **_kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, "codex-cli 0.178.0\n", "")

    monkeypatch.setattr(router_module.codex_default.subprocess, "run", run)
    executable = "/fake/codex-cache-test"

    assert router_module.codex_default.version(executable) == "0.178.0"
    assert router_module.codex_default.version(executable) == "0.178.0"
    assert calls == [[executable, "--version"]]


def _fake_codex_executable(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    return path


@pytest.mark.posix_only(reason="app bundles are a macOS layout")
def test_every_installed_desktop_app_counts_toward_the_lowest_version(
    tmp_path, monkeypatch
):
    # ChatGPT and Codex can both be installed; each reads the shared catalog.
    chatgpt = tmp_path / "ChatGPT.app"
    codex_app = tmp_path / "Codex.app"
    newer = _fake_codex_executable(chatgpt / "Contents/Resources/codex-cli/bin/codex")
    older = _fake_codex_executable(codex_app / "Contents/Resources/codex")
    monkeypatch.setattr(router_module.sys, "platform", "darwin")
    monkeypatch.setattr(router_module, "_CODEX_APP_LOCATIONS", (chatgpt, codex_app))
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    monkeypatch.setattr(
        router_module.codex_default,
        "version",
        lambda executable: {str(newer): "0.178.0", str(older): "0.174.0"}[executable],
    )

    assert router_module._codex_app_bundled_cli() == newer
    assert router_module._codex_catalog_client_version() == "0.174.0"


def test_codex_version_key_orders_numerically_and_ignores_suffixes():
    # 0.99 < 0.178 numerically, though not lexically; a suffix changes
    # nothing, since Router gates on the major/minor release only.
    key = router_module._codex_version_key
    assert key("0.99.0") < key("0.178.0")
    assert key("0.177.0-alpha.1") == key("0.177.0")
    assert key("0.177.9") < key("0.178.0-alpha.1")


def test_lowest_codex_version_is_the_lowest_not_the_first(monkeypatch):
    versions = {
        "/fake/codex-a": "0.178.0",
        "/fake/codex-b": "0.177.0",
        "/fake/codex-c": "0.179.0",
    }
    monkeypatch.setattr(
        router_module.codex_default,
        "version",
        lambda executable: versions[executable],
    )
    executables = list(versions)
    assert router_module._lowest_codex_version(executables) == "0.177.0"
    assert router_module._lowest_codex_version(executables[::-1]) == "0.177.0"


@pytest.mark.posix_only(reason="the binary under test is reached through a symlink")
def test_a_symlinked_codex_binary_is_versioned_once(tmp_path, monkeypatch):
    real = _fake_codex_executable(tmp_path / "real" / "codex")
    link = tmp_path / "link" / "codex"
    link.parent.mkdir(parents=True)
    link.symlink_to(real)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: str(link))
    monkeypatch.setattr(router_module, "_codex_app_bundled_clis", lambda: [real])
    calls = []

    def version(executable):
        calls.append(executable)
        return "0.178.0"

    monkeypatch.setattr(router_module.codex_default, "version", version)

    assert router_module._codex_catalog_client_version() == "0.178.0"
    assert len(calls) == 1


def test_configure_codex_preserves_unrelated_config_and_is_idempotent(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    config_path.write_text(
        """# Keep this comment
model = "existing-model"
model_provider = "existing"

[model_providers.existing]
name = "Existing"
base_url = "https://example.com/v1"

[model_providers.ramp-router]
name = "Stale"
base_url = "https://stale.example.com"

[features]
web_search = true
"""
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    first = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    first_content = config_path.read_text()
    second = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert first.exit_code == second.exit_code == 0
    assert config_path.read_text() == first_content
    assert "# Keep this comment" in first_content
    config = tomllib.loads(first_content)
    assert config["model"] == "gpt-5.4"
    assert config["model_provider"] == "ramp-router"
    assert "https://stale.example.com" not in first_content
    assert first_content.count("[model_providers.ramp-router]") == 1
    assert "[features]\nweb_search = true" in first_content


def test_configure_codex_replaces_quoted_root_keys(tmp_path, monkeypatch):
    # The Codex desktop app and Computer Use plugin write quoted root keys.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    notify = (
        '"notify" = ["/Users/x/.codex/computer-use/Codex Computer Use.app/'
        'Contents/MacOS/SkyComputerUseClient", "turn-ended"]\n'
    )
    original = (
        '"model" = "gpt-5.5"\n'
        "'model_provider' = \"openai\"\n"
        '"model_reasoning_effort" = "high"\n'
        + notify
        + 'developer_instructions = """\nExample config:\n"model" = "gpt-5.5"\n'
        'model_provider = "openai"\n"""\n'
        "base_instructions = '''\n'model' = 'literal'\n'''\n"
        + "\n[features]\nweb_search = true\n"
    )
    config_path.write_text(original)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    result = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    configured = config_path.read_text()
    config = tomllib.loads(configured)
    assert config["model"] == "gpt-5.4"
    assert config["model_provider"] == "ramp-router"
    assert config["model_reasoning_effort"] == "high"
    assert notify in configured
    assert config["developer_instructions"] == (
        'Example config:\n"model" = "gpt-5.5"\nmodel_provider = "openai"\n'
    )
    assert config["base_instructions"] == "'model' = 'literal'\n"
    assert configured.count('"model" = "gpt-5.5"') == 1

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code == 0, result.output
    restored = tomllib.loads(config_path.read_text())
    assert restored == tomllib.loads(original)


@pytest.mark.parametrize(
    ("root", "kept"),
    [
        # A triple quote inside a basic string opens nothing, so the real
        # model key after it is still replaced.
        (
            'developer_instructions = "Use \'\'\' for examples"\n"model" = "gpt-5.5"\n',
            {"developer_instructions": "Use ''' for examples"},
        ),
        # The reverse: basic-string triple quotes inside a literal one
        # neither close nor reopen it, so its prose survives.
        (
            "developer_instructions = '''\n"
            'say """ then\n"model" = "prose"\n\'\'\'\n'
            '"model" = "gpt-5.5"\n',
            {"developer_instructions": 'say """ then\n"model" = "prose"\n'},
        ),
        # Escaped quotes and comments do not end or open strings either.
        (
            'note = "a \\" \'\'\' b"  # """ comment\n'
            'body = """\nx \\""" still open\nmodel = "prose"\n"""\n'
            "model = 'gpt-5.5'\n",
            {"note": "a \" ''' b", "body": 'x """ still open\nmodel = "prose"\n'},
        ),
    ],
)
def test_codex_root_rewrite_tracks_toml_string_boundaries(root, kept):
    rendered = router_module._render_root_config(
        root.splitlines(keepends=True),
        {"model": "router-model", "model_provider": "ramp-router"},
    )

    assert tomllib.loads(rendered) == {
        **kept,
        "model": "router-model",
        "model_provider": "ramp-router",
    }


def test_codex_config_lines_split_only_on_newlines(tmp_path, monkeypatch):
    # TOML allows U+2028 in a comment; str.splitlines would split there and
    # read the trailing quotes as opening a string that swallows [features].
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    original = (
        '"model" = "gpt-5.5"\n\n'
        "[model_providers.ramp-router]\n"
        'name = "Stale"  # note\u2028"""\n\n'
        "[features]\nweb_search = true\n"
    )
    config_path.write_text(original, encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    result = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    configured = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert configured["features"] == {"web_search": True}
    assert configured["model_providers"]["ramp-router"]["name"] != "Stale"

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code == 0, result.output
    restored = tomllib.loads(config_path.read_text(encoding="utf-8"))
    assert restored == tomllib.loads(original)
    assert restored["features"] == {"web_search": True}


def test_conductor_style_root_span_ignores_unicode_line_separators():
    lines = router_module._toml_lines('a = 1  # x\u2028"""\n[t]\nb = 2\n')

    assert lines == ['a = 1  # x\u2028"""\n', "[t]\n", "b = 2\n"]
    assert router_module._toml_root_span(lines) == ({0}, 1)


def test_codex_root_rewrite_keeps_unchanged_nan_values():
    # Two parses of nan are unequal floats; the check must not call it a change.
    root = 'custom = { v = nan }\nlimits = [nan, -inf, 1.50]\n"model" = "gpt-5.5"\n'

    rendered = router_module._render_root_config(
        root.splitlines(keepends=True), {"model": "router-model"}
    )

    assert "custom = { v = nan }\nlimits = [nan, -inf, 1.50]\n" in rendered
    assert tomllib.loads(rendered)["model"] == "router-model"


def test_configure_codex_ignores_table_headers_inside_multiline_strings(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    original = (
        'model = "gpt-5.5"\n'
        'developer_instructions = """\nPut flags under:\n[features]\n"""\n'
        "\n[features]\nweb_search = true\n"
    )
    config_path.write_text(original)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    result = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    config = tomllib.loads(config_path.read_text())
    assert config["model_provider"] == "ramp-router"
    assert config["developer_instructions"] == "Put flags under:\n[features]\n"

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code == 0, result.output
    assert tomllib.loads(config_path.read_text()) == tomllib.loads(original)


def test_codex_root_rewrite_refuses_to_change_unowned_values(monkeypatch):
    root = 'body = """\nmodel = "prose"\n"""\n'
    # Simulate a scanner miss: every line looks editable.
    monkeypatch.setattr(
        router_module,
        "_toml_root_span",
        lambda lines: (set(range(len(lines))), len(lines)),
    )

    with pytest.raises(click.ClickException, match="does not own"):
        router_module._render_root_config(
            root.splitlines(keepends=True), {"model": "router-model"}
        )


@pytest.mark.skipif(os.name == "nt", reason="Uses a POSIX executable test shim")
@pytest.mark.parametrize("existing", [False, True])
def test_configure_codex_uses_utf8_with_ascii_defaults(tmp_path, monkeypatch, existing):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    comment = "# Préférences 日本語\n"
    if existing:
        config_path.write_text(
            comment + 'model_provider = "custom"\n', encoding="utf-8"
        )
    prompt = "Use UTF-8 — café 日本語"
    catalog = {"models": [{"slug": "gpt-5.4", "base_instructions": prompt}]}
    # A real child process emits UTF-8 bytes, not a mocked decoded string.
    executable = tmp_path / "codex-bin"
    payload = json.dumps(catalog, ensure_ascii=False).encode("utf-8")
    executable.write_text(
        f"#!{sys.executable}\nimport os\nos.write(1, {payload!r})\n",
        encoding="utf-8",
    )
    executable.chmod(0o755)
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: str(executable) if name == "codex" else sys.executable,
    )
    _mock_models(monkeypatch, cost_hook=None)
    # Force both pathlib's implicit text reads and subprocess's default decode
    # to ASCII, independently of the test runner's host locale.
    monkeypatch.setattr(io, "text_encoding", lambda encoding, *_: encoding or "ascii")
    monkeypatch.setattr(subprocess, "_text_encoding", lambda: "ascii")
    runner = CliRunner()

    for _ in range(2):
        monkeypatch.setenv("RAMP_ROUTER_CONFIGURE_API_KEY", "router-secret")
        result = runner.invoke(cli, ["--no-input", "router", "configure", "codex"])
        assert result.exit_code == 0, result.output
        config_text = config_path.read_text(encoding="utf-8")
        assert tomllib.loads(config_text)["model_provider"] == "ramp-router"
        if existing:
            assert comment in config_text
        assert (codex_home / "ramp-router-instructions.md").read_text(
            encoding="utf-8"
        ) == prompt
        # Exercise every rollback snapshot with non-ASCII content on repeat.
        (codex_home / "ramp-router-key").write_text("old-key-é", encoding="utf-8")
        catalog_path = codex_home / "ramp-router-models.json"
        saved = json.loads(catalog_path.read_text(encoding="utf-8"))
        saved["models"][0]["display_name"] = "Modèle 日本語"
        catalog_path.write_text(json.dumps(saved, ensure_ascii=False), encoding="utf-8")


def test_configure_codex_reports_unreadable_snapshot(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    instructions = codex_home / "ramp-router-instructions.md"
    instructions.write_bytes(b"\xff")
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)

    result = CliRunner().invoke(
        cli,
        ["--no-input", "router", "configure", "codex", "--api-key", "router-secret"],
    )

    assert result.exit_code != 0
    assert f"Could not read Codex setup snapshot {instructions}" in result.output
    assert "internal error" not in result.output
    assert not (codex_home / "config.toml").exists()
    assert instructions.read_bytes() == b"\xff"


@pytest.mark.parametrize("original_provider", [False, True])
def test_codex_catalog_decode_error_identifies_operation(
    monkeypatch, original_provider
):
    def invalid_output(*_args, **_kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(router_module.shutil, "which", lambda _: "/bin/codex")
    monkeypatch.setattr(router_module.subprocess, "run", invalid_output)

    with pytest.raises(
        click.ClickException, match="Could not decode Codex model catalog"
    ):
        if original_provider:
            router_module._codex_original_catalog({"model_provider": "custom"})
        else:
            router_module._codex_catalog_from("/bin/codex")


def test_configure_codex_reads_config_after_catalog_discovery(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    config_path.write_text('model = "before-discovery"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    _mock_models(monkeypatch)

    def fetch_catalog(*_args, **_kwargs):
        config_path.write_text(
            'model = "edited-during-discovery"\n[features]\nweb_search = true\n'
        )
        return {"models": [{"slug": "gpt-5.4", "base_instructions": ""}]}

    monkeypatch.setattr(router_module, "_fetch_codex_catalog", fetch_catalog)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert configured.exit_code == removed.exit_code == 0
    restored = tomllib.loads(config_path.read_text())
    assert restored["model"] == "edited-during-discovery"
    assert restored["features"]["web_search"] is True


def test_refresh_preserves_a_model_changed_during_catalog_discovery(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"
    real_fetch = router_module._fetch_codex_catalog

    def fetch_catalog(*args, **kwargs):
        config_path.write_text(
            config_path.read_text().replace('model = "a"', 'model = "b"')
        )
        return real_fetch(*args, **kwargs)

    monkeypatch.setattr(router_module, "_fetch_codex_catalog", fetch_catalog)

    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert tomllib.loads(config_path.read_text())["model"] == "b"


def test_configure_codex_replaces_quoted_router_provider(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    config_path.write_text(
        """["model_providers" . 'ramp-router']
name = "Stale"
base_url = "https://stale.example.com"
"""
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0
    config = tomllib.loads(config_path.read_text())
    assert config["model_providers"]["ramp-router"]["base_url"] == ROUTER_BASE_URL
    assert "https://stale.example.com" not in config_path.read_text()


def test_codex_router_names_preserves_active_gateway_and_survives_configure(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    path = tmp_path / "config.toml"
    original = """model_provider = "gateway"
["model_providers".'ramp-router']
name = "Ramp Router"
[model_providers.ramp-router.auth]
command = "/bin/cat"
[model_providers.gateway]
name = "Dev"
requires_openai_auth = true
http_headers = { X-Gateway-Key = "local-token" }
[model_providers.other]
name = "Other"
"""
    path.write_text(original)
    runner = CliRunner()
    args = ["codex", "router-names", "--gateway", "gateway", "--agent"]
    assert runner.invoke(cli, [*args, "--dry-run"]).exit_code == 0
    assert path.read_text() == original
    expected = tomllib.loads(original)
    expected["model_providers"]["ramp-router"]["name"] = "Ramp Router (Legacy)"
    expected["model_providers"]["gateway"]["name"] = "Ramp Router"
    for changed in (True, False):
        result = runner.invoke(cli, args)
        assert result.exit_code == 0, result.output
        assert json.loads(result.output)["data"][0]["updated"] is changed
        assert tomllib.loads(path.read_text()) == expected

    _mock_models(monkeypatch)
    result = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    assert result.exit_code == 0, result.output
    providers = tomllib.loads(path.read_text())["model_providers"]
    assert providers["ramp-router"]["name"] == "Ramp Router (Legacy)"
    assert providers["gateway"] == expected["model_providers"]["gateway"]


def _cost_hook_groups(codex_home):
    config = tomllib.loads((codex_home / "config.toml").read_text())
    hooks = config.get("hooks", {})
    # The Stop event also carries the managed sync group that resets the
    # admin default model; these tests are about the cost hook's group.
    return [
        group
        for group in hooks.get("Stop", [])
        if not any(
            router_module.command_runs_session_sync(
                entry.get("command", ""), router_module.SYNC_HOOK_STOP_EVENT
            )
            for entry in group.get("hooks", [])
            if isinstance(entry, dict)
        )
    ]


def _stop_sync_hook_groups(codex_home):
    config = tomllib.loads((codex_home / "config.toml").read_text())
    return [
        group
        for group in config.get("hooks", {}).get("Stop", [])
        if any(
            router_module.command_runs_session_sync(
                entry.get("command", ""), router_module.SYNC_HOOK_STOP_EVENT
            )
            for entry in group.get("hooks", [])
            if isinstance(entry, dict)
        )
    ]


@_HOOKS_ARE_POSIX_ONLY
def test_configure_codex_installs_the_cost_hook(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    hook = codex_home / "codex-cost-hook"
    assert hook.read_text() == _COST_HOOK_SCRIPT
    assert hook.stat().st_mode & stat.S_IXUSR
    groups = _cost_hook_groups(codex_home)
    assert len(groups) == 1
    (entry,) = groups[0]["hooks"]
    assert entry["type"] == "command"
    # The key is read at run time from the private file, never inline.
    assert str(codex_home / "ramp-router-key") in entry["command"]
    assert "router-secret" not in entry["command"]
    assert "ROUTER_BASE_URL=https://app.router.com" in entry["command"]
    assert entry["command"].endswith(str(hook))
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert state["cost_hook_managed"] is True


@_HOOKS_ARE_POSIX_ONLY
def test_a_repeat_configure_keeps_one_cost_hook_beside_the_users_hooks(
    tmp_path, monkeypatch
):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    theirs = '[[hooks.Stop]]\nhooks = [{ type = "command", command = "/home/me/notify.sh" }]\n'
    (codex_home / "config.toml").write_text(theirs)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    for _ in range(2):
        result = runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        )
        assert result.exit_code == 0, result.output

    groups = _cost_hook_groups(codex_home)
    commands = [group["hooks"][0]["command"] for group in groups]
    assert commands.count("/home/me/notify.sh") == 1
    assert sum("codex-cost-hook" in command for command in commands) == 1


@_HOOKS_ARE_POSIX_ONLY
def test_refresh_replaces_a_stale_installed_cost_hook(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    first = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert first.exit_code == 0, first.output

    stale = "#!/usr/bin/env python3\nprint('stale')\n"
    (codex_home / "codex-cost-hook").write_text(stale)
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert (codex_home / "codex-cost-hook").read_text() == _COST_HOOK_SCRIPT


@_HOOKS_ARE_POSIX_ONLY
def test_a_failed_hook_download_on_refresh_keeps_the_installed_hook(
    tmp_path, monkeypatch
):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    _mock_models(monkeypatch, cost_hook=None)
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert (
        "Skipping the Codex Router cost hook: it could not be downloaded from "
        "https://app.router.com/codex-cost-hook." in refreshed.output
    )
    # The working copy and its registration survive the failed download.
    assert (codex_home / "codex-cost-hook").read_text() == _COST_HOOK_SCRIPT
    assert len(_cost_hook_groups(codex_home)) == 1


@_HOOKS_ARE_POSIX_ONLY
def test_a_failed_hook_download_on_configure_defers_to_the_next_refresh(
    tmp_path, monkeypatch
):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, cost_hook=None)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert "Skipping the Codex Router cost hook" in configured.output
    assert not (codex_home / "codex-cost-hook").exists()
    # Never register a Stop hook pointing at a file that was not installed.
    assert _cost_hook_groups(codex_home) == []

    _mock_models(monkeypatch)
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert (codex_home / "codex-cost-hook").read_text() == _COST_HOOK_SCRIPT
    assert len(_cost_hook_groups(codex_home)) == 1
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert state["cost_hook_managed"] is True


@_HOOKS_ARE_POSIX_ONLY
def test_a_missing_python3_skips_the_cost_hook(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module.shutil, "which", lambda name: None)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert "python3 was not found" in result.output
    assert not (codex_home / "codex-cost-hook").exists()
    assert _cost_hook_groups(codex_home) == []


@_HOOKS_ARE_POSIX_ONLY
def test_a_manual_cost_hook_registration_is_not_duplicated(tmp_path, monkeypatch):
    # The exploded spelling already answers Stop; a second group would too.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    manual = (
        "[[hooks.Stop]]\n"
        "[[hooks.Stop.hooks]]\n"
        'type = "command"\n'
        'command = "~/.codex/codex-cost-hook"\n'
    )
    (codex_home / "config.toml").write_text(manual)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    config_text = (codex_home / "config.toml").read_text()
    assert 'command = "~/.codex/codex-cost-hook"' in config_text
    assert "ROUTER_API_KEY" not in config_text
    groups = _cost_hook_groups(codex_home)
    assert (
        sum("codex-cost-hook" in group["hooks"][0]["command"] for group in groups) == 1
    )
    # The script itself still refreshes so the manual setup gets fixes too.
    assert (codex_home / "codex-cost-hook").read_text() == _COST_HOOK_SCRIPT


_SHARED_STOP_GROUP = (
    "[[hooks.Stop]]\n"
    'hooks = [{ type = "command", command = "/home/me/notify.sh" }, '
    '{ type = "command", command = "~/.codex/codex-cost-hook" }]\n'
)


@_HOOKS_ARE_POSIX_ONLY
def test_a_shared_stop_group_is_preserved_verbatim(tmp_path, monkeypatch):
    # A group carrying the user's own hooks beside the cost hook is theirs.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(_SHARED_STOP_GROUP)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    config_text = (codex_home / "config.toml").read_text()
    assert _SHARED_STOP_GROUP.strip() in config_text
    # The preserved group already answers Stop; nothing is appended.
    assert "ROUTER_API_KEY" not in config_text
    groups = _cost_hook_groups(codex_home)
    assert len(groups) == 1
    # The script itself still refreshes so the shared setup gets fixes too.
    assert (codex_home / "codex-cost-hook").read_text() == _COST_HOOK_SCRIPT


@_HOOKS_ARE_POSIX_ONLY
def test_unconfigure_leaves_a_shared_stop_group_and_its_script(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(_SHARED_STOP_GROUP)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _SHARED_STOP_GROUP.strip() in (codex_home / "config.toml").read_text()
    # The user's group still runs the script, so the file stays.
    assert (codex_home / "codex-cost-hook").exists()


@_HOOKS_ARE_POSIX_ONLY
def test_a_solo_handwritten_cost_hook_group_is_replaced_in_place(tmp_path, monkeypatch):
    # A solo cost-hook group is upgraded in place rather than duplicated.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    solo = (
        "[[hooks.Stop]]\n"
        'hooks = [{ type = "command", command = "~/.codex/codex-cost-hook" }]\n'
    )
    (codex_home / "config.toml").write_text(solo)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    groups = _cost_hook_groups(codex_home)
    assert len(groups) == 1
    (entry,) = groups[0]["hooks"]
    assert str(codex_home / "ramp-router-key") in entry["command"]
    assert (
        'command = "~/.codex/codex-cost-hook"'
        not in (codex_home / "config.toml").read_text()
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _cost_hook_groups(codex_home) == []
    assert not (codex_home / "codex-cost-hook").exists()


@_HOOKS_ARE_POSIX_ONLY
def test_a_wrapper_hook_that_resembles_the_script_is_not_claimed(tmp_path, monkeypatch):
    # The user's own script merely contains the managed name.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    wrapper = (
        "[[hooks.Stop]]\n"
        'hooks = [{ type = "command", command = "/home/me/codex-cost-hook-wrapper" }]\n'
    )
    (codex_home / "config.toml").write_text(wrapper)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert wrapper.strip() in (codex_home / "config.toml").read_text()
    groups = _cost_hook_groups(codex_home)
    commands = [group["hooks"][0]["command"] for group in groups]
    assert commands.count("/home/me/codex-cost-hook-wrapper") == 1
    # The wrapper is not a registration, so the real one is appended beside it.
    assert sum(str(codex_home / "codex-cost-hook") in item for item in commands) == 1

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    groups = _cost_hook_groups(codex_home)
    # Only the managed group is removed; the file-deletion guard errs broad.
    assert [group["hooks"][0]["command"] for group in groups] == [
        "/home/me/codex-cost-hook-wrapper"
    ]
    assert (codex_home / "codex-cost-hook").exists()


@_HOOKS_ARE_POSIX_ONLY
def test_a_hook_passing_the_script_to_another_program_is_not_claimed(
    tmp_path, monkeypatch
):
    # backup-tool references the script without executing it.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    reference = (
        "[[hooks.Stop]]\n"
        'hooks = [{ type = "command", command = "backup-tool ~/.codex/codex-cost-hook" }]\n'
    )
    (codex_home / "config.toml").write_text(reference)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert reference.strip() in (codex_home / "config.toml").read_text()
    groups = _cost_hook_groups(codex_home)
    commands = [group["hooks"][0]["command"] for group in groups]
    assert commands.count("backup-tool ~/.codex/codex-cost-hook") == 1
    assert (
        sum(item.endswith(str(codex_home / "codex-cost-hook")) for item in commands)
        == 1
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert reference.strip() in (codex_home / "config.toml").read_text()
    assert (codex_home / "codex-cost-hook").exists()


def test_command_runs_cost_hook_identifies_the_executable(tmp_path):
    runs = router_module._command_runs_cost_hook
    assert runs("~/.codex/codex-cost-hook")
    assert runs(router_module._codex_cost_hook_command(tmp_path / ".codex"))
    # env wrappers and their assignments are skipped through.
    assert runs("env ROUTER_API_KEY=key ~/.codex/codex-cost-hook")
    assert runs("/usr/bin/env ~/.codex/codex-cost-hook")
    # An unparsed env option bails out as not-ours.
    assert not runs("env -i ~/.codex/codex-cost-hook")
    assert not runs("env")
    # References are not executions, env-wrapped or not.
    assert not runs("backup-tool ~/.codex/codex-cost-hook")
    assert not runs("env backup-tool ~/.codex/codex-cost-hook")
    assert not runs("/home/me/codex-cost-hook-wrapper")
    # Nothing after the assignments, or nothing readable, is not ours.
    assert not runs("ROUTER_BASE_URL=https://app.router.com")
    assert not runs("")
    assert not runs("'unbalanced")


@_HOOKS_ARE_POSIX_ONLY
def test_an_env_wrapped_solo_registration_is_owned(tmp_path, monkeypatch):
    # env plus assignments still executes the script, so the solo group is
    # replaced in place rather than duplicated.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    solo = (
        "[[hooks.Stop]]\n"
        'hooks = [{ type = "command", '
        'command = "env ROUTER_API_KEY=key ~/.codex/codex-cost-hook" }]\n'
    )
    (codex_home / "config.toml").write_text(solo)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    groups = _cost_hook_groups(codex_home)
    assert len(groups) == 1
    (entry,) = groups[0]["hooks"]
    assert str(codex_home / "ramp-router-key") in entry["command"]
    assert "env ROUTER_API_KEY=key" not in (codex_home / "config.toml").read_text()

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _cost_hook_groups(codex_home) == []


@_HOOKS_ARE_POSIX_ONLY
def test_an_env_option_hook_is_preserved_as_the_users(tmp_path, monkeypatch):
    # env options are not parsed, so the group is conservatively unrecognized.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    optioned = (
        "[[hooks.Stop]]\n"
        'hooks = [{ type = "command", command = "env -i ~/.codex/codex-cost-hook" }]\n'
    )
    (codex_home / "config.toml").write_text(optioned)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert optioned.strip() in (codex_home / "config.toml").read_text()
    groups = _cost_hook_groups(codex_home)
    commands = [group["hooks"][0]["command"] for group in groups]
    assert commands.count("env -i ~/.codex/codex-cost-hook") == 1
    # Unrecognized also means not registered, so the managed entry is added.
    assert (
        sum(item.endswith(str(codex_home / "codex-cost-hook")) for item in commands)
        == 1
    )


def test_an_inline_hooks_table_skips_cost_hook_registration(tmp_path, monkeypatch):
    # An inline Stop array cannot take another [[hooks.Stop]] group.
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    inline = (
        "[hooks]\n"
        'Stop = [{ hooks = [{ type = "command", command = "/home/me/notify.sh" }] }]\n'
    )
    (codex_home / "config.toml").write_text(inline)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert "Skipping the Codex Router cost hook" in result.output
    groups = _cost_hook_groups(codex_home)
    assert [group["hooks"][0]["command"] for group in groups] == ["/home/me/notify.sh"]


def test_unconfigure_removes_the_cost_hook(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    theirs = '[[hooks.Stop]]\nhooks = [{ type = "command", command = "/home/me/notify.sh" }]\n'
    (codex_home / "config.toml").write_text(theirs)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert not (codex_home / "codex-cost-hook").exists()
    groups = _cost_hook_groups(codex_home)
    # The user's own Stop hook survives; only the managed group is removed.
    assert [group["hooks"][0]["command"] for group in groups] == ["/home/me/notify.sh"]


def test_unconfigure_removes_the_version_nudge_state(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    state_dir = config_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "installed-version").write_text("0.1.0")
    (state_dir / "server-recommended-version").write_text("9.9.9")

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert not (state_dir / "installed-version").exists()
    assert not (state_dir / "server-recommended-version").exists()


def test_unconfigure_keeps_the_version_nudge_state_while_a_setup_remains(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    _mock_models(monkeypatch)
    runner = CliRunner()
    for client, args in (
        ("codex", ["--api-key", "router-secret"]),
        ("claude-code", ["--api-key", "router-secret"]),
    ):
        configured = runner.invoke(
            cli, ["--human", "router", "configure", client, *args]
        )
        assert configured.exit_code == 0, configured.output
    state_dir = config_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "installed-version").write_text("0.1.0")
    (state_dir / "server-recommended-version").write_text("9.9.9")

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    # Claude Code still has a Router setup: its next session-start notice
    # reads the server recommendation from this file before any cost-hook
    # turn could re-record it, so removing Codex must leave it in place.
    assert (state_dir / "installed-version").read_text() == "0.1.0"
    assert (state_dir / "server-recommended-version").read_text() == "9.9.9"


def test_unconfigure_keeps_the_version_nudge_state_while_cowork_remains(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    # A Cowork setup leaves no client receipt; its state file is the evidence.
    cowork_state = claude_cowork.state_path()
    cowork_state.parent.mkdir(parents=True, exist_ok=True)
    cowork_state.write_text("{}")
    state_dir = config_dir()
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "installed-version").write_text("0.1.0")
    (state_dir / "server-recommended-version").write_text("9.9.9")

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert (state_dir / "installed-version").read_text() == "0.1.0"
    assert (state_dir / "server-recommended-version").read_text() == "9.9.9"


@_HOOKS_ARE_POSIX_ONLY
def test_unconfigure_keeps_a_cost_hook_a_manual_registration_still_runs(
    tmp_path, monkeypatch
):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    manual = (
        "[[hooks.Stop]]\n"
        "[[hooks.Stop.hooks]]\n"
        'type = "command"\n'
        'command = "~/.codex/codex-cost-hook"\n'
    )
    (codex_home / "config.toml").write_text(manual)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    # The user's registration still points at the script, so the file stays.
    assert (codex_home / "codex-cost-hook").exists()
    assert (
        'command = "~/.codex/codex-cost-hook"'
        in (codex_home / "config.toml").read_text()
    )


@_HOOKS_ARE_POSIX_ONLY
def test_the_cost_hook_uses_the_overridden_router_origin(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://router.example/v1")
    _mock_models(monkeypatch, base_url="https://router.example/v1")

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    (group,) = _cost_hook_groups(codex_home)
    # A base-URL override names a single-origin deployment.
    assert "ROUTER_BASE_URL=https://router.example" in group["hooks"][0]["command"]


@_HOOKS_ARE_POSIX_ONLY
def test_configure_targets_the_deployment_named_by_flags(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, base_url="https://internal-api.router.com/v1")

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--api-key",
            "router-secret",
            "--base-url",
            "https://internal-api.router.com/v1/",
            "--ui-url",
            "https://internal.router.com",
        ],
    )

    assert result.exit_code == 0, result.output
    config = tomllib.loads((codex_home / "config.toml").read_text())
    provider = config["model_providers"]["ramp-router"]
    assert provider["base_url"] == "https://internal-api.router.com/v1"
    (group,) = _cost_hook_groups(codex_home)
    assert "ROUTER_BASE_URL=https://internal.router.com" in group["hooks"][0]["command"]


def test_configure_rejects_a_plaintext_deployment_url():
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--api-key",
            "router-secret",
            "--ui-url",
            "http://router.example",
        ],
    )

    assert result.exit_code == 2
    assert "Invalid value for '--ui-url'" in result.output
    assert "HTTPS" in result.output


def test_keyless_repeat_configure_with_a_deployment_override_reconfigures(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    _mock_models(monkeypatch)
    runner = CliRunner()
    first = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )
    assert first.exit_code == 0, first.output
    _mock_models(monkeypatch, base_url="https://internal-api.router.com/v1")

    result = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code"]
        + ["--base-url", "https://internal-api.router.com/v1"],
    )

    assert result.exit_code == 0, result.output
    settings = json.loads((tmp_path / "claude" / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_BASE_URL"] == "https://internal-api.router.com"


def test_configure_rejects_a_gateway_url_without_the_v1_path():
    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
        + ["--base-url", "https://internal-api.router.com"],
    )

    assert result.exit_code == 2
    assert "Invalid value for '--base-url': must end in /v1" in result.output


def _sync_hook_groups(codex_home):
    config = tomllib.loads((codex_home / "config.toml").read_text())
    return config.get("hooks", {}).get("SessionStart", [])


def _configure_agent(client):
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", client, "--api-key", "router-secret"]
    )
    assert result.exit_code == 0, result.output
    return result


def _unconfigure_agent(client):
    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure", client])
    assert result.exit_code == 0, result.output
    return result


def _refresh_agents():
    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert result.exit_code == 0, result.output
    return result


@_HOOKS_ARE_POSIX_ONLY
def test_configure_codex_registers_the_session_sync_hook(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    _configure_agent("codex")

    (group,) = _sync_hook_groups(codex_home)
    assert group["matcher"] == "startup|resume"
    (entry,) = group["hooks"]
    assert entry["type"] == "command"
    assert entry["command"] == router_module.session_sync_hook_command("codex")
    assert entry["command"].endswith("--client codex || true")
    # The Stop cost hook and the SessionStart sync hook coexist in one file.
    assert len(_cost_hook_groups(codex_home)) == 1
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    # The receipt records the exact rendering, which is what makes this group
    # — and no user-authored one — replaceable and removable later.
    assert state["session_sync_hook"] == router_module._sync_hook_chunk_digest(
        router_module._render_codex_sync_hook_group(entry["command"])
    )
    # The Stop group reruns the sync after every turn, receipt-recorded the
    # same way so refresh can repair it and unconfigure can remove it.
    (stop_group,) = _stop_sync_hook_groups(codex_home)
    assert "matcher" not in stop_group
    (stop_entry,) = stop_group["hooks"]
    assert stop_entry["command"] == router_module.session_sync_hook_command(
        "codex", router_module.SYNC_HOOK_STOP_EVENT
    )
    assert stop_entry["command"].endswith("--client codex --event stop || true")
    assert state["stop_sync_hook"] == router_module._sync_hook_chunk_digest(
        router_module._render_codex_stop_sync_hook_group(stop_entry["command"])
    )


def test_refresh_repairs_a_stale_codex_sync_hook_path(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _configure_agent("codex")

    moved = "[ -x /new/home/ramp ] && /new/home/ramp router sync --hook || true"
    moved_stop = (
        "[ -x /new/home/ramp ] && /new/home/ramp router sync --hook "
        "--client codex --event stop || true"
    )
    monkeypatch.setattr(
        router_module,
        "session_sync_hook_command",
        lambda _client, event=None: moved_stop if event else moved,
    )
    _refresh_agents()

    (group,) = _sync_hook_groups(codex_home)
    assert group["hooks"][0]["command"] == moved
    # The Stop group moves with it.
    (stop_group,) = _stop_sync_hook_groups(codex_home)
    assert stop_group["hooks"][0]["command"] == moved_stop


@_HOOKS_ARE_POSIX_ONLY
def test_a_manual_sync_hook_registration_is_not_duplicated(tmp_path, monkeypatch):
    # The exploded spelling already answers SessionStart; a second group
    # would run the sync twice per session start.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    manual = (
        "[[hooks.SessionStart]]\n"
        "[[hooks.SessionStart.hooks]]\n"
        'type = "command"\n'
        'command = "~/.local/bin/ramp router sync --hook"\n'
    )
    (codex_home / "config.toml").write_text(manual)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    _configure_agent("codex")

    (group,) = _sync_hook_groups(codex_home)
    assert group["hooks"][0]["command"] == "~/.local/bin/ramp router sync --hook"
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert state["session_sync_hook"] == "user-managed"

    # And the user's registration survives unconfigure untouched.
    _unconfigure_agent("codex")
    (group,) = _sync_hook_groups(codex_home)
    assert group["hooks"][0]["command"] == "~/.local/bin/ramp router sync --hook"


@pytest.mark.parametrize(
    "command", ["echo 'router sync --hook'", "ramp router sync --hooked"]
)
def test_codex_hook_detection_ignores_commands_that_only_mention_sync(command):
    config = {"hooks": {"SessionStart": [{"hooks": [{"command": command}]}]}}

    assert not router_module._codex_sync_hook_registered(config)


def test_unconfigure_spares_a_sync_group_the_user_added_after_configure(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _configure_agent("codex")
    config_path = codex_home / "config.toml"
    theirs = (
        "\n[[hooks.SessionStart]]\n"
        'matcher = "resume"\n'
        'hooks = [{ type = "command", command = "/theirs/ramp router sync --hook" }]\n'
    )
    config_path.write_text(config_path.read_text() + theirs)

    _unconfigure_agent("codex")

    # Only the receipt-recorded group is removed; the one the user authored
    # after Router was configured stays, marker and all.
    (group,) = _sync_hook_groups(codex_home)
    assert group["hooks"][0]["command"] == "/theirs/ramp router sync --hook"


@_HOOKS_ARE_POSIX_ONLY
def test_codex_hook_ownership_consumes_only_one_identical_group(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    config_path = codex_home / "config.toml"
    (managed,) = _sync_hook_groups(codex_home)
    duplicate = router_module._render_codex_sync_hook_group(
        managed["hooks"][0]["command"]
    )
    config_path.write_text(config_path.read_text() + "\n" + duplicate)

    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0, refreshed.output
    assert len(_sync_hook_groups(codex_home)) == 1
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert state["session_sync_hook"] == "user-managed"

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])
    assert removed.exit_code == 0, removed.output
    assert len(_sync_hook_groups(codex_home)) == 1


@_HOOKS_ARE_POSIX_ONLY
def test_an_edited_managed_sync_group_becomes_the_users(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _configure_agent("codex")
    config_path = codex_home / "config.toml"
    edited = config_path.read_text().replace(
        'matcher = "startup|resume"', 'matcher = "startup"'
    )
    config_path.write_text(edited)

    _refresh_agents()
    (group,) = _sync_hook_groups(codex_home)
    # The edit no longer matches the recorded rendering, so refresh neither
    # replaces the group nor adds a duplicate.
    assert group["matcher"] == "startup"

    _unconfigure_agent("codex")
    (group,) = _sync_hook_groups(codex_home)
    assert group["matcher"] == "startup"


def test_no_ramp_entrypoint_skips_codex_sync_hook_registration(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(
        router_module, "session_sync_hook_command", lambda _client, event=None: None
    )

    _configure_agent("codex")

    assert _sync_hook_groups(codex_home) == []
    assert _stop_sync_hook_groups(codex_home) == []
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert "session_sync_hook" not in state
    assert "stop_sync_hook" not in state


def test_unconfigure_removes_the_codex_sync_hook(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    theirs = (
        "[[hooks.SessionStart]]\n"
        'hooks = [{ type = "command", command = "/home/me/context.sh" }]\n'
    )
    (codex_home / "config.toml").write_text(theirs)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _configure_agent("codex")

    _unconfigure_agent("codex")

    groups = _sync_hook_groups(codex_home)
    # The user's own SessionStart hook survives; only the managed group goes.
    assert [group["hooks"][0]["command"] for group in groups] == ["/home/me/context.sh"]
    # And the managed Stop group goes with it.
    assert _stop_sync_hook_groups(codex_home) == []


@_HOOKS_ARE_POSIX_ONLY
def test_configure_claude_registers_the_session_start_sync_hook(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)

    _configure_agent("claude-code")

    settings = json.loads((claude_home / "settings.json").read_text())
    (entry,) = settings["hooks"]["SessionStart"]
    assert entry["matcher"] == "startup|resume"
    (hook,) = entry["hooks"]
    assert hook["type"] == "command"
    assert hook["command"] == router_module.session_sync_hook_command("claude-code")
    assert hook["command"].endswith("--client claude-code || true")
    assert hook["timeout"] == claude_code.SESSION_START_HOOK_TIMEOUT_SECONDS
    state = json.loads((claude_home / "ramp-router-state.json").read_text())
    assert state["session_start_hook"] == entry


def test_unconfigure_claude_removes_only_the_sync_hook(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    theirs = {
        "matcher": "startup",
        "hooks": [{"type": "command", "command": "/home/me/context.sh"}],
    }
    (claude_home / "settings.json").write_text(
        json.dumps({"hooks": {"SessionStart": [theirs]}})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "router-secret",
        ],
    )
    assert configured.exit_code == 0, configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])

    assert removed.exit_code == 0, removed.output
    settings = json.loads((claude_home / "settings.json").read_text())
    assert settings["hooks"] == {"SessionStart": [theirs]}


def test_unconfigure_claude_removes_the_hooks_object_it_created(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    _configure_agent("claude-code")

    _unconfigure_agent("claude-code")

    settings = json.loads((claude_home / "settings.json").read_text())
    assert "hooks" not in settings


def test_unconfigure_restores_previous_codex_settings(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    config_path.write_text(
        f"""model = "existing-model"
model_provider = "existing"
model_catalog_json = "/tmp/existing-models.json"

[model_providers.existing]
name = "Existing"
base_url = "https://example.com/v1"

[model_providers.ramp-router]
name = "Manual Router"
base_url = "{ROUTER_BASE_URL}"
experimental_bearer_token = "original-secret"

[features]
web_search = true
"""
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert configure.exit_code == unconfigure.exit_code == 0
    restored = tomllib.loads(config_path.read_text())
    assert restored["model"] == "existing-model"
    assert restored["model_provider"] == "existing"
    assert restored["model_catalog_json"] == "/tmp/existing-models.json"
    assert restored["model_providers"]["ramp-router"] == {
        "name": "Manual Router",
        "base_url": ROUTER_BASE_URL,
        "experimental_bearer_token": "original-secret",
    }
    assert restored["features"]["web_search"] is True
    assert not (codex_home / "ramp-router-models.json").exists()
    assert not (codex_home / "ramp-router-state.json").exists()
    assert (
        "Removed Ramp Router and restored your previous settings for: Codex."
        in unconfigure.output
    )


def test_unconfigure_preserves_a_router_catalog_the_user_modified(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    config_path.write_text('model_catalog_json = "/tmp/user-models.json"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    assert configured.exit_code == 0, configured.output
    router_catalog = codex_home / router_module.CODEX_ROUTER_CATALOG
    user_edit = '{"models":[{"slug":"user-edited"}]}\n'
    router_catalog.write_text(user_edit)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert router_catalog.read_text() == user_edit
    assert tomllib.loads(config_path.read_text())["model_catalog_json"] == (
        "/tmp/user-models.json"
    )


def test_unconfigure_reports_the_client_error_when_every_restore_fails(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code != 0
    assert (
        "Could not unconfigure Codex: Ramp Router is not configured in Codex."
        in result.output
    )
    assert not isinstance(result.exception, IndexError)


def test_configure_codex_syncs_existing_sessions_and_unconfigure_restores_them(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    session_path = codex_home / "sessions" / "2026" / "07" / "session.jsonl"
    session_path.parent.mkdir(parents=True)
    session_path.write_text(
        json.dumps(
            {
                "timestamp": "2026-07-24T12:00:00Z",
                "type": "session_meta",
                "payload": {
                    "id": "0198398b-443e-7000-8000-000000000001",
                    "model_provider": "openai",
                    "cwd": "/tmp/project",
                },
            }
        )
        + "\n"
        + json.dumps({"type": "response_item", "payload": {}})
        + "\n"
        + json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "0198398b-443e-7000-8000-000000000001",
                    "model_provider": "openai",
                },
            }
        )
        + "\n"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO threads VALUES (?, ?)",
            ("0198398b-443e-7000-8000-000000000001", "openai"),
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert configure.exit_code == 0
    synced_meta = json.loads(session_path.read_text().splitlines()[0])
    assert synced_meta["payload"]["model_provider"] == "ramp-router"
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "ramp-router",
        )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert unconfigure.exit_code == 0
    restored_meta = json.loads(session_path.read_text().splitlines()[0])
    assert restored_meta["payload"]["model_provider"] == "openai"
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "openai",
        )


def test_configure_codex_syncs_session_without_provider(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    session_path = codex_home / "sessions" / "session.jsonl"
    session_path.parent.mkdir(parents=True)
    session_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "0198398b-443e-7000-8000-000000000002"},
            }
        )
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    assert configure.exit_code == 0
    assert (
        json.loads(session_path.read_text().splitlines()[0])["payload"][
            "model_provider"
        ]
        == "ramp-router"
    )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])
    assert unconfigure.exit_code == 0
    assert (
        "model_provider"
        not in json.loads(session_path.read_text().splitlines()[0])["payload"]
    )


def test_configure_codex_syncs_indexed_compressed_session(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    sessions_dir = codex_home / "sessions"
    sessions_dir.mkdir(parents=True)
    rollout_path = sessions_dir / "session.jsonl"
    compressed_path = sessions_dir / "session.jsonl.zst"
    transcript = (
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "0198398b-443e-7000-8000-000000000003",
                    "model_provider": "openai",
                },
            }
        )
        + "\n"
    )
    compressed_path.write_bytes(
        zstandard.ZstdCompressor().compress(transcript.encode("utf-8"))
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO threads VALUES (?, ?, ?)",
            (
                "0198398b-443e-7000-8000-000000000003",
                str(rollout_path),
                "openai",
            ),
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )
    assert configure.exit_code == 0
    with zstandard.ZstdDecompressor().stream_reader(
        io.BytesIO(compressed_path.read_bytes())
    ) as reader:
        synced = reader.read()
    assert json.loads(synced)["payload"]["model_provider"] == "ramp-router"
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "ramp-router",
        )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])
    assert unconfigure.exit_code == 0
    with zstandard.ZstdDecompressor().stream_reader(
        io.BytesIO(compressed_path.read_bytes())
    ) as reader:
        restored = reader.read()
    assert json.loads(restored)["payload"]["model_provider"] == "openai"
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "openai",
        )


def test_configure_codex_syncs_sessions_for_existing_router_setup(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    sessions_dir = codex_home / "sessions"
    sessions_dir.mkdir(parents=True)
    session_path = sessions_dir / "session.jsonl"
    session_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "0198398b-443e-7000-8000-000000000004",
                    "model_provider": "openai",
                },
            }
        )
        + "\n"
    )
    state_path = codex_home / "ramp-router-state.json"
    state_path.write_text(
        json.dumps({"root": {}, "provider": [], "sessions": []}) + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0
    assert (
        json.loads(session_path.read_text().splitlines()[0])["payload"][
            "model_provider"
        ]
        == "ramp-router"
    )
    assert json.loads(state_path.read_text())["sessions"][0]["id"] == (
        "0198398b-443e-7000-8000-000000000004"
    )


def test_configure_codex_repairs_index_on_retry(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    sessions_dir = codex_home / "sessions"
    sessions_dir.mkdir(parents=True)
    session_id = "0198398b-443e-7000-8000-000000000006"
    session_path = sessions_dir / "session.jsonl"
    session_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": session_id, "model_provider": "ramp-router"},
            }
        )
        + "\n"
    )
    (codex_home / "ramp-router-state.json").write_text(
        json.dumps(
            {
                "root": {},
                "provider": [],
                "sessions": [
                    {
                        "path": "sessions/session.jsonl",
                        "id": session_id,
                        "transcript_updated": True,
                        "had_model_provider": True,
                        "model_provider": "openai",
                        "index_model_provider": "openai",
                    }
                ],
            }
        )
        + "\n"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT NOT NULL)"
        )
        database.execute("INSERT INTO threads VALUES (?, ?)", (session_id, "openai"))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "ramp-router",
        )


def test_configure_codex_aborts_if_transcript_changes(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    session_path = codex_home / "sessions" / "session.jsonl"
    session_path.parent.mkdir(parents=True)
    session_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "0198398b-443e-7000-8000-000000000007",
                    "model_provider": "openai",
                },
            }
        )
        + "\n"
    )
    original_copy = router_module._copy_codex_session

    def copy_with_concurrent_append(*args, **kwargs):
        original_copy(*args, **kwargs)
        with session_path.open("a") as session:
            session.write(json.dumps({"type": "response_item", "payload": {}}) + "\n")

    monkeypatch.setattr(
        router_module, "_copy_codex_session", copy_with_concurrent_append
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code != 0
    assert "Close Codex and try again" in result.output
    assert (
        json.loads(session_path.read_text().splitlines()[0])["payload"][
            "model_provider"
        ]
        == "openai"
    )
    assert (
        json.loads(session_path.read_text().splitlines()[-1])["type"] == "response_item"
    )


def test_unconfigure_codex_rolls_sessions_back_if_config_write_fails(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    session_path = codex_home / "sessions" / "session.jsonl"
    session_path.parent.mkdir(parents=True)
    session_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {
                    "id": "0198398b-443e-7000-8000-000000000008",
                    "model_provider": "openai",
                },
            }
        )
        + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex"],
            input="router-secret\n",
        ).exit_code
        == 0
    )
    config_path = codex_home / "config.toml"
    original_write = router_module._write_private_file

    def fail_config_write(path, content):
        if path == config_path:
            raise OSError("read-only config")
        original_write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_config_write)

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code != 0
    assert (
        json.loads(session_path.read_text().splitlines()[0])["payload"][
            "model_provider"
        ]
        == "ramp-router"
    )
    assert (codex_home / "ramp-router-state.json").exists()


def test_unconfigure_codex_preserves_newer_session_provider(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    session_path = codex_home / "sessions" / "session.jsonl"
    session_path.parent.mkdir(parents=True)
    session_id = "0198398b-443e-7000-8000-000000000009"
    session_path.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": session_id, "model_provider": "openai"},
            }
        )
        + "\n"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT NOT NULL)"
        )
        database.execute("INSERT INTO threads VALUES (?, ?)", (session_id, "openai"))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex"],
            input="router-secret\n",
        ).exit_code
        == 0
    )
    metadata = json.loads(session_path.read_text())
    metadata["payload"]["model_provider"] = "new-provider"
    session_path.write_text(json.dumps(metadata) + "\n")
    with sqlite3.connect(database_path) as database:
        database.execute(
            "UPDATE threads SET model_provider = 'new-provider' WHERE id = ?",
            (session_id,),
        )

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code == 0
    assert json.loads(session_path.read_text())["payload"]["model_provider"] == (
        "new-provider"
    )
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "new-provider",
        )


def test_configure_codex_requires_interactive_input(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))

    result = CliRunner().invoke(cli, ["--agent", "router", "configure"])

    assert result.exit_code != 0
    assert (
        "Pass --setup-file or --api-key when using non-interactive mode"
        in result.output
    )
    assert "https://app.router.com" in result.output
    assert not (tmp_path / "codex" / "config.toml").exists()


@pytest.mark.parametrize(
    ("change", "connection_changed"),
    [
        ("key", True),
        ("base-url", True),
        ("first-setup", True),
        ("disable-router", True),
        ("model", False),
        ("headers", False),
    ],
)
def test_codex_connection_fingerprint_tracks_only_the_router_connection(
    tmp_path, monkeypatch, change, connection_changed
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    config_path = tmp_path / "config.toml"
    key_path = tmp_path / "ramp-router-key"
    config = (
        'model_provider = "ramp-router"\n'
        'model = "gpt-5.4"\n'
        "[model_providers.ramp-router]\n"
        f'base_url = "{ROUTER_BASE_URL}"\n'
        'http_headers = { "X-Gateway-Ramp-Cli-Version" = "old-version" }\n'
    )
    if change != "first-setup":
        config_path.write_text(config)
        key_path.write_text("saved-router-secret\n")
    args = ["--quiet", "--no-input", "router", "codex-connection-fingerprint"]
    before = CliRunner().invoke(cli, args)
    assert before.exit_code == 0, before.output

    replacements = {
        "base-url": (ROUTER_BASE_URL, "https://internal-api.router.com/v1"),
        "disable-router": (
            'model_provider = "ramp-router"',
            'model_provider = "openai"',
        ),
        "model": ("gpt-5.4", "gpt-5.5"),
        "headers": ("old-version", "new-version"),
    }
    if change in replacements:
        config = config.replace(*replacements[change])
    config_path.write_text(config)
    key_path.write_text(
        "replacement-router-secret\n" if change == "key" else "saved-router-secret\n"
    )
    after = CliRunner().invoke(cli, args)
    assert after.exit_code == 0, after.output
    assert (before.output != after.output) == connection_changed
    assert "saved-router-secret" not in before.output + after.output
    assert "replacement-router-secret" not in before.output + after.output


@pytest.mark.parametrize("unattended", [False, True])
@pytest.mark.parametrize(
    ("saved_url", "active_url"),
    [
        (ROUTER_BASE_URL, ROUTER_BASE_URL),
        (router_module.LEGACY_ROUTER_BASE_URL, ROUTER_BASE_URL),
        (ROUTER_BASE_URL, router_module.LEGACY_ROUTER_BASE_URL),
        ("https://internal-api.router.com/v1", "https://internal-api.router.com/v1"),
        (
            "https://qa-internal-api.router.com/v1",
            "https://qa-internal-api.router.com/v1",
        ),
    ],
)
def test_configure_reuses_one_existing_router_key_without_browser(
    tmp_path, monkeypatch, saved_url, active_url, unattended
):
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    if active_url != ROUTER_BASE_URL:
        monkeypatch.setenv("RAMP_ROUTER_BASE_URL", active_url)
    (codex_home / "ramp-router-state.json").write_text("{}\n")
    (codex_home / "ramp-router-key").write_text("existing-key\n")
    (codex_home / "config.toml").write_text(
        f'[model_providers.ramp-router]\nbase_url = "{saved_url}"\n'
    )
    _mock_models(monkeypatch, key="existing-key", base_url=active_url)

    def unexpected_browser_setup(*_args, **_kwargs):
        raise AssertionError("browser setup should not run")

    monkeypatch.setattr(
        router_module, "acquire_router_api_key", unexpected_browser_setup
    )
    monkeypatch.setattr(
        router_module, "confirm_router_browser_setup", unexpected_browser_setup
    )
    monkeypatch.setattr(router_module, "_can_prompt", lambda _ctx, _fmt: not unattended)

    class Prompt:
        def ask(self):
            return 0

    captured = {}

    def select(message, **kwargs):
        captured["message"] = message
        captured.update(kwargs)
        return Prompt()

    monkeypatch.setattr(router_module.questionary, "select", select)
    events = []
    monkeypatch.setattr(
        router_module,
        "record_mdm_event",
        lambda event, **attributes: events.append((event, attributes)),
    )

    args = ["--human"]
    if unattended:
        args.append("--no-input")
    args.extend(["router", "configure", "pi"])
    if unattended:
        args.extend(["--reuse-existing-key", "--confirm-browser"])
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    if unattended:
        assert not captured
        assert [event for event, _ in events] == [
            "router_mdm_started",
            "router_mdm_key_lookup",
            "router_mdm_clients_configured",
            "router_mdm_finished",
        ]
        assert events[1][1] == {"outcome": "reused", "saved_by": "codex"}
        assert events[2][1]["key_source"] == "reused"
        assert events[3][1]["outcome"] == "configured"
    else:
        assert not events
        assert captured["message"] == "Choose a Ramp Router API key"
        assert [choice.title for choice in captured["choices"]] == [
            "Reuse existing key used by Codex",
            "Create a new key",
        ]
    assert json.loads((pi_home / "auth.json").read_text())["ramp-router"]["key"] == (
        "existing-key"
    )
    assert "existing-key" not in result.output


@pytest.mark.parametrize("connect", [False, True])
def test_configure_waits_for_macos_confirmation_before_browser_or_config_changes(
    tmp_path, monkeypatch, connect
):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    auth_path = pi_home / "auth.json"
    original_auth = (
        '{"original-provider": {"type": "api_key", "key": "original-key"}}\n'
    )
    auth_path.write_text(original_auth)
    calls = []

    def confirm(url):
        calls.append(("dialog", url))
        return connect

    def acquire(url, *, mdm):
        assert calls == [("dialog", "https://app.router.com")]
        assert mdm is True
        calls.append(("browser", url))
        return "browser-key"

    monkeypatch.setattr(router_module, "confirm_router_browser_setup", confirm)
    monkeypatch.setattr(router_module, "acquire_router_api_key", acquire)
    _mock_models(monkeypatch, key="browser-key")
    events = []
    monkeypatch.setattr(
        router_module,
        "record_mdm_event",
        lambda event, **attributes: events.append((event, attributes)),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "pi",
            "--reuse-existing-key",
            "--confirm-browser",
        ],
    )

    assert events[0] == (
        "router_mdm_started",
        {"router_ui_url": "https://app.router.com", "base_url": ROUTER_BASE_URL},
    )
    assert events[1] == (
        "router_mdm_key_lookup",
        {"outcome": "none_saved", "saved_by": None},
    )
    if connect:
        assert result.exit_code == 0, result.output
        assert calls == [
            ("dialog", "https://app.router.com"),
            ("browser", "https://app.router.com"),
        ]
        assert json.loads(auth_path.read_text())["ramp-router"]["key"] == "browser-key"
        assert events[2:] == [
            (
                "router_mdm_clients_configured",
                {"key_source": "browser", "configured": "pi", "failed": None},
            ),
            (
                "router_mdm_finished",
                {
                    "outcome": "configured",
                    "detail": None,
                    "router_ui_url": "https://app.router.com",
                },
            ),
        ]
    else:
        assert result.exit_code == 3, result.output
        assert calls == [("dialog", "https://app.router.com")]
        assert auth_path.read_text() == original_auth
        assert list(pi_home.iterdir()) == [auth_path]
        assert events[2:] == [
            (
                "router_mdm_finished",
                {
                    "outcome": "deferred",
                    "detail": None,
                    "router_ui_url": "https://app.router.com",
                },
            ),
        ]


def test_router_key_reuse_does_not_cross_into_a_distinct_deployment(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    (codex_home / "ramp-router-state.json").write_text("{}\n")
    (codex_home / "ramp-router-key").write_text("custom-key\n")
    (codex_home / "config.toml").write_text(
        '[model_providers.ramp-router]\nbase_url = "https://custom.example/v1"\n'
    )

    assert router_module._stored_router_api_key_choices() == []


@pytest.mark.parametrize("reuse_existing_key", [False, True])
@pytest.mark.parametrize(
    ("saved_base_url", "saved_key"),
    [
        (ROUTER_BASE_URL, "existing-key"),
        ("https://qa-router.ramp.dev/v1", "existing-key"),
        (ROUTER_BASE_URL, None),
        (ROUTER_BASE_URL, ""),
    ],
)
def test_configure_without_terminal_reuses_only_readable_compatible_keys_when_requested(
    tmp_path, monkeypatch, saved_base_url, saved_key, reuse_existing_key
):
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    codex_home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    (codex_home / "ramp-router-state.json").write_text("{}\n")
    if saved_key is not None:
        (codex_home / "ramp-router-key").write_text(saved_key)
    (codex_home / "config.toml").write_text(
        f'[model_providers.ramp-router]\nbase_url = "{saved_base_url}"\n'
    )
    expected_key = (
        "existing-key"
        if reuse_existing_key and saved_key and saved_base_url == ROUTER_BASE_URL
        else "browser-key"
    )
    _mock_models(monkeypatch, key=expected_key)
    browser_calls = []

    def acquire(url, *, no_browser):
        browser_calls.append((url, no_browser))
        return "browser-key"

    monkeypatch.setattr(router_module, "acquire_router_api_key", acquire)

    args = ["--human", "router", "configure", "pi"]
    if reuse_existing_key:
        args.append("--reuse-existing-key")
    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    assert browser_calls == (
        [] if expected_key == "existing-key" else [("https://app.router.com", False)]
    )
    assert json.loads((pi_home / "auth.json").read_text())["ramp-router"]["key"] == (
        expected_key
    )


@pytest.mark.parametrize("unattended", [False, True])
def test_configure_handles_conflicting_existing_router_keys(
    tmp_path, monkeypatch, unattended
):
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    for home in (codex_home, pi_home):
        home.mkdir()
        (home / "ramp-router-state.json").write_text("{}\n")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    (codex_home / "ramp-router-key").write_text("codex-key\n")
    (codex_home / "config.toml").write_text(
        f'[model_providers.ramp-router]\nbase_url = "{ROUTER_BASE_URL}"\n'
    )
    (pi_home / "auth.json").write_text(
        json.dumps({"ramp-router": {"type": "api_key", "key": "stored-pi-secret"}})
        + "\n"
    )
    (pi_home / "ramp-router-config.json").write_text(
        json.dumps({"baseUrl": ROUTER_BASE_URL}) + "\n"
    )
    _mock_models(monkeypatch, key="browser-key")
    browser_calls = []

    def acquire(url, *, no_browser):
        browser_calls.append((url, no_browser))
        return "browser-key"

    monkeypatch.setattr(router_module, "acquire_router_api_key", acquire)
    monkeypatch.setattr(router_module, "_can_prompt", lambda _ctx, _fmt: not unattended)

    class Prompt:
        def ask(self):
            return "new"

    captured = {}

    def select(_message, **kwargs):
        captured.update(kwargs)
        return Prompt()

    monkeypatch.setattr(router_module.questionary, "select", select)

    args = ["--human", "router", "configure", "codex"]
    if unattended:
        args.append("--reuse-existing-key")
    result = CliRunner().invoke(cli, args)

    if unattended:
        assert result.exit_code == 2, result.output
        assert not browser_calls
        assert not captured
        assert (codex_home / "ramp-router-key").read_text() == "codex-key\n"
        assert "codex-key" not in result.output
        assert "stored-pi-secret" not in result.output
        return

    assert result.exit_code == 0, result.output
    assert [choice.title for choice in captured["choices"]] == [
        "Reuse existing key used by Codex",
        "Reuse existing key used by Pi",
        "Create a new key",
    ]
    assert browser_calls == [("https://app.router.com", False)]
    assert (codex_home / "ramp-router-key").read_text() == "browser-key"


def test_configure_codex_accepts_api_key_flag_noninteractively(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "configure",
            "codex",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["data"][0]["client"] == "codex"
    # The key reaches Codex through the auth command's file, never inline.
    assert (codex_home / "ramp-router-key").read_text() == "router-secret"
    assert (
        tomllib.loads((codex_home / "config.toml").read_text())["model_providers"][
            "ramp-router"
        ]["auth"]["args"]
        == _codex_key_auth(codex_home / "ramp-router-key")["args"]
    )
    assert "router-secret" not in result.output


def test_configure_codex_rejects_empty_api_key_flag(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--api-key",
            " ",
        ],
    )

    assert result.exit_code != 0
    assert "Invalid value for '--api-key': cannot be empty" in result.output
    assert not (codex_home / "config.toml").exists()


def test_configure_codex_rejects_invalid_key_without_writing(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))

    def get(url, **kwargs):
        return httpx.Response(401, request=httpx.Request("GET", url))

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "codex",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "wasn't accepted by Ramp Router" in result.output
    assert "https://app.router.com" in result.output
    assert "router-secret" not in result.output
    assert not (codex_home / "config.toml").exists()


def test_configure_waits_for_a_browser_created_key_to_reach_the_data_plane(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    sleeps = []
    # Three attempts to discover callable models, then the Codex catalog and
    # the Claude Code compact shortlist used by the default Codex view.
    responses = [401, 401, 200, 200, 200]
    model_headers = []

    def get(url, **kwargs):
        if url.endswith(
            (
                "/session-usage/usage/balance?include_strategy_settings=true",
                "/self-service/coding-agent-settings",
            )
        ):
            # The credits line and the Switchyard model push are exercised
            # elsewhere; here the endpoints are simply unavailable.
            return httpx.Response(404, request=httpx.Request("GET", url))
        model_headers.append(kwargs.get("headers", {}))
        status = responses.pop(0)
        payload = (
            {
                "error": {
                    "message": "Invalid API key.",
                    "type": "authentication_error",
                    "code": "invalid_api_key",
                }
            }
            if status == 401
            else {"models": [{"slug": "gpt-5.4", "base_instructions": ""}]}
            if kwargs.get("headers", {}).get("X-Gateway-Client") == "codex"
            else {
                "data": [
                    {
                        "id": "gpt-5.4",
                        "router": _router_metadata("gpt-5.4"),
                    }
                ]
            }
        )
        return httpx.Response(
            status,
            json=payload,
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)
    monkeypatch.setattr(router_module.time, "sleep", sleeps.append)

    configured = CliRunner().invoke(cli, ["--human", "router", "configure", "codex"])

    assert configured.exit_code == 0, configured.output
    assert sleeps == [0.25, 0.5]
    assert not responses
    assert [headers.get("X-Gateway-Client") for headers in model_headers] == [
        None,
        None,
        None,
        "codex",
        None,
    ]
    assert model_headers[-1]["X-Gateway-Model-View"] == "compact"
    assert (codex_home / "ramp-router-key").read_text() == "router-secret"


def test_configure_codex_refuses_malformed_existing_config(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    config_path = codex_home / "config.toml"
    config_path.write_text("this is not = valid toml")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code != 0
    assert "Could not read Codex config" in result.output
    assert config_path.read_text() == "this is not = valid toml"
    assert not (codex_home / "ramp-router-models.json").exists()


def test_configure_opencode_installs_plugin_and_preserves_config(tmp_path, monkeypatch):
    config_path = tmp_path / "opencode" / "opencode.json"
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "existing/model",
                "autoupdate": False,
                "provider": {"existing": {"models": {"model": {}}}},
            }
        )
    )
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )

    assert result.exit_code == 0
    config = json.loads(config_path.read_text())
    assert config["autoupdate"] is False
    assert config["provider"]["existing"] == {"models": {"model": {}}}
    assert "ramp-router" not in config["provider"]
    plugin_path = router_module.integration_package_path("opencode").resolve()
    expected_entry = [
        plugin_path.as_uri(),
        {
            "providerID": "ramp-router",
            "name": "Ramp Router",
            "baseURL": "https://api.router.com/v1",
            # The dashboard origin the plugin's session-usage status
            # display queries; the data plane does not serve it.
            "usageBaseURL": "https://app.router.com",
            "apiKey": "router-secret",
            # OpenCode calls Router directly, so the plugin reports the CLI
            # version recorded here rather than one it could observe.
            "rampCliVersion": __version__,
            "modelView": "all",
            "rampExecutable": _RAMP_EXECUTABLE,
        },
    ]
    assert config["plugin"] == [expected_entry]
    assert config["model"] == "ramp-router/a"
    # OpenCode's TUI loads plugins only from tui.json, so the sidebar entry
    # must be registered there as well, with the same tuple.
    tui_path = router_module._opencode_tui_config_path()
    tui_config = json.loads(tui_path.read_text())
    assert tui_config["$schema"] == "https://opencode.ai/tui.json"
    assert tui_config["plugin"] == [expected_entry]
    assert_mode(tui_path, 0o600)
    assert "Connecting Ramp Router to your coding agent" in result.output
    assert "Connected to: OpenCode" in result.output
    assert (
        "2 models added. Restart any running agents, then pick a model."
        in result.output
    )
    assert "router-secret" not in result.output
    assert_mode(config_path, 0o600)


def test_configure_opencode_derives_usage_origin_from_base_url_override(
    tmp_path, monkeypatch
):
    """A base-URL override names a single-origin deployment serving usage too."""
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://router.internal.example/v1")
    _mock_models(monkeypatch, base_url="https://router.internal.example/v1")

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )

    assert result.exit_code == 0
    options = json.loads(config_path.read_text())["plugin"][0][1]
    assert options["baseURL"] == "https://router.internal.example/v1"
    assert options["usageBaseURL"] == "https://router.internal.example"


def test_unconfigure_opencode_restores_previous_settings(tmp_path, monkeypatch):
    config_path = tmp_path / "opencode.json"
    original = {
        "model": "existing/model",
        "plugin": [
            [
                "@llm-router/opencode-provider",
                {"providerID": "router", "apiKey": "old-secret"},
            ]
        ],
        "provider": {
            "ramp-router": {"name": "Previous Router"},
            "existing": {"models": {}},
        },
    }
    config_path.write_text(json.dumps(original))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )
    tui_path = router_module._opencode_tui_config_path()
    assert tui_path.exists()
    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert configure.exit_code == unconfigure.exit_code == 0
    assert json.loads(config_path.read_text()) == original
    assert not (tmp_path / "ramp-router-state.json").exists()
    # Configure created tui.json, so unconfigure restores its absence.
    assert not tui_path.exists()
    assert (
        "Removed Ramp Router and restored your previous settings for: OpenCode."
        in unconfigure.output
    )


def test_configure_opencode_preserves_foreign_tui_plugins(tmp_path, monkeypatch):
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    tui_path = tmp_path / "custom" / "tui.json"
    tui_path.parent.mkdir()
    monkeypatch.setenv("OPENCODE_TUI_CONFIG", str(tui_path))
    tui_path.write_text(
        json.dumps(
            {
                "theme": "dark",
                "plugin": [
                    "some-other-plugin",
                    ["@llm-router/opencode-provider", {"providerID": "ramp-router"}],
                ],
            }
        )
    )
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )

    assert configure.exit_code == 0
    tui_config = json.loads(tui_path.read_text())
    # The user's file gains no schema rewrite and keeps unrelated plugins;
    # only the stale Router entry is replaced.
    assert "$schema" not in tui_config
    assert tui_config["theme"] == "dark"
    assert tui_config["plugin"][0] == "some-other-plugin"
    assert len(tui_config["plugin"]) == 2
    assert tui_config["plugin"][1][1]["apiKey"] == "router-secret"

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert unconfigure.exit_code == 0
    restored = json.loads(tui_path.read_text())
    # The file predates configure, so it survives with the original Router
    # entry put back beside the untouched foreign plugin.
    assert restored["theme"] == "dark"
    assert restored["plugin"] == [
        "some-other-plugin",
        ["@llm-router/opencode-provider", {"providerID": "ramp-router"}],
    ]


def test_unconfigure_opencode_tolerates_receipt_without_tui_state(
    tmp_path, monkeypatch
):
    """A receipt from before configure wrote tui.json still unconfigures."""
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )
    assert configure.exit_code == 0
    state_path = tmp_path / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    for legacy_missing in (
        "tui_file_present",
        "tui_plugin_present",
        "tui_plugin_entries",
    ):
        state.pop(legacy_missing)
    state_path.write_text(json.dumps(state) + "\n")
    tui_path = router_module._opencode_tui_config_path()
    tui_config = json.loads(tui_path.read_text())
    tui_config["plugin"].insert(0, "user-added-plugin")
    tui_path.write_text(json.dumps(tui_config) + "\n")

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert unconfigure.exit_code == 0
    restored = json.loads(tui_path.read_text())
    # Without a recorded snapshot, only the Router entries this CLI
    # recognizes are stripped; everything else stays exactly as found.
    assert restored["plugin"] == ["user-added-plugin"]
    assert tui_path.exists()


def test_configure_opencode_accepts_jsonc(tmp_path, monkeypatch):
    config_path = tmp_path / "opencode.json"
    config_path.write_text(
        """{
  // OpenCode supports comments and trailing commas.
  "model": "existing/model",
  "autoupdate": false,
}
"""
    )
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )

    assert result.exit_code == 0
    config = json.loads(config_path.read_text())
    assert config["autoupdate"] is False
    assert config["model"] == "ramp-router/gpt-5.4"


def test_unconfigure_opencode_keeps_newer_model_selection(tmp_path, monkeypatch):
    config_path = tmp_path / "opencode.json"
    config_path.write_text(json.dumps({"model": "existing/model"}))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )
    config = json.loads(config_path.read_text())
    config["model"] = "new/provider-model"
    config_path.write_text(json.dumps(config))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert configure.exit_code == unconfigure.exit_code == 0
    assert json.loads(config_path.read_text())["model"] == "new/provider-model"


def test_unconfigure_opencode_keeps_newer_provider_override(tmp_path, monkeypatch):
    """A providers.ramp-router block written after configure is the user's."""
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode.json"
    config_path.write_text(
        json.dumps({"providers": {"ramp-router": {"name": "Old static block"}}})
    )
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )
    assert configure.exit_code == 0
    assert "providers" not in json.loads(config_path.read_text())
    config = json.loads(config_path.read_text())
    config["providers"] = {"ramp-router": {"headers": {"X-Team": "platform"}}}
    config_path.write_text(json.dumps(config))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert unconfigure.exit_code == 0
    # The receipt's snapshot does not overwrite the newer entry.
    assert json.loads(config_path.read_text())["providers"] == {
        "ramp-router": {"headers": {"X-Team": "platform"}}
    }


def _fake_opencode(tmp_path, version: str) -> Path:
    """Stand in for the installed OpenCode binary's --version output.

    A batch file on Windows, which is also how npm installs opencode there.
    """
    script = tmp_path / "bin" / ("opencode.cmd" if WINDOWS else "opencode")
    script.parent.mkdir(exist_ok=True)
    if WINDOWS:
        script.write_text(f"@echo {version}\r\n")
    else:
        script.write_text(f"#!/bin/sh\necho '{version}'\n")
        script.chmod(0o755)
    return script


@pytest.mark.parametrize(
    ("version_output", "expected"),
    [
        ("opencode v2.0.15", 2),
        ("2.1.0", 2),
        ("1.18.32", 1),
        ("opencode 1.18.3", 1),
    ],
)
def test_opencode_major_version_asks_the_binary(
    tmp_path, monkeypatch, version_output, expected
):
    script = _fake_opencode(tmp_path, version_output)
    monkeypatch.setattr(router_module, "_opencode_executable", lambda: str(script))

    assert router_module._opencode_major_version() == expected


def test_opencode_major_version_falls_back_to_cli_json_then_v1(tmp_path, monkeypatch):
    # No binary reachable and no v2 terminal config: keep the v1 layout, so an
    # existing setup is never rewritten into a shape its OpenCode cannot read.
    assert router_module._opencode_major_version() == 1
    cli_path = router_module._opencode_cli_config_path()
    cli_path.parent.mkdir(parents=True, exist_ok=True)
    cli_path.write_text("{}\n")
    # A cli.json is only ever created by a v2 terminal client.
    assert router_module._opencode_major_version() == 2
    # A binary that answers wins over the file.
    script = _fake_opencode(tmp_path, "1.18.32")
    monkeypatch.setattr(router_module, "_opencode_executable", lambda: str(script))
    assert router_module._opencode_major_version() == 1
    # And an explicit override wins over everything.
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    assert router_module._opencode_major_version() == 2


def test_configure_opencode_v2_writes_plugins_objects_and_cli_json(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    config_path.parent.mkdir()
    config_path.write_text(
        json.dumps(
            {
                "$schema": "https://opencode.ai/config.json",
                "model": "existing/model",
                "plugins": ["some-other-plugin"],
                # The hand-written static block a design partner keeps today.
                # v2 layers config providers over plugin-registered ones, so
                # it is lifted out (and restored on unconfigure) rather than
                # left to shadow the discovered catalog.
                "providers": {
                    "ramp-router": {
                        "package": "aisdk:@ai-sdk/openai",
                        "settings": {"baseURL": "https://router-api.ramp.com/v1"},
                    },
                    "existing": {"models": {"model": {}}},
                },
            }
        )
    )
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )

    assert result.exit_code == 0
    config = json.loads(config_path.read_text())
    plugin_path = router_module.integration_package_path("opencode").resolve()
    expected_entry = {
        "package": plugin_path.as_uri(),
        "options": {
            "providerID": "ramp-router",
            "name": "Ramp Router",
            "baseURL": "https://api.router.com/v1",
            "usageBaseURL": "https://app.router.com",
            "apiKey": "router-secret",
            "rampCliVersion": __version__,
            "modelView": "all",
            "rampExecutable": _RAMP_EXECUTABLE,
            # v2's starting model rides with the plugin, which gives it to
            # the agents and the registry, so the config's own ``model``
            # cannot outrank an organization default the plugin applies.
            "defaultModel": "a",
        },
    }
    assert config["plugins"] == ["some-other-plugin", expected_entry]
    assert "plugin" not in config
    assert config["providers"] == {"existing": {"models": {"model": {}}}}
    # The user's own non-Router model stays, and is pointed out.
    assert config["model"] == "existing/model"
    assert 'keeps your own "model": existing/model' in result.output
    assert router_module._configured_model("opencode", config_path) == "a"
    # v2 loads the sidebar from cli.json, never tui.json, and the auto-loaded
    # TUI half of a server plugin gets no options, so the same object goes
    # there too.
    cli_path = router_module._opencode_cli_config_path()
    cli_config = json.loads(cli_path.read_text())
    assert cli_config["$schema"] == "https://opencode.ai/v2/cli.json"
    assert cli_config["plugins"] == [expected_entry]
    assert_mode(cli_path, 0o600)
    assert not router_module._opencode_tui_config_path().exists()
    state = json.loads((tmp_path / "opencode" / "ramp-router-state.json").read_text())
    assert state["opencode_generation"] == 2
    assert state["providers_present"] is True
    assert state["providers"]["package"] == "aisdk:@ai-sdk/openai"
    assert "router-secret" not in result.output

    # The refresh readers understand the v2 object entry.
    assert router_module._stored_router_api_key("opencode", config_path) == (
        "router-secret"
    )
    assert router_module._stored_router_base_url("opencode", config_path) == (
        "https://api.router.com/v1"
    )

    unconfigure = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "opencode"]
    )

    assert unconfigure.exit_code == 0
    restored = json.loads(config_path.read_text())
    assert restored["plugins"] == ["some-other-plugin"]
    assert restored["providers"]["ramp-router"] == {
        "package": "aisdk:@ai-sdk/openai",
        "settings": {"baseURL": "https://router-api.ramp.com/v1"},
    }
    assert restored["model"] == "existing/model"
    # Configure created cli.json, so unconfigure restores its absence.
    assert not cli_path.exists()


def test_configure_opencode_v2_replaces_v1_tuple_left_by_an_upgrade(
    tmp_path, monkeypatch
):
    """A v1-era setup moved to OpenCode v2 is rewritten into the v2 shape."""
    config_path = tmp_path / "opencode" / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    runner = CliRunner()
    v1 = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )
    assert v1.exit_code == 0
    assert "plugin" in json.loads(config_path.read_text())
    tui_path = router_module._opencode_tui_config_path()
    assert tui_path.exists()

    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    v2 = runner.invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
    )

    assert v2.exit_code == 0
    config = json.loads(config_path.read_text())
    # The tuple is gone rather than left for v2 to normalize into a second
    # registration of the same provider.
    assert "plugin" not in config
    assert config["plugins"][0]["package"] == (
        router_module.integration_package_path("opencode").resolve().as_uri()
    )
    cli_config = json.loads(router_module._opencode_cli_config_path().read_text())
    assert cli_config["plugins"][0]["options"]["apiKey"] == "router-secret"

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert unconfigure.exit_code == 0
    assert "plugin" not in json.loads(config_path.read_text())
    assert "plugins" not in json.loads(config_path.read_text())
    # Both generations' terminal configs are cleaned. The receipt predates
    # the move to v2, so it can only vouch for tui.json, which it created and
    # therefore removes; cli.json loses the Router entry but is otherwise
    # left as found.
    cli_config = json.loads(router_module._opencode_cli_config_path().read_text())
    assert "plugins" not in cli_config
    assert not tui_path.exists()


def _opencode_default_model_option(config_path) -> str | None:
    config = json.loads(config_path.read_text())
    (entry,) = [
        entry
        for entry in config["plugins"]
        if isinstance(entry, dict) and entry["options"]["providerID"] == "ramp-router"
    ]
    return entry["options"].get("defaultModel")


def test_configure_opencode_v2_records_the_model_as_a_plugin_option(
    tmp_path, monkeypatch
):
    """v2 gets no top-level model: the plugin applies the default per session."""
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    runner = CliRunner()

    result = runner.invoke(
        cli,
        ["--agent", "router", "configure", "opencode", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    config = json.loads(config_path.read_text())
    assert "model" not in config
    assert _opencode_default_model_option(config_path) == "a"
    assert (
        json.loads(router_module._opencode_cli_config_path().read_text())["plugins"][0][
            "options"
        ]["defaultModel"]
        == "a"
    )
    (reported,) = json.loads(result.output)["data"]
    assert reported["default_model"] == "a"
    assert "note_lines" not in reported
    assert router_module._configured_model("opencode", config_path) == "a"

    # Refresh keeps the recorded choice, through the plugin option.
    config = json.loads(config_path.read_text())
    config["plugins"][0]["options"]["defaultModel"] = "b"
    config_path.write_text(json.dumps(config))
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0
    assert _opencode_default_model_option(config_path) == "b"
    assert "model" not in json.loads(config_path.read_text())

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert unconfigure.exit_code == 0
    restored = json.loads(config_path.read_text())
    assert "model" not in restored
    assert "plugins" not in restored


@pytest.mark.parametrize(
    "stale_model",
    ["ramp-router/b", {"providerID": "ramp-router", "model": "b", "variant": "high"}],
)
def test_refresh_opencode_v2_moves_router_model_into_the_plugin_option(
    tmp_path, monkeypatch, stale_model
):
    """A top-level Router model from an earlier CLI migrates on refresh."""
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )
    assert configured.exit_code == 0
    # What an earlier CLI left: the model at the top level, no plugin option,
    # and a receipt from before the CLI recorded whether it took the key.
    config = json.loads(config_path.read_text())
    config["model"] = stale_model
    del config["plugins"][0]["options"]["defaultModel"]
    config_path.write_text(json.dumps(config))
    state_path = config_path.parent / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    del state["model_taken"]
    state_path.write_text(json.dumps(state))
    assert router_module._configured_model("opencode", config_path) == "b"

    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])

    assert refreshed.exit_code == 0
    assert "Refreshed the Ramp Router configuration for OpenCode." in refreshed.output
    assert "keeps your own" not in refreshed.output
    config = json.loads(config_path.read_text())
    assert "model" not in config
    assert _opencode_default_model_option(config_path) == "b"

    # The receipt predates the stale model, so unconfigure restores the
    # original absence rather than resurrecting a Router model.
    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert unconfigure.exit_code == 0
    assert "model" not in json.loads(config_path.read_text())


def test_refresh_opencode_v2_leaves_the_users_own_model_and_says_so(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )
    assert configured.exit_code == 0
    config = json.loads(config_path.read_text())
    config["model"] = "anthropic/claude-opus-4"
    config_path.write_text(json.dumps(config))

    refreshed = runner.invoke(cli, ["--agent", "router", "refresh"])

    assert refreshed.exit_code == 0
    (reported,) = json.loads(refreshed.output)["data"][0]["clients"]
    assert reported["default_model"] == "a"
    assert reported["note_lines"] == [
        f'OpenCode keeps your own "model": anthropic/claude-opus-4 in {config_path}. '
        "Sessions started with 'opencode run' use it instead of the Router "
        "default; remove it to let the Router default apply there too."
    ]
    config = json.loads(config_path.read_text())
    assert config["model"] == "anthropic/claude-opus-4"
    assert _opencode_default_model_option(config_path) == "a"
    human = runner.invoke(cli, ["--human", "router", "refresh"])
    assert 'keeps your own "model": anthropic/claude-opus-4' in human.output

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert unconfigure.exit_code == 0
    assert json.loads(config_path.read_text())["model"] == "anthropic/claude-opus-4"


def test_configure_model_opencode_v2_replaces_the_users_own_model(
    tmp_path, monkeypatch
):
    """An explicit model change displaces the top-level model refresh keeps."""
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps({"model": "anthropic/claude-opus-4"}))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )
    assert configured.exit_code == 0
    assert json.loads(config_path.read_text())["model"] == "anthropic/claude-opus-4"

    changed = runner.invoke(
        cli, ["--human", "router", "configure", "model", "opencode", "--model", "b"]
    )

    assert changed.exit_code == 0, changed.output
    config = json.loads(config_path.read_text())
    assert "model" not in config
    assert _opencode_default_model_option(config_path) == "b"
    # A later refresh has nothing of the user's left to point out.
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0
    assert "keeps your own" not in refreshed.output
    assert "model" not in json.loads(config_path.read_text())

    # The CLI removed the pin, so unconfigure brings it back.
    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert unconfigure.exit_code == 0
    assert json.loads(config_path.read_text()) == {"model": "anthropic/claude-opus-4"}


def test_unconfigure_opencode_v2_does_not_resurrect_a_model_the_user_removed(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps({"model": "anthropic/claude-opus-4"}))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )
    assert configured.exit_code == 0
    # Configure left the pin alone; the user then deletes it themselves.
    config = json.loads(config_path.read_text())
    del config["model"]
    config_path.write_text(json.dumps(config))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])

    assert unconfigure.exit_code == 0
    assert "model" not in json.loads(config_path.read_text())


def test_refresh_under_v1_after_a_v2_setup_records_the_absent_model(
    tmp_path, monkeypatch
):
    """v1 takes the top-level key a v2 setup never had; unconfigure drops it."""
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}])
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )
    assert configured.exit_code == 0
    assert "model" not in json.loads(config_path.read_text())

    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "1")
    refreshed = runner.invoke(cli, ["--human", "router", "refresh"])
    assert refreshed.exit_code == 0
    assert json.loads(config_path.read_text())["model"] == "ramp-router/a"
    state = json.loads((config_path.parent / "ramp-router-state.json").read_text())
    assert state["model_taken"] is True
    assert state["model_present"] is False

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert unconfigure.exit_code == 0
    assert "model" not in json.loads(config_path.read_text())


def test_unconfigure_opencode_v2_restores_a_router_model_it_lifted_out(
    tmp_path, monkeypatch
):
    """A hand-written Router model from before configure comes back."""
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    config_path = tmp_path / "opencode" / "opencode.json"
    config_path.parent.mkdir()
    config_path.write_text(json.dumps({"model": "ramp-router/hand-picked"}))
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "hand-picked"}])
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )

    assert configured.exit_code == 0
    assert "model" not in json.loads(config_path.read_text())
    # A model the user already chose, and Router lists, stays their choice.
    assert _opencode_default_model_option(config_path) == "hand-picked"

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "opencode"])
    assert unconfigure.exit_code == 0
    assert json.loads(config_path.read_text()) == {"model": "ramp-router/hand-picked"}


def test_configure_pi_installs_plugin_and_is_idempotent(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    config_path = pi_home / "models.json"
    config_path.write_text(
        json.dumps({"providers": {"existing": {"baseUrl": "https://example.com"}}})
    )
    settings_path = pi_home / "settings.json"
    settings_path.write_text(
        json.dumps(
            {
                "defaultProvider": "existing",
                "defaultModel": "existing-model",
                "theme": "light",
            }
        )
    )
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}])
    runner = CliRunner()

    first = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="router-secret\n",
    )
    first_content = settings_path.read_text()
    second = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="router-secret\n",
    )

    assert first.exit_code == second.exit_code == 0
    assert settings_path.read_text() == first_content
    config = json.loads(config_path.read_text())
    assert config["providers"]["existing"] == {"baseUrl": "https://example.com"}
    assert "ramp-router" not in config["providers"]
    plugin_path = router_module.integration_package_path("pi").resolve()
    assert json.loads(settings_path.read_text()) == {
        "defaultProvider": "ramp-router",
        "defaultModel": "a",
        "theme": "light",
        "packages": [str(plugin_path)],
    }
    assert json.loads((pi_home / "auth.json").read_text()) == {
        "ramp-router": {"type": "api_key", "key": "router-secret"}
    }
    assert (
        json.loads((pi_home / "ramp-router-config.json").read_text())["baseUrl"]
        == ROUTER_BASE_URL
    )
    assert "Connecting Ramp Router to your coding agent" in first.output
    assert "Connected to: Pi" in first.output
    assert (
        "2 models added. Restart any running agents, then pick a model." in first.output
    )


def test_unconfigure_pi_removes_router_and_preserves_other_providers(
    tmp_path, monkeypatch
):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    original_models = {"providers": {"existing": {"baseUrl": "https://example.com"}}}
    original_settings = {
        "defaultProvider": "existing",
        "defaultModel": "existing-model",
        "theme": "dark",
        "packages": ["npm:other-package", "/old/pi-provider"],
    }
    original_auth = {
        "ramp-router": {"type": "api_key", "key": "old-secret"},
        "existing": {"type": "api_key", "key": "existing-secret"},
    }
    (pi_home / "models.json").write_text(json.dumps(original_models))
    (pi_home / "settings.json").write_text(json.dumps(original_settings))
    (pi_home / "auth.json").write_text(json.dumps(original_auth))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="router-secret\n",
    )
    (pi_home / "ramp-router-model-cache.json").write_text("cached")
    (pi_home / "ramp-router-model-cache-key").write_text("cache-key")
    (pi_home / "ramp-router-runtime-models.json").write_text("runtime")
    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert configure.exit_code == unconfigure.exit_code == 0
    assert json.loads((pi_home / "models.json").read_text()) == original_models
    assert json.loads((pi_home / "settings.json").read_text()) == original_settings
    assert json.loads((pi_home / "auth.json").read_text()) == original_auth
    assert not (pi_home / "ramp-router-state.json").exists()
    assert not (pi_home / "ramp-router-model-cache.json").exists()
    assert not (pi_home / "ramp-router-model-cache-key").exists()
    assert not (pi_home / "ramp-router-runtime-models.json").exists()
    assert (
        "Removed Ramp Router and restored your previous settings for: Pi."
        in unconfigure.output
    )


def test_unconfigure_pi_keeps_newer_default_selection(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="router-secret\n",
    )
    settings_path = pi_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings.update({"defaultProvider": "new", "defaultModel": "new-model"})
    settings_path.write_text(json.dumps(settings))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert configure.exit_code == unconfigure.exit_code == 0
    assert json.loads(settings_path.read_text()) == {
        "defaultProvider": "new",
        "defaultModel": "new-model",
    }


def test_background_refresh_keeps_pi_user_selected_provider(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="router-secret\n",
    )
    assert configured.exit_code == 0, configured.output

    settings_path = pi_home / "settings.json"
    settings = json.loads(settings_path.read_text())
    settings.update({"defaultProvider": "user-provider", "defaultModel": "user/model"})
    settings_path.write_text(json.dumps(settings))

    refreshed = CliRunner().invoke(
        cli, ["--human", "router", "refresh", "--models-only"]
    )

    assert refreshed.exit_code == 0, refreshed.output
    settings = json.loads(settings_path.read_text())
    assert settings["defaultProvider"] == "user-provider"
    assert settings["defaultModel"] == "user/model"


def test_unconfigure_pi_keeps_newer_auth_and_provider(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="configured-secret\n",
    )
    assert configure.exit_code == 0

    auth_path = pi_home / "auth.json"
    auth = json.loads(auth_path.read_text())
    auth["ramp-router"] = {"type": "api_key", "key": "newer-login-secret"}
    auth_path.write_text(json.dumps(auth))

    models_path = pi_home / "models.json"
    models_path.write_text(
        json.dumps(
            {
                "providers": {
                    "newer-provider": {
                        "baseUrl": "https://newer-provider.example/v1",
                        "models": [],
                    },
                    "ramp-router": {
                        "baseUrl": "https://newer-router.example/v1",
                        "models": [],
                    },
                }
            }
        )
    )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code == 0
    assert json.loads(auth_path.read_text())["ramp-router"] == {
        "type": "api_key",
        "key": "newer-login-secret",
    }
    assert json.loads(models_path.read_text())["providers"]["ramp-router"] == {
        "baseUrl": "https://newer-router.example/v1",
        "models": [],
    }
    assert json.loads(models_path.read_text())["providers"]["newer-provider"] == {
        "baseUrl": "https://newer-provider.example/v1",
        "models": [],
    }


def test_unconfigure_pi_fails_closed_for_legacy_auth_state(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="configured-secret\n",
    )
    assert configure.exit_code == 0

    state_path = pi_home / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    state.pop("configured_auth_marker")
    state["auth_present"] = True
    state["auth"] = {"type": "api_key", "key": "original-secret"}
    state_path.write_text(json.dumps(state))
    settings_before = (pi_home / "settings.json").read_text()
    auth_before = (pi_home / "auth.json").read_text()

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code != 0
    assert "legacy Pi credentials" in unconfigure.output
    assert (pi_home / "settings.json").read_text() == settings_before
    assert (pi_home / "auth.json").read_text() == auth_before
    assert state_path.exists()


def test_unconfigure_pi_restores_original_auth_after_reconfigure(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    auth_path = pi_home / "auth.json"
    original_auth = {"ramp-router": {"type": "api_key", "key": "original-secret"}}
    auth_path.write_text(json.dumps(original_auth))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    first = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="first-configured-secret\n",
    )
    second = runner.invoke(
        cli,
        ["--human", "router", "configure", "pi"],
        input="second-configured-secret\n",
    )
    assert (
        "second-configured-secret"
        not in (pi_home / "ramp-router-state.json").read_text()
    )
    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert first.exit_code == second.exit_code == unconfigure.exit_code == 0
    assert json.loads(auth_path.read_text()) == original_auth


@pytest.mark.parametrize(
    ("keys", "expected"),
    [
        ("\r\x1b[B\r\x1b[B\x1b[B\r", ("claude-code", "codex")),
        ("\r\r\x1b[B \x1b[B\x1b[B\r", ("codex",)),
        ("a\x1b[B\x1b[B\x1b[B\r", ("claude-code", "codex", "cursor")),
        ("\x1b[B\x1b[B\x1b[B\r\x1b[A\r\x1b[B\r", ("cursor",)),
        ("aa\x1b[B\r\x1b[B\x1b[B\r", ("codex",)),
    ],
)
def test_agent_picker_toggles_until_submit(keys, expected):
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text(keys)
            assert (
                router_module._pick_clients(
                    "Choose agents", ("claude-code", "codex", "cursor")
                )
                == expected
            )


def test_agent_picker_cancel_aborts():
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\x03")
            with pytest.raises(click.Abort):
                router_module._pick_clients("Choose agents", ("codex",))


@pytest.mark.parametrize("command", ["configure", "unconfigure"])
def test_agent_picker_escape_returns_to_router_menu(command, monkeypatch, tmp_path):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(router_module, "_installed_clients", lambda: ("codex",))
    monkeypatch.setattr(router_module, "_codex_app_installed", lambda: False)
    monkeypatch.setattr(router_module.conductor, "is_installed", lambda: False)
    monkeypatch.setattr(router_module, "_clients_with_a_receipt", lambda: ("codex",))
    with create_pipe_input() as pipe:
        with create_app_session(input=pipe, output=DummyOutput()):
            pipe.send_text("\x1b")
            result = CliRunner().invoke(
                cli,
                [
                    "--human",
                    "router",
                    *(
                        ["configure", "connect"]
                        if command == "configure"
                        else [command]
                    ),
                ],
                prog_name="ramp",
            )

    assert result.exit_code == 0, result.output
    if command == "configure":
        assert "ramp router configure [OPTIONS]" in result.output
        assert "disconnect" in result.output
    else:
        assert "Usage: ramp router [OPTIONS]" in result.output
    assert ("Commands" if command == "configure" else "Local Router setup") in (
        result.output
    )
    assert "Aborted!" not in result.output
    assert not (tmp_path / "codex" / "ramp-router-state.json").exists()


def _capture_picker(monkeypatch, answer):
    """Record the choices the picker is built with instead of drawing it."""
    captured = {}

    class Prompt:
        def ask(self):
            return answer

    def checkbox(message, **kwargs):
        captured["message"] = message
        captured.update(kwargs)
        return Prompt()

    monkeypatch.setattr(router_module, "_agent_checkbox", checkbox)
    monkeypatch.setattr(router_module.questionary, "checkbox", checkbox)
    return captured


def _notice_lines(output):
    """The text inside the NOTICE box, with its frame and padding removed."""
    lines = output.splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("┌─── NOTICE"))
    end = next(i for i, line in enumerate(lines) if i > start and line.startswith("└"))
    return [line[1:-1].strip() for line in lines[start + 1 : end]]


def _write_codex_session(directory, name, session_id, provider):
    directory.mkdir(parents=True, exist_ok=True)
    transcript = directory / name
    transcript.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": session_id, "model_provider": provider},
            }
        )
        + "\n"
    )
    return transcript


def _codex_session_provider(transcript):
    return json.loads(transcript.read_text().splitlines()[0])["payload"][
        "model_provider"
    ]


def test_unconfigure_moves_router_created_conversations_to_the_restored_provider(
    tmp_path, monkeypatch
):
    # A conversation started while Router was configured is tagged with Router
    # at birth, so it is absent from the receipt and vanishes the moment the
    # provider goes back. Nothing else can bring it back.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    existing = _write_codex_session(
        codex_home / "sessions", "before.jsonl", "before", "openai"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    assert _codex_session_provider(existing) == "ramp-router"
    during = _write_codex_session(
        codex_home / "sessions", "during.jsonl", "during", "ramp-router"
    )
    archived = _write_codex_session(
        codex_home / "archived_sessions", "filed.jsonl", "filed", "ramp-router"
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(existing) == "openai"
    assert _codex_session_provider(during) == "openai"
    assert _codex_session_provider(archived) == "openai"


def test_configure_codex_retags_archived_sessions_and_unconfigure_restores_them(
    tmp_path, monkeypatch
):
    # Codex's Archived chats list applies the same provider filter as the live
    # sidebar, so an archived transcript left on the old provider is invisible
    # the whole time Router is configured.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    live = _write_codex_session(codex_home / "sessions", "live.jsonl", "live", "openai")
    archived = _write_codex_session(
        codex_home / "archived_sessions", "filed.jsonl", "filed", "openai"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        database.executemany(
            "INSERT INTO threads VALUES (?, ?, ?)",
            [("live", str(live), "openai"), ("filed", str(archived), "openai")],
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert _codex_session_provider(live) == "ramp-router"
    assert _codex_session_provider(archived) == "ramp-router"
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT id, model_provider FROM threads ORDER BY id"
        ).fetchall() == [("filed", "ramp-router"), ("live", "ramp-router")]
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert {session["id"]: Path(session["path"]) for session in state["sessions"]} == {
        "live": Path("sessions/live.jsonl"),
        "filed": Path("archived_sessions/filed.jsonl"),
    }

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(live) == "openai"
    assert _codex_session_provider(archived) == "openai"
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT id, model_provider FROM threads ORDER BY id"
        ).fetchall() == [("filed", "openai"), ("live", "openai")]


def test_reconfigure_recovers_archived_router_conversations_after_unconfigure(
    tmp_path, monkeypatch
):
    # Regression: unconfigure reclaims archived Router-born threads onto the
    # restored provider, and configure used to retag only sessions/. One round
    # trip therefore stranded every archived thread on "openai" for good and
    # emptied the Archived chats list while Router was active.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    during = _write_codex_session(
        codex_home / "sessions", "during.jsonl", "during", "ramp-router"
    )
    archived = _write_codex_session(
        codex_home / "archived_sessions", "filed.jsonl", "filed", "ramp-router"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        database.executemany(
            "INSERT INTO threads VALUES (?, ?, ?)",
            [
                ("during", str(during), "ramp-router"),
                ("filed", str(archived), "ramp-router"),
            ],
        )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])
    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(during) == "openai"
    assert _codex_session_provider(archived) == "openai"

    reconfigured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert reconfigured.exit_code == 0, reconfigured.output
    assert _codex_session_provider(during) == "ramp-router"
    assert _codex_session_provider(archived) == "ramp-router"
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT id, model_provider FROM threads ORDER BY id"
        ).fetchall() == [("during", "ramp-router"), ("filed", "ramp-router")]


def test_configure_codex_retags_archived_index_row_without_transcript(
    tmp_path, monkeypatch
):
    # The index is what the Archived chats list reads, and it keeps rows for
    # threads whose transcript is gone, so an archived row is swept even when
    # there is no file left to rewrite.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        database.executemany(
            "INSERT INTO threads VALUES (?, ?, ?)",
            [
                (
                    "gone",
                    str(codex_home / "archived_sessions" / "gone.jsonl"),
                    "openai",
                ),
                ("elsewhere", str(tmp_path / "elsewhere" / "other.jsonl"), "openai"),
            ],
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT id, model_provider FROM threads ORDER BY id"
        ).fetchall() == [("elsewhere", "openai"), ("gone", "ramp-router")]

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT id, model_provider FROM threads ORDER BY id"
        ).fetchall() == [("elsewhere", "openai"), ("gone", "openai")]


def test_configure_codex_retags_compressed_archived_session(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    archived_dir = codex_home / "archived_sessions"
    archived_dir.mkdir()
    compressed = archived_dir / "filed.jsonl.zst"
    transcript = (
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "filed", "model_provider": "openai"},
            }
        )
        + "\n"
    )
    compressed.write_bytes(
        zstandard.ZstdCompressor().compress(transcript.encode("utf-8"))
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    def provider():
        with zstandard.ZstdDecompressor().stream_reader(
            io.BytesIO(compressed.read_bytes())
        ) as reader:
            return json.loads(reader.read())["payload"]["model_provider"]

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    assert provider() == "ramp-router"

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])
    assert removed.exit_code == 0, removed.output
    assert provider() == "openai"


def _move_codex_transcript(transcript, destination_dir):
    """Mimic Codex archive/unarchive: same file name, different directory."""
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / transcript.name
    transcript.rename(destination)
    return destination


def test_unconfigure_restores_receipt_transcript_codex_unarchived(
    tmp_path, monkeypatch
):
    # The receipt records where a transcript lived at configure time. Codex
    # later moving it back into sessions/ must not leave it stuck on Router
    # while its index row goes back to the restored provider.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    archived = _write_codex_session(
        codex_home / "archived_sessions", "rollout-filed.jsonl", "filed", "openai"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO threads VALUES (?, ?, ?)", ("filed", str(archived), "openai")
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    assert _codex_session_provider(archived) == "ramp-router"
    unarchived = _move_codex_transcript(
        archived, codex_home / "sessions" / "2026" / "09" / "04"
    )
    with sqlite3.connect(database_path) as database:
        database.execute(
            "UPDATE threads SET rollout_path = ? WHERE id = 'filed'", (str(unarchived),)
        )
    # Same file name, different conversation: the lookup must not touch it.
    decoy = _write_codex_session(
        codex_home / "sessions" / "2026" / "09" / "05",
        "rollout-filed.jsonl",
        "someone-else",
        "ramp-router",
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(unarchived) == "openai"
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT model_provider FROM threads WHERE id = 'filed'"
        ).fetchone() == ("openai",)
    # The decoy was born on Router and is unrecorded, so reclaim moves it; the
    # point is that it was reclaimed as itself rather than restored as "filed".
    assert _codex_session_provider(decoy) == "openai"


def test_unconfigure_restores_receipt_transcript_codex_archived(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    live = _write_codex_session(
        codex_home / "sessions" / "2026" / "09" / "03",
        "rollout-live.jsonl",
        "live",
        "openai",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    assert _codex_session_provider(live) == "ramp-router"
    archived = _move_codex_transcript(live, codex_home / "archived_sessions")

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(archived) == "openai"

    # And it is picked up again as a plain receipt entry on the way back in.
    reconfigured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert reconfigured.exit_code == 0, reconfigured.output
    assert _codex_session_provider(archived) == "ramp-router"
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert (
        "live" not in state[router_module.CODEX_PREEXISTING_ROUTER_SESSIONS_STATE_KEY]
    )


def test_unconfigure_locates_moved_transcripts_with_one_walk(tmp_path, monkeypatch):
    # A big archive sweep must not turn teardown into one tree walk per moved
    # transcript: the name index is built once and shared across the pass.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    transcripts = [
        _write_codex_session(
            codex_home / "sessions" / "2026" / "09" / "03",
            f"rollout-{index}.jsonl",
            f"thread-{index}",
            "openai",
        )
        for index in range(5)
    ]
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    moved = [
        _move_codex_transcript(transcript, codex_home / "archived_sessions")
        for transcript in transcripts
    ]
    walks = []
    original_walk = router_module._codex_transcripts

    def counting_walk(home):
        walks.append(home)
        return original_walk(home)

    monkeypatch.setattr(router_module, "_codex_transcripts", counting_walk)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert [_codex_session_provider(path) for path in moved] == ["openai"] * 5
    # At most one walk to index the moved receipt transcripts plus one for the
    # reclaim sweep; a per-transcript index would have walked five more times.
    assert len(walks) <= 2


def test_unconfigure_finds_transcripts_codex_moves_during_teardown(
    tmp_path, monkeypatch
):
    # The name index is built at the first stale receipt path. A transcript
    # Codex moves later in the pass is still found: misses are retried once
    # against a refreshed index at the end of the pass, even after an earlier
    # miss on a transcript that is simply gone.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    day = codex_home / "sessions" / "2026" / "09" / "03"
    first = _write_codex_session(day, "rollout-a.jsonl", "thread-a", "openai")
    gone = _write_codex_session(day, "rollout-b-gone.jsonl", "thread-gone", "openai")
    third = _write_codex_session(day, "rollout-c.jsonl", "thread-c", "openai")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    first_moved = _move_codex_transcript(first, codex_home / "archived_sessions")
    gone.unlink()
    moved_late = []
    original_session_path = router_module._session_path

    def move_then_resolve(home, session):
        # Codex archives thread-c right as its own receipt entry comes up,
        # after the index was built and after the deleted thread was missed.
        if session.get("id") == "thread-c" and not moved_late:
            moved_late.append(
                _move_codex_transcript(third, codex_home / "archived_sessions")
            )
        return original_session_path(home, session)

    monkeypatch.setattr(router_module, "_session_path", move_then_resolve)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(first_moved) == "openai"
    assert _codex_session_provider(moved_late[0]) == "openai"


def test_unconfigure_rebuilds_the_index_at_most_once_for_gone_transcripts(
    tmp_path, monkeypatch
):
    # Deleted transcripts must not turn teardown into one tree walk each: the
    # misses are retried together after a single refresh at the end of the pass.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    transcripts = [
        _write_codex_session(
            codex_home / "sessions" / "2026" / "09" / "03",
            f"rollout-{index}.jsonl",
            f"thread-{index}",
            "openai",
        )
        for index in range(4)
    ]
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    for transcript in transcripts[:3]:
        transcript.unlink()
    walks = []
    original_walk = router_module._codex_transcripts

    def counting_walk(home):
        walks.append(home)
        return original_walk(home)

    monkeypatch.setattr(router_module, "_codex_transcripts", counting_walk)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(transcripts[3]) == "openai"
    # Index, one end-of-pass refresh, reclaim sweep — never one per missing file.
    assert len(walks) <= 3


def test_configure_codex_skips_transcripts_outside_codex_home(tmp_path, monkeypatch):
    # A sessions directory symlinked elsewhere is walked by rglob, but its files
    # resolve outside CODEX_HOME, where the receipt could never restore them;
    # recording them used to fail the sync and roll the whole configure back.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    outside = tmp_path / "elsewhere"
    external = _write_codex_session(outside, "rollout-ext.jsonl", "ext", "openai")
    (codex_home / "sessions").symlink_to(outside, target_is_directory=True)
    archived = _write_codex_session(
        codex_home / "archived_sessions", "rollout-in.jsonl", "in", "openai"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert _codex_session_provider(external) == "openai"
    assert _codex_session_provider(archived) == "ramp-router"
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert [session["id"] for session in state["sessions"]] == ["in"]


def test_unconfigure_restores_receipt_transcript_codex_compressed(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    live = _write_codex_session(
        codex_home / "sessions" / "2026" / "09" / "03",
        "rollout-live.jsonl",
        "live",
        "openai",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    # Codex archives the thread and compresses the transcript on the way.
    archived_dir = codex_home / "archived_sessions"
    archived_dir.mkdir()
    compressed = archived_dir / (live.name + ".zst")
    compressed.write_bytes(zstandard.ZstdCompressor().compress(live.read_bytes()))
    live.unlink()

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    with zstandard.ZstdDecompressor().stream_reader(
        io.BytesIO(compressed.read_bytes())
    ) as reader:
        restored = reader.read()
    assert json.loads(restored.splitlines()[0])["payload"]["model_provider"] == "openai"


def test_unconfigure_never_relocates_outside_codex_home(tmp_path, monkeypatch):
    # A sessions directory symlinked elsewhere is walked, but a relocated
    # receipt transcript must resolve inside CODEX_HOME like the recorded path
    # did, or the fallback would rewrite a file the receipt never covered.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    live = _write_codex_session(
        codex_home / "sessions" / "2026" / "09" / "03",
        "rollout-live.jsonl",
        "live",
        "openai",
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    external = outside / live.name
    live.rename(external)
    (codex_home / "archived_sessions").symlink_to(outside, target_is_directory=True)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(external) == "ramp-router"


def test_reconfigure_upgrades_index_only_receipt_when_transcript_reappears(
    tmp_path, monkeypatch
):
    # The first configure only had the index row; the receipt says so. When
    # the transcript shows up later, the next configure must retag it and
    # remember the original index provider for unconfigure.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    rollout_path = codex_home / "archived_sessions" / "rollout-late.jsonl"
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO threads VALUES (?, ?, ?)",
            ("late", str(rollout_path), "openai"),
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    state_path = codex_home / "ramp-router-state.json"

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    [entry] = json.loads(state_path.read_text())["sessions"]
    assert entry["id"] == "late" and entry["transcript_updated"] is False
    transcript = _write_codex_session(
        rollout_path.parent, rollout_path.name, "late", "openai"
    )

    reconfigured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert reconfigured.exit_code == 0, reconfigured.output
    assert _codex_session_provider(transcript) == "ramp-router"
    [entry] = json.loads(state_path.read_text())["sessions"]
    assert entry["transcript_updated"] is True
    assert entry["model_provider"] == "openai"
    assert entry["index_model_provider"] == "openai"

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(transcript) == "openai"
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "openai",
        )


def test_unconfigure_reclaims_router_transcript_behind_index_only_receipt(
    tmp_path, monkeypatch
):
    # An entry recorded from the index alone protects nothing at unconfigure:
    # a Router-tagged transcript that turned up for it since must follow its
    # index row back to the restored provider instead of staying hidden.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    rollout_path = codex_home / "archived_sessions" / "rollout-late.jsonl"
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads ("
            "id TEXT PRIMARY KEY, rollout_path TEXT NOT NULL, "
            "model_provider TEXT NOT NULL)"
        )
        # A per-thread provider that differs from the root one: the transcript
        # must be reclaimed onto the same provider the row is restored to.
        database.execute(
            "INSERT INTO threads VALUES (?, ?, ?)",
            ("late", str(rollout_path), "openrouter"),
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    transcript = _write_codex_session(
        rollout_path.parent, rollout_path.name, "late", "ramp-router"
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(transcript) == "openrouter"
    with sqlite3.connect(database_path) as database:
        assert database.execute("SELECT model_provider FROM threads").fetchone() == (
            "openrouter",
        )


def test_unconfigure_preserves_router_conversations_that_predate_configure(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    preexisting = _write_codex_session(
        codex_home / "sessions", "preexisting.jsonl", "preexisting", "ramp-router"
    )
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT NOT NULL)"
        )
        database.execute(
            "INSERT INTO threads VALUES (?, ?)", ("preexisting", "ramp-router")
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    during = _write_codex_session(
        codex_home / "sessions", "during.jsonl", "during", "ramp-router"
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(preexisting) == "ramp-router"
    assert _codex_session_provider(during) == "openai"
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT model_provider FROM threads WHERE id = 'preexisting'"
        ).fetchone() == ("ramp-router",)


def test_legacy_receipt_preserves_unrecorded_router_conversations(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    state_path = codex_home / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    state.pop(router_module.CODEX_PREEXISTING_ROUTER_SESSIONS_STATE_KEY)
    state_path.write_text(json.dumps(state) + "\n")
    unknown = _write_codex_session(
        codex_home / "sessions", "unknown.jsonl", "unknown", "ramp-router"
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(unknown) == "ramp-router"


def test_failed_reclamation_keeps_the_receipt_so_it_can_be_retried(
    tmp_path, monkeypatch
):
    # A locked session index is the ordinary cause and it clears on its own.
    # Dropping the receipt would leave those conversations hidden for good.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    during = _write_codex_session(
        codex_home / "sessions", "during.jsonl", "during", "ramp-router"
    )
    failures = {"count": 0}
    real = router_module._reclaim_codex_router_sessions

    def flaky(home, sessions, provider, *, preexisting_router_sessions=()):
        failures["count"] += 1
        if failures["count"] == 1:
            raise sqlite3.OperationalError("database is locked")
        return real(
            home,
            sessions,
            provider,
            preexisting_router_sessions=preexisting_router_sessions,
        )

    monkeypatch.setattr(router_module, "_reclaim_codex_router_sessions", flaky)

    first = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert first.exit_code != 0
    assert "run this command again" in first.output
    assert (codex_home / "ramp-router-state.json").exists()
    assert _codex_session_provider(during) == "ramp-router"

    second = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert second.exit_code == 0, second.output
    assert not (codex_home / "ramp-router-state.json").exists()
    assert _codex_session_provider(during) == "openai"


def test_reclaimed_conversations_follow_the_provider_actually_restored(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "my-own-gateway"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    during = _write_codex_session(
        codex_home / "sessions", "during.jsonl", "during", "ramp-router"
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert _codex_session_provider(during) == "my-own-gateway"


def test_reclaiming_leaves_a_recorded_session_the_user_changed_alone(
    tmp_path, monkeypatch
):
    # Restoration declines a recorded session whose provider the user changed.
    # Sweeping it afterwards would override the very choice that protected it.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    recorded = _write_codex_session(
        codex_home / "sessions", "recorded.jsonl", "recorded", "openai"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    assert _codex_session_provider(recorded) == "ramp-router"

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    # Its own captured provider, not the root default the sweep would apply.
    assert _codex_session_provider(recorded) == "openai"


def test_unconfigure_reclaims_router_rows_left_in_the_session_index(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    database_path = codex_home / "state_5.sqlite"
    with sqlite3.connect(database_path) as database:
        database.execute(
            "CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT NOT NULL)"
        )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    # The index also holds threads whose transcript is gone, so it is swept in
    # its own right rather than only alongside a rewritten file.
    with sqlite3.connect(database_path) as database:
        database.execute("INSERT INTO threads VALUES (?, ?)", ("during", "ramp-router"))

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    with sqlite3.connect(database_path) as database:
        assert database.execute(
            "SELECT model_provider FROM threads WHERE id = 'during'"
        ).fetchone() == ("openai",)


def test_claude_escape_command_is_written_to_be_typed(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))

    # A quoted tilde is a literal one, so the shell would look for a directory
    # named "~". Only the part after it may be quoted.
    assert claude_code.original_settings_command(claude_code.settings_path()) == (
        "claude --settings ~/.claude/original.settings.json"
    )
    assert claude_code.original_settings_command(
        claude_code.settings_path(), use_default_model=True
    ) == ("claude --settings ~/.claude/original.settings.json --model default")

    spaced = tmp_path / "My Settings"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(spaced))
    assert claude_code.original_settings_command(claude_code.settings_path()) == (
        "claude --settings ~/'My Settings/original.settings.json'"
    )

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/etc/claude")
    assert claude_code.original_settings_command(claude_code.settings_path()) == (
        "claude --settings /etc/claude/original.settings.json"
    )


def test_no_notice_for_agents_that_keep_their_own_default(tmp_path, monkeypatch):
    # OpenCode and Pi take a provider without giving up their default, so
    # there is nothing displaced to warn about and no profile to offer.
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)

    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert "NOTICE" not in configured.output
    assert (
        "Run 'ramp router unconfigure pi' to restore the previous settings."
        in configured.output
    )


def test_notice_reports_the_cost_of_taking_the_default(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / ".claude"))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / ".codex"))
    _mock_models(monkeypatch)

    configured = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )

    assert configured.exit_code == 0, configured.output
    notice = _notice_lines(configured.output)
    text = " ".join(notice)
    assert "Claude Code only supports one model provider at a time" in text
    assert (
        "claude --settings ~/.claude/original.settings.json --model default" in notice
    )
    assert "ramp router unconfigure claude-code" in notice
    # Codex was not configured, so its profile is not advertised.
    assert "codex --profile original" not in notice
    # The consequence to leave with, so it closes the notice.
    assert "claude.ai connectors" in notice[-2]


def test_notice_is_not_printed_in_agent_mode(tmp_path, monkeypatch):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    _mock_models(monkeypatch)

    configured = CliRunner().invoke(
        cli,
        ["--agent", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )

    assert configured.exit_code == 0, configured.output
    assert "NOTICE" not in configured.output
    # The status line notice shares this stream, so take the JSON document.
    document = configured.output[configured.output.index("{") :]
    payload = json.loads(document)["data"][0]
    assert payload["original_setup_command"].startswith("claude --settings ")


def test_codex_original_profile_runs_the_setup_router_replaced(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.4"\nmodel_provider = "openai"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    profile = codex_home / "original.config.toml"
    profile_config = tomllib.loads(profile.read_text())
    assert profile_config["model"] == "gpt-5.4"
    assert profile_config["model_provider"] == "openai"
    assert profile_config["model_catalog_json"] == str(
        codex_home / router_module.CODEX_ORIGINAL_CATALOG
    )
    # Router owns the default, which is the whole point of the profile.
    assert tomllib.loads((codex_home / "config.toml").read_text())[
        "model_provider"
    ] == ("ramp-router")
    assert "codex --profile original" in configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert not profile.exists()
    restored = tomllib.loads((codex_home / "config.toml").read_text())
    assert restored["model"] == "gpt-5.4"
    assert restored["model_provider"] == "openai"


def test_codex_original_profile_uses_a_provider_specific_model_catalog(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.4"\nmodel_provider = "openai"\n'
    )
    # This is the upstream Codex failure mode: Router was the last provider to
    # refresh the global cache, even though the selected profile says OpenAI.
    (codex_home / "models_cache.json").write_text(
        json.dumps(
            {
                "client_version": "0.147.0",
                "models": [{"slug": "accounts/fireworks/models/kimi-k3"}],
            }
        )
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")

    native_catalog = {
        "models": [
            {
                "slug": "gpt-5.4",
                "base_instructions": "THE NATIVE CODEX PROMPT",
            }
        ]
    }

    def debug_models(args, **_kwargs):
        if "-c" in args:
            assert 'model_provider="openai"' in args
            assert "--bundled" in args
        return subprocess.CompletedProcess(args, 0, json.dumps(native_catalog), "")

    monkeypatch.setattr(router_module.subprocess, "run", debug_models)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    catalog_path = codex_home / router_module.CODEX_ORIGINAL_CATALOG
    profile = tomllib.loads((codex_home / "original.config.toml").read_text())
    assert profile["model_provider"] == "openai"
    assert profile["model_catalog_json"] == str(catalog_path)
    catalog = json.loads(catalog_path.read_text())
    assert [model["slug"] for model in catalog["models"]] == ["gpt-5.4"]
    assert "kimi" not in catalog_path.read_text()

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert not catalog_path.exists()


def test_reconfigure_creates_an_isolated_profile_once_codex_is_available(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model_provider = "openai"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    # Preparing Codex before it is installed cannot capture an isolated model
    # catalog, so the first run must not advertise a leaky profile.
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    first = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert first.exit_code == 0, first.output
    assert not (codex_home / "original.config.toml").exists()
    assert "codex --profile original" not in first.output

    _mock_codex_catalog(monkeypatch)

    again = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert again.exit_code == 0, again.output
    profile = tomllib.loads((codex_home / "original.config.toml").read_text())
    assert profile["model_catalog_json"] == str(
        codex_home / router_module.CODEX_ORIGINAL_CATALOG
    )


def test_codex_does_not_replace_a_model_catalog_of_the_users_own(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    mine = codex_home / router_module.CODEX_ORIGINAL_CATALOG
    mine.write_text('{"models": [{"slug": "my-private-model"}]}\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")
    native = {"models": [{"slug": "gpt-5.4", "base_instructions": "NATIVE"}]}
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(
            args, 0, json.dumps(native), ""
        ),
    )

    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    assert json.loads(mine.read_text())["models"][0]["slug"] == "my-private-model"
    assert not (codex_home / "original.config.toml").exists()
    assert "codex --profile original" not in configured.output


def test_codex_original_profile_does_not_inherit_router_instructions(
    tmp_path, monkeypatch
):
    # Router writes model_instructions_file at the root, and a profile cannot
    # blank it: Codex resolves an empty value to CODEX_HOME and refuses to
    # start. Left unanswered, the escape profile loads Router's file.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.4"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "router-model"}])
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")
    catalog = {
        "models": [
            {"slug": "router-model", "base_instructions": "PROMPT FOR ROUTER MODEL"},
            {"slug": "gpt-5.4", "base_instructions": "PROMPT FOR THE ORIGINAL MODEL"},
        ]
    }
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(catalog), ""),
    )
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    instructions = codex_home / "ramp-router-original-instructions.md"
    profile = tomllib.loads((codex_home / "original.config.toml").read_text())
    assert profile["model_instructions_file"] == str(instructions)
    # Its own model's prompt, not the one Router configured.
    assert instructions.read_text() == "PROMPT FOR THE ORIGINAL MODEL"
    assert (codex_home / "ramp-router-instructions.md").read_text() == (
        "PROMPT FOR ROUTER MODEL"
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert not instructions.exists()


def test_codex_original_profile_keeps_an_instructions_file_of_the_users_own(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model = "gpt-5.4"\nmodel_instructions_file = "/my/own/prompt.md"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(
            a,
            0,
            json.dumps({"models": [{"slug": "gpt-5.4", "base_instructions": "p"}]}),
            "",
        ),
    )

    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    profile = tomllib.loads((codex_home / "original.config.toml").read_text())
    assert profile["model_instructions_file"] == "/my/own/prompt.md"
    assert not (codex_home / "ramp-router-original-instructions.md").exists()


def test_unconfigure_keeps_an_unowned_file_at_the_managed_instructions_name(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    instructions = codex_home / router_module.CODEX_ORIGINAL_INSTRUCTIONS
    instructions.write_text("MY OWN INSTRUCTIONS")
    (codex_home / "config.toml").write_text(
        # A literal string, so a Windows path's backslashes are not escapes.
        f"model = \"gpt-5.4\"\nmodel_instructions_file = '{instructions}'\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    state = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert "original_instructions" not in state

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert instructions.read_text() == "MY OWN INSTRUCTIONS"


def test_codex_original_profile_names_the_builtin_provider_when_none_was_set(
    tmp_path, monkeypatch
):
    # A profile overrides only the keys it states, so a config that never named
    # a provider would otherwise inherit the Router one it exists to escape.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)

    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured.exit_code == 0, configured.output
    profile = tmp_path / "codex" / "original.config.toml"
    profile_config = tomllib.loads(profile.read_text())
    assert profile_config["model_provider"] == "openai"
    assert "model" not in profile_config
    assert profile_config["model_catalog_json"] == str(
        tmp_path / "codex" / router_module.CODEX_ORIGINAL_CATALOG
    )


def test_codex_never_replaces_or_removes_a_profile_of_the_users_own(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    mine = codex_home / "original.config.toml"
    mine.write_text('model = "my-own-profile"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output
    assert mine.read_text() == 'model = "my-own-profile"\n'
    assert "codex --profile original" not in configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert mine.read_text() == 'model = "my-own-profile"\n'


def test_unconfigure_keeps_an_escape_profile_the_user_edited(tmp_path, monkeypatch):
    # The receipt proves the CLI created the file, not that it still holds
    # what the CLI put there.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.4"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")
    catalog = {"models": [{"slug": "gpt-5.4", "base_instructions": "NATIVE PROMPT"}]}
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda args, **_kwargs: subprocess.CompletedProcess(
            args, 0, json.dumps(catalog), ""
        ),
    )
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    profile = codex_home / "original.config.toml"
    profile.write_text(profile.read_text() + 'model_reasoning_effort = "high"\n')

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert "model_reasoning_effort" in profile.read_text()

    configured_again = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured_again.exit_code == 0, configured_again.output
    assert "codex --profile original" in configured_again.output
    assert "model_reasoning_effort" in profile.read_text()


@pytest.mark.parametrize("unsafe_edit", ["router-provider", "missing-catalog"])
def test_configure_does_not_advertise_an_edited_unsafe_profile(
    tmp_path, monkeypatch, unsafe_edit
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()
    first = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert first.exit_code == 0, first.output
    profile = codex_home / "original.config.toml"
    contents = profile.read_text()
    if unsafe_edit == "router-provider":
        contents = contents.replace(
            'model_provider = "openai"', 'model_provider = "ramp-router"'
        )
    else:
        contents = "".join(
            line
            for line in contents.splitlines(keepends=True)
            if not line.startswith("model_catalog_json = ")
        )
    profile.write_text(contents)

    configured_again = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert configured_again.exit_code == 0, configured_again.output
    assert "codex --profile original" not in configured_again.output


def test_unconfigure_keeps_an_escape_overlay_the_user_edited(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            [
                "--human",
                "router",
                "configure",
                "claude-code",
                "--api-key",
                "router-secret",
            ],
        ).exit_code
        == 0
    )
    overlay = claude_home / "original.settings.json"
    edited = json.loads(overlay.read_text())
    edited["env"]["MY_OWN_SETTING"] = "keep me"
    overlay.write_text(json.dumps(edited, indent=2) + "\n")

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])

    assert removed.exit_code == 0, removed.output
    assert json.loads(overlay.read_text())["env"]["MY_OWN_SETTING"] == "keep me"


def test_configure_rewrites_an_escape_artifact_that_went_missing(tmp_path, monkeypatch):
    # The receipt names an artifact that is no longer on disk, which is what a
    # user who deleted it by hand is left with. The next configure has to put
    # it back rather than keep advertising a file that is not there.
    claude_home = tmp_path / "claude"
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            [
                "--human",
                "router",
                "configure",
                "claude-code",
                "codex",
                "--api-key",
                "router-secret",
            ],
        ).exit_code
        == 0
    )
    overlay = claude_home / "original.settings.json"
    profile = codex_home / "original.config.toml"
    overlay.unlink()
    profile.unlink()

    again = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "codex",
            "--api-key",
            "router-secret",
        ],
    )

    assert again.exit_code == 0, again.output
    assert overlay.is_file()
    assert profile.is_file()
    notice = _notice_lines(again.output)
    assert "codex --profile original" in notice
    assert any(line.startswith("claude --settings") for line in notice)


def test_configure_does_not_claim_a_matching_profile_without_provenance(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "gpt-5.4"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    profile = codex_home / "original.config.toml"
    body = profile.read_text()
    catalog = codex_home / router_module.CODEX_ORIGINAL_CATALOG
    instructions = codex_home / router_module.CODEX_ORIGINAL_INSTRUCTIONS
    receipt_path = codex_home / "ramp-router-state.json"
    receipt = json.loads(receipt_path.read_text())
    for key in (
        router_module.CODEX_ORIGINAL_PROFILE_STATE_KEY,
        router_module.CODEX_ORIGINAL_PROFILE_DIGEST_KEY,
        router_module.CODEX_ORIGINAL_CATALOG_STATE_KEY,
        router_module.CODEX_ORIGINAL_CATALOG_DIGEST_KEY,
        router_module.CODEX_ORIGINAL_INSTRUCTIONS_STATE_KEY,
        router_module.CODEX_ORIGINAL_INSTRUCTIONS_DIGEST_KEY,
    ):
        receipt.pop(key)
    receipt_path.write_text(json.dumps(receipt) + "\n")

    again = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert again.exit_code == 0, again.output
    assert profile.read_text() == body
    updated_receipt = json.loads(receipt_path.read_text())
    assert router_module.CODEX_ORIGINAL_PROFILE_STATE_KEY not in updated_receipt
    assert router_module.CODEX_ORIGINAL_CATALOG_STATE_KEY not in updated_receipt
    assert router_module.CODEX_ORIGINAL_INSTRUCTIONS_STATE_KEY not in updated_receipt
    assert "codex --profile original" in again.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert profile.exists()
    assert catalog.exists()
    assert instructions.exists()


def test_claude_original_settings_restore_the_previous_provider(tmp_path, monkeypatch):
    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    (claude_home / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-mine"}, "model": "opus"})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    runner = CliRunner()

    configured = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )

    assert configured.exit_code == 0, configured.output
    overlay = json.loads((claude_home / "original.settings.json").read_text())
    assert overlay["env"]["ANTHROPIC_API_KEY"] == "sk-mine"
    assert overlay["model"] == "opus"
    # Keys Router introduced are blanked rather than omitted: an omitted key
    # would inherit the Router value from the settings file this overlays.
    assert overlay["env"]["ANTHROPIC_BASE_URL"] == ""
    assert overlay["env"]["ANTHROPIC_AUTH_TOKEN"] == ""
    assert overlay["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == ""
    assert "disableClaudeAiConnectors" not in overlay
    assert "router-secret" not in json.dumps(overlay)
    assert "--model default" not in configured.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])

    assert removed.exit_code == 0, removed.output
    assert not (claude_home / "original.settings.json").exists()


def test_configure_does_not_claim_a_matching_claude_overlay_without_provenance(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    first = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )
    assert first.exit_code == 0, first.output
    overlay = claude_home / "original.settings.json"
    original_body = overlay.read_text()
    state_path = claude_home / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    state.pop(claude_code.ORIGINAL_SETTINGS_STATE_KEY)
    state.pop(claude_code.ORIGINAL_SETTINGS_DIGEST_KEY)
    state_path.write_text(json.dumps(state) + "\n")

    again = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )

    assert again.exit_code == 0, again.output
    assert overlay.read_text() == original_body
    assert claude_code.ORIGINAL_SETTINGS_STATE_KEY not in json.loads(
        state_path.read_text()
    )
    assert "claude --settings" in again.output
    assert "--model default" in again.output

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])

    assert removed.exit_code == 0, removed.output
    assert overlay.read_text() == original_body


def test_claude_original_settings_are_not_taken_from_a_previous_configure(
    tmp_path, monkeypatch
):
    # A repeat configure must keep describing the pre-Router setup. Planning it
    # from the current settings would capture Router's own values instead.
    claude_home = tmp_path / "claude"
    claude_home.mkdir()
    (claude_home / "settings.json").write_text(
        json.dumps({"env": {"ANTHROPIC_API_KEY": "sk-mine"}})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    overlay_path = claude_home / "original.settings.json"
    first = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )
    assert first.exit_code == 0, first.output
    overlay_path.unlink()

    again = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )

    assert again.exit_code == 0, again.output
    # Rebuilt from the receipt's snapshot, so it still describes the setup that
    # existed before Router rather than the one Router installed.
    overlay = json.loads(overlay_path.read_text())
    assert overlay["env"]["ANTHROPIC_API_KEY"] == "sk-mine"
    assert overlay["env"]["ANTHROPIC_BASE_URL"] == ""
    assert "model" not in overlay
    assert "router-secret" not in json.dumps(overlay)


def test_configure_picker_starts_with_no_installed_agents_selected(monkeypatch):
    captured = _capture_picker(monkeypatch, ["codex", "pi"])
    monkeypatch.setattr(
        router_module, "_installed_clients", lambda: ("claude-code", "codex", "pi")
    )

    assert router_module._pick_installed_clients() == ("codex", "pi")
    assert (
        captured["message"]
        == "Choose the agents you want to configure with Ramp Router"
    )
    # OpenCode is not installed, so offering it would only write configuration
    # into a directory for an agent that cannot read it.
    assert [
        (choice.title, choice.value, choice.checked) for choice in captured["choices"]
    ] == [
        ("Claude Code", "claude-code", False),
        ("Codex", "codex", False),
        ("Pi", "pi", False),
    ]
    assert captured["validate"](["codex"]) is True
    assert captured["validate"]([]) == "Select at least one agent."


def test_client_picker_never_lists_cowork_as_its_own_line(monkeypatch):
    # Cowork is Claude Desktop's side of the Claude setup, so the main menu
    # stays at the coding agents: one Claude entry covers both Claude apps,
    # the way the Codex entry covers the Codex CLI and app, and the titles
    # say so instead of asking anything.
    captured = _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(
        router_module, "_installed_clients", lambda: ("claude-code", "codex")
    )
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)
    monkeypatch.setattr(router_module, "_codex_app_installed", lambda: True)

    # The selection leaves the picker already covering both Claude apps, so
    # the label's promise and the configured set can never drift apart.
    assert router_module._pick_installed_clients() == ("claude-code", "cowork")
    assert [(choice.title, choice.value) for choice in captured["choices"]] == [
        ("Claude (CLI + desktop app)", "claude-code"),
        ("Codex (CLI + desktop app)", "codex"),
    ]


def test_an_available_cowork_alone_prevents_the_show_everything_fallback(
    monkeypatch, capsys
):
    # A Mac with only Claude Desktop has exactly one meaningful entry: the
    # Claude choice, which covers Cowork. Falling back to every
    # coding agent there would preselect four agents that were never
    # installed.
    captured = _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(router_module, "_installed_clients", lambda: ())
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)

    assert router_module._pick_installed_clients() == ("claude-code", "cowork")
    assert [choice.value for choice in captured["choices"]] == ["claude-code"]
    assert "No coding agents found" not in capsys.readouterr().out


def test_an_available_cowork_earns_the_claude_entry_a_place(monkeypatch):
    # Codex plus Claude Desktop, without Claude Code: the Claude follow-up
    # is the only interactive road to Cowork, so the Claude entry is offered
    # even though Claude Code itself was not detected.
    captured = _capture_picker(monkeypatch, ["codex"])
    monkeypatch.setattr(router_module, "_installed_clients", lambda: ("codex",))
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)

    assert router_module._pick_installed_clients() == ("codex",)
    assert [choice.value for choice in captured["choices"]] == [
        "codex",
        "claude-code",
    ]


def test_claude_models_option_survives_the_merged_claude_entry(tmp_path, monkeypatch):
    # --claude-models describes the one Claude Code in the selection, and a
    # picker choice that grew to cover Cowork still has exactly one.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)
    monkeypatch.setattr(router_module, "_pick_stored_router_api_key", lambda: None)
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "--claude-models", "all"]
    )

    assert result.exit_code == 0, result.output
    assert "Connected to: Claude Code and Claude Desktop" in result.output


def test_picking_claude_in_the_menu_sets_up_cowork_without_a_question(
    tmp_path, monkeypatch
):
    # One Claude entry covers both Claude apps, the way the Codex entry
    # covers the Codex CLI and app, so there is no Claude-specific question.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)
    monkeypatch.setattr(
        router_module, "_pick_claude_models", lambda current, clients: "compact"
    )
    monkeypatch.setattr(router_module, "_pick_stored_router_api_key", lambda: None)
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )

    result = CliRunner().invoke(cli, ["--human", "router", "configure", "connect"])

    assert result.exit_code == 0, result.output
    assert "Connected to: Claude Code and Claude Desktop" in result.output
    assert (claude_home / "settings.json").exists()


def test_the_claude_entry_covers_only_claude_code_where_cowork_cannot_run(
    tmp_path, monkeypatch
):
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    captured = _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(router_module, "_installed_clients", lambda: ("claude-code",))
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: pytest.fail(
            "an unavailable Cowork cannot be configured"
        ),
    )
    monkeypatch.setattr(
        router_module, "_pick_claude_models", lambda current, clients: "compact"
    )
    monkeypatch.setattr(router_module, "_pick_stored_router_api_key", lambda: None)

    result = CliRunner().invoke(cli, ["--human", "router", "configure", "connect"])

    assert result.exit_code == 0, result.output
    assert "Connected to: Claude Code" in result.output
    # Without Cowork there is nothing extra to explain in the entry's title.
    assert [choice.title for choice in captured["choices"]][0] == "Claude Code"


def test_a_setup_file_run_covers_the_picked_claude_entry(tmp_path, monkeypatch):
    # Selecting Claude with a downloaded setup file keeps the one-entry
    # promise: both Claude apps are configured with the file's key.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    setup_file = tmp_path / "ramp-router-setup-abc123.json"
    setup_file.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )
    _mock_models(monkeypatch, base_url="https://router.example/v1")
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    _capture_picker(monkeypatch, ["claude-code"])
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)
    monkeypatch.setattr(
        router_module, "_pick_claude_models", lambda current, clients: "compact"
    )
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "--setup-file", str(setup_file)]
    )

    assert result.exit_code == 0, result.output
    assert "Connected to: Claude Code and Claude Desktop" in result.output
    assert (claude_home / "settings.json").exists()
    assert not setup_file.exists()


def test_an_explicit_claude_code_argument_stays_exactly_claude_code(
    tmp_path, monkeypatch
):
    # Naming claude-code adds Claude Desktop only while Desktop isn't on
    # Router; an already connected Desktop is never restarted.
    claude_home = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setattr(claude_cowork, "desktop_status", lambda: "connected")
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(claude_cowork, "is_available", lambda: True)
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: pytest.fail(
            "explicit arguments configure exactly the named agents"
        ),
    )
    monkeypatch.setattr(
        router_module, "_pick_claude_models", lambda current, clients: "compact"
    )
    monkeypatch.setattr(router_module, "_pick_stored_router_api_key", lambda: None)

    result = CliRunner().invoke(cli, ["--human", "router", "configure", "claude-code"])

    assert result.exit_code == 0, result.output
    assert "Connected to: Claude Code" in result.output


def test_an_explicit_codex_argument_skips_the_model_view_picker(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _mock_models(monkeypatch)
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        router_module,
        "_pick_claude_models",
        lambda *_args: pytest.fail(
            "an explicit Codex setup asks no model-view question"
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert "Connected to: Codex" in result.output


def test_configure_rejects_an_empty_supplied_key_before_the_picker(monkeypatch):
    # A full-screen picker demanding a selection before the invalid flag is
    # reported would bury the actual problem, and the availability probe
    # behind that picker spawns a child that has no business running yet.
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        router_module,
        "_pick_installed_clients",
        lambda: pytest.fail("an invalid flag must be rejected before the picker"),
    )

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "--api-key", " "]
    )

    assert result.exit_code == 2
    assert "Invalid value for '--api-key': cannot be empty" in result.output


@pytest.mark.parametrize("desktop_apps_available", [False, True])
@pytest.mark.parametrize("browser_setup", [False, True])
def test_configure_without_a_terminal_targets_every_integration(
    tmp_path, monkeypatch, desktop_apps_available, browser_setup
):
    # An installer or CI job supplies the key through the environment without
    # passing --no-input. Drawing a full-screen picker there aborts the command
    # instead of configuring anything.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows home
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        router_module,
        "_pick_installed_clients",
        lambda: pytest.fail("a picker cannot be drawn without a terminal"),
    )
    _mock_models(monkeypatch)
    monkeypatch.setattr(claude_cowork, "is_available", lambda: desktop_apps_available)
    browser_calls = []
    desktop_keys = {}

    def acquire(url, *, no_browser):
        browser_calls.append((url, no_browser))
        return "router-secret"

    def configure_cowork(api_key, base_url, *, model_ids):
        desktop_keys["cowork"] = api_key
        assert base_url == ROUTER_BASE_URL
        assert model_ids == ("gpt-5.4",)
        return tmp_path / "profile.json", ()

    monkeypatch.setattr(router_module, "acquire_router_api_key", acquire)
    monkeypatch.setattr(claude_cowork, "configure", configure_cowork)
    monkeypatch.setattr(
        router_module,
        "_copy_to_clipboard",
        lambda _key: pytest.fail("automatic setup must not copy credentials"),
    )
    if not browser_setup:
        monkeypatch.setenv(router_module.CONFIGURE_KEY_ENV, "router-secret")

    # Human-facing configure now opens its action menu. Explicit connect runs
    # setup; the env-key installer shortcut remains compatible without it.
    path = ["--human", "router", "configure"] + (["connect"] if browser_setup else [])
    configure = CliRunner().invoke(cli, path)

    assert configure.exit_code == 0, configure.output
    assert browser_calls == (
        [("https://app.router.com", False)] if browser_setup else []
    )
    assert (tmp_path / ".codex" / "ramp-router-key").read_text().strip() == (
        "router-secret"
    )
    assert desktop_keys == (
        {"cowork": "router-secret"} if desktop_apps_available else {}
    )
    if desktop_apps_available:
        assert "Connected to: Claude Code, Codex, OpenCode, Pi, and Claude Desktop" in (
            configure.output
        )
    else:
        assert "Connected to: Claude Code, Codex, OpenCode, and Pi" in configure.output
    assert "router-secret" not in configure.output


def test_the_picker_is_offered_only_when_both_streams_are_a_terminal(monkeypatch):
    context = click.Context(cli)
    context.obj = {"no_input": False}
    monkeypatch.setattr(router_module.sys, "stdin", io.StringIO())
    monkeypatch.setattr(router_module.sys, "stdout", io.StringIO())

    assert router_module._can_draw_picker(context) is False

    class _Terminal(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.setattr(router_module.sys, "stdin", _Terminal())
    monkeypatch.setattr(router_module.sys, "stdout", _Terminal())
    assert router_module._can_draw_picker(context) is True

    # Explicitly non-interactive stays non-interactive even on a terminal.
    context.obj = {"no_input": True}
    assert router_module._can_draw_picker(context) is False


def test_client_picker_offers_everything_when_no_agent_is_found(monkeypatch, capsys):
    # Detection can miss, and preparing an agent before installing it is
    # supported, so finding nothing must not leave an empty list.
    captured = _capture_picker(monkeypatch, ["pi"])
    monkeypatch.setattr(router_module, "_installed_clients", lambda: ())

    assert router_module._pick_installed_clients() == ("pi",)
    # Hermes is absent: this machine was just proven to lack its
    # executable, and Hermes setup cannot run without it.
    assert [choice.value for choice in captured["choices"]] == [
        "claude-code",
        "codex",
        "opencode",
        "pi",
    ]
    assert "No coding agents found" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("clients", "subject"),
    [
        (("codex",), "Codex"),
        (("claude-code",), "Claude Code"),
        (("claude-code", "codex"), "Claude Code and Codex"),
    ],
)
def test_model_picker_names_the_selected_agents(monkeypatch, clients, subject):
    captured = {}

    class Prompt:
        def ask(self):
            return "all"

    def select(message, **kwargs):
        captured["message"] = message
        captured.update(kwargs)
        return Prompt()

    monkeypatch.setattr(router_module.questionary, "select", select)

    assert router_module._pick_claude_models(clients=clients) == "all"
    assert captured["message"] == f"Which models should {subject} show?"
    assert captured["default"] == "compact"
    assert [choice.title for choice in captured["choices"]] == [
        "Recommended models (default)",
        "All available models",
    ]


def test_model_picker_says_opencode_can_use_only_recommended(monkeypatch):
    captured = {}

    class Prompt:
        def ask(self):
            return "all"

    def select(message, **kwargs):
        captured.update(kwargs)
        return Prompt()

    monkeypatch.setattr(router_module.questionary, "select", select)

    router_module._pick_claude_models("all", ("opencode",))
    assert [choice.title for choice in captured["choices"]] == [
        "Recommended models - OpenCode can use only these",
        "All available models (default)",
    ]


def test_installed_clients_requires_each_agent_executable(tmp_path, monkeypatch):
    # Stale configuration from any supported agent is not installation evidence.
    for client in router_module.CLIENT_EXECUTABLES:
        router_module._client_config_path(client).parent.mkdir(
            parents=True, exist_ok=True
        )
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: None,
    )

    assert router_module._installed_clients() == ()

    executables = set(router_module.CLIENT_EXECUTABLES.values())
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: f"/usr/local/bin/{name}" if name in executables else None,
    )

    # Conductor is the one client with no PATH executable: its app-level
    # detection joins the picker separately, so command detection covers
    # exactly the executable-backed agents.
    assert router_module._installed_clients() == tuple(router_module.CLIENT_EXECUTABLES)


def _write_chatgpt_app(directory, *, with_codex):
    bundle = directory / "ChatGPT.app"
    (bundle / "Contents").mkdir(parents=True)
    if with_codex:
        cli = bundle / "Contents/Resources/codex-cli/bin/codex"
        cli.parent.mkdir(parents=True)
        cli.write_text("")
    return bundle


def test_codex_app_is_found_by_its_bundled_cli(tmp_path, monkeypatch):
    monkeypatch.setattr(router_module.sys, "platform", "darwin")
    # A legacy chat-only ChatGPT install carries no Codex CLI.
    legacy = _write_chatgpt_app(tmp_path / "system", with_codex=False)
    monkeypatch.setattr(router_module, "_CODEX_APP_LOCATIONS", (legacy,))

    assert router_module._codex_app_installed() is False

    merged = _write_chatgpt_app(tmp_path / "user", with_codex=True)
    monkeypatch.setattr(router_module, "_CODEX_APP_LOCATIONS", (legacy, merged))

    assert router_module._codex_app_installed() is True


def test_codex_app_detection_is_macos_only(tmp_path, monkeypatch):
    bundle = _write_chatgpt_app(tmp_path, with_codex=True)
    monkeypatch.setattr(router_module, "_CODEX_APP_LOCATIONS", (bundle,))
    monkeypatch.setattr(router_module.sys, "platform", "linux")

    assert router_module._codex_app_installed() is False


def test_client_picker_offers_codex_for_the_desktop_app_alone(monkeypatch):
    # The desktop app keeps its CLI inside the bundle, off PATH, yet reads the
    # Codex config this entry writes.
    captured = _capture_picker(monkeypatch, ["codex"])
    monkeypatch.setattr(
        router_module, "_installed_clients", lambda: ("claude-code", "pi")
    )
    monkeypatch.setattr(router_module, "_codex_app_installed", lambda: True)

    assert router_module._pick_installed_clients() == ("codex",)
    assert [(choice.title, choice.value) for choice in captured["choices"]] == [
        ("Claude Code", "claude-code"),
        ("Codex (desktop app)", "codex"),
        ("Pi", "pi"),
    ]


def test_client_picker_ignores_stale_pi_config_beside_installed_agent(
    monkeypatch,
):
    router_module._client_config_path("pi").parent.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(
        router_module.shutil,
        "which",
        lambda name: "/usr/local/bin/codex" if name == "codex" else None,
    )
    monkeypatch.setattr(claude_cowork, "is_available", lambda: False)
    captured = _capture_picker(monkeypatch, ["codex"])

    assert router_module._pick_installed_clients() == ("codex",)
    assert [choice.value for choice in captured["choices"]] == ["codex"]


def test_client_picker_does_not_inverse_video_every_checked_row():
    # prompt_toolkit styles checked rows as "reverse". Avoiding that default
    # keeps selections distinct from the cursor as users toggle agents on.
    rules = dict(router_module._PICKER_STYLE.style_rules)

    assert "noreverse" in rules["selected"]
    assert "noreverse" in rules["highlighted"]
    # Checked and unchecked rows have to differ by more than the indicator
    # glyph, and the cursor has to stay legible on a row that is also checked.
    assert rules["selected"] != rules["text"]
    assert "bold" in rules["pointer"]


def test_configure_picker_targets_only_selected_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows home
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        router_module, "_pick_installed_clients", lambda: ("codex", "pi")
    )
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    prompt = {}

    class ModelPicker:
        def ask(self):
            return "compact"

    def select(message, **_kwargs):
        prompt["message"] = message
        return ModelPicker()

    monkeypatch.setattr(router_module.questionary, "select", select)
    _mock_models(monkeypatch)

    configure = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "--api-key", "router-secret"],
    )

    assert configure.exit_code == 0, configure.output
    assert prompt["message"] == "Which models should Codex and Pi show?"
    assert "Connected to: Codex and Pi" in configure.output
    notice = _notice_lines(configure.output)
    # Pi keeps its own default, so the notice speaks only for Codex.
    assert notice[0].startswith("Codex only supports one model provider")
    assert not any("claude.ai connectors" in line for line in notice)
    assert "ramp router unconfigure codex pi" in notice
    assert (tmp_path / ".codex" / "ramp-router-state.json").exists()
    assert (tmp_path / ".pi" / "agent" / "ramp-router-state.json").exists()
    assert not (tmp_path / ".claude" / "settings.json").exists()
    assert not (tmp_path / ".config" / "opencode" / "opencode.json").exists()


@pytest.mark.parametrize("desktop_apps_available", [False, True])
def test_configure_json_output_bypasses_the_picker(
    tmp_path, monkeypatch, desktop_apps_available
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        router_module,
        "_pick_installed_clients",
        lambda: pytest.fail("JSON output cannot draw an interactive picker"),
    )
    monkeypatch.setattr(
        router_module, "_install_claude_code_statusline", lambda *_args: None
    )
    monkeypatch.setattr(router_module, "_install_codex_cost_hook", lambda *_args: None)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    monkeypatch.setattr(claude_cowork, "is_available", lambda: desktop_apps_available)
    monkeypatch.setattr(
        claude_cowork,
        "configure",
        lambda *_args, **_kwargs: (tmp_path / "profile.json", ()),
    )
    _mock_models(monkeypatch)

    configured = CliRunner().invoke(
        cli,
        ["--output", "json", "router", "configure", "--api-key", "router-secret"],
    )

    assert configured.exit_code == 0, configured.output
    payload = json.loads(configured.output)
    configured_clients = {item["client"] for item in payload["data"][0]["clients"]}
    # Hermes is set up through its own executable, absent here, so a bare run
    # skips it rather than failing, and Conductor is skipped the same way on
    # a machine that never had the app; every other agent is configured.
    expected = set(router_module.CLIENT_NAMES) - {"hermes", "conductor", "antigravity"}
    if desktop_apps_available:
        expected.add("cowork")
    assert configured_clients == expected


def test_unconfigure_picker_starts_with_no_configured_agents_selected(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    for client in ("codex", "pi"):
        assert (
            runner.invoke(
                cli,
                [
                    "--human",
                    "router",
                    "configure",
                    client,
                    "--api-key",
                    "router-secret",
                ],
            ).exit_code
            == 0
        )
    captured = _capture_picker(monkeypatch, ["codex"])
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure"])

    assert removed.exit_code == 0, removed.output
    # Claude Code and OpenCode have no setup, so there is nothing to undo.
    assert [choice.value for choice in captured["choices"]] == ["codex", "pi"]
    assert not any(choice.checked for choice in captured["choices"])
    assert "remove Ramp Router from" in captured["message"]
    # Only the picked agent is undone.
    assert "Removed Ramp Router and restored your previous settings for: Codex." in (
        removed.output
    )
    assert not (codex_home / "ramp-router-state.json").exists()
    assert (pi_home / "ramp-router-state.json").exists()


def test_unconfigure_json_output_bypasses_the_picker_and_keeps_its_envelope(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    _mock_models(monkeypatch)
    runner = CliRunner()
    for client in ("codex", "pi"):
        configured = runner.invoke(
            cli,
            [
                "--human",
                "router",
                "configure",
                client,
                "--api-key",
                "router-secret",
            ],
        )
        assert configured.exit_code == 0, configured.output
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        router_module,
        "_pick_clients",
        lambda *_args: pytest.fail("JSON output cannot draw an interactive picker"),
    )

    removed = runner.invoke(cli, ["--output", "json", "router", "unconfigure"])

    assert removed.exit_code == 0, removed.output
    payload = json.loads(removed.output)
    assert [item["client"] for item in payload["data"][0]["clients"]] == [
        "codex",
        "pi",
    ]


def test_unconfigure_offers_an_agent_whose_credential_is_unusable(
    tmp_path, monkeypatch
):
    # A key that no longer works is a reason to unconfigure, not a reason to
    # leave the agent out of the list of what can be undone.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    assert (
        CliRunner()
        .invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        )
        .exit_code
        == 0
    )
    (codex_home / "ramp-router-key").unlink()

    assert router_module.configured_router_clients() == ()
    assert router_module._clients_with_a_receipt() == ("codex",)


def test_unconfigure_without_a_terminal_undoes_every_configured_agent(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli,
            ["--human", "router", "configure", "codex", "--api-key", "router-secret"],
        ).exit_code
        == 0
    )
    monkeypatch.setattr(
        router_module,
        "_pick_clients",
        lambda *_args: pytest.fail("a picker cannot be drawn without a terminal"),
    )

    removed = runner.invoke(cli, ["--human", "router", "unconfigure"])

    assert removed.exit_code == 0, removed.output
    assert not (tmp_path / "codex" / "ramp-router-state.json").exists()


def test_unconfigure_shows_a_spinner_while_restoring(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: None)
    _mock_models(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    events = []

    def spinner(message):
        events.append(message)
        return lambda: events.append("stopped")

    monkeypatch.setattr(router_module, "start_spinner", spinner)

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert removed.exit_code == 0, removed.output
    assert events == ["Restoring your coding agent", "stopped"]


def test_configure_and_unconfigure_accept_multiple_clients(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows home
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        router_module,
        "_pick_installed_clients",
        lambda: pytest.fail("explicit clients must skip the picker"),
    )
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "codex",
            "--api-key",
            "router-secret",
        ],
    )

    original_settings = tmp_path / ".claude" / "original.settings.json"
    escape = "claude --settings ~/.claude/original.settings.json --model default"
    assert configure.exit_code == 0, configure.output
    expected = _without_windows_widget_skips(
        [
            "Connecting Ramp Router to your coding agents",
            "Connected to: Claude Code and Codex",
            "Claude Code: 1 model added.",
            "Codex: 1 model added.",
            "Restart any running agents, then pick a model.",
        ]
    )
    lines = _without_windows_widget_skips(configure.output.splitlines())
    assert lines[: len(expected)] == expected
    notice = _notice_lines(configure.output)
    assert notice[0].startswith("Claude Code & Codex only support one model provider")
    assert any("claude.ai connectors" in line for line in notice)
    # Typed by hand, so the home directory is shortened rather than printed as
    # the absolute path the settings file actually has.
    assert escape in notice
    assert "codex --profile original" in notice
    assert "ramp router unconfigure claude-code codex" in notice
    # The notice carries the restore command, so it is not repeated below.
    assert "Run 'ramp router unconfigure" not in configure.output
    assert (tmp_path / ".claude" / "ramp-router-state.json").exists()
    assert (tmp_path / ".codex" / "ramp-router-state.json").exists()
    assert not (tmp_path / ".config" / "opencode" / "opencode.json").exists()
    assert not (tmp_path / ".pi" / "agent" / "settings.json").exists()

    unconfigure = runner.invoke(
        cli, ["--human", "router", "unconfigure", "claude-code", "codex"]
    )

    assert unconfigure.exit_code == 0, unconfigure.output
    assert unconfigure.output.splitlines() == [
        "Removed Ramp Router and restored your previous settings for: "
        "Claude Code and Codex."
    ]
    assert not (tmp_path / ".claude" / "ramp-router-state.json").exists()
    assert not (tmp_path / ".codex" / "ramp-router-state.json").exists()
    # The originals are back at the default, so the escapes would only be
    # stale duplicates of it.
    assert not original_settings.exists()
    assert not (tmp_path / ".codex" / "original.config.toml").exists()


def test_reconfigure_advertises_both_escape_commands_after_unconfigure(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()
    configure_args = [
        "--human",
        "router",
        "configure",
        "claude-code",
        "codex",
        "--api-key",
        "router-secret",
    ]

    first = runner.invoke(cli, configure_args)
    assert first.exit_code == 0, first.output
    removed = runner.invoke(
        cli, ["--human", "router", "unconfigure", "claude-code", "codex"]
    )
    assert removed.exit_code == 0, removed.output

    second = runner.invoke(cli, configure_args)

    assert second.exit_code == 0, second.output
    notice = _notice_lines(second.output)
    assert (
        "claude --settings ~/.claude/original.settings.json --model default" in notice
    )
    assert "codex --profile original" in notice


def test_configure_and_unconfigure_without_client_targets_everything(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Windows home
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("OPENCODE_CONFIG", raising=False)
    monkeypatch.delenv("PI_CODING_AGENT_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        router_module,
        "_pick_installed_clients",
        lambda: pytest.fail("non-interactive mode must skip the picker"),
    )
    _mock_models(monkeypatch)
    _mock_codex_catalog(monkeypatch)
    runner = CliRunner()

    configure = runner.invoke(
        cli,
        [
            "--no-input",
            "--human",
            "router",
            "configure",
            "--api-key",
            "router-secret",
        ],
    )

    assert configure.exit_code == 0
    expected = _without_windows_widget_skips(
        [
            "Connecting Ramp Router to your coding agents",
            "Connected to: Claude Code, Codex, OpenCode, and Pi",
            "Claude Code: 1 model added.",
            "Codex: 1 model added.",
            "OpenCode: 1 model added.",
            "Pi: 1 model added.",
            "Restart any running agents, then pick a model.",
        ]
    )
    lines = _without_windows_widget_skips(configure.output.splitlines())
    assert lines[: len(expected)] == expected
    notice = _notice_lines(configure.output)
    assert "claude --settings ~/claude/original.settings.json --model default" in notice
    assert "codex --profile original" in notice
    # OpenCode and Pi keep their own defaults, so the notice does not name them.
    assert notice[0].startswith("Claude Code & Codex only support one model provider")
    assert "ramp router unconfigure" in notice
    assert (tmp_path / ".codex" / "config.toml").exists()
    assert (tmp_path / ".config" / "opencode" / "opencode.json").exists()
    assert not (tmp_path / ".pi" / "agent" / "models.json").exists()
    assert (
        json.loads((tmp_path / ".pi" / "agent" / "settings.json").read_text())[
            "defaultProvider"
        ]
        == "ramp-router"
    )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure"])

    assert unconfigure.exit_code == 0
    assert unconfigure.output.splitlines() == [
        "Removed Ramp Router and restored your previous settings for: "
        "Claude Code, Codex, OpenCode, and Pi."
    ]
    assert not (tmp_path / ".codex" / "ramp-router-state.json").exists()
    assert not (tmp_path / ".config" / "opencode" / "ramp-router-state.json").exists()
    assert not (tmp_path / ".pi" / "agent" / "ramp-router-state.json").exists()


def test_pi_models_json_keeps_its_required_providers_key(tmp_path, monkeypatch):
    # Pi's schema requires "providers". Emptying the object and dropping the
    # key leaves {} on disk, which Pi rejects wholesale: it discards the file
    # and silently falls back to cached models.
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    models_path = pi_home / "models.json"
    # Router as the only statically configured provider, which is what a
    # previous configure leaves behind.
    models_path.write_text(json.dumps({"providers": {"ramp-router": {"models": []}}}))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    written = json.loads(models_path.read_text())
    assert written == {"providers": {}}, written


PI_USER_OVERRIDES = {
    "claude-opus-5-5": {
        "contextWindow": 500000,
        "thinkingLevelMap": {"minimal": None, "low": None},
    }
}


def test_configure_pi_keeps_user_model_overrides(tmp_path, monkeypatch):
    # modelOverrides is Pi's supported way to tune the plugin's models; only
    # the static provider an older setup wrote is removed around it.
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    models_path = pi_home / "models.json"
    models_path.write_text(
        json.dumps(
            {
                "providers": {
                    "ramp-router": {
                        "baseUrl": "https://stale.example/v1",
                        "api": "openai-responses",
                        "apiKey": "legacy-secret",
                        "headers": {"X-Stale": "1"},
                        "models": [{"id": "legacy-model"}],
                        "modelOverrides": PI_USER_OVERRIDES,
                    }
                }
            }
        )
    )
    _mock_models(monkeypatch)
    runner = CliRunner()

    for _ in range(2):
        result = runner.invoke(
            cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
        )
        assert result.exit_code == 0, result.output
        assert json.loads(models_path.read_text()) == {
            "providers": {"ramp-router": {"modelOverrides": PI_USER_OVERRIDES}}
        }

    refresh = runner.invoke(cli, ["--human", "router", "refresh"])
    assert refresh.exit_code == 0, refresh.output
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": {"modelOverrides": PI_USER_OVERRIDES}}
    }


def test_configure_pi_keeps_model_overrides_added_after_setup(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    args = ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    assert runner.invoke(cli, args).exit_code == 0
    models_path = pi_home / "models.json"
    models_path.write_text(
        json.dumps(
            {"providers": {"ramp-router": {"modelOverrides": PI_USER_OVERRIDES}}}
        )
    )

    reconfigure = runner.invoke(cli, args)
    assert reconfigure.exit_code == 0, reconfigure.output
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": {"modelOverrides": PI_USER_OVERRIDES}}
    }

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])
    assert unconfigure.exit_code == 0, unconfigure.output
    # The overrides are the user's, not Router's, and outlive the setup.
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": {"modelOverrides": PI_USER_OVERRIDES}}
    }


def test_unconfigure_pi_restores_legacy_provider_with_current_overrides(
    tmp_path, monkeypatch
):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    legacy = {
        "baseUrl": "https://legacy.example/v1",
        "models": [{"id": "legacy-model"}],
        "modelOverrides": {"claude-opus-5-5": {"contextWindow": 200000}},
    }
    models_path = pi_home / "models.json"
    models_path.write_text(json.dumps({"providers": {"ramp-router": legacy}}))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )
    assert configure.exit_code == 0, configure.output
    config = json.loads(models_path.read_text())
    config["providers"]["ramp-router"]["modelOverrides"] = PI_USER_OVERRIDES
    models_path.write_text(json.dumps(config))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code == 0, unconfigure.output
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": {**legacy, "modelOverrides": PI_USER_OVERRIDES}}
    }


def test_unconfigure_pi_does_not_restore_overrides_the_user_deleted(
    tmp_path, monkeypatch
):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    legacy_static = {
        "baseUrl": "https://legacy.example/v1",
        "models": [{"id": "legacy-model"}],
    }
    models_path = pi_home / "models.json"
    models_path.write_text(
        json.dumps(
            {
                "providers": {
                    "ramp-router": {
                        **legacy_static,
                        "modelOverrides": PI_USER_OVERRIDES,
                    }
                }
            }
        )
    )
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )
    assert configure.exit_code == 0, configure.output
    models_path.write_text(json.dumps({"providers": {}}))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code == 0, unconfigure.output
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": legacy_static}
    }


def test_unconfigure_pi_restores_provider_when_overrides_emptied(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    legacy_static = {"baseUrl": "https://legacy.example/v1", "models": []}
    models_path = pi_home / "models.json"
    models_path.write_text(json.dumps({"providers": {"ramp-router": legacy_static}}))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )
    assert configure.exit_code == 0, configure.output
    models_path.write_text(
        json.dumps({"providers": {"ramp-router": {"modelOverrides": {}}}})
    )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code == 0, unconfigure.output
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": legacy_static}
    }


def test_unconfigure_pi_restores_overrides_from_older_receipts(tmp_path, monkeypatch):
    # Configure before overrides were kept live deleted them from models.json,
    # leaving the receipt's snapshot as the only copy.
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    legacy = {
        "baseUrl": "https://legacy.example/v1",
        "models": [],
        "modelOverrides": PI_USER_OVERRIDES,
    }
    models_path = pi_home / "models.json"
    models_path.write_text(json.dumps({"providers": {"ramp-router": legacy}}))
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )
    assert configure.exit_code == 0, configure.output
    state_path = pi_home / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    state.pop(router_module.PI_OVERRIDES_KEPT_LIVE_KEY)
    state_path.write_text(json.dumps(state))
    models_path.write_text(json.dumps({"providers": {}}))

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code == 0, unconfigure.output
    assert json.loads(models_path.read_text()) == {"providers": {"ramp-router": legacy}}


def test_unconfigure_pi_older_receipt_keeps_explicitly_cleared_overrides(
    tmp_path, monkeypatch
):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    legacy_static = {"baseUrl": "https://legacy.example/v1", "models": []}
    models_path = pi_home / "models.json"
    models_path.write_text(
        json.dumps(
            {
                "providers": {
                    "ramp-router": {
                        **legacy_static,
                        "modelOverrides": PI_USER_OVERRIDES,
                    }
                }
            }
        )
    )
    _mock_models(monkeypatch)
    runner = CliRunner()
    configure = runner.invoke(
        cli, ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    )
    assert configure.exit_code == 0, configure.output
    state_path = pi_home / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    state.pop(router_module.PI_OVERRIDES_KEPT_LIVE_KEY)
    state_path.write_text(json.dumps(state))
    models_path.write_text(
        json.dumps({"providers": {"ramp-router": {"modelOverrides": {}}}})
    )

    unconfigure = runner.invoke(cli, ["--human", "router", "unconfigure", "pi"])

    assert unconfigure.exit_code == 0, unconfigure.output
    assert json.loads(models_path.read_text()) == {
        "providers": {"ramp-router": legacy_static}
    }


def test_reconfigure_keeps_older_receipt_override_semantics(tmp_path, monkeypatch):
    pi_home = tmp_path / "pi"
    pi_home.mkdir()
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    args = ["--human", "router", "configure", "pi", "--api-key", "router-secret"]
    assert runner.invoke(cli, args).exit_code == 0
    state_path = pi_home / "ramp-router-state.json"
    state = json.loads(state_path.read_text())
    state.pop(router_module.PI_OVERRIDES_KEPT_LIVE_KEY)
    state_path.write_text(json.dumps(state))

    assert runner.invoke(cli, args).exit_code == 0

    assert router_module.PI_OVERRIDES_KEPT_LIVE_KEY not in json.loads(
        state_path.read_text()
    )


def test_codex_replaces_an_old_router_catalog_with_live_discovery(
    tmp_path, monkeypatch
):
    # The managed snapshot is refreshed from Router rather than left pinned to
    # whatever models existed when an earlier setup ran.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    stale = codex_home / "ramp-router-models.json"
    stale.write_text(json.dumps({"models": [{"slug": "long-gone"}]}))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "a"}])

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert [model["slug"] for model in json.loads(stale.read_text())["models"]] == ["a"]
    assert tomllib.loads((codex_home / "config.toml").read_text())[
        "model_catalog_json"
    ] == str(stale)


def test_failed_codex_update_preserves_a_legacy_catalog(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    stale = codex_home / "ramp-router-models.json"
    stale_contents = json.dumps({"models": [{"slug": "still-needed-on-rollback"}]})
    stale.write_text(stale_contents)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "a"}])

    def fail_index_update(*_args, **_kwargs):
        raise click.ClickException("index unavailable")

    monkeypatch.setattr(router_module, "_update_codex_session_index", fail_index_update)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code != 0
    assert stale.read_text() == stale_contents


def test_a_model_router_does_not_describe_is_an_error(monkeypatch):
    # Router describes everything it serves, so silence means the CLI and
    # Router are out of step. Guessing would hide that until a request failed.
    for router in (None, {"schema_version": 99}):
        payload = {"data": [{"id": "gpt-5.4", "owned_by": "openai"}]}
        if router is not None:
            payload["data"][0]["router"] = router

        class _Response:
            status_code = 200

            headers: dict = {}

            def raise_for_status(self):
                return None

            def json(self):
                return payload

        monkeypatch.setattr(router_module.httpx, "get", lambda *a, **k: _Response())

        with pytest.raises(click.ClickException) as raised:
            router_module._fetch_models("router-secret")
        assert "gpt-5.4" in str(raised.value)


def test_a_model_without_token_limits_is_an_error(monkeypatch):
    # The plugins refuse a model whose limits Router did not state, so the CLI
    # accepting it would let configure claim success for a list OpenCode and
    # Pi then reject.
    metadata = _router_metadata("gpt-5.4")
    metadata["limits"] = {"max_output_tokens": 16384}
    payload = {"data": [{"id": "gpt-5.4", "owned_by": "openai", "router": metadata}]}

    class _Response:
        status_code = 200

        headers: dict = {}

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    monkeypatch.setattr(router_module.httpx, "get", lambda *a, **k: _Response())

    with pytest.raises(click.ClickException) as raised:
        router_module._fetch_models("router-secret")
    assert "context_window" in str(raised.value)


def test_a_model_without_an_id_is_an_error(monkeypatch):
    # Same reasoning: the plugins abort on a nameless entry.
    payload = {"data": [{"owned_by": "openai", "router": _router_metadata("x")}]}

    class _Response:
        status_code = 200

        headers: dict = {}

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    monkeypatch.setattr(router_module.httpx, "get", lambda *a, **k: _Response())

    with pytest.raises(click.ClickException):
        router_module._fetch_models("router-secret")


@pytest.mark.parametrize(
    ("owned_by", "surfaces"),
    [("router", ["systemone"]), ("typesafe", None)],
)
def test_models_that_cannot_serve_responses_are_left_out(
    monkeypatch, owned_by, surfaces
):
    llm = _router_metadata("gpt-5.4")
    tool = _router_metadata("jev-1.13")
    if surfaces is not None:
        llm["surfaces"] = ["responses", "messages"]
        tool["surfaces"] = surfaces
    payload = {
        "data": [
            {"id": "gpt-5.4", "owned_by": "openai", "router": llm},
            {"id": "jev-1.13", "owned_by": owned_by, "router": tool},
        ]
    }

    class _Response:
        status_code = 200

        headers: dict = {}

        def raise_for_status(self):
            return None

        def json(self):
            return payload

    monkeypatch.setattr(router_module.httpx, "get", lambda *a, **k: _Response())

    models = router_module._fetch_models("router-secret")
    assert [model.id for model in models] == ["gpt-5.4"]


def test_codex_keeps_its_own_harness_prompt(tmp_path, monkeypatch):
    # Codex replaces its prompt with whatever base_instructions says, and its
    # own runs to ~18k characters of editing and tool rules. Router sends an
    # empty one, so the prompt has to come from the user's install or the agent
    # silently gets worse.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])
    monkeypatch.setattr(router_module.shutil, "which", lambda _: "/usr/bin/codex")
    catalog = {
        "models": [
            {"slug": "gpt-5.4", "base_instructions": "REAL CODEX PROMPT"},
            {"slug": "gpt-5.6-sol", "base_instructions": "NEWER PROMPT"},
        ]
    }
    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(catalog), ""),
    )

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    instructions = codex_home / "ramp-router-instructions.md"
    # The prompt for the model being configured, not merely the first found.
    assert instructions.read_text() == "REAL CODEX PROMPT"
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert config["model_instructions_file"] == str(instructions.resolve())


@pytest.mark.parametrize("already_on_router", [False, True])
def test_configure_and_refresh_use_the_promoted_models_native_prompt(
    tmp_path, monkeypatch, already_on_router
):
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text('model = "GPT-6.1 Sol"\n')
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [
            {
                "id": "gpt-6.1-sol",
                "codex_slug": "GPT-6.1 Sol",
                "router": _router_metadata(
                    "gpt-6.1-sol",
                    provider_model="gpt-6.1-sol",
                    display_name="GPT-6.1 Sol",
                ),
            }
        ],
    )
    native = _mock_codex_catalog(
        monkeypatch, ("gpt-6.1-sol", "gpt-5.6-sol", "gpt-5.6-luna")
    )
    for row in native["models"][1:]:
        row["base_instructions"] = "SHARED 5.6 PROMPT"

    def run(command, **_kwargs):
        catalog = native
        if already_on_router and "--bundled" not in command:
            catalog = {"models": [{"slug": "GPT-6.1 Sol", "base_instructions": ""}]}
        return subprocess.CompletedProcess(command, 0, json.dumps(catalog), "")

    monkeypatch.setattr(router_module.subprocess, "run", run)
    runner = CliRunner()
    result = runner.invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert result.exit_code == 0, result.output
    instructions = codex_home / "ramp-router-instructions.md"
    assert instructions.read_text() == "NATIVE PROMPT FOR gpt-6.1-sol"
    instructions.write_text("SHARED 5.6 PROMPT")

    result = runner.invoke(cli, ["--human", "router", "refresh"])
    assert result.exit_code == 0, result.output
    assert instructions.read_text() == "NATIVE PROMPT FOR gpt-6.1-sol"
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert config["model"] == "GPT-6.1 Sol"


def test_codex_is_configured_without_a_prompt_when_it_is_not_installed(
    tmp_path, monkeypatch
):
    # A missing prompt is better than a wrong one, and config writing must not
    # require the binary.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])
    monkeypatch.setattr(router_module.shutil, "which", lambda _: None)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert not (codex_home / "ramp-router-instructions.md").exists()
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert "model_instructions_file" not in config


def test_codex_app_alone_supplies_the_harness_prompt(tmp_path, monkeypatch):
    # The ChatGPT desktop app keeps its Codex CLI inside the bundle, off PATH.
    # Without falling back to it, app-only machines sent Router models no
    # Codex prompt at all.
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])
    monkeypatch.setattr(router_module.shutil, "which", lambda _: None)
    monkeypatch.setattr(router_module.sys, "platform", "darwin")
    app = _write_chatgpt_app(tmp_path / "Applications", with_codex=True)
    monkeypatch.setattr(router_module, "_CODEX_APP_LOCATIONS", (app,))
    catalog = {"models": [{"slug": "gpt-5.4", "base_instructions": "APP CODEX PROMPT"}]}
    commands = []

    def run(command, *_args, **_kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, json.dumps(catalog), "")

    monkeypatch.setattr(router_module.subprocess, "run", run)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    instructions = codex_home / "ramp-router-instructions.md"
    assert instructions.read_text() == "APP CODEX PROMPT"
    config = tomllib.loads((codex_home / "config.toml").read_text())
    assert config["model_instructions_file"] == str(instructions.resolve())
    # The app's own binary, reading its shipped catalog rather than whatever
    # provider the shared config already selects.
    bundled = next(command for command in commands if "--bundled" in command)
    assert bundled[0] == str(app / "Contents/Resources/codex-cli/bin/codex")


def test_a_codex_on_path_is_preferred_over_the_app_for_the_prompt(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(router_module.shutil, "which", lambda _: "/usr/bin/codex")
    monkeypatch.setattr(router_module.sys, "platform", "darwin")
    app = _write_chatgpt_app(tmp_path, with_codex=True)
    monkeypatch.setattr(router_module, "_CODEX_APP_LOCATIONS", (app,))
    calls = []

    def read(executable, _model, **kwargs):
        calls.append((executable, kwargs))
        return "PATH CODEX PROMPT"

    monkeypatch.setattr(router_module, "_codex_harness_prompt_from", read)

    assert router_module._codex_harness_prompt("gpt-5.4") == "PATH CODEX PROMPT"
    assert calls == [("/usr/bin/codex", {"router_models": None})]


def test_a_codex_on_path_already_pointed_at_router_reads_its_bundled_prompt(
    tmp_path, monkeypatch
):
    # A CLI installed after configuring the desktop app finds the shared config
    # already on Router, whose catalog has no instructions.
    monkeypatch.setattr(router_module.shutil, "which", lambda _: "/usr/bin/codex")
    router_catalog = {"models": [{"slug": "gpt-5.4", "base_instructions": ""}]}
    bundled_catalog = {
        "models": [{"slug": "gpt-5.4", "base_instructions": "BUNDLED PROMPT"}]
    }
    commands = []

    def run(command, *_args, **_kwargs):
        commands.append(command)
        catalog = bundled_catalog if "--bundled" in command else router_catalog
        return subprocess.CompletedProcess(command, 0, json.dumps(catalog), "")

    monkeypatch.setattr(router_module.subprocess, "run", run)

    assert router_module._codex_harness_prompt("gpt-5.4") == "BUNDLED PROMPT"
    assert [command[0] for command in commands] == ["/usr/bin/codex"] * 2


def test_a_failed_codex_configure_leaves_no_wreckage(tmp_path, monkeypatch):
    # Sessions are re-tagged to ramp-router so Codex keeps showing them. Left
    # that way after a failure, every existing conversation points at a
    # provider that was never configured and Codex hides all of them, which
    # looks to the user like their history was deleted.
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    sessions = codex_home / "sessions"
    sessions.mkdir()
    transcript = sessions / "rollout-1.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "s1", "model_provider": "openai"},
            }
        )
        + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])
    monkeypatch.setattr(router_module.shutil, "which", lambda _: None)

    real_write = router_module._write_private_file

    def fail_on_key(target, content):
        if target.name == "ramp-router-key":
            raise OSError("No space left on device")
        real_write(target, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_on_key)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code != 0
    assert "router-secret" not in result.output
    # The credential must not survive a failed run.
    assert not (codex_home / "ramp-router-key").exists()
    assert not (codex_home / "ramp-router-state.json").exists()
    # And the user's history must still be visible under their old provider.
    restored = json.loads(transcript.read_text().splitlines()[0])
    assert restored["payload"]["model_provider"] == "openai"


def test_the_key_environment_variable_the_help_names_is_read(tmp_path, monkeypatch):
    # The help text and the non-interactive error both point at this variable,
    # so a user following either was told to do something that did not work.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("RAMP_ROUTER_CONFIGURE_API_KEY", "secret-from-the-environment")
    _mock_models(monkeypatch, key="secret-from-the-environment")
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")

    def render_catalog(*_args, **_kwargs):
        assert "RAMP_ROUTER_CONFIGURE_API_KEY" not in os.environ
        return subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                {
                    "models": [
                        {
                            "slug": "gpt-5.4",
                            "base_instructions": "Codex instructions",
                        }
                    ]
                }
            ),
            stderr="",
        )

    monkeypatch.setattr(router_module.subprocess, "run", render_catalog)

    result = CliRunner().invoke(
        cli, ["--no-input", "--human", "router", "configure", "codex"]
    )

    assert result.exit_code == 0, result.output
    key_path = tmp_path / "codex" / "ramp-router-key"
    assert key_path.read_text() == "secret-from-the-environment"
    # The key must not reach the terminal, where it would be scrolled back to.
    assert "secret-from-the-environment" not in result.output


def test_a_failed_codex_configure_gives_back_the_previous_config(tmp_path, monkeypatch):
    # The undo used to delete the key while leaving the config that points at
    # it, so Codex kept starting against a provider it could not authenticate.
    codex_home = tmp_path / "codex"
    codex_home.mkdir(parents=True)
    config_path = codex_home / "config.toml"
    original = 'model = "gpt-5"\nmodel_provider = "openai"\n'
    config_path.write_text(original)
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    real_write = router_module._write_private_file

    def fail_on_the_key(path, content):
        if path.name == "ramp-router-key":
            raise OSError("read-only")
        real_write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_on_the_key)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code != 0
    assert config_path.read_text() == original
    assert not (codex_home / "ramp-router-key").exists()


def test_codex_instructions_are_given_back_on_unconfigure(tmp_path, monkeypatch):
    # This command writes model_instructions_file, so the value it replaced has
    # to be captured or the user's own prompt never comes back.
    codex_home = tmp_path / "codex"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        'model_instructions_file = "/my/own/prompt.md"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
        ).exit_code
        == 0
    )

    assert (
        runner.invoke(cli, ["--human", "router", "unconfigure", "codex"]).exit_code == 0
    )

    restored = tomllib.loads((codex_home / "config.toml").read_text())
    assert restored["model_instructions_file"] == "/my/own/prompt.md"


def test_the_shared_harness_prompt_wins_over_the_alphabetically_last_one(monkeypatch):
    # Picking max() over the slugs chose whichever family sorted last, which
    # is unrelated to which prompt Codex generally uses.
    catalog = {
        "models": [
            {"slug": "gpt-5.6", "base_instructions": "the general prompt"},
            {"slug": "gpt-5.5", "base_instructions": "the general prompt"},
            {"slug": "o3-special", "base_instructions": "a specialization"},
        ]
    }

    def render(*_args, **_kwargs):
        return subprocess.CompletedProcess([], 0, stdout=json.dumps(catalog), stderr="")

    monkeypatch.setattr(router_module.subprocess, "run", render)
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")

    assert (
        router_module._codex_harness_prompt("not-in-the-catalog")
        == "the general prompt"
    )


def test_shared_harness_prompt_ties_break_by_minimum_slug(monkeypatch):
    catalog = {
        "models": [
            {"slug": "a-family", "base_instructions": "first prompt"},
            {"slug": "z-family", "base_instructions": "first prompt"},
            {"slug": "b-family", "base_instructions": "second prompt"},
            {"slug": "c-family", "base_instructions": "second prompt"},
        ]
    }

    monkeypatch.setattr(
        router_module.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(catalog), stderr=""
        ),
    )
    monkeypatch.setattr(router_module.shutil, "which", lambda _name: "/usr/bin/codex")

    assert router_module._codex_harness_prompt("not-in-the-catalog") == "second prompt"


def test_a_configured_stack_other_than_production_is_used(tmp_path, monkeypatch):
    # The bundled plugins already read this. Without it here, reaching another
    # stack meant hand-editing the files this command writes, which the next
    # configure would overwrite.
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "http://127.0.0.1:28362/v1")
    _mock_models(monkeypatch, base_url="http://127.0.0.1:28362/v1")

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    config = tomllib.loads((tmp_path / "codex" / "config.toml").read_text())
    provider = config["model_providers"]["ramp-router"]
    assert provider["base_url"] == "http://127.0.0.1:28362/v1"


def test_a_setup_written_before_the_client_marker_is_marked_as_replaced(
    tmp_path, monkeypatch
):
    # Router answers with Codex's own catalog shape only for a client that asks
    # by name, so a block written earlier leaves the picker empty with nothing
    # said. Rewriting it is the fix; machine output records that repair without
    # adding one-off detail to the concise human success message.
    codex_home = tmp_path / "codex"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        "[model_providers.ramp-router]\n"
        'name = "Ramp Router"\n'
        'base_url = "https://router-api.ramp.com/v1"\n'
        'wire_api = "responses"\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli,
        ["router", "configure", "codex", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"][0]["replaced_outdated_setup"] is True
    config = tomllib.loads((codex_home / "config.toml").read_text())
    headers = config["model_providers"]["ramp-router"]["http_headers"]
    assert headers["X-Gateway-Client"] == "codex"


def test_a_current_setup_is_not_marked_as_replaced(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
        ).exit_code
        == 0
    )

    again = runner.invoke(
        cli,
        ["router", "configure", "codex", "--api-key", "router-secret"],
    )

    assert again.exit_code == 0, again.output
    assert json.loads(again.stdout)["data"][0]["replaced_outdated_setup"] is False


@pytest.mark.parametrize(
    "recorded_headers",
    [
        '{ "X-Gateway-Client" = "codex" }',
        '{ "X-Gateway-Client" = "codex", "X-Gateway-Ramp-Cli-Version" = "0.1.0" }',
    ],
)
def test_a_setup_written_by_an_earlier_cli_reports_the_installed_version(
    tmp_path, monkeypatch, recorded_headers
):
    # Codex sends the version baked into its config, not the version of the
    # CLI on disk, so a block from before the upgrade keeps reporting the old
    # one until it is rewritten.
    codex_home = tmp_path / "codex"
    codex_home.mkdir(parents=True)
    (codex_home / "config.toml").write_text(
        "[model_providers.ramp-router]\n"
        'name = "Ramp Router"\n'
        'base_url = "https://router-api.ramp.com/v1"\n'
        'wire_api = "responses"\n'
        f"http_headers = {recorded_headers}\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["data"][0]["replaced_outdated_setup"] is True
    config = tomllib.loads((codex_home / "config.toml").read_text())
    headers = config["model_providers"]["ramp-router"]["http_headers"]
    assert headers["X-Gateway-Ramp-Cli-Version"] == __version__


def test_pi_is_told_which_router_to_call(tmp_path, monkeypatch):
    # Pi gives an extension no configuration, so without this the base URL
    # could only come from the environment, which means setting it again in
    # every shell.
    pi_home = tmp_path / "pi"
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_home))
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "http://127.0.0.1:28362/v1")
    _mock_models(monkeypatch, base_url="http://127.0.0.1:28362/v1")
    runner = CliRunner()

    result = runner.invoke(
        cli, ["--human", "router", "configure", "pi"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    recorded = json.loads((pi_home / "ramp-router-config.json").read_text())
    assert recorded == {
        "baseUrl": "http://127.0.0.1:28362/v1",
        "usageBaseUrl": "http://127.0.0.1:28362",
        "rampCliVersion": __version__,
        "modelView": "all",
    }

    assert runner.invoke(cli, ["--human", "router", "unconfigure", "pi"]).exit_code == 0
    assert not (pi_home / "ramp-router-config.json").exists()


def test_a_failed_reconfigure_leaves_the_working_setup_intact(tmp_path, monkeypatch):
    # The second configure finds a key and prompt already on disk that the
    # restored config still points at. Deleting them would leave Codex unable
    # to authenticate against a setup that worked a moment earlier.
    codex_home = tmp_path / "codex"
    sessions_dir = codex_home / "sessions"
    sessions_dir.mkdir(parents=True)
    managed_session = sessions_dir / "managed.jsonl"
    managed_session.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "managed", "model_provider": "openai"},
            }
        )
        + "\n"
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    runner = CliRunner()
    assert (
        runner.invoke(
            cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
        ).exit_code
        == 0
    )
    working_config = (codex_home / "config.toml").read_text()
    working_key = (codex_home / "ramp-router-key").read_text()
    state_path = codex_home / "ramp-router-state.json"
    working_state = state_path.read_text()
    assert (
        json.loads(managed_session.read_text())["payload"]["model_provider"]
        == "ramp-router"
    )
    new_session = sessions_dir / "new.jsonl"
    new_session.write_text(
        json.dumps(
            {
                "type": "session_meta",
                "payload": {"id": "new", "model_provider": "openai"},
            }
        )
        + "\n"
    )

    real_write = router_module._write_private_file

    def fail_writing_the_config(path, content):
        if path.name == "config.toml":
            raise OSError("read-only")
        real_write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_writing_the_config)
    result = runner.invoke(
        cli, ["--human", "router", "configure", "codex"], input="router-secret\n"
    )

    assert result.exit_code != 0, result.output
    assert (codex_home / "ramp-router-key").exists(), "the working key was deleted"
    assert (codex_home / "ramp-router-key").read_text() == working_key
    assert (codex_home / "config.toml").read_text() == working_config
    assert state_path.read_text() == working_state
    assert (
        json.loads(managed_session.read_text())["payload"]["model_provider"]
        == "ramp-router"
    )
    assert json.loads(new_session.read_text())["payload"]["model_provider"] == "openai"


# ── Configure-time Router summary ──────────────────────────────────────────


def _mock_balance(monkeypatch, respond, *, origin="https://app.router.com"):
    """Serve the configure summary on top of whatever _mock_models installed."""
    inner = router_module.httpx.get

    def get(url, *, headers, timeout):
        if url.endswith("/session-usage/usage/balance?include_strategy_settings=true"):
            assert url == (
                f"{origin}/session-usage/usage/balance?include_strategy_settings=true"
            )
            assert headers == {
                "Authorization": "Bearer router-secret",
                **_TELEMETRY_HEADERS,
            }
            assert timeout == 5
            return respond(url)
        return inner(url, headers=headers, timeout=timeout)

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)


def _balance_payload(
    remaining="23.77",
    *,
    switchyard_routing_enabled=True,
    cost_efficient_routing_enabled=True,
):
    return {
        "billing_account_required": True,
        "balance": {
            "total_credits_usd": "25.00",
            "total_usage_usd": "1.23",
            "remaining_credit_usd": remaining,
            "balance_observed_at": "2026-08-18T00:00:00Z",
        },
        "switchyard_routing_enabled": switchyard_routing_enabled,
        "cost_efficient_routing_enabled": cost_efficient_routing_enabled,
    }


def test_configure_shows_remaining_credits_when_router_serves_a_balance(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    _mock_balance(
        monkeypatch,
        lambda url: httpx.Response(
            200,
            json=_balance_payload("1234.50"),
            request=httpx.Request("GET", url),
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "opencode"],
        input="router-secret\n",
        color=True,
    )

    assert result.exit_code == 0, result.output
    credits_line = "Router credits remaining: $1,234.50"
    lines = click.unstyle(result.output).splitlines()
    assert lines[-2:] == ["", credits_line]
    assert click.style(credits_line, fg=(228, 242, 33)) in result.output
    assert "Enable " not in result.output


@pytest.mark.parametrize(
    ("client", "env_name", "config_path"),
    [
        ("claude-code", "CLAUDE_CONFIG_DIR", "claude"),
        ("codex", "CODEX_HOME", "codex"),
        ("opencode", "OPENCODE_CONFIG", "opencode.json"),
    ],
)
def test_configure_shows_strategy_guidance_for_each_client(
    tmp_path,
    monkeypatch,
    client,
    env_name,
    config_path,
):
    monkeypatch.setenv(env_name, str(tmp_path / config_path))
    _mock_models(monkeypatch)
    _mock_balance(
        monkeypatch,
        lambda url: httpx.Response(
            200,
            json=_balance_payload(
                switchyard_routing_enabled=False,
                cost_efficient_routing_enabled=True,
            ),
            request=httpx.Request("GET", url),
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", client, "--api-key", "router-secret"],
        color=True,
    )

    assert result.exit_code == 0, result.output
    notice = (
        "Enable the Nvidia NeMo Switchyard strategy with "
        "'ramp router strategies' for cost savings"
    )
    lines = click.unstyle(result.output).splitlines()
    notice_index = lines.index(notice)
    assert lines[notice_index - 1] == ""
    assert lines[notice_index + 1] == "Router credits remaining: $23.77"
    assert click.style(notice, fg=(228, 242, 33)) in result.output


def test_configure_skips_the_credits_line_when_router_does_not_serve_one(
    tmp_path, monkeypatch
):
    """A Router without the balance endpoint must not degrade configure."""
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    # _mock_models answers the balance endpoint with a 404 by default.
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    assert "Router credits remaining" not in result.output
    assert "Connected to: OpenCode" in result.output


def test_configure_skips_the_credits_line_without_a_billing_account(
    tmp_path, monkeypatch
):
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)
    _mock_balance(
        monkeypatch,
        lambda url: httpx.Response(
            200,
            json={
                "billing_account_required": False,
                "balance": None,
                "switchyard_routing_enabled": True,
                "cost_efficient_routing_enabled": True,
            },
            request=httpx.Request("GET", url),
        ),
    )

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "opencode"], input="router-secret\n"
    )

    assert result.exit_code == 0, result.output
    assert "Router credits remaining" not in result.output


def test_configure_agent_output_never_fetches_the_summary(tmp_path, monkeypatch):
    """Machine output keeps its shape and makes no extra network calls."""
    config_path = tmp_path / "opencode.json"
    monkeypatch.setenv("OPENCODE_CONFIG", str(config_path))
    _mock_models(monkeypatch)

    def refuse(url):
        raise AssertionError("agent output must not fetch the configure summary")

    _mock_balance(monkeypatch, refuse)

    result = CliRunner().invoke(
        cli,
        ["--agent", "router", "configure", "opencode", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["data"][0]["client"] == "opencode"


@pytest.mark.parametrize(
    "payload",
    [
        "not json",
        [],
        {},
        {"balance": None},
        {"balance": "23.77"},
        {"balance": {}},
        {"balance": {"remaining_credit_usd": 23.77}},
        {"balance": {"remaining_credit_usd": "not-a-number"}},
        {"balance": {"remaining_credit_usd": "NaN"}},
        {"balance": {"remaining_credit_usd": "Infinity"}},
        {"balance": {"remaining_credit_usd": "-Infinity"}},
    ],
)
def test_fetch_configure_summary_tolerates_unexpected_payloads(monkeypatch, payload):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=payload, request=httpx.Request("GET", url)
        ),
    )
    assert router_module._fetch_configure_summary("router-secret") is None


def test_fetch_configure_summary_swallows_network_errors(monkeypatch):
    def get(url, *, headers, timeout):
        raise httpx.ConnectError("boom")

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)
    assert router_module._fetch_configure_summary("router-secret") is None


def test_fetch_configure_summary_keeps_credits_from_an_older_router(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200,
            json={"balance": {"remaining_credit_usd": "23.77"}},
            request=httpx.Request("GET", url),
        ),
    )

    assert router_module._fetch_configure_summary(
        "router-secret"
    ) == router_module.RouterConfigureSummary(
        remaining_credits=Decimal("23.77"),
        switchyard_routing_enabled=None,
        cost_efficient_routing_enabled=None,
    )


@pytest.mark.parametrize(
    ("switchyard_enabled", "cost_efficient_enabled", "expected"),
    [
        (
            False,
            False,
            "Enable Nvidia NeMo Switchyard and Cost-Efficient strategies with "
            "'ramp router strategies' for cost savings",
        ),
        (
            False,
            True,
            "Enable the Nvidia NeMo Switchyard strategy with "
            "'ramp router strategies' for cost savings",
        ),
        (
            True,
            False,
            "Enable the Cost-Efficient strategy with 'ramp router strategies' "
            "for cost savings",
        ),
        (True, True, None),
        (None, None, None),
    ],
)
def test_strategy_savings_notice_only_names_missing_strategies(
    switchyard_enabled,
    cost_efficient_enabled,
    expected,
):
    assert (
        router_module._strategy_savings_notice(
            switchyard_routing_enabled=switchyard_enabled,
            cost_efficient_routing_enabled=cost_efficient_enabled,
        )
        == expected
    )


def test_format_credits_usd():
    assert router_module._format_credits_usd(Decimal("1234.5")) == "$1,234.50"
    assert router_module._format_credits_usd(Decimal("0")) == "$0.00"
    assert router_module._format_credits_usd(Decimal("-3.2")) == "-$3.20"


_STRATEGY_SETTINGS_PAYLOAD = {
    "allow_flex_tier_default": True,
    "switchyard_routing_enabled": False,
}


def test_strategy_list_reports_each_strategy(monkeypatch):
    captured = {}

    def get(url, *, headers, timeout):
        captured["request"] = (url, headers["Authorization"])
        return httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "list", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert captured["request"] == (
        "https://app.router.com/session-usage/strategies",
        "Bearer router-secret",
    )
    lines = result.output.strip().splitlines()
    assert any(
        line.startswith("cost-efficient-routing") and "enabled" in line
        for line in lines
    )
    assert any(
        line.startswith("switchyard-routing") and "disabled" in line for line in lines
    )


def test_strategy_list_emits_agent_json(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("GET", url)
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["-o", "json", "router", "strategies", "list", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["data"] == [
        {
            "strategies": [
                {"name": "cost-efficient-routing", "enabled": True},
                {"name": "switchyard-routing", "enabled": False},
            ]
        }
    ]


def test_strategy_enable_patches_only_named_strategies(monkeypatch):
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["request"] = (url, headers["Authorization"], json)
        return httpx.Response(
            200,
            json={**_STRATEGY_SETTINGS_PAYLOAD, "switchyard_routing_enabled": True},
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "switchyard-routing",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["request"] == (
        "https://app.router.com/session-usage/strategies",
        "Bearer router-secret",
        {"switchyard_routing_enabled": True},
    )
    assert "Enabled NVIDIA NeMo Switchyard." in result.output


def test_strategy_disable_patches_false(monkeypatch):
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json={**_STRATEGY_SETTINGS_PAYLOAD, "allow_flex_tier_default": False},
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "disable",
            "cost-efficient-routing",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["json"] == {"allow_flex_tier_default": False}
    assert "Disabled Cost-efficient routing." in result.output


def test_strategies_has_no_harness_option():
    # --harness lives on 'router keys'; strategies are tied to keys, not harnesses.
    result = CliRunner().invoke(
        cli, ["router", "strategies", "--harness", "claude-code"]
    )
    assert result.exit_code == 2, result.output
    assert "No such option" in result.output
    assert "--harness" in result.output


def test_strategy_enable_reports_a_change_router_declined(monkeypatch):
    # Router answers with the effective state, which can decline a change.
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.patch",
        lambda url, *, headers, json, timeout: httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("PATCH", url)
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "switchyard-routing",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "did not leave NVIDIA NeMo Switchyard enabled" in result.output


def test_strategy_enable_requires_a_strategy_name():
    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "enable", "--api-key", "router-secret"],
    )

    assert result.exit_code != 0
    assert "Name at least one strategy" in result.output


def test_strategy_commands_need_a_configured_key(monkeypatch):
    monkeypatch.setattr(router_module, "_stored_router_api_key_choices", lambda: [])

    result = CliRunner().invoke(cli, ["--human", "router", "strategies", "list"])

    assert result.exit_code != 0
    assert "ramp router configure" in result.output


def test_strategy_subcommands_inherit_the_group_api_key(monkeypatch):
    monkeypatch.setattr(router_module, "_stored_router_api_key_choices", lambda: [])
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["authorization"] = headers["Authorization"]
        return httpx.Response(
            200,
            json={**_STRATEGY_SETTINGS_PAYLOAD, "switchyard_routing_enabled": True},
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "--api-key",
            "group-secret",
            "enable",
            "switchyard-routing",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["authorization"] == "Bearer group-secret"


def test_group_api_key_flag_beats_the_environment_variable(monkeypatch):
    # Subcommands also bind the env var, so without explicit precedence an
    # ambient environment value would override the flag the user typed.
    monkeypatch.setenv(router_module.CONFIGURE_KEY_ENV, "environment-secret")
    monkeypatch.setattr(router_module, "_stored_router_api_key_choices", lambda: [])
    captured = {}

    def get(url, *, headers, timeout):
        captured["authorization"] = headers["Authorization"]
        return httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("GET", url)
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", get)

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "group-secret", "list"],
    )

    assert result.exit_code == 0, result.output
    assert captured["authorization"] == "Bearer group-secret"


def test_strategy_commands_reject_a_blank_api_key(monkeypatch):
    # A blank key (for example an unset shell variable) must not silently
    # fall back to a stored key and change that account instead.
    monkeypatch.setattr(
        router_module,
        "_stored_router_api_key_choices",
        lambda: [("stored-secret", ("codex",))],
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: pytest.fail("no request should be sent"),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "list", "--api-key", ""],
    )

    assert result.exit_code != 0
    assert "empty" in result.output
    assert "stored-secret" not in result.output


def test_strategy_list_json_includes_the_selectable_switchyard_options(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_switchyard_payload(), request=httpx.Request("GET", url)
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["-o", "json", "router", "strategies", "list", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    switchyard = json.loads(result.output)["data"][0]["switchyard"]
    assert [option["id"] for option in switchyard["efficient_models"]] == [
        "openai:gpt-5.6-luna",
        "fireworks:kimi-k2",
        "fireworks:qwen-lite",
    ]
    assert "sensitivity_configs" not in switchyard


def test_strategy_list_explains_missing_endpoint(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            404, json={}, request=httpx.Request("GET", url)
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "list", "--api-key", "router-secret"],
    )

    assert result.exit_code != 0
    assert "doesn't support strategy management" in result.output


def test_bare_strategies_shows_the_config_when_it_cannot_prompt(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("GET", url)
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    lines = result.output.strip().splitlines()
    assert any(
        line.startswith("cost-efficient-routing") and "enabled" in line
        for line in lines
    )
    assert any(
        line.startswith("switchyard-routing") and "disabled" in line for line in lines
    )


def test_bare_strategies_toggles_interactively(monkeypatch):
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("GET", url)
        ),
    )
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json={"allow_flex_tier_default": False, "switchyard_routing_enabled": True},
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)
    # The picker opens with the current state pre-checked; the user flips both.
    picker = _capture_picker(monkeypatch, ["switchyard-routing"])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert [choice.value for choice in picker["choices"]] == [
        "cost-efficient-routing",
        "switchyard-routing",
    ]
    assert picker["initial"] == ["cost-efficient-routing"]
    assert captured["json"] == {
        "allow_flex_tier_default": False,
        "switchyard_routing_enabled": True,
    }
    assert "Disabled Cost-efficient routing." in result.output
    assert "Enabled NVIDIA NeMo Switchyard." in result.output


def test_bare_strategies_reports_when_nothing_changed(monkeypatch):
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_STRATEGY_SETTINGS_PAYLOAD, request=httpx.Request("GET", url)
        ),
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.patch",
        lambda url, *, headers, json, timeout: pytest.fail("nothing should be sent"),
    )
    _capture_picker(monkeypatch, ["cost-efficient-routing"])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert "No strategy changes." in result.output


_SWITCHYARD_STATE = {
    "config": {
        "efficient_model": None,
        "effort": None,
    },
    "defaults": {
        "efficient_model": "openai:gpt-5.6-luna",
        "effort": "high",
    },
    "efficient_models": [
        {
            "id": "openai:gpt-5.6-luna",
            "display_name": "GPT-5.6 Luna",
            "efforts": ["low", "medium", "high"],
        },
        {
            "id": "fireworks:kimi-k2",
            "display_name": "Kimi K2",
            "efforts": ["none", "low"],
        },
        {"id": "fireworks:qwen-lite", "display_name": "Qwen Lite", "efforts": []},
    ],
}


def _switchyard_payload(config_overrides=None, enabled=False):
    state = copy.deepcopy(_SWITCHYARD_STATE)
    if config_overrides:
        state["config"].update(config_overrides)
    return {
        **_STRATEGY_SETTINGS_PAYLOAD,
        "switchyard_routing_enabled": enabled,
        "switchyard": state,
    }


def _sequence_selects(monkeypatch, answers):
    """Answer each questionary.select in order, recording how it was built."""
    calls = []

    def select(message, **kwargs):
        calls.append({"message": message, **kwargs})
        answer = answers[len(calls) - 1]

        class Prompt:
            def ask(self):
                return answer

        return Prompt()

    monkeypatch.setattr(router_module.questionary, "select", select)
    return calls


def test_strategy_list_shows_the_switchyard_configuration(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_switchyard_payload(), request=httpx.Request("GET", url)
        ),
    )

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "list", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert "model: GPT-5.6 Luna (default)" in result.output
    assert "thinking: high (default)" in result.output
    assert "sensitivity" not in result.output.lower()


def test_bare_strategies_offers_the_default_switchyard_config(monkeypatch):
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_switchyard_payload(), request=httpx.Request("GET", url)
        ),
    )
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json=_switchyard_payload(enabled=True),
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)
    _capture_picker(monkeypatch, ["cost-efficient-routing", "switchyard-routing"])
    selects = _sequence_selects(monkeypatch, ["default"])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    # The default option says exactly what the default is.
    default_title = selects[0]["choices"][0].title
    assert "GPT-5.6 Luna model, high thinking" in default_title
    assert "sensitivity" not in default_title.lower()
    assert selects[0]["choices"][1].title == "Custom — choose the model and thinking"
    assert captured["json"] == {
        "switchyard_routing_enabled": True,
        "switchyard_config": None,
    }
    assert "Enabled NVIDIA NeMo Switchyard." in result.output
    assert "Switchyard: model: GPT-5.6 Luna (default)" in result.output


def test_bare_strategies_configures_switchyard_custom(monkeypatch):
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_switchyard_payload(), request=httpx.Request("GET", url)
        ),
    )
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json=_switchyard_payload(
                {
                    "efficient_model": "fireworks:kimi-k2",
                    "effort": "low",
                },
                enabled=True,
            ),
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)
    _capture_picker(monkeypatch, ["cost-efficient-routing", "switchyard-routing"])
    selects = _sequence_selects(monkeypatch, ["custom", "fireworks:kimi-k2", "low"])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert len(selects) == 3
    assert captured["json"] == {
        "switchyard_routing_enabled": True,
        "switchyard_config": {
            "efficient_model": "fireworks:kimi-k2",
            "effort": "low",
        },
    }
    # Model choices show display names only — no provider or catalog id.
    assert [choice.title for choice in selects[1]["choices"]] == [
        "GPT-5.6 Luna — default",
        "Kimi K2",
        "Qwen Lite",
    ]
    # The thinking picker offers only the chosen model's advertised efforts,
    # after the no-override entry.
    thinking_values = [choice.value for choice in selects[2]["choices"]]
    assert thinking_values == ["", "none", "low"]
    assert "Switchyard: model: Kimi K2 · thinking: low" in result.output
    assert "sensitivity" not in result.output.lower()


def test_bare_strategies_skips_the_thinking_prompt_without_advertised_efforts(
    monkeypatch,
):
    monkeypatch.setattr(router_module, "_can_draw_picker", lambda _ctx: True)
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.get",
        lambda url, *, headers, timeout: httpx.Response(
            200, json=_switchyard_payload(), request=httpx.Request("GET", url)
        ),
    )
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json=_switchyard_payload(
                {
                    "efficient_model": "fireworks:qwen-lite",
                },
                enabled=True,
            ),
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)
    _capture_picker(monkeypatch, ["cost-efficient-routing", "switchyard-routing"])
    # No thinking answer: a model with no advertised efforts must not prompt.
    selects = _sequence_selects(monkeypatch, ["custom", "fireworks:qwen-lite"])

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "strategies", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert len(selects) == 2
    assert captured["json"]["switchyard_config"] == {
        "efficient_model": "fireworks:qwen-lite",
        "effort": None,
    }


def test_strategy_enable_sends_switchyard_config_flags(monkeypatch):
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json=_switchyard_payload(
                {
                    "efficient_model": "fireworks:kimi-k2",
                    "effort": "low",
                },
                enabled=True,
            ),
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "switchyard-routing",
            "--model",
            "fireworks:kimi-k2",
            "--thinking",
            "low",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["json"] == {
        "switchyard_routing_enabled": True,
        "switchyard_config": {
            "efficient_model": "fireworks:kimi-k2",
            "effort": "low",
        },
    }
    assert "Enabled NVIDIA NeMo Switchyard." in result.output
    assert "Switchyard: model: Kimi K2 · thinking: low" in result.output
    assert "sensitivity" not in result.output.lower()


def test_strategy_enable_rejects_removed_sensitivity_flag():
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "switchyard-routing",
            "--sensitivity",
            "balanced",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "No such option" in result.output
    assert "--sensitivity" in result.output


def test_strategy_enable_default_config_resets_overrides(monkeypatch):
    captured = {}

    def patch(url, *, headers, json, timeout):
        captured["json"] = json
        return httpx.Response(
            200,
            json=_switchyard_payload(enabled=True),
            request=httpx.Request("PATCH", url),
        )

    monkeypatch.setattr("ramp_cli.commands.router.httpx.patch", patch)

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "switchyard-routing",
            "--default-config",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code == 0, result.output
    assert captured["json"] == {
        "switchyard_routing_enabled": True,
        "switchyard_config": None,
    }


def test_strategy_enable_rejects_config_flags_without_switchyard():
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "cost-efficient-routing",
            "--model",
            "fireworks:kimi-k2",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "include switchyard-routing" in result.output


def test_strategy_enable_surfaces_router_config_validation_errors(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router.httpx.patch",
        lambda url, *, headers, json, timeout: httpx.Response(
            422,
            json={"error": {"message": "Unknown Switchyard efficient model `oops`."}},
            request=httpx.Request("PATCH", url),
        ),
    )

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "strategies",
            "enable",
            "switchyard-routing",
            "--model",
            "oops",
            "--api-key",
            "router-secret",
        ],
    )

    assert result.exit_code != 0
    assert "Unknown Switchyard efficient model `oops`." in result.output


def _cursor_override(base_url):
    """Write Cursor's OpenAI base-URL override where Cursor keeps it."""
    path = cursor.user_dir() / "globalStorage" / "state.vscdb"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)")
        db.execute(
            "INSERT INTO ItemTable VALUES (?, ?)",
            (cursor._SETTINGS_KEY, json.dumps({"openAIBaseUrl": base_url})),
        )


def test_cursor_counts_as_routed_only_when_its_override_points_at_router():
    assert not cursor.is_installed()
    assert not router_module._cursor_routes_to_router()
    _cursor_override(" https://api.router.com/v1/ ")
    assert cursor.is_installed()
    assert cursor.override_base_url() == "https://api.router.com/v1"
    assert router_module._cursor_routes_to_router()


def test_cursor_pointed_elsewhere_or_unreadable_is_not_routed():
    _cursor_override("https://api.openai.com/v1")
    assert not router_module._cursor_routes_to_router()
    (cursor.user_dir() / "globalStorage" / "state.vscdb").write_text("not sqlite")
    assert cursor.override_base_url() is None


# Background refreshes update model data and relocate missing managed plugin
# paths; other settings stay as the user has them.


def _background_refresh(monkeypatch):
    monkeypatch.setattr(router_module, "refresh_version_cache", lambda: None)
    result = CliRunner().invoke(cli, ["--human", "router", "sync", "--detached"])
    assert result.exit_code == 0, result.output
    return result


def _plugin_upgrade_fixture(tmp_path, monkeypatch, variant, *, remove_old=True):
    client = "pi" if variant == "pi" else "opencode"
    current = router_module.integration_package_path(client).resolve()
    old = (
        tmp_path
        / "old install"
        / "ramp_cli"
        / "router_integrations"
        / "packages"
        / current.name
    )
    (old / "src").mkdir(parents=True)
    (old / "package.json").write_text("{}")
    (old / "src/index.ts").write_text("// old installation\n")
    monkeypatch.setattr(router_module, "integration_package_path", lambda _client: old)
    if client == "pi":
        monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
        _mock_models(monkeypatch, [{"id": "stable"}])
        _configure_agent("pi")
        paths = [tmp_path / "pi/settings.json"]
    else:
        monkeypatch.setenv(
            "RAMP_OPENCODE_MAJOR", "2" if variant == "opencode2" else "1"
        )
        _connect_opencode(tmp_path, monkeypatch, models=[{"id": "stable"}])
        paths = [
            tmp_path / "opencode/opencode.json",
            router_module._opencode_cli_config_path()
            if variant == "opencode2"
            else router_module._opencode_tui_config_path(),
        ]
    state_path = paths[0].parent / "ramp-router-state.json"
    assert json.loads(state_path.read_text())["installed_plugin_path"] == str(old)
    if remove_old:
        old.rename(old.with_name("retired-package"))
    monkeypatch.setattr(
        router_module, "integration_package_path", lambda _client: current
    )
    return client, old, current, paths, state_path


@pytest.mark.parametrize("variant", ["opencode1", "opencode2", "pi"])
@pytest.mark.parametrize("legacy", [False, True])
def test_session_sync_repairs_moved_plugins_with_service_disabled(
    tmp_path, monkeypatch, variant, legacy
):
    client, old, current, paths, state_path = _plugin_upgrade_fixture(
        tmp_path, monkeypatch, variant
    )
    state = json.loads(state_path.read_text())
    if legacy:
        state.pop("installed_plugin_path")
        state_path.write_text(json.dumps(state))
    before = {path: _with_comment(path) for path in paths}
    auxiliary = {
        p: p.read_bytes()
        for p in paths[0].parent.glob("*.json")
        if p not in {*paths, state_path}
    }
    assert not router_module.router_schedule.background_enabled()

    _background_refresh(monkeypatch)
    assert not router_module.router_schedule.background_enabled()

    old_source = str(old) if client == "pi" else old.as_uri()
    new_source = str(current) if client == "pi" else current.as_uri()
    for path, text in before.items():
        assert path.read_text() == text.replace(
            json.dumps(old_source), json.dumps(new_source)
        )
    assert json.loads(state_path.read_text()) == {
        **state,
        "installed_plugin_path": str(current),
    }
    assert all(p.read_bytes() == contents for p, contents in auxiliary.items())
    stamps = {p: p.stat().st_mtime_ns for p in [*paths, state_path]}
    _background_refresh(monkeypatch)
    assert all(p.stat().st_mtime_ns == stamp for p, stamp in stamps.items())


@pytest.mark.parametrize("variant", ["opencode1", "opencode2", "pi"])
@pytest.mark.parametrize(
    "replacement",
    [None, "/custom/missing/provider", "../relative/provider", "npm:custom-provider"],
)
def test_session_sync_preserves_existing_or_user_changed_plugin_sources(
    tmp_path, monkeypatch, variant, replacement
):
    client, old, _, paths, state_path = _plugin_upgrade_fixture(
        tmp_path, monkeypatch, variant, remove_old=replacement is not None
    )
    original_source = str(old) if client == "pi" else old.as_uri()
    for path in paths:
        if replacement is not None:
            path.write_text(
                path.read_text().replace(
                    json.dumps(original_source), json.dumps(replacement)
                )
            )
    before = {p: p.read_bytes() for p in [*paths, state_path]}
    # Exercise only relocation: other model changes have their own coverage.
    router_module._repair_moved_plugin(client, paths[0])
    assert all(p.read_bytes() == contents for p, contents in before.items())


def test_legacy_plugin_repair_preserves_preexisting_registration(tmp_path, monkeypatch):
    client, old, _, paths, state_path = _plugin_upgrade_fixture(
        tmp_path, monkeypatch, "pi"
    )
    state = json.loads(state_path.read_text())
    state.pop("installed_plugin_path")
    state["package_entries"] = [str(old)]
    state_path.write_text(json.dumps(state))
    before = paths[0].read_bytes()
    router_module._repair_moved_plugin(client, paths[0])
    assert paths[0].read_bytes() == before


def test_plugin_repair_rolls_back_all_files_when_a_write_fails(tmp_path, monkeypatch):
    client, _, _, paths, state_path = _plugin_upgrade_fixture(
        tmp_path, monkeypatch, "opencode2"
    )
    before = {p: p.read_bytes() for p in [*paths, state_path]}
    write = router_module._write_private_file
    failed = False

    def fail_once(path, content):
        nonlocal failed
        if path == paths[1] and not failed:
            failed = True
            raise OSError("test write failure")
        return write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_once)
    with pytest.raises(click.ClickException):
        router_module._repair_moved_plugin(client, paths[0])
    assert all(p.read_bytes() == contents for p, contents in before.items())


def test_detached_sync_repairs_plugin_before_network_discovery(tmp_path, monkeypatch):
    client, old, current, paths, _ = _plugin_upgrade_fixture(
        tmp_path, monkeypatch, "pi"
    )

    def offline(*_args, **_kwargs):
        raise click.ClickException("offline")

    monkeypatch.setattr(router_module, "_fetch_models", offline)
    monkeypatch.setattr(router_module, "refresh_version_cache", lambda: None)
    result = CliRunner().invoke(cli, ["--human", "router", "sync", "--detached"])
    assert result.exit_code != 0
    assert "offline" in result.output
    assert json.loads(paths[0].read_text())["packages"] == [str(current)]


def test_failed_full_refresh_keeps_plugin_ownership_in_sync(tmp_path, monkeypatch):
    _, _, current, paths, state_path = _plugin_upgrade_fixture(
        tmp_path, monkeypatch, "opencode2"
    )
    before = {p: p.read_bytes() for p in [*paths, state_path]}
    write = router_module._write_private_file
    failed = False

    def fail_once(path, content):
        nonlocal failed
        if path == paths[1] and not failed:
            failed = True
            raise OSError("test write failure")
        return write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_once)
    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert result.exit_code != 0
    assert all(p.read_bytes() == contents for p, contents in before.items())
    _background_refresh(monkeypatch)
    assert json.loads(state_path.read_text())["installed_plugin_path"] == str(current)
    assert all(
        json.loads(p.read_text())["plugins"][0]["package"] == current.as_uri()
        for p in paths
    )


def test_background_refresh_moves_only_the_claude_code_model(tmp_path, monkeypatch):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "retired"}, {"id": "gpt-5.4"}]
    )
    settings = json.loads(settings_path.read_text())
    assert settings["model"] == "retired"
    # The user's own edits since configure, which a full refresh rewrites.
    settings["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "950000"
    settings["env"]["ROUTER_BASE_URL"] = "https://user-edit.test"
    settings["statusLine"] = {"type": "command", "command": "my-line"}
    settings_path.write_text(json.dumps(settings))
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])

    _background_refresh(monkeypatch)

    assert json.loads(settings_path.read_text()) == {**settings, "model": "gpt-5.4"}
    # Recorded as Router's write, so unconfigure still restores the original.
    state = claude_code.read_state(settings_path)
    assert state["written"]["top_level"]["model"] == "gpt-5.4"


def test_background_refresh_keeps_a_claude_code_model_the_user_chose(
    tmp_path, monkeypatch
):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "retired"}, {"id": "gpt-5.4"}]
    )
    settings = json.loads(settings_path.read_text())
    settings["model"] = "opus"  # outside Router's list: the user's own pick
    settings_path.write_text(json.dumps(settings))
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])

    _background_refresh(monkeypatch)

    assert json.loads(settings_path.read_text()) == settings


@pytest.mark.parametrize("signed_in", [True, False])
def test_codex_gateway_setup_and_upgrade(tmp_path, monkeypatch, signed_in):
    live_catalog = _mock_codex_catalog(monkeypatch)
    home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(home))
    path = home / "config.toml"
    repo = router_module.router_repo
    tls = router_module.codex_tls
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("CODEX_CA_CERTIFICATE", raising=False)
    monkeypatch.setattr(
        tls, "_issue", lambda: {"ca": "test issuer", "expires": 4102444800}
    )
    repo.router_local_auth.make_directory(home)
    env = home / ".env"
    env.write_text("OTHER=value")
    if signed_in:
        _mock_models(monkeypatch)
        _configure_agent("codex")
        transcript = _write_codex_session(
            home / "sessions", "chat.jsonl", "chat", "ramp-router"
        )
        before = path.read_text()
        assert "ramp-router-siwc" not in before
    _mock_models(monkeypatch, codex_gateway=True)
    monkeypatch.setattr(repo, "service_supported", lambda: True)
    monkeypatch.setattr(repo, "START_WAIT_SECONDS", 0)
    monkeypatch.setattr(repo, "health", lambda port=None: {"codex_gateway": True})
    if signed_in:
        _background_refresh(monkeypatch)
        assert path.read_text() == before
    monkeypatch.setattr(repo, "health", lambda port=None: {"codex_gateway_tls": True})
    identity = config_dir() / tls.IDENTITY
    signals = config_dir() / "restart-required"
    signal = signals / "codex.json"
    monkeypatch.setattr(tls, "_check_available", lambda port: None)
    if signed_in:

        def busy(port):
            assert port == 47318
            raise OSError("Address already in use")

        with monkeypatch.context() as conflict:
            conflict.setattr(tls, "_check_available", busy)
            _background_refresh(monkeypatch)
            assert not identity.exists()
            assert env.read_text() == "OTHER=value"
            assert path.read_text() == before

        env.write_text("SSL_CERT_FILE=/company/custom.pem")
        _background_refresh(monkeypatch)
        assert env.read_text() == "SSL_CERT_FILE=/company/custom.pem"
        assert not identity.exists()
        assert path.read_text() == before
        env.write_text("OTHER=value")

        def reject(port, ca):
            raise OSError("untrusted")

        monkeypatch.setattr(tls, "_verify", reject)
        _background_refresh(monkeypatch)
        assert not signal.exists()
        assert not identity.exists()
        assert env.read_text() == "OTHER=value"
        assert path.read_text() == before
    monkeypatch.setattr(tls, "_verify", lambda port, ca: None)
    run = subprocess.run

    def login(args, **kwargs):
        if args[1:] == ["login", "status"]:
            return subprocess.CompletedProcess(
                args,
                0,
                b"",
                b"Logged in using ChatGPT"
                if signed_in
                else b"Logged in using an API key",
            )
        return run(args, **kwargs)

    monkeypatch.setattr(router_module.subprocess, "run", login)
    if signed_in:
        _background_refresh(monkeypatch)
    else:
        _configure_agent("codex")
    config = tomllib.loads(path.read_text())
    providers = config["model_providers"]
    assert providers["ramp-router"]["name"] == "Ramp Router (Legacy)"
    assert "auth" in providers["ramp-router"]
    gateway = providers["ramp-router-siwc"]
    assert gateway["name"] == "Ramp Router"
    for provider in (gateway, providers["ramp-router"]):
        assert provider["http_headers"]["X-Gateway-Model-View"] == "compact"
    tls_port = json.loads(identity.read_text())["port"]
    assert tls_port == 47318
    endpoint = repo.wrap_url(ROUTER_BASE_URL, tls_port).replace("http://", "https://")
    assert env.read_text().count("SSL_CERT_FILE=") == 1
    assert gateway["base_url"] == endpoint
    receipt_path = home / "ramp-router-state.json"
    assert list(signals.iterdir()) == [signal]
    migrated = json.loads(signal.read_text())["restart_required_at"]
    assert migrated > 0
    router_module._set_restart_nudge("pi", required=True)
    pi_signal = (signals / "pi.json").read_text()
    if signed_in:
        # Existing HTTP installs must upgrade without reconsidering the user's
        # provider choice, even when Codex no longer reports a ChatGPT login.
        receipt = json.loads(receipt_path.read_text())
        old_endpoint = repo.wrap_url(ROUTER_BASE_URL, 47317)
        old_gateway = {**gateway, "base_url": old_endpoint}
        receipt["codex_gateway_version"] = 1
        receipt["codex_gateway_digest"] = router_module._gateway_digest(old_gateway)
        receipt_path.write_text(json.dumps(receipt))
        path.write_text(path.read_text().replace(endpoint, old_endpoint))
        tls.remove(home)
        monkeypatch.setattr(router_module, "_codex_chatgpt_login", lambda _: False)
        _background_refresh(monkeypatch)
        config = tomllib.loads(path.read_text())
        gateway = config["model_providers"]["ramp-router-siwc"]
        endpoint = gateway["base_url"]
        assert endpoint.startswith("https://127.0.0.1:")
        upgraded = json.loads(signal.read_text())["restart_required_at"]
        assert upgraded > migrated
        migrated = upgraded
        assert config["model_provider"] == "ramp-router-siwc"
    assert repo.listener_port() == 47317
    assert not repo.enabled()
    assert gateway["requires_openai_auth"] and "auth" not in gateway
    token = gateway["http_headers"]["X-Gateway-Key"]
    assert token.startswith("ramp-local-")
    assert repo.upstream_api_key(token, endpoint) == "router-secret"
    assert "router-secret" not in path.read_text()
    if not signed_in:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
        monkeypatch.setattr(repo, "ensure_running", lambda: True)
        repo._save_settings({**repo.load_settings(), "enabled": True})
        _configure_agent("claude-code")
        _refresh_agents()
        claude = tmp_path / "claude" / "settings.json"
        assert repo.is_wrapped(
            json.loads(claude.read_text())["env"]["ANTHROPIC_BASE_URL"]
        )
        assert repo.is_wrapped(
            tomllib.loads(path.read_text())["model_providers"]["ramp-router"][
                "base_url"
            ]
        )
        protected = (path, claude, repo.settings_path(), signal)
        before_change = {file: file.read_bytes() for file in protected}
    port_change = CliRunner().invoke(
        cli, ["--human", "router", "agent", "enable", "--port", "47319"]
    )
    assert port_change.exit_code != 0
    assert "unconfigure codex" in port_change.output
    assert repo.listener_port() == 47317
    if not signed_in:
        for file, contents in before_change.items():
            assert file.read_bytes() == contents, file.name
        repo._save_settings({**repo.load_settings(), "enabled": False})
        _unconfigure_agent("claude-code")
    assert (
        tomllib.loads(path.read_text())["model_providers"]["ramp-router-siwc"]
        == gateway
    )
    assert "model_catalog_json" not in config
    assert config["model_provider"] == (
        "ramp-router-siwc" if signed_in else "ramp-router"
    )
    runner = CliRunner()
    listed = runner.invoke(cli, ["--agent", "router", "configure", "list"])
    assert listed.exit_code == 0, listed.output
    row = next(
        item for item in json.loads(listed.output)["data"] if item["harness"] == "codex"
    )
    assert row["connected"] and row["endpoint"] == ROUTER_BASE_URL
    assert row["auth_mode"] == ("chatgpt" if signed_in else "router")
    assert token not in listed.output and "router-secret" not in listed.output
    assert (
        json.loads((home / "ramp-router-state.json").read_text())[
            "codex_gateway_version"
        ]
        == 2
    )
    if signed_in:
        assert _codex_session_provider(transcript) == "ramp-router-siwc"
        later = _write_codex_session(
            home / "sessions", "later.jsonl", "later", "openai"
        )
        with sqlite3.connect(home / "state_5.sqlite") as db:
            db.execute(
                "CREATE TABLE threads (id TEXT PRIMARY KEY, model_provider TEXT)"
            )
            db.execute("INSERT INTO threads VALUES ('later', 'openai')")
        _refresh_agents()
        assert _codex_session_provider(later) == "ramp-router-siwc"
        query = "SELECT model_provider FROM threads WHERE id = 'later'"
        assert db.execute(query).fetchone() == ("ramp-router-siwc",)
        live_catalog["models"].append(
            {
                "slug": "chatgpt-only",
                "display_name": "ChatGPT only",
                "base_instructions": "ChatGPT prompt",
            }
        )
        choices = runner.invoke(
            cli, ["--agent", "router", "configure", "models", "codex"]
        )
        assert choices.exit_code == 0, choices.output
        assert "chatgpt-only" in choices.output
        saved = runner.invoke(
            cli,
            [
                "--agent",
                "router",
                "configure",
                "model",
                "codex",
                "--model",
                "chatgpt-only",
            ],
        )
        assert saved.exit_code == 0, saved.output
        assert (home / "ramp-router-instructions.md").read_text() == "ChatGPT prompt"
        assert tomllib.loads(path.read_text()) == {**config, "model": "chatgpt-only"}
        _background_refresh(monkeypatch)
        assert tomllib.loads(path.read_text())["model"] == "chatgpt-only"
        before = path.read_text()
        _mock_models(monkeypatch)
        _refresh_agents()
        _background_refresh(monkeypatch)
        assert path.read_text() == before
        _mock_models(monkeypatch, codex_gateway=True)
    chosen = "ramp-router" if signed_in else "ramp-router-siwc"
    receipt = json.loads(receipt_path.read_text())
    receipt["codex_model_view"] = "all"
    receipt_path.write_text(json.dumps(receipt))
    path.write_text(
        path.read_text()
        .replace("http_headers =", '"http_headers" =', 1)
        .replace(
            f'model_provider = "{config["model_provider"]}"',
            f'model_provider = "{chosen}"',
        )
    )
    _refresh_agents()
    changed_view = json.loads(signal.read_text())["restart_required_at"]
    assert changed_view > migrated
    migrated = changed_view
    _background_refresh(monkeypatch)
    assert tomllib.loads(path.read_text())["model_provider"] == chosen
    for provider in tomllib.loads(path.read_text())["model_providers"].values():
        assert provider["http_headers"]["X-Gateway-Model-View"] == "all"
    assert path.read_text().count("[model_providers.ramp-router-siwc]") == 1
    saved_identity = json.loads(identity.read_text())
    assert json.loads(signal.read_text())["restart_required_at"] == migrated
    repo.router_local_auth.write_private(
        identity, json.dumps({**saved_identity, "port": 49123, "expires": 1})
    )
    monkeypatch.setenv("SSL_CERT_FILE", str(home / "company.pem"))
    _background_refresh(monkeypatch)
    assert json.loads(identity.read_text())["expires"] == 1
    assert json.loads(signal.read_text())["restart_required_at"] == migrated
    # Codex inherits the forward-slash form from .env even on Windows.
    monkeypatch.setenv(
        "SSL_CERT_FILE", (config_dir() / tls.BUNDLE).absolute().as_posix()
    )
    _background_refresh(monkeypatch)
    renewed = json.loads(identity.read_text())
    assert renewed["expires"] > 1 and renewed["port"] == 49123
    assert json.loads(signal.read_text())["restart_required_at"] > migrated
    assert "https://127.0.0.1:49123/" in path.read_text()
    removed = runner.invoke(
        cli, ["--agent", "router", "configure", "disconnect", "codex"]
    )
    assert removed.exit_code == 0, removed.output
    listed = runner.invoke(cli, ["--agent", "router", "configure", "list"])
    assert not next(
        item for item in json.loads(listed.output)["data"] if item["harness"] == "codex"
    )["connected"]
    assert "ramp-router-siwc" not in path.read_text()
    assert env.read_text() == "OTHER=value"
    assert not identity.exists()
    assert not (config_dir() / tls.BUNDLE).exists()
    assert not signal.exists()
    assert (signals / "pi.json").read_text() == pi_signal
    assert repo.listener_port() is None
    if signed_in:
        assert _codex_session_provider(transcript) == "openai"
        assert _codex_session_provider(later) == "openai"
        assert db.execute(query).fetchone() == ("openai",)
        db.close()


def test_background_refresh_moves_only_the_codex_model_and_catalog(
    tmp_path, monkeypatch
):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_codex_catalog(monkeypatch, slugs=("retired", "gpt-5.4"))
    _mock_models(monkeypatch, [{"id": "retired"}, {"id": "gpt-5.4"}])
    _configure_agent("codex")
    config_path = codex_home / "config.toml"
    config = config_path.read_text()
    assert tomllib.loads(config)["model"] == "retired"
    # The user's own edit since configure, in the Router provider block.
    edited = config.replace(
        "[model_providers.ramp-router]",
        "[model_providers.ramp-router]\nstream_idle_timeout_ms = 1",
    )
    assert edited != config
    config_path.write_text(edited)
    key = (codex_home / "ramp-router-key").read_text()
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])

    _background_refresh(monkeypatch)

    assert config_path.read_text() == edited.replace(
        'model = "retired"', 'model = "gpt-5.4"'
    )
    catalog = json.loads((codex_home / router_module.CODEX_ROUTER_CATALOG).read_text())
    assert [model["slug"] for model in catalog["models"]] == ["gpt-5.4"]
    receipt = json.loads((codex_home / "ramp-router-state.json").read_text())
    assert receipt[router_module.CODEX_ROUTER_CATALOG_DIGEST_KEY] == (
        router_module._content_digest(
            (codex_home / router_module.CODEX_ROUTER_CATALOG).read_text()
        )
    )
    # The harness prompt follows the model it was read for.
    instructions = codex_home / "ramp-router-instructions.md"
    assert instructions.read_text() == "NATIVE PROMPT FOR gpt-5.4"
    assert (codex_home / "ramp-router-key").read_text() == key


def test_background_refresh_moves_only_the_opencode_model(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    config_path = tmp_path / "opencode" / "opencode.json"
    config = json.loads(config_path.read_text())
    config["model"] = "ramp-router/switchyard"
    config["plugin"][0][1]["apiKey"] = "user-rotated"
    config_path.write_text(json.dumps(config))
    _mock_models(monkeypatch, [{"id": "gpt-5.6-sol"}], key="user-rotated")

    _background_refresh(monkeypatch)

    assert json.loads(config_path.read_text()) == {
        **config,
        "model": "ramp-router/gpt-5.6-sol",
    }


def _configure_codex_with_admin_default(tmp_path, monkeypatch, model):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        coding_agent_settings=_admin_default(model),
    )
    _configure_agent("codex")
    return codex_home


def test_background_refresh_applies_and_caches_a_new_codex_admin_default(
    tmp_path, monkeypatch
):
    codex_home = _configure_codex_with_admin_default(tmp_path, monkeypatch, "b")
    config_path = codex_home / "config.toml"
    assert tomllib.loads(config_path.read_text())["model"] == "b"
    _mock_models(
        monkeypatch,
        [{"id": "a"}, {"id": "b"}, {"id": "c"}],
        coding_agent_settings=_admin_default("c"),
    )

    _background_refresh(monkeypatch)

    assert tomllib.loads(config_path.read_text())["model"] == "c"
    # The hooks put back the cached copy, so it must follow.
    receipt = _codex_router_state(codex_home)
    assert receipt[router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY] == "c"


def test_background_refresh_keeps_the_codex_admin_default_when_router_is_silent(
    tmp_path, monkeypatch
):
    codex_home = _configure_codex_with_admin_default(tmp_path, monkeypatch, "b")
    # The settings endpoint fails: no answer, not "no default".
    _mock_models(monkeypatch, [{"id": "a"}, {"id": "b"}, {"id": "c"}])

    _background_refresh(monkeypatch)

    assert tomllib.loads((codex_home / "config.toml").read_text())["model"] == "b"
    receipt = _codex_router_state(codex_home)
    assert receipt[router_module.CODEX_ADMIN_DEFAULT_MODEL_STATE_KEY] == "b"


def test_background_refresh_moves_the_opencode_v2_plugin_default(tmp_path, monkeypatch):
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    _connect_opencode(tmp_path, monkeypatch)
    config_path = tmp_path / "opencode" / "opencode.json"
    cli_path = router_module._opencode_cli_config_path()
    config = json.loads(config_path.read_text())
    cli_config = json.loads(cli_path.read_text())
    assert "model" not in config
    assert config["plugins"][0]["options"]["defaultModel"] != "gpt-5.7"
    _mock_models(monkeypatch, [{"id": "gpt-5.7"}])

    _background_refresh(monkeypatch)

    for path, before in ((config_path, config), (cli_path, cli_config)):
        after = json.loads(path.read_text())
        assert after["plugins"][0]["options"].pop("defaultModel") == "gpt-5.7"
        before["plugins"][0]["options"].pop("defaultModel")
        # No top-level model appears, and nothing else moves.
        assert after == before


_COMMENT = "// kept by the background refresh\n"


def _with_comment(path):
    """Put a comment and a trailing comma into a config the CLI wrote."""
    text = path.read_text().rstrip()
    assert text.endswith("}")
    text = _COMMENT + text[:-1].rstrip() + ",\n}\n"
    path.write_text(text)
    return text


def test_background_refresh_keeps_comments_in_an_opencode_config(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    config_path = tmp_path / "opencode" / "opencode.json"
    text = _with_comment(config_path)
    old = json5.loads(text)["model"]
    _mock_models(monkeypatch, [{"id": "gpt-5.7"}])

    _background_refresh(monkeypatch)

    assert config_path.read_text() == text.replace(
        json.dumps(old), '"ramp-router/gpt-5.7"'
    )


def test_background_refresh_keeps_comments_in_opencode_v2_configs(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("RAMP_OPENCODE_MAJOR", "2")
    _connect_opencode(tmp_path, monkeypatch)
    paths = [
        tmp_path / "opencode" / "opencode.json",
        router_module._opencode_cli_config_path(),
    ]
    texts = [_with_comment(path) for path in paths]
    _mock_models(monkeypatch, [{"id": "gpt-5.7"}])

    _background_refresh(monkeypatch)

    for path, text in zip(paths, texts, strict=True):
        old = json5.loads(text)["plugins"][0]["options"]["defaultModel"]
        assert path.read_text() == text.replace(
            f'"defaultModel": {json.dumps(old)}', '"defaultModel": "gpt-5.7"'
        )


def test_background_refresh_keeps_comments_in_a_pi_config(tmp_path, monkeypatch):
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    _mock_models(monkeypatch, [{"id": "retired"}, {"id": "gpt-5.7"}])
    _configure_agent("pi")
    settings_path = tmp_path / "pi" / "settings.json"
    text = _with_comment(settings_path)
    assert json5.loads(text)["defaultModel"] == "retired"
    _mock_models(monkeypatch, [{"id": "gpt-5.7"}])

    _background_refresh(monkeypatch)

    assert settings_path.read_text() == text.replace('"retired"', '"gpt-5.7"')


def test_background_refresh_never_reformats_a_commented_config(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    config_path = tmp_path / "opencode" / "opencode.json"
    text = _with_comment(config_path)
    monkeypatch.setattr(router_module.json5_edit, "replace_value", lambda *_args: None)
    _mock_models(monkeypatch, [{"id": "gpt-5.7"}])
    monkeypatch.setattr(router_module, "refresh_version_cache", lambda: None)

    result = CliRunner().invoke(cli, ["--human", "router", "sync", "--detached"])

    assert config_path.read_text() == text
    # A failure, so the scheduled job retries instead of acknowledging it.
    assert result.exit_code != 0
    assert "could not be changed without reformatting" in result.output


def test_background_refresh_pushes_switchyard_once(tmp_path, monkeypatch):
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _connect_opencode(tmp_path, monkeypatch)
    _configure_agent("codex")
    _mock_models(monkeypatch, SWITCHYARD_MODELS, switchyard_offered=True)
    config_path = codex_home / "config.toml"

    _background_refresh(monkeypatch)

    assert _opencode_model(tmp_path) == "ramp-router/switchyard"
    assert tomllib.loads(config_path.read_text())["model"] == "switchyard"

    # A model chosen after the push stays through later background runs.
    _choose("opencode", "gpt-5.6-sol")
    _choose("codex", "gpt-5.6-sol")
    _background_refresh(monkeypatch)
    assert _opencode_model(tmp_path) == "ramp-router/gpt-5.6-sol"
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.6-sol"


def test_full_refresh_still_repairs_the_whole_setup(tmp_path, monkeypatch):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "gpt-5.4"}]
    )
    settings = json.loads(settings_path.read_text())
    settings["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "950000"
    settings_path.write_text(json.dumps(settings))

    _refresh_agents()

    after = json.loads(settings_path.read_text())
    assert after["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "900000"


def _with_auto_compact_window(identifier, window):
    limits = {"context_window": 1_000_000, "max_output_tokens": 16384}
    if window is not None:
        limits["auto_compact_window"] = window
    return {"id": identifier, "router": _router_metadata(identifier, limits=limits)}


def _auto_compact_env(settings_path):
    return json.loads(settings_path.read_text())["env"].get(
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW"
    )


def test_claude_code_setup_follows_routers_listed_auto_compact_window(
    tmp_path, monkeypatch
):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [_with_auto_compact_window("gpt-5.4", 600_000)]
    )
    assert _auto_compact_env(settings_path) == "600000"

    # Flag off or the workspace opted out: the field is gone, and Router's
    # own lowered value goes back to the default cap.
    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])
    _refresh_agents()
    assert _auto_compact_env(settings_path) == "900000"


def test_background_refresh_follows_routers_listed_auto_compact_window(
    tmp_path, monkeypatch
):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "gpt-5.4"}]
    )
    assert _auto_compact_env(settings_path) == "900000"

    # The session hook and scheduled job take the background path; a cap
    # Router turns on must still reach the next session.
    _mock_models(monkeypatch, [_with_auto_compact_window("gpt-5.4", 600_000)])
    _background_refresh(monkeypatch)
    assert _auto_compact_env(settings_path) == "600000"

    _mock_models(monkeypatch, [{"id": "gpt-5.4"}])
    _background_refresh(monkeypatch)
    assert _auto_compact_env(settings_path) == "900000"


def test_a_missing_listed_window_leaves_the_users_window_alone(tmp_path, monkeypatch):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "gpt-5.4"}]
    )
    settings = json.loads(settings_path.read_text())
    settings["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "800000"
    settings_path.write_text(json.dumps(settings))

    _refresh_agents()

    assert _auto_compact_env(settings_path) == "800000"


def test_a_failed_listing_leaves_the_auto_compact_window_alone(tmp_path, monkeypatch):
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [_with_auto_compact_window("gpt-5.4", 600_000)]
    )
    before = settings_path.read_text()

    def unreachable(url, **_kwargs):
        raise httpx.ConnectTimeout("timed out", request=httpx.Request("GET", url))

    monkeypatch.setattr("ramp_cli.commands.router.httpx.get", unreachable)
    CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert settings_path.read_text() == before


def test_listed_auto_compact_window_is_the_saved_models_or_the_tightest():
    models = [
        router_module.RouterModel(
            id=row["id"],
            metadata=router_module._model_metadata(row["router"], row["id"]),
        )
        for row in (
            _with_auto_compact_window("claude-opus-5-5[1m]", 600_000),
            _with_auto_compact_window("claude-sonnet-5[1m]", 500_000),
            _with_auto_compact_window("gpt-5.4", None),
        )
    ]

    window = router_module._router_auto_compact_window
    assert window(models, "claude-opus-5-5[1m]") == 600_000
    # The saved model is uncapped: Router asks for nothing.
    assert window(models, "gpt-5.4") is None
    # No single model: the tightest window Router lists.
    assert window(models, None) == 500_000
    assert window(models[2:], None) is None


def test_with_root_model_changes_only_the_root_model_line():
    config = (
        'approval_policy = "never"\nmodel = "a"\nmodel_provider = "ramp-router"\n\n'
        '[profiles.x]\nmodel = "keep"\n'
    )
    path = router_module.Path("config.toml")

    def rewrite(text):
        return router_module._with_root_model(path, text, tomllib.loads(text), "b")

    assert rewrite(config) == config.replace('model = "a"', 'model = "b"')
    assert rewrite("[t]\nmodel = 1\n") == 'model = "b"\n[t]\nmodel = 1\n'
    # A quoted key is the same key: rewritten, never duplicated.
    assert rewrite('"model" = "a"\n') == 'model = "b"\n'


def test_repeat_claude_code_configure_manages_the_scheduled_job(tmp_path, monkeypatch):
    """The keyless shortcut honors RAMP_NO_SESSION_SYNC like every configure."""
    _configure_claude_for_subagents(monkeypatch, tmp_path, [{"id": "gpt-5.4"}])
    installs: list[bool] = []
    monkeypatch.setattr(
        router_module.router_schedule, "install", lambda: installs.append(True)
    )

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--claude-models", "all"]
    )

    assert result.exit_code == 0, result.output
    assert "Claude Code model list: all" in result.output
    assert installs == [True]


def test_background_refresh_keeps_an_opencode_model_off_router(tmp_path, monkeypatch):
    _connect_opencode(tmp_path, monkeypatch)
    config_path = tmp_path / "opencode" / "opencode.json"
    config = json.loads(config_path.read_text())
    config["model"] = "anthropic/claude-sonnet"  # the user's own provider
    config_path.write_text(json.dumps(config))

    _background_refresh(monkeypatch)

    assert json.loads(config_path.read_text()) == config


def _configure_claude_with_status_line(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)

    # _mock_models answers 404 for the status line; these tests need a real one.
    def install(_url, script_path, _skip):
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("#!/usr/bin/env python3\n")
        return True

    monkeypatch.setattr(router_module, "_install_cost_script", install)
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "gpt-5.4"}]
    )
    settings = json.loads(settings_path.read_text())
    assert settings["statusLine"]["type"] == "command"
    return settings_path


def _harness_widget(action: str):
    result = CliRunner().invoke(cli, ["--human", "router", "harness-widget", action])
    assert result.exit_code == 0, result.output
    return result


def test_harness_widget_round_trips_the_claude_code_status_line(tmp_path, monkeypatch):
    settings_path = _configure_claude_with_status_line(tmp_path, monkeypatch)
    original = json.loads(settings_path.read_text())
    assert "statusLine" in original

    _harness_widget("disable")

    assert router_settings.harness_widget_enabled() is False
    assert json.loads(settings_path.read_text()) == {
        key: value for key, value in original.items() if key != "statusLine"
    }

    _harness_widget("enable")

    assert router_settings.harness_widget_enabled() is True
    assert json.loads(settings_path.read_text()) == original


def test_harness_widget_leaves_a_users_own_status_line(tmp_path, monkeypatch):
    settings_path = _configure_claude_with_status_line(tmp_path, monkeypatch)
    settings = json.loads(settings_path.read_text())
    settings["statusLine"] = {"type": "command", "command": "my-line"}
    settings_path.write_text(json.dumps(settings))

    _harness_widget("disable")
    assert json.loads(settings_path.read_text())["statusLine"]["command"] == "my-line"

    _harness_widget("enable")
    assert json.loads(settings_path.read_text())["statusLine"]["command"] == "my-line"


@pytest.mark.parametrize("command", ["refresh", "configure"])
def test_a_disabled_harness_widget_stays_off_claude_code(
    tmp_path, monkeypatch, command
):
    settings_path = _configure_claude_with_status_line(tmp_path, monkeypatch)
    router_settings.set_harness_widget_enabled(False)
    args = (
        ["refresh"]
        if command == "refresh"
        else ["configure", "claude-code", "--api-key", "router-secret"]
    )

    result = CliRunner().invoke(cli, ["--human", "router", *args])

    assert result.exit_code == 0, result.output
    assert "statusLine" not in json.loads(settings_path.read_text())


def test_background_refresh_removes_a_disabled_claude_code_status_line(
    tmp_path, monkeypatch
):
    settings_path = _configure_claude_with_status_line(tmp_path, monkeypatch)
    router_settings.set_harness_widget_enabled(False)

    _background_refresh(monkeypatch)

    assert "statusLine" not in json.loads(settings_path.read_text())


def test_unconfigure_after_disable_leaves_no_status_line(tmp_path, monkeypatch):
    settings_path = _configure_claude_with_status_line(tmp_path, monkeypatch)
    _harness_widget("disable")

    result = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert result.exit_code == 0, result.output
    assert "statusLine" not in json.loads(settings_path.read_text())


def _configure_codex_for_widget(tmp_path, monkeypatch):
    router_settings.set_harness_widget_enabled(True)
    codex_home = tmp_path / "codex"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        '[[hooks.Stop]]\nhooks = [{ type = "command", command = "/home/me/notify.sh" }]\n'
    )
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert result.exit_code == 0, result.output
    return codex_home


def _cost_hook_commands(codex_home):
    return [
        group["hooks"][0]["command"]
        for group in _cost_hook_groups(codex_home)
        if "notify.sh" not in group["hooks"][0]["command"]
    ]


def _stop_commands(codex_home):
    config = tomllib.loads((codex_home / "config.toml").read_text())
    return [
        entry["command"]
        for group in config["hooks"]["Stop"]
        for entry in group["hooks"]
    ]


@_HOOKS_ARE_POSIX_ONLY
def test_harness_widget_round_trips_the_codex_cost_hook(tmp_path, monkeypatch):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    original = _cost_hook_commands(codex_home)
    assert len(original) == 1
    stop_before = _stop_commands(codex_home)

    _harness_widget("disable")

    assert _cost_hook_commands(codex_home) == []
    # The user's hook and the sync group are not the widget.
    assert _stop_commands(codex_home) == [
        command for command in stop_before if command not in original
    ]

    _harness_widget("enable")

    assert _cost_hook_commands(codex_home) == original


def test_a_disabled_harness_widget_stays_off_codex(tmp_path, monkeypatch):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    router_settings.set_harness_widget_enabled(False)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert _cost_hook_commands(codex_home) == []


def test_background_refresh_removes_a_disabled_codex_cost_hook(tmp_path, monkeypatch):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    router_settings.set_harness_widget_enabled(False)

    _background_refresh(monkeypatch)

    assert _cost_hook_commands(codex_home) == []


def test_unconfigure_after_disable_removes_the_codex_script(tmp_path, monkeypatch):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    _harness_widget("disable")

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code == 0, result.output
    assert not (codex_home / "codex-cost-hook").exists()


@_HOOKS_ARE_POSIX_ONLY
def test_harness_widget_reports_agent_json(tmp_path, monkeypatch):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    assert _cost_hook_commands(codex_home)

    result = CliRunner().invoke(cli, ["--agent", "router", "harness-widget", "disable"])

    assert result.exit_code == 0, result.output
    (data,) = json.loads(result.stdout)["data"]
    assert data["harness_widget_enabled"] is False
    assert data["updated_clients"] == ["codex"]


@pytest.mark.parametrize(
    "content,expected",
    [
        (None, False),
        ("not json", False),
        ("[]", False),
        ('{"harness_widget_enabled": "true"}', False),
        ('{"harness_widget_enabled": false}', False),
        ('{"harness_widget_enabled": true}', True),
    ],
)
def test_harness_widget_setting_only_enables_on_literal_true(content, expected):
    path = router_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    if content is not None:
        path.write_text(content)
    assert router_settings.harness_widget_enabled() is expected


@_HOOKS_ARE_POSIX_ONLY
def test_harness_widget_defaults_off_and_enables_existing_setups(tmp_path, monkeypatch):
    def install(_url, script_path, _skip):
        script_path.parent.mkdir(parents=True, exist_ok=True)
        script_path.write_text("#!/usr/bin/env python3\n")
        return True

    monkeypatch.setattr(router_module, "_install_cost_script", install)
    claude_settings = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "gpt-5.4"}]
    )
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)
    configured = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )
    assert configured.exit_code == 0, configured.output

    assert router_settings.harness_widget_enabled() is False
    assert "statusLine" not in json.loads(claude_settings.read_text())
    assert _cost_hook_commands(codex_home) == []

    _harness_widget("enable")

    assert router_settings.harness_widget_enabled() is True
    assert json.loads(claude_settings.read_text())["statusLine"]["type"] == "command"
    assert len(_cost_hook_commands(codex_home)) == 1


def test_harness_widget_write_keeps_other_settings():
    path = router_settings.settings_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"other": 1}')

    router_settings.set_harness_widget_enabled(False)

    assert json.loads(path.read_text()) == {
        "other": 1,
        "harness_widget_enabled": False,
    }


def test_background_refresh_moves_the_codex_model_while_removing_the_cost_hook(
    tmp_path, monkeypatch
):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    config_path = codex_home / "config.toml"
    config_path.write_text(
        re.sub(
            r'(?m)^model = ".*"$',
            'model = "retired"',
            config_path.read_text(),
            count=1,
        )
    )
    assert tomllib.loads(config_path.read_text())["model"] == "retired"
    router_settings.set_harness_widget_enabled(False)

    _background_refresh(monkeypatch)

    assert _cost_hook_commands(codex_home) == []
    assert tomllib.loads(config_path.read_text())["model"] == "gpt-5.4"


_WINDOWS_RAMP = "C:/Users/me/AppData/Local/Ramp/ramp-windows-amd64.exe"


def _simulate_windows(monkeypatch):
    """Take the Windows branches of the cost-script and sync-hook setup only."""

    class _WindowsOs:
        name = "nt"

        def __getattr__(self, attribute):
            return getattr(os, attribute)

    monkeypatch.setattr(router_module, "os", _WindowsOs())
    monkeypatch.setattr(claude_code, "os", _WindowsOs())
    monkeypatch.setattr(sync_module, "os", _WindowsOs())
    monkeypatch.setattr(cost_script, "windows_executable", lambda: _WINDOWS_RAMP)


def test_windows_claims_the_status_line_another_ramp_wrote(tmp_path):
    path = tmp_path / "settings.json"
    script = (tmp_path / "ramp-router-statusline").as_posix()
    elsewhere = {
        "type": "command",
        "command": f"C:/old/ramp.exe router run-cost-script {script}",
    }

    assert "statusLine" not in claude_code.without_router_statusline(
        {"statusLine": elsewhere}, path
    )
    theirs = {**elsewhere, "command": "C:/old/ramp.exe router run-cost-script C:/x"}
    assert claude_code.without_router_statusline({"statusLine": theirs}, path) == {
        "statusLine": theirs
    }


def test_windows_runs_the_codex_cost_hook_through_ramp(tmp_path, monkeypatch):
    _simulate_windows(monkeypatch)
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)

    (command,) = _cost_hook_commands(codex_home)

    def native(path: object) -> str:
        return str(path).replace("/", "\\")

    # Bare words, which cmd.exe and PowerShell both run as written.
    assert command == (
        f"{native(_WINDOWS_RAMP)} router run-cost-script "
        f"--key-file {native(codex_home / 'ramp-router-key')} "
        "--base-url https://app.router.com "
        f"{native(codex_home / 'codex-cost-hook')}"
    )
    assert (
        router_module._codex_cost_hook_origin(
            tomllib.loads((codex_home / "config.toml").read_text())
        )
        == "https://app.router.com"
    )

    _harness_widget("disable")
    assert _cost_hook_commands(codex_home) == []
    _harness_widget("enable")
    assert _cost_hook_commands(codex_home) == [command]

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure", "codex"])

    assert result.exit_code == 0, result.output
    assert not (codex_home / "codex-cost-hook").exists()
    assert [
        group["hooks"][0]["command"] for group in _cost_hook_groups(codex_home)
    ] == ["/home/me/notify.sh"]


def test_windows_skips_a_cost_script_it_cannot_write_a_command_for(
    tmp_path, monkeypatch
):
    router_settings.set_harness_widget_enabled(True)
    _simulate_windows(monkeypatch)
    monkeypatch.setattr(cost_script, "windows_executable", lambda: None)
    codex_home = tmp_path / "codex"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    )

    assert result.exit_code == 0, result.output
    assert "cannot be written into a Windows command" in result.output
    assert not (codex_home / "codex-cost-hook").exists()
    assert _cost_hook_groups(codex_home) == []


def test_a_disable_during_the_cost_hook_download_still_wins(tmp_path, monkeypatch):
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    download = router_module._install_codex_cost_hook

    def disable_mid_download(path, base_url=None):
        command = download(path, base_url)
        router_settings.set_harness_widget_enabled(False)
        return command

    monkeypatch.setattr(router_module, "_install_codex_cost_hook", disable_mid_download)

    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])

    assert result.exit_code == 0, result.output
    assert _cost_hook_commands(codex_home) == []


def test_helper_endpoint_check_moves_only_the_endpoint(tmp_path, monkeypatch):
    claude_home, codex_home = tmp_path / "claude", tmp_path / "codex"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_home))
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    _mock_models(monkeypatch, [{"id": "claude-router-a"}])
    monkeypatch.setattr(
        router_module, "_claude_code_supports_model_picker", lambda: False
    )
    # Configure's real background refresh would race these rewrites.
    monkeypatch.setattr(router_module, "spawn_detached_refresh", lambda: None)
    helper_up = {"value": True}
    monkeypatch.setattr(router_repo, "enabled", lambda: True)
    monkeypatch.setattr(router_repo, "ensure_running", lambda: helper_up["value"])
    monkeypatch.setattr(
        router_repo, "health", lambda *_: {} if helper_up["value"] else None
    )
    for client in ("claude-code", "codex"):
        configured = CliRunner().invoke(
            cli,
            ["--human", "router", "configure", client],
            input="router-secret\n",
        )
        assert configured.exit_code == 0, configured.output
    claude_settings = claude_home / "settings.json"
    codex_config = codex_home / "config.toml"
    settings = json.loads(claude_settings.read_text())
    settings["env"]["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = "12345"
    claude_settings.write_text(json.dumps(settings))
    # Another provider on the helper is not Router's setup to move.
    remote = '\n[model_providers.other]\nbase_url = "http://127.0.0.1:47317/u/x/v1"\n'
    codex_config.write_text(codex_config.read_text() + remote)

    def endpoints():
        env = json.loads(claude_settings.read_text())["env"]
        codex = tomllib.loads(codex_config.read_text())["model_providers"]
        return env, codex

    env, codex = endpoints()
    assert router_repo.is_wrapped(env["ANTHROPIC_BASE_URL"])
    assert router_repo.is_wrapped(codex["ramp-router"]["base_url"])
    headers = codex["ramp-router"]["http_headers"]

    # One slow health answer is not an outage.
    calls = []
    monkeypatch.setattr(
        router_repo,
        "health",
        lambda *_: calls.append(1) or (None if len(calls) == 1 else {}),
    )
    router_module._reconcile_helper_endpoints()
    assert router_repo.is_wrapped(endpoints()[0]["ANTHROPIC_BASE_URL"])
    monkeypatch.setattr(
        router_repo, "health", lambda *_: {} if helper_up["value"] else None
    )

    helper_up["value"] = False
    router_module._reconcile_helper_endpoints()
    env, codex = endpoints()
    assert env["ANTHROPIC_BASE_URL"] == ROUTER_BASE_URL.removesuffix("/v1")
    assert env["ANTHROPIC_AUTH_TOKEN"] == "router-secret"
    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "12345"
    assert codex["ramp-router"]["base_url"] == ROUTER_BASE_URL
    assert codex["ramp-router"]["auth"]["args"][-1].endswith("ramp-router-key")
    assert codex["ramp-router"]["http_headers"] == headers
    assert codex["other"]["base_url"] == "http://127.0.0.1:47317/u/x/v1"

    helper_up["value"] = True
    router_module._reconcile_helper_endpoints()
    env, codex = endpoints()
    assert router_repo.is_wrapped(env["ANTHROPIC_BASE_URL"])
    assert env["ANTHROPIC_AUTH_TOKEN"].startswith("ramp-local-")
    assert router_repo.is_wrapped(codex["ramp-router"]["base_url"])

    # A multiline args array, with brackets in a comment, is replaced whole.
    config = tomllib.loads(codex_config.read_text())
    args = config["model_providers"]["ramp-router"]["auth"]["args"]
    multiline = (
        'args = [\n  # see ] and "[" here\n  '
        + ",\n  ".join(json.dumps(a) for a in args)
        + ",\n]\n"
    )
    codex_config.write_text(
        re.sub(r"(?m)^args = \[.*\]\n", lambda _: multiline, codex_config.read_text())
    )
    helper_up["value"] = False
    router_module._reconcile_helper_endpoints()
    assert endpoints()[1]["ramp-router"]["auth"]["args"][-1].endswith("ramp-router-key")

    # A failed settings write puts the receipt back.
    receipt = claude_code.state_path(claude_settings)
    before = receipt.read_text(), claude_settings.read_text()
    write = router_module._write_private_file

    def failing_write(path, content):
        if path == claude_settings:
            raise OSError("disk full")
        write(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", failing_write)
    helper_up["value"] = True
    router_module._reconcile_helper_endpoints()
    assert (receipt.read_text(), claude_settings.read_text()) == before
    monkeypatch.setattr(router_module, "_write_private_file", write)

    # An endpoint the user edited by hand is left alone.
    settings = json.loads(claude_settings.read_text())
    settings["env"]["ANTHROPIC_BASE_URL"] = "https://router.example"
    claude_settings.write_text(json.dumps(settings))
    helper_up["value"] = False
    router_module._reconcile_helper_endpoints()
    assert endpoints()[0]["ANTHROPIC_BASE_URL"] == "https://router.example"

    # So is a token rotated by hand, and Codex authentication the user changed.
    written = json.loads(claude_code.state_path(claude_settings).read_text())
    settings = json.loads(claude_settings.read_text())
    settings["env"]["ANTHROPIC_BASE_URL"] = written["written"]["env"][
        "ANTHROPIC_BASE_URL"
    ]
    settings["env"]["ANTHROPIC_AUTH_TOKEN"] = "rotated-by-hand"
    claude_settings.write_text(json.dumps(settings))
    codex_text = codex_config.read_text()
    key_arg = json.dumps(str(codex_home / "ramp-router-key"))
    assert key_arg in codex_text
    codex_config.write_text(codex_text.replace(key_arg, '"/elsewhere/key"'))
    before = claude_settings.read_text(), codex_config.read_text()
    helper_up["value"] = True
    router_module._reconcile_helper_endpoints()
    assert (claude_settings.read_text(), codex_config.read_text()) == before

    # A rewrite that would change any other value is refused.
    multiline_name = 'name = """Ramp Router\nbase_url = "notes"\n"""\n'
    codex_config.write_text(
        codex_config.read_text().replace('name = "Ramp Router"\n', multiline_name, 1)
    )
    codex_config.write_text(
        codex_config.read_text().replace('"/elsewhere/key"', key_arg)
    )
    before = codex_config.read_text()
    helper_up["value"] = not router_repo.is_wrapped(
        tomllib.loads(before)["model_providers"]["ramp-router"]["base_url"]
    )
    router_module._reconcile_helper_endpoints()
    assert codex_config.read_text() == before


def _hook_commands(hooks: dict, event: str) -> list[str]:
    return [
        entry["command"]
        for group in hooks.get(event, [])
        for entry in group.get("hooks", [])
    ]


def _windows_sync_commands(client: str) -> tuple[str, str]:
    return (
        sync_module.session_sync_hook_command(client),
        sync_module.session_sync_hook_command(client, sync_module.SYNC_HOOK_STOP_EVENT),
    )


def test_windows_codex_sync_hooks_are_written_once_and_removed(tmp_path, monkeypatch):
    _simulate_windows(monkeypatch)
    monkeypatch.setattr(router_module, "spawn_detached_refresh", lambda: None)
    codex_home = _configure_codex_for_widget(tmp_path, monkeypatch)
    start, stop = _windows_sync_commands("codex")
    assert start.split()[1:] == [
        _WINDOWS_RAMP.replace("/", "\\"),
        *"router sync --hook --client codex".split(),
    ]

    def hooks():
        return tomllib.loads((codex_home / "config.toml").read_text())["hooks"]

    args = ["--human", "router", "configure", "codex", "--api-key", "router-secret"]
    for run in (args, ["--human", "router", "refresh"]):
        assert _hook_commands(hooks(), "SessionStart") == [start]
        assert _hook_commands(hooks(), "Stop").count(stop) == 1
        result = CliRunner().invoke(cli, run)
        assert result.exit_code == 0, result.output
    assert _hook_commands(hooks(), "SessionStart") == [start]
    assert _hook_commands(hooks(), "Stop").count(stop) == 1

    # A ramp that moved replaces the commands rather than adding to them.
    moved = "C:/Users/me/AppData/Local/Ramp2/ramp-windows-amd64.exe"
    monkeypatch.setattr(cost_script, "windows_executable", lambda: moved)
    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert result.exit_code == 0, result.output
    start, stop = _windows_sync_commands("codex")
    assert "Ramp2" in start
    assert _hook_commands(hooks(), "SessionStart") == [start]
    assert [c for c in _hook_commands(hooks(), "Stop") if "router sync" in c] == [stop]

    result = CliRunner().invoke(cli, ["--human", "router", "unconfigure", "codex"])
    assert result.exit_code == 0, result.output
    remaining = tomllib.loads((codex_home / "config.toml").read_text())["hooks"]
    assert "SessionStart" not in remaining
    assert _hook_commands(remaining, "Stop") == ["/home/me/notify.sh"]


def test_windows_claude_code_sync_hooks_are_written_once_and_removed(
    tmp_path, monkeypatch
):
    _simulate_windows(monkeypatch)
    monkeypatch.setattr(router_module, "spawn_detached_refresh", lambda: None)
    settings_path = _configure_claude_for_subagents(
        monkeypatch, tmp_path, [{"id": "gpt-5.4"}]
    )
    start, stop = _windows_sync_commands("claude-code")
    assert start.split()[1:] == [
        _WINDOWS_RAMP,
        *"router sync --hook --client claude-code".split(),
    ]

    def hooks():
        return json.loads(settings_path.read_text()).get("hooks", {})

    for run in (
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
        ["--human", "router", "refresh"],
    ):
        assert _hook_commands(hooks(), "SessionStart") == [start]
        assert _hook_commands(hooks(), "Stop") == [stop]
        result = CliRunner().invoke(cli, run)
        assert result.exit_code == 0, result.output
    assert _hook_commands(hooks(), "SessionStart") == [start]
    assert _hook_commands(hooks(), "Stop") == [stop]

    result = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert result.exit_code == 0, result.output
    assert _hook_commands(hooks(), "SessionStart") == []
    assert _hook_commands(hooks(), "Stop") == []
