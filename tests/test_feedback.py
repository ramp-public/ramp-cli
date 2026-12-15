"""Tests for the ramp feedback command."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from ramp_cli.errors import ApiError, AuthRequiredError
from ramp_cli.main import cli


def _invoke(args):
    return CliRunner().invoke(cli, args)


@pytest.fixture
def posts(monkeypatch):
    calls: list[tuple[str, dict]] = []

    def fake_post(self, path, json_body, headers=None):
        calls.append((path, json.loads(json_body)))
        return b""

    monkeypatch.setattr("ramp_cli.client.api.RampClient.post", fake_post)
    return calls


class TestFeedbackValidation:
    @pytest.mark.parametrize(
        "text, message",
        [("short", "at least 10 characters"), ("x" * 1001, "at most 1000 characters")],
    )
    def test_length(self, isolated_config, posts, text, message):
        result = _invoke(["feedback", text])
        assert result.exit_code != 0
        assert message in result.output
        assert posts == []

    def test_missing_argument(self, isolated_config):
        assert _invoke(["feedback"]).exit_code != 0


class TestFeedbackSubmit:
    def test_calls_the_submit_feedback_tool(self, isolated_config, posts):
        result = _invoke(["feedback", "The transactions endpoint\nreturns stale data"])

        assert result.exit_code == 0, result.output
        assert "Feedback submitted" in result.output
        [(path, body)] = posts
        assert path == "/developer/v1/agent-tools/submit-feedback"
        # Identity and source come from the token server-side, never from the body.
        assert set(body) == {"feedback", "rationale"}
        assert body["feedback"].startswith("(Ramp CLI v")
        assert "agent=false" in body["feedback"]
        assert body["feedback"].endswith(
            "The transactions endpoint / returns stale data"
        )

    def test_agent_mode_json_output(self, isolated_config, posts):
        result = _invoke(["--agent", "feedback", "Feedback in agent mode"])

        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["data"][0]["message"] == "Feedback submitted successfully"
        assert "agent=true" in posts[0][1]["feedback"]

    def test_quiet_suppresses_output(self, isolated_config, posts):
        result = _invoke(["--quiet", "feedback", "Feedback with quiet mode enabled"])

        assert result.exit_code == 0
        assert result.output.strip() == ""


class TestFeedbackErrors:
    @pytest.mark.parametrize(
        "error",
        [AuthRequiredError("production", None), ApiError(400, "bad request")],
    )
    def test_client_errors_reach_the_shared_handler(
        self, isolated_config, monkeypatch, error
    ):
        """main() renders these, including the `ramp auth login` hint."""

        def fail(self, path, json_body, headers=None):
            raise error

        monkeypatch.setattr("ramp_cli.client.api.RampClient.post", fail)

        result = _invoke(["feedback", "This should fail to submit"])

        assert result.exception is error
