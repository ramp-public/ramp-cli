"""Tests for pagination extraction in agent mode."""

from __future__ import annotations

import json
import sys
from unittest.mock import MagicMock

import httpx
import pytest
from click.testing import CliRunner

from ramp_cli.errors import ApiError, AuthRequiredError
from ramp_cli.main import cli, main
from ramp_cli.tools.commands import _extract_pagination
from ramp_cli.tools.registry import reload


class TestExtractPagination:
    @pytest.mark.parametrize(
        "data,expected",
        [
            pytest.param(
                {"transactions": [], "next_page_cursor": "tok_abc"},
                {"next_cursor": "tok_abc"},
                id="next_page_cursor",
            ),
            pytest.param(
                {"bills": [], "page_cursor": "cur_123"},
                {"next_cursor": "cur_123"},
                id="page_cursor",
            ),
            pytest.param(
                {"items": [], "cursor": "c_999"},
                {"next_cursor": "c_999"},
                id="cursor",
            ),
            pytest.param(
                {"items": [], "next": "n_456"},
                {"next_cursor": "n_456"},
                id="next",
            ),
            pytest.param(
                {"data": [], "page": {"next": "https://api.ramp.com/things?start=2"}},
                {"next_cursor": "https://api.ramp.com/things?start=2"},
                id="nested_page_next",
            ),
            pytest.param(
                {"transactions": [], "total_count": 5},
                None,
                id="no_cursor_field",
            ),
            pytest.param(
                {"transactions": [], "next_page_cursor": None},
                None,
                id="cursor_is_none_means_last_page",
            ),
            pytest.param(
                "not a dict",
                None,
                id="non_dict_response",
            ),
            pytest.param(
                None,
                None,
                id="none_response",
            ),
        ],
    )
    def test_extract_pagination(self, data, expected):
        assert _extract_pagination(data) == expected

    def test_extracts_declared_cursor_from_next_page_url(self):
        data = {
            "data": [],
            "page": {
                "next": "https://api.ramp.com/things?page_size=2&start=entity%2F2"
            },
        }

        assert _extract_pagination(data, cursor_param="start") == {
            "next_cursor": "entity/2"
        }


def test_users_list_exposes_next_page_in_agent_envelope(monkeypatch):
    reload("production")
    monkeypatch.setattr("ramp_cli.main.maybe_sync", lambda env: None)
    monkeypatch.setattr("ramp_cli.tools.commands.maybe_sync", lambda env: None)
    monkeypatch.setattr(
        "ramp_cli.client.api.RampClient.post",
        MagicMock(return_value=b'{"users":[{"id":"u1"}],"next_page":"users-2"}'),
    )

    result = CliRunner().invoke(
        cli, ["--agent", "users", "list", "--rationale", "Look up users"]
    )

    assert result.exit_code == 0
    envelope = json.loads(result.output)
    assert envelope["data"][0]["next_page"] == "users-2"
    assert envelope["pagination"] == {"next_cursor": "users-2"}


@pytest.fixture
def collection_client(monkeypatch):
    monkeypatch.setattr("ramp_cli.main.maybe_sync", lambda *a, **kw: None)
    monkeypatch.setattr("ramp_cli.tools.commands.maybe_sync", lambda *a, **kw: None)
    reload("production")
    client = MagicMock()
    monkeypatch.setattr("ramp_cli.tools.commands.RampClient", lambda *a, **kw: client)
    return client


def users_collect(*args):
    return CliRunner().invoke(
        cli, ["--agent", "users", "list", "--rationale", "Lookup", *args]
    )


def test_collect_users_preserves_request_and_full_pages(collection_client):
    pages = [
        {"users": [{"id": "u1"}], "next_page": "two", "metadata": 1},
        {"users": [{"id": "u2"}], "next_page": "three"},
    ]
    collection_client.post.side_effect = [json.dumps(p).encode() for p in pages]
    result = users_collect(
        "--max-pages",
        "2",
        "--name_search",
        "Ada",
        "--page_size",
        "7",
        "--department_ids",
        '["d1"]',
    )
    assert result.exit_code == 0, result.output
    output = json.loads(result.output)
    assert output["data"] == pages
    assert output["pagination"] == {"next_cursor": "three"}
    bodies = [
        json.loads(call.args[1]) for call in collection_client.post.call_args_list
    ]
    assert len(bodies) == 2
    assert bodies[0]["page_size"] == 7
    assert bodies[0]["name_search"] == "Ada"
    assert bodies[0]["department_ids"] == ["d1"]
    assert bodies[1] == {**bodies[0], "page_cursor": "two"}
    assert "max_pages" not in bodies[0]


@pytest.mark.parametrize("token", [None, "", "missing"])
def test_collection_exhaustion(collection_client, token):
    page = {"users": []}
    if token != "missing":
        page["next_page"] = token
    collection_client.post.return_value = json.dumps(page).encode()
    result = users_collect("--max-pages", "2")
    assert result.exit_code == 0
    assert json.loads(result.output)["pagination"] is None
    assert collection_client.post.call_count == 1


def test_limit_one_and_default_are_unchanged(collection_client):
    collection_client.post.return_value = b'{"users":[],"next_page":"two"}'
    default = users_collect()
    limited = users_collect("--max-pages", "1")
    assert default.exit_code == limited.exit_code == 0
    assert default.output == limited.output
    assert collection_client.post.call_count == 2


@pytest.mark.parametrize(
    "tokens,start,limit,count",
    [(["x", "x"], None, 2, 2), (["x", "y", "x"], None, 8, 3), (["x"], "x", 1, 1)],
)
def test_repeated_continuations(collection_client, tokens, start, limit, count):
    collection_client.post.side_effect = [
        json.dumps({"users": [], "next_page": t}).encode() for t in tokens
    ]
    args = ["--max-pages", str(limit)] + (["--page_cursor", start] if start else [])
    result = users_collect(*args)
    assert result.exit_code == 1
    output = json.loads(result.output)
    assert len(output["data"]) == count
    assert "Repeated" in output["error"]["message"]
    assert collection_client.post.call_count == count


def test_cursor_resume(collection_client):
    collection_client.post.return_value = b'{"users":[],"next_page":"next"}'
    result = users_collect(
        "--max-pages", "1", "--page_cursor", "resume", "--page_size", "3"
    )
    assert result.exit_code == 0
    body = json.loads(collection_client.post.call_args.args[1])
    assert body["page_cursor"] == "resume"
    assert body["page_size"] == 3


def test_integer_zero_cursor(collection_client):
    collection_client.post.side_effect = [
        b'{"next_page_cursor":0}',
        b'{"next_page_cursor":1}',
    ]
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "accounting",
            "category-options",
            "--json",
            '{"rationale":"Lookup","tracking_category_uuid":"cat"}',
            "--max-pages",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    body = json.loads(collection_client.post.call_args.args[1])
    assert type(body["next_page_cursor"]) is int
    assert body["next_page_cursor"] == 0
    assert json.loads(result.output)["pagination"] == {"next_cursor": 1}


def test_documents_follows_exact_url_and_resume(collection_client):
    url = "https://api.ramp.com/developer/v1/applications/documents?start=a%2Fb&tag=1&tag=2&extra=x%20y"
    page = {"data": [], "page": {"next": url}}
    collection_client.get.return_value = json.dumps(page).encode()
    collection_client.get_url.return_value = b'{"data":[],"page":{"next":null}}'
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "applications",
            "documents",
            "--page_size",
            "3",
            "--max-pages",
            "2",
        ],
    )
    assert result.exit_code == 0, result.output
    assert len(json.loads(result.output)["data"]) == 2
    assert collection_client.get.call_args.args[1]["page_size"] == "3"
    assert collection_client.get_url.call_args.args == (url,)
    assert (
        collection_client.get_url.call_args.kwargs["headers"]
        == collection_client.get.call_args.kwargs["headers"]
    )
    collection_client.reset_mock()
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "applications",
            "documents",
            "--resume-url",
            url,
            "--max-pages",
            "1",
        ],
    )
    assert result.exit_code == 0, result.output
    collection_client.get.assert_not_called()
    assert collection_client.get_url.call_args.args == (url,)


def test_url_limit_exposes_exact_continuation(collection_client):
    url = "https://api.ramp.com/developer/v1/applications/documents?start=a%2Fb&extra=1"
    collection_client.get.return_value = json.dumps({"page": {"next": url}}).encode()
    result = CliRunner().invoke(
        cli, ["--agent", "applications", "documents", "--max-pages", "1"]
    )
    assert json.loads(result.output)["pagination"] == {
        "next_cursor": "a/b",
        "next_url": url,
    }
    collection_client.get_url.assert_not_called()


@pytest.mark.parametrize(
    "failure,code,exit_code",
    [
        (ApiError(503, '{"message":"Unavailable"}'), 503, 1),
        (httpx.ConnectError("private transport details"), 1, 1),
        (AuthRequiredError("production"), 401, 4),
        (b"not json", 1, 1),
        (b"", 1, 1),
    ],
)
def test_partial_failure(collection_client, failure, code, exit_code):
    collection_client.post.side_effect = [b'{"users":[],"next_page":"retry"}', failure]
    result = users_collect("--max-pages", "3")
    assert result.exit_code == exit_code
    output = json.loads(result.output)
    assert output["data"] == [{"users": [], "next_page": "retry"}]
    assert output["pagination"] == {"next_cursor": "retry"}
    assert output["error"]["code"] == code
    assert "private transport" not in result.output
    assert collection_client.post.call_count == 2


@pytest.mark.parametrize("token", [False, 0, [], {}])
def test_invalid_continuation_retains_response(collection_client, token):
    page = {"users": [], "next_page": token}
    collection_client.post.return_value = json.dumps(page).encode()
    result = users_collect("--max-pages", "1")
    assert result.exit_code == 1
    assert json.loads(result.output)["data"] == [page]
    assert "Invalid pagination" in json.loads(result.output)["error"]["message"]


def test_unsafe_link_uses_real_validation(monkeypatch):
    monkeypatch.setattr("ramp_cli.main.maybe_sync", lambda *a, **kw: None)
    monkeypatch.setattr("ramp_cli.tools.commands.maybe_sync", lambda *a, **kw: None)
    reload("production")
    request = MagicMock(
        return_value=b'{"data":[],"page":{"next":"https://evil.example/steal"}}'
    )
    monkeypatch.setattr(
        "ramp_cli.client.transport.AuthenticatedRampTransport.request", request
    )
    result = CliRunner().invoke(
        cli, ["--agent", "applications", "documents", "--max-pages", "2"]
    )
    assert result.exit_code == 1
    assert len(json.loads(result.output)["data"]) == 1
    assert "error" in json.loads(result.output)
    assert request.call_count == 1


def test_partial_failure_main_emits_one_document(
    collection_client, monkeypatch, capsys
):
    collection_client.post.side_effect = [
        b'{"users":[],"next_page":"two"}',
        ApiError(500, "Failed"),
    ]
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ramp",
            "--agent",
            "users",
            "list",
            "--rationale",
            "Lookup",
            "--max-pages",
            "2",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    assert len(json.loads(capsys.readouterr().out)["data"]) == 1


@pytest.mark.parametrize("flags", [[], ["-o", "json"]])
def test_collection_resolved_json_modes(collection_client, flags):
    collection_client.post.return_value = b'{"users":[],"next_page":null}'
    result = CliRunner().invoke(cli, [*flags, "users", "list", "--max-pages", "1"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["data"] == [{"users": [], "next_page": None}]


def test_url_repeat_at_resume_limit(collection_client):
    url = "https://api.ramp.com/developer/v1/applications/documents?start=x"
    collection_client.get_url.return_value = json.dumps(
        {"page": {"next": url}}
    ).encode()
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "applications",
            "documents",
            "--max-pages",
            "1",
            "--resume-url",
            url,
        ],
    )
    assert result.exit_code == 1
    assert "Repeated" in json.loads(result.output)["error"]["message"]
    assert collection_client.get_url.call_count == 1


def test_first_failure_main_keeps_existing_error_envelope(
    collection_client, monkeypatch, capsys
):
    collection_client.post.side_effect = ApiError(500, "Failed")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "ramp",
            "--agent",
            "users",
            "list",
            "--rationale",
            "Lookup",
            "--max-pages",
            "2",
        ],
    )
    with pytest.raises(SystemExit) as exc:
        main()
    assert exc.value.code == 1
    output = json.loads(capsys.readouterr().out)
    assert output["data"] == []
    assert output["error"]["code"] == 500
    assert output["pagination"] is None


def test_invalid_later_continuation_does_not_advertise_previous_cursor(
    collection_client,
):
    collection_client.post.side_effect = [
        b'{"users":[],"next_page":"page-two"}',
        b'{"users":[],"next_page":false}',
    ]
    result = users_collect("--max-pages", "3")
    assert result.exit_code == 1
    output = json.loads(result.output)
    assert len(output["data"]) == 2
    assert output["pagination"] is None
    assert "Invalid pagination" in output["error"]["message"]
    assert collection_client.post.call_count == 2
