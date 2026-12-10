"""The skills Router setup installs with each connected harness."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
from click.testing import CliRunner

from ramp_cli import router_skills
from ramp_cli.commands import update as update_module
from ramp_cli.config.settings import config_dir
from ramp_cli.main import cli
from ramp_cli.router_connectors import skill as connector_skill
from ramp_cli.skills import (
    managed_skill_names,
    record_receipt,
    router_installed_skill_names,
)

SKILL = "ramp-add-router"
CHOOSE_MODEL = "ramp-choose-model"
SKILLS = [SKILL, CHOOSE_MODEL]


def _target(harness: str = "claude-code"):
    return connector_skill.target_dir(harness)


def test_sync_installs_the_skill_with_its_supporting_files():
    target = _target("codex")

    assert router_skills.sync("codex") == SKILLS

    installed = target / SKILL
    assert "\nname: ramp-add-router\n" in (installed / "SKILL.md").read_text()
    # The skill's instructions run these; a SKILL.md alone would be broken.
    for supporting in (
        "scripts/add_router.py",
        "templates/router_client.py",
        "templates/router_client.ts",
        "references/sdk-recipes.md",
        "references/metadata-taxonomy.md",
    ):
        assert (installed / supporting).is_file(), supporting
    choose = target / CHOOSE_MODEL
    assert "\nname: ramp-choose-model\n" in (choose / "SKILL.md").read_text()
    for supporting in ("scripts/estimate.py", "scripts/probe.py"):
        assert (choose / supporting).is_file(), supporting
    assert not list(installed.rglob("__pycache__"))
    assert not list(choose.rglob("__pycache__"))
    assert managed_skill_names(target) == SKILLS
    assert router_installed_skill_names(target) == SKILLS


def test_sync_restores_shipped_files_and_keeps_the_users_own():
    target = _target()
    router_skills.sync("claude-code")
    script = target / SKILL / "scripts/add_router.py"
    shipped = script.read_bytes()
    script.write_text("an older release")
    notes = target / SKILL / "notes.md"
    notes.write_text("mine")

    assert router_skills.sync("claude-code") == []

    assert script.read_bytes() == shipped
    assert notes.read_text() == "mine"


def test_sync_writes_nothing_when_the_installed_copy_is_current():
    target = _target()
    router_skills.sync("claude-code")
    files = [path for path in (target / SKILL).rglob("*") if path.is_file()]
    before = {path: path.stat().st_mtime_ns for path in files}
    state = (config_dir() / "skills.toml").stat().st_mtime_ns

    router_skills.sync("claude-code", quiet=True)

    assert {path: path.stat().st_mtime_ns for path in files} == before
    assert (config_dir() / "skills.toml").stat().st_mtime_ns == state


@pytest.mark.parametrize("failure", [OSError(28, "No space left"), KeyboardInterrupt()])
def test_sync_leaves_nothing_behind_when_a_first_install_stops_part_way(
    monkeypatch, failure
):
    target = _target("codex")
    replace = os.replace
    written = []

    def fail_on_the_third_file(source, destination):
        written.append(destination)
        if len(written) == 3:
            raise failure
        return replace(source, destination)

    monkeypatch.setattr(os, "replace", fail_on_the_third_file)
    if isinstance(failure, OSError):
        # add-router fails on its third file; choose-model still installs cleanly.
        assert router_skills.sync("codex", quiet=True) == [CHOOSE_MODEL]
    else:
        with pytest.raises(KeyboardInterrupt):
            router_skills.sync("codex")

    # A partial copy has no receipt, so no later run would ever complete it.
    assert not (target / SKILL).exists()
    assert SKILL not in managed_skill_names(target)

    monkeypatch.setattr(os, "replace", replace)
    expected_added = [SKILL] if isinstance(failure, OSError) else SKILLS
    assert router_skills.sync("codex") == expected_added
    assert (target / SKILL / "scripts/add_router.py").is_file()


@pytest.mark.parametrize("removal", ["uninstall", "deleted by hand"])
def test_sync_leaves_out_a_skill_the_user_removed(removal):
    target = _target()
    router_skills.sync("claude-code")
    if removal == "uninstall":
        result = CliRunner().invoke(
            cli, ["skills", "uninstall", "add-router", "--target", str(target), "-y"]
        )
        assert result.exit_code == 0, result.output
    else:
        (target / SKILL / "SKILL.md").unlink()

    assert router_skills.sync("claude-code") == []
    assert not (target / SKILL / "SKILL.md").exists()

    # Asking for it by name is how it comes back.
    restored = CliRunner().invoke(
        cli, ["skills", "install", "add-router", "--target", str(target)]
    )
    assert restored.exit_code == 0, restored.output
    assert (target / SKILL / "scripts/add_router.py").is_file()


@pytest.mark.parametrize("contents", ["SKILL.md", "scripts/add_router.py"])
def test_sync_never_writes_into_a_directory_without_a_receipt(contents, capsys):
    target = _target()
    own = target / SKILL
    (own / contents).parent.mkdir(parents=True)
    (own / contents).write_text("mine")

    assert router_skills.sync("claude-code") == [CHOOSE_MODEL]

    assert [path for path in own.rglob("*") if path.is_file()] == [own / contents]
    assert (own / contents).read_text() == "mine"
    assert managed_skill_names(target) == [CHOOSE_MODEL]
    assert "was not installed by Ramp CLI" in capsys.readouterr().err


def test_sync_keeps_a_copy_the_user_installed_current_and_theirs():
    target = _target()
    installed = CliRunner().invoke(
        cli, ["skills", "install", "add-router", "--target", str(target)]
    )
    assert installed.exit_code == 0, installed.output
    script = target / SKILL / "scripts/add_router.py"
    shipped = script.read_bytes()
    script.write_text("an older release")

    # A Router user's 'ramp update' runs this refresh and offers no other
    # skill update, so nothing else would bring their copy up to date.
    assert router_skills.sync("claude-code") == [CHOOSE_MODEL]

    assert script.read_bytes() == shipped
    assert router_installed_skill_names(target) == [CHOOSE_MODEL]


@pytest.mark.posix_only(reason="creating a symlink needs a privilege on Windows")
def test_sync_refuses_to_write_through_a_symlinked_skill_directory(tmp_path, capsys):
    target = _target()
    router_skills.sync("claude-code")
    elsewhere = tmp_path / "checkout"
    (target / SKILL).rename(elsewhere)
    (elsewhere / "scripts/add_router.py").write_text("work in progress")
    (target / SKILL).symlink_to(elsewhere, target_is_directory=True)

    router_skills.sync("claude-code")

    assert (elsewhere / "scripts/add_router.py").read_text() == "work in progress"
    assert "symbolic link" in capsys.readouterr().err


def test_opt_out_removes_what_router_installed_and_stays_off(monkeypatch):
    target = _target()
    router_skills.sync("claude-code")

    monkeypatch.setenv(router_skills.OPT_OUT_ENV, "1")
    assert router_skills.sync("claude-code") == []
    assert not (target / SKILL).exists()

    # A later run without the variable (the background refresh) keeps it off.
    monkeypatch.delenv(router_skills.OPT_OUT_ENV)
    assert router_skills.sync("claude-code") == []
    assert not (target / SKILL).exists()


def test_opt_out_before_any_install_stays_off(monkeypatch):
    monkeypatch.setenv(router_skills.OPT_OUT_ENV, "1")
    router_skills.sync("pi")
    monkeypatch.delenv(router_skills.OPT_OUT_ENV)

    assert router_skills.sync("pi") == []
    assert not (_target("pi") / SKILL).exists()


def test_opt_out_keeps_a_copy_the_user_installed(monkeypatch):
    target = _target()
    installed = CliRunner().invoke(
        cli, ["skills", "install", "add-router", "--target", str(target)]
    )
    assert installed.exit_code == 0, installed.output

    monkeypatch.setenv(router_skills.OPT_OUT_ENV, "1")
    router_skills.sync("claude-code")

    assert (target / SKILL / "SKILL.md").is_file()
    assert managed_skill_names(target) == [SKILL]


def test_disconnect_removes_the_skill_and_reconnecting_installs_it_again():
    target = _target()
    router_skills.sync("claude-code")

    assert router_skills.disconnect("claude-code", ["codex"]) == SKILLS

    assert not (target / SKILL).exists()
    assert not (target / CHOOSE_MODEL).exists()
    assert not (config_dir() / "skills.toml").exists()
    assert router_skills.sync("claude-code") == SKILLS


@pytest.mark.parametrize("first", ["the user", "Router"])
def test_disconnect_keeps_a_copy_the_user_installed(first):
    target = _target()
    if first == "Router":
        router_skills.sync("claude-code")
    installed = CliRunner().invoke(
        cli, ["skills", "install", "add-router", "--target", str(target)]
    )
    assert installed.exit_code == 0, installed.output
    router_skills.sync("claude-code")

    assert router_skills.disconnect("claude-code", []) == [CHOOSE_MODEL]

    assert (target / SKILL / "scripts/add_router.py").is_file()
    assert not (target / CHOOSE_MODEL).exists()
    assert managed_skill_names(target) == [SKILL]


@pytest.mark.parametrize("removal", ["disconnect", "opt-out"])
def test_removal_deletes_only_the_files_router_shipped(removal, monkeypatch):
    target = _target()
    router_skills.sync("claude-code")
    notes = target / SKILL / "references" / "my-notes.md"
    notes.write_text("mine")
    # What running the skill's script leaves behind is not the user's file.
    cache = target / SKILL / "scripts" / "__pycache__"
    cache.mkdir()
    (cache / "add_router.cpython-312.pyc").write_bytes(b"")

    # Nobody confirms a disconnect or an opt-out, unlike 'skills uninstall'.
    if removal == "disconnect":
        router_skills.disconnect("claude-code", [])
    else:
        monkeypatch.setenv(router_skills.OPT_OUT_ENV, "1")
        router_skills.sync("claude-code")
        monkeypatch.delenv(router_skills.OPT_OUT_ENV)

    kept = sorted(path for path in (target / SKILL).rglob("*") if path.is_file())
    assert kept == [notes]
    assert managed_skill_names(target) == []

    # What is left is the user's directory now, so reconnecting writes nothing
    # into it until they move it away.
    expected_reconnected = [CHOOSE_MODEL] if removal == "disconnect" else []
    assert router_skills.sync("claude-code") == expected_reconnected
    assert sorted(p for p in (target / SKILL).rglob("*") if p.is_file()) == [notes]
    if removal == "disconnect":
        shutil.rmtree(target / SKILL)
        assert router_skills.sync("claude-code") == [SKILL]


def test_disconnect_keeps_a_directory_another_connected_harness_reads(monkeypatch):
    shared = _target("codex")
    monkeypatch.setattr(connector_skill, "target_dir", lambda harness: shared)
    router_skills.sync("codex")

    assert router_skills.disconnect("codex", ["codex", "pi"]) == []
    assert (shared / SKILL / "SKILL.md").is_file()

    assert router_skills.disconnect("codex", ["hermes"]) == SKILLS


@pytest.mark.parametrize("harness", ["hermes", "conductor", "cursor", "desktop"])
def test_harnesses_without_a_known_skill_directory_are_left_alone(harness):
    assert router_skills.sync(harness) == []
    assert router_skills.disconnect(harness, []) == []
    assert not (config_dir() / "skills.toml").exists()


def test_router_marker_survives_other_receipt_writes():
    target = _target()
    router_skills.sync("claude-code")

    record_receipt(target, "ramp-something-else")

    state = tomllib.loads((config_dir() / "skills.toml").read_text())
    assert state["targets"][str(target.resolve())]["router"] == SKILLS


@pytest.fixture
def no_catalog(monkeypatch):
    """No cached catalog, and no network to download one."""
    monkeypatch.setattr("ramp_cli.skills.active_skills_dir", lambda: None)
    monkeypatch.setattr("ramp_cli.commands.skills.active_skills_dir", lambda: None)

    def offline(version=None):
        raise RuntimeError("GitHub unavailable")

    monkeypatch.setattr("ramp_cli.commands.skills.download_skills", offline)


def test_list_shows_the_bundled_skill_without_a_catalog(no_catalog):
    result = CliRunner().invoke(cli, ["--agent", "skills", "list"])

    assert result.exit_code == 0, result.output
    assert [skill["name"] for skill in json.loads(result.stdout)["data"]] == [
        "add-router",
        "choose-model",
    ]
    assert "GitHub unavailable" in result.stderr


def test_update_leaves_router_installed_skills_to_router_refresh(monkeypatch):
    target = _target()
    router_skills.sync("claude-code")
    mine = target / "ramp-something-else"
    mine.mkdir()
    (mine / "SKILL.md").write_text("mine")
    record_receipt(target, mine.name)
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(update_module.subprocess, "run", run)

    update_module._update_optional_skills(Path("ramp"), [target])

    # Windows runs the installed CLI through sh, so find the name by position.
    installs = [
        command[command.index("install") + 1]
        for command in commands
        if "install" in command
    ]
    # Installing it by name would make Router's copy the user's own, which a
    # later disconnect then leaves behind.
    assert installs == ["something-else"]
    assert router_installed_skill_names(target) == SKILLS


def test_named_install_needs_no_catalog(tmp_path, no_catalog):
    target = tmp_path / ".claude" / "skills"

    result = CliRunner().invoke(
        cli, ["skills", "install", "add-router", "--target", str(target)]
    )

    assert result.exit_code == 0, result.output
    skill_md = (target / SKILL / "SKILL.md").read_text()
    assert "user-invocable: true" in skill_md
    assert (target / SKILL / "scripts/add_router.py").is_file()
    shown = CliRunner().invoke(cli, ["skills", "show", "add-router"])
    assert shown.exit_code == 0
    assert "name: add-router" in shown.output
