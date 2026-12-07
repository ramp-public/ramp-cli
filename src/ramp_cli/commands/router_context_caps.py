"""`ramp router context-caps`: a person's opt-in to Router's context-window caps.

The caps lower the context window Router advertises to coding agents, so they
compact earlier and cost less. Router applies them from the next model listing,
so turning them on or off refreshes the agents set up with Router.
"""

from __future__ import annotations

import click

from ramp_cli.commands.router_user import _client, _human, _output
from ramp_cli.errors import ApiError, RampCLIError
from ramp_cli.output.formatter import print_json, resolve_format

PATH = "/admin/me/experiment-settings/context-window-caps"
# What the Mac app looks for before it shows the control.
CAPABILITY = "router-context-caps-v1"
UNAVAILABLE = "Context-window caps aren't available for this Router account."
# Refresh outcomes that leave a client's config unchanged for now.
_DEFERRED = ("pending", "skipped", "skipped_while_running")


def _payload(body: dict) -> dict:
    return {
        "contract_version": 1,
        "capabilities": [CAPABILITY],
        "available": bool(body.get("available")),
        "enabled": bool(body.get("enabled")),
    }


def _describe(payload: dict) -> str:
    if not payload["available"]:
        return UNAVAILABLE
    state = "on" if payload["enabled"] else "off"
    return f"Context-window caps are {state} for you."


def _set(ctx: click.Context, enabled: bool) -> None:
    from ramp_cli.commands import router_repo  # noqa: PLC0415 - imports router

    client = _client(ctx)
    try:
        body = client.put(PATH, json={"enabled": enabled})
    except ApiError as error:
        if error.status_code == 403:
            raise RampCLIError(UNAVAILABLE) from None
        raise
    finally:
        client.close()
    payload = _payload(body)
    if not payload["available"]:
        raise RampCLIError(UNAVAILABLE)

    human = _human(ctx)
    if human:
        click.echo(_describe(payload))
    fmt = resolve_format(ctx.obj.get("format"), ctx.obj.get("config_format", ""))
    failures: list[dict] = []
    refreshed = router_repo._refresh(
        ctx, "table" if human else fmt, failures_out=failures
    )
    failed = {failure["client"] for failure in failures}
    applied, deferred = [], []
    for result in refreshed:
        client_name = result.get("client")
        if not client_name or client_name in failed or result.get("error"):
            continue
        if any(result.get(key) for key in _DEFERRED):
            # Kept whole, so callers see why (Cursor open, Desktop running).
            deferred.append(result)
        else:
            applied.append(client_name)
    payload["refreshed_clients"] = applied
    payload["deferred_clients"] = deferred
    payload["refresh_failures"] = failures
    if human:
        if failures:
            raise click.ClickException(
                "Saved the setting, but could not refresh "
                + "; ".join(f"{f['client']}: {f['error']}" for f in failures)
                + ". Run 'ramp router refresh' to retry."
            )
        click.echo("New coding-agent sessions use the updated context windows.")
        return
    _output(ctx, payload)


def register(group: click.Group) -> None:
    # Internal-only for now (Router gates it per person), so it stays out of
    # the curated `ramp router` menu; the Mac app finds it via `status --json`.
    @group.group(
        "context-caps",
        hidden=True,
        short_help="Opt in to context-window caps",
        help=(
            "Opt in to Router's context-window caps, which lower the context "
            "window coding agents see so they compact earlier and cost less. "
            "A workspace that opts out still wins."
        ),
    )
    def context_caps():
        pass

    @context_caps.command(
        "status", help="Show whether the opt-in is available and whether it is on."
    )
    @click.option("--json", "as_json", is_flag=True, help="Print JSON.")
    @click.pass_context
    def status(ctx, as_json):
        client = _client(ctx)
        try:
            payload = _payload(client.get(PATH))
        finally:
            client.close()
        if as_json:
            print_json(payload)
        elif _human(ctx):
            click.echo(_describe(payload))
        else:
            _output(ctx, payload)

    @context_caps.command(
        "on", help="Turn the caps on for you, then refresh your coding agents."
    )
    @click.pass_context
    def on(ctx):
        _set(ctx, True)

    @context_caps.command(
        "off", help="Turn the caps off for you, then refresh your coding agents."
    )
    @click.pass_context
    def off(ctx):
        _set(ctx, False)
