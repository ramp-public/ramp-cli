import json

import httpx
import pytest
from click.testing import CliRunner

from ramp_cli.client.router_user import RouterUserClient
from ramp_cli.commands import router_context_caps, router_repo
from ramp_cli.errors import ApiError
from ramp_cli.main import cli

PATH = "/admin/me/experiment-settings/context-window-caps"


@pytest.fixture
def router(monkeypatch):
    state = {"available": True, "enabled": False, "puts": [], "refreshes": []}

    def get(self, path, **kwargs):
        assert path == PATH
        return {"available": state["available"], "enabled": state["enabled"]}

    def put(self, path, *, json, **kwargs):
        assert path == PATH
        state["puts"].append(json)
        if not state["available"]:
            raise ApiError(
                403, '{"error": {"code": "context_window_caps_opt_in_unavailable"}}'
            )
        state["enabled"] = json["enabled"]
        return {"available": True, "enabled": state["enabled"]}

    def refresh(ctx, fmt, *, failures_out=None):
        state["refreshes"].append(fmt)
        return [{"client": "claude-code"}, {"client": "codex"}]

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(RouterUserClient, "put", put)
    monkeypatch.setattr(router_repo, "_refresh", refresh)
    return state


def _data(output: str) -> dict:
    return json.loads(output)["data"][0]


def test_status_json_reports_capability_and_state(router):
    router["enabled"] = True
    result = CliRunner().invoke(cli, ["router", "context-caps", "status", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {
        "contract_version": 1,
        "capabilities": [router_context_caps.CAPABILITY],
        "available": True,
        "enabled": True,
    }
    assert router_context_caps.CAPABILITY == "router-context-caps-v1"


def test_status_unavailable_is_not_an_error(router):
    router["available"] = False
    result = CliRunner().invoke(cli, ["router", "context-caps", "status", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["available"] is False
    human = CliRunner().invoke(cli, ["--human", "router", "context-caps", "status"])
    assert "aren't available" in human.output


@pytest.mark.parametrize("action,enabled", [("on", True), ("off", False)])
def test_toggle_saves_then_refreshes_agents(router, action, enabled):
    router["enabled"] = not enabled
    result = CliRunner().invoke(cli, ["--agent", "router", "context-caps", action])
    assert result.exit_code == 0, result.output
    assert router["puts"] == [{"enabled": enabled}]
    assert router["refreshes"] == ["json"]
    data = _data(result.output)
    assert data["enabled"] is enabled
    assert data["refreshed_clients"] == ["claude-code", "codex"]
    assert data["deferred_clients"] == []
    assert data["refresh_failures"] == []


def test_toggle_keeps_deferred_and_failed_refreshes_out_of_refreshed(
    router, monkeypatch
):
    pending = {"client": "cursor", "pending": True}
    skipped = {"client": "cowork", "skipped_while_running": True}

    def refresh(ctx, fmt, *, failures_out=None):
        failures_out.append({"client": "opencode", "error": "boom"})
        return [{"client": "claude-code"}, pending, skipped, {"client": "opencode"}]

    monkeypatch.setattr(router_repo, "_refresh", refresh)
    result = CliRunner().invoke(cli, ["--agent", "router", "context-caps", "on"])
    assert result.exit_code == 0, result.output
    data = _data(result.output)
    assert data["refreshed_clients"] == ["claude-code"]
    assert data["deferred_clients"] == [pending, skipped]
    assert data["refresh_failures"] == [{"client": "opencode", "error": "boom"}]


def test_toggle_human_lets_refresh_print(router):
    result = CliRunner().invoke(cli, ["--human", "router", "context-caps", "on"])
    assert result.exit_code == 0, result.output
    assert "Context-window caps are on for you." in result.output
    assert router["refreshes"] == ["table"]


def test_toggle_unavailable_exits_nonzero_without_refresh(router):
    router["available"] = False
    result = CliRunner().invoke(cli, ["--human", "router", "context-caps", "on"])
    assert result.exit_code != 0
    assert "aren't available for this Router account" in str(result.exception)
    assert router["refreshes"] == []


def test_toggle_reports_refresh_failures(router, monkeypatch):
    def refresh(ctx, fmt, *, failures_out=None):
        failures_out.append({"client": "codex", "error": "boom"})
        return []

    monkeypatch.setattr(router_repo, "_refresh", refresh)
    result = CliRunner().invoke(cli, ["--human", "router", "context-caps", "off"])
    assert result.exit_code != 0
    assert "Saved the setting" in result.output
    assert "codex: boom" in result.output


def test_other_api_errors_propagate(router, monkeypatch):
    def put(self, path, *, json, **kwargs):
        raise ApiError(500, "{}")

    monkeypatch.setattr(RouterUserClient, "put", put)
    result = CliRunner().invoke(cli, ["--human", "router", "context-caps", "on"])
    assert isinstance(result.exception, ApiError)


def test_put_sends_enabled_body(monkeypatch):
    sent = []

    def handler(request):
        sent.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={"available": True, "enabled": True})

    real = httpx.Client
    monkeypatch.setattr(
        httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw)
    )
    monkeypatch.setattr(RouterUserClient, "access_token", lambda self, **kw: "token")
    client = RouterUserClient("https://app.router.com", no_input=True)
    try:
        assert client.put(PATH, json={"enabled": True}) == {
            "available": True,
            "enabled": True,
        }
    finally:
        client.close()
    assert sent[0][0] == "PUT"
    assert sent[0][1].endswith(PATH)
    assert sent[0][2] == {"enabled": True}
