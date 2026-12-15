"""ramp feedback command — submit feedback about the Ramp Developer API or CLI."""

from __future__ import annotations

import json
import re

import click

from ramp_cli import __version__ as VERSION
from ramp_cli.client.api import RampClient
from ramp_cli.output.formatter import print_agent_json

FEEDBACK_PATH = "/developer/v1/agent-tools/submit-feedback"


def _sanitize_feedback(text: str) -> str:
    """Flatten feedback to one line, as the feedback channel and tickets expect."""
    text = re.sub(r"\s*[\r\n]+\s*", " / ", text.strip())
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    return re.sub(r"\s+", " ", text).strip()


@click.command("feedback", help="Submit feedback about the CLI")
@click.argument("text")
@click.pass_context
def feedback_cmd(ctx: click.Context, text: str) -> None:
    """Submit feedback about the Ramp Developer API or CLI.

    Calls Core's `submit-feedback` agent tool. Requires `ramp auth login`: Ramp
    attributes the feedback to the signed-in business and user from the token.
    """
    text = _sanitize_feedback(text)
    if len(text) < 10:
        raise click.ClickException("Feedback must be at least 10 characters.")
    if len(text) > 1000:
        raise click.ClickException("Feedback must be at most 1000 characters.")

    agent_mode = ctx.obj.get("agent_mode", False)
    env = ctx.obj.get("env", "production")
    header = f"(Ramp CLI v{VERSION}, agent={str(agent_mode).lower()}, env={env})"

    client = RampClient(env, profile=ctx.obj.get("profile"))
    client.post(
        FEEDBACK_PATH,
        json.dumps(
            {
                "feedback": f"{header} {text}",
                "rationale": "User ran `ramp feedback`.",
            }
        ).encode(),
    )

    if agent_mode:
        print_agent_json(
            {"message": "Feedback submitted successfully"}, pagination=None
        )
    elif not ctx.obj.get("quiet", False):
        click.echo("Feedback submitted. Thank you!")
