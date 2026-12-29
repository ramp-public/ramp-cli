"""Application attribution contract with synthetic refs and entirely stubbed I/O."""

from __future__ import annotations

import json
import sys
from uuid import UUID

import httpx
import pytest
from click.testing import CliRunner

from ramp_cli.auth.store import TokenState
from ramp_cli.errors import EXIT_RUNTIME
from ramp_cli.main import cli, main

REF = "ar1_" + "0123456789ABCDEFGHJKMNPQRSTVWXYZ"[:26]
OTHER_REF = "ar1_" + "Z" * 26
HEADER = "X-Ramp-Application-Attempt-Id"


@pytest.fixture
def transport(monkeypatch):
    """Use the real client/transport, but never live HTTP, credentials or invites."""
    requests = []
    statuses = []
    real_client = httpx.Client

    def handle(request):
        if request.url.path.endswith("/challenge"):
            return httpx.Response(404)
        requests.append(request)
        status = statuses.pop(0) if statuses else 202
        return httpx.Response(status, content=b"{}")

    def deny(*args, **kwargs):
        pytest.fail("unexpected authentication, callback, invitation or live HTTP")

    monkeypatch.delenv("RAMP_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr("ramp_cli.main.maybe_sync", lambda *a, **kw: None)
    monkeypatch.setattr("ramp_cli.tools.commands.maybe_sync", lambda *a, **kw: None)
    monkeypatch.setattr("ramp_cli.main.check_for_update", lambda: None)
    monkeypatch.setattr("ramp_cli.commands.applications.application_signup_token", deny)
    # An empty explicit token makes the transport exercise the stubbed token
    # store below, including its existing 401 refresh-and-replay path.
    monkeypatch.setattr(
        "ramp_cli.commands.applications._application_create_access_token",
        lambda env: "",
    )
    monkeypatch.setattr("ramp_cli.commands.applications.start_pkce_callback", deny)
    monkeypatch.setattr(
        "ramp_cli.commands.applications.exchange_pkce_callback_code", deny
    )
    monkeypatch.setattr("ramp_cli.commands.applications._save_token_response", deny)
    monkeypatch.setattr("ramp_cli.client.transport.extra_auth_headers", lambda env: {})
    monkeypatch.setattr(
        "ramp_cli.client.transport.missing_required_environment_auth", lambda env: False
    )
    monkeypatch.setattr(
        "ramp_cli.client.transport.store.get_token_state",
        lambda *a, **kw: TokenState(access_token="synthetic-access"),
    )
    monkeypatch.setattr(
        "ramp_cli.client.transport.try_refresh", lambda *a, **kw: "synthetic-refreshed"
    )
    monkeypatch.setattr("httpx.HTTPTransport.handle_request", deny)
    monkeypatch.setattr(
        "ramp_cli.client.transport.httpx.Client",
        lambda **kw: real_client(transport=httpx.MockTransport(handle)),
    )
    return requests, statuses


def invoke(body=None, *args, root=()):
    return CliRunner().invoke(
        cli,
        [
            "--env",
            "sandbox",
            *root,
            "applications",
            "create",
            "--json",
            json.dumps({} if body is None else body),
            *args,
        ],
    )


def attempt_id(request):
    value = request.headers[HEADER]
    assert str(UUID(value)) == value
    assert UUID(value).version == 4
    return value


@pytest.mark.parametrize("status", [202, 400, 422])
def test_supplied_ref_reaches_success_and_rejection(
    transport, status, monkeypatch, capsys
):
    requests, statuses = transport
    statuses.append(status)
    body = {"applicant": {"email": "synthetic@example.invalid"}}
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ramp",
            "--env",
            "sandbox",
            "applications",
            "create",
            "--json",
            json.dumps(body),
            "--attribution-ref",
            REF,
        ],
    )
    if status == 202:
        main()
    else:
        with pytest.raises(SystemExit) as exc:
            main()
        assert exc.value.code == EXIT_RUNTIME
    output = capsys.readouterr()
    assert len(requests) == 1
    assert json.loads(requests[0].content) == {
        **body,
        "lead_referral_partner_code": REF,
        "lead_referral_partner_channel": "cli",
    }
    attempt_id(requests[0])
    assert "synthetic@example.invalid" not in output.out + output.err
    assert REF not in output.out + output.err


@pytest.mark.parametrize(
    "ref",
    [
        "",
        "ar1_",
        "ar1_" + "0" * 25,
        "ar1_" + "0" * 27,
        "AR1_" + "0" * 26,
        "ar1_" + "a" * 26,
        *["ar1_" + c + "0" * 25 for c in "ILOU-_ é"],
        REF + "\n",
        " " + REF,
    ],
)
def test_invalid_ref_is_local_usage_error(transport, ref):
    requests, _ = transport
    result = invoke({}, "--attribution-ref", ref)
    assert result.exit_code == 2
    assert "Invalid value for '--attribution-ref'" in result.output
    assert "26 uppercase Crockford Base32" in result.output
    assert requests == []


def test_missing_option_value_is_local_error(transport):
    result = invoke({}, "--attribution-ref")
    assert result.exit_code == 2
    assert "requires an argument" in result.output
    assert transport[0] == []


@pytest.mark.parametrize("second", [REF, OTHER_REF])
def test_repeated_option_is_refused(transport, second):
    result = invoke({}, "--attribution-ref", REF, "--attribution-ref", second)
    assert result.exit_code == 2
    assert "must be supplied at most once" in result.output
    assert transport[0] == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("lead_referral_partner_code", OTHER_REF),
        ("lead_referral_partner_code", "synthetic-partner"),
        ("lead_referral_partner_channel", "web"),
        ("lead_referral_attribution_ref", OTHER_REF),
        *[
            (field, value)
            for field in (
                "lead_referral_partner_code",
                "lead_referral_partner_channel",
                "lead_referral_attribution_ref",
            )
            for value in (None, "", False, {}, [])
        ],
    ],
)
def test_conflicting_explicit_attribution_is_refused(transport, field, value):
    result = invoke({field: value}, "--attribution-ref", REF)
    assert result.exit_code == 2
    assert f"conflicts with explicit JSON field '{field}'" in result.output
    assert "Remove --attribution-ref" in result.output
    assert REF not in result.output
    assert OTHER_REF not in result.output
    assert transport[0] == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"lead_referral_partner_code": REF},
        {"lead_referral_partner_channel": "cli"},
        {"lead_referral_attribution_ref": REF},
        {
            "lead_referral_partner_code": REF,
            "lead_referral_partner_channel": "cli",
            "lead_referral_attribution_ref": REF,
        },
    ],
)
def test_matching_explicit_values_are_preserved(transport, body):
    result = invoke(body, "--attribution-ref", REF)
    assert result.exit_code == 0, result.output
    assert json.loads(transport[0][0].content) == {
        **body,
        "lead_referral_partner_code": REF,
        "lead_referral_partner_channel": "cli",
    }


@pytest.mark.parametrize(
    "body",
    [
        {},
        {
            "lead_referral_partner_code": "synthetic-partner",
            "lead_referral_partner_channel": "partner",
            "lead_referral_attribution_ref": OTHER_REF,
        },
        {"lead_referral_partner_code": None, "lead_referral_partner_channel": ""},
    ],
)
def test_no_flag_does_not_inject_or_validate_raw_json(transport, body):
    result = invoke(body)
    assert result.exit_code == 0, result.output
    assert json.loads(transport[0][0].content) == body
    attempt_id(transport[0][0])


def test_new_invocations_and_isolated_contexts_do_not_inherit_refs(
    transport, monkeypatch, tmp_path
):
    requests, _ = transport
    # Unsupported ambient sources must never become attribution inputs.
    monkeypatch.setenv("RAMP_ATTRIBUTION_REF", REF)
    monkeypatch.setenv("RAMP_APPLICATIONS_CREATE_ATTRIBUTION_REF", OTHER_REF)
    assert invoke({}, "--attribution-ref", REF).exit_code == 0
    assert invoke({}).exit_code == 0
    monkeypatch.setenv("HOME", str(tmp_path / "other-user"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "other-config"))
    assert (
        invoke(
            {}, "--attribution-ref", OTHER_REF, root=("--profile", "agent")
        ).exit_code
        == 0
    )
    assert invoke({}, root=("--profile", "human")).exit_code == 0
    bodies = [json.loads(request.content) for request in requests]
    assert bodies == [
        {"lead_referral_partner_code": REF, "lead_referral_partner_channel": "cli"},
        {},
        {
            "lead_referral_partner_code": OTHER_REF,
            "lead_referral_partner_channel": "cli",
        },
        {},
    ]
    assert len({attempt_id(request) for request in requests}) == 4


def test_auth_refresh_retry_reuses_attempt_id_and_exact_body(transport):
    requests, statuses = transport
    statuses.extend([401, 202])
    result = invoke({}, "--attribution-ref", REF)
    assert result.exit_code == 0, result.output
    assert len(requests) == 2
    assert attempt_id(requests[0]) == attempt_id(requests[1])
    assert requests[0].content == requests[1].content
    assert requests[0].headers["Authorization"] == "Bearer synthetic-access"
    assert requests[1].headers["Authorization"] == "Bearer synthetic-refreshed"
    assert invoke({}, "--attribution-ref", REF).exit_code == 0
    assert attempt_id(requests[2]) != attempt_id(requests[0])


@pytest.mark.parametrize("ref", [None, REF])
def test_dry_run_never_constructs_client_or_authenticates(transport, monkeypatch, ref):
    def deny(*args, **kwargs):
        pytest.fail("dry-run must not construct a client or read credentials")

    monkeypatch.setattr("ramp_cli.commands.applications.RampClient", deny)
    monkeypatch.setattr(
        "ramp_cli.commands.applications._application_create_access_token", deny
    )
    args = ("--attribution-ref", ref) if ref else ()
    results = [invoke({}, "--dry_run", *args, root=("--agent",)) for _ in range(2)]
    for result in results:
        assert result.exit_code == 0, result.output
    payloads = [json.loads(result.output)["data"][0] for result in results]
    assert payloads[0]["body"] == (
        {"lead_referral_partner_code": ref, "lead_referral_partner_channel": "cli"}
        if ref
        else {}
    )
    ids = [payload["headers"][HEADER] for payload in payloads]
    assert all(UUID(value).version == 4 for value in ids)
    assert ids[0] != ids[1]
    assert transport[0] == []


def test_attribution_option_is_create_only(transport):
    result = CliRunner().invoke(
        cli, ["applications", "progress", "--attribution-ref", REF]
    )
    assert result.exit_code == 2
    assert "No such option '--attribution-ref'" in result.output
    assert transport[0] == []
