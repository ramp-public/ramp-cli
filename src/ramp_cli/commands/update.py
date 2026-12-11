"""ramp update — self-update to the latest CLI version."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

import click

from ramp_cli import __version__, claude_cowork
from ramp_cli.commands import cursor, router_repo, router_schedule
from ramp_cli.commands.router import (
    CLIENT_NAMES,
    _in_bound_cursor_dir,
    configured_router_clients,
)
from ramp_cli.errors import EXIT_AUTH_REQUIRED
from ramp_cli.install_record import (
    npm_install_record,
    npm_update_command,
    npm_update_lines,
)
from ramp_cli.output.formatter import resolve_format
from ramp_cli.skills import (
    INSTALLED_SKILL_PREFIX,
    managed_skill_names,
    managed_skill_targets,
    router_installed_skill_names,
)
from ramp_cli.version_check import (
    UpdateCheckError,
    latest_version,
    parse_version,
    suppress_next_update_notice,
)

# This URL serves ramp/agent-cards-site/public/install.sh, not a file from this
# repository. Every install.oss.sh change must be copied there byte-for-byte
# and deployed from agent-cards-site so fresh installs and self-updates agree.
_INSTALL_URL = "https://agents.ramp.com/install.sh"
# The Windows installer, served from ramp/agent-cards-site/public/install.ps1
# the same way.
_WINDOWS_INSTALL_URL = "https://agents.ramp.com/install.ps1"
_WINDOWS_INSTALL_COMMAND = (
    f'powershell -ExecutionPolicy ByPass -c "irm {_WINDOWS_INSTALL_URL} | iex"'
)
_SKILLS_CATALOG_HOST = "api.github.com"


def _update_optional_skills(ramp_executable: Path, targets: list[Path]) -> None:
    try:
        catalog_update = subprocess.run(
            _installed_invocation(ramp_executable, "skills", "update")
        )
    except OSError:
        catalog_update = None
    if catalog_update is None or catalog_update.returncode != 0:
        click.echo(
            "Ramp CLI update succeeded, but the optional skills catalog could not "
            f"be updated. Skills catalog host: {_SKILLS_CATALOG_HOST}. Retry with:\n"
            "  ramp skills update",
            err=True,
        )
        return

    for target in targets:
        # Only the skills this CLI already installed: --all would add the rest
        # of the catalog to a user who asked to update, not to expand, their set.
        # The skills Router setup installed follow 'ramp router refresh', which
        # this update runs too; installing them by name here would make them
        # the user's own.
        router_owned = set(router_installed_skill_names(target))
        names = sorted(
            {
                name.removeprefix(INSTALLED_SKILL_PREFIX)
                for name in managed_skill_names(target)
                if name not in router_owned and (target / name / "SKILL.md").is_file()
            }
        )
        if not names:
            continue
        failed = []
        for name in names:
            try:
                result = subprocess.run(
                    _installed_invocation(
                        ramp_executable,
                        "skills",
                        "install",
                        name,
                        "--target",
                        str(target),
                        "--no-input",
                    )
                )
            except OSError:
                result = None
            if result is None or result.returncode != 0:
                failed.append(name)
        if not failed:
            click.echo(f"Skills updated in {target}.")
        else:
            retry_commands = "\n".join(
                f"  ramp skills install {name} --target {shlex.quote(str(target))}"
                for name in failed
            )
            click.echo(
                f"Ramp CLI update succeeded, but optional skills in {target} could not "
                f"be installed. Retry with:\n{retry_commands}",
                err=True,
            )


def _is_interactive() -> bool:
    return sys.stdin.isatty() and sys.stdout.isatty()


def _offer_optional_skills_update(ramp_executable: Path) -> None:
    ctx = click.get_current_context()
    if (
        ctx.obj.get("no_input")
        or not _is_interactive()
        or resolve_format(ctx.obj["format"], ctx.obj["config_format"]) == "json"
    ):
        return
    targets = managed_skill_targets()
    if not targets:
        return
    click.echo("Ramp-managed skills are installed in:")
    for target in targets:
        click.echo(f"  {target}")
    if not click.confirm("Update these skills to the latest version?", default=False):
        click.echo("Ramp skills were not updated.")
        return

    click.echo("Updating optional agent skills...")
    _update_optional_skills(ramp_executable, targets)


def _installed_executable() -> Path:
    bin_dir = Path(os.environ.get("RAMP_INSTALL_DIR") or Path.home() / ".local/bin")
    # The Windows installer's command is a .cmd launcher, which PowerShell and
    # Command Prompt both run.
    name = "ramp.cmd" if sys.platform == "win32" else "ramp"
    return bin_dir.expanduser() / name


def _installed_invocation(installed: Path, *args: str) -> list[str]:
    command = [str(installed), *args]
    # A Git Bash install leaves only an extensionless shell script.
    if sys.platform == "win32" and installed.suffix.lower() != ".cmd":
        return ["sh", *command]
    return command


def _installed_version(installed: Path) -> str:
    try:
        result = subprocess.run(
            _installed_invocation(installed, "--version"),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    match = re.search(r"\b(\d+\.\d+\.\d+)\b", result.stdout)
    return match.group(1) if result.returncode == 0 and match else "unknown"


def _same_executable(left: Path, right: str | Path) -> bool:
    try:
        return left.samefile(right)
    except OSError:
        return left.absolute() == Path(right).absolute()


def _running_version(resolved: str) -> str:
    invoked = Path(sys.argv[0])
    if invoked.name == "ramp" and invoked.parent == Path("."):
        return __version__
    if any(
        _same_executable(candidate, resolved)
        for candidate in (invoked, Path(sys.executable))
    ):
        return __version__
    return "unknown; not executed"


def _warn_if_shadowed(installed: Path) -> None:
    resolved = shutil.which("ramp")
    if resolved is None:
        return

    if _same_executable(installed, resolved):
        return

    resolved_version = _running_version(resolved)
    installed_version = _installed_version(installed)
    click.secho(
        "WARNING: The updated ramp CLI is shadowed on PATH.",
        fg="yellow",
        bold=True,
    )
    click.echo(f"  Resolved ramp:  {resolved} (v{resolved_version})")
    click.echo(f"  Installed ramp: {installed} (v{installed_version})")
    direct_command = _installed_invocation(installed, "--version")
    if sys.platform == "win32":
        # PowerShell runs a quoted program path only through the & operator.
        direct = "& " + " ".join(_powershell_quote(part) for part in direct_command)
        folder = _powershell_quote(str(installed.parent) + ";")
        use_in_shell = f"$env:Path = {folder} + $env:Path"
        # PowerShell syntax: Command Prompt can run neither line.
        directly, shell = "directly in PowerShell", "PowerShell window"
    else:
        direct = " ".join(shlex.quote(part) for part in direct_command)
        folder = shlex.quote(str(installed.parent))
        use_in_shell = f"export PATH={folder}:$PATH && hash -r"
        directly, shell = "directly", "shell"
    click.echo(f"Run the updated CLI {directly}:")
    click.echo(f"  {direct}")
    click.echo(f"Use the updated CLI in this {shell} with:")
    click.echo(f"  {use_in_shell}")


def _powershell_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _cursor_agent_installed() -> bool:
    """Whether the Router agent runs for Cursor's repository tags; never raises."""
    try:
        return router_repo.cursor_bound() and router_schedule.agent_installed()
    except Exception:
        return False


@_in_bound_cursor_dir
def _cursor_list_kept() -> bool:
    """Whether setup wrote Cursor's settings, so refresh keeps its model list."""
    try:
        return sys.platform == "darwin" and cursor.has_receipt()
    except Exception:
        return False


def _cowork_configured() -> bool:
    """Whether setup configured Claude Desktop; its refresh also restarts the agent."""
    try:
        return claude_cowork.state_path().exists()
    except Exception:
        return False


def _homebrew_prefix() -> Path | None:
    """Return the Homebrew prefix when the running binary is in Cellar/ramp-cli.

    Matches paths like `/opt/homebrew/Cellar/ramp-cli/<ver>/...` (Apple Silicon),
    `/usr/local/Cellar/ramp-cli/<ver>/...` (Intel), and Linuxbrew. Does NOT
    match other formulae's Cellars — e.g. a source/uv install running on a
    Homebrew-managed Python interpreter under `Cellar/python@3.12/...`.
    """
    try:
        exe_parts = Path(sys.executable).resolve().parts
    except OSError:
        return None
    for i, part in enumerate(exe_parts[:-1]):
        if part == "Cellar" and exe_parts[i + 1] == "ramp-cli":
            return Path(*exe_parts[:i])
    return None


def _is_homebrew_install() -> bool:
    """Return True if the running binary lives in the ramp-cli Homebrew Cellar."""
    return _homebrew_prefix() is not None


def _homebrew_brew_executable() -> Path | None:
    """Locate the brew executable for a Homebrew install, or None."""
    prefix = _homebrew_prefix()
    if prefix is not None:
        candidate = prefix / "bin" / "brew"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    resolved = shutil.which("brew")
    return Path(resolved) if resolved else None


def _homebrew_ramp_executable() -> Path | None:
    """Locate the Homebrew-linked ramp executable, or None."""
    prefix = _homebrew_prefix()
    if prefix is not None:
        candidate = prefix / "bin" / "ramp"
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    resolved = shutil.which("ramp")
    return Path(resolved) if resolved else None


@click.command("update")
@click.option("--_npm-validate", is_flag=True, hidden=True)
@click.option(
    "--background",
    is_flag=True,
    hidden=True,
    help="Unattended update (the Router agent's): refresh models only.",
)
def update_cmd(_npm_validate: bool = False, background: bool = False) -> None:
    """Update ramp CLI to the latest version."""
    suppress_next_update_notice()
    # npm entrypoints use the native parser as a side-effect-free preflight.
    # Click has already rejected invalid flags/arguments before reaching here.
    if _npm_validate:
        return
    current = __version__

    click.echo(f"Current version: v{current}")

    record = npm_install_record()
    if record is not None:
        # Replace this process before npm replaces the native distribution.
        # The helper preserves npm ownership and never invokes the curl updater.
        command = npm_update_command()
        if command is not None:
            try:
                os.execv(command[0], [*command, *sys.argv[1:]])
            except OSError as exc:
                raise click.ClickException(
                    f"Could not start the npm updater: {exc}"
                ) from exc
            return
        for line in npm_update_lines(record):
            click.echo(line)
        return

    click.echo("Checking for updates...")

    try:
        latest = latest_version(raise_errors=True)
    except UpdateCheckError as exc:
        raise click.ClickException(str(exc)) from None

    if parse_version(latest) <= parse_version(current):
        click.echo(f"Already up to date (v{current}).")
        return

    click.echo(f"Update available: v{current} → v{latest}")

    router_clients = configured_router_clients()
    cursor_listed = _cursor_list_kept()
    refresh_router = (
        bool(router_clients)
        or cursor_listed
        or _cursor_agent_installed()
        # Desktop alone still runs the agent, which only a refresh restarts on
        # the new binary.
        or _cowork_configured()
    )
    windows = sys.platform == "win32"
    if _is_homebrew_install():
        if not background:
            click.echo("This ramp was installed via Homebrew. Run:")
            command = "brew update && brew upgrade ramp-cli"
            if refresh_router:
                command += " && ramp router refresh"
            click.echo(f"  {command}")
            return
        brew = _homebrew_brew_executable()
        if brew is None:
            raise click.ClickException(
                "brew is required for Homebrew updates. Install Homebrew and try again."
            )
        brew_env = {**os.environ, "HOMEBREW_NO_ENV_HINTS": "1"}
        for brew_args in ([str(brew), "update"], [str(brew), "upgrade", "ramp-cli"]):
            run = subprocess.run(
                brew_args,
                capture_output=True,
                text=True,
                env=brew_env,
            )
            if run.returncode != 0:
                detail = "\n".join(
                    part.strip()
                    for part in (run.stderr, run.stdout)
                    if isinstance(part, str) and part.strip()
                )
                if detail:
                    click.echo(detail, err=True)
                raise click.ClickException(
                    "Homebrew update failed. Try manually:\n  brew update && brew upgrade ramp-cli"
                )
        installed_executable = _homebrew_ramp_executable() or _installed_executable()
        click.echo("Ramp CLI update succeeded via Homebrew.")
    else:
        if not windows and not shutil.which("curl"):
            raise click.ClickException(
                "curl is required for updates. Install curl and try again."
            )

        click.echo("Installing...")
        installed_executable = _installed_executable()
        if windows:
            # Windows has no sh; the PowerShell installer takes options from the
            # environment, since `irm | iex` can't pass arguments.
            install_command = _WINDOWS_INSTALL_COMMAND
            windows_env = {**os.environ, "RAMP_NO_SKILLS": "1"}
            if background:
                windows_env["RAMP_NO_MODIFY_PATH"] = "1"
            run = subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    f"irm {_WINDOWS_INSTALL_URL} | iex",
                ],
                env=windows_env,
                capture_output=True,
                text=True,
                # Windows PowerShell writes to a pipe in the console code page,
                # which need not match Python's locale encoding.
                errors="replace",
            )
        else:
            install_flags = (
                "--no-skills --no-modify-path" if background else "--no-skills"
            )
            install_command = (
                'tmp="$(mktemp)" && trap \'rm -f "$tmp"\' 0 && '
                f'curl -fsSL {_INSTALL_URL} -o "$tmp" && sh "$tmp" {install_flags}'
            )
            run = subprocess.run(
                ["sh", "-c", install_command], capture_output=True, text=True
            )
        if run.returncode != 0:
            detail = "\n".join(
                part.strip()
                for part in (run.stderr, run.stdout)
                if isinstance(part, str) and part.strip()
            )
            if detail:
                click.echo(detail, err=True)
            raise click.ClickException(
                f"Update failed. Try manually:\n  {install_command}"
            )
        click.echo(
            "Ramp CLI update succeeded; the installed binary passed checksum verification."
        )
        _warn_if_shadowed(installed_executable)

    if refresh_router:
        if router_clients or cursor_listed:
            names = ", ".join(
                [
                    *(CLIENT_NAMES[client] for client in router_clients),
                    *(["Cursor"] if cursor_listed else []),
                ]
            )
            click.echo(f"Refreshing Router setup for configured agents only: {names}.")
        # Invoke the CLI after installation instead of teaching the separately
        # hosted installer a new flag. Refresh is receipt-scoped and reads the
        # credentials already stored for each configured agent. A Cursor-only
        # setup has nothing to refresh, but refresh re-renders its agent so
        # the updated binary replaces the one still running.
        # Unattended, a full refresh would quietly undo settings the user
        # changed since setup (Pi's default provider, say); a models-only one
        # keeps them, as the background sync does, and still restarts the agent.
        refresh_arguments = (
            ("--no-input", "router", "refresh", "--models-only")
            if background
            else ("router", "refresh")
        )
        refresh_command = _installed_invocation(
            installed_executable, *refresh_arguments
        )
        refresh = subprocess.run(refresh_command)
        if refresh.returncode == EXIT_AUTH_REQUIRED:
            # `ramp router refresh` already reported the rejected saved key
            # and pointed to configure/unconfigure; do not suggest re-running
            # refresh, which will fail the same way.
            raise SystemExit(EXIT_AUTH_REQUIRED)
        if refresh.returncode != 0:
            if windows:
                retry = "& " + " ".join(_powershell_quote(p) for p in refresh_command)
            else:
                retry = " ".join(shlex.quote(part) for part in refresh_command)
            raise click.ClickException(
                "Ramp CLI was updated, but existing Router configurations "
                f"could not be refreshed. Run:\n  {retry}"
            )
    else:
        _offer_optional_skills_update(installed_executable)
