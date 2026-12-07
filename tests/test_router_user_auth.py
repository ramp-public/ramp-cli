"""Router-native credential lifecycle, isolated from Core and inference keys."""

import base64
import gzip
import hashlib
import io
import json
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from threading import Event, Thread, Timer
from types import SimpleNamespace
from unittest.mock import Mock

import click
import httpx
import pytest
from click.testing import CliRunner
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ramp_cli.auth import oauth
from ramp_cli.auth import refresh as refresh_helper
from ramp_cli.auth.refresh import _refresh_lock, _refresh_lock_path
from ramp_cli.client import router_user as auth_client
from ramp_cli.client.router_user import (
    RouterUserClient,
    _atomic_write,
    _target_path,
    selected_origin,
    validate_origin,
)
from ramp_cli.commands import router_user
from ramp_cli.commands.router import _pick_clients
from ramp_cli.commands.router_user import _menu_footer
from ramp_cli.config import settings
from ramp_cli.errors import EXIT_AUTH_REQUIRED, ApiError, RampCLIError
from ramp_cli.main import cli
from ramp_cli.output.style import show_detail_card
from tests.platform_support import assert_mode


def credentials(**changes):
    return {
        "origin": "http://localhost:3080",
        "access_token": "access-old",
        "refresh_token": "refresh-old",
        "token_type": "Bearer",
        "expires_in": 900,
        "refresh_token_expires_in": 3600,
        "issued_at": int(time.time()) - 1000,
        "user": {"id": "owner", "email": "owner@example.com"},
        **changes,
    }


def token_response(**changes):
    return httpx.Response(
        200,
        json={
            **credentials(access_token="access-new", refresh_token="refresh-new"),
            **changes,
        },
    )


def jwt_token(user="owner", business=None, nonce="initial"):
    payload = (
        base64.urlsafe_b64encode(
            json.dumps(
                {
                    "sub": user,
                    "rampBusinessUuid": business,
                    "nonce": nonce,
                }
            ).encode()
        )
        .rstrip(b"=")
        .decode()
    )
    return f"e30.{payload}.signature"


@pytest.mark.parametrize("no_input", [True, False])
def test_explicit_login_finishes_paste_fallback_before_picker(monkeypatch, no_input):
    callback = SimpleNamespace(
        redirect_uri="http://localhost:43123/callback",
        state="state",
        code_challenge="challenge",
        _verifier="verifier",
        wait_for_code=lambda *args, **kwargs: "code",
        shutdown=lambda: None,
    )
    monkeypatch.setattr(oauth, "start_pkce_callback", lambda **kw: callback)
    monkeypatch.setattr(oauth, "_open_browser", lambda _: True)
    monkeypatch.setattr(auth_client, "_stdin_is_terminal", lambda: True)
    reader = Mock()
    monkeypatch.setattr(auth_client, "_read_pasted_callback", reader)
    monkeypatch.setattr(RouterUserClient, "ensure_edge_access", lambda *_a, **_k: None)
    monkeypatch.setattr(httpx.Client, "post", lambda *_a, **_k: token_response())
    client = RouterUserClient("http://localhost:3080", no_input=no_input)
    try:
        client.login()
        assert reader.call_count == 1
        assert reader.call_args.args == (callback,)
        assert 0 < reader.call_args.kwargs["timeout"] <= 900
        if no_input:
            # Setup's next step owns stdin exclusively, including arrow-key
            # sequences and cursor-position replies after browser login.
            with create_pipe_input() as pipe:
                with create_app_session(input=pipe, output=DummyOutput()):
                    pipe.send_text("\x1b[B \x1b[B\x1b[A\x1b[B\r")
                    assert _pick_clients(
                        "Choose harnesses", ("claude-code", "codex")
                    ) == ("codex",)
    finally:
        client.close()


def test_login_waits_never_exceed_its_timeout_when_the_clock_has_not_ticked(
    monkeypatch,
):
    # At this clock value (now + 900) - now is 900.0000000000005: a coarse clock
    # (Windows) that hasn't ticked since the deadline was set gives exactly that.
    frozen = 4009.95194508998
    assert (frozen + 900) - frozen > 900
    waits = []
    callback = SimpleNamespace(
        redirect_uri="http://localhost:43123/callback",
        state="state",
        code_challenge="challenge",
        _verifier="verifier",
        wait_for_code=lambda wait, **kwargs: waits.append(wait) or "code",
        shutdown=lambda: None,
    )
    monkeypatch.setattr(oauth, "start_pkce_callback", lambda **kw: callback)
    monkeypatch.setattr(oauth, "_open_browser", lambda _: True)
    monkeypatch.setattr(auth_client, "_stdin_is_terminal", lambda: True)
    reader = Mock()
    monkeypatch.setattr(auth_client, "_read_pasted_callback", reader)
    monkeypatch.setattr(RouterUserClient, "ensure_edge_access", lambda *_a, **_k: None)
    monkeypatch.setattr(httpx.Client, "post", lambda *_a, **_k: token_response())
    monkeypatch.setattr(
        auth_client, "time", SimpleNamespace(monotonic=lambda: frozen, time=time.time)
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    try:
        client.login()
    finally:
        client.close()
    assert reader.call_args.kwargs["timeout"] == 900
    assert waits == [900]


def test_callback_can_be_pasted_without_browser_reaching_loopback(capsys):
    callback = oauth.start_pkce_callback()
    url = f"{callback.redirect_uri}?state={callback.state}&code=private-code"
    try:
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=DummyOutput()):
                pipe.send_text(url + "\r")
                auth_client._read_pasted_callback(callback, timeout=2)
        assert (
            callback.wait_for_code(0, timeout_message="not completed") == "private-code"
        )
        output = capsys.readouterr()
        assert "private-code" not in output.out + output.err
    finally:
        callback.shutdown()


@pytest.mark.parametrize("finish", ["browser", "cancel", "timeout"])
def test_paste_reader_is_stopped_before_arrow_picker(finish):
    callback = oauth.start_pkce_callback()
    cancel = Event()
    timer = None
    try:
        with create_pipe_input() as pipe:
            with create_app_session(input=pipe, output=DummyOutput()):
                if finish == "browser":
                    timer = Timer(
                        0.1,
                        lambda: callback.submit_url(
                            f"{callback.redirect_uri}?state={callback.state}&code=browser-code"
                        ),
                    )
                elif finish == "cancel":
                    timer = Timer(0.1, cancel.set)
                if timer:
                    timer.start()
                if finish == "browser":
                    auth_client._read_pasted_callback(callback, timeout=2)
                else:
                    with pytest.raises(
                        click.ClickException,
                        match="cancelled" if finish == "cancel" else "timed out",
                    ):
                        auth_client._read_pasted_callback(
                            callback, timeout=0.3, cancel=cancel
                        )
                pipe.send_text("\x1b[B \x1b[B\x1b[A\x1b[B\r")
                assert _pick_clients("Choose harnesses", ("claude-code", "codex")) == (
                    "codex",
                )
    finally:
        if timer:
            timer.join()
        callback.shutdown()


@pytest.mark.parametrize("configured_origin", [None, "matching", "other"])
def test_access_token_is_origin_bound_across_native_lifecycle(
    monkeypatch, capsys, configured_origin
):
    origin = "https://example-router.internal.dev-deploys.eks.dev.ramp.engineering"
    edge_token = "private-access-token"
    if configured_origin:
        monkeypatch.setenv(
            "RAMP_ROUTER_ACCESS_ORIGIN",
            origin + "/"
            if configured_origin == "matching"
            else "https://other.example",
        )
        monkeypatch.setenv("RAMP_ROUTER_ACCESS_TOKEN", edge_token)
    callback = SimpleNamespace(
        redirect_uri="http://localhost:43123/callback",
        state="state",
        code_challenge="challenge",
        _verifier="verifier",
        wait_for_code=lambda *args, **kwargs: "code",
        shutdown=lambda: None,
    )
    monkeypatch.setattr(oauth, "start_pkce_callback", lambda **kw: callback)
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/api/auth/cli/token":
            return token_response()
        if request.url.path == "/api/auth/cli/session":
            return token_response()
        return httpx.Response(200, json={"data": []})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient(origin, no_input=True)
    client._save(credentials(origin=origin))
    client.login(no_browser=True)
    assert client.access_token(force=True) == "access-new"
    client.get("/client/api-keys")
    assert edge_token not in client.path.read_text()
    client.logout()
    # Without a matching Access token, login first probes for Cloudflare Access.
    probe = [] if configured_origin == "matching" else ["/api/auth/cli/session"]
    assert [request.url.path for request in requests] == probe + [
        "/api/auth/cli/token",
        "/api/auth/cli/logout",
        "/api/auth/cli/token",
        "/api/auth/cli/session",
        "/client/api-keys",
        "/api/auth/cli/logout",
    ]
    expected = edge_token if configured_origin == "matching" else None
    assert all(
        request.headers.get("cf-access-token") == expected for request in requests
    )
    calls = requests[len(probe) :]
    assert calls[1].headers["authorization"] == "Bearer refresh-old"
    assert calls[4].headers["authorization"] == "Bearer access-new"
    output = capsys.readouterr()
    assert edge_token not in output.out + output.err


@pytest.mark.parametrize(
    "origin,token",
    [
        ("", "secret"),
        ("https://internal.router.com", ""),
        ("https://internal.router.com", "secret\ninjected"),
        ("https://internal.router.com", "secret\u00e9"),
    ],
)
def test_invalid_access_configuration_fails_before_browser_without_disclosing_token(
    monkeypatch, origin, token
):
    monkeypatch.setenv("RAMP_ROUTER_ACCESS_ORIGIN", origin)
    monkeypatch.setenv("RAMP_ROUTER_ACCESS_TOKEN", token)
    monkeypatch.setattr(
        oauth, "start_pkce_callback", lambda **kw: pytest.fail("Opened callback")
    )
    with pytest.raises(RampCLIError, match="RAMP_ROUTER_ACCESS") as error:
        RouterUserClient("https://internal.router.com").login(no_browser=True)
    if token:
        assert token not in str(error.value)


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "https://user:pass@example.com",
        "https://example.com/path",
        "https://example.com?token=secret",
    ],
)
def test_reject_unsafe_origins(origin):
    with pytest.raises(Exception, match="Router URL"):
        validate_origin(origin)


def test_private_atomic_persistence_and_separate_profiles():
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    assert client._load()["refresh_token"] == "refresh-old"
    stored = json.loads(client.path.read_text())
    assert stored["refresh_token"] == "refresh-old"
    assert stored["access_token"] == "access-old"
    if os.name != "nt":
        assert client.path.stat().st_mode & 0o077 == 0
    assert RouterUserClient("http://localhost:3080", profile="other")._load() == {}
    assert RouterUserClient("http://localhost:3081")._load() == {}
    assert "refresh_token" not in client.status()


def test_router_target_selection_is_explicit_and_remembered(monkeypatch):
    _atomic_write(_target_path("human"), {"origin": "http://localhost:3080"})
    assert selected_origin(profile="human") == "http://localhost:3080"
    assert selected_origin(profile="agent") == "https://app.router.com"
    monkeypatch.setenv("RAMP_ROUTER_UI_URL", "http://localhost:3081")
    assert selected_origin(profile="human") == "http://localhost:3081"
    assert (
        selected_origin("http://localhost:3082", profile="human")
        == "http://localhost:3082"
    )


def test_refresh_persists_replacement(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    seen = []

    def post(_http, url, **kwargs):
        seen.append((url, kwargs["json"]))
        return token_response()

    monkeypatch.setattr(httpx.Client, "post", post)
    assert client.access_token() == "access-new"
    assert client._load()["refresh_token"] == "refresh-new"
    assert seen[0][1]["refresh_token"] == "refresh-old"
    assert client.access_token() == "access-new"
    assert len(seen) == 1


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503, json={"error": "unavailable"}),
        httpx.Response(409, json={"error": "temporarily_unavailable"}),
    ],
)
def test_transient_errors_preserve_login(monkeypatch, response):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    monkeypatch.setattr(httpx.Client, "post", lambda *_args, **_kwargs: response)
    with pytest.raises(ApiError):
        client.access_token()
    assert client._load()["refresh_token"] == "refresh-old"


def test_incomplete_rotation_fails_closed(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    monkeypatch.setattr(
        httpx.Client, "post", lambda *_args, **_kwargs: token_response(refresh_token="")
    )
    with pytest.raises(RampCLIError, match="incomplete"):
        client.access_token()
    assert client._load() == {}


def test_reauth_is_explicit_for_noninteractive_clients(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials())
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_args, **_kwargs: httpx.Response(
            401, json={"code": "RAMP_REAUTH_REQUIRED"}
        ),
    )
    with pytest.raises(RampCLIError, match="browser reauthorization"):
        client.access_token()
    assert client._load()["refresh_token"] == "refresh-old"


def test_revocation_clears_native_login_only(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_args, **_kwargs: httpx.Response(
            401, json={"code": "RAMP_ACCESS_REVOKED"}
        ),
    )
    with pytest.raises(RampCLIError, match="revoked"):
        client.access_token()
    assert client._load() == {}


def test_recover_then_resume_without_locking_browser_flow(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_args, **_kwargs: httpx.Response(
            401, json={"code": "RAMP_REAUTH_REQUIRED"}
        ),
    )

    def login():
        client._save(credentials(access_token="recovered", issued_at=int(time.time())))

    monkeypatch.setattr(client, "login", login)
    assert client.access_token() == "recovered"


def test_agent_status_uses_standard_envelope(monkeypatch):
    monkeypatch.setenv("RAMP_ROUTER_UI_URL", "http://localhost:3080")
    result = CliRunner().invoke(cli, ["--agent", "router", "status"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert data["schema_version"] == "1.0"
    assert data["data"][0]["authenticated"] is False


def test_agent_mode_does_not_start_browser_login():
    result = CliRunner().invoke(cli, ["--agent", "router", "login"])
    assert result.exit_code == 2


def test_human_keys_list_is_compact_and_counted(monkeypatch):
    payload = {
        "data": [
            {
                "id": "key-one",
                "name": "Coding",
                "enabled": True,
                "current_spend_usd": "12.34",
            },
            {
                "id": "key-two",
                "name": None,
                "enabled": False,
                "core_business_uuid": "verbose-metadata",
            },
        ],
        "has_more": False,
        "next_offset": None,
    }
    monkeypatch.setattr(RouterUserClient, "get", lambda *_args, **_kwargs: payload)
    result = CliRunner().invoke(cli, ["--human", "router", "keys", "list"])
    assert result.exit_code == 0, result.output
    assert "2 API keys" in result.output
    assert (
        "NAME" in result.output and "ENABLED" in result.output and "ID" in result.output
    )
    assert "Coding" in result.output and "(unnamed)" in result.output
    assert "key-one" in result.output and "key-two" in result.output
    assert "Yes" in result.output and "No" in result.output
    assert "current_spend_usd" not in result.output
    assert "verbose-metadata" not in result.output


def test_keys_json_keeps_full_response(monkeypatch):
    payload = {
        "data": [{"id": "key-one", "enabled": True, "billing_mode": "unmetered"}],
        "has_more": False,
    }
    monkeypatch.setattr(RouterUserClient, "get", lambda *_args, **_kwargs: payload)
    result = CliRunner().invoke(cli, ["--output", "json", "router", "keys", "list"])
    assert result.exit_code == 0
    assert json.loads(result.output) == payload


def test_partial_key_page_does_not_claim_a_total(monkeypatch):
    payload = {
        "data": [{"id": "key-one", "name": "Coding", "enabled": True}],
        "has_more": True,
        "next_offset": 3,
    }
    monkeypatch.setattr(RouterUserClient, "get", lambda *_args, **_kwargs: payload)
    result = CliRunner().invoke(
        cli, ["--human", "router", "keys", "list", "--offset", "2"]
    )
    assert result.exit_code == 0
    assert "Showing 1 API key (offset 2)" in result.output
    assert "--offset 3" in result.output


def test_empty_keys_list_has_no_empty_table(monkeypatch):
    monkeypatch.setattr(
        RouterUserClient,
        "get",
        lambda *_args, **_kwargs: {"data": [], "has_more": False},
    )
    result = CliRunner().invoke(cli, ["--human", "router", "keys", "list"])
    assert result.exit_code == 0
    assert result.output.strip() == "0 API keys"


def test_router_footer_aligns_credits_and_account(monkeypatch):

    monkeypatch.setattr(
        "ramp_cli.commands.router_user.shutil.get_terminal_size",
        lambda *_args, **_kwargs: os.terminal_size((100, 24)),
    )
    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {
            "authenticated": True,
            "access_token_expired": False,
            "user": {"email": "ada@example.com"},
        },
    )
    calls = []
    checked = []

    def access_token(self, **kwargs):
        checked.append(kwargs)
        return "checked-token"

    monkeypatch.setattr(RouterUserClient, "access_token", access_token)

    def get(self, path, **kwargs):
        calls.append((path, kwargs))
        return {
            "snapshot": {"remaining_credit_usd": "12.34"},
            "billed_to_business": False,
        }

    monkeypatch.setattr(RouterUserClient, "get", get)
    ctx = click.Context(
        click.Command("router"), obj={"profile": None, "no_input": False}
    )
    line = _menu_footer(ctx)
    assert len(line.rstrip("\n")) == 100
    assert line.startswith("Credits: $12.34")
    assert line.endswith("Account: ada@example.com\n")
    assert calls == [("/client/billing", {"timeout": 2, "refresh": False})]
    assert checked == [{"check_session": True, "recover": False, "timeout": 2}]


def test_footer_never_renews_expired_tokens_or_opens_browser(monkeypatch):
    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {
            "authenticated": True,
            "access_token_expired": True,
            "user": {"email": "ada@example.com"},
        },
    )
    monkeypatch.setattr(
        RouterUserClient,
        "access_token",
        lambda *_args, **_kwargs: pytest.fail("Help must not renew tokens"),
    )
    monkeypatch.setattr(
        RouterUserClient,
        "get",
        lambda *_args, **_kwargs: pytest.fail("Help must not renew tokens"),
    )
    result = CliRunner().invoke(cli, ["router", "--help"])
    assert result.exit_code == 0
    assert "Account: Not Logged In" in result.output
    assert "Credits:" not in result.output
    assert "ada@example.com" not in result.output


@pytest.mark.parametrize(
    "code,status",
    [
        ("RAMP_REAUTH_REQUIRED", 401),
        ("RAMP_ACCESS_REVOKED", 401),
        ("RAMP_SESSION_UNLINKED", 401),
        ("invalid_grant", 400),
    ],
)
def test_footer_hides_cached_account_when_session_check_rejects_login(
    monkeypatch, code, status
):
    monkeypatch.setenv("RAMP_ROUTER_UI_URL", "http://localhost:3080")
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials(issued_at=int(time.time())))
    requests = []

    def handle(request):
        requests.append(request.url.path)
        assert request.url.path == "/api/auth/cli/session"
        return httpx.Response(status, json={"code": code})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(
        oauth, "_open_browser", lambda *_a: pytest.fail("Help must not open a browser")
    )
    monkeypatch.setattr("ramp_cli.tools.commands.maybe_sync", lambda env: None)
    result = CliRunner().invoke(cli, ["router", "--help"])
    assert result.exit_code == 0, result.output
    assert "Account: Not Logged In" in result.output
    assert "Credits:" not in result.output
    assert "owner@example.com" not in result.output
    assert requests == ["/api/auth/cli/session"]
    if code == "RAMP_REAUTH_REQUIRED":
        assert client._load()["refresh_token"] == "refresh-old"


def test_footer_retains_verified_account_when_only_billing_is_unavailable(monkeypatch):
    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {
            "authenticated": True,
            "access_token_expired": False,
            "user": {"email": "ada@example.com"},
        },
    )
    monkeypatch.setattr(RouterUserClient, "access_token", lambda *_a, **_kw: "checked")

    def unavailable(*_args, **_kwargs):
        raise ApiError(503, "Billing temporarily unavailable")

    monkeypatch.setattr(RouterUserClient, "get", unavailable)
    ctx = click.Context(click.Command("router"), obj={"no_input": False})
    line = _menu_footer(ctx)
    assert "Account: ada@example.com" in line
    assert "Credits: Unavailable" in line


def test_footer_business_wallet_and_unlimited_come_from_server(monkeypatch):

    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {
            "authenticated": True,
            "access_token_expired": False,
            "user": {"email": "ada@example.com"},
        },
    )
    monkeypatch.setattr(RouterUserClient, "access_token", lambda *_a, **_kw: "checked")
    billing = {
        "billed_to_business": True,
        "business_wallet": {"remaining_credit_usd": "125"},
        "snapshot": {"remaining_credit_usd": "5"},
    }
    monkeypatch.setattr(RouterUserClient, "get", lambda *_args, **_kwargs: billing)
    ctx = click.Context(
        click.Command("router"), obj={"profile": None, "no_input": False}
    )
    assert "Credits: $125.00" in _menu_footer(ctx)
    billing["ramp_employee_session_unlimited"] = True
    assert "Credits: Unlimited" in _menu_footer(ctx)


def test_keys_default_lists_all_pages_without_prompt_in_agent_mode(monkeypatch):
    calls = []

    def get(self, path, **kwargs):
        calls.append(kwargs["params"])
        if kwargs["params"]["offset"] == 0:
            return {
                "data": [{"id": "one", "name": "One", "enabled": True}],
                "has_more": True,
                "next_offset": 100,
            }
        return {
            "data": [{"id": "two", "name": "Two", "enabled": False}],
            "has_more": False,
        }

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(
        "ramp_cli.commands.router_user.questionary.select",
        lambda *_args, **_kwargs: pytest.fail("Agent mode must not prompt"),
    )
    result = CliRunner().invoke(cli, ["--agent", "router", "keys"])
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.output)["data"][0]["data"]) == 2
    assert calls == [{"limit": 100, "offset": 0}, {"limit": 100, "offset": 100}]


def test_key_picker_inspects_selected_key_and_handles_missing_analytics(monkeypatch):
    key = {
        "id": "selected",
        "name": "Coding",
        "enabled": True,
        "current_spend_usd": "12.5",
    }
    seen = []

    def get(self, path, **kwargs):
        if path == "/client/api-keys":
            return {"data": [key], "has_more": False}
        if path == "/client/routing-profiles":
            return {"data": []}
        if path == "/admin/me/experiment-settings":
            return {"switchyard_routing_enabled": True}
        seen.append(kwargs["params"])
        raise ApiError(503, '{"error":{"code":"analytics_unavailable"}}')

    class Picker:
        def ask(self):
            return "selected"

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(
        "ramp_cli.commands.router_user._interactive_keys", lambda _ctx: True
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router_user.questionary.select",
        lambda *_args, **_kwargs: Picker(),
    )
    result = CliRunner().invoke(cli, ["--human", "router", "keys"])
    assert result.exit_code == 0, result.output
    assert "Coding" in result.output and "$12.50" in result.output
    assert "analytics not configured" in result.output
    assert "Requests" not in result.output
    assert json.loads(seen[0]["filters"]) == {"key": ["selected"]}


def test_show_key_reports_real_usage_summary(monkeypatch):
    def get(self, path, **kwargs):
        if path == "/client/api-keys":
            return {
                "data": [{"id": "one", "name": "Coding", "enabled": True}],
                "has_more": False,
            }
        if path == "/client/routing-profiles":
            return {"data": []}
        if path == "/admin/me/experiment-settings":
            return {}
        return {
            "summary": {
                "request_count": 123,
                "total_tokens": 4567,
                "spend_usd": "1.23",
                "cost_savings_usd": 0,
                "p95_latency_ms": 0,
            }
        }

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = CliRunner().invoke(cli, ["--human", "router", "keys", "show", "one"])
    assert result.exit_code == 0, result.output
    assert (
        "123" in result.output and "4,567" in result.output and "$1.23" in result.output
    )


def test_show_unknown_key_never_queries_stats(monkeypatch):
    calls = []

    def get(self, path, **kwargs):
        calls.append(path)
        return {"data": [], "has_more": False}

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = CliRunner().invoke(cli, ["router", "keys", "show", "someone-elses-key"])
    assert result.exit_code == 2
    assert calls == ["/client/api-keys"]


def test_default_keys_rejects_nonadvancing_pagination(monkeypatch):
    monkeypatch.setattr(
        RouterUserClient,
        "get",
        lambda *_args, **_kwargs: {"data": [], "has_more": True, "next_offset": 0},
    )
    result = CliRunner().invoke(cli, ["router", "keys"])
    assert result.exit_code != 0
    assert "invalid API-key pagination" in str(result.exception)


def test_plain_detail_card_has_no_gradient_background_or_shadow(monkeypatch):
    class TerminalBuffer(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    output = TerminalBuffer()
    show_detail_card(
        "Key details", {"ID": "key-one", "Enabled": "No"}, output, plain=True
    )
    rendered = output.getvalue()
    assert "key-one" in rendered and "Enabled:" in rendered
    assert "\x1b[" not in rendered
    assert "▄" not in rendered and "▐" not in rendered
    lines = rendered.splitlines()
    assert lines[0].startswith("┌") and lines[-1].startswith("└")
    assert len({len(line) for line in lines}) == 1


def test_default_detail_card_styling_is_unchanged(monkeypatch):
    class TerminalBuffer(io.StringIO):
        def isatty(self):
            return True

    monkeypatch.delenv("NO_COLOR", raising=False)
    output = TerminalBuffer()
    show_detail_card("Other screen", {"ID": "key-one"}, output)
    rendered = output.getvalue()
    assert "\x1b[38;2;" in rendered
    assert "\x1b[48;2;" in rendered
    assert "▄" in rendered and "▐" in rendered


def test_key_detail_sections_use_plain_style_even_in_color_mode(monkeypatch):
    monkeypatch.setattr("ramp_cli.output.style._color_supported", lambda _file: True)

    def get(self, path, **kwargs):
        if path == "/client/api-keys":
            return {
                "data": [{"id": "one", "name": "Coding", "enabled": True}],
                "has_more": False,
            }
        if path == "/client/routing-profiles":
            return {"data": []}
        if path == "/admin/me/experiment-settings":
            return {"switchyard_routing_enabled": True}
        return {
            "summary": {"request_count": 2, "total_tokens": 300, "spend_usd": "0.25"}
        }

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = CliRunner().invoke(
        cli, ["--human", "router", "keys", "show", "one"], color=True
    )
    assert result.exit_code == 0, result.output
    assert (
        "Coding" in result.output
        and "Usage · last 7 days" in result.output
        and "Strategies" in result.output
    )
    assert "\x1b[38;2;" not in result.output and "\x1b[48;2;" not in result.output
    assert "▄" not in result.output and "▐" not in result.output


def _strategy_client(monkeypatch, profiles, settings, calls=None):
    keys = [{"id": "one", "name": "Coding", "enabled": True}]

    def get(self, path, **kwargs):
        if calls is not None:
            calls.append(path)
        if path == "/client/api-keys":
            return {"data": keys, "has_more": False}
        if path == "/client/routing-profiles":
            if isinstance(profiles, Exception):
                raise profiles
            return {"data": profiles}
        if path == "/admin/me/experiment-settings":
            return settings
        raise AssertionError(path)

    monkeypatch.setattr(RouterUserClient, "get", get)


def test_key_strategies_follow_assigned_routing_profile(monkeypatch):
    _strategy_client(
        monkeypatch,
        [
            {"id": "p0", "name": "Other", "assigned_api_key_ids": ["two"]},
            {
                "id": "p1",
                "name": "Cheap",
                "is_default": False,
                "assigned_api_key_ids": ["one"],
                "cost_efficient_routing_enabled": True,
                "switchyard_routing_enabled": False,
                "auto_routing_enabled": None,
                "shadow_models_enabled": None,
            },
        ],
        {"auto_routing_enabled": True, "allow_flex_tier_default": False},
    )
    result = CliRunner().invoke(cli, ["--agent", "router", "keys", "strategies", "one"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"][0]
    assert data["source"] == "routing_profile"
    assert data["routing_profile"]["name"] == "Cheap"
    assert data["allow_flex_tier_default"] is True
    assert data["auto_routing_enabled"] is True


def test_key_strategies_fall_back_to_account_defaults_outside_rollout(monkeypatch):
    _strategy_client(
        monkeypatch,
        ApiError(403, '{"error":{"code":"routing_profiles_unavailable"}}'),
        {
            "allow_flex_tier_default": True,
            "switchyard_routing_enabled": True,
            "auto_routing_enabled": False,
            "shadow_models_enabled": False,
        },
    )
    result = CliRunner().invoke(cli, ["--agent", "router", "keys", "strategies", "one"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"][0]
    assert data["source"] == "account_defaults"
    assert data["routing_profile"] is None
    assert data["switchyard_routing_enabled"] is True


def test_key_strategies_reject_keys_outside_the_account(monkeypatch):
    calls: list[str] = []
    _strategy_client(monkeypatch, [], {}, calls)
    result = CliRunner().invoke(
        cli, ["--agent", "router", "keys", "strategies", "missing"]
    )
    assert result.exit_code != 0
    assert "not found in your account" in result.output
    assert calls == ["/client/api-keys"]


def test_key_picker_back_navigation_returns_to_list_and_exits_cleanly(monkeypatch):
    key = {"id": "selected", "name": "Coding", "enabled": True}
    detail_calls = []

    def get(self, path, **kwargs):
        if path == "/client/api-keys":
            return {"data": [key], "has_more": False}
        if path == "/client/routing-profiles":
            return {"data": []}
        if path == "/admin/me/experiment-settings":
            return {}
        detail_calls.append(path)
        return {"summary": {"request_count": 1}}

    prompts = []
    answers = iter(["selected", router_user._PICKER_BACK, router_user._PICKER_BACK])

    def select(message, choices, **_kwargs):
        prompts.append((message, [choice.value for choice in choices]))

        class Picker:
            def ask(self):
                return next(answers)

        return Picker()

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(router_user, "_interactive_keys", lambda _ctx: True)
    monkeypatch.setattr(router_user.questionary, "select", select)
    result = CliRunner().invoke(cli, ["--human", "router", "keys"])
    assert result.exit_code == 0, result.output
    assert "StopIteration" not in result.output
    assert [message for message, _ in prompts] == [
        "Select an API key (1 key)",
        "What next?",
        "Select an API key (1 key)",
    ]
    assert router_user._PICKER_BACK in prompts[0][1] and None not in prompts[0][1]
    assert detail_calls == ["/client/usage/dashboard"]


def _create_client(monkeypatch, clipboard=True):
    posts = []

    def get(self, path, **kwargs):
        if path == "/client/api-keys":
            return {"data": [], "has_more": False}
        raise AssertionError(path)

    def post(self, path, *, json, idempotency_key, **kwargs):
        posts.append((path, json, idempotency_key))
        return {
            "id": "new",
            "name": json["name"],
            "secret": "sk-secret",
            "replayed": False,
        }

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(RouterUserClient, "post", post)
    monkeypatch.setattr(
        "ramp_cli.commands.router._copy_to_clipboard", lambda _text: clipboard
    )
    return posts


def test_create_key_sends_only_its_name_and_keeps_secret_off_screen(monkeypatch):
    posts = _create_client(monkeypatch)
    result = CliRunner().invoke(
        cli, ["--human", "router", "keys", "create", "--name", " Coding "]
    )
    assert result.exit_code == 0, result.output
    path, body, idempotency_key = posts[0]
    assert path == "/client/api-keys"
    assert body == {"name": "Coding"}
    assert idempotency_key
    assert "Routing strategy" not in result.output
    assert "on the clipboard" in result.output and "sk-secret" not in result.output


def test_create_key_no_longer_takes_a_routing_profile(monkeypatch):
    posts = _create_client(monkeypatch)
    result = CliRunner().invoke(
        cli, ["--agent", "router", "keys", "create", "--name", "Coding"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"][0]
    assert "routing_strategy" not in data
    assert data["api_key_on_clipboard"] is True and "secret" not in data

    rejected = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "keys",
            "create",
            "--name",
            "Coding",
            "--routing-profile",
            "Cheap",
        ],
    )
    assert rejected.exit_code == 2 and "No such option" in rejected.output
    assert len(posts) == 1


def test_create_key_requires_name_without_prompts(monkeypatch):
    posts = _create_client(monkeypatch)
    result = CliRunner().invoke(cli, ["--no-input", "router", "keys", "create"])
    assert result.exit_code != 0 and "--name" in result.output
    too_long = CliRunner().invoke(
        cli, ["--agent", "router", "keys", "create", "--name", "x" * 33]
    )
    assert too_long.exit_code != 0 and "32 characters" in too_long.output
    assert posts == []


def test_create_key_withholds_secret_when_clipboard_is_unavailable(monkeypatch):
    _create_client(monkeypatch, clipboard=False)
    result = CliRunner().invoke(
        cli, ["--agent", "router", "keys", "create", "--name", "Coding"]
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"][0]
    assert "secret" not in data and data["api_key_on_clipboard"] is False
    assert "--show-key" in data["secret_withheld"]
    assert "sk-secret" not in result.output


def test_create_key_dry_run_sends_nothing(monkeypatch):
    posts = _create_client(monkeypatch)
    result = CliRunner().invoke(
        cli,
        ["--agent", "router", "keys", "create", "--name", "Coding", "--dry-run"],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)["data"][0]
    assert data["body"] == {"name": "Coding"}
    assert posts == []


def test_create_key_interactive_prompts_only_for_name(monkeypatch):
    posts = _create_client(monkeypatch)

    class Answer:
        def __init__(self, value):
            self.value = value

        def ask(self):
            return self.value

    monkeypatch.setattr(router_user, "_interactive_keys", lambda _ctx: True)
    monkeypatch.setattr(
        router_user.questionary, "text", lambda *a, **k: Answer("Coding")
    )
    monkeypatch.setattr(
        router_user.questionary,
        "select",
        lambda *a, **k: pytest.fail("Key creation must not pick a strategy"),
    )
    result = CliRunner().invoke(cli, ["--human", "router", "keys", "create"])
    assert result.exit_code == 0, result.output
    assert posts[0][1] == {"name": "Coding"}


def test_human_status_login_and_logout_render_account_cards(monkeypatch):
    signed_in = {
        "origin": "http://localhost:3080",
        "authenticated": True,
        "user": {"id": "user-1", "email": "ada@local-cli.example"},
        "access_token_expired": False,
    }
    monkeypatch.setattr(RouterUserClient, "status", lambda self: signed_in)
    monkeypatch.setattr(RouterUserClient, "login", lambda self, **_kw: signed_in)
    monkeypatch.setattr(RouterUserClient, "logout", lambda self: None)

    status = CliRunner().invoke(cli, ["--human", "router", "status"])
    assert status.exit_code == 0, status.output
    assert "Router account" in status.output
    assert (
        "ada@local-cli.example" in status.output and "localhost:3080" in status.output
    )
    assert "Signed in" in status.output
    assert "user-1" not in status.output and "access_token_expired" not in status.output

    login = CliRunner().invoke(cli, ["--human", "router", "login"])
    assert login.exit_code == 0, login.output
    assert "Signed in to Router" in login.output

    logout = CliRunner().invoke(cli, ["--human", "router", "logout"])
    assert logout.exit_code == 0, logout.output
    assert "Signed out of Router" in logout.output and "success" not in logout.output

    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {**signed_in, "authenticated": False, "user": None},
    )
    signed_out = CliRunner().invoke(cli, ["--human", "router", "status"])
    assert (
        "Not signed in" in signed_out.output
        and "ramp router login" in signed_out.output
    )


def _fake_login(client, *, access_token="access-signed-in"):
    calls = []

    def login(**_kwargs):
        calls.append("login")
        client._save(
            credentials(
                access_token=access_token,
                refresh_token="refresh-signed-in",
                issued_at=int(time.time()),
            )
        )
        return client.status()

    client.login = login
    return calls


def test_interactive_signed_out_user_is_signed_in_automatically(capsys):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    calls = _fake_login(client)
    assert client.access_token() == "access-signed-in"
    assert calls == ["login"]
    assert "Opening your browser to sign in" in capsys.readouterr().err


@pytest.mark.parametrize(
    "client_options",
    [{}, {"interactive": True, "no_input": True}],
)
def test_non_interactive_signed_out_user_gets_login_hint(client_options):
    client = RouterUserClient("http://localhost:3080", **client_options)
    calls = _fake_login(client)
    with pytest.raises(RampCLIError, match="Run 'ramp router login'"):
        client.access_token()
    assert calls == []


def test_interactive_expired_login_signs_in_again(monkeypatch):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    client._save(credentials())
    calls = _fake_login(client)
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_k: httpx.Response(400, json={"error": "invalid_grant"}),
    )
    assert client.access_token() == "access-signed-in"
    assert calls == ["login"]


def test_revoked_business_access_signs_in_and_retries_once(monkeypatch):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    original, recovered = jwt_token(), jwt_token(nonce="recovered")
    client._save(credentials(access_token=original, issued_at=int(time.time())))
    calls = _fake_login(client, access_token=recovered)
    seen = []

    def request(_http, method, url, **kwargs):
        token = kwargs["headers"]["Authorization"]
        seen.append(token)
        if token == "Bearer " + original:
            return httpx.Response(
                403, json={"error": {"code": "business_access_revoked"}}
            )
        return httpx.Response(201, json={"id": "new"})

    monkeypatch.setattr(httpx.Client, "request", request)
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_k: token_response(access_token=original),
    )
    assert client.post(
        "/client/api-keys", json={"name": "Test"}, idempotency_key="idem"
    ) == {"id": "new"}
    assert calls == ["login"]
    assert seen == ["Bearer " + original, "Bearer " + recovered]


@pytest.mark.parametrize("status", [401, 403])
@pytest.mark.parametrize(
    "recovered", [jwt_token("other"), jwt_token(business="other-business"), "unknown"]
)
def test_write_retry_never_crosses_user_or_business(monkeypatch, status, recovered):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    tokens = iter([jwt_token(), recovered])
    monkeypatch.setattr(client, "access_token", lambda **_kw: next(tokens))
    monkeypatch.setattr(client, "recover_login", lambda *_a: recovered)
    sent = []

    def request(_http, _method, _url, **kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        return httpx.Response(
            status, json={"error": {"code": "business_access_revoked"}}
        )

    monkeypatch.setattr(httpx.Client, "request", request)
    with pytest.raises(RampCLIError, match="write was not retried"):
        client.post(
            "/client/api-keys", json={"name": "Example"}, idempotency_key="test"
        )
    assert len(sent) == 1


@pytest.mark.parametrize("method", ["POST", "PATCH", "DELETE"])
@pytest.mark.parametrize(
    "recovered", [jwt_token("other"), jwt_token(business="other-business"), "unknown"]
)
def test_write_preflight_never_crosses_user_or_business(monkeypatch, method, recovered):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    client._save(credentials(access_token=jwt_token(), issued_at=int(time.time())))
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_k: httpx.Response(400, json={"code": "RAMP_REAUTH_REQUIRED"}),
    )
    monkeypatch.setattr(client, "recover_login", lambda *_a: recovered)
    monkeypatch.setattr(
        httpx.Client, "request", lambda *_a, **_k: pytest.fail("write must not be sent")
    )
    with pytest.raises(RampCLIError, match="request was not sent"):
        client._send(method, "/client/routing-profiles", json={"name": "Example"})


def test_write_preflight_allows_same_account_recovery(monkeypatch):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    client._save(credentials(access_token=jwt_token(), issued_at=int(time.time())))
    recovered = jwt_token(nonce="recovered")
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_k: httpx.Response(400, json={"code": "RAMP_REAUTH_REQUIRED"}),
    )
    monkeypatch.setattr(client, "recover_login", lambda *_a: recovered)
    sent = []

    def request(_http, _method, _url, **kwargs):
        sent.append(kwargs["headers"]["Authorization"])
        return httpx.Response(201, json={"id": "created"})

    monkeypatch.setattr(httpx.Client, "request", request)
    assert client.post("/client/routing-profiles", json={"name": "Example"}) == {
        "id": "created"
    }
    assert sent == ["Bearer " + recovered]


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_requests_keep_account_from_prior_read(monkeypatch, method):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    first, other = jwt_token(), jwt_token("other")
    client._save(credentials(access_token=first))
    tokens = iter([first, other])
    monkeypatch.setattr(client, "access_token", lambda **_kw: next(tokens))
    sent = []

    def request(_http, method, _url, **kwargs):
        sent.append(method)
        return httpx.Response(200, json={"data": []})

    monkeypatch.setattr(httpx.Client, "request", request)
    client.get("/client/routing-profiles")
    # Simulate a different process replacing the saved login between requests.
    client._save(credentials(access_token=other))
    with pytest.raises(RampCLIError, match="request was not sent"):
        client._send(method, "/client/routing-profiles")
    assert sent == ["GET"]


def test_first_write_can_sign_in_when_no_account_was_selected(monkeypatch):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    monkeypatch.setattr(client, "recover_login", lambda *_a: jwt_token())
    monkeypatch.setattr(
        httpx.Client,
        "request",
        lambda *_a, **_k: httpx.Response(201, json={"id": "new"}),
    )
    assert client.post("/client/routing-profiles", json={"name": "Example"}) == {
        "id": "new"
    }


def test_lost_refresh_response_keeps_durable_candidate_and_retries_it(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials())
    seen = []

    def post(_http, _url, **kwargs):
        body = kwargs["json"]
        persisted = client._load()
        assert persisted["pending_refresh_token"] == body["next_refresh_token"]
        assert persisted["refresh_token"] == "refresh-old"
        seen.append(body)
        if len(seen) == 1:
            raise httpx.ReadTimeout("Response lost after server committed")
        return token_response(refresh_token=body["next_refresh_token"])

    monkeypatch.setattr(httpx.Client, "post", post)
    with pytest.raises(httpx.ReadTimeout):
        client.access_token()
    assert client.access_token(check_session=True) == "access-new"
    assert seen[0] == seen[1]
    assert client._load()["refresh_token"] == seen[0]["next_refresh_token"]
    assert "pending_refresh_token" not in client._load()


def test_pending_refresh_is_saved_before_any_http_request(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())

    def failed(*_a):
        raise OSError("Cannot persist pending refresh")

    monkeypatch.setattr(client, "_save", failed)
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_kw: pytest.fail("Consumed token before durable save"),
    )
    with pytest.raises(OSError, match="pending refresh"):
        client.access_token()


def test_revoked_business_access_without_terminal_explains_next_step(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials(issued_at=int(time.time())))
    calls = _fake_login(client)
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_k: token_response(access_token="access-old"),
    )
    monkeypatch.setattr(
        httpx.Client,
        "request",
        lambda *_a, **_k: httpx.Response(
            403, json={"error": {"code": "business_access_revoked"}}
        ),
    )
    with pytest.raises(RampCLIError, match="access to this Ramp business has ended"):
        client.get("/client/api-keys")
    assert calls == []


def test_management_request_checks_session_despite_valid_cached_token(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    seen = []
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def post(_http, url, **kwargs):
        seen.append(url)
        assert kwargs["headers"]["Authorization"] == "Bearer refresh-old"
        return token_response(access_token="checked")

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(
        httpx.Client,
        "request",
        lambda _http, _method, _url, **kw: httpx.Response(
            200, json={"bearer": kw["headers"]["Authorization"]}
        ),
    )
    session = client.origin + "/api/auth/cli/session"
    assert client.get("/client/api-keys") == {"bearer": "Bearer checked"}
    # Reads reuse a passed check for a minute, with the token it returned.
    clock[0] += 59
    assert client.get("/client/api-keys") == {"bearer": "Bearer checked"}
    assert seen == [session]
    clock[0] += 1
    assert client.get("/client/api-keys") == {"bearer": "Bearer checked"}
    assert seen == [session] * 2
    assert client._load()["refresh_token"] == "refresh-old"
    assert client._load()["access_token"] == "access-old"


def test_writes_check_the_session_even_right_after_a_read(monkeypatch):
    stored, checked = jwt_token(nonce="stored"), jwt_token(nonce="checked")
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(access_token=stored, issued_at=int(time.time())))
    seen = []

    def post(_http, url, **kwargs):
        seen.append(url)
        return token_response(access_token=checked)

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(
        httpx.Client, "request", lambda *_a, **_kw: httpx.Response(200, json={})
    )
    session = client.origin + "/api/auth/cli/session"
    client.get("/client/api-keys")
    client.get("/client/api-keys")
    assert seen == [session]
    client.patch("/client/api-keys/k", json={"name": "Renamed"})
    client.delete("/client/api-keys/k")
    assert seen == [session] * 3


def test_a_new_sign_in_ends_reuse_of_the_old_check(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    responses = [token_response(access_token="checked")]

    monkeypatch.setattr(httpx.Client, "post", lambda *_a, **_kw: responses.pop(0))
    monkeypatch.setattr(
        httpx.Client, "request", lambda *_a, **_kw: httpx.Response(200, json={})
    )
    client.get("/client/api-keys")
    # Signing in again replaces the refresh token, so the old check no longer
    # counts; Router's answer to the new check is the one that applies.
    client._save(credentials(refresh_token="refresh-other", issued_at=int(time.time())))
    responses.append(httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(RampCLIError, match="revoked"):
        client.get("/client/api-keys")
    assert client._session_check is None


def test_requests_reuse_one_connection_pool_until_closed(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(
        credentials(access_token=jwt_token(nonce="stored"), issued_at=int(time.time()))
    )
    pools = []
    real_client = httpx.Client

    def handle(request):
        if request.url.path == "/api/auth/cli/session":
            return token_response(access_token=jwt_token(nonce="checked"))
        return httpx.Response(200, json={"data": []})

    def make(**kwargs):
        pools.append(real_client(transport=httpx.MockTransport(handle), **kwargs))
        return pools[-1]

    monkeypatch.setattr(httpx, "Client", make)
    client.get("/client/api-keys")
    client.patch("/client/api-keys/k", json={"name": "Renamed"})
    assert len(pools) == 1
    client.close()
    assert pools[0].is_closed


def test_session_check_reuse_never_outlives_the_token_it_returned(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    seen = []
    clock = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])

    def post(_http, url, **_kwargs):
        seen.append(url)
        # This token has 40 seconds left, so it can be reused for only 10.
        return token_response(access_token="checked", expires_in=40)

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(
        httpx.Client, "request", lambda *_a, **_kw: httpx.Response(200, json={})
    )
    client.get("/client/api-keys")
    clock[0] += 9
    client.get("/client/api-keys")
    assert len(seen) == 1
    clock[0] += 1
    client.get("/client/api-keys")
    assert len(seen) == 2


def test_a_closed_client_never_reopens_its_connections():
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._pool()
    client.close()
    with pytest.raises(RampCLIError, match="closed"):
        client._pool()


def test_the_connection_pool_keeps_no_cookies():
    client = RouterUserClient("http://localhost:3080", no_input=True)
    pool = client._pool()
    pool.cookies.extract_cookies(
        httpx.Response(
            200,
            headers={"set-cookie": "session=x; Path=/"},
            request=httpx.Request("GET", "http://localhost:3080/api/auth/cli/session"),
        )
    )
    assert not pool.cookies
    client.close()


def test_cli_session_revocation_blocks_management_before_sending_cached_jwt(
    monkeypatch,
):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_kw: httpx.Response(400, json={"error": "invalid_grant"}),
    )
    monkeypatch.setattr(
        httpx.Client,
        "request",
        lambda *_a, **_kw: pytest.fail("Sent cached JWT"),
    )
    with pytest.raises(RampCLIError, match="revoked"):
        client.get("/client/api-keys")
    assert client._load() == {}


def test_footer_session_check_never_opens_browser(monkeypatch):
    client = RouterUserClient("http://localhost:3080", interactive=True)
    client._save(credentials(issued_at=int(time.time())))
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_kw: httpx.Response(401, json={"code": "RAMP_REAUTH_REQUIRED"}),
    )
    monkeypatch.setattr(
        client, "login", lambda: pytest.fail("Opened browser from help")
    )
    with pytest.raises(RampCLIError, match="reauthorization"):
        client.get("/client/billing", refresh=False, timeout=2)


def test_footer_checks_near_expiry_token_without_rotating(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials(issued_at=int(time.time()) - 890))
    seen = []

    def post(_http, url, **_kwargs):
        seen.append(url)
        return token_response()

    monkeypatch.setattr(httpx.Client, "post", post)
    monkeypatch.setattr(
        httpx.Client, "request", lambda *_a, **_kw: httpx.Response(200, json={})
    )
    client.get("/client/billing", refresh=False, timeout=2)
    assert seen == [client.origin + "/api/auth/cli/session"]
    assert client._load()["refresh_token"] == "refresh-old"


def test_file_reads_do_not_rewrite_credentials(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    _atomic_write(client.path, credentials())
    monkeypatch.setattr(
        client, "_save", lambda *_a: pytest.fail("Reading rewrote credentials")
    )
    assert client._load()["refresh_token"] == "refresh-old"


def test_old_keychain_metadata_requires_fresh_login():
    client = RouterUserClient("http://localhost:3080")
    metadata = {
        key: value
        for key, value in credentials().items()
        if key not in ("access_token", "refresh_token")
    }
    _atomic_write(client.path, metadata)
    assert not client.status()["authenticated"]


@pytest.mark.parametrize("platform", ["darwin", "linux", "win32"])
def test_file_storage_has_no_platform_specific_backend(monkeypatch, platform):
    client = RouterUserClient("http://localhost:3080")
    monkeypatch.setattr(sys, "platform", platform)
    # Windows gets a private DACL on the file instead of mode 0600 (stubbed off Windows).
    secured = []
    monkeypatch.setattr(auth_client.router_winsec, "secure", secured.append)
    client._save(credentials())
    assert client._load()["refresh_token"] == "refresh-old"
    assert len(secured) == (platform == "win32")


def test_failed_atomic_write_preserves_existing_credentials(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())

    def failed(*_args):
        raise OSError("Atomic replacement failed")

    monkeypatch.setattr(os, "replace", failed)
    with pytest.raises(OSError, match="replacement failed"):
        client._save(credentials(refresh_token="replacement"))
    assert client._load()["refresh_token"] == "refresh-old"
    assert list(client.path.parent.iterdir()) == [client.path]


def test_logout_removes_private_credentials(monkeypatch):
    client = RouterUserClient("http://localhost:3080")
    client._save(credentials())
    monkeypatch.setattr(httpx.Client, "post", lambda *_a, **_kw: httpx.Response(200))
    client.logout()
    assert not client.path.exists()
    assert client._load() == {}


def test_interactive_keys_lists_keys_once_in_the_picker(monkeypatch):
    keys = [{"id": "a", "name": "Coding", "enabled": True}]
    monkeypatch.setattr(
        RouterUserClient,
        "get",
        lambda self, path, **kw: {"data": keys, "has_more": False},
    )
    monkeypatch.setattr(router_user, "_interactive_keys", lambda _ctx: True)

    class Back:
        def ask(self):
            return router_user._PICKER_BACK

    monkeypatch.setattr(router_user.questionary, "select", lambda *a, **k: Back())
    result = CliRunner().invoke(cli, ["--human", "router", "keys"])
    assert result.exit_code == 0, result.output
    assert "Coding" not in result.output and "ENABLED" not in result.output.upper()


def test_non_interactive_keys_still_prints_the_table(monkeypatch):
    keys = [{"id": "a", "name": "Coding", "enabled": True}]
    monkeypatch.setattr(
        RouterUserClient,
        "get",
        lambda self, path, **kw: {"data": keys, "has_more": False},
    )
    result = CliRunner().invoke(cli, ["--human", "router", "keys"])
    assert result.exit_code == 0, result.output
    assert "1 API key" in result.output and "Coding" in result.output


def _behind_access(monkeypatch, handle):
    """Send every request this test makes to ``handle``."""
    real_client = httpx.Client

    def make(**kwargs):
        return real_client(transport=httpx.MockTransport(handle), **kwargs)

    monkeypatch.setattr(httpx, "Client", make)


def _access_redirect(request):
    return httpx.Response(
        302, headers={"location": "https://ramp.cloudflareaccess.com/cdn-cgi/access"}
    )


def test_an_access_redirect_asks_for_router_login_instead_of_failing(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    _behind_access(monkeypatch, _access_redirect)
    with pytest.raises(RampCLIError, match="ramp router login") as raised:
        client.get("/client/api-keys")
    assert raised.value.code == EXIT_AUTH_REQUIRED


def test_access_sign_in_needs_cloudflared(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    _behind_access(monkeypatch, _access_redirect)
    monkeypatch.setattr("shutil.which", lambda _name: None)
    with pytest.raises(RampCLIError, match="Install cloudflared") as raised:
        client.ensure_edge_access()
    assert raised.value.code == EXIT_AUTH_REQUIRED


def test_a_public_router_never_starts_cloudflared(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    _behind_access(monkeypatch, lambda request: httpx.Response(401))
    monkeypatch.setattr(
        "subprocess.Popen", lambda *_a, **_kw: pytest.fail("ran cloudflared")
    )
    client.ensure_edge_access()


def test_cloudflared_tokens_go_only_to_their_own_router(monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.client.router_user._edge_token",
        lambda origin: (
            "edge.token.value" if origin == "http://localhost:3080" else None
        ),
    )
    assert RouterUserClient(
        "http://localhost:3080", no_input=True
    )._access_headers() == {"cf-access-token": "edge.token.value"}
    assert (
        RouterUserClient("http://localhost:4000", no_input=True)._access_headers() == {}
    )


def test_a_pasted_callback_address_finishes_a_pending_sign_in():
    callback = oauth.start_pkce_callback()
    try:
        with pytest.raises(click.ClickException, match="isn't the sign-in callback"):
            callback.submit_url("https://app.router.com/")
        with pytest.raises(click.ClickException, match="different sign-in"):
            callback.submit_url(f"{callback.redirect_uri}?state=other&code=abc")
        callback.submit_url(
            f" {callback.redirect_uri}?state={callback.state}&code=abc "
        )
        assert callback.wait_for_code(1, timeout_message="timed out") == "abc"
    finally:
        callback.shutdown()


def _run_ai_spend(monkeypatch, replies, *args, human=False):
    """Run `account ai-spend` with fake Router replies; returns (result, calls).

    Each call is recorded as (namespace, params, path)."""
    calls = []

    def ai_spend(self, timeout=20, params=None, path=""):
        calls.append((self.namespace, params, path))
        reply = replies[min(len(calls), len(replies)) - 1]
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {"authenticated": True, "user": {"id": "owner"}},
    )
    monkeypatch.setattr(RouterUserClient, "ai_spend", ai_spend)
    argv = [
        *(["--human"] if human else ["--output", "json"]),
        "router",
        "account",
        "ai-spend",
        *args,
    ]
    return CliRunner().invoke(cli, argv), calls


def _ai_spend_cache():
    (path,) = (settings.config_dir() / "router-users").glob("ai-spend-*.json")
    return path


def test_ai_spend_passes_core_through_and_reuses_the_private_cache(monkeypatch):
    body = {"total_cost_usd": "12.5", "spend_limit": None}
    replies = [httpx.Response(200, json=body)]
    first, calls = _run_ai_spend(monkeypatch, replies)
    second, _ = _run_ai_spend(monkeypatch, replies)
    data = json.loads(first.output)
    assert data["total_cost_usd"] == "12.5"
    assert data["available"] is True and data["stale"] is False
    assert json.loads(second.output) == data
    assert len(calls) == 1
    assert_mode(_ai_spend_cache(), 0o600)
    assert _run_ai_spend(monkeypatch, replies, "--max-age", "60")[0].exit_code == 2
    assert _run_ai_spend(monkeypatch, replies, "--timeout", "0")[0].exit_code == 2


@pytest.mark.parametrize("status", [403, 404])
def test_ai_spend_unavailable_is_cached(monkeypatch, status):
    replies = [httpx.Response(status, json={"error": "access_denied"})]
    result, calls = _run_ai_spend(monkeypatch, replies)
    assert result.exit_code == 0
    assert json.loads(result.output)["available"] is False
    _run_ai_spend(monkeypatch, replies)
    assert len(calls) == 1


def test_ai_spend_serves_a_stale_cache_when_router_fails(monkeypatch):
    _run_ai_spend(monkeypatch, [httpx.Response(200, json={"total_cost_usd": "1"})])
    path = _ai_spend_cache()
    cached = json.loads(path.read_text())
    path.write_text(json.dumps({**cached, "fetched_at": "2020-01-01T00:00:00+00:00"}))
    result, calls = _run_ai_spend(monkeypatch, [httpx.Response(503)])
    again, _ = _run_ai_spend(monkeypatch, [httpx.Response(503)])
    assert len(calls) == 1  # the failed attempt is remembered for --max-age
    data = json.loads(result.output)
    assert data == json.loads(again.output) == json.loads(path.read_text())
    assert data["stale"] is True and data["total_cost_usd"] == "1"
    assert data["fetched_at"] == "2020-01-01T00:00:00+00:00"


def _overlapped_ai_spend(monkeypatch, written, reply):
    """Run `account ai-spend` whose read, while it waits, sees another read of the
    same view write ``written`` to the cache; this read then gets ``reply``."""
    path = _ai_spend_cache()

    def ai_spend(self, timeout=20, params=None, path_=""):
        path.write_text(json.dumps(written))
        return reply

    monkeypatch.setattr(RouterUserClient, "ai_spend", ai_spend)
    argv = ["--output", "json", "router", "account", "ai-spend"]
    return CliRunner().invoke(cli, argv)


def _expired_ai_spend_cache(monkeypatch):
    _run_ai_spend(monkeypatch, [httpx.Response(200, json={"total_cost_usd": "1"})])
    path = _ai_spend_cache()
    old = {**json.loads(path.read_text()), "fetched_at": "2020-01-01T00:00:00+00:00"}
    path.write_text(json.dumps(old))
    return path, old


def test_ai_spend_failure_does_not_replace_an_answer_written_meanwhile(monkeypatch):
    path, old = _expired_ai_spend_cache(monkeypatch)
    fresh = {
        **old,
        "total_cost_usd": "2",
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }
    result = _overlapped_ai_spend(monkeypatch, fresh, httpx.Response(503))
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["total_cost_usd"] == "2"
    assert json.loads(path.read_text()) == fresh


def test_ai_spend_answer_replaces_an_older_answer_written_meanwhile(monkeypatch):
    path, old = _expired_ai_spend_cache(monkeypatch)
    # Another read that started earlier finishes now with what it got then.
    older = {**old, "total_cost_usd": "2", "fetched_at": "2021-01-01T00:00:00+00:00"}
    result = _overlapped_ai_spend(
        monkeypatch, older, httpx.Response(200, json={"total_cost_usd": "3"})
    )
    assert json.loads(result.output)["total_cost_usd"] == "3"
    assert json.loads(path.read_text())["total_cost_usd"] == "3"


def test_ai_spend_answer_does_not_hide_a_newer_answer_kept_as_a_stale_copy(
    monkeypatch,
):
    path, old = _expired_ai_spend_cache(monkeypatch)
    # A read that started later answered; a third read then failed and kept that
    # answer as a stale copy. It is still newer than what this read got.
    newer = {
        **old,
        "total_cost_usd": "2",
        "fetched_at": (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(),
        "stale": True,
        "checked_at": (datetime.now(timezone.utc) + timedelta(seconds=7)).isoformat(),
    }
    result = _overlapped_ai_spend(
        monkeypatch, newer, httpx.Response(200, json={"total_cost_usd": "3"})
    )
    assert json.loads(result.output)["total_cost_usd"] == "2"
    assert json.loads(path.read_text()) == newer


def test_ai_spend_answer_does_not_hide_a_newer_denial(monkeypatch):
    path, _ = _expired_ai_spend_cache(monkeypatch)
    # A read that started later was denied, and wrote that while this one waited.
    denied = {
        "available": False,
        "reason": "access_denied",
        "fetched_at": (datetime.now(timezone.utc) + timedelta(seconds=5)).isoformat(),
        "stale": False,
    }
    result = _overlapped_ai_spend(
        monkeypatch, denied, httpx.Response(200, json={"total_cost_usd": "3"})
    )
    assert json.loads(result.output)["available"] is False
    assert json.loads(path.read_text()) == denied


def test_ai_spend_checks_and_writes_its_cache_under_the_cache_lock(monkeypatch):
    held = []
    real_write = router_user._atomic_write

    @contextmanager
    def lock(name, *args, **kwargs):
        held.append(name)
        yield
        held.append("released")

    def write(path, data):
        # The write happens while the cache's lock is held.
        assert held and held[-1] == "ai-spend-cache"
        real_write(path, data)

    monkeypatch.setattr(router_user, "_refresh_lock", lock)
    monkeypatch.setattr(router_user, "_atomic_write", write)
    result, _ = _run_ai_spend(
        monkeypatch, [httpx.Response(200, json={"total_cost_usd": "1"})]
    )
    assert result.exit_code == 0, result.output
    assert held == ["ai-spend-cache", "released"]


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(503),
        httpx.Response(200, json=[]),
        httpx.ConnectError("down"),
        ApiError(502, "bad gateway"),
    ],
)
def test_ai_spend_without_a_cache_fails_on_transient_errors(monkeypatch, reply):
    result, _ = _run_ai_spend(monkeypatch, [reply])
    again, calls = _run_ai_spend(monkeypatch, [reply])
    assert result.exit_code != 0 and again.exit_code != 0
    assert "AI spend is unavailable" in str(again.exception)
    assert len(calls) == 0  # the failure is remembered for --max-age


def test_ai_spend_request_sends_the_refresh_grant_and_keeps_credentials(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        if request.url.path == "/api/auth/cli/session":
            return token_response()
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    assert client.ai_spend().status_code == 404
    # A 404 is only "unsupported" once the session checks out.
    request, session = requests
    assert str(request.url) == "http://localhost:3080/api/auth/ramp/ai-spend"
    assert request.headers["authorization"] == "Bearer refresh-old"
    assert session.url.path == "/api/auth/cli/session"
    assert client.status()["authenticated"] is True


def test_ai_spend_404_from_a_revoked_grant_asks_for_login(monkeypatch):
    def handle(request):
        if request.url.path == "/api/auth/cli/session":
            return httpx.Response(401, json={"code": "invalid_grant"})
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    # A locally fresh access token: no renewal happens before the read.
    client._save(credentials(issued_at=int(time.time())))
    with pytest.raises(RampCLIError) as raised:
        client.ai_spend()
    assert raised.value.code == 4


@pytest.mark.parametrize(
    ("reply", "options"),
    [
        # Revoked: the shared session check hands over; the exclusive pass clears it.
        (httpx.Response(401, json={"code": "invalid_grant"}), {"interactive": True}),
        # Reauthorization signs in whenever prompts are on, even without a terminal.
        (httpx.Response(401, json={"code": "RAMP_REAUTH_REQUIRED"}), {}),
    ],
)
def test_ai_spend_404_session_check_never_signs_in(monkeypatch, reply, options):
    def handle(request):
        if request.url.path == "/api/auth/cli/session":
            return reply
        return httpx.Response(404)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient("http://localhost:3080", **options)
    client._save(credentials(issued_at=int(time.time())))
    calls = _fake_login(client)
    with pytest.raises(RampCLIError) as raised:
        client.ai_spend()
    assert raised.value.code == 4 and calls == []


def test_ai_spend_keeps_each_business_apart(monkeypatch):
    business = {"value": "biz-a"}
    monkeypatch.setattr(RouterUserClient, "business", lambda self: business["value"])
    replies = [httpx.Response(200, json={"total_cost_usd": "1"})]
    _, calls = _run_ai_spend(monkeypatch, replies)
    business["value"] = "biz-b"
    _, calls_b = _run_ai_spend(monkeypatch, replies)
    # The same user in another business reads again, into its own file.
    assert len(calls) == len(calls_b) == 1
    assert (
        len(list((settings.config_dir() / "router-users").glob("ai-spend-*.json"))) == 2
    )


def test_ai_spend_business_change_mid_read_is_never_cached(monkeypatch):
    seen = iter(["biz-a", "biz-b"])
    monkeypatch.setattr(RouterUserClient, "business", lambda self: next(seen))
    result, _ = _run_ai_spend(
        monkeypatch, [httpx.Response(200, json={"total_cost_usd": "1"})]
    )
    assert result.exception.code == EXIT_AUTH_REQUIRED
    assert not list((settings.config_dir() / "router-users").glob("ai-spend-*.json"))


def test_ai_spend_timeout_is_one_budget_for_renewal_and_the_read(monkeypatch):
    renewal_budgets = []

    def handle(request):
        if request.url.path == "/api/auth/cli/token":
            renewal_budgets.append(request.extensions["timeout"]["read"])
            time.sleep(0.3)
            return token_response(issued_at=int(time.time()))
        time.sleep(0.5)
        return httpx.Response(200, json={"total_cost_usd": "1"})

    def slow_lock(*args, **kwargs):
        time.sleep(0.2)
        return _refresh_lock(*args, **kwargs)

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(auth_client, "_refresh_lock", slow_lock)
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials())
    with pytest.raises(httpx.TimeoutException):
        client.ai_spend(timeout=1)
    # Renewal only gets what the lock wait left, and the read what renewal left.
    (budget,) = renewal_budgets
    assert budget < 0.85


def test_ai_spend_gives_up_waiting_for_a_held_refresh_lock(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    monkeypatch.setattr(client, "access_token", lambda **_: "access")
    # Another process holds the lock (a second open file is another holder).
    with _refresh_lock(client.namespace):
        started = time.monotonic()
        with pytest.raises(httpx.TimeoutException):
            client.ai_spend(timeout=0.3)
    assert time.monotonic() - started < 2


# Windows' refresh lock is always exclusive.
shared_locks = pytest.mark.posix_only(reason="Windows has no shared file lock")


class _HeldAiSpend:
    """A Router whose AI spend read stays in flight until ``release`` is set."""

    def __init__(self, monkeypatch):
        self.seen = []
        self.reading = Event()
        self.release = Event()
        real_client = httpx.Client
        monkeypatch.setattr(
            httpx,
            "Client",
            lambda **kwargs: real_client(
                transport=httpx.MockTransport(self.handle), **kwargs
            ),
        )

    def handle(self, request):
        path = request.url.path
        self.seen.append(path)
        if path == "/api/auth/ramp/ai-spend":
            self.reading.set()
            assert self.release.wait(5)
            self.seen.append("ai-spend answered")
            return httpx.Response(200, json={"total": 1})
        if path == "/api/auth/cli/token":
            return token_response(issued_at=int(time.time()))
        return httpx.Response(200, json=credentials(access_token="access-checked"))

    def start(self, client):
        """Start ``client``'s AI spend read and wait until Router has it."""
        outcome = []
        worker = Thread(target=lambda: outcome.append(client.ai_spend(timeout=5)))
        worker.start()
        assert self.reading.wait(2)
        return worker, outcome


@shared_locks
def test_session_check_does_not_wait_for_an_ai_spend_read_in_flight(monkeypatch):
    router = _HeldAiSpend(monkeypatch)
    # Two clients stand in for two CLI processes signed in as the same person.
    reader = RouterUserClient("http://localhost:3080", no_input=True)
    reader._save(credentials(issued_at=int(time.time())))
    worker, outcome = router.start(reader)
    try:
        checker = RouterUserClient("http://localhost:3080", no_input=True)
        started = time.monotonic()
        token = checker.access_token(check_session=True, lock_wait=1)
        assert token == "access-checked"
        assert time.monotonic() - started < 1
        assert worker.is_alive()
    finally:
        router.release.set()
        worker.join(5)
    assert outcome[0].status_code == 200
    assert router.seen == [
        "/api/auth/ramp/ai-spend",
        "/api/auth/cli/session",
        "ai-spend answered",
    ]


@shared_locks
def test_rotation_waits_for_an_ai_spend_read_in_flight(monkeypatch):
    router = _HeldAiSpend(monkeypatch)
    reader = RouterUserClient("http://localhost:3080", no_input=True)
    reader._save(credentials(issued_at=int(time.time())))
    worker, outcome = router.start(reader)
    rotator = RouterUserClient("http://localhost:3080", no_input=True)
    # The access token expires while the read is in flight, so the next use rotates.
    rotator._save(credentials())
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            rotator.access_token(check_session=True, lock_wait=0.3)
        # The shared attempt and the exclusive retry share one wait.
        assert time.monotonic() - started < 1
        assert "pending_refresh_token" not in rotator._load()
        rotated = []
        waiting = Thread(
            target=lambda: rotated.append(rotator.access_token(check_session=True))
        )
        waiting.start()
        time.sleep(0.2)
        assert not rotated
    finally:
        router.release.set()
        worker.join(5)
    waiting.join(5)
    assert outcome[0].status_code == 200
    assert rotated == ["access-new"]
    assert rotator._load()["refresh_token"] == "refresh-new"
    assert router.seen == [
        "/api/auth/ramp/ai-spend",
        "ai-spend answered",
        "/api/auth/cli/token",
    ]


@shared_locks
def test_ai_spend_reads_of_one_login_overlap(monkeypatch):
    router = _HeldAiSpend(monkeypatch)
    first = RouterUserClient("http://localhost:3080", no_input=True)
    first._save(credentials(issued_at=int(time.time())))
    worker, outcome = router.start(first)
    try:
        second = RouterUserClient("http://localhost:3080", no_input=True)
        router.reading.clear()
        other, other_outcome = router.start(second)
    finally:
        router.release.set()
        worker.join(5)
    other.join(5)
    assert outcome[0].status_code == other_outcome[0].status_code == 200
    assert router.seen[:2] == ["/api/auth/ramp/ai-spend"] * 2


def _in_thread(call):
    """``call()``'s result or error, run on another thread of the process."""
    outcome = []

    def run():
        try:
            outcome.append(call())
        except BaseException as error:  # handed back to the test
            outcome.append(error)

    thread = Thread(target=run, daemon=True)
    thread.start()
    thread.join(5)
    assert outcome, "the other thread did not finish"
    return outcome[0]


def test_ai_spend_never_signs_in_but_leaves_the_client_able_to(monkeypatch):
    def handle(request):
        if request.url.path == "/api/auth/cli/token":
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"total": 1})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    # One client shared by threads, like `ramp router app snapshot`'s workers.
    client = RouterUserClient("http://localhost:3080", interactive=True)
    client._save(credentials())  # expired; Router turns the renewal down
    calls = _fake_login(client)
    with pytest.raises(RampCLIError) as raised:
        client.ai_spend()
    assert raised.value.code == 4 and calls == []
    # Another thread's use of the client still signs in when it must.
    assert _in_thread(client.access_token) == "access-signed-in"
    assert calls == ["login"]
    # And a later AI spend read on the same client still works.
    assert client.ai_spend().status_code == 200


@shared_locks
def test_another_thread_may_recover_while_an_ai_spend_read_is_in_flight(monkeypatch):
    # Covers the recovery gate only: the fake login skips the refresh lock, and a
    # real sign-in would wait on it until the read lets go of its shared hold.
    router = _HeldAiSpend(monkeypatch)
    client = RouterUserClient("http://localhost:3080", interactive=True)
    client._save(credentials(issued_at=int(time.time())))
    calls = _fake_login(client)
    worker, outcome = router.start(client)
    try:
        # Mid-read, a sibling request finds Router revoked its access.
        recovered = _in_thread(lambda: client.recover_login("business_revoked"))
    finally:
        router.release.set()
        worker.join(5)
    assert recovered == "access-signed-in" and calls == ["login"]
    assert outcome[0].status_code == 200


def test_exclusive_retry_uses_the_login_another_process_just_rotated(monkeypatch):
    presented = []

    def handle(request):
        presented.append(json.loads(request.content)["refresh_token"])
        return token_response(issued_at=int(time.time()))

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials())
    real_lock = auth_client._refresh_lock
    raced = []

    @contextmanager
    def lock(namespace, *, wait=None, shared=False):
        if not shared and not raced:
            # Another process rotates between the shared and the exclusive attempt.
            raced.append(True)
            other = RouterUserClient("http://localhost:3080", no_input=True)
            assert other.access_token() == "access-new"
        with real_lock(namespace, wait=wait, shared=shared):
            yield

    monkeypatch.setattr(auth_client, "_refresh_lock", lock)
    assert client.access_token() == "access-new"
    # The retry read the rotated login; the old secret was presented once.
    assert presented == ["refresh-old"]


def test_exclusive_retry_gets_what_is_left_of_the_lock_wait(monkeypatch):
    monkeypatch.setattr(
        httpx.Client,
        "post",
        lambda *_a, **_kw: token_response(issued_at=int(time.time())),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials())
    real_lock = auth_client._refresh_lock
    waits = []

    @contextmanager
    def lock(namespace, *, wait=None, shared=False):
        waits.append(wait)
        if shared:
            time.sleep(0.3)  # the shared attempt uses up part of the wait
        with real_lock(namespace, wait=wait, shared=shared):
            yield

    monkeypatch.setattr(auth_client, "_refresh_lock", lock)
    assert client.access_token(lock_wait=1) == "access-new"
    assert waits[0] == 1
    # About 0.7 (Windows' clock is coarse); a retry given the full wait again gets 1.
    assert waits[1] <= 0.8


@shared_locks
def test_reads_that_arrive_after_a_waiting_rotation_wait_for_it():
    namespace = RouterUserClient("http://localhost:3080", no_input=True).namespace
    reading, done, rotated = Event(), Event(), Event()

    def read():  # a read already in flight
        with _refresh_lock(namespace, shared=True):
            reading.set()
            assert done.wait(5)

    reader = Thread(target=read)
    reader.start()
    assert reading.wait(2)
    rotation = Thread(target=lambda: _hold(namespace, rotated))
    try:
        rotation.start()
        time.sleep(0.2)  # the rotation is now waiting for the read to end
        # A new read lines up behind the rotation instead of overtaking it.
        with pytest.raises(TimeoutError):
            with _refresh_lock(namespace, wait=0.3, shared=True):
                pass
        assert not rotated.is_set()
    finally:
        done.set()
        reader.join(5)
    rotation.join(5)
    assert rotated.is_set()


def _hold(namespace, done):
    with _refresh_lock(namespace):
        done.set()


def test_ai_spend_never_presents_a_secret_mid_rotation(monkeypatch):
    seen = []

    def handle(request):
        if request.url.path == "/api/auth/cli/token":
            seen.append(("token", json.loads(request.content)["next_refresh_token"]))
            return token_response(issued_at=int(time.time()))
        seen.append(("ai-spend", request.headers["Authorization"]))
        return httpx.Response(200, json={"total": 1})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    real_lock = auth_client._refresh_lock
    shared_holds = []

    @contextmanager
    def lock(namespace, *, wait=None, shared=False):
        if shared:
            shared_holds.append(True)
            if len(shared_holds) == 2:
                # Another process's rotation was cut short after access_token
                # returned: the stored secret may already be rotated away.
                other = RouterUserClient("http://localhost:3080", no_input=True)
                other._save(
                    {**other._load(), "pending_refresh_token": "refresh-old.next"}
                )
        with real_lock(namespace, wait=wait, shared=shared):
            yield

    monkeypatch.setattr(auth_client, "_refresh_lock", lock)
    assert client.ai_spend(timeout=5).status_code == 200
    # The pending rotation is finished first; the read presents only its result.
    assert seen == [("token", "refresh-old.next"), ("ai-spend", "Bearer refresh-new")]


def test_threads_of_one_client_share_one_session_check(monkeypatch):
    checks = []

    def post(*_a, **_kw):
        checks.append(True)
        time.sleep(0.1)  # long enough for every thread to arrive while it runs
        return token_response(access_token="checked")

    monkeypatch.setattr(httpx.Client, "post", post)
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    tokens = []
    threads = [
        Thread(
            target=lambda: tokens.append(
                client.access_token(check_session=True, reuse_session=True)
            )
        )
        for _ in range(8)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert tokens == ["checked"] * 8
    assert len(checks) == 1


def test_waiting_for_another_threads_session_check_counts_as_the_lock_wait(
    monkeypatch,
):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    assert client._session_gate.acquire()  # another thread's check is running
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            client.access_token(check_session=True, lock_wait=0.2)
        assert time.monotonic() - started < 1
    finally:
        client._session_gate.release()
    # A check that fails lets the next one in.
    monkeypatch.setattr(
        httpx.Client, "post", lambda *_a, **_kw: httpx.Response(500, text="down")
    )
    with pytest.raises(ApiError):
        client.access_token(check_session=True, lock_wait=1)
    assert client._session_gate.acquire(blocking=False)
    client._session_gate.release()


def _shares(namespace):
    """Whether another holder could share ``namespace``'s lock right now."""
    try:
        with _refresh_lock(namespace, wait=0, shared=True):
            return True
    except TimeoutError:
        return False


@shared_locks
def test_an_exclusive_retry_left_with_only_a_session_check_shares_the_lock(
    monkeypatch,
):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials())  # expired, so the shared attempt must rotate
    real = client._access_token
    passes = []

    def tracked(**kwargs):
        passes.append(kwargs["exclusive"])
        if len(passes) == 2:
            # Another process rotates while this one waits to hold the lock alone.
            client._save(
                credentials(
                    access_token="access-other",
                    refresh_token="refresh-other",
                    issued_at=int(time.time()),
                )
            )
        return real(**kwargs)

    shared = []

    def post(_self, url, **_kw):
        assert url.endswith("/api/auth/cli/session"), url
        # Another thread stands in for an AI spend read arriving meanwhile.
        reader = Thread(target=lambda: shared.append(_shares(client.namespace)))
        reader.start()
        reader.join(2)
        return token_response(access_token="checked", refresh_token="refresh-other")

    monkeypatch.setattr(client, "_access_token", tracked)
    monkeypatch.setattr(httpx.Client, "post", post)
    assert client.access_token(check_session=True) == "checked"
    # Shared, alone (finds the rotation done), then shared for the check.
    assert passes == [False, True, False]
    assert shared == [True]


def test_a_thread_cannot_take_a_lock_it_already_holds():
    with _refresh_lock("router-user-twice", shared=True):
        with pytest.raises(RuntimeError, match="already held"):
            with _refresh_lock("router-user-twice", wait=0):
                pass
    # Released, it can be taken again; other locks never conflict with it.
    with _refresh_lock("router-user-twice"):
        with _refresh_lock("router-user-other"):
            pass


def test_a_held_lock_gives_up_at_its_wait():
    held, done = Event(), Event()

    def hold():
        with _refresh_lock("router-user-held"):
            held.set()
            assert done.wait(5)

    holder = Thread(target=hold)
    holder.start()
    assert held.wait(2)
    try:
        started = time.monotonic()
        with pytest.raises(TimeoutError):
            with _refresh_lock("router-user-held", wait=0.3):
                pass
        assert time.monotonic() - started < 2
    finally:
        done.set()
        holder.join(5)


@shared_locks
def test_a_read_with_no_wait_left_passes_a_gate_held_for_an_instant():
    fcntl = refresh_helper.fcntl
    with _refresh_lock("router-user-grace"):
        pass  # creates the lock and its gate
    path = _refresh_lock_path("router-user-grace")
    with path.with_name(path.name + ".gate").open("a+b") as gate:
        # Another holder passing the gate on its way to the lock.
        fcntl.flock(gate.fileno(), fcntl.LOCK_EX)
        Timer(0.005, lambda: fcntl.flock(gate.fileno(), fcntl.LOCK_UN)).start()
        with _refresh_lock("router-user-grace", wait=0, shared=True):
            pass


@shared_locks
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0, reason="root ignores modes"
)
def test_the_lock_works_without_its_gate_where_no_new_file_can_be_made():
    path = _refresh_lock_path("router-user-readonly")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch()  # left by an older CLI, before the directory went read-only
    mode = path.parent.stat().st_mode
    path.parent.chmod(0o555)
    try:
        with _refresh_lock("router-user-readonly", wait=1, shared=True):
            pass
        with _refresh_lock("router-user-readonly", wait=1):
            pass
    finally:
        path.parent.chmod(mode)
    assert not path.with_name(path.name + ".gate").exists()


def test_a_late_session_check_cannot_hide_a_newer_rejection(monkeypatch):
    answers = [
        lambda: (time.sleep(0.3), token_response(access_token="checked"))[1],
        lambda: httpx.Response(401, json={"code": "RAMP_REAUTH_REQUIRED"}),
        lambda: token_response(access_token="checked-again"),
    ]
    calls = []

    def post(*_a, **_kw):
        calls.append(True)
        return answers[len(calls) - 1]()

    monkeypatch.setattr(httpx.Client, "post", post)
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    slow = Thread(target=lambda: client.access_token(check_session=True))
    slow.start()
    time.sleep(0.1)  # the slow check is in flight when the next one starts
    with pytest.raises(RampCLIError):
        client.access_token(check_session=True)
    slow.join(5)
    # The rejection came last, so nothing is reused: the next read checks again.
    assert (
        client.access_token(check_session=True, reuse_session=True) == "checked-again"
    )
    assert len(calls) == 3


def test_a_rejected_login_is_cleared_without_asking_router_again(monkeypatch):
    answers = [
        httpx.Response(401, json={"code": "RAMP_ACCESS_REVOKED"}),
        httpx.Response(503, text="outage"),  # what a second check could meet
    ]
    monkeypatch.setattr(httpx.Client, "post", lambda *_a, **_kw: answers.pop(0))
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    with pytest.raises(RampCLIError, match="revoked"):
        client.access_token(check_session=True)
    # Router was asked once; the rejection stands and the login is gone.
    assert len(answers) == 1
    assert "refresh_token" not in client._load()


def test_a_login_replaced_after_a_rejection_is_kept(monkeypatch):
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    answers = [
        httpx.Response(401, json={"code": "RAMP_ACCESS_REVOKED"}),
        token_response(access_token="checked-new"),
    ]
    monkeypatch.setattr(httpx.Client, "post", lambda *_a, **_kw: answers.pop(0))
    real_lock = auth_client._refresh_lock

    @contextmanager
    def lock(namespace, *, wait=None, shared=False):
        if not shared:
            # Another process signs in again before the rejection is cleared.
            other = RouterUserClient("http://localhost:3080", no_input=True)
            other._save(
                credentials(
                    refresh_token="refresh-signed-in", issued_at=int(time.time())
                )
            )
        with real_lock(namespace, wait=wait, shared=shared):
            yield

    monkeypatch.setattr(auth_client, "_refresh_lock", lock)
    assert client.access_token(check_session=True) == "checked-new"
    assert client._load()["refresh_token"] == "refresh-signed-in"


def test_ai_spend_stops_reading_a_body_that_outlasts_the_timeout(monkeypatch):
    class Drip(httpx.SyncByteStream):
        def __iter__(self):
            for _ in range(20):
                time.sleep(0.05)
                yield b" "

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(lambda r: httpx.Response(200, stream=Drip())),
            **kwargs,
        ),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        client.ai_spend(timeout=0.3)
    assert time.monotonic() - started < 0.8


def test_ai_spend_returns_at_the_deadline_while_a_request_hangs(monkeypatch):
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda r: time.sleep(2) or httpx.Response(200)
            ),
            **kwargs,
        ),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        client.ai_spend(timeout=0.3)
    assert time.monotonic() - started < 0.8


def test_ai_spend_decodes_a_compressed_body_once(monkeypatch):
    body = gzip.compress(json.dumps({"total_cost_usd": "1"}).encode())
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda r: httpx.Response(
                    200, headers={"content-encoding": "gzip"}, content=body
                )
            ),
            **kwargs,
        ),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    assert client.ai_spend().json() == {"total_cost_usd": "1"}


def test_ai_spend_never_serves_the_cache_past_a_rejected_sign_in(monkeypatch):
    _run_ai_spend(monkeypatch, [httpx.Response(200, json={"total_cost_usd": "1"})])
    path = _ai_spend_cache()
    path.write_text(json.dumps({**json.loads(path.read_text()), "fetched_at": "2020"}))
    for reply in (
        httpx.Response(401),
        httpx.Response(403, json={"code": "RAMP_ACCESS_REVOKED"}),
        ApiError(401, "unauthorized"),
        RampCLIError("signed out", code=4),
    ):
        result, _ = _run_ai_spend(monkeypatch, [reply])
        assert result.exception.code == EXIT_AUTH_REQUIRED


@pytest.mark.parametrize(
    ("args", "params", "path", "echo"),
    [
        ([], {}, "", {}),
        (["--by", "product"], {}, "", {}),
        (
            ["--by", "model"],
            {"group_by": "model"},
            "",
            {"group_by": "model"},
        ),
        (
            ["--by", "provider", "--start", "2026-10-01"],
            {"start_date": "2026-10-01", "group_by": "provider"},
            "",
            {"group_by": "provider"},
        ),
        (
            ["--model", "gpt-6", "--model", "claude-opus-5-5", "--model", "gpt-6"],
            {"model_keys": ["claude-opus-5-5", "gpt-6"]},
            "",
            {
                "group_by": "product_or_api_key",
                "model_keys": ["claude-opus-5-5", "gpt-6"],
            },
        ),
        (
            ["--by", "model", "--model", "bedrock"],
            {"group_by": "model", "model_keys": ["bedrock"]},
            "",
            {"group_by": "model", "model_keys": ["bedrock"]},
        ),
        (
            ["--tag", "repo"],
            {"tag_key": "repo", "rollup": "daily"},
            "/tags/breakdown",
            {"tag_key": "repo"},
        ),
        (
            [
                *("--tag", "repo", "--rollup", "weekly"),
                *("--tag-filter", "harness:codex", "--tag-filter", "env:"),
            ],
            {
                "tag_key": "repo",
                "rollup": "weekly",
                "tag_filters": ["env:", "harness:codex"],
            },
            "/tags/breakdown",
            {"tag_key": "repo", "tag_filters": ["env:", "harness:codex"]},
        ),
        (
            ["--tag", "repo", "--tag-filter", "url:https://x"],
            {"tag_key": "repo", "rollup": "daily", "tag_filters": ["url:https://x"]},
            "/tags/breakdown",
            {"tag_key": "repo", "tag_filters": ["url:https://x"]},
        ),
        (["--tag-keys"], {}, "/tags/keys", {}),
    ],
)
def test_ai_spend_options_pick_the_request_and_echo_it(
    monkeypatch, args, params, path, echo
):
    body = {"total_cost_usd": "3", "series": []}
    result, calls = _run_ai_spend(monkeypatch, [httpx.Response(200, json=body)], *args)
    assert result.exit_code == 0, result.output
    ((_ns, sent, sent_path),) = calls
    assert (sent or {}) == params and sent_path == path
    data = json.loads(result.output)
    assert {k: data[k] for k in echo} == echo
    for name in {"group_by", "model_keys", "tag_filters"} - set(echo):
        assert name not in data
    assert data["available"] is True and data["total_cost_usd"] == "3"


def test_ai_spend_caches_each_variant_apart_and_keeps_the_default_file(monkeypatch):
    replies = [httpx.Response(200, json={"total_cost_usd": "1"})]
    variants = [
        [],
        ["--by", "model"],
        ["--by", "provider"],
        ["--model", "a"],
        ["--model", "a", "--model", "b"],
        ["--model", "b", "--model", "a"],  # same models, same entry
        ["--by", "model", "--model", "a"],
        ["--tag", "repo"],
        ["--tag", "repo", "--rollup", "weekly"],
        ["--tag", "repo", "--tag-filter", "a:1"],
        ["--tag", "repo", "--tag-filter", "a:1", "--tag-filter", "b:2"],
        ["--tag", "repo", "--tag-filter", "b:2", "--tag-filter", "a:1"],
        ["--tag", "harness"],
        ["--tag-keys"],
        ["--tag-keys", "--start", "2026-10-01"],
        ["--by", "product"],  # the default read
    ]
    namespaces = set()
    for args in variants:
        _, calls = _run_ai_spend(monkeypatch, replies, *args)
        namespaces.update(namespace for namespace, *_ in calls)
        _run_ai_spend(monkeypatch, replies, *args)  # served from its own cache
    files = list((settings.config_dir() / "router-users").glob("ai-spend-*.json"))
    assert len(files) == len(variants) - 3
    # The default read still uses the file name #947 gave it.
    (namespace,) = namespaces
    digest = hashlib.sha256(f"{namespace}\nowner".encode()).hexdigest()[:32]
    default = settings.config_dir() / "router-users" / f"ai-spend-{digest}.json"
    assert default in files
    assert "group_by" not in json.loads(default.read_text())


def test_ai_spend_serves_only_the_same_variants_stale_copy(monkeypatch):
    def age(path):
        cached = json.loads(path.read_text())
        path.write_text(
            json.dumps({**cached, "fetched_at": "2020-01-01T00:00:00+00:00"})
        )

    _run_ai_spend(monkeypatch, [httpx.Response(200, json={"total_cost_usd": "1"})])
    age(_ai_spend_cache())
    # No copy of its own: the default read's is never served for --by model.
    result, _ = _run_ai_spend(monkeypatch, [httpx.Response(503)], "--by", "model")
    assert result.exit_code != 0
    assert "AI spend by model is unavailable" in str(result.exception)
    _run_ai_spend(
        monkeypatch,
        [httpx.Response(200, json={"total_cost_usd": "2"})],
        "--tag",
        "repo",
        "--max-age",
        "120",
    )
    (path,) = [
        p
        for p in (settings.config_dir() / "router-users").glob("ai-spend-*.json")
        if json.loads(p.read_text()).get("tag_key") == "repo"
    ]
    age(path)
    result, _ = _run_ai_spend(monkeypatch, [httpx.Response(503)], "--tag", "repo")
    data = json.loads(result.output)
    assert data["stale"] is True and data["total_cost_usd"] == "2"
    assert data["tag_key"] == "repo"


@pytest.mark.parametrize(
    ("args", "reply", "reason"),
    [
        (["--by", "model"], (400, {"error": "invalid_request"}), "unsupported"),
        (["--model", "a"], (400, {"error": "invalid_request"}), "unsupported"),
        (["--tag", "repo"], (400, {"error": "invalid_request"}), "unsupported"),
        (["--tag", "repo"], (404, {"error": "not_found"}), "unsupported"),
        (["--tag-keys"], (404, {"error": "not_found"}), "unsupported"),
        # An older Core rejects the field it doesn't know.
        (
            ["--model", "a"],
            (400, {"error": "Extra inputs are not permitted: model_keys"}),
            "unsupported",
        ),
        ([], (403, {"error": "feature_unavailable"}), "feature_disabled"),
        (
            ["--by", "provider"],
            (403, {"error": "feature_unavailable"}),
            "feature_disabled",
        ),
        (["--tag-keys"], (403, {"error": "feature_unavailable"}), "feature_disabled"),
        ([], (403, {"error": "access_denied"}), "access_denied"),
        (["--tag", "repo"], (403, {"error": "access_denied"}), "access_denied"),
        ([], (404, {"error": "not_found"}), "unavailable"),
        (["--by", "model"], (404, {"error": "not_found"}), "unavailable"),
    ],
)
def test_ai_spend_maps_what_router_cannot_answer_to_a_reason(
    monkeypatch, args, reply, reason
):
    status, body = reply
    result, calls = _run_ai_spend(
        monkeypatch, [httpx.Response(status, json=body)], *args
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert set(data) == {"available", "reason", "fetched_at", "stale"}
    assert data["available"] is False and data["stale"] is False
    assert data["reason"] == reason
    # Remembered for --max-age like any read, under its own variant.
    again, _ = _run_ai_spend(monkeypatch, [httpx.Response(200, json={})], *args)
    assert json.loads(again.output) == data


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(400, json={"error": "invalid_request"}),
        httpx.Response(400, json={"error": "bad date"}),
    ],
)
def test_ai_spend_default_read_keeps_treating_a_400_as_a_failure(monkeypatch, reply):
    result, _ = _run_ai_spend(monkeypatch, [reply])
    assert result.exit_code != 0
    assert "AI spend is unavailable" in str(result.exception)


def test_ai_spend_grouped_read_with_an_unrelated_400_is_a_failure(monkeypatch):
    reply = httpx.Response(400, json={"error": "start_date is after end_date"})
    result, _ = _run_ai_spend(monkeypatch, [reply], "--by", "model")
    assert result.exit_code != 0


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--tag", "a", "--tag-keys"], "--tag and --tag-keys"),
        (["--tag", "a", "--by", "model"], "--tag can't be used with --by"),
        (["--tag", "a", "--by", "product"], "--tag can't be used with --by"),
        (["--tag", "a", "--model", "x"], "--tag can't be used with --by"),
        (["--tag-keys", "--by", "provider"], "--tag-keys can't be used with"),
        (["--tag-keys", "--model", "x"], "--tag-keys can't be used with"),
        (["--tag-filter", "a:b"], "--tag-filter needs --tag"),
        (["--rollup", "weekly"], "--rollup needs --tag"),
        (["--tag-keys", "--rollup", "weekly"], "--rollup needs --tag"),
        (["--tag", "a", "--rollup", "all"], "rollup"),
        (["--tag", "a:b"], "without ':'"),
        (["--tag", ""], "1 to 128"),
        (["--tag", "a", "--tag-filter", "nocolon"], "KEY:VALUE"),
        (["--tag", "a", "--tag-filter", ":value"], "KEY:VALUE"),
        (["--model", "bad key"], "isn't a model key"),
        (["--model", "x" * 129], "isn't a model key"),
        ([arg for i in range(51) for arg in ("--model", f"m{i}")], "at most 50"),
        (["--by", "harness"], "--by"),
    ],
)
def test_ai_spend_rejects_conflicting_or_malformed_options(monkeypatch, args, message):
    result, calls = _run_ai_spend(monkeypatch, [httpx.Response(200, json={})], *args)
    assert result.exit_code == 2
    assert message in result.output
    assert calls == []


def test_ai_spend_sends_repeated_params_to_the_tag_route(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return httpx.Response(200, json={"tag_key": "repo"})

    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    params = {"tag_key": "repo", "tag_filters": ["a:1", "b:"], "rollup": "daily"}
    assert client.ai_spend(5, params, "/tags/breakdown").json() == {"tag_key": "repo"}
    (request,) = requests
    assert request.url.path == "/api/auth/ramp/ai-spend/tags/breakdown"
    assert request.url.params.get_list("tag_filters") == ["a:1", "b:"]
    assert request.headers["authorization"] == "Bearer refresh-old"


@pytest.mark.parametrize(
    ("params", "path"),
    [
        ({"group_by": "model"}, ""),
        ({"tag_key": "repo"}, "/tags/breakdown"),
        ({}, "/tags/keys"),
    ],
)
def test_ai_spend_variants_return_at_the_deadline(monkeypatch, params, path):
    real_client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: real_client(
            transport=httpx.MockTransport(
                lambda r: time.sleep(2) or httpx.Response(200)
            ),
            **kwargs,
        ),
    )
    client = RouterUserClient("http://localhost:3080", no_input=True)
    client._save(credentials(issued_at=int(time.time())))
    started = time.monotonic()
    with pytest.raises(httpx.TimeoutException):
        client.ai_spend(0.3, params, path)
    assert time.monotonic() - started < 0.8


def test_ai_spend_variant_timeout_without_a_cache_fails(monkeypatch):
    reply = httpx.TimeoutException("AI spend timed out.")
    result, _ = _run_ai_spend(monkeypatch, [reply], "--tag-keys", "--timeout", "1")
    assert result.exit_code != 0
    assert "AI spend tag keys is unavailable" in str(result.exception)


def test_ai_spend_human_output_per_variant(monkeypatch):
    by_model = {
        "start_date": "2026-10-15",
        "end_date": "2026-11-13",
        "total_cost_usd": 3,
        "series": [
            {"display_label": "Ramp · small", "total_cost_usd": 1},
            {"display_label": "Ramp · big", "total_cost_usd": 2},
        ],
    }
    result, _ = _run_ai_spend(
        monkeypatch, [httpx.Response(200, json=by_model)], "--by", "model", human=True
    )
    assert "AI spend by model" in result.output and "$3.00" in result.output
    assert result.output.index("Ramp · big") < result.output.index("Ramp · small")
    tag = {
        "tag_key": "repo",
        "total_cost_usd": 2,
        "series": [
            {"tag_value": "ramp/a", "total_cost_usd": 1, "total_input_tokens": 5},
            {"tag_value": None, "total_cost_usd": 1, "total_output_tokens": 7},
        ],
    }
    result, _ = _run_ai_spend(
        monkeypatch, [httpx.Response(200, json=tag)], "--tag", "repo", human=True
    )
    assert "ramp/a" in result.output and "Untagged" in result.output
    keys = {"tag_keys": ["harness", "repo"]}
    result, _ = _run_ai_spend(
        monkeypatch, [httpx.Response(200, json=keys)], "--tag-keys", human=True
    )
    assert "harness, repo" in result.output
    result, _ = _run_ai_spend(
        monkeypatch,
        [httpx.Response(400, json={"error": "invalid_request"})],
        "--by",
        "provider",
        human=True,
    )
    assert result.output.strip() == (
        "AI spend by provider is unavailable: this Router doesn't support it yet."
    )


@pytest.mark.parametrize("args", [[], ["--by", "model"], ["--tag-keys"]])
def test_ai_spend_reuses_an_unavailable_record_for_at_most_five_minutes(
    monkeypatch, args
):
    denied = [httpx.Response(403, json={"error": "feature_unavailable"})]
    fresh = [httpx.Response(200, json={"total_cost_usd": "1"})]
    _run_ai_spend(monkeypatch, denied, *args)
    path = _ai_spend_cache()
    unavailable = json.loads(path.read_text())
    assert unavailable["available"] is False

    def put(record, seconds):
        then = datetime.now(timezone.utc) - timedelta(seconds=seconds)
        path.write_text(json.dumps({**record, "fetched_at": then.isoformat()}))

    # Within five minutes it is reused, unless a smaller --max-age has passed.
    put(unavailable, 250)
    result, calls = _run_ai_spend(monkeypatch, fresh, *args, "--max-age", "3600")
    assert calls == [] and json.loads(result.output)["available"] is False
    put(unavailable, 250)
    _, calls = _run_ai_spend(monkeypatch, fresh, *args, "--max-age", "200")
    assert len(calls) == 1
    # Past five minutes Router is asked again, even with a larger --max-age.
    put(unavailable, 301)
    result, calls = _run_ai_spend(monkeypatch, fresh, *args, "--max-age", "3600")
    assert len(calls) == 1 and json.loads(result.output)["available"] is True
    # An available record still lasts the whole --max-age.
    put(json.loads(path.read_text()), 301)
    _, calls = _run_ai_spend(monkeypatch, fresh, *args, "--max-age", "3600")
    assert calls == []


def test_ai_spend_tag_table_tells_untagged_from_an_empty_value(monkeypatch):
    tag = {
        "tag_key": "repo",
        "total_cost_usd": 6,
        "series": [
            {"tag_value": None, "total_cost_usd": 3},
            {"tag_value": "", "total_cost_usd": 2},
            {"tag_value": "ramp/a", "tag_label": "Router app", "total_cost_usd": 1},
        ],
    }
    result, _ = _run_ai_spend(
        monkeypatch, [httpx.Response(200, json=tag)], "--tag", "repo", human=True
    )
    rows = result.output.splitlines()
    assert sum("Untagged" in row for row in rows) == 1
    assert sum("(empty)" in row for row in rows) == 1
    assert "Router app" in result.output
    assert next(r for r in rows if "Untagged" in r).endswith("$3.00")
    assert next(r for r in rows if "(empty)" in r).endswith("$2.00")
