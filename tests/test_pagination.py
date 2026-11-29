"""Tests for pagination extraction in agent mode."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from ramp_cli.main import cli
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
