"""Skills that Router setup installs with every connected harness.

Connecting a harness with ``ramp router configure`` leaves the skills bundled
with this CLI in that harness's global skill directory, so an agent already
has them when a session starts. ``ramp router refresh`` and the background
sync keep those copies at the installed CLI's version.
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterable
from pathlib import Path

import click

from ramp_cli.router_connectors import skill as connector_skill
from ramp_cli.skills import (
    bundled_skill_names,
    install_bundled_skill,
    installed_skill_name,
    managed_skill_names,
    record_receipt,
    record_removal,
    release_receipt,
    removal_recorded,
    remove_bundled_skill,
    router_installed_skill_names,
)

# Set to turn the skills off. A configure run with it removes the copies
# Router installed and records the removal, which later runs then respect.
OPT_OUT_ENV = "RAMP_ROUTER_NO_SKILLS"
# Harnesses whose global skill directory this CLI knows.
HARNESSES = ("claude-code", "codex", "opencode", "pi", "antigravity")


def _target_dir(harness: str) -> Path | None:
    if harness not in HARNESSES:
        return None
    try:
        return connector_skill.target_dir(harness)
    except (OSError, ValueError, RuntimeError):
        return None


def _installed_names() -> list[str]:
    return [installed_skill_name(name) for name in bundled_skill_names()]


def sync(harness: str, *, quiet: bool = False) -> list[str]:
    """Install or refresh the bundled skills for one connected harness.

    Returns the installed names of skills that were not there before. Every
    receipted copy is brought to this CLI's version, whoever installed it,
    because a Router user's update runs this refresh and nothing else. A skill
    the user removed and a same-named directory this CLI has no receipt for
    are left as they are. Failures warn and never fail the setup around them;
    ``quiet`` is for background runs, which print nothing.
    """
    target = _target_dir(harness)
    if target is None:
        return []
    if os.environ.get(OPT_OUT_ENV):
        _turn_off(target, harness, quiet=quiet)
        return []
    added = []
    for name in bundled_skill_names():
        installed_name = installed_skill_name(name)
        try:
            status = _sync_one(target, name)
        except (OSError, ValueError) as exc:
            if not quiet:
                click.echo(
                    f"Warning: Could not install the {installed_name} skill "
                    f"for {harness}: {exc}",
                    err=True,
                )
            continue
        if status == "installed":
            added.append(installed_name)
        elif status == "unmanaged" and not quiet:
            click.echo(
                f"Warning: Skipped the {installed_name} skill for {harness}: "
                f"{target / installed_name} exists but was not installed by "
                "Ramp CLI. Move or remove it, then configure again.",
                err=True,
            )
    return added


def _sync_one(target: Path, name: str) -> str:
    installed_name = installed_skill_name(name)
    skill_dir = target / installed_name
    if removal_recorded(target, installed_name):
        return "skipped"
    # A receipt the user's own install created stays theirs: this refreshes
    # the files this CLI ships and never marks the copy as Router's to remove.
    managed = installed_name in managed_skill_names(target)
    if not managed and (skill_dir.exists() or skill_dir.is_symlink()):
        # No receipt at all: this CLI never writes into such a directory,
        # whatever it holds.
        return "unmanaged"
    created = not skill_dir.exists()
    try:
        status = install_bundled_skill(name, target)
        if not managed:
            record_receipt(target, installed_name, router=True)
    except BaseException:
        # A copy without a receipt is one no later run would touch again, so
        # a partial or unrecorded install must not stay behind. An interrupt
        # counts: it can land between two files.
        if created:
            shutil.rmtree(skill_dir, ignore_errors=True)
        raise
    return status


def _turn_off(target: Path, harness: str, *, quiet: bool) -> None:
    try:
        remove(harness)
        for installed_name in _installed_names():
            record_removal(target, installed_name)
    except (OSError, ValueError) as exc:
        if not quiet:
            click.echo(
                f"Warning: Could not turn off Router skills for {harness}: {exc}",
                err=True,
            )


def remove(harness: str, *, tombstone: bool = True) -> list[str]:
    """Remove the bundled skills Router setup installed for ``harness``.

    Only the files this CLI shipped go: nobody is asked before a disconnect or
    an opt-out, so files the user added to the directory stay. A copy the user
    installed with ``ramp skills install`` is theirs and stays whole.
    """
    target = _target_dir(harness)
    if target is None:
        return []
    owned = set(router_installed_skill_names(target))
    removed = []
    for name in bundled_skill_names():
        installed_name = installed_skill_name(name)
        if installed_name not in owned:
            continue
        remove_bundled_skill(name, target)
        release_receipt(target, installed_name, tombstone=tombstone)
        removed.append(installed_name)
    return removed


def disconnect(harness: str, still_connected: Iterable[str]) -> list[str]:
    """Remove a disconnected harness's Router skills, unless a harness that is
    still connected reads the same directory."""
    target = _target_dir(harness)
    if target is None:
        return []
    for other in still_connected:
        if other != harness and _target_dir(other) == target:
            return []
    try:
        return remove(harness, tombstone=False)
    except (OSError, ValueError) as exc:
        click.echo(
            f"Warning: Could not remove Router skills for {harness}: {exc}",
            err=True,
        )
        return []
