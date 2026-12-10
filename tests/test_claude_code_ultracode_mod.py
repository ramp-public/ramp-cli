"""Tests for installing and removing the standalone Ultracode Claude Code mod."""

from __future__ import annotations

import json
import subprocess

from ramp_cli import claude_code_ultracode_mod


def test_install_skips_older_claude_code(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_kw: calls.append(cmd))

    assert claude_code_ultracode_mod.install("/usr/bin/claude", (2, 1, 100)) is None
    assert calls == []


def _fake_claude(monkeypatch, listed: list[dict]) -> list[list[str]]:
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        stdout = listed if cmd[1:3] == ["plugin", "list"] else {"outcome": "ok"}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(stdout), stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)
    return calls


def test_install_registers_marketplace_and_installs_plugin(monkeypatch):
    calls = _fake_claude(monkeypatch, [])

    assert claude_code_ultracode_mod.install("/usr/bin/claude", (2, 1, 327)) is None
    changes = [c for c in calls if c[1:3] != ["plugin", "list"]]
    assert [c[1:3] for c in changes] == [
        ["plugin", "marketplace"],
        ["plugin", "install"],
    ]
    assert claude_code_ultracode_mod.PLUGIN in changes[1]


def test_refresh_updates_the_cached_plugin(monkeypatch):
    plugin = {"id": claude_code_ultracode_mod.PLUGIN, "scope": "user", "enabled": True}
    calls = _fake_claude(monkeypatch, [plugin])

    assert claude_code_ultracode_mod.install("/usr/bin/claude", (2, 1, 327)) is None
    assert any(c[1:4] == ["plugin", "update", plugin["id"]] for c in calls)


def test_install_keeps_a_disabled_plugin_disabled(monkeypatch):
    plugin = {"id": claude_code_ultracode_mod.PLUGIN, "scope": "user", "enabled": False}
    calls = _fake_claude(monkeypatch, [plugin])

    assert claude_code_ultracode_mod.install("/usr/bin/claude", (2, 1, 327)) is None
    assert not any(c[2] in {"install", "update"} for c in calls)


def test_uninstall_removes_plugin_and_marketplace(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(cmd, **_kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(
            cmd, 0, stdout=json.dumps({"outcome": "ok"}), stderr=""
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    claude_code_ultracode_mod.uninstall("/usr/bin/claude")
    assert [c[1:3] for c in calls] == [
        ["plugin", "uninstall"],
        ["plugin", "marketplace"],
    ]
