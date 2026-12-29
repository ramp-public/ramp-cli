"""Tests for host-side Claude Desktop Router setup."""

from __future__ import annotations

import base64
import json
import os
import plistlib
import struct
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from ramp_cli import __version__, claude_cowork
from ramp_cli.commands import router, router_repo, router_schedule
from ramp_cli.main import cli
from ramp_cli.router_connectors import harnesses
from tests.platform_support import assert_mode, skip_on_windows


@pytest.fixture
def cowork_host(tmp_path, monkeypatch):
    skip_on_windows("Claude Desktop setup needs macOS file locking (fcntl)")
    monkeypatch.setattr(claude_cowork.sys, "platform", "darwin")
    monkeypatch.setenv("RAMP_CLAUDE_DESKTOP_APP_SUPPORT", str(tmp_path))
    events = []
    monkeypatch.setattr(claude_cowork, "_ensure_claude_installed", lambda: None)
    monkeypatch.setattr(claude_cowork, "_quit_claude", lambda: events.append("quit"))
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    monkeypatch.setattr(
        claude_cowork,
        "_launch_claude",
        lambda **_kwargs: events.append("launch"),
    )
    return tmp_path, events


def test_gateway_base_url_removes_only_the_final_v1():
    assert (
        claude_cowork.gateway_base_url("https://router.example/api/v1/")
        == "https://router.example/api"
    )
    assert (
        claude_cowork.gateway_base_url("https://router.example/api")
        == "https://router.example/api"
    )
    with pytest.raises(click.ClickException, match="HTTPS"):
        claude_cowork.gateway_base_url("http://router.example/v1")
    with pytest.raises(click.ClickException, match="valid HTTPS"):
        claude_cowork.gateway_base_url("https://[bad/v1")
    with pytest.raises(click.ClickException, match="valid HTTPS"):
        claude_cowork.gateway_base_url("https://router.example:not-a-port/v1")


def test_is_available_answers_quietly_instead_of_raising(monkeypatch):
    # The configure picker calls this to decide whether Cowork is worth
    # offering, so a host that cannot run the setup must produce False
    # rather than the error preflight would raise.
    monkeypatch.setattr(claude_cowork.sys, "platform", "linux")
    assert claude_cowork.is_available() is False

    monkeypatch.setattr(claude_cowork.sys, "platform", "darwin")
    checked = {}

    def run_quiet(command, *, timeout):
        checked["command"] = command
        return 1

    monkeypatch.setattr(claude_cowork, "_run_quiet", run_quiet)
    assert claude_cowork.is_available() is False
    assert checked["command"] == ["open", "-Ra", "Claude"]

    monkeypatch.setattr(claude_cowork, "_run_quiet", lambda *_a, **_k: 0)
    assert claude_cowork.is_available() is True


def test_windows_finds_desktop_in_its_own_or_the_store_package_folders(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(claude_cowork.sys, "platform", "win32")
    monkeypatch.delenv("RAMP_CLAUDE_DESKTOP_APP_SUPPORT", raising=False)
    local, roaming = tmp_path / "Local", tmp_path / "Roaming"
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    build = {"number": 19045}
    monkeypatch.setattr(claude_cowork, "_windows_build", lambda: build["number"])

    assert claude_cowork.is_available() is False
    assert claude_cowork._third_party_root() == local / "Claude-3p"
    assert claude_cowork.state_path().parent == roaming / "Claude"

    packaged = local / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache"
    (packaged / "Local" / "Claude-3p").mkdir(parents=True)
    assert claude_cowork.is_available() is True
    assert claude_cowork._third_party_root() == packaged / "Local" / "Claude-3p"

    # Windows 10 keeps a packaged Desktop on its package copy; Windows 11
    # reads only the direct folder, even when a stale package copy remains.
    (local / "Claude-3p").mkdir()
    assert claude_cowork._third_party_root() == packaged / "Local" / "Claude-3p"
    build["number"] = 22631
    assert claude_cowork._third_party_root() == local / "Claude-3p"

    # Newer Windows Store Desktop migrates 1p user data out of the package
    # into %LOCALAPPDATA%\Claude-Data\<package_family_lower>.
    (packaged / "Roaming" / "Claude").mkdir(parents=True)
    assert claude_cowork.state_path().parent == packaged / "Roaming" / "Claude"
    migrated = local / "Claude-Data" / "claude_pzs8sxrjxfjjc"
    migrated.mkdir(parents=True)
    assert claude_cowork.state_path().parent == migrated


def test_windows_request_quit_prefers_wm_endsession_before_taskkill(monkeypatch):
    monkeypatch.setattr(claude_cowork.sys, "platform", "win32")
    monkeypatch.setattr(claude_cowork, "claude_pids", lambda: [101, 102])
    taskkill_calls = []
    monkeypatch.setattr(
        claude_cowork,
        "_run_quiet",
        lambda cmd, **_k: taskkill_calls.append(cmd) or 0,
    )

    monkeypatch.setattr(claude_cowork, "_windows_request_quit", lambda pids: True)
    assert claude_cowork._request_quit() is True
    assert taskkill_calls == []

    monkeypatch.setattr(claude_cowork, "_windows_request_quit", lambda pids: False)
    assert claude_cowork._request_quit() is True
    assert len(taskkill_calls) == 2


def test_windows_does_not_mistake_claude_code_for_desktop(monkeypatch):
    monkeypatch.setattr(claude_cowork.sys, "platform", "win32")
    listing = b'"Claude.exe","41","Console","1","90 K"\r\n"claude.exe","42","Console","1","80 K"\r\n"Claude.exe","43","Console","1","70 K"\r\n'
    monkeypatch.setattr(
        claude_cowork.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout=listing),
    )
    images = {
        41: r"C:\Program Files\WindowsApps\Claude_1.2.3.0_x64__pzs8sxrjxfjjc\app\Claude.exe",
        42: r"C:\Users\dev\.local\bin\claude.exe",
        43: r"C:\Program Files\WindowsApps\AnthropicPBC.Claude_1.2.3.0_x64__fnn82j28hfe8t\app\Claude.exe",
    }
    monkeypatch.setattr(claude_cowork, "_windows_image_path", images.get)

    assert claude_cowork.claude_pids() == [41, 43]


def test_successful_configuration_requests_a_fresh_cowork_session(
    cowork_host, monkeypatch
):
    launches = []
    monkeypatch.setattr(
        claude_cowork,
        "_launch_claude",
        lambda **kwargs: launches.append(kwargs),
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert launches == [{"fresh_cowork": True}]


def test_fresh_cowork_relaunch_uses_the_cowork_deep_link(monkeypatch):
    commands = []

    def record_run(command, **_kwargs):
        commands.append(command)
        return 0

    monkeypatch.setattr(claude_cowork.sys, "platform", "darwin")
    monkeypatch.setattr(claude_cowork, "_run_quiet", record_run)

    claude_cowork._launch_claude(fresh_cowork=True)

    assert commands == [
        [
            "open",
            "-b",
            claude_cowork.CLAUDE_BUNDLE_ID,
            "claude://cowork/",
        ]
    ]

    opened = []
    monkeypatch.setattr(claude_cowork.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(
        claude_cowork, "_windows_claude_protocol_registered", lambda: True
    )
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    monkeypatch.setattr(
        claude_cowork.subprocess,
        "Popen",
        lambda cmd, **kwargs: opened.append((cmd, kwargs)),
    )

    claude_cowork._launch_claude(fresh_cowork=True)
    claude_cowork._launch_claude()

    assert [cmd for cmd, _kwargs in opened] == [
        [r"C:\Windows\explorer.exe", "claude://cowork/"],
        [r"C:\Windows\explorer.exe", "claude://"],
    ]
    assert all(
        kwargs["stdout"] is subprocess.DEVNULL
        and kwargs["stderr"] is subprocess.DEVNULL
        for _cmd, kwargs in opened
    )
    assert len(commands) == 1


def test_windows_relaunch_reports_failure_when_deep_link_unregistered_or_not_started(
    monkeypatch,
):
    opened = []
    monkeypatch.setattr(claude_cowork.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", r"C:\Windows")
    monkeypatch.setattr(
        claude_cowork.subprocess,
        "Popen",
        lambda cmd, **kwargs: opened.append(cmd),
    )

    # Unregistered protocol (e.g. disableDeepLinkRegistration) fails without spawning Explorer.
    monkeypatch.setattr(
        claude_cowork, "_windows_claude_protocol_registered", lambda: False
    )
    with pytest.raises(click.ClickException, match="could not be reopened"):
        claude_cowork._launch_claude(fresh_cowork=True)
    assert opened == []

    # Registered protocol where Explorer runs but Desktop never starts also reports failure.
    monkeypatch.setattr(
        claude_cowork, "_windows_claude_protocol_registered", lambda: True
    )
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    now = iter([0.0, 0.0, 5.0])
    monkeypatch.setattr(claude_cowork.time, "monotonic", lambda: next(now))
    monkeypatch.setattr(claude_cowork.time, "sleep", lambda _s: None)
    with pytest.raises(click.ClickException, match="could not be reopened"):
        claude_cowork._launch_claude(fresh_cowork=True)
    assert opened == [[r"C:\Windows\explorer.exe", "claude://cowork/"]]


def test_normal_relaunch_does_not_force_a_new_cowork(monkeypatch):
    commands = []

    def record_run(command, **_kwargs):
        commands.append(command)
        return 0

    monkeypatch.setattr(claude_cowork.sys, "platform", "darwin")
    monkeypatch.setattr(claude_cowork, "_run_quiet", record_run)

    claude_cowork._launch_claude()

    assert commands == [["open", "-b", claude_cowork.CLAUDE_BUNDLE_ID]]


def test_transaction_lock_excludes_a_second_holder(cowork_host):
    fcntl = pytest.importorskip("fcntl")
    lock_path = claude_cowork.state_path().parent / ".ramp-router-cowork.lock"

    with claude_cowork.transaction_lock():
        assert_mode(lock_path, 0o600)
        with lock_path.open("a+b") as second:
            with pytest.raises(OSError):
                fcntl.flock(second.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    with claude_cowork.transaction_lock():
        pass


def test_transaction_lock_reports_filesystem_failures(cowork_host, monkeypatch):
    lock_path = claude_cowork.state_path().parent / ".ramp-router-cowork.lock"
    real_open = Path.open

    def deny_lock_file(path, *args, **kwargs):
        if path == lock_path:
            raise PermissionError("permission denied")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", deny_lock_file)

    with pytest.raises(click.ClickException, match="Could not lock.*permission denied"):
        with claude_cowork.transaction_lock():
            pass


def test_private_json_removes_temporary_file_on_interruption(tmp_path, monkeypatch):
    destination = tmp_path / "profile.json"
    monkeypatch.setattr(
        claude_cowork.os,
        "fsync",
        lambda _fd: (_ for _ in ()).throw(KeyboardInterrupt),
    )

    with pytest.raises(KeyboardInterrupt):
        claude_cowork._write_private_json(
            destination, {"inferenceGatewayApiKey": "router-secret"}
        )

    assert not destination.exists()
    assert list(tmp_path.iterdir()) == []


def test_configure_and_unconfigure_hold_the_same_transaction_lock(
    cowork_host, monkeypatch
):
    _root, events = cowork_host

    @contextmanager
    def recording_lock():
        events.append("lock-enter")
        try:
            yield
        finally:
            events.append("lock-exit")

    monkeypatch.setattr(claude_cowork, "transaction_lock", recording_lock)

    claude_cowork.configure("router-secret", "https://router.example/v1")
    claude_cowork.unconfigure()

    assert events == [
        "lock-enter",
        "quit",
        "launch",
        "lock-exit",
        "lock-enter",
        "quit",
        "launch",
        "lock-exit",
    ]


def test_configure_and_unconfigure_restore_the_previous_claude_setup(cowork_host):
    root, events = cowork_host
    third_party = root / "Claude-3p"
    library = third_party / "configLibrary"
    library.mkdir(parents=True)
    desktop_path = third_party / "claude_desktop_config.json"
    meta_path = library / "_meta.json"
    original_desktop = {
        "deploymentMode": "1p",
        "awaitingSignIn": True,
        "unrelated": "keep",
    }
    original_meta = {
        "appliedId": "old-profile",
        "entries": [{"id": "old-profile", "name": "Old provider"}],
        "unrelated": "keep",
    }
    desktop_path.write_text(json.dumps(original_desktop))
    meta_path.write_text(json.dumps(original_meta))

    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )

    assert events == ["quit", "launch"]
    desktop = json.loads(desktop_path.read_text())
    assert desktop == {"deploymentMode": "3p", "unrelated": "keep"}
    profile = json.loads(profile_path.read_text())
    assert profile == {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": "https://router.example",
        "inferenceCredentialKind": "static",
        "inferenceGatewayApiKey": "router-secret",
        "inferenceGatewayAuthScheme": "bearer",
        "inferenceCustomHeaders": {
            "X-Gateway-Client": "claude-cowork",
            "X-Gateway-Ramp-Cli-Version": __version__,
        },
        "modelDiscoveryEnabled": True,
        "claudeAiImport": {
            "enabled": True,
            "bannerBehavior": "show",
            "automatic3pImport": True,
        },
    }
    meta = json.loads(meta_path.read_text())
    assert meta["entries"][:-1] == original_meta["entries"]
    assert meta["entries"][-1] == {
        "id": profile_path.stem,
        "name": "Ramp Router",
    }
    assert meta["appliedId"] == profile_path.stem
    assert meta["unrelated"] == "keep"
    state_text = claude_cowork.state_path().read_text()
    assert "router-secret" not in state_text
    for private_file in (
        desktop_path,
        meta_path,
        profile_path,
        claude_cowork.state_path(),
    ):
        assert_mode(private_file, 0o600)
    assert claude_cowork.configured_api_key() == "router-secret"

    claude_cowork.unconfigure()

    assert events == ["quit", "launch", "quit", "launch"]
    assert json.loads(desktop_path.read_text()) == original_desktop
    assert json.loads(meta_path.read_text()) == original_meta
    assert not profile_path.exists()
    assert not claude_cowork.state_path().exists()


def test_configure_snapshots_settings_after_claude_flushes_on_quit(
    cowork_host, monkeypatch
):
    root, events = cowork_host
    third_party = root / "Claude-3p"
    third_party.mkdir()
    desktop_path = third_party / "claude_desktop_config.json"
    desktop_path.write_text(json.dumps({"deploymentMode": "stale"}))

    def quit_and_flush():
        events.append("quit-and-flush")
        desktop_path.write_text(json.dumps({"deploymentMode": "fresh"}))

    monkeypatch.setattr(claude_cowork, "_quit_claude", quit_and_flush)

    claude_cowork.configure("router-secret", "https://router.example/v1")

    state = json.loads(claude_cowork.state_path().read_text())
    assert state["desktop_config"]["deploymentMode"] == {
        "present": True,
        "value": "fresh",
    }
    assert events == ["quit-and-flush", "launch"]


def test_unconfigure_reads_settings_after_claude_flushes_on_quit(
    cowork_host, monkeypatch
):
    root, events = cowork_host
    claude_cowork.configure("router-secret", "https://router.example/v1")
    desktop_path = root / "Claude-3p" / "claude_desktop_config.json"
    meta_path = root / "Claude-3p" / "configLibrary" / "_meta.json"

    def quit_and_flush():
        events.append("quit-and-flush")
        desktop = json.loads(desktop_path.read_text())
        desktop["flushedOnQuit"] = True
        desktop_path.write_text(json.dumps(desktop))
        meta = json.loads(meta_path.read_text())
        meta["flushedOnQuit"] = True
        meta_path.write_text(json.dumps(meta))

    monkeypatch.setattr(claude_cowork, "_quit_claude", quit_and_flush)

    claude_cowork.unconfigure()

    assert json.loads(desktop_path.read_text()) == {"flushedOnQuit": True}
    assert json.loads(meta_path.read_text()) == {
        "entries": [],
        "flushedOnQuit": True,
    }
    assert events == ["quit", "launch", "quit-and-flush", "launch"]


def test_unconfigure_removes_files_that_configure_created(cowork_host):
    root, _events = cowork_host

    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    claude_cowork.unconfigure()

    assert not (root / "Claude-3p" / "claude_desktop_config.json").exists()
    assert not (root / "Claude-3p" / "configLibrary" / "_meta.json").exists()
    assert not profile_path.exists()


def test_reconfigure_rotates_the_key_without_losing_the_original_snapshot(
    cowork_host,
):
    root, _events = cowork_host
    third_party = root / "Claude-3p"
    third_party.mkdir()
    desktop_path = third_party / "claude_desktop_config.json"
    desktop_path.write_text(json.dumps({"deploymentMode": "1p"}))

    first_profile, _ = claude_cowork.configure(
        "first-secret", "https://router.example/v1"
    )
    second_profile, _ = claude_cowork.configure(
        "second-secret", "https://router.example/v1"
    )

    assert second_profile == first_profile
    assert claude_cowork.configured_api_key() == "second-secret"
    assert "first-secret" not in claude_cowork.state_path().read_text()
    assert "second-secret" not in claude_cowork.state_path().read_text()

    claude_cowork.unconfigure()
    assert json.loads(desktop_path.read_text()) == {"deploymentMode": "1p"}


def test_interrupted_reconfigure_restores_the_previous_receipt_and_profile(
    cowork_host, monkeypatch
):
    _root, events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "first-secret", "https://router.example/v1"
    )
    previous_state = claude_cowork.state_path().read_text()
    real_write = claude_cowork._write_private_json
    interrupted = False

    def interrupt_before_profile(path, value):
        nonlocal interrupted
        if path == profile_path and not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        real_write(path, value)

    monkeypatch.setattr(claude_cowork, "_write_private_json", interrupt_before_profile)

    with pytest.raises(KeyboardInterrupt):
        claude_cowork.configure("second-secret", "https://router.example/v1")

    assert claude_cowork.state_path().read_text() == previous_state
    assert claude_cowork.configured_api_key() == "first-secret"
    assert (
        json.loads(profile_path.read_text())["inferenceGatewayApiKey"] == "first-secret"
    )
    assert events == ["quit", "launch", "quit", "launch"]


def test_interrupted_unconfigure_restores_all_router_files(cowork_host, monkeypatch):
    root, events = cowork_host
    third_party = root / "Claude-3p"
    third_party.mkdir()
    library = third_party / "configLibrary"
    library.mkdir()
    desktop_path = third_party / "claude_desktop_config.json"
    meta_path = library / "_meta.json"
    desktop_path.write_text(json.dumps({"deploymentMode": "1p"}))
    meta_path.write_text(json.dumps({"entries": [], "appliedId": ""}))
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    before = {
        path: path.read_text()
        for path in (
            desktop_path,
            meta_path,
            profile_path,
            claude_cowork.state_path(),
        )
    }
    real_write = claude_cowork._write_private_json
    interrupted = False

    def interrupt_before_meta(path, value):
        nonlocal interrupted
        if path == meta_path and not interrupted:
            interrupted = True
            raise KeyboardInterrupt
        real_write(path, value)

    monkeypatch.setattr(claude_cowork, "_write_private_json", interrupt_before_meta)

    with pytest.raises(KeyboardInterrupt):
        claude_cowork.unconfigure()

    for path, contents in before.items():
        assert path.read_text() == contents
    assert claude_cowork.configured_api_key() == "router-secret"
    assert events == ["quit", "launch", "quit", "launch"]


@pytest.mark.parametrize(
    "changes",
    [
        {"custom": True},
        {"inferenceGatewayBaseUrl": "https://different.example"},
        {"inferenceGatewayApiKey": "__sealed__:v1:unverified"},
        {"inferenceGatewayApiKey": "replacement-secret"},
        {"inferenceGatewayApiKey": None},
    ],
)
def test_unconfigure_removes_the_recorded_profile_despite_changes(cowork_host, changes):
    _root, events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    profile = json.loads(profile_path.read_text())
    profile.update(changes)
    profile_path.write_text(json.dumps(profile))

    claude_cowork.unconfigure()

    assert not profile_path.exists()
    assert not claude_cowork.state_path().exists()
    assert events == ["quit", "launch", "quit", "launch"]


@pytest.mark.parametrize("recorded_version", ["0.1.0", None])
def test_unconfigure_removes_a_profile_written_by_another_cli_version(
    cowork_host, recorded_version
):
    # The version header is telemetry the CLI wrote, not a user edit: a
    # profile from before the upgrade (or before the header existed) must
    # still be recognized as ours to remove.
    _root, _events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    profile = json.loads(profile_path.read_text())
    if recorded_version is None:
        del profile["inferenceCustomHeaders"]["X-Gateway-Ramp-Cli-Version"]
    else:
        profile["inferenceCustomHeaders"]["X-Gateway-Ramp-Cli-Version"] = (
            recorded_version
        )
    profile_path.write_text(json.dumps(profile))

    claude_cowork.unconfigure()

    assert not profile_path.exists()
    assert not claude_cowork.state_path().exists()


def test_unconfigure_cleans_up_an_interrupted_receipt_without_a_profile(cowork_host):
    _root, events = cowork_host
    state = claude_cowork._new_state("router-secret", "https://router.example/v1")
    claude_cowork._write_private_json(claude_cowork.state_path(), state)

    claude_cowork.unconfigure()

    assert not claude_cowork.state_path().exists()
    assert events == ["quit", "launch"]


def test_unconfigure_uses_entry_order_when_the_prior_profile_is_gone(cowork_host):
    root, _events = cowork_host
    library = root / "Claude-3p" / "configLibrary"
    library.mkdir(parents=True)
    meta_path = library / "_meta.json"
    meta_path.write_text(
        json.dumps(
            {
                "appliedId": "missing-profile",
                "entries": [
                    {"id": "first-profile", "name": "First provider"},
                    {"id": "second-profile", "name": "Second provider"},
                ],
            }
        )
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")
    claude_cowork.unconfigure()

    assert json.loads(meta_path.read_text())["appliedId"] == "first-profile"


def test_unconfigure_preserves_an_absent_applied_id(cowork_host):
    root, _events = cowork_host
    library = root / "Claude-3p" / "configLibrary"
    library.mkdir(parents=True)
    meta_path = library / "_meta.json"
    original_meta = {
        "entries": [{"id": "old-profile", "name": "Old provider"}],
        "unrelated": "keep",
    }
    meta_path.write_text(json.dumps(original_meta))

    claude_cowork.configure("router-secret", "https://router.example/v1")
    claude_cowork.unconfigure()

    assert json.loads(meta_path.read_text()) == original_meta


def test_unconfigure_preserves_metadata_added_after_cli_created_the_library(
    cowork_host,
):
    root, _events = cowork_host
    meta_path = root / "Claude-3p" / "configLibrary" / "_meta.json"

    claude_cowork.configure("router-secret", "https://router.example/v1")
    meta = json.loads(meta_path.read_text())
    meta["newMetadata"] = {"keep": True}
    meta_path.write_text(json.dumps(meta))

    claude_cowork.unconfigure()

    assert json.loads(meta_path.read_text()) == {
        "entries": [],
        "newMetadata": {"keep": True},
    }


def test_unconfigure_uses_a_restore_specific_relaunch_error(cowork_host, monkeypatch):
    _root, _events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )

    def fail_launch(*, failure_message=None):
        raise click.ClickException(failure_message or "wrong setup message")

    monkeypatch.setattr(claude_cowork, "_launch_claude", fail_launch)

    with pytest.raises(click.ClickException, match="removed.*previous Cowork settings"):
        claude_cowork.unconfigure()

    assert not profile_path.exists()
    assert not claude_cowork.state_path().exists()


def test_unconfigure_preserves_shared_settings_after_the_active_profile_changes(
    cowork_host,
):
    root, _events = cowork_host
    third_party = root / "Claude-3p"
    library = third_party / "configLibrary"
    library.mkdir(parents=True)
    desktop_path = third_party / "claude_desktop_config.json"
    meta_path = library / "_meta.json"
    desktop_path.write_text(
        json.dumps({"deploymentMode": "1p", "awaitingSignIn": True})
    )
    meta_path.write_text(
        json.dumps(
            {
                "appliedId": "old-profile",
                "entries": [{"id": "old-profile", "name": "Old provider"}],
            }
        )
    )

    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    desktop_path.write_text(
        json.dumps({"deploymentMode": "3p", "awaitingSignIn": False})
    )
    meta = json.loads(meta_path.read_text())
    meta["appliedId"] = "old-profile"
    meta_path.write_text(json.dumps(meta))

    claude_cowork.unconfigure()

    assert json.loads(desktop_path.read_text()) == {
        "deploymentMode": "3p",
        "awaitingSignIn": False,
    }
    assert json.loads(meta_path.read_text()) == {
        "appliedId": "old-profile",
        "entries": [{"id": "old-profile", "name": "Old provider"}],
    }
    assert not profile_path.exists()
    assert not claude_cowork.state_path().exists()


def test_unconfigure_preserves_shared_values_changed_while_router_is_active(
    cowork_host,
):
    root, _events = cowork_host
    third_party = root / "Claude-3p"
    third_party.mkdir()
    desktop_path = third_party / "claude_desktop_config.json"
    desktop_path.write_text(
        json.dumps({"deploymentMode": "1p", "awaitingSignIn": True})
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")
    desktop_path.write_text(
        json.dumps({"deploymentMode": "managed", "awaitingSignIn": False})
    )

    claude_cowork.unconfigure()

    assert json.loads(desktop_path.read_text()) == {
        "deploymentMode": "managed",
        "awaitingSignIn": False,
    }


@pytest.mark.parametrize("connector_binding", [None, "a" * 32])
def test_failed_configure_rolls_back_partial_files_and_reopens_claude(
    cowork_host, monkeypatch, connector_binding
):
    root, events = cowork_host
    third_party = root / "Claude-3p"
    library = third_party / "configLibrary"
    library.mkdir(parents=True)
    desktop_path = third_party / "claude_desktop_config.json"
    meta_path = library / "_meta.json"
    desktop_path.write_text(json.dumps({"deploymentMode": "1p"}))
    meta_path.write_text(json.dumps({"appliedId": "", "entries": []}))
    real_write = claude_cowork._write_private_json
    failed = False

    def fail_once(path, value):
        nonlocal failed
        if path == meta_path and not failed:
            failed = True
            raise OSError("disk full")
        real_write(path, value)

    monkeypatch.setattr(claude_cowork, "_write_private_json", fail_once)
    monkeypatch.setattr(harnesses, "_executable", lambda: "/usr/local/bin/ramp")

    with pytest.raises(click.ClickException, match="Could not configure"):
        claude_cowork.configure(
            "router-secret",
            "https://router.example/v1",
            connector_binding=connector_binding,
        )

    assert json.loads(desktop_path.read_text()) == {"deploymentMode": "1p"}
    assert json.loads(meta_path.read_text()) == {"appliedId": "", "entries": []}
    assert not claude_cowork.state_path().exists()
    assert list(library.glob("*.json")) == [meta_path]
    assert events == ["quit", "launch"]


def test_setup_file_is_validated_without_exposing_its_key(tmp_path):
    setup_path = tmp_path / "setup.json"
    setup_path.write_text(
        json.dumps(
            {
                "version": 1,
                "name": "Ramp Router",
                "base_url": "https://router.example/v1",
                "api_key": "router-secret",
            }
        )
    )

    assert claude_cowork.read_setup_file(setup_path) == (
        "https://router.example/v1",
        "router-secret",
    )

    setup_path.write_text("{}")
    with pytest.raises(click.ClickException) as error:
        claude_cowork.read_setup_file(setup_path)
    assert "router-secret" not in str(error.value)


# The ids below mirror Router's actual rename history for one model: the
# selector state written before a rename keeps the old id, and Claude sizes
# unrecognized ids at its 200k unknown-model fallback instead of the model's
# real window.
CURRENT_MODEL_IDS = (
    "claude-opus-5",
    "claude-fable-router-5-6-sol-419255[1m]",
    "claude-fable-router-model-1e3b36d63ed19af0[1m]",
    "claude-fable-router-model-44968622fb48d054",
)


def _account_settings_path(root: Path) -> Path:
    return (
        root
        / "Claude-3p"
        / "local-agent-mode-sessions"
        / "1bcd7467"
        / "00000000"
        / "cowork_account_settings.json"
    )


def _write_stale_selector_state(root: Path) -> Path:
    path = _account_settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "__created_at": "2026-08-15T22:23:31.085Z",
                "__model_selector_state": {
                    "cowork": {"model": "claude-router-5-6-sol-419255"},
                    "code": {
                        "model": "claude-router-5-6-sol-419255[1m]",
                        "thinking_by_model": {
                            "claude-router-model-1e3b36d63ed19af0": {
                                "type": "effort",
                                "effort": "high",
                            }
                        },
                    },
                },
            }
        )
    )
    return path


@pytest.mark.parametrize(
    ("persisted", "expected"),
    [
        # Already current: nothing to do.
        ("claude-fable-router-5-6-sol-419255[1m]", None),
        # Same id without the 1M marker: restore the marker.
        (
            "claude-fable-router-5-6-sol-419255",
            "claude-fable-router-5-6-sol-419255[1m]",
        ),
        # Renamed prefix: join on the catalog hash the id ends with.
        ("claude-router-5-6-sol-419255", "claude-fable-router-5-6-sol-419255[1m]"),
        # A longer digest generation of the same catalog hash still joins.
        (
            "claude-router-accounts-fireworks-models-kimi-k3-1e3b36[1m]",
            "claude-fable-router-model-1e3b36d63ed19af0[1m]",
        ),
        # Anthropic ids have no hash token and never remap.
        ("claude-opus-4-8", None),
        # An id Router no longer serves at all is left alone.
        ("claude-router-model-ffffff", None),
    ],
)
def test_resolve_current_model_id_joins_on_the_catalog_hash(persisted, expected):
    assert (
        claude_cowork._resolve_current_model_id(persisted, CURRENT_MODEL_IDS)
        == expected
    )


def test_resolve_current_model_id_refuses_an_ambiguous_join():
    current = (
        "claude-fable-router-model-419255aaaaaaaaaa[1m]",
        "claude-fable-router-5-6-sol-419255[1m]",
    )
    assert (
        claude_cowork._resolve_current_model_id("claude-router-5-6-sol-419255", current)
        is None
    )


def test_configure_migrates_stale_model_selections(cowork_host):
    tmp_path, _events = cowork_host
    settings_path = _write_stale_selector_state(tmp_path)

    _, migrated = claude_cowork.configure(
        "router-secret",
        "https://router.example/v1",
        model_ids=CURRENT_MODEL_IDS,
    )

    selector = json.loads(settings_path.read_text())["__model_selector_state"]
    assert selector["cowork"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"
    assert selector["code"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"
    assert selector["code"]["thinking_by_model"] == {
        "claude-fable-router-model-1e3b36d63ed19af0[1m]": {
            "type": "effort",
            "effort": "high",
        }
    }
    assert [(change["surface"], change["field"]) for change in migrated] == [
        ("cowork", "model"),
        ("code", "model"),
        ("code", "thinking_by_model"),
    ]
    assert all(change["path"] == str(settings_path) for change in migrated)


def test_configure_without_model_ids_leaves_selections_alone(cowork_host):
    tmp_path, _events = cowork_host
    settings_path = _write_stale_selector_state(tmp_path)
    before = settings_path.read_text()

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert settings_path.read_text() == before


def test_configure_skips_selector_documents_it_cannot_read(cowork_host):
    tmp_path, _events = cowork_host
    broken = _account_settings_path(tmp_path)
    broken.parent.mkdir(parents=True, exist_ok=True)
    broken.write_text("not json")

    _, migrated = claude_cowork.configure(
        "router-secret",
        "https://router.example/v1",
        model_ids=CURRENT_MODEL_IDS,
    )

    assert migrated == ()
    assert broken.read_text() == "not json"


def test_migrate_model_selections_waits_for_claude_to_close(cowork_host, monkeypatch):
    tmp_path, _events = cowork_host
    settings_path = _write_stale_selector_state(tmp_path)
    before = settings_path.read_text()
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)

    outcome = claude_cowork.migrate_model_selections(CURRENT_MODEL_IDS)

    assert outcome.skipped_while_running
    assert outcome.migrated == ()
    assert settings_path.read_text() == before


def test_migrate_model_selections_heals_stale_ids_while_claude_is_closed(
    cowork_host, monkeypatch
):
    tmp_path, _events = cowork_host
    settings_path = _write_stale_selector_state(tmp_path)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    outcome = claude_cowork.migrate_model_selections(CURRENT_MODEL_IDS)

    assert not outcome.skipped_while_running
    assert len(outcome.migrated) == 3
    selector = json.loads(settings_path.read_text())["__model_selector_state"]
    assert selector["cowork"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"


def _write_current_selector_state(root: Path, cowork="claude-opus-5") -> Path:
    path = _account_settings_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {
                "__model_selector_state": {
                    "cowork": {"model": cowork},
                    "code": {
                        "model": "claude-opus-5",
                        "thinking_by_model": {"claude-opus-5": {"effort": "low"}},
                    },
                }
            }
        )
    )
    return path


def _selector(path: Path) -> dict:
    return json.loads(path.read_text())["__model_selector_state"]


def test_set_default_model_selects_it_on_every_surface_while_closed(cowork_host):
    tmp_path, _events = cowork_host
    path = _write_current_selector_state(tmp_path)

    assert (
        claude_cowork.set_default_model("claude-fable-router-5-6-sol-419255[1m]")
        == "applied"
    )

    selector = _selector(path)
    assert selector["cowork"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"
    assert selector["code"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"
    # Per-model thinking settings are Desktop's own and stay put.
    assert selector["code"]["thinking_by_model"] == {"claude-opus-5": {"effort": "low"}}
    assert (
        claude_cowork.set_default_model("claude-fable-router-5-6-sol-419255[1m]")
        == "unchanged"
    )
    assert not claude_cowork._pending_model_path().exists()


def test_set_default_model_leaves_desktop_without_selections_alone(cowork_host):
    assert claude_cowork.set_default_model("claude-opus-5") == "no_selections"
    assert not claude_cowork._pending_model_path().exists()


def test_set_default_model_waits_for_desktop_to_close(cowork_host, monkeypatch):
    tmp_path, _events = cowork_host
    path = _write_current_selector_state(tmp_path)
    before = path.read_text()
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)

    assert (
        claude_cowork.set_default_model("claude-fable-router-5-6-sol-419255[1m]")
        == "pending"
    )
    # A running Desktop rewrites the file from memory, so it isn't touched now.
    assert path.read_text() == before

    assert claude_cowork.migrate_model_selections(
        CURRENT_MODEL_IDS
    ).skipped_while_running
    assert path.read_text() == before

    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    outcome = claude_cowork.migrate_model_selections(CURRENT_MODEL_IDS)

    assert outcome.applied_default_model == "claude-fable-router-5-6-sol-419255[1m]"
    assert (
        _selector(path)["cowork"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"
    )
    assert _selector(path)["code"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"
    assert not claude_cowork._pending_model_path().exists()


def test_cancel_pending_default_model(cowork_host, monkeypatch):
    tmp_path, _events = cowork_host
    _write_current_selector_state(tmp_path)
    claude_cowork.cancel_pending_default_model()  # nothing waiting is fine
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    claude_cowork.set_default_model("claude-opus-5-5")

    claude_cowork.cancel_pending_default_model()

    assert not claude_cowork._pending_model_path().exists()


def test_pending_default_model_yields_to_a_newer_pick_in_desktop(
    cowork_host, monkeypatch
):
    tmp_path, _events = cowork_host
    path = _write_current_selector_state(tmp_path)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    claude_cowork.set_default_model("claude-fable-router-5-6-sol-419255[1m]")

    # Afterwards, the user picks another model for Cowork in Desktop itself.
    settings = json.loads(path.read_text())
    settings["__model_selector_state"]["cowork"]["model"] = (
        "claude-fable-router-model-44968622fb48d054"
    )
    path.write_text(json.dumps(settings))
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    claude_cowork.migrate_model_selections(CURRENT_MODEL_IDS)

    selector = _selector(path)
    assert selector["cowork"]["model"] == "claude-fable-router-model-44968622fb48d054"
    assert selector["code"]["model"] == "claude-fable-router-5-6-sol-419255[1m]"


def test_pending_default_model_is_dropped_once_router_stops_serving_it(
    cowork_host, monkeypatch
):
    tmp_path, _events = cowork_host
    path = _write_current_selector_state(tmp_path)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    claude_cowork.set_default_model("claude-retired")
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    outcome = claude_cowork.migrate_model_selections(CURRENT_MODEL_IDS)

    assert outcome.applied_default_model is None
    assert _selector(path)["cowork"]["model"] == "claude-opus-5"
    assert not claude_cowork._pending_model_path().exists()


def test_reconfiguring_desktop_drops_a_pending_default_model(cowork_host, monkeypatch):
    tmp_path, _events = cowork_host
    path = _write_current_selector_state(tmp_path)
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    claude_cowork.set_default_model("claude-fable-router-5-6-sol-419255[1m]")
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)

    claude_cowork.configure(
        "router-secret", "https://router.example/v1", model_ids=CURRENT_MODEL_IDS
    )

    assert not claude_cowork._pending_model_path().exists()
    assert _selector(path)["cowork"]["model"] == "claude-opus-5"


def test_desktop_model_id_joins_claude_code_aliases_on_the_request_name_hash():
    desktop = (
        "claude-opus-5-5[1m]",
        "claude-router-model-337fe3cfc464fa96[1m]",
        "claude-router-model-337fe3cfc464fa96",
        "claude-router-model-0730793ae2283796",
    )
    join = claude_cowork.desktop_model_id
    # Anthropic names are shared as-is.
    assert join("claude-opus-5-5[1m]", desktop) == "claude-opus-5-5[1m]"
    # Router aliases join on the hash, keeping the 1M marker the user chose.
    assert join("claude-router-ramp-opus-5-5-337fe3[1m]", desktop) == (
        "claude-router-model-337fe3cfc464fa96[1m]"
    )
    assert join("claude-router-ramp-opus-5-5-337fe3", desktop) == (
        "claude-router-model-337fe3cfc464fa96"
    )
    assert join("claude-router-ramp-haiku-4-5-073079", desktop) == (
        "claude-router-model-0730793ae2283796"
    )
    assert join("claude-router-ramp-sonnet-5-ac8a1c[1m]", desktop) is None
    assert join("claude-opus-4-20250514", desktop) is None


def test_resolve_current_model_id_never_hash_joins_anthropic_dated_ids():
    # Anthropic's dated ids end in an all-hex segment too; only ids carrying
    # Router's generated naming scheme may join on the catalog hash.
    current = ("claude-fable-router-model-20250514abc[1m]",)
    assert (
        claude_cowork._resolve_current_model_id("claude-opus-4-20250514", current)
        is None
    )
    # And a Router-shaped stale id never joins to a non-Router candidate.
    assert (
        claude_cowork._resolve_current_model_id(
            "claude-router-model-20250514", ("claude-opus-4-20250514abc",)
        )
        is None
    )


def test_migrate_model_selections_aborts_when_claude_launches_mid_pass(
    cowork_host, monkeypatch
):
    tmp_path, _events = cowork_host
    settings_path = _write_stale_selector_state(tmp_path)
    before = settings_path.read_text()
    # Not running at the outer gate, then running again by the pre-write check.
    answers = iter([False, True])
    monkeypatch.setattr(
        claude_cowork, "_claude_is_running", lambda: next(answers, True)
    )

    outcome = claude_cowork.migrate_model_selections(CURRENT_MODEL_IDS)

    assert outcome.skipped_while_running
    assert outcome.migrated == ()
    assert settings_path.read_text() == before


def test_configure_aborts_the_migration_when_claude_relaunches_mid_pass(
    cowork_host, monkeypatch
):
    # A manual Desktop launch between configure's quit and the selector
    # rewrite aborts the remaining writes; configure itself still succeeds.
    tmp_path, _events = cowork_host
    settings_path = _write_stale_selector_state(tmp_path)
    before = settings_path.read_text()
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)

    profile_path, migrated = claude_cowork.configure(
        "router-secret",
        "https://router.example/v1",
        model_ids=CURRENT_MODEL_IDS,
    )

    assert profile_path.exists()
    assert migrated == ()
    assert settings_path.read_text() == before


def test_configured_gateway_base_url_rejects_endpoint_drift(cowork_host):
    tmp_path, _events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    assert claude_cowork.configured_gateway_base_url() == "https://router.example"

    profile = json.loads(profile_path.read_text())
    profile["inferenceGatewayBaseUrl"] = "https://elsewhere.example"
    profile_path.write_text(json.dumps(profile))

    with pytest.raises(click.ClickException) as error:
        claude_cowork.configured_gateway_base_url()
    assert "endpoint changed after setup" in error.value.message


def test_migrate_gateway_base_url_keeps_the_original_restore_snapshot(cowork_host):
    _, events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router-api.ramp.com/v1"
    )
    original_state = json.loads(claude_cowork.state_path().read_text())
    original_profile = json.loads(profile_path.read_text())
    events.clear()

    assert claude_cowork.migrate_gateway_base_url(
        "https://router-api.ramp.com", "https://api.router.com"
    )
    assert events == []
    assert claude_cowork.configured_gateway_base_url() == "https://api.router.com"
    assert json.loads(profile_path.read_text()) == {
        **original_profile,
        "inferenceGatewayBaseUrl": "https://api.router.com",
    }
    state = json.loads(claude_cowork.state_path().read_text())
    receipt = {"credential_marker", "credential_ref"}
    assert {k: v for k, v in state.items() if k not in receipt} == {
        **{k: v for k, v in original_state.items() if k not in receipt},
        "gateway_base_url": "https://api.router.com",
    }
    # The key's local token is re-registered for the new host.
    assert state["credential_ref"] != original_state["credential_ref"]
    assert claude_cowork.configured_router_connection()[0] == "router-secret"
    assert not claude_cowork.migrate_gateway_base_url(
        "https://router-api.ramp.com", "https://api.router.com"
    )


def test_migrate_gateway_base_url_skips_running_or_edited_profiles(
    cowork_host, monkeypatch
):
    _, events = cowork_host
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router-api.ramp.com/v1"
    )
    events.clear()
    before = profile_path.read_text()
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    assert not claude_cowork.migrate_gateway_base_url(
        "https://router-api.ramp.com", "https://api.router.com"
    )
    assert profile_path.read_text() == before
    assert events == []

    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    profile = json.loads(before)
    profile["inferenceGatewayBaseUrl"] = "https://user.example"
    profile_path.write_text(json.dumps(profile))
    with pytest.raises(click.ClickException, match="profile changed after setup"):
        claude_cowork.migrate_gateway_base_url(
            "https://router-api.ramp.com", "https://api.router.com"
        )
    assert json.loads(profile_path.read_text()) == profile


def test_migrate_gateway_base_url_restores_profile_when_receipt_write_fails(
    cowork_host, monkeypatch
):
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router-api.ramp.com/v1"
    )
    original_profile = profile_path.read_text()
    original_state = claude_cowork.state_path().read_text()
    write = claude_cowork._write_private_json
    failed = False

    def fail_once(path, value):
        nonlocal failed
        if path == claude_cowork.state_path() and not failed:
            failed = True
            raise OSError("disk full")
        write(path, value)

    monkeypatch.setattr(claude_cowork, "_write_private_json", fail_once)
    with pytest.raises(click.ClickException, match="Could not migrate"):
        claude_cowork.migrate_gateway_base_url(
            "https://router-api.ramp.com", "https://api.router.com"
        )
    assert profile_path.read_text() == original_profile
    assert claude_cowork.state_path().read_text() == original_state


def _write_code_session(
    root: Path,
    data_dir: str,
    scope: str,
    session_id: str,
    cli_session_id: str,
    *,
    title: str,
    last_activity_at: int,
) -> Path:
    path = root / data_dir / "claude-code-sessions" / scope / f"local_{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    config = root / data_dir / "config.json"
    if not config.exists():
        config.write_text(json.dumps({"lastKnownAccountUuid": scope.split("/")[0]}))
    path.write_text(
        json.dumps(
            {
                "sessionId": f"local_{session_id}",
                "cliSessionId": cli_session_id,
                "title": title,
                "lastActivityAt": last_activity_at,
            }
        )
    )
    return path


def _sync_as(setup: str | None = "acct") -> int:
    """Sync as if Router was set up from ``setup`` (None: no receipt)."""
    return claude_cowork._sync_code_sessions(
        {"first_party_account": setup} if setup else None
    )


def _code_session_titles(root: Path, data_dir: str) -> dict[str, str]:
    return {
        entry["cliSessionId"]: entry["title"]
        for entry in (
            json.loads(path.read_text())
            for path in (root / data_dir / "claude-code-sessions").glob(
                "*/*/local_*.json"
            )
        )
    }


def test_configure_and_unconfigure_carry_code_sessions_across_modes(cowork_host):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Before", last_activity_at=1
    )
    _write_code_session(
        root,
        "Claude-3p",
        "3p/org",
        "z",
        "cli-z",
        title="Old 3p",
        last_activity_at=1,
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert _code_session_titles(root, "Claude-3p") == {
        "cli-a": "Before",
        "cli-z": "Old 3p",
    }
    copied = root / "Claude-3p/claude-code-sessions/3p/org/local_a.json"
    assert_mode(copied, 0o600)

    # Work continues in third-party mode, then Router is removed.
    _write_code_session(
        root,
        "Claude-3p",
        "3p/org",
        "b",
        "cli-b",
        title="During",
        last_activity_at=2,
    )
    _write_code_session(
        root,
        "Claude-3p",
        "3p/org",
        "a",
        "cli-a",
        title="Renamed",
        last_activity_at=3,
    )

    claude_cowork.unconfigure()

    assert _code_session_titles(root, "Claude") == {
        "cli-a": "Renamed",
        "cli-b": "During",
    }
    assert claude_cowork._session_owners()["cli-z"] == ""
    # Entries already present are updated in place rather than duplicated.
    assert (
        len(list((root / "Claude/claude-code-sessions").glob("*/*/local_a.json"))) == 1
    )


@pytest.mark.parametrize("sync", ["refresh", "unconfigure"])
def test_first_setup_records_empty_session_baseline_before_router_sign_in(
    cowork_host, sync
):
    root, _events = cowork_host
    (root / "Claude/claude-code-sessions/acct/org").mkdir(parents=True)
    (root / "Claude/config.json").write_text('{"lastKnownAccountUuid": "acct"}')

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert not (root / "Claude-3p/config.json").exists()
    assert claude_cowork._session_owners() == {}
    # Desktop's first Router launch creates its account and a new session.
    _write_code_session(
        root, "Claude-3p", "3p/org", "n", "cli-n", title="New", last_activity_at=1
    )
    if sync == "refresh":
        assert claude_cowork.sync_code_sessions() == 1
    else:
        claude_cowork.unconfigure()

    assert _code_session_titles(root, "Claude") == {"cli-n": "New"}
    assert claude_cowork._session_owners() == {"cli-n": "acct"}


@pytest.mark.parametrize("sync", ["refresh", "unconfigure"])
def test_first_setup_mirrors_code_sessions_via_ant_did(cowork_host, sync):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Before", last_activity_at=1
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert not (root / "Claude-3p/config.json").exists()
    ant_did_path = root / "Claude-3p/ant-did"
    assert ant_did_path.exists()
    assert_mode(ant_did_path, 0o600)
    ant_did = base64.b64decode(ant_did_path.read_text().strip()).decode("utf-8")
    assert str(uuid.UUID(ant_did)) == ant_did

    copied = (
        root
        / "Claude-3p"
        / "claude-code-sessions"
        / ant_did
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / "local_a.json"
    )
    assert copied.exists()
    assert_mode(copied, 0o600)
    assert _code_session_titles(root, "Claude-3p") == {"cli-a": "Before"}
    assert claude_cowork._session_owners() == {"cli-a": "acct"}

    # Desktop creates a new 3P session using ant-did without writing config.json.
    new_session = (
        root
        / "Claude-3p"
        / "claude-code-sessions"
        / ant_did
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / "local_n.json"
    )
    new_session.write_text(
        json.dumps(
            {
                "sessionId": "local_n",
                "cliSessionId": "cli-n",
                "title": "From 3p",
                "lastActivityAt": 2,
            }
        )
    )
    if sync == "refresh":
        assert claude_cowork.sync_code_sessions() == 1
    else:
        claude_cowork.unconfigure()

    assert _code_session_titles(root, "Claude") == {
        "cli-a": "Before",
        "cli-n": "From 3p",
    }
    assert claude_cowork._session_owners() == {"cli-a": "acct", "cli-n": "acct"}


def test_code_session_sync_reuses_existing_ant_did_without_config_json(cowork_host):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Mine", last_activity_at=1
    )
    known = "11111111-2222-4333-8444-555555555555"
    ant_did_path = root / "Claude-3p/ant-did"
    ant_did_path.parent.mkdir(parents=True, exist_ok=True)
    encoded = base64.b64encode(known.encode("utf-8")).decode("ascii")
    ant_did_path.write_text(encoded)

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert ant_did_path.read_text() == encoded
    copied = (
        root
        / "Claude-3p"
        / "claude-code-sessions"
        / known
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / "local_a.json"
    )
    assert copied.exists()
    assert _code_session_titles(root, "Claude-3p") == {"cli-a": "Mine"}


def test_code_session_sync_does_not_overwrite_corrupt_ant_did(cowork_host):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Mine", last_activity_at=1
    )
    ant_did_path = root / "Claude-3p/ant-did"
    ant_did_path.parent.mkdir(parents=True, exist_ok=True)
    ant_did_path.write_text("not-base64!!!")

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert ant_did_path.read_text() == "not-base64!!!"
    assert not (root / "Claude-3p/claude-code-sessions").exists()


def test_code_session_sync_does_not_create_ant_did_while_desktop_runs(
    cowork_host, monkeypatch
):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Mine", last_activity_at=1
    )
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)

    assert _sync_as("acct") == 0
    assert not (root / "Claude-3p/ant-did").exists()


def _write_desktop_skill(
    root: Path,
    mode: str,
    org: str,
    account: str,
    name: str,
    *,
    creator_type: str = "user",
    source: str | None = None,
    skill_id: str | None = None,
    sync_managed: bool | None = None,
    enabled: bool = True,
    description: str = "Custom skill",
    display_name: str | None = None,
    body: str = "# Skill\n",
    extra_files: dict[str, str] | None = None,
    write_config: bool = True,
) -> Path:
    if write_config:
        cfg = root / mode / "config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"lastKnownAccountUuid": account}))
    plugin_root = (
        root / mode / "local-agent-mode-sessions/skills-plugin" / org / account
    )
    skill_dir = plugin_root / "skills" / name
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(body)
    for rel, content in (extra_files or {}).items():
        extra = skill_dir / rel
        extra.parent.mkdir(parents=True, exist_ok=True)
        extra.write_text(content)
    manifest_path = plugin_root / "manifest.json"
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text())
    else:
        manifest = {"lastUpdated": 1, "skills": []}
    entry: dict[str, object] = {
        "skillId": skill_id or name,
        "name": name,
        "description": description,
        "creatorType": creator_type,
        "updatedAt": "2026-12-17T10:00:00.000Z",
        "enabled": enabled,
    }
    if source is not None:
        entry["source"] = source
    if sync_managed is not None:
        entry["syncManaged"] = sync_managed
    if display_name is not None:
        entry["displayName"] = display_name
    manifest["skills"].append(entry)
    manifest_path.write_text(json.dumps(manifest))
    return skill_dir


def test_first_setup_mirrors_custom_skills_without_code_sessions(cowork_host):
    root, _events = cowork_host
    _write_desktop_skill(
        root,
        "Claude",
        "org-1p",
        "acct",
        "sales-brief",
        description="Write a sales brief",
        display_name="Sales Brief",
        body="# Sales Brief\n",
        extra_files={"scripts/format.py": "print('ok')\n"},
    )
    _write_desktop_skill(
        root,
        "Claude",
        "org-1p",
        "acct",
        "docs",
        creator_type="anthropic",
        source="anthropic-example",
        body="# Built-in docs\n",
    )
    _write_desktop_skill(
        root,
        "Claude",
        "org-1p",
        "acct",
        "pdf",
        creator_type="user",
        skill_id="bundled:pdf",
        body="# Bundled pdf\n",
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    ant_did_path = root / "Claude-3p/ant-did"
    assert ant_did_path.exists()
    assert_mode(ant_did_path, 0o600)
    ant_did = base64.b64decode(ant_did_path.read_text().strip()).decode("utf-8")
    assert str(uuid.UUID(ant_did)) == ant_did

    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / ant_did
    )
    manifest = json.loads((third_plugin / "manifest.json").read_text())
    assert [s["name"] for s in manifest["skills"]] == ["sales-brief"]
    entry = manifest["skills"][0]
    assert entry["creatorType"] == "user"
    assert entry["syncManaged"] is False
    assert entry["description"] == "Write a sales brief"
    assert entry["displayName"] == "Sales Brief"
    assert entry["enabled"] is True
    assert (
        third_plugin / "skills/sales-brief/SKILL.md"
    ).read_text() == "# Sales Brief\n"
    assert (
        third_plugin / "skills/sales-brief/scripts/format.py"
    ).read_text() == "print('ok')\n"
    assert not (third_plugin / "skills/docs").exists()
    assert not (third_plugin / "skills/pdf").exists()


def test_custom_skill_sync_merges_without_overwriting_existing_3p_skills(cowork_host):
    root, _events = cowork_host
    _write_desktop_skill(
        root, "Claude", "org-1p", "acct", "ExistingSkill", body="# From 1P\n"
    )
    _write_desktop_skill(
        root, "Claude", "org-1p", "acct", "new-skill", body="# New from 1P\n"
    )
    third_org = claude_cowork._DEFAULT_THIRD_PARTY_ORG
    _write_desktop_skill(
        root,
        "Claude-3p",
        third_org,
        "third-acct",
        "docx",
        creator_type="anthropic",
        source="anthropic",
        skill_id="bundled:docx",
        body="# Bundled\n",
    )
    _write_desktop_skill(
        root,
        "Claude-3p",
        third_org,
        "third-acct",
        "existingskill",
        sync_managed=False,
        body="# Keep 3P copy\n",
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / third_org
        / "third-acct"
    )
    manifest = json.loads((third_plugin / "manifest.json").read_text())
    names = [s["name"] for s in manifest["skills"]]
    assert names == ["docx", "existingskill", "new-skill"]
    assert (
        third_plugin / "skills/existingskill/SKILL.md"
    ).read_text() == "# Keep 3P copy\n"
    assert (third_plugin / "skills/new-skill/SKILL.md").read_text() == "# New from 1P\n"


def test_custom_skill_sync_respects_running_desktop_and_account_isolation(
    cowork_host, monkeypatch
):
    root, _events = cowork_host
    _write_desktop_skill(root, "Claude", "org-1p", "acct-a", "team-skill")
    claude_cowork.configure("router-secret", "https://router.example/v1")

    # Running Desktop skips custom skill mirroring completely.
    _write_desktop_skill(root, "Claude", "org-1p", "acct-a", "later-skill")
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    assert claude_cowork.sync_custom_skills() == 0

    # Once Desktop stops, the active setup account's new skill mirrors.
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    assert claude_cowork.sync_custom_skills() == 1

    # Switching 1P to a different account does not mirror into acct-a's 3P setup.
    _write_desktop_skill(root, "Claude", "org-1p", "acct-b", "other-user-skill")
    assert claude_cowork.sync_custom_skills() == 0


def test_custom_skill_sync_preserves_corrupt_ant_did_and_manifest(cowork_host):
    root, _events = cowork_host
    _write_desktop_skill(root, "Claude", "org-1p", "acct", "my-skill")
    ant_did_path = root / "Claude-3p/ant-did"
    ant_did_path.parent.mkdir(parents=True, exist_ok=True)
    ant_did_path.write_text("corrupt!!!")

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert ant_did_path.read_text() == "corrupt!!!"
    assert not (root / "Claude-3p/local-agent-mode-sessions/skills-plugin").exists()

    # Corrupt 3P manifest is also never clobbered.
    ant_did_path.unlink()
    known = "11111111-2222-4333-8444-555555555555"
    ant_did_path.write_text(base64.b64encode(known.encode("utf-8")).decode("ascii"))
    bad_manifest = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / known
        / "manifest.json"
    )
    bad_manifest.parent.mkdir(parents=True, exist_ok=True)
    bad_manifest.write_text("{not-json")

    assert claude_cowork.sync_custom_skills() == 0
    assert bad_manifest.read_text() == "{not-json"


def test_setup_records_existing_router_sessions_without_a_router_account(cowork_host):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Mine", last_activity_at=1
    )
    _write_code_session(
        root, "Claude-3p", "3p/org", "a", "cli-a", title="Mine", last_activity_at=1
    )
    _write_code_session(
        root, "Claude-3p", "3p/org", "z", "cli-z", title="Old", last_activity_at=1
    )
    (root / "Claude-3p/config.json").unlink()

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert not (root / "Claude-3p/config.json").exists()
    assert claude_cowork._session_owners() == {"cli-a": "acct", "cli-z": ""}
    _write_code_session(
        root, "Claude-3p", "3p/org", "n", "cli-n", title="New", last_activity_at=2
    )
    assert claude_cowork.sync_code_sessions() == 1
    assert _code_session_titles(root, "Claude") == {"cli-a": "Mine", "cli-n": "New"}
    assert claude_cowork._session_owners() == {
        "cli-a": "acct",
        "cli-z": "",
        "cli-n": "acct",
    }


def test_code_session_sync_keeps_the_most_recently_active_entry(cowork_host):
    root, _events = cowork_host
    newer = _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Newer", last_activity_at=5
    )
    _write_code_session(
        root, "Claude-3p", "3p/org", "a", "cli-a", title="Older", last_activity_at=4
    )

    assert _sync_as() == 1
    assert json.loads(newer.read_text())["title"] == "Newer"
    assert _code_session_titles(root, "Claude-3p") == {"cli-a": "Newer"}
    assert _sync_as() == 0


def test_code_session_sync_needs_a_signed_in_target(cowork_host):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude-3p", "3p/org", "z", "cli-z", title="3p", last_activity_at=1
    )
    claude_cowork._write_private_json(
        claude_cowork._session_owners_path(), {"cli-z": "acct"}
    )

    assert _sync_as() == 0
    assert not (root / "Claude" / "claude-code-sessions").exists()

    (root / "Claude/claude-code-sessions/acct/org").mkdir(parents=True)
    (root / "Claude/config.json").write_text('{"lastKnownAccountUuid": "acct"}')
    assert _sync_as() == 1
    assert _code_session_titles(root, "Claude") == {"cli-z": "3p"}


def test_code_session_sync_stays_within_the_configured_account(cowork_host):
    root, _events = cowork_host
    account = "6ffc11fb-0c8a-4c03-81f3-76e09540b507"
    (root / "Claude").mkdir()
    (root / "Claude/config.json").write_text(
        json.dumps({"lastKnownAccountUuid": account})
    )
    _write_code_session(
        root, "Claude", "other/org", "o", "cli-o", title="Other", last_activity_at=9
    )
    _write_code_session(
        root, "Claude", f"{account}/org", "a", "cli-a", title="Mine", last_activity_at=1
    )
    _write_code_session(
        root, "Claude-3p", "3p/org", "z", "cli-z", title="3p", last_activity_at=1
    )
    # Mirrored while Router was configured from the other account.
    _write_code_session(
        root, "Claude-3p", "3p/org", "o", "cli-o", title="Other", last_activity_at=9
    )

    # Without a setup, Router sessions have no owner yet and stay put.
    assert _sync_as(None) == 0
    # "3p" predates any recorded owner and has no first-party copy,
    # so its owner is unknown and it stays in Router mode.
    assert _sync_as(account) == 1
    assert _code_session_titles(root, "Claude-3p")["cli-a"] == "Mine"
    # A Router session made after that belongs to the setup's account.
    _write_code_session(
        root, "Claude-3p", "3p/org", "n", "cli-n", title="New", last_activity_at=2
    )
    assert _sync_as(account) == 1
    mine = root / f"Claude/claude-code-sessions/{account}/org"
    assert sorted(p.name for p in mine.iterdir()) == ["local_a.json", "local_n.json"]


@pytest.mark.parametrize("ownership_file", [None, "not json"])
def test_older_router_only_sessions_stay_unowned_with_one_account(
    cowork_host, ownership_file
):
    root, _events = cowork_host
    # A's first-party folder is gone; only B has sessions on this Mac.
    _write_code_session(
        root, "Claude", "b/org", "b", "cli-b", title="B's", last_activity_at=1
    )
    _write_code_session(
        root, "Claude-3p", "3p/org", "a", "cli-a", title="Under A", last_activity_at=1
    )
    if ownership_file is not None:
        claude_cowork._session_owners_path().write_text(ownership_file)

    assert _sync_as("b") == 1
    assert claude_cowork._session_owners() == {"cli-a": "", "cli-b": "b"}
    assert _code_session_titles(root, "Claude") == {"cli-b": "B's"}
    assert _code_session_titles(root, "Claude-3p") == {
        "cli-a": "Under A",
        "cli-b": "B's",
    }
    # Recording an unknown owner keeps later passes from claiming it, too.
    assert _sync_as("b") == 0
    assert _sync_as(None) == 0
    assert claude_cowork._session_owners()["cli-a"] == ""
    assert _code_session_titles(root, "Claude") == {"cli-b": "B's"}


def test_router_sessions_only_go_back_to_the_account_they_were_made_under(
    cowork_host,
):
    root, _events = cowork_host
    config = root / "Claude/config.json"
    _write_code_session(
        root, "Claude", "a/org", "x", "cli-x", title="A's", last_activity_at=1
    )
    (root / "Claude/claude-code-sessions/b/org").mkdir(parents=True)
    # Establish ownership before the new Router session is made under A.
    _write_code_session(
        root, "Claude-3p", "3p/org", "x", "cli-x", title="A's", last_activity_at=1
    )
    assert _sync_as("a") == 0
    _write_code_session(
        root, "Claude-3p", "3p/org", "1", "cli-1", title="Under A", last_activity_at=1
    )
    assert _sync_as("a") == 1

    # Router is set up again from B, and a new Router session is made.
    config.write_text('{"lastKnownAccountUuid": "b"}')
    _write_code_session(
        root, "Claude-3p", "3p/org", "2", "cli-2", title="Under B", last_activity_at=1
    )
    assert _sync_as("b") == 1
    # First-party mode signs back in to A: B's session never lands there.
    config.write_text('{"lastKnownAccountUuid": "a"}')
    assert _sync_as("b") == 0

    def names(account):
        folder = root / f"Claude/claude-code-sessions/{account}/org"
        return sorted(p.name for p in folder.iterdir())

    assert names("a") == ["local_1.json", "local_x.json"]
    assert names("b") == ["local_2.json"]


def test_reconfiguring_keeps_the_account_router_was_set_up_from(cowork_host):
    root, _events = cowork_host
    config = root / "Claude/config.json"
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text('{"lastKnownAccountUuid": "first"}')
    claude_cowork.configure("router-secret", "https://router.example/v1")
    config.write_text('{"lastKnownAccountUuid": "second"}')
    claude_cowork.configure("router-secret", "https://router.example/v1")

    state = json.loads(claude_cowork.state_path().read_text())
    assert state["first_party_account"] == "first"


def test_code_session_sync_only_adds_while_desktop_runs(cowork_host, monkeypatch):
    root, _events = cowork_host
    _write_code_session(
        root, "Claude", "acct/org", "a", "cli-a", title="Newer", last_activity_at=5
    )
    _write_code_session(
        root, "Claude", "acct/org", "b", "cli-b", title="Missing", last_activity_at=1
    )
    _write_code_session(
        root, "Claude-3p", "3p/org", "a", "cli-a", title="Older", last_activity_at=4
    )
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)

    assert _sync_as() == 1
    assert _code_session_titles(root, "Claude-3p") == {
        "cli-a": "Older",
        "cli-b": "Missing",
    }


@pytest.mark.parametrize(
    "url",
    [
        "http://router.example/v1",
        "http://127.0.0.1:47317/v1",
        "http://127.0.0.1:1234/u/api.router.com",
        "http://localhost:47317/u/api.router.com",
        "http://127.0.0.1:47317/u/api.router.com?x=1",
        "http://user@127.0.0.1:47317/u/api.router.com",
    ],
)
def test_desktop_http_only_for_managed_loopback_with_local_token(url):
    with pytest.raises(click.ClickException, match="HTTPS"):
        claude_cowork._profile("ramp-local-test", url)
    with pytest.raises(click.ClickException, match="HTTPS"):
        claude_cowork._profile(
            "router-secret", "http://127.0.0.1:47317/u/api.router.com"
        )


@pytest.mark.parametrize("interactive", [True, False])
@pytest.mark.parametrize("command", ["enable", "disable"])
def test_agent_command_restarts_desktop_only_for_route_change(
    cowork_host, monkeypatch, command, interactive
):
    _root, events = cowork_host
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    monkeypatch.setattr(router_repo, "ensure_running", lambda: True)
    monkeypatch.setattr(router_repo, "service_supported", lambda: True)
    router_repo._save_settings({"enabled": command == "disable"})
    claude_cowork.configure("router-secret", "https://api.router.com/v1")
    events.clear()
    running = [True]

    def quit_app():
        events.append("quit")
        running[0] = False

    def launch_app(**_kwargs):
        events.append("launch")
        running[0] = True

    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: running[0])
    monkeypatch.setattr(claude_cowork, "_quit_claude", quit_app)
    monkeypatch.setattr(claude_cowork, "_launch_claude", launch_app)
    monkeypatch.setattr(router, "configured_router_clients", lambda: [])
    monkeypatch.setattr(router, "_scheduled_sync_connections", lambda: [object()])
    monkeypatch.setattr(router, "_print_background_status", lambda _ctx: None)
    monkeypatch.setattr(router, "_can_draw_picker", lambda _ctx: interactive)
    args = ["--agent", "router", "agent", command]

    result = CliRunner().invoke(cli, args)

    assert result.exit_code == 0, result.output
    if not interactive:  # MDM: an open Desktop is never quit
        assert events == []
        assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url()) == (
            command == "disable"
        )
        return
    assert events == ["quit", "launch"]
    assert running[0]
    assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url()) == (
        command == "enable"
    )
    assert claude_cowork.configured_router_connection()[0] == "router-secret"
    events.clear()
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert events == []


def test_listener_stays_for_any_profile_on_the_helper(tmp_path):
    helper = "http://127.0.0.1:47317/u/api.router.com"
    codex = tmp_path / "codex/config.toml"
    codex.parent.mkdir(parents=True)
    codex.write_text(f'[model_providers.other]\nbase_url = "{helper}/v1"\n')
    assert router.clients_using_repo_helper() == ["codex"]
    codex.write_text(
        '[model_providers.other]\nbase_url = "https://api.router.com/v1"\n'
    )
    # A Desktop profile the user copied from ours still uses the helper.
    copy = claude_cowork._config_library_path() / "copy.json"
    copy.parent.mkdir(parents=True)
    copy.write_text(json.dumps({"inferenceGatewayBaseUrl": helper}))
    assert router.clients_using_repo_helper() == ["cowork"]


def test_last_unconfigure_keeps_agent_while_a_profile_uses_it(tmp_path, monkeypatch):
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: None)
    removed = []
    monkeypatch.setattr(router_schedule, "uninstall", lambda: removed.append(1))
    codex = tmp_path / "codex/config.toml"
    codex.parent.mkdir(parents=True)
    codex.write_text(
        '[model_providers.other]\nbase_url = "http://127.0.0.1:47317/u/api.router.com/v1"\n'
    )
    args = ["--human", "router", "unconfigure", "cowork"]
    assert CliRunner().invoke(cli, args).exit_code == 0
    assert removed == []
    codex.unlink()
    assert CliRunner().invoke(cli, args).exit_code == 0
    assert removed == [1]


@pytest.fixture
def tagging(cowork_host, monkeypatch):
    monkeypatch.setattr(router_repo, "ensure_running", lambda: True)
    router_repo._save_settings({"enabled": True})


def test_agent_routing_keeps_a_real_v1_in_the_gateway_path(tagging):
    router_repo._save_settings({"enabled": False})
    claude_cowork.configure("router-secret", "https://api.router.com/v1/v1")
    assert claude_cowork.configured_gateway_base_url() == "https://api.router.com/v1"

    router_repo._save_settings({"enabled": True})
    claude_cowork.refresh_agent_routing()
    endpoint = claude_cowork.configured_gateway_base_url()
    assert endpoint == "http://127.0.0.1:47317/u/api.router.com/v1"

    router_repo._save_settings({"enabled": False})
    claude_cowork.refresh_agent_routing()
    assert claude_cowork.configured_gateway_base_url() == "https://api.router.com/v1"


def test_a_key_sealed_by_desktop_keeps_refresh_and_routing_working(
    tagging, monkeypatch
):
    router_repo._save_settings({"enabled": False})
    profile_path, _ = claude_cowork.configure(
        "router-secret", router.LEGACY_ROUTER_BASE_URL
    )

    def seal(value):
        profile = json.loads(profile_path.read_text())
        profile["inferenceGatewayApiKey"] = f"__sealed__:v1:{value}"
        profile_path.write_text(json.dumps(profile))

    # No Keychain, Router app, or Desktop launch is involved.
    seal("first")
    assert claude_cowork.configured_router_connection() == (
        "router-secret",
        "https://router-api.ramp.com",
    )
    # Automatic updates rewrite the CLI-owned profile with the setup's key.
    assert claude_cowork.migrate_gateway_base_url(
        "https://router-api.ramp.com", "https://api.router.com"
    )
    seal("second")
    router_repo._save_settings({"enabled": True})
    claude_cowork.refresh_agent_routing()
    assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url())
    seal("third")
    router_repo._save_settings({"enabled": False})
    claude_cowork.refresh_agent_routing()
    assert claude_cowork.configured_router_connection() == (
        "router-secret",
        "https://api.router.com",
    )
    # Reconnecting is how the key changes; refresh follows the new key.
    claude_cowork.configure("rotated-secret", "https://api.router.com/v1")
    seal("fourth")
    assert claude_cowork.configured_router_connection()[0] == "rotated-secret"
    claude_cowork.unconfigure()
    assert not profile_path.exists()


def test_a_sealed_profile_with_other_edits_is_not_rewritten(tagging):
    router_repo._save_settings({"enabled": False})
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://api.router.com/v1"
    )
    profile = json.loads(profile_path.read_text())
    profile["inferenceGatewayApiKey"] = "__sealed__:v1:sealed"
    profile["inferenceGatewayBaseUrl"] = "https://other.example"
    profile_path.write_text(json.dumps(profile))
    before = profile_path.read_bytes()

    router_repo._save_settings({"enabled": True})
    with pytest.raises(click.ClickException, match="changed after setup"):
        claude_cowork.refresh_agent_routing()
    assert profile_path.read_bytes() == before


def test_fields_desktop_adds_never_block_or_get_lost(tagging, monkeypatch):
    router_repo._save_settings({"enabled": False})
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://api.router.com/v1"
    )
    profile = json.loads(profile_path.read_text())
    # A newer Desktop adds a field, someone adds a header, and model discovery
    # and the CLI version header drift. None of this is a reason to reconnect.
    profile["inferenceGatewayApiKey"] = "__sealed__:v1:sealed"
    profile["desktopAddedField"] = {"kept": True}
    profile["modelDiscoveryEnabled"] = False
    profile["claudeAiImport"] = {
        "enabled": False,
        "bannerBehavior": "off",
        "automatic3pImport": False,
        "desktopImportFlag": "keep",
    }
    profile["inferenceCustomHeaders"] = {
        claude_cowork.GATEWAY_CLIENT_HEADER: "something-else",
        claude_cowork.RAMP_CLI_VERSION_HEADER: "0.0.1",
        "X-Team": "data",
    }
    profile_path.write_text(json.dumps(profile))

    # Desktop is open: nothing is written behind it.
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    before = profile_path.read_bytes()
    claude_cowork.refresh_agent_routing()
    assert profile_path.read_bytes() == before

    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: False)
    claude_cowork.refresh_agent_routing()
    repaired = json.loads(profile_path.read_text())
    assert repaired["desktopAddedField"] == {"kept": True}
    assert repaired["modelDiscoveryEnabled"] is True
    assert repaired["claudeAiImport"] == {
        "enabled": True,
        "bannerBehavior": "show",
        "automatic3pImport": True,
        "desktopImportFlag": "keep",
    }
    assert repaired["inferenceCustomHeaders"] == {
        claude_cowork.GATEWAY_CLIENT_HEADER: claude_cowork.GATEWAY_CLIENT,
        claude_cowork.RAMP_CLI_VERSION_HEADER: __version__,
        "X-Team": "data",
    }
    assert repaired["inferenceGatewayApiKey"] == "__sealed__:v1:sealed"

    # A route change rewrites the CLI's fields and keeps the rest.
    router_repo._save_settings({"enabled": True})
    claude_cowork.refresh_agent_routing()
    routed = json.loads(profile_path.read_text())
    assert router_repo.is_wrapped(routed["inferenceGatewayBaseUrl"])
    assert routed["desktopAddedField"] == {"kept": True}
    assert routed["inferenceCustomHeaders"]["X-Team"] == "data"
    assert routed["claudeAiImport"] == {
        "enabled": True,
        "bannerBehavior": "show",
        "automatic3pImport": True,
        "desktopImportFlag": "keep",
    }

    # So does an explicit reconnect.
    claude_cowork.configure("router-secret", "https://api.router.com/v1")
    reconnected = json.loads(profile_path.read_text())
    assert reconnected["desktopAddedField"] == {"kept": True}
    assert reconnected["claudeAiImport"] == {
        "enabled": True,
        "bannerBehavior": "show",
        "automatic3pImport": True,
        "desktopImportFlag": "keep",
    }


def test_cli_settings_enables_claude_ai_import_on_legacy_profile():
    legacy = {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": "https://api.router.com",
        "inferenceCredentialKind": "static",
        "inferenceGatewayApiKey": "__sealed__:v1:sealed",
        "inferenceGatewayAuthScheme": "bearer",
        "inferenceCustomHeaders": {
            claude_cowork.GATEWAY_CLIENT_HEADER: claude_cowork.GATEWAY_CLIENT,
            claude_cowork.RAMP_CLI_VERSION_HEADER: "0.0.1",
        },
        "modelDiscoveryEnabled": True,
    }
    updated = claude_cowork._cli_settings(legacy)
    assert updated["claudeAiImport"] == {
        "enabled": True,
        "bannerBehavior": "show",
        "automatic3pImport": True,
    }
    assert updated["inferenceGatewayApiKey"] == "__sealed__:v1:sealed"


@pytest.mark.parametrize(
    "edit",
    [
        {"inferenceGatewayBaseUrl": "https://qa-router.example.com"},
        {"inferenceProvider": "bedrock"},
        {"inferenceGatewayAuthScheme": "x-api-key"},
    ],
    ids=["endpoint", "provider", "auth"],
)
def test_a_deliberate_profile_change_still_needs_a_reconnect(tagging, edit):
    router_repo._save_settings({"enabled": False})
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://api.router.com/v1"
    )
    profile = json.loads(profile_path.read_text())
    profile.update(edit)
    profile_path.write_text(json.dumps(profile))
    before = profile_path.read_bytes()

    router_repo._save_settings({"enabled": True})
    with pytest.raises(click.ClickException, match="configure desktop"):
        claude_cowork.refresh_agent_routing()
    assert profile_path.read_bytes() == before


def test_an_old_receipt_finds_its_sealed_key_in_cli_storage(tagging):
    router_repo._save_settings({"enabled": False})
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://api.router.com/v1"
    )
    # Receipts from before local tokens were recorded keep only the marker.
    state = json.loads(claude_cowork.state_path().read_text())
    state.pop("credential_ref", None)
    claude_cowork.state_path().write_text(json.dumps(state))
    profile = json.loads(profile_path.read_text())
    profile["inferenceGatewayApiKey"] = "__sealed__:v1:old"
    profile_path.write_text(json.dumps(profile))

    assert claude_cowork.configured_router_connection() == (
        "router-secret",
        "https://api.router.com",
    )
    # Without a matching saved credential there is nothing safe to use.
    state["credential_marker"] = claude_cowork._credential_marker("other-secret")
    claude_cowork.state_path().write_text(json.dumps(state))
    with pytest.raises(click.ClickException, match="configure desktop"):
        claude_cowork.configured_api_key()


@pytest.mark.parametrize("changed_on_quit", [False, True])
def test_unconfigure_removes_a_profile_even_if_desktop_changes_its_seal_on_quit(
    cowork_host, monkeypatch, changed_on_quit
):
    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )
    profile = json.loads(profile_path.read_text())
    profile["inferenceGatewayApiKey"] = "__sealed__:v1:ours"
    profile_path.write_text(json.dumps(profile))

    def quit_desktop():
        if changed_on_quit:
            profile["inferenceGatewayApiKey"] = "__sealed__:v1:someone-elses"
            profile_path.write_text(json.dumps(profile))

    monkeypatch.setattr(claude_cowork, "_quit_claude", quit_desktop)
    claude_cowork.unconfigure()
    assert not profile_path.exists()
    assert not claude_cowork.state_path().exists()


def test_a_rotated_key_never_falls_back_to_the_previous_ref(cowork_host, monkeypatch):
    profile_path, _ = claude_cowork.configure(
        "first-secret", "https://router.example/v1"
    )

    def fail(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(claude_cowork.router_local_auth, "register", fail)
    claude_cowork.configure("second-secret", "https://router.example/v1")
    profile = json.loads(profile_path.read_text())
    profile["inferenceGatewayApiKey"] = "__sealed__:v1:second"
    profile_path.write_text(json.dumps(profile))

    with pytest.raises(click.ClickException, match="changed after setup"):
        claude_cowork.configured_api_key()


def test_ssh_remote_sessions_keep_desktop_on_the_direct_route(
    tagging, tmp_path, monkeypatch
):
    preferences = tmp_path / "preferences"
    preferences.mkdir()
    monkeypatch.setenv("RAMP_CLAUDE_DESKTOP_PREFERENCES", str(preferences))
    plist = preferences / "com.anthropic.claudefordesktop.plist"
    plist.write_bytes(plistlib.dumps({"sshHostAllowlist": ["dev.example.com"]}))

    claude_cowork.configure("router-secret", "https://api.router.com/v1")

    # The SSH host cannot reach a gateway on this device's loopback.
    assert claude_cowork.configured_gateway_base_url() == "https://api.router.com"
    assert claude_cowork.configured_api_key() == "router-secret"

    plist.write_bytes(plistlib.dumps({"sshHostAllowlist": []}))
    claude_cowork.refresh_agent_routing()
    assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url())


@pytest.mark.posix_only(reason="directory permission bits")
@pytest.mark.skipif(
    hasattr(os, "geteuid") and os.geteuid() == 0,
    reason="root can list any directory",
)
def test_listener_stays_when_the_profile_library_cannot_be_listed(cowork_host):
    library = claude_cowork._config_library_path()
    library.mkdir(parents=True)
    library.chmod(0o300)  # known profiles stay readable; listing fails
    try:
        assert router.clients_using_repo_helper() == ["cowork"]
    finally:
        library.chmod(0o700)


def test_last_unconfigure_clears_the_manifest_under_the_sync_lock(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: None)
    monkeypatch.setattr(router, "clients_using_repo_helper", lambda: ["codex"])
    events = []

    @contextmanager
    def sync_lock(wait=0):
        events.append(("lock", wait))
        yield True
        events.append("unlock")

    monkeypatch.setattr(router, "sync_lock", sync_lock)
    monkeypatch.setattr(
        router_schedule, "clear_manifest", lambda: events.append("clear")
    )
    args = ["--human", "router", "unconfigure", "cowork"]
    assert CliRunner().invoke(cli, args).exit_code == 0
    assert events == [("lock", router_schedule.REMOVE_WAIT_SECONDS), "clear", "unlock"]


@pytest.mark.parametrize("output_mode", ["--human", "--agent"])
def test_last_unconfigure_reports_manifest_cleanup_when_sync_lock_times_out(
    tmp_path, monkeypatch, output_mode
):
    monkeypatch.setattr(claude_cowork, "unconfigure", lambda: None)
    monkeypatch.setattr(router, "clients_using_repo_helper", lambda: ["codex"])
    events = []

    @contextmanager
    def sync_lock(wait=0):
        events.append(("lock", wait))
        try:
            yield False
        finally:
            events.append("unlock")

    monkeypatch.setattr(router, "sync_lock", sync_lock)
    monkeypatch.setattr(
        router_schedule, "clear_manifest", lambda: events.append("clear")
    )
    monkeypatch.setattr(
        router_schedule, "uninstall", lambda: events.append("uninstall")
    )

    result = CliRunner().invoke(cli, [output_mode, "router", "unconfigure", "cowork"])

    assert result.exit_code != 0, result.output
    assert "settings were restored" in result.output
    assert "manifest cleanup is incomplete" in result.output
    assert "sync lock" in result.output
    assert "Removed Ramp Router" not in result.output
    assert events == [("lock", router_schedule.REMOVE_WAIT_SECONDS), "unlock"]


def test_background_refresh_moves_desktop_off_the_agent_for_ssh(
    tagging, tmp_path, monkeypatch
):
    claude_cowork.configure("router-secret", "https://api.router.com/v1")
    assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url())
    preferences = tmp_path / "preferences"
    preferences.mkdir()
    monkeypatch.setenv("RAMP_CLAUDE_DESKTOP_PREFERENCES", str(preferences))
    plist = preferences / "com.anthropic.claudefordesktop.plist"
    plist.write_bytes(plistlib.dumps({"sshHostAllowlist": ["dev.example.com"]}))
    monkeypatch.setattr(claude_cowork, "migrate_model_selections", lambda _ids: None)

    router._refresh_cowork_model_selections(models_only=True)

    assert claude_cowork.configured_gateway_base_url() == "https://api.router.com"
    assert claude_cowork.configured_api_key() == "router-secret"

    # Once the preferences allow it again, the opted-in route comes back.
    plist.write_bytes(plistlib.dumps({}))
    router._refresh_cowork_model_selections(models_only=True)
    assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url())

    # An open Desktop is never moved, or quit, by a background refresh.
    plist.write_bytes(plistlib.dumps({"sshHostAllowlist": ["dev.example.com"]}))
    monkeypatch.setattr(claude_cowork, "_claude_is_running", lambda: True)
    router._refresh_cowork_model_selections(models_only=True)
    assert router_repo.is_wrapped(claude_cowork.configured_gateway_base_url())


def test_truncated_desktop_preferences_keep_the_direct_route(tmp_path, monkeypatch):
    monkeypatch.setenv("RAMP_CLAUDE_DESKTOP_PREFERENCES", str(tmp_path))
    plist = tmp_path / "com.anthropic.claudefordesktop.plist"
    plist.write_bytes(plistlib.dumps({"sshHostAllowlist": []})[:60])
    assert claude_cowork.ssh_remote_sessions_enabled()


def test_custom_skill_sync_preserves_owner_execute_bit(cowork_host):
    root, _events = cowork_host
    skill_dir = _write_desktop_skill(
        root,
        "Claude",
        "org-1p",
        "acct",
        "scripted-skill",
        extra_files={"scripts/run.sh": "#!/bin/sh\necho hi\n"},
    )
    script = skill_dir / "scripts/run.sh"
    if os.name != "nt":
        os.chmod(script, 0o755)

    claude_cowork.configure("router-secret", "https://router.example/v1")

    ant_did = base64.b64decode((root / "Claude-3p/ant-did").read_text().strip()).decode(
        "utf-8"
    )
    copied_script = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / ant_did
        / "skills/scripted-skill/scripts/run.sh"
    )
    assert copied_script.exists()
    if os.name != "nt":
        assert_mode(copied_script, 0o700)
        assert_mode(copied_script.parent.parent / "SKILL.md", 0o600)


def test_custom_skill_sync_rolls_back_dirs_on_manifest_write_failure(
    cowork_host, monkeypatch
):
    root, _events = cowork_host
    _write_desktop_skill(root, "Claude", "org-1p", "acct", "retry-skill")
    claude_cowork.configure("router-secret", "https://router.example/v1")

    _write_desktop_skill(root, "Claude", "org-1p", "acct", "second-skill")
    real_write = claude_cowork._write_private_json

    def fail_manifest(path, value):
        if path.name == claude_cowork._SKILLS_MANIFEST_FILE:
            raise OSError("disk full")
        return real_write(path, value)

    monkeypatch.setattr(claude_cowork, "_write_private_json", fail_manifest)
    assert claude_cowork.sync_custom_skills() == 0

    ant_did = base64.b64decode((root / "Claude-3p/ant-did").read_text().strip()).decode(
        "utf-8"
    )
    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / ant_did
    )
    assert not (third_plugin / "skills/second-skill").exists()

    # Subsequent retry after the disk error clears succeeds and registers the skill.
    monkeypatch.setattr(claude_cowork, "_write_private_json", real_write)
    assert claude_cowork.sync_custom_skills() == 1
    manifest = json.loads((third_plugin / "manifest.json").read_text())
    assert "second-skill" in [s["name"] for s in manifest["skills"]]
    assert (third_plugin / "skills/second-skill/SKILL.md").exists()


def _write_rpm_plugin(
    root: Path,
    account: str,
    org: str,
    plugin_id: str,
    skills: dict[str, str],
    *,
    account_dir: str | None = None,
    org_dir: str | None = None,
    plugin_entry: dict[str, object] | None = None,
    plugin_meta: dict[str, object] | None = None,
    extra_files: dict[str, dict[str, str]] | None = None,
    enabled_plugins: dict[str, bool] | None = None,
    write_config: bool = True,
    register_in_manifest: bool = True,
) -> Path:
    if write_config:
        cfg = root / "Claude/config.json"
        cfg.parent.mkdir(parents=True, exist_ok=True)
        cfg.write_text(
            json.dumps(
                {
                    "lastKnownAccountUuid": account,
                    "lastActiveOrgUuid": org,
                }
            )
        )
    scope_dir = (
        root
        / "Claude/local-agent-mode-sessions"
        / (account_dir or account)
        / (org_dir or org)
    )
    rpm_dir = scope_dir / "rpm"
    plugin_dir = rpm_dir / plugin_id
    for skill_name, skill_md in skills.items():
        skill_dir = plugin_dir / "skills" / skill_name
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(skill_md, encoding="utf-8")
        for rel, content in (extra_files or {}).get(skill_name, {}).items():
            extra = skill_dir / rel
            extra.parent.mkdir(parents=True, exist_ok=True)
            extra.write_text(content, encoding="utf-8")
    if plugin_meta is not None:
        meta_path = plugin_dir / ".claude-plugin/plugin.json"
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(json.dumps(plugin_meta), encoding="utf-8")
    if register_in_manifest:
        manifest_path = rpm_dir / "manifest.json"
        if manifest_path.exists():
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            manifest = {"lastUpdated": 1, "plugins": []}
        entry: dict[str, object] = {
            "id": plugin_id,
            "name": plugin_id,
            "updatedAt": "2026-12-23T23:47:23.341885Z",
            "installedBy": "user",
            "installationPreference": "available",
        }
        if plugin_entry:
            entry.update(plugin_entry)
        manifest["plugins"].append(entry)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    if enabled_plugins is not None:
        settings_path = scope_dir / "cowork_settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(
            json.dumps({"enabledPlugins": enabled_plugins}), encoding="utf-8"
        )
    return plugin_dir


def test_custom_skill_sync_mirrors_rpm_uploads_and_plugin_skills(cowork_host):
    root, _events = cowork_host
    acct = "4e69d19f-06ce-4e59-80fb-7d2a3fbcf92a"
    org = "91f37ea1-b808-48c3-ada1-f46950bef27c"

    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_upload",
        {
            "weekly-exec-brief": (
                "---\n"
                "name: weekly-exec-brief\n"
                'description: "Formats raw updates: Risks & Metrics."\n'
                "---\n\n# Weekly Executive Brief\n"
            ),
        },
        plugin_entry={
            "name": "weekly-exec-brief",
            "displayName": "Weekly Exec Brief",
            "marketplaceName": "My Uploads",
            "marketplaceKind": "account_uploads",
            "convertedSkill": True,
            "isOwnUpload": True,
        },
        extra_files={
            "weekly-exec-brief": {"scripts/format.sh": "#!/bin/sh\necho ok\n"}
        },
    )
    script = (
        root
        / "Claude/local-agent-mode-sessions"
        / acct
        / org
        / "rpm/plugin_upload/skills/weekly-exec-brief/scripts/format.sh"
    )
    if os.name != "nt":
        os.chmod(script, 0o755)

    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_marketing",
        {
            "brand-review": (
                "---\n"
                "name: brand-review\n"
                "description: >\n"
                "  Review content against\n"
                "  your brand voice.\n"
                "---\n\n# Brand Review\n"
            ),
            "seo-audit": (
                "---\nname: seo-audit\ndescription: Run an SEO audit.\n---\n# SEO\n"
            ),
        },
        plugin_entry={
            "name": "marketing",
            "displayName": "Marketing",
            "marketplaceName": "anthropic-plugin-directory",
            "marketplaceKind": "other_catalog",
            "updatedAt": "2026-09-24T20:07:37.713281Z",
        },
        write_config=False,
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    ant_did = base64.b64decode((root / "Claude-3p/ant-did").read_text().strip()).decode(
        "utf-8"
    )
    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / ant_did
    )
    manifest = json.loads((third_plugin / "manifest.json").read_text(encoding="utf-8"))
    by_name = {entry["name"]: entry for entry in manifest["skills"]}
    assert set(by_name) == {"weekly-exec-brief", "brand-review", "seo-audit"}

    brief = by_name["weekly-exec-brief"]
    assert brief["creatorType"] == "user"
    assert brief["syncManaged"] is False
    assert brief["enabled"] is True
    assert brief["description"] == "Formats raw updates: Risks & Metrics."
    assert brief["displayName"] == "Weekly Exec Brief"

    # Multi-skill plugins must not stamp the plugin displayName onto each skill.
    brand = by_name["brand-review"]
    assert brand["description"] == "Review content against your brand voice."
    assert "displayName" not in brand
    assert brand["updatedAt"] == "2026-09-24T20:07:37.713281Z"

    copied_script = third_plugin / "skills/weekly-exec-brief/scripts/format.sh"
    assert copied_script.exists()
    if os.name != "nt":
        assert_mode(copied_script, 0o700)
        assert_mode(third_plugin / "skills/weekly-exec-brief/SKILL.md", 0o600)


def test_custom_skill_sync_respects_rpm_manifest_and_enabled_state(cowork_host):
    root, _events = cowork_host
    acct = "acct-rpm"
    org = "org-active"

    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_enabled",
        {"kept-skill": "---\nname: kept-skill\ndescription: Kept\n---\n"},
        plugin_entry={"name": "kept", "marketplaceName": "dir"},
    )
    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_disabled_flag",
        {"flag-off": "---\nname: flag-off\ndescription: Off\n---\n"},
        plugin_entry={"name": "flag-off", "enabled": False},
        write_config=False,
    )
    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_disabled_settings",
        {"settings-off": "---\nname: settings-off\ndescription: Off\n---\n"},
        plugin_entry={"name": "settings-off", "marketplaceName": "cat"},
        write_config=False,
    )
    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_required",
        {"req-skill": "---\nname: req-skill\ndescription: Required\n---\n"},
        plugin_entry={
            "name": "req",
            "marketplaceName": "cat",
            "installationPreference": "required",
        },
        write_config=False,
    )
    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_stub",
        {"stub-skill": "---\nname: stub-skill\ndescription: Stub\n---\n"},
        plugin_entry={"name": "stub", "onDiskState": "stub"},
        write_config=False,
    )
    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_withheld",
        {"withheld-skill": "---\nname: withheld-skill\ndescription: Held\n---\n"},
        plugin_entry={
            "name": "held",
            "withheldFromApplications": ["non-chat-sessions"],
        },
        write_config=False,
    )
    _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_orphan",
        {"orphan-skill": "---\nname: orphan-skill\ndescription: Orphan\n---\n"},
        register_in_manifest=False,
        enabled_plugins={
            "settings-off@cat": False,
            "req@cat": False,
        },
        write_config=False,
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    ant_did = base64.b64decode((root / "Claude-3p/ant-did").read_text().strip()).decode(
        "utf-8"
    )
    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / ant_did
    )
    manifest = json.loads((third_plugin / "manifest.json").read_text(encoding="utf-8"))
    assert {entry["name"] for entry in manifest["skills"]} == {
        "kept-skill",
        "req-skill",
    }


def test_custom_skill_sync_enforces_rpm_org_isolation_and_short_uuid_dirs(cowork_host):
    root, _events = cowork_host
    acct = "4e69d19f-06ce-4e59-80fb-7d2a3fbcf92a"
    org_a = "91f37ea1-b808-48c3-ada1-f46950bef27c"
    org_b = "b46e5523-2fb2-4a5b-8524-ffd3bdcdc2fe"

    # Active org uses 8-char short UUID directories (Claude Desktop 19.x fresh layout).
    _write_rpm_plugin(
        root,
        acct,
        org_a,
        "plugin_a",
        {"org-a-skill": "---\nname: org-a-skill\ndescription: Org A\n---\n"},
        account_dir=acct[:8],
        org_dir=org_a[:8],
    )
    # Inactive org plugins must not leak into the 3P profile.
    _write_rpm_plugin(
        root,
        acct,
        org_b,
        "plugin_b",
        {"org-b-skill": "---\nname: org-b-skill\ndescription: Org B\n---\n"},
        write_config=False,
    )

    claude_cowork.configure("router-secret", "https://router.example/v1")

    ant_did = base64.b64decode((root / "Claude-3p/ant-did").read_text().strip()).decode(
        "utf-8"
    )
    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / claude_cowork._DEFAULT_THIRD_PARTY_ORG
        / ant_did
    )
    manifest = json.loads((third_plugin / "manifest.json").read_text(encoding="utf-8"))
    assert [entry["name"] for entry in manifest["skills"]] == ["org-a-skill"]

    # Switching 1P to org_b after setup does not mirror org_b's plugins into org_a's 3P setup.
    (root / "Claude/config.json").write_text(
        json.dumps({"lastKnownAccountUuid": acct, "lastActiveOrgUuid": org_b})
    )
    assert claude_cowork.sync_custom_skills() == 0
    manifest = json.loads((third_plugin / "manifest.json").read_text(encoding="utf-8"))
    assert [entry["name"] for entry in manifest["skills"]] == ["org-a-skill"]


def test_custom_skill_sync_skips_rpm_builtins_existing_3p_and_symlinks(cowork_host):
    root, _events = cowork_host
    acct = "acct-safe"
    org = "org-safe"

    # 1P skills-plugin declares an Anthropic-owned skill ("google-workspace").
    _write_desktop_skill(
        root,
        "Claude",
        org,
        acct,
        "google-workspace",
        creator_type="anthropic",
        source="anthropic",
        skill_id="google-workspace",
        write_config=False,
    )
    # Existing 3P skill must never be overwritten (case-insensitive).
    third_org = claude_cowork._DEFAULT_THIRD_PARTY_ORG
    _write_desktop_skill(
        root,
        "Claude-3p",
        third_org,
        "third-acct",
        "existing-skill",
        sync_managed=False,
        body="# Keep 3P copy\n",
    )

    plugin_dir = _write_rpm_plugin(
        root,
        acct,
        org,
        "plugin_mix",
        {
            "docx": "---\nname: docx\ndescription: Built-in dup\n---\n",
            "google-workspace": "---\nname: google-workspace\ndescription: 1P dup\n---\n",
            "Existing-Skill": "---\nname: Existing-Skill\ndescription: 3P dup\n---\n",
            "valid-skill": "---\nname: valid-skill\ndescription: Safe skill\n---\n",
        },
    )
    # Unsafe plugin id in manifest must be ignored.
    manifest_path = plugin_dir.parent / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["plugins"].append({"id": "../escape", "name": "escape"})
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    # Symlinked skill directory must be skipped (POSIX).
    if os.name != "nt":
        outside = root / "outside-skill"
        outside.mkdir()
        (outside / "SKILL.md").write_text("---\nname: linked\n---\n")
        os.symlink(outside, plugin_dir / "skills/linked-skill")

    claude_cowork.configure("router-secret", "https://router.example/v1")

    third_plugin = (
        root
        / "Claude-3p/local-agent-mode-sessions/skills-plugin"
        / third_org
        / "third-acct"
    )
    third_manifest = json.loads(
        (third_plugin / "manifest.json").read_text(encoding="utf-8")
    )
    assert [entry["name"] for entry in third_manifest["skills"]] == [
        "existing-skill",
        "valid-skill",
    ]
    assert (third_plugin / "skills/existing-skill/SKILL.md").read_text(
        encoding="utf-8"
    ) == "# Keep 3P copy\n"
    assert not (third_plugin / "skills/docx").exists()
    assert not (third_plugin / "skills/google-workspace").exists()
    assert not (third_plugin / "skills/linked-skill").exists()


def _decode_leveldb_varint(buf: bytes, pos: int) -> tuple[int, int]:
    value = 0
    shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        if not (byte & 0x80):
            return value, pos
        shift += 7


def _decode_leveldb_records(data: bytes) -> list[bytes]:
    records: list[bytes] = []
    pos = 0
    while pos < len(data):
        stored_crc, length, record_type = struct.unpack_from("<IHB", data, pos)
        pos += 7
        payload = data[pos : pos + length]
        pos += length
        assert record_type == 1
        expected_crc = claude_cowork._leveldb_mask_crc(
            claude_cowork._leveldb_crc32c(bytes([record_type]) + payload)
        )
        assert stored_crc == expected_crc
        records.append(payload)
    return records


def _decode_leveldb_wal(
    data: bytes,
) -> list[tuple[int, list[tuple[int, bytes, bytes]]]]:
    batches = []
    for payload in _decode_leveldb_records(data):
        sequence, count = struct.unpack_from("<QI", payload, 0)
        pos = 12
        entries = []
        for _ in range(count):
            tag = payload[pos]
            pos += 1
            key_len, pos = _decode_leveldb_varint(payload, pos)
            key = payload[pos : pos + key_len]
            pos += key_len
            val_len, pos = _decode_leveldb_varint(payload, pos)
            val = payload[pos : pos + val_len]
            pos += val_len
            entries.append((tag, key, val))
        assert pos == len(payload)
        batches.append((sequence, entries))
    return batches


def test_configure_seeds_setup_hint_dismissed_in_fresh_local_storage(cowork_host):
    root, _events = cowork_host

    claude_cowork.configure("router-secret", "https://router.example/v1")

    leveldb = root / "Claude-3p" / "Local Storage" / "leveldb"
    assert sorted(p.name for p in leveldb.iterdir()) == [
        "000003.log",
        "CURRENT",
        "MANIFEST-000002",
    ]
    assert not list((root / "Claude-3p" / "Local Storage").glob(".leveldb.*"))
    assert (leveldb / "CURRENT").read_bytes() == b"MANIFEST-000002\n"

    manifest_records = _decode_leveldb_records(
        (leveldb / "MANIFEST-000002").read_bytes()
    )
    assert manifest_records == [
        b"\x01\x1aleveldb.BytewiseComparator",
        b"\x02\x03\x09\x00\x03\x04\x04\x00",
    ]

    batches = _decode_leveldb_wal((leveldb / "000003.log").read_bytes())
    assert len(batches) == 2
    assert batches[0] == (1, [(1, b"VERSION", b"1")])
    seq2, entries2 = batches[1]
    assert seq2 == 2
    by_key = {key: (tag, value) for tag, key, value in entries2}
    assert by_key[b"_app://localhost\x00\x01seenInferenceSetupHint"] == (1, b"\x011")
    assert b"META:app://localhost" in by_key
    assert b"METAACCESS:app://localhost" in by_key

    if os.name != "nt":
        for name in ("CURRENT", "MANIFEST-000002", "000003.log"):
            assert_mode(leveldb / name, 0o600)


def test_configure_preserves_existing_local_storage_leveldb(cowork_host):
    root, _events = cowork_host
    leveldb = root / "Claude-3p" / "Local Storage" / "leveldb"
    leveldb.mkdir(parents=True)
    (leveldb / "CURRENT").write_bytes(b"MANIFEST-000009\n")
    (leveldb / "000010.log").write_bytes(b"existing-wal")

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert (leveldb / "CURRENT").read_bytes() == b"MANIFEST-000009\n"
    assert (leveldb / "000010.log").read_bytes() == b"existing-wal"
    assert not (leveldb / "MANIFEST-000002").exists()
    assert not list((root / "Claude-3p" / "Local Storage").glob(".leveldb.*"))


def test_configure_seeds_empty_existing_local_storage_leveldb(cowork_host):
    root, _events = cowork_host
    leveldb = root / "Claude-3p" / "Local Storage" / "leveldb"
    leveldb.mkdir(parents=True)

    claude_cowork.configure("router-secret", "https://router.example/v1")

    assert (leveldb / "CURRENT").read_bytes() == b"MANIFEST-000002\n"
    assert (leveldb / "000003.log").is_file()


def test_setup_hint_seed_aborts_when_claude_is_running(cowork_host):
    root, _events = cowork_host

    assert claude_cowork._seed_setup_hint_dismissed(still_safe=lambda: False) is False
    assert not (root / "Claude-3p" / "Local Storage").exists()


def test_configure_succeeds_if_setup_hint_seed_hits_os_error(cowork_host):
    root, _events = cowork_host
    third_party = root / "Claude-3p"
    third_party.mkdir(parents=True)
    # Block Local Storage directory creation with a regular file.
    (third_party / "Local Storage").write_text("not a directory")

    profile_path, _ = claude_cowork.configure(
        "router-secret", "https://router.example/v1"
    )

    assert profile_path.is_file()
    assert (third_party / "Local Storage").read_text() == "not a directory"


def test_rpm_skills_skipped_when_active_org_unknown(cowork_host):
    root, _events = cowork_host
    acct = "12345678-aaaa-bbbb-cccc-111111111111"
    org_a = "aaaaaaaa-1111-2222-3333-444444444444"
    org_b = "bbbbbbbb-1111-2222-3333-444444444444"

    _write_rpm_plugin(
        root, acct, org_a, "plugin_a", {"org-a-skill": "# Org A\n"}, write_config=False
    )
    _write_rpm_plugin(
        root, acct, org_b, "plugin_b", {"org-b-skill": "# Org B\n"}, write_config=False
    )
    cfg = root / "Claude/config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"lastKnownAccountUuid": acct}), encoding="utf-8")

    claude_cowork.configure("router-secret", "https://router.example/v1")

    third_root = root / "Claude-3p/local-agent-mode-sessions/skills-plugin"
    assert not list(third_root.glob("*/*/skills/org-a-skill/SKILL.md"))
    assert not list(third_root.glob("*/*/skills/org-b-skill/SKILL.md"))


def test_reconfigure_does_not_bind_other_accounts_org_to_older_receipt(cowork_host):
    root, _events = cowork_host
    acct_a = "11111111-aaaa-bbbb-cccc-111111111111"
    acct_b = "22222222-aaaa-bbbb-cccc-222222222222"
    org_a = "aaaaaaaa-1111-2222-3333-444444444444"
    org_b = "bbbbbbbb-1111-2222-3333-444444444444"

    _write_rpm_plugin(
        root,
        acct_a,
        org_a,
        "plugin_a",
        {"acct-a-skill": "---\nname: acct-a-skill\ndescription: A skill\n---\n"},
        write_config=False,
    )
    _write_rpm_plugin(
        root,
        acct_b,
        org_b,
        "plugin_b",
        {"acct-b-skill": "---\nname: acct-b-skill\ndescription: B skill\n---\n"},
        write_config=False,
    )

    # Initial configure under account A with an older receipt missing first_party_org.
    cfg = root / "Claude/config.json"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(json.dumps({"lastKnownAccountUuid": acct_a}), encoding="utf-8")
    claude_cowork.configure("router-secret", "https://router.example/v1")
    state = json.loads(claude_cowork.state_path().read_text(encoding="utf-8"))
    state.pop("first_party_org", None)
    claude_cowork.state_path().write_text(json.dumps(state), encoding="utf-8")

    # Reconfigure while account B (with org B) is signed in.
    cfg.write_text(
        json.dumps({"lastKnownAccountUuid": acct_b, "lastActiveOrgUuid": org_b}),
        encoding="utf-8",
    )
    claude_cowork.configure("router-secret-2", "https://router.example/v1")
    state = json.loads(claude_cowork.state_path().read_text(encoding="utf-8"))
    assert state["first_party_account"] == acct_a
    assert state.get("first_party_org") is None

    # Switching back to account A with org A persists org A before copying skills,
    # so a subsequent org switch on account A stays isolated.
    org_a2 = "cccccccc-1111-2222-3333-444444444444"
    _write_rpm_plugin(
        root,
        acct_a,
        org_a2,
        "plugin_a2",
        {"acct-a2-skill": "---\nname: acct-a2-skill\ndescription: A2 skill\n---\n"},
        write_config=False,
    )
    cfg.write_text(
        json.dumps({"lastKnownAccountUuid": acct_a, "lastActiveOrgUuid": org_a}),
        encoding="utf-8",
    )
    assert claude_cowork.sync_custom_skills() == 1
    state = json.loads(claude_cowork.state_path().read_text(encoding="utf-8"))
    assert state["first_party_org"] == org_a
    third_root = root / "Claude-3p/local-agent-mode-sessions/skills-plugin"
    assert list(third_root.glob("*/*/skills/acct-a-skill/SKILL.md"))
    assert not list(third_root.glob("*/*/skills/acct-b-skill/SKILL.md"))

    cfg.write_text(
        json.dumps({"lastKnownAccountUuid": acct_a, "lastActiveOrgUuid": org_a2}),
        encoding="utf-8",
    )
    assert claude_cowork.sync_custom_skills() == 0
    assert not list(third_root.glob("*/*/skills/acct-a2-skill/SKILL.md"))
