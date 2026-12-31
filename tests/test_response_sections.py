import json
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from ramp_cli.tools import commands
from ramp_cli.tools.parser import ToolDef


@pytest.mark.parametrize("reverse", [True, False])
@pytest.mark.parametrize("fmt", ["table", "json"])
def test_progress_keeps_required_and_optional_actions(monkeypatch, reverse, fmt):
    tool = ToolDef(
        name="get_application_progress_resource",
        path="/developer/v1/applications/progress",
        http_method="get",
        summary="Fetch financing application progress",
        description="Fetch financing application progress",
        category="applications",
        alias="progress",
    )
    data = {
        "status": "STARTED",
        "optional_actions": [{"key": "LINK_ACCOUNTING_PROVIDER"}],
        "required_actions": [
            {"type": "COMPLETE_APPLICANT_ACTION", "guidance": "Verify your phone"}
        ],
    }
    if reverse:
        data = dict(reversed(data.items()))
    client = MagicMock()
    client.get.return_value = json.dumps(data).encode()
    monkeypatch.setattr(commands, "RampClient", lambda env: client)
    monkeypatch.setattr(commands, "maybe_sync", lambda env: None)
    result = CliRunner().invoke(
        commands.build_tool_command(tool),
        [],
        obj={"env": "sandbox", "format": fmt, "config_format": fmt, "no_input": True},
    )
    assert result.exit_code == 0, result.output
    client.get.assert_called_once()
    if fmt == "json":
        assert json.loads(result.output)["data"] == [data]
    else:
        assert "STARTED" in result.output
        assert "2 sections" in result.output
        assert "required_actions" in result.output
        assert "optional_actions" in result.output
        assert "Verify your phone" in result.output
        assert "LINK_ACCOUNTING_PROVIDER" in result.output


def test_booking_shows_each_policy_message_and_approval_step(capsys):
    messages = [f"policy-{i} " + "x" * 90 for i in range(7)]
    commands._render_human(
        {
            "eligible_funds": [{"fund_name": "Travel"}],
            "approval_steps": ["Manager approval"],
            "policy_violations": messages,
        }
    )
    output = capsys.readouterr().out
    assert "Travel" in output
    assert "Manager approval" in output
    for message in messages:
        assert message in output


def test_interactive_compound_result_uses_all_sections(monkeypatch, capsys):
    data = {
        "suggested_funds": [{"fund_name": "Sales"}],
        "validation_errors": [{"message": "Missing receipt"}],
    }
    monkeypatch.setattr(
        commands, "ToolPaginator", lambda **kw: pytest.fail("would hide the errors")
    )
    monkeypatch.setattr(commands.sys.stdout, "isatty", lambda: True)
    assert not commands._try_interactive_table(
        MagicMock(), data, MagicMock(), MagicMock()
    )
    commands._render_human(data)
    text = capsys.readouterr().out
    assert "Sales" in text and "Missing receipt" in text


def test_paged_flights_keep_sibling_sections_and_stable_rows(monkeypatch, capsys):
    tool = ToolDef(
        name="search-flights",
        path="/flights",
        http_method="post",
        summary="",
        description="",
    )
    first = {
        "offers": [{"id": "a"}],
        "recommendation_cards": [{"reason": "earliest"}],
        "next_cursor": "second",
    }
    second = {"recommendation_cards": [{"reason": "cheapest"}], "offers": [{"id": "b"}]}
    request = commands._prepare_request(tool, {}, {}, mode="human")
    execute = MagicMock(return_value=json.dumps(second).encode())
    monkeypatch.setattr(commands, "_execute_prepared_request", execute)
    paginator = MagicMock()

    def run():
        rows, cursor = paginator.call_args.kwargs["fetch_next_page"]("second")
        assert rows == [{"id": "b"}] and cursor is None

    paginator.return_value.run.side_effect = run
    monkeypatch.setattr(commands, "ToolPaginator", paginator)
    assert commands._try_interactive_table(tool, first, request, MagicMock())
    execute.assert_called_once()
    text = capsys.readouterr().out
    assert "earliest" in text and "cheapest" in text


def test_summary_skips_empty_message_list(capsys):
    commands._print_summary(
        "list", {"external_agent_messages": [], "items": [{"id": 1}, {"id": 2}]}, 1
    )
    assert "2 results" in capsys.readouterr().out


@pytest.mark.parametrize(
    "field",
    ["optional_actions", "required_actions", "validation_errors", "policy_violations"],
)
def test_lone_action_section_is_labelled_and_not_truncated(field, capsys):
    message = "Review " + "details " * 15 + "before submission"
    items = [message] if field == "policy_violations" else [{"guidance": message}]
    commands._render_human({field: items, "external_agent_messages": []})
    output = capsys.readouterr().out
    assert field in output and message in output


def test_single_table_preserves_plain_layout(capsys):
    commands._render_human({"external_agent_messages": [], "users": [{"name": "Ada"}]})
    assert capsys.readouterr().out == "NAME\nAda \n"


def test_analyst_columns_do_not_replace_rows(capsys):
    commands._render_human(
        {
            "columns": [{"key": "spend"}],
            "rows": [{"spend": 42}],
            "referenced_tables": ["payments"],
        }
    )
    text = capsys.readouterr().out
    assert "spend" in text and "42" in text and "payments" in text
