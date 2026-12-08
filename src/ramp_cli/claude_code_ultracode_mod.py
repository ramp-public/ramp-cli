"""Install Router's standalone Ultracode Claude Code mod bundled with this CLI."""

from __future__ import annotations

import json
import subprocess

from ramp_cli.router_integrations import integration_package_path

MARKETPLACE = "ramp-router-ultracode"
PLUGIN = f"router-ultracode@{MARKETPLACE}"
MINIMUM_CLAUDE_CODE_VERSION = (2, 1, 327)
_TIMEOUT_SECONDS = 60


def install(executable: str | None, version: tuple[int, int, int] | None) -> str | None:
    """Install or repoint the Ultracode mod. Returns a note if it could not be installed."""
    if executable is None:
        return None
    if version is None or version < MINIMUM_CLAUDE_CODE_VERSION:
        return None
    path = str(integration_package_path("claude-code-ultracode").resolve())
    steps = [["marketplace", "add", path, "--scope", "user"]]
    # Reinstalling re-enables the plugin, which would undo a user's disable.
    if not _is_disabled(executable):
        steps.append(["install", PLUGIN, "--scope", "user"])
    for args in steps:
        error = _run(executable, args)
        if error is not None:
            return f"Could not add Router's Ultracode Claude Code mod: {error}"
    return None


def uninstall(executable: str | None) -> None:
    """Remove the Ultracode mod and its marketplace."""
    if executable is None:
        return
    _run(executable, ["uninstall", PLUGIN, "--scope", "user"])
    _run(executable, ["marketplace", "remove", MARKETPLACE])


def _is_disabled(executable: str) -> bool:
    try:
        result = subprocess.run(
            [executable, "plugin", "list", "--json"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
        plugins = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return False
    return isinstance(plugins, list) and any(
        isinstance(plugin, dict)
        and plugin.get("id") == PLUGIN
        and plugin.get("scope") == "user"
        and plugin.get("enabled") is False
        for plugin in plugins
    )


def _run(executable: str, args: list[str]) -> str | None:
    try:
        result = subprocess.run(
            [executable, "plugin", *args, "--json"],
            capture_output=True,
            text=True,
            timeout=_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return str(error)
    lines = result.stdout.strip().splitlines()
    try:
        outcome = json.loads(lines[-1]) if lines else {}
    except ValueError:
        outcome = {}
    if result.returncode == 0 and outcome.get("outcome") == "ok":
        return None
    return (
        outcome.get("message")
        or (result.stderr.strip().splitlines() or ["unknown error"])[-1]
    )
