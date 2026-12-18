"""Background CLI updates from the Router agent's scheduled sync."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from ramp_cli import version_check
from ramp_cli.commands import router, router_auto_update, router_schedule, update
from ramp_cli.commands.router_schedule import SCHEDULED_ENV

CHECK_INTERVAL = 2 * 60 * 60


def _executable(path: Path, target: Path | None = None) -> Path:
    """An executable at path; a link to target when given, as installers make."""
    if target is not None:
        _executable(target)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(target)
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n")
    path.chmod(0o755)
    return path


ROUTER = ("https://app.router.com", "sk-ramp-test")
_router_endpoints = router_auto_update._router_endpoints


class _Gate:
    """Router's off switch: answers the question and records what it is told."""

    def __init__(self) -> None:
        # Per origin: a bool for `enabled`, an int for a status without a body,
        # or an exception for a Router that cannot be reached.
        self.answers: dict[str, object] = {ROUTER[0]: True}
        self.asked: list[tuple[str, dict, dict]] = []
        self.reported: list[tuple[str, dict]] = []

    def endpoints(self) -> list[tuple[str, str]]:
        return [(origin, ROUTER[1]) for origin in self.answers]

    def get(self, url, *, params, headers, timeout):
        origin = url.removesuffix(router_auto_update.GATE_PATH)
        self.asked.append((origin, params, headers))
        answer = self.answers[origin]
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, bool):
            return httpx.Response(200, json={"enabled": answer})
        return httpx.Response(answer, json={"error": {"code": "not_found"}})

    def post(self, url, *, json, headers, timeout):
        origin = url.removesuffix(f"{router_auto_update.GATE_PATH}/events")
        self.reported.append((origin, json))
        return httpx.Response(204)


@pytest.fixture(autouse=True)
def gate(monkeypatch):
    """Every test's Router allows the update unless the test says otherwise."""
    gate = _Gate()
    monkeypatch.setattr(router_auto_update, "_router_endpoints", gate.endpoints)
    monkeypatch.setattr(router_auto_update.httpx, "get", gate.get)
    monkeypatch.setattr(router_auto_update.httpx, "post", gate.post)
    return gate


@pytest.fixture
def updates(monkeypatch, tmp_path):
    """A POSIX machine with an installer-managed ramp and a newer release out."""
    monkeypatch.setattr(router_auto_update.sys, "platform", "darwin")
    monkeypatch.setenv("RAMP_INSTALL_DIR", str(tmp_path / "bin"))
    monkeypatch.delenv("RAMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", raising=False)
    monkeypatch.setenv(SCHEDULED_ENV, "1")
    installed = _executable(
        tmp_path / "bin" / "ramp",
        Path.home() / router_auto_update.INSTALLER_LIB_DIR / "ramp-darwin-arm64",
    )
    monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: installed)
    monkeypatch.setattr(router_auto_update, "npm_install_record", lambda: None)
    monkeypatch.setattr(router_auto_update, "npm_update_command", lambda: None)
    monkeypatch.setattr(update, "_is_homebrew_install", lambda: False)
    monkeypatch.setattr(update, "_homebrew_brew_executable", lambda: None)
    monkeypatch.setattr(version_check, "refresh_version_cache", lambda: None)
    monkeypatch.setattr(
        version_check,
        "get_update_info",
        lambda: {"current": "0.2.100", "latest": "0.2.117"},
    )
    monkeypatch.setattr(version_check, "latest_version", lambda: "0.2.117")
    monkeypatch.setattr(router_auto_update, "__version__", "0.2.100")
    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(command, **kwargs):
        calls.append((command, kwargs["env"]))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(router_auto_update, "_job_env_value", lambda _name: None)
    monkeypatch.setattr(router_auto_update, "_is_internal_build", lambda: False)
    monkeypatch.setattr(router_auto_update, "_run_bounded", run)
    return installed, calls


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_installer_copy_updates_every_two_hours_and_restarts_the_agent(
    updates, monkeypatch, platform
):
    installed, calls = updates
    monkeypatch.setattr(router_auto_update.sys, "platform", platform)

    router_auto_update.maybe_update(now=1_000.0)
    router_auto_update.maybe_update(now=1_000.0 + CHECK_INTERVAL - 1)
    router_auto_update.maybe_update(now=1_000.0 + CHECK_INTERVAL)

    assert [command for command, _ in calls] == [
        [str(installed), "--no-input", "update", "--background"]
    ] * 2
    # A background refresh never restarts the agent, so the update's refresh
    # must not inherit the marker, or the old agent binary keeps running.
    assert all(SCHEDULED_ENV not in env for _, env in calls)


def test_router_is_asked_at_each_setup_control_plane_origin(monkeypatch):
    connections = [
        # A split deployment records its dashboard origin at setup.
        router._SyncConnection(
            "https://api.router.com/v1", "sk-a", frozenset({"https://app.router.com"})
        ),
        # Nothing recorded: the origin is derived from the data-plane URL.
        router._SyncConnection("https://router.example.test/v1", "sk-b"),
        router._SyncConnection(
            "https://api.router.com/v1/", "sk-a", frozenset({"https://app.router.com/"})
        ),
    ]
    monkeypatch.setattr(router, "_scheduled_sync_connections", lambda: connections)
    # A Cursor-only setup has no receipt, only the key its agent is bound to.
    monkeypatch.setattr(
        router.router_repo,
        "cursor_bound_credential",
        lambda: ("internal-api.router.com", "sk-cursor"),
    )

    assert _router_endpoints() == [
        ("https://app.router.com", "sk-a"),
        ("https://router.example.test", "sk-b"),
        ("https://internal.router.com", "sk-cursor"),
    ]


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_update_asks_router_first_and_reports_how_it_ended(
    updates, gate, monkeypatch, tmp_path
):
    _, calls = updates
    # The new binary records its version when the update's refresh runs it.
    recorded = tmp_path / "installed-version"
    recorded.write_text("0.2.117")
    monkeypatch.setenv("RAMP_INSTALLED_VERSION_FILE", str(recorded))

    router_auto_update.maybe_update(now=1_000.0)

    details = {
        "install_method": "standalone",
        "platform": "darwin",
        "from_version": "0.2.100",
        "to_version": "0.2.117",
    }
    [(origin, params, headers)] = gate.asked
    assert (origin, params) == (ROUTER[0], details)
    assert headers["Authorization"] == f"Bearer {ROUTER[1]}"
    assert len(calls) == 1
    [(origin, event)] = gate.reported
    assert origin == ROUTER[0]
    assert event.pop("duration_ms") >= 0
    assert event == {
        **details,
        "outcome": "succeeded",
        "installed_version": "0.2.117",
        "exit_code": 0,
    }


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_update_that_installs_nothing_newer_is_reported_as_unchanged(
    updates, gate, monkeypatch, tmp_path
):
    # npm publishes after the GitHub release: the updater exits 0 on the old version.
    recorded = tmp_path / "installed-version"
    recorded.write_text("0.2.100")
    monkeypatch.setenv("RAMP_INSTALLED_VERSION_FILE", str(recorded))

    router_auto_update.maybe_update(now=1_000.0)

    [(_, event)] = gate.reported
    assert (event["outcome"], event["installed_version"]) == ("unchanged", "0.2.100")


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
@pytest.mark.parametrize(
    "answers",
    [
        {ROUTER[0]: False},
        {ROUTER[0]: 404},
        {ROUTER[0]: 500},
        {ROUTER[0]: httpx.ConnectError("offline")},
        {},
        # One Router's switch being off stops the update for the machine.
        {ROUTER[0]: True, "https://internal.router.com": False},
    ],
    ids=["off", "older-router", "outage", "offline", "no-setup", "one-says-no"],
)
def test_update_is_skipped_unless_router_allows_it(updates, gate, answers):
    _, calls = updates
    gate.answers = answers

    router_auto_update.maybe_update(now=1_000.0)

    assert calls == []
    assert gate.reported == []
    # The skipped attempt still counts, so Router is asked once per interval.
    asked = len(gate.asked)
    router_auto_update.maybe_update(now=1_000.0 + CHECK_INTERVAL - 1)
    assert len(gate.asked) == asked


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_update_runs_when_one_router_allows_and_another_is_unreachable(updates, gate):
    _, calls = updates
    gate.answers = {
        "https://internal.router.com": httpx.ReadTimeout("slow"),
        ROUTER[0]: True,
    }

    router_auto_update.maybe_update(now=1_000.0)

    assert len(calls) == 1
    assert [origin for origin, _ in gate.reported] == [ROUTER[0]]


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
@pytest.mark.parametrize(
    ("result", "outcome", "exit_code"),
    [
        (subprocess.CompletedProcess([], 3, "", "boom"), "failed", 3),
        (subprocess.TimeoutExpired([], 600), "timed_out", None),
    ],
    ids=["failed", "timed-out"],
)
def test_failed_update_is_reported_without_its_output(
    updates, gate, monkeypatch, result, outcome, exit_code
):
    def run(command, **kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(router_auto_update, "_run_bounded", run)
    monkeypatch.setattr(router_auto_update, "log_failure", lambda message: None)

    router_auto_update.maybe_update(now=1_000.0)

    [(_, event)] = gate.reported
    assert (event["outcome"], event["exit_code"]) == (outcome, exit_code)
    assert "boom" not in json.dumps(event)


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_report_that_cannot_be_sent_does_not_fail_the_update(
    updates, gate, monkeypatch
):
    _, calls = updates
    failures: list[str] = []
    monkeypatch.setattr(router_auto_update, "log_failure", failures.append)

    def post(*args, **kwargs):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(router_auto_update.httpx, "post", post)

    router_auto_update.maybe_update(now=1_000.0)

    assert len(calls) == 1
    assert failures == []


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
@pytest.mark.parametrize("kind", ["global", "npx"])
def test_npm_install_updates_in_background_even_with_wrapper_suppression(
    updates, monkeypatch, kind
):
    _, calls = updates
    monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", "1")
    monkeypatch.setattr(
        router_auto_update,
        "npm_install_record",
        lambda: {
            "owner": "@ramp/cli",
            "package": "@ramp/router",
            "channel": "public",
            "updateContext": {"kind": kind},
        },
    )
    monkeypatch.setattr(
        router_auto_update,
        "npm_update_command",
        lambda: ["/opt/nvm/bin/node", "/home/u/.local/lib/ramp-cli-npm/npm-update.js"],
    )

    router_auto_update.maybe_update(now=1_000.0)

    assert [command for command, _ in calls] == [
        [
            "/opt/nvm/bin/node",
            "/home/u/.local/lib/ramp-cli-npm/npm-update.js",
            "--no-input",
            "update",
            "--background",
        ]
    ]
    assert SCHEDULED_ENV not in calls[0][1]
    assert "RAMP_NPM_SUPPRESSED_UPDATE_CHECK" not in calls[0][1]


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_homebrew_install_updates_in_background(updates, monkeypatch, tmp_path):
    _, calls = updates
    brew_ramp = _executable(tmp_path / "opt" / "homebrew" / "bin" / "ramp")
    brew_bin = _executable(tmp_path / "opt" / "homebrew" / "bin" / "brew")
    monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: brew_ramp)
    monkeypatch.setattr(update, "_is_homebrew_install", lambda: True)
    monkeypatch.setattr(update, "_homebrew_brew_executable", lambda: brew_bin)

    router_auto_update.maybe_update(now=1_000.0)

    assert [command for command, _ in calls] == [
        [str(brew_ramp), "--no-input", "update", "--background"]
    ]
    assert SCHEDULED_ENV not in calls[0][1]


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
@pytest.mark.parametrize(
    "case",
    [
        "internal_build",
        "uv",
        "custom_path",
        "npm_project",
        "homebrew_no_brew",
        "opted_out",
    ],
)
def test_other_installs_and_opt_outs_are_left_alone(
    updates, monkeypatch, tmp_path, case
):
    installed, calls = updates
    if case == "internal_build":
        monkeypatch.setattr(router_auto_update, "_is_internal_build", lambda: True)
    elif case == "uv":
        # `uv tool install` links the same ~/.local/bin/ramp into its own tree.
        installed.unlink()
        _executable(installed, tmp_path / "uv" / "tools" / "ramp-cli" / "bin" / "ramp")
    elif case == "custom_path":
        custom = _executable(tmp_path / "custom" / "bin" / "ramp")
        monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: custom)
    elif case == "npm_project":
        monkeypatch.setattr(
            router_auto_update,
            "npm_install_record",
            lambda: {
                "owner": "@ramp/cli",
                "package": "@ramp/cli",
                "channel": "public",
                "updateContext": {"kind": "project"},
            },
        )
        monkeypatch.setattr(
            router_auto_update,
            "npm_update_command",
            lambda: ["/usr/bin/node", "/tmp/npm-update.js"],
        )
    elif case == "homebrew_no_brew":
        brew_ramp = _executable(tmp_path / "opt" / "homebrew" / "bin" / "ramp")
        monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: brew_ramp)
        monkeypatch.setattr(update, "_is_homebrew_install", lambda: True)
        monkeypatch.setattr(update, "_homebrew_brew_executable", lambda: None)
    else:
        monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")

    router_auto_update.maybe_update(now=1_000.0)

    assert calls == []


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_saved_job_env_opt_out_wins_over_npm_wrapper_suppression(updates, monkeypatch):
    _, calls = updates
    monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", "1")
    monkeypatch.setattr(
        router_auto_update,
        "_job_env_value",
        lambda name: "1" if name == "RAMP_NO_UPDATE_CHECK" else None,
    )
    monkeypatch.setattr(
        router_auto_update,
        "npm_install_record",
        lambda: {
            "owner": "@ramp/cli",
            "package": "@ramp/router",
            "channel": "public",
            "updateContext": {"kind": "global"},
        },
    )
    monkeypatch.setattr(
        router_auto_update,
        "npm_update_command",
        lambda: ["/opt/nvm/bin/node", "/home/u/.local/lib/ramp-cli-npm/npm-update.js"],
    )

    router_auto_update.maybe_update(now=1_000.0)

    assert calls == []


def test_job_environment_skips_npm_wrapper_suppressed_update_check(monkeypatch):
    monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", "1")
    env = router_schedule._job_environment()
    assert "RAMP_NO_UPDATE_CHECK" not in env


def test_job_environment_keeps_explicit_update_check_opt_out(monkeypatch):
    monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")
    monkeypatch.delenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", raising=False)
    env = router_schedule._job_environment()
    assert env.get("RAMP_NO_UPDATE_CHECK") == "1"


@pytest.mark.posix_only(reason="the background update is macOS/Linux only")
def test_npm_background_update_strips_wrapper_no_update_check_env(updates, monkeypatch):
    _, calls = updates
    monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", "1")
    monkeypatch.setattr(router_auto_update, "_job_env_value", lambda _: None)
    monkeypatch.setattr(
        router_auto_update,
        "npm_install_record",
        lambda: {
            "owner": "@ramp/cli",
            "package": "@ramp/router",
            "channel": "public",
            "updateContext": {"kind": "global"},
        },
    )
    monkeypatch.setattr(
        router_auto_update,
        "npm_update_command",
        lambda: ["/opt/nvm/bin/node", "/home/u/.local/lib/ramp-cli-npm/npm-update.js"],
    )

    router_auto_update.maybe_update(now=1_000.0)

    assert len(calls) == 1
    assert "RAMP_NO_UPDATE_CHECK" not in calls[0][1]
    assert "RAMP_NPM_SUPPRESSED_UPDATE_CHECK" not in calls[0][1]


def test_install_preserves_saved_job_env_during_npm_and_models_only_updates(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(router_schedule, "background_enabled", lambda: True)
    monkeypatch.setattr(router_schedule, "_install_service", lambda: None)
    monkeypatch.setattr(router_schedule, "clear_manifest", lambda: None)
    env_file = router_schedule.env_file_path()
    env_file.parent.mkdir(parents=True, exist_ok=True)
    saved = json.dumps({"PATH": "/custom/bin", "RAMP_NO_UPDATE_CHECK": "1"}) + "\n"
    env_file.write_text(saved)

    # npm update (even from an older helper without the suppression marker)
    # must preserve the existing router-sync-env.json.
    monkeypatch.setenv("RAMP_NPM_UPDATE", "1")
    monkeypatch.delenv("RAMP_NO_UPDATE_CHECK", raising=False)
    router_schedule.install()
    assert env_file.read_text() == saved

    # models-only background refresh must also preserve the saved job env.
    monkeypatch.delenv("RAMP_NPM_UPDATE", raising=False)
    monkeypatch.setenv("RAMP_NO_UPDATE_CHECK", "1")
    router_schedule.install(preserve_env=True)
    assert env_file.read_text() == saved


def test_windows_standalone_update_keeps_scheduled_env_and_writes_restart_marker(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(router_auto_update.sys, "platform", "win32")
    monkeypatch.setattr(update.sys, "platform", "win32")
    monkeypatch.setenv("RAMP_INSTALL_DIR", str(tmp_path / "bin"))
    monkeypatch.delenv("RAMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("RAMP_NPM_SUPPRESSED_UPDATE_CHECK", raising=False)
    monkeypatch.setenv(SCHEDULED_ENV, "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(router_auto_update, "job_lock_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(router_auto_update, "_job_env_value", lambda _: None)
    monkeypatch.setattr(router_auto_update, "_is_internal_build", lambda: False)
    monkeypatch.setattr(router_auto_update, "npm_install_record", lambda: None)
    monkeypatch.setattr(router_auto_update, "npm_update_command", lambda: None)
    monkeypatch.setattr(update, "_is_homebrew_install", lambda: False)
    monkeypatch.setattr(version_check, "refresh_version_cache", lambda: None)
    monkeypatch.setattr(
        version_check,
        "get_update_info",
        lambda: {"current": "0.2.100", "latest": "0.2.117"},
    )

    cmd_shim = _executable(tmp_path / "bin" / "ramp.cmd")
    assert cmd_shim.is_file()
    win_exe = _executable(
        Path.home() / router_auto_update.INSTALLER_LIB_DIR / "ramp-windows-amd64.exe"
    )
    monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: win_exe)

    calls: list[tuple[list[str], dict[str, str]]] = []

    def run(command, **kwargs):
        calls.append((command, kwargs["env"]))
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(router_auto_update, "_run_bounded", run)

    router_auto_update.maybe_update(now=1_000.0)

    assert [command for command, _ in calls] == [
        [str(win_exe.resolve()), "--no-input", "update", "--background"]
    ]
    # Windows keeps SCHEDULED_ENV so _install_agent_task does not call
    # `schtasks /End` on the task job hosting this updater.
    assert calls[0][1].get(SCHEDULED_ENV) == "1"
    marker = tmp_path / "locks" / router_auto_update.RESTART_MARKER_FILE
    assert marker.is_file()


def test_windows_failed_update_does_not_write_restart_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(router_auto_update.sys, "platform", "win32")
    monkeypatch.setattr(update.sys, "platform", "win32")
    monkeypatch.setenv("RAMP_INSTALL_DIR", str(tmp_path / "bin"))
    monkeypatch.delenv("RAMP_NO_UPDATE_CHECK", raising=False)
    monkeypatch.setenv(SCHEDULED_ENV, "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(router_auto_update, "job_lock_dir", lambda: tmp_path / "locks")
    monkeypatch.setattr(router_auto_update, "_job_env_value", lambda _: None)
    monkeypatch.setattr(router_auto_update, "_is_internal_build", lambda: False)
    monkeypatch.setattr(router_auto_update, "npm_install_record", lambda: None)
    monkeypatch.setattr(update, "_is_homebrew_install", lambda: False)
    monkeypatch.setattr(version_check, "refresh_version_cache", lambda: None)
    monkeypatch.setattr(
        version_check,
        "get_update_info",
        lambda: {"current": "0.2.100", "latest": "0.2.117"},
    )
    _executable(tmp_path / "bin" / "ramp.cmd")
    win_exe = _executable(
        Path.home() / router_auto_update.INSTALLER_LIB_DIR / "ramp-windows-amd64.exe"
    )
    monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: win_exe)
    monkeypatch.setattr(
        router_auto_update,
        "_run_bounded",
        lambda command, **kwargs: subprocess.CompletedProcess(
            command, 1, "", "download failed"
        ),
    )

    router_auto_update.maybe_update(now=1_000.0)

    marker = tmp_path / "locks" / router_auto_update.RESTART_MARKER_FILE
    assert not marker.exists()


def test_windows_git_bash_standalone_install_without_cmd_launcher_is_recognized(
    tmp_path, monkeypatch
):
    unpacked = tmp_path / ".local" / "lib" / "ramp-cli"
    unpacked.mkdir(parents=True)
    exe = unpacked / "ramp-windows-amd64.exe"
    exe.write_bytes(b"MZ")
    missing_cmd = tmp_path / ".local" / "bin" / "ramp.cmd"
    assert not missing_cmd.exists()

    monkeypatch.setattr(router_auto_update.sys, "platform", "win32")
    monkeypatch.setattr(
        router_auto_update.Path, "home", classmethod(lambda cls: tmp_path)
    )
    monkeypatch.setattr(router_auto_update, "_is_internal_build", lambda: False)
    monkeypatch.setattr(router_auto_update, "ramp_executable", lambda: exe)
    monkeypatch.setattr(update, "_installed_executable", lambda: missing_cmd)

    assert router_auto_update._installer_managed_executable() == exe.resolve()


def test_run_bounded_decodes_utf8_output_under_posix_locale(monkeypatch):
    seen_kwargs: dict = {}
    real_popen = subprocess.Popen

    def capture_popen(command, **kwargs):
        seen_kwargs.update(kwargs)
        return real_popen(command, **kwargs)

    monkeypatch.setattr(router_auto_update.subprocess, "Popen", capture_popen)
    result = router_auto_update._run_bounded(
        [
            sys.executable,
            "-c",
            "import sys; sys.stdout.buffer.write('Update available: v0.2.132 \\u2192 v0.2.134\\n'.encode('utf-8') + b'\\xff')",
        ],
        env={"LC_ALL": "C", "LANG": "C"},
        timeout=10,
    )

    assert seen_kwargs["encoding"] == "utf-8"
    assert seen_kwargs["errors"] == "replace"
    assert result.returncode == 0
    assert "Update available: v0.2.132 \u2192 v0.2.134" in result.stdout
    assert "\ufffd" in result.stdout
