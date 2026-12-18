"""Background CLI updates from the Router agent's scheduled sync.

The Ramp Router Mac app runs `ramp --no-input update` before it updates
itself. Without the app (or on Linux), the CLI only shows "run `ramp update`",
and the Router agent keeps running a release that may lack tagging fixes. The
agent's scheduled sync already runs on those machines, so it runs the same
update at most once every 2 hours. With --background the update's refresh only updates
model lists, so nobody's changed settings are reset behind their back.

Supported targets:

- macOS, Linux, and Windows standalone installs (on Windows the updater keeps
  RAMP_ROUTER_SCHEDULED_RUN so Task Scheduler doesn't kill it mid-run, then
  writes a restart marker so the agent exits and Task Scheduler relaunches it).
- Standalone curl installs (~/.local/bin/ramp linking into ~/.local/lib/ramp-cli).
- Public global/npx npm installs (@ramp/cli and @ramp/router), delegating to
  the npm updater helper beside the native binary.
- Homebrew installs (Apple Silicon, Intel, and Linuxbrew).
- Source, uv tool, project-local npm, and custom paths are skipped so we never
  replace or shadow a user-managed install.
- `RAMP_NO_UPDATE_CHECK` turns it off, as it turns off the update notice.

Router holds the off switch. Before installing anything the sync asks every
Router this machine is set up with (`GET /self-service/cli-auto-update`) and
updates only when one says yes and none says no, so an unreachable or older
Router means no update. It then reports how the update ended to the Routers
that said yes; Router logs both calls, which is where a rollout is watched.

Nothing here raises: failures go to the router-sync log.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import httpx

from ramp_cli import __version__, version_check
from ramp_cli.commands.router_schedule import SCHEDULED_ENV, _job_env_value
from ramp_cli.commands.router_sync import job_lock_dir, log_failure, ramp_executable
from ramp_cli.config.constants import LOCAL_ENVIRONMENTS
from ramp_cli.config.settings import config_dir
from ramp_cli.install_record import (
    npm_auto_updatable,
    npm_install_record,
    npm_update_command,
)

STATE_FILE = "router-auto-update.json"
RESTART_MARKER_FILE = "router-agent-restart"
# Where install-public.sh unpacks the CLI; ~/.local/bin/ramp links into it.
INSTALLER_LIB_DIR = Path(".local") / "lib" / "ramp-cli"
ATTEMPT_INTERVAL_SECONDS = 2 * 60 * 60
# The app allows its installer 300 seconds; the update also runs a refresh.
TIMEOUT_SECONDS = 600
GATE_PATH = "/self-service/cli-auto-update"
# Per Router, for the question and again for the report.
GATE_TIMEOUT_SECONDS = 10


def _state_path() -> Path:
    return config_dir() / STATE_FILE


def _attempt_due(now: float) -> bool:
    try:
        last = float(json.loads(_state_path().read_text())["last_attempt"])
    except (OSError, ValueError, KeyError, TypeError):
        return True
    return now - last >= ATTEMPT_INTERVAL_SECONDS


def _record_attempt(now: float) -> None:
    path = _state_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"last_attempt": now}) + "\n")
        tmp.replace(path)
    except OSError:
        pass


def _supported_platform() -> bool:
    return (
        sys.platform == "darwin"
        or sys.platform.startswith("linux")
        or sys.platform == "win32"
    )


def _update_check_opted_out() -> bool:
    """Return True when the user explicitly opted out via RAMP_NO_UPDATE_CHECK.

    Checks the saved scheduled-job env file first so an explicit user opt-out
    saved at setup time is never masked by the npm wrapper's
    RAMP_NPM_SUPPRESSED_UPDATE_CHECK marker.
    """
    if _job_env_value("RAMP_NO_UPDATE_CHECK"):
        return True
    return bool(os.environ.get("RAMP_NO_UPDATE_CHECK")) and not os.environ.get(
        "RAMP_NPM_SUPPRESSED_UPDATE_CHECK"
    )


def _is_internal_build() -> bool:
    """Return True when running an internal build (which bundles ramp_cli_private)."""
    return bool(LOCAL_ENVIRONMENTS)


def _installer_managed_executable() -> Path | None:
    """The running ramp when the public installer put it there, else None.

    Internal builds install into the same ~/.local/lib/ramp-cli directory, so
    skip them here rather than letting `ramp update` replace them with the
    public release and drop internal-only environments.
    """
    if _is_internal_build():
        return None
    # update imports router, which imports this module.
    from ramp_cli.commands.update import _installed_executable  # noqa: PLC0415

    running = ramp_executable()
    if running is None:
        return None
    try:
        unpacked = (Path.home() / INSTALLER_LIB_DIR).resolve()
        if sys.platform == "win32":
            # Windows installs use either a .cmd launcher (install-public.ps1)
            # or a sh wrapper at ~/.local/bin/ramp (install-public.sh under Git
            # Bash); match the running .exe against ~/.local/lib/ramp-cli directly.
            exe = (
                running.resolve()
                if running.suffix.lower() == ".exe"
                else Path(sys.executable).resolve()
            )
            return exe if exe.is_file() and exe.parent == unpacked else None
        installed = _installed_executable()
        if not installed.is_file() or not installed.samefile(running):
            return None
        return installed if installed.resolve().parent == unpacked else None
    except OSError:
        return None


def _homebrew_managed_executable() -> Path | None:
    """The running ramp when it is a Homebrew install with brew available."""
    from ramp_cli.commands.update import (  # noqa: PLC0415
        _homebrew_brew_executable,
        _is_homebrew_install,
    )

    if not _is_homebrew_install() or _homebrew_brew_executable() is None:
        return None
    running = ramp_executable()
    return running if running is not None and running.is_file() else None


def _background_update_target() -> tuple[list[str], str] | None:
    """Return (command, install method) for supported install types, else None."""
    record = npm_install_record()
    if record is not None:
        if not npm_auto_updatable(record):
            return None
        command = npm_update_command()
        if command is None:
            return None
        return [*command, "--no-input", "update", "--background"], "npm"

    installed = _installer_managed_executable()
    if installed is not None:
        return [str(installed), "--no-input", "update", "--background"], "standalone"

    homebrew = _homebrew_managed_executable()
    if homebrew is not None:
        return [str(homebrew), "--no-input", "update", "--background"], "homebrew"

    return None


def _newer_version(*, is_npm: bool) -> str | None:
    """The newer release to install, or None when this one is current."""
    if is_npm:
        latest = version_check.latest_version()
        if latest is None:
            return None
        newer = version_check.parse_version(latest) > version_check.parse_version(
            __version__
        )
        return latest if newer else None
    version_check.refresh_version_cache()
    info = version_check.get_update_info()
    return info["latest"] if info is not None else None


def _router_endpoints() -> list[tuple[str, str]]:
    """(control-plane origin, API key) for every Router a setup here uses."""
    # router imports this module.
    from ramp_cli.commands import router  # noqa: PLC0415

    endpoints: list[tuple[str, str]] = []
    for connection in router._scheduled_sync_connections():
        origins = connection.settings_origins or {
            router._router_key_origin(connection.base_url)
        }
        for origin in sorted(origins):
            endpoint = (origin.rstrip("/"), connection.api_key)
            if endpoint not in endpoints:
                endpoints.append(endpoint)
    # A machine set up only through Cursor has no receipt for the sync to
    # read, but its agent holds a Router key all the same.
    bound = router.router_repo.cursor_bound_credential()
    if bound is not None:
        upstream, api_key = bound
        endpoint = (router._router_key_origin(f"https://{upstream}/v1"), api_key)
        if endpoint not in endpoints:
            endpoints.append(endpoint)
    return endpoints


def _router_headers(api_key: str) -> dict[str, str]:
    from ramp_cli.commands import router  # noqa: PLC0415

    return {
        "Authorization": f"Bearer {api_key}",
        **router._router_telemetry_headers(),
    }


def _routers_allowing(details: dict[str, str]) -> list[tuple[str, str]]:
    """The Routers that allow this update: [] when any says no or none says yes.

    Only a 200 with a boolean `enabled` is an answer. An error, a timeout, or
    an older Router without the route says nothing, and nothing is not a yes.
    """
    allowed: list[tuple[str, str]] = []
    for origin, api_key in _router_endpoints():
        try:
            response = httpx.get(
                f"{origin}{GATE_PATH}",
                params=details,
                headers=_router_headers(api_key),
                timeout=GATE_TIMEOUT_SECONDS,
            )
            enabled = (
                response.json().get("enabled") if response.status_code == 200 else None
            )
        except (httpx.HTTPError, ValueError, AttributeError):
            continue
        if enabled is False:
            return []
        if enabled is True:
            allowed.append((origin, api_key))
    return allowed


def _installed_version() -> str | None:
    """The version the installed ramp last recorded for itself, if readable.

    Every ramp run rewrites this file with its own version, and the update's
    refresh runs the new binary, so after an update it names what is installed.
    """
    try:
        text = version_check.installed_version_path().read_text().strip()
        version_check.parse_version(text)
    except (OSError, ValueError, TypeError):
        return None
    return text


def _outcome(exit_code: int, installed: str | None) -> str:
    """An updater that exits 0 without a newer ramp installed changed nothing.

    npm packages are published after the GitHub release they follow, so an npm
    update in between succeeds and installs the version already there.
    """
    if exit_code != 0:
        return "failed"
    if installed is not None and version_check.parse_version(
        installed
    ) <= version_check.parse_version(__version__):
        return "unchanged"
    return "succeeded"


def _report(
    endpoints: list[tuple[str, str]],
    details: dict[str, str],
    *,
    outcome: str,
    exit_code: int | None,
    started: float,
    installed: str | None = None,
) -> None:
    """Tell the Routers that allowed the update how it ended. Never raises.

    Words, versions and numbers only: the updater's output stays in the local
    router-sync log.
    """
    event = {
        **details,
        "outcome": outcome,
        "installed_version": installed,
        "exit_code": exit_code,
        "duration_ms": max(0, int((time.monotonic() - started) * 1000)),
    }
    for origin, api_key in endpoints:
        try:
            httpx.post(
                f"{origin}{GATE_PATH}/events",
                json=event,
                headers=_router_headers(api_key),
                timeout=GATE_TIMEOUT_SECONDS,
            )
        except Exception:  # noqa: BLE001, S110 - the update's result must not depend on it
            pass


def _request_windows_agent_restart() -> None:
    """Signal ramp-router-agent.exe to exit after this sync so Task Scheduler relaunches it."""
    path = job_lock_dir() / RESTART_MARKER_FILE
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("1\n", encoding="utf-8")
    except OSError:
        pass


def _run_bounded(
    command: list[str], *, env: dict[str, str], timeout: int
) -> subprocess.CompletedProcess[str]:
    """Run an updater in its own process group and terminate the tree on timeout."""
    popen_kwargs: dict = {
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = getattr(
            subprocess, "CREATE_NEW_PROCESS_GROUP", 0
        ) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(command, **popen_kwargs)
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                check=False,
            )
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        else:
            for sig in (signal.SIGTERM, signal.SIGKILL):
                try:
                    os.killpg(proc.pid, sig)
                except ProcessLookupError:
                    break
                except OSError:
                    proc.kill()
                try:
                    proc.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    continue
        raise
    return subprocess.CompletedProcess(command, proc.returncode, stdout, stderr)


def maybe_update(now: float | None = None) -> None:
    """Run a background CLI update when a newer release is out; never raises.

    Call it from the scheduled sync after the sync lock is released: the
    update runs `ramp router refresh --models-only`, which takes that lock. The
    agent starts the sync in its own session (launchd AbandonProcessGroup /
    systemd KillMode=process + setsid), so the refresh can restart the agent on
    the new binary without stopping this run (router-agent/src/sync.rs).
    """
    try:
        if not _supported_platform() or _update_check_opted_out():
            return
        target = _background_update_target()
        if target is None:
            return
        command, install_method = target
        now = time.time() if now is None else now
        if not _attempt_due(now):
            return
        # Recorded first, so a failing or hanging update is tried once per interval,
        # not on every tick.
        _record_attempt(now)
        latest = _newer_version(is_npm=install_method == "npm")
        if latest is None:
            return
        details = {
            "install_method": install_method,
            "platform": "linux" if sys.platform.startswith("linux") else sys.platform,
            "from_version": __version__,
            "to_version": latest,
        }
        allowed = _routers_allowing(details)
        if not allowed:
            return
        # Without the scheduled-run marker, the update's refresh restarts the
        # agent on the new binary, as the Mac app's update does. A background
        # refresh skips that restart, so the old agent would keep running.
        # On POSIX, dropping SCHEDULED_ENV lets refresh restart launchd/systemd
        # on the new binary. On Windows, keep SCHEDULED_ENV so _install_agent_task
        # does not call `schtasks /End` on the task job hosting this updater;
        # instead, signal the agent to exit cleanly after this sync returns.
        drop_env = {"RAMP_NPM_SUPPRESSED_UPDATE_CHECK"}
        if sys.platform != "win32":
            drop_env.add(SCHEDULED_ENV)
        if os.environ.get("RAMP_NPM_SUPPRESSED_UPDATE_CHECK"):
            drop_env.add("RAMP_NO_UPDATE_CHECK")
        environment = {
            name: value for name, value in os.environ.items() if name not in drop_env
        }
        started = time.monotonic()
        try:
            result = _run_bounded(
                command,
                env={**environment, "NO_COLOR": "1"},
                timeout=TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            _report(
                allowed, details, outcome="timed_out", exit_code=None, started=started
            )
            raise
        installed = _installed_version() if result.returncode == 0 else None
        _report(
            allowed,
            details,
            outcome=_outcome(result.returncode, installed),
            exit_code=result.returncode,
            started=started,
            installed=installed,
        )
        if result.returncode != 0:
            lines = [
                line.strip()
                for line in f"{result.stdout or ''}\n{result.stderr or ''}".splitlines()
                if line.strip()
            ]
            log_failure(
                f"background CLI update failed (exit {result.returncode}): "
                + (" ".join(lines[-2:]) or "no output")
            )
        elif sys.platform == "win32":
            _request_windows_agent_restart()
    except Exception as exc:  # fail-open, like the scheduled sync around it
        log_failure(f"background CLI update could not run: {exc!r}")
