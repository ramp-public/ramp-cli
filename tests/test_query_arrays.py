"""Wire format of generated OpenAPI form-style query arrays."""

import json
from urllib.parse import parse_qs, urlsplit

import pytest
from click.testing import CliRunner

from ramp_cli.client.transport import AuthenticatedRampTransport
from ramp_cli.config.constants import append_query_params
from ramp_cli.tools import commands
from ramp_cli.tools.parser import parse_spec_dict


def _command(**options):
    parameter = {
        "name": "providers",
        "in": "query",
        "schema": {"type": "array", "items": {"type": "string"}},
        **options,
    }
    operation = {"operationId": "usage", "parameters": [parameter]}
    (tool,) = parse_spec_dict({"paths": {"/usage": {"get": operation}}})
    return commands.build_tool_command(tool)


def _invoke(command, args):
    return CliRunner().invoke(
        command,
        args,
        obj={
            "env": "production",
            "format": "json",
            "config_format": "json",
            "agent_mode": True,
        },
    )


@pytest.mark.parametrize("as_json", [True, False])
@pytest.mark.parametrize(
    "options, expected",
    [
        ({"style": "form", "explode": False}, ["A+B,R&D / α,A+B"]),
        ({"style": "form", "explode": True}, ["A+B", "R&D / α", "A+B"]),
        ({}, ["A+B", "R&D / α", "A+B"]),
    ],
)
def test_array_preview_matches_transport(monkeypatch, options, expected, as_json):
    urls = []

    def capture(self, method, url, **kwargs):
        urls.append(url)
        return b'{"data":[]}'

    monkeypatch.setattr(AuthenticatedRampTransport, "request", capture)
    monkeypatch.setattr(commands, "maybe_sync", lambda *a, **kw: None)
    monkeypatch.setattr(
        commands, "_sync_tool_for_json_validation", lambda env, tool: tool
    )
    items = ["A+B", "R&D / α", "A+B"]
    args = (
        ["--json", json.dumps({"providers": items})]
        if as_json
        else ["--providers", json.dumps(items)]
    )
    cmd = _command(**options)
    preview = _invoke(cmd, [*args, "--dry_run"])
    assert preview.exit_code == 0, preview.output
    assert urls == []
    result = _invoke(cmd, args)
    assert result.exit_code == 0, result.output
    assert urls == [json.loads(preview.output)["data"][0]["url"]]
    assert parse_qs(urlsplit(urls[0]).query) == {"providers": expected}


@pytest.mark.parametrize(
    "value", [None, "abc", [None], [{}], [["nested"]], [""], ["A,B"], []]
)
def test_invalid_required_filter_is_not_sent(value):
    result = _invoke(
        _command(required=True, explode=False),
        ["--providers", json.dumps(value), "--dry_run"],
    )
    assert result.exit_code == 2
    assert "providers" in result.output


def test_repeated_values_preserve_existing_query_and_fragment():
    assert (
        append_query_params(
            "/usage?x=&x=2#rows",
            {"providers": ["001", "A,B"], "start": "a+b", "empty": []},
        )
        == "/usage?x=&x=2&providers=001&providers=A%2CB&start=a%2Bb#rows"
    )


def test_next_page_retains_mixed_filters_and_does_not_touch_body():
    def parameter(name, **options):
        return {
            "name": name,
            "in": "query",
            "schema": {"type": "array", "items": {"type": "string"}},
            **options,
        }

    op = {
        "operationId": "lookup",
        "parameters": [
            parameter("providers", explode=False),
            parameter("ids"),
            {"name": "start", "in": "query", "schema": {"type": "string"}},
        ],
    }
    (tool,) = parse_spec_dict({"paths": {"/lookup": {"post": op}}})
    body = {"tags": ["A", "B"]}
    req = commands._prepare_request(
        tool, {"providers": ["a", "b"], "ids": ["001", "002"]}, body, mode="agent"
    )
    page = commands._with_request_value(tool, req, "start", "+next")
    assert parse_qs(urlsplit(append_query_params(page.path, page.query)).query) == {
        "providers": ["a,b"],
        "ids": ["001", "002"],
        "start": ["+next"],
    }
    assert "start" not in req.query
    assert page.body == {"tags": ["A", "B"]}


def test_empty_optional_array_omits_parameter():
    result = _invoke(_command(), ["--providers", "[]", "--dry_run"])
    assert result.exit_code == 0, result.output
    assert not urlsplit(json.loads(result.output)["data"][0]["url"]).query


def test_exploded_filter_preserves_commas_inside_items():
    result = _invoke(_command(), ["--providers", '["A,B", "C"]', "--dry_run"])
    assert result.exit_code == 0, result.output
    url = json.loads(result.output)["data"][0]["url"]
    assert parse_qs(urlsplit(url).query) == {"providers": ["A,B", "C"]}
