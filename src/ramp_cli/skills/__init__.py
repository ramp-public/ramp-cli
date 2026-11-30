"""Skill discovery for the verified ramp-public/skills catalog and the skills
bundled with this CLI."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import tomli_w

from ramp_cli.config.settings import config_dir
from ramp_cli.skills.remote import active_skills_dir
from ramp_cli.specs import SKILLS_DIR

AGENT_SKILL_DIRS = [
    ".claude/skills",
    ".codex/skills",
    ".cursor/skills",
    ".windsurf/skills",
]
INSTALLED_SKILL_PREFIX = "ramp-"
_CLI_TO_REMOTE_SKILL_NAMES = {
    "apply-to-ramp": "apply-for-account",
    "incorporate-with-ramp": "incorporate",
}
_REMOTE_TO_CLI_SKILL_NAMES = {
    remote: cli for cli, remote in _CLI_TO_REMOTE_SKILL_NAMES.items()
}
# Skills shipped inside the CLI with their scripts, templates and references.
# The public catalog carries one SKILL.md per skill, so a skill that needs
# supporting files is released with the CLI instead.
_BUNDLED_DIR = SKILLS_DIR / "bundled"
# Never part of a skill: what Python and Finder leave behind in a directory.
_BUNDLED_IGNORED_PARTS = frozenset({"__pycache__", ".DS_Store"})


def bundled_skill_names() -> list[str]:
    """Return the sorted names of the skills shipped inside this CLI."""
    try:
        return sorted(
            d.name
            for d in _BUNDLED_DIR.iterdir()
            if d.is_dir() and (d / "SKILL.md").is_file()
        )
    except OSError:
        return []


def is_bundled_skill(name: str) -> bool:
    return name in bundled_skill_names()


def _parse_frontmatter(text: str) -> dict[str, str]:
    """Extract name and description from YAML frontmatter.

    Handles multi-line |- strings by joining continuation lines.
    """
    m = re.match(r"^---\s*\n(.*?)\n---", text, re.DOTALL)
    if not m:
        return {}
    block = m.group(1)
    result: dict[str, str] = {}
    current_key: str | None = None
    current_lines: list[str] = []

    for line in block.splitlines():
        # New key
        kv = re.match(r"^(\w+):\s*(.*)$", line)
        if kv:
            if current_key and current_lines:
                result[current_key] = " ".join(current_lines).strip()
            current_key = kv.group(1)
            value = kv.group(2).strip()
            if value == "|-" or value == "|":
                current_lines = []
            else:
                current_lines = [value]
        elif current_key:
            current_lines.append(line.strip())

    if current_key and current_lines:
        result[current_key] = " ".join(current_lines).strip()

    # Strip surrounding quotes from YAML string values
    for k, v in result.items():
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ('"', "'"):
            result[k] = v[1:-1]

    return result


def skill_names() -> list[str]:
    """Return sorted list of skill directory names that contain a SKILL.md."""
    root = active_skills_dir()
    if root is None:
        return []
    return sorted(
        _REMOTE_TO_CLI_SKILL_NAMES.get(d.name, d.name)
        for d in root.iterdir()
        if d.is_dir() and (d / "SKILL.md").is_file()
    )


def available_skill_names() -> list[str]:
    """Every skill installable by name: the catalog's and the bundled ones."""
    return sorted(set(skill_names()).union(bundled_skill_names()))


def _skill_path(name: str) -> Path | None:
    if is_bundled_skill(name):
        # The bundled copy is the complete one; a catalog entry of the same
        # name could only carry its SKILL.md.
        return _BUNDLED_DIR / name / "SKILL.md"
    root = active_skills_dir()
    if root is None:
        return None
    remote_name = _CLI_TO_REMOTE_SKILL_NAMES.get(name, name)
    path = root / remote_name / "SKILL.md"
    return path if path.is_file() else None


def list_skills() -> list[dict[str, str]]:
    """Return list of {name, description} dicts for all available skills."""
    skills: list[dict[str, str]] = []
    for name in available_skill_names():
        path = _skill_path(name)
        assert path is not None
        fm = _parse_frontmatter(path.read_text(encoding="utf-8"))
        desc = fm.get("description", "")
        # Take only the first sentence for the short description
        first_line = desc.split(". ")[0].rstrip(".") if desc else ""
        skills.append({"name": name, "description": first_line})
    return skills


def get_skill_content(name: str) -> str | None:
    """Return full SKILL.md content for a skill, or None if not found."""
    path = _skill_path(name)
    if path:
        return path.read_text(encoding="utf-8")
    return None


def detect_agent_dir() -> Path | None:
    """Walk up from cwd to find the first project root with an agent skill directory."""
    cwd = Path.cwd()
    for directory in [cwd, *cwd.parents]:
        for agent_dir in AGENT_SKILL_DIRS:
            candidate = directory / agent_dir
            if candidate.is_dir():
                return candidate
    return None


def installed_skill_name(name: str) -> str:
    """Return the namespaced directory and frontmatter name for a skill."""
    return f"{INSTALLED_SKILL_PREFIX}{name}"


def _rewrite_frontmatter_name(content: str, new_name: str) -> str:
    """Rewrite the frontmatter ``name`` field to ``new_name``.

    Only the leading frontmatter block is touched, never a ``name:`` line
    in the body.
    """
    m = re.match(r"^---\s*\n(.*?\n)---", content, re.DOTALL)
    if not m:
        return content
    block, changed = re.subn(
        r"(?m)^name:\s*.*$", f"name: {new_name}", m.group(1), count=1
    )
    if not changed:
        return content
    return content[: m.start(1)] + block + content[m.end(1) :]


def _installed_skill_md(content: str, name: str, target_dir: Path) -> str:
    """Render a SKILL.md as installed: namespaced, and invocable in Claude Code."""
    content = _rewrite_frontmatter_name(content, installed_skill_name(name))
    needs_inject = target_dir.name == "skills" and target_dir.parent.name == ".claude"
    if needs_inject and "user-invocable:" not in content:
        content = content.replace(
            "\n---\n",
            "\nuser-invocable: true\n---\n",
            1,
        )
    return content


def install_skill(name: str, target_dir: Path) -> str:
    """Copy an available skill into target_dir/ramp-<name>/, rewriting its
    frontmatter name to match. A catalog skill is its SKILL.md; a bundled
    skill also brings its supporting files. Callers own migration and receipts.

    Returns 'installed' or 'updated'.
    """
    if is_bundled_skill(name):
        status = install_bundled_skill(name, target_dir)
        return "updated" if status == "unchanged" else status

    source = _skill_path(name)
    if source is None:
        msg = f"Skill not found: {name}"
        raise FileNotFoundError(msg)

    dest_dir = target_dir / installed_skill_name(name)
    dest_file = dest_dir / "SKILL.md"
    status = "updated" if dest_file.exists() else "installed"

    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source, dest_file)
    dest_file.write_text(
        _installed_skill_md(dest_file.read_text(encoding="utf-8"), name, target_dir),
        encoding="utf-8",
    )

    return status


def _bundled_skill_files(name: str, target_dir: Path) -> dict[Path, bytes]:
    """Every file of a bundled skill as installed, keyed by its relative path."""
    source = _BUNDLED_DIR / name
    if not (source / "SKILL.md").is_file():
        raise FileNotFoundError(f"Skill not found: {name}")
    installed: dict[Path, bytes] = {}
    for path in sorted(source.rglob("*")):
        relative = path.relative_to(source)
        if (
            not path.is_file()
            or path.suffix == ".pyc"
            or _BUNDLED_IGNORED_PARTS.intersection(relative.parts)
        ):
            continue
        installed[relative] = path.read_bytes()
    # Read as text, like a catalog skill: a Windows checkout's line endings
    # would otherwise hide the frontmatter from the rewrite.
    installed[Path("SKILL.md")] = _installed_skill_md(
        (source / "SKILL.md").read_text(encoding="utf-8"), name, target_dir
    ).encode("utf-8")
    return installed


def install_bundled_skill(name: str, target_dir: Path) -> str:
    """Write a bundled skill and its supporting files into target_dir/ramp-<name>/.

    Each shipped file replaces the installed one; any other file in the
    directory is left alone, like a catalog skill's. Nothing is written when
    the installed copy already matches, so a background refresh costs a read.
    Callers own receipts.

    Returns 'installed', 'updated' or 'unchanged'.
    """
    expected = _bundled_skill_files(name, target_dir)
    dest_dir = target_dir / installed_skill_name(name)
    if dest_dir.is_symlink():
        # Writing through a link would change files outside the skill directory.
        raise OSError(f"{dest_dir} is a symbolic link")
    status = "updated" if (dest_dir / "SKILL.md").exists() else "installed"
    stale = []
    for relative, content in expected.items():
        dest_file = dest_dir / relative
        for parent in list(dest_file.relative_to(dest_dir).parents)[:-1]:
            if (dest_dir / parent).is_symlink():
                raise OSError(f"{dest_dir / parent} is a symbolic link")
        try:
            current = None if dest_file.is_symlink() else dest_file.read_bytes()
        except OSError:
            current = None
        if current != content:
            stale.append((dest_file, content))
    if not stale:
        return "unchanged"
    for dest_file, content in stale:
        dest_file.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{dest_file.name}.", dir=dest_file.parent
        )
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(content)
            # mkstemp files are private; a skill file is readable like any other.
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, dest_file)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise
    return status


def remove_bundled_skill(name: str, target_dir: Path) -> None:
    """Delete the files a bundled skill shipped from target_dir/ramp-<name>/.

    The reverse of ``install_bundled_skill``: files the user added stay, and
    the directory goes only once nothing of theirs is left in it. Callers own
    receipts.
    """
    dest_dir = target_dir / installed_skill_name(name)
    if dest_dir.is_symlink() or not dest_dir.is_dir():
        return
    for relative in _bundled_skill_files(name, target_dir):
        if any((dest_dir / parent).is_symlink() for parent in relative.parents[:-1]):
            continue
        (dest_dir / relative).unlink(missing_ok=True)
    # Deepest first, so a directory emptied by its children goes too. Python's
    # bytecode cache for the skill's script is not the user's file.
    directories = sorted(
        (path for path in dest_dir.rglob("*") if path.is_dir()),
        key=lambda path: len(path.parts),
        reverse=True,
    )
    for directory in [*directories, dest_dir]:
        if directory.is_symlink():
            continue
        if directory.name == "__pycache__":
            shutil.rmtree(directory, ignore_errors=True)
            continue
        try:
            directory.rmdir()
        except OSError:
            pass  # Still holds a file the user added.


def _state_path() -> Path:
    """Skill sync state lives in its own file, separate from config.toml, so
    skill writes can never clobber the auth tokens stored there."""
    return config_dir() / "skills.toml"


_VALID_NAME = re.compile(r"[a-z0-9][a-z0-9-]*")


def _valid_name(name: object) -> bool:
    return isinstance(name, str) and _VALID_NAME.fullmatch(name) is not None


@contextmanager
def _state_lock() -> Iterator[None]:
    """Serialize a read-modify-write of skills.toml.

    The file is rewritten whole from an in-memory snapshot, and Router's
    background sync records receipts too, so two unlocked writers would each
    keep their own view and the last one would drop the other's receipt.
    """
    from ramp_cli.commands.claude_code import advisory_lock  # noqa: PLC0415

    with advisory_lock(config_dir() / ".skills.lock"):
        yield


def _load_state() -> dict[str, dict]:
    """Load exact installed names and removal tombstones per target directory.

    An entry's optional ``router`` list names the receipts Router setup
    created, which disconnecting the harness removes again.
    """
    try:
        raw = tomllib.loads(_state_path().read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if isinstance(raw.get("targets"), dict):
        return _parse_targets(raw["targets"])
    return _migrate_known(raw.get("known"))


def _parse_targets(raw_targets: dict) -> dict[str, dict]:
    state: dict[str, dict] = {}
    for target, raw_entry in raw_targets.items():
        if not isinstance(target, str) or not isinstance(raw_entry, dict):
            continue
        raw_skills = raw_entry.get("skills")
        skills = (
            [name for name in raw_skills if _valid_name(name)]
            if isinstance(raw_skills, list)
            else []
        )
        raw_removed = raw_entry.get("removed")
        removed = (
            [name for name in raw_removed if _valid_name(name)]
            if isinstance(raw_removed, list)
            else []
        )
        raw_router = raw_entry.get("router")
        router = (
            [name for name in raw_router if name in skills]
            if isinstance(raw_router, list)
            else []
        )
        if skills or removed:
            state[target] = {
                "skills": sorted(set(skills)),
                "removed": sorted(set(removed)),
                "router": sorted(set(router)),
            }
    return state


def _migrate_known(raw_known: object) -> dict[str, dict]:
    if not isinstance(raw_known, dict):
        return {}
    state: dict[str, dict] = {}
    for target, names in raw_known.items():
        if not isinstance(target, str) or not isinstance(names, str):
            continue
        skills = [name for name in names.split() if _valid_name(name)]
        if skills:
            state[target] = {"skills": skills, "removed": []}
    return state


def _write_state(state: dict[str, dict]) -> None:
    """Persist receipts atomically, without touching auth configuration.

    A fully drained state removes skills.toml instead of leaving an empty
    stub. Write failures propagate: an install without a durable ownership
    receipt is not a successful install.
    """
    path = _state_path()
    if not state:
        path.unlink(missing_ok=True)
        return
    targets = {
        target: _serialize_entry(entry) for target, entry in sorted(state.items())
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".skills.", suffix=".toml", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(tomli_w.dumps({"targets": targets}).encode())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _serialize_entry(entry: dict) -> dict:
    serialized: dict[str, object] = {}
    if entry["removed"]:
        serialized["removed"] = sorted(entry["removed"])
    if entry.get("router"):
        serialized["router"] = sorted(entry["router"])
    if entry["skills"]:
        serialized["skills"] = sorted(entry["skills"])
    return serialized


def previously_removed_skills(target_dir: Path) -> list[str]:
    """Catalog skills that must not be reinstalled by ``install --all``.

    Two signals protect a user's removals: a receipt whose directory no
    longer exists (the skill was deleted by hand) and an entry in the
    target's ``removed`` list (the skill was removed via ``skills
    uninstall``). A target with no recorded state has nothing to protect.
    """
    entry = _load_state().get(str(target_dir.resolve()))
    if entry is None:
        return []
    gone = {
        name
        for name in entry["skills"]
        if not (target_dir / name / "SKILL.md").is_file()
    }
    protected = gone.union(entry["removed"])
    # Either the legacy or the namespaced name protects the catalog skill.
    return [
        name
        for name in skill_names()
        if name in protected or installed_skill_name(name) in protected
    ]


def record_receipt(
    target_dir: Path,
    installed_name: str,
    replaces: str | None = None,
    *,
    router: bool = False,
) -> None:
    """Record one successfully installed child directory in ``target_dir``.

    ``router`` marks a new receipt as created by Router setup, which
    disconnecting the harness removes again. Any other install is the user's:
    it takes over a receipt Router created, and a skill the user installed
    first keeps its unmarked receipt.

    The target plus ``installed_name`` is the exact path Ramp owns. Recording
    it also clears the name from the target's ``removed`` list: an explicit
    install restores a previously removed skill. ``replaces`` retires the
    legacy name's receipt and tombstone in the same write. Write failures
    propagate so the caller can roll back a newly created directory.
    """
    if not _valid_name(installed_name):
        raise ValueError(f"Invalid installed skill name: {installed_name!r}")
    with _state_lock():
        state = _load_state()
        target = str(target_dir.resolve())
        entry = state.setdefault(target, {"skills": [], "removed": []})
        if installed_name not in entry["skills"]:
            entry["skills"].append(installed_name)
            if router:
                entry.setdefault("router", []).append(installed_name)
        elif not router and installed_name in entry.get("router", []):
            entry["router"].remove(installed_name)
        if installed_name in entry["removed"]:
            entry["removed"].remove(installed_name)
        if replaces and replaces != installed_name:
            if replaces in entry["skills"]:
                entry["skills"].remove(replaces)
            if replaces in entry["removed"]:
                entry["removed"].remove(replaces)
        _write_state(state)


def record_removal(target_dir: Path, installed_name: str) -> None:
    """Record that ``installed_name`` must stay out of ``target_dir``.

    The tombstone ``skills uninstall`` leaves, for a skill that was never
    installed there: Router setup run with its skills turned off.
    """
    if not _valid_name(installed_name):
        raise ValueError(f"Invalid installed skill name: {installed_name!r}")
    with _state_lock():
        state = _load_state()
        entry = state.setdefault(
            str(target_dir.resolve()), {"skills": [], "removed": []}
        )
        if installed_name in entry["skills"] or installed_name in entry["removed"]:
            return
        entry["removed"].append(installed_name)
        _write_state(state)


def release_receipt(
    target_dir: Path, installed_name: str, *, tombstone: bool = False
) -> None:
    """Give up ownership of ``installed_name`` without deleting its directory.

    For a caller that removed its own files and left the user's in place.
    ``tombstone`` also records the removal, so later installs leave the skill
    out; without it the skill can simply be installed again.
    """
    with _state_lock():
        state = _load_state()
        target = str(target_dir.resolve())
        entry = state.get(target)
        if entry is None or installed_name not in entry["skills"]:
            return
        entry["skills"].remove(installed_name)
        if installed_name in entry.get("router", []):
            entry["router"].remove(installed_name)
        if tombstone and installed_name not in entry["removed"]:
            entry["removed"].append(installed_name)
        if not entry["skills"] and not entry["removed"]:
            del state[target]
        _write_state(state)


def removal_recorded(target_dir: Path, installed_name: str) -> bool:
    """Whether the user removed ``installed_name`` from ``target_dir``.

    Either signal that protects a removal from ``install --all``: a tombstone,
    or a receipt whose directory was deleted by hand.
    """
    entry = _load_state().get(str(target_dir.resolve()))
    if entry is None:
        return False
    if installed_name in entry["removed"]:
        return True
    return (
        installed_name in entry["skills"]
        and not (target_dir / installed_name / "SKILL.md").is_file()
    )


def router_installed_skill_names(target_dir: Path) -> list[str]:
    """Receipts in ``target_dir`` that Router setup created."""
    entry = _load_state().get(str(target_dir.resolve()))
    return sorted(entry.get("router", [])) if entry else []


def managed_skill_names(target_dir: Path) -> list[str]:
    """Receipt-recorded skill names for ``target_dir``."""
    entry = _load_state().get(str(target_dir.resolve()))
    return sorted(entry["skills"]) if entry else []


def managed_skill_targets() -> list[Path]:
    """Targets containing at least one existing receipt-backed skill."""
    targets = []
    for target, entry in _load_state().items():
        target_dir = Path(target)
        if any((target_dir / name / "SKILL.md").is_file() for name in entry["skills"]):
            targets.append(target_dir)
    return sorted(targets, key=str)


def uninstall_skills(
    target_dir: Path,
    names: list[str] | None = None,
) -> list[str]:
    """Remove exact receipt-backed child directories from ``target_dir``."""
    with _state_lock():
        state = _load_state()
        target = str(target_dir.resolve())
        entry = state.get(target)
        if entry is None:
            return []

        managed = set(entry["skills"])
        requested = sorted(managed if names is None else managed & set(names))
        removed: list[str] = []
        for name in requested:
            skill_dir = target_dir / name
            if skill_dir.is_dir():
                shutil.rmtree(skill_dir)
                removed.append(name)
            entry["skills"].remove(name)
            if name in entry.get("router", []):
                entry["router"].remove(name)
            if name not in entry["removed"]:
                entry["removed"].append(name)
            _write_state(state)
        return removed
