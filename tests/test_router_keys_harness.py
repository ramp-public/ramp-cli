"""`router keys strategies --harness` reads a harness's key."""

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from click.testing import CliRunner

from ramp_cli.client.router_user import RouterUserClient
from ramp_cli.commands import router
from ramp_cli.main import cli
from ramp_cli.router_ui import harness

SECRET = "sk-harness-secret"
BASE_URL = "https://api.example/v1"


def profile(name, *, current=False, default=False, **flags):
    return {
        "id": f"id-{name.lower()}",
        "name": name,
        "is_default": default,
        "is_current": current,
        **flags,
    }


@pytest.fixture
def harness_env(monkeypatch):
    """A connected Claude Code harness and a key-authed Router, with no network."""
    state = {
        "profiles": [
            profile("Default", default=True),
            profile(
                "Cheap",
                current=True,
                cost_efficient_routing_enabled=True,
                switchyard_routing_enabled=True,
            ),
        ],
        "connections": [],
    }

    @contextmanager
    def connection(client):
        state["connections"].append(client)
        if client != "claude-code":
            raise router.click.UsageError("Connect this harness to Router first.")
        yield harness.Connection(client, Path("settings.json"), SECRET, BASE_URL)

    def key_profiles(api_key, *, base_url=None):
        assert (api_key, base_url) == (SECRET, BASE_URL)
        return state["profiles"]

    def no_login(*_args, **_kwargs):
        raise AssertionError("--harness must not use the Router web login")

    monkeypatch.setattr(harness, "connection", connection)
    monkeypatch.setattr(router, "_key_routing_profiles", key_profiles)
    monkeypatch.setattr(RouterUserClient, "get", no_login)
    monkeypatch.setattr(RouterUserClient, "post", no_login)
    return state


def run(*args):
    return CliRunner().invoke(cli, ["--agent", "router", "keys", *args])


def run_human(*args):
    return CliRunner().invoke(cli, ["--human", "router", "keys", *args])


def payload(result):
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["data"][0]


def test_requires_exactly_one_of_key_id_or_harness(harness_env):
    neither = run("strategies")
    both = run("strategies", "key-1", "--harness", "claude-code")
    for result in (neither, both):
        assert result.exit_code == 2
        assert "exactly one of KEY_ID or --harness" in result.output
    assert harness_env["connections"] == []


def test_harness_choices_match_known_agents(harness_env):
    result = run("strategies", "--harness", "not-a-harness")
    assert result.exit_code == 2
    assert "claude-code" in result.output and "desktop" in result.output


def test_strategies_harness_reads_the_harness_key(harness_env):
    data = payload(run("strategies", "--harness", "claude-code"))
    assert data["harness"] == "claude-code"
    assert data["source"] == "routing_profile"
    assert data["routing_profile"] == {
        "id": "id-cheap",
        "name": "Cheap",
        "is_default": False,
    }
    assert data["allow_flex_tier_default"] is True
    assert data["switchyard_routing_enabled"] is True
    assert [(p["name"], p["is_current"]) for p in data["routing_profiles"]] == [
        ("Default", False),
        ("Cheap", True),
    ]
    assert SECRET not in json.dumps(data)


def test_strategies_harness_falls_back_to_account_defaults(harness_env, monkeypatch):
    harness_env["profiles"] = [profile("Default", default=True)]
    monkeypatch.setattr(
        router,
        "_strategy_settings_request",
        lambda key, *, base_url=None: {
            "allow_flex_tier_default": True,
            "switchyard_routing_enabled": False,
        },
    )
    data = payload(run("strategies", "--harness", "claude-code"))
    assert data["source"] == "account_defaults"
    assert data["routing_profile"] is None
    assert data["allow_flex_tier_default"] is True


def test_unconnected_harness_is_a_clear_error(harness_env):
    result = run("strategies", "--harness", "codex")
    assert result.exit_code == 2
    assert "Codex isn't connected to Router" in result.output
    assert "ramp router configure" in result.output


def test_unconnected_harness_with_real_connection_lookup(monkeypatch):
    monkeypatch.setattr(router, "configured_router_clients", lambda: ())
    result = run("strategies", "--harness", "claude-code")
    assert result.exit_code == 2
    assert "Claude Code isn't connected to Router" in result.output


def test_harness_choices_cover_every_client_that_holds_a_key():
    option = next(
        param
        for param in cli.commands["router"]
        .commands["keys"]
        .commands["strategies"]
        .params
        if param.name == "harness_client"
    )
    assert set(option.type.choices) == {
        router._command_name(name) for name in router.AGENT_NAMES
    }


# The KEY_ID path keeps its requests, output, and validation.


@pytest.fixture
def key_id_env(monkeypatch):
    key = {"id": "one", "name": "Coding", "enabled": True}
    profiles = [
        {
            "id": "default",
            "name": "Account default",
            "is_default": True,
            "assigned_api_key_ids": ["one"],
        },
        {"id": "cheap", "name": "Cheap", "assigned_api_key_ids": []},
    ]
    writes = []

    def get(self, path, **kwargs):
        if path == "/client/api-keys":
            return {"data": [key], "has_more": False}
        if path == "/client/routing-profiles":
            return {"data": profiles}
        if path == "/admin/me/experiment-settings":
            return {}
        raise AssertionError(path)

    def post(self, path, *, json, **kwargs):
        writes.append((path, json))
        return {"ok": True}

    def no_harness(*_args, **_kwargs):
        raise AssertionError("KEY_ID must not read harness connections")

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(RouterUserClient, "post", post)
    monkeypatch.setattr(harness, "connection", no_harness)
    return writes


def test_key_id_strategies_output_is_unchanged(key_id_env):
    data = payload(run("strategies", "one"))
    assert data == {
        "source": "routing_profile",
        "routing_profile": {
            "id": "default",
            "name": "Account default",
            "is_default": True,
        },
        "allow_flex_tier_default": False,
        "switchyard_routing_enabled": False,
        "auto_routing_enabled": False,
        "shadow_models_enabled": None,
    }


def test_set_strategy_is_removed(key_id_env):
    result = run("set-strategy", "one", "--to", "Cheap")
    assert result.exit_code == 2
    assert "No such command" in result.output
    assert key_id_env == []


def test_key_id_show_still_reports_key_and_strategies(key_id_env, monkeypatch):
    original = RouterUserClient.get

    def get(self, path, **kwargs):
        if path == "/client/usage/dashboard":
            return {"summary": {}}
        return original(self, path, **kwargs)

    monkeypatch.setattr(RouterUserClient, "get", get)
    data = payload(run("show", "one"))
    assert data["key"]["id"] == "one"
    assert data["strategies"]["routing_profile"]["id"] == "default"
    assert "harness" not in data
