"""Host-side Claude Desktop configuration for Ramp Router.

Claude Desktop's shell runs in an isolated VM, so it cannot configure the
Desktop application that hosts it.  The Ramp CLI runs on the host and can use
the same local configuration library as Claude's own third-party inference UI.
"""

from __future__ import annotations

import base64
import csv
import ctypes
import glob
import hashlib
import hmac
import json
import ntpath
import os
import plistlib
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit
from xml.parsers.expat import ExpatError

import click

from ramp_cli import __version__
from ramp_cli.commands import router_local_auth, router_repo, router_winsec
from ramp_cli.commands.claude_code import RAMP_CLI_VERSION_HEADER

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX
    msvcrt = None

try:
    import winreg
except ImportError:  # pragma: no cover - POSIX
    winreg = None

CLAUDE_BUNDLE_ID = "com.anthropic.claudefordesktop"
_UNSUPPORTED_HOST = (
    "Automatic Claude Desktop setup currently supports macOS and Windows only."
)
CLAUDE_COWORK_URL = "claude://cowork/"
_CLAUDE_URL = "claude://"
# Desktop's Store package has shipped under both of these identities.
_WINDOWS_PACKAGE_FAMILIES = (
    "Claude_pzs8sxrjxfjjc",
    "AnthropicPBC.Claude_fnn82j28hfe8t",
)
# Windows 11's first build. Before it, a packaged Desktop keeps its data in
# the package folder; from it on, Desktop reads only the direct folder.
_WINDOWS_11_BUILD = 22000
_WINDOWS_POLICY_KEY = r"SOFTWARE\Policies\Claude"
# Claude Code's CLI is also claude.exe, so Desktop is told apart by where it
# is installed: the Store package or the older per-user installer.
_WINDOWS_DESKTOP_IMAGE_MARKERS = (
    "\\windowsapps\\claude_",
    "\\windowsapps\\anthropicpbc.claude_",
    "\\anthropicclaude\\",
)
GATEWAY_CLIENT_HEADER = "X-Gateway-Client"
GATEWAY_CLIENT = "claude-cowork"
PROFILE_NAME = "Ramp Router"
STATE_VERSION = 1

_APP_SUPPORT_OVERRIDE = "RAMP_CLAUDE_DESKTOP_APP_SUPPORT"
_PREFERENCES_DOMAIN = "com.anthropic.claudefordesktop"
_PREFERENCES_OVERRIDE = "RAMP_CLAUDE_DESKTOP_PREFERENCES"
_STATE_FILE = "ramp-router-cowork-state.json"
_SESSION_OWNERS_FILE = "ramp-router-session-owners.json"
_PENDING_MODEL_FILE = "ramp-router-desktop-pending-model.json"
_DESKTOP_CONFIG_FILE = "claude_desktop_config.json"
_LOCAL_AGENT_SESSIONS_DIR = "local-agent-mode-sessions"
_ACCOUNT_SETTINGS_FILE = "cowork_account_settings.json"
_CODE_SESSIONS_DIR = "claude-code-sessions"
_SKILLS_PLUGIN_DIR = "skills-plugin"
_RPM_DIR = "rpm"
_COWORK_SETTINGS_FILE = "cowork_settings.json"
_SKILLS_MANIFEST_FILE = "manifest.json"
_SKILL_MD_FILE = "SKILL.md"
_ANT_DID_FILE = "ant-did"
# Built-in/bundled Anthropic skills Claude Desktop writes into 3P skills-plugin
# on startup; mirrored rpm skills must never collide with them.
_BUNDLED_ANTHROPIC_SKILLS = frozenset(
    {
        "consolidate-memory",
        "docx",
        "explain-usage",
        "frontend-design",
        "pdf",
        "pdf-reading",
        "pptx",
        "setup-claude",
        "setup-cowork",
        "xlsx",
    }
)
_DEFAULT_THIRD_PARTY_ORG = "00000000-0000-4000-8000-000000000001"
_MODEL_SELECTOR_KEY = "__model_selector_state"
# The selector surfaces Desktop keeps a model for in Router (3P) mode.
_MODEL_SURFACES = ("cowork", "code")
_ONE_MILLION_SUFFIX = "[1m]"
_MODEL_HASH_ALPHABET = frozenset("0123456789abcdef")
_MODEL_HASH_MIN_CHARS = 6
_ROUTER_MODEL_ID_MARKER = "-router-"
# Claude Desktop 3P runs its bundled renderer at app://localhost and gates
# the "You're using Gateway" top banner on localStorage.seenInferenceSetupHint.
# Pre-seeding that flag on a fresh 3P profile lets the "Pick up where you left
# off" import banner take the top banner slot immediately on first launch.
_LOCAL_STORAGE_ORIGIN = b"app://localhost"
_SETUP_HINT_DISMISSED_KEY = b"seenInferenceSetupHint"
_SETUP_HINT_DISMISSED_VALUE = b"1"
_LEVELDB_BLOCK_SIZE = 32768
_WINDOWS_EPOCH_OFFSET_SECONDS = 11644473600


def _is_windows() -> bool:
    return sys.platform == "win32"


def _app_support_override() -> Path | None:
    override = os.environ.get(_APP_SUPPORT_OVERRIDE)
    return Path(override).expanduser() if override else None


def _windows_data_root(variable: str, fallback: str) -> Path:
    value = os.environ.get(variable, "").strip()
    return Path(value) if value else Path.home() / "AppData" / fallback


def _windows_package_dirs() -> tuple[Path, ...]:
    packages = _windows_data_root("LOCALAPPDATA", "Local") / "Packages"
    return tuple(packages / family for family in _WINDOWS_PACKAGE_FAMILIES)


def _windows_claude_data_roots() -> tuple[Path, ...]:
    data_dir = _windows_data_root("LOCALAPPDATA", "Local") / "Claude-Data"
    return tuple(data_dir / family.lower() for family in _WINDOWS_PACKAGE_FAMILIES)


def _windows_package_cache() -> Path:
    caches = [package / "LocalCache" for package in _windows_package_dirs()]
    return next((cache for cache in caches if cache.is_dir()), caches[0])


def _windows_build() -> int:
    version = getattr(sys, "getwindowsversion", None)
    return version().build if version else 0


def _windows_root(direct: Path, packaged: Path, *, prefer_packaged: bool) -> Path:
    """Desktop's folder, or the Store package's private copy of it.

    Windows can redirect a packaged app's AppData writes into its package
    folder. An absent direct folder always falls back to the copy there.
    """
    if packaged.exists() and (prefer_packaged or not direct.exists()):
        return packaged
    return direct


def _preference_paths() -> tuple[Path, ...]:
    """Where Desktop's managed and user preferences can set ``sshHostAllowlist``."""
    name = f"{_PREFERENCES_DOMAIN}.plist"
    override = os.environ.get(_PREFERENCES_OVERRIDE)
    if override:
        return (Path(override).expanduser() / name,)
    if os.environ.get(_APP_SUPPORT_OVERRIDE) or _is_windows():
        return ()  # a relocated Desktop has no system-wide preferences
    managed = Path("/Library/Managed Preferences")
    user = os.environ.get("USER", "")
    return (
        *((managed / user / name,) if user else ()),
        managed / name,
        Path.home() / "Library" / "Preferences" / name,
    )


def _windows_policy_allows_ssh() -> bool:
    """Whether Desktop's Windows policy keys set ``sshHostAllowlist``."""
    if winreg is None:
        return True
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, _WINDOWS_POLICY_KEY) as key:
                value, _kind = winreg.QueryValueEx(key, "sshHostAllowlist")
        except FileNotFoundError:
            continue
        except OSError:
            return True
        if value:
            return True
    return False


def ssh_remote_sessions_enabled() -> bool:
    """Whether Desktop may run Code sessions on SSH hosts.

    Those sessions refuse a gateway on device localhost, so the Router agent's
    loopback URL would break them. Unreadable preferences count as enabled.
    """
    if (
        _is_windows()
        and not os.environ.get(_PREFERENCES_OVERRIDE)
        and _app_support_override() is None
    ):
        return _windows_policy_allows_ssh()
    for path in _preference_paths():
        try:
            preferences = plistlib.loads(path.read_bytes())
        except FileNotFoundError:
            continue
        except (OSError, ValueError, ExpatError):
            return True  # unreadable or truncated, as an interrupted write leaves it
        if isinstance(preferences, dict) and preferences.get("sshHostAllowlist"):
            return True
    return False


def _desktop_credentials(base_url: str, api_key: str) -> tuple[str, str]:
    """The agent's endpoint/token pair, or the direct pair for SSH sessions."""
    if ssh_remote_sessions_enabled():
        return router_repo.unwrap_url(base_url), api_key
    return router_repo.client_credentials(base_url, api_key)


def state_path() -> Path:
    return _first_party_root() / _STATE_FILE


def _first_party_root() -> Path:
    override = _app_support_override()
    if override is not None:
        return override / "Claude"
    if _is_windows():
        for migrated in _windows_claude_data_roots():
            if migrated.is_dir():
                return migrated
        return _windows_root(
            _windows_data_root("APPDATA", "Roaming") / "Claude",
            _windows_package_cache() / "Roaming" / "Claude",
            prefer_packaged=False,
        )
    return Path.home() / "Library" / "Application Support" / "Claude"


def _third_party_root() -> Path:
    override = _app_support_override()
    if override is not None:
        return override / "Claude-3p"
    if _is_windows():
        direct = _windows_data_root("LOCALAPPDATA", "Local") / "Claude-3p"
        if _windows_build() >= _WINDOWS_11_BUILD:
            return direct
        return _windows_root(
            direct,
            _windows_package_cache() / "Local" / "Claude-3p",
            prefer_packaged=True,
        )
    return Path.home() / "Library" / "Application Support" / "Claude-3p"


def _desktop_config_path() -> Path:
    return _third_party_root() / _DESKTOP_CONFIG_FILE


def _config_library_path() -> Path:
    return _third_party_root() / "configLibrary"


def _config_meta_path() -> Path:
    return _config_library_path() / "_meta.json"


def _profile_path(profile_id: str) -> Path:
    return _config_library_path() / f"{profile_id}.json"


@contextmanager
def transaction_lock():
    """Serialize all Cowork configuration read-modify-write transactions."""
    if fcntl is None and msvcrt is None:
        # Paths that skip the preflight, such as disabling the Desktop
        # connector, still get the same answer it gives.
        raise click.ClickException(_UNSUPPORTED_HOST)
    lock_path = state_path().parent / ".ramp-router-cowork.lock"
    lock_file = None
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_file = lock_path.open("a+b")
        if fcntl is not None:
            os.chmod(lock_path, 0o600)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        else:
            # msvcrt locks a byte range, which has to exist.
            lock_file.seek(0, 2)
            if lock_file.tell() == 0:
                lock_file.write(b"\0")
                lock_file.flush()
            lock_file.seek(0)
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
    except OSError as exc:
        if lock_file is not None:
            try:
                lock_file.close()
            except OSError:
                pass
        raise click.ClickException(
            f"Could not lock Claude Desktop configuration {lock_path}: {exc}"
        ) from None
    try:
        yield
    finally:
        try:
            if fcntl is not None:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            else:
                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            lock_file.close()


def _read_object(path: Path, label: str) -> tuple[dict, bool]:
    if not path.exists():
        return {}, False
    try:
        # Windows editors may save Desktop's JSON with a byte order mark.
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, ValueError) as exc:
        raise click.ClickException(f"Could not read {label} {path}: {exc}") from None
    if not isinstance(value, dict):
        raise click.ClickException(
            f"Could not read {label} {path}: expected an object."
        )
    return value, True


def _write_private_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        if _is_windows():
            # Modes mean nothing on Windows: this user and SYSTEM only, set
            # before the key is written (a rename keeps it).
            router_winsec.secure(Path(temporary))
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        try:
            os.unlink(temporary)
        except OSError:
            pass
        raise


def _write_private_text(path: Path, text: str) -> None:
    _write_private_bytes(path, text.encode("utf-8"))


def _write_private_json(path: Path, value: dict) -> None:
    _write_private_text(path, json.dumps(value, indent=2) + "\n")


def _snapshot_key(value: dict, key: str) -> dict:
    return {"present": key in value, "value": value.get(key)}


def _restore_key(value: dict, key: str, snapshot: object) -> None:
    if not isinstance(snapshot, dict) or not isinstance(snapshot.get("present"), bool):
        raise click.ClickException("Could not read the Claude Desktop restore state.")
    if snapshot["present"]:
        value[key] = snapshot.get("value")
    else:
        value.pop(key, None)


def _restore_owned_key(
    value: dict,
    key: str,
    snapshot: object,
    *,
    written_present: bool,
    written_value: object = None,
) -> None:
    """Restore a key only while it still has the value written by this CLI."""
    if key in value:
        if not written_present or value[key] != written_value:
            return
    elif written_present:
        return
    _restore_key(value, key, snapshot)


def _credential_marker(api_key: str, *, salt: str | None = None) -> dict[str, str]:
    raw_salt = bytes.fromhex(salt) if salt is not None else secrets.token_bytes(16)
    return {
        "salt": raw_salt.hex(),
        "digest": hmac.new(
            raw_salt, api_key.encode("utf-8"), hashlib.sha256
        ).hexdigest(),
    }


# Desktop replaces a profile's key with a copy only it can open.
_SEALED_PREFIX = "__sealed__:v1:"


def _credential_receipt(api_key: str, base_url: str) -> dict:
    """Receipt fields to recognize the key, plus a local token to use it sealed."""
    receipt: dict = {"credential_marker": _credential_marker(api_key)}
    ref = api_key if api_key.startswith(router_local_auth.TOKEN_PREFIX) else None
    if ref is None and (health := router_repo.health_token(create=True)):
        try:
            ref = router_local_auth.register(
                router_repo.config_dir() / "router-agent-credentials",
                health,
                urlsplit(router_repo.unwrap_url(base_url)).netloc.lower(),
                api_key,
            )
        except (OSError, ValueError):
            pass
    # Always set: a stale ref would hand back the previous key once sealed.
    receipt["credential_ref"] = ref
    return receipt


def _profile_key(api_key: object, state: dict) -> str | None:
    """The usable key for a profile key this CLI wrote, else None.

    Desktop seals the key after launch, and only Desktop can open it. The CLI
    owns this profile, so a seal resolves to the key this setup recorded;
    'ramp router configure desktop' is how its key changes. The profile's
    other fields are still checked before anything is rewritten.
    """
    if _credential_matches(api_key, state.get("credential_marker")):
        return str(api_key)
    if isinstance(api_key, str) and api_key.startswith(_SEALED_PREFIX):
        return _recorded_key(state)
    return None


def _recorded_key(state: dict) -> str | None:
    """The key this setup wrote, read from CLI storage instead of Desktop.

    Refresh and model sync run while Desktop is closed, so they cannot ask it
    to open a sealed key. The receipt's local token is written with its
    marker. Older receipts lack one; for those, use a saved credential only
    when it matches this setup's marker.
    """
    ref = state.get("credential_ref")
    if isinstance(ref, str):
        return ref
    marker = state.get("credential_marker")
    directory = router_repo.config_dir() / "router-agent-credentials"
    try:
        records = sorted(directory.glob("*.json"))
    except OSError:
        return None
    for path in records:
        try:
            record = json.loads(router_local_auth.read_private(path))
            token_path = path.with_suffix(".token")
            token = (
                router_local_auth.read_private(token_path).strip()
                if token_path.exists()
                else None
            )
        except (OSError, ValueError):
            continue
        api_key = record.get("api_key") if isinstance(record, dict) else None
        for candidate in (token, api_key):
            if isinstance(candidate, str) and _credential_matches(candidate, marker):
                return candidate
    return None


def _credential_matches(api_key: object, marker: object) -> bool:
    if not isinstance(api_key, str) or not isinstance(marker, dict):
        return False
    salt = marker.get("salt")
    digest = marker.get("digest")
    if not isinstance(salt, str) or not isinstance(digest, str):
        return False
    if (
        len(salt) != 32
        or len(digest) != 64
        or any(c not in "0123456789abcdef" for c in salt + digest)
    ):
        return False
    try:
        actual = _credential_marker(api_key, salt=salt)["digest"]
    except (ValueError, UnicodeError):
        return False
    return hmac.compare_digest(actual, digest)


def gateway_base_url(router_base_url: str, *, local_token: bool = False) -> str:
    """Return the base Claude expects before it appends its own ``/v1``."""
    value = router_base_url.strip().rstrip("/")
    if value.endswith("/v1"):
        value = value[:-3].rstrip("/")
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname
        # Accessing port also validates malformed/non-numeric authorities.
        parsed.port
    except ValueError:
        raise click.ClickException(
            "Claude Desktop requires a valid HTTPS Router base URL."
        ) from None
    if (
        (
            parsed.scheme != "https"
            and not (
                local_token
                and router_repo.is_wrapped(value)
                and hostname == "127.0.0.1"
                and parsed.port == router_repo.port()
            )
        )
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise click.ClickException("Claude Desktop requires an HTTPS Router base URL.")
    return value


def read_setup_file(path: Path) -> tuple[str, str]:
    """Read the browser handoff without ever rendering its credential."""
    try:
        setup, _ = _read_object(path, "Ramp Router setup file")
    except click.ClickException:
        raise click.BadParameter(
            f"{path} is not valid Ramp Router setup JSON. Download a new file "
            "from Router and try again.",
            param_hint="'--setup-file'",
        ) from None
    api_key = setup.get("api_key")
    base_url = setup.get("base_url")
    if (
        setup.get("version") != 1
        or setup.get("name") != PROFILE_NAME
        or not isinstance(api_key, str)
        or not api_key.strip()
        or not isinstance(base_url, str)
        or not base_url.strip()
    ):
        raise click.BadParameter(
            f"The Ramp Router setup file {path} is invalid. Download a new one "
            "from Router and try again.",
            param_hint="'--setup-file'",
        )
    # Validate before the caller changes app state. The app-facing value is
    # normalized later, but keeping /v1 here lets model discovery use the same
    # endpoint the setup file described.
    try:
        gateway_base_url(base_url)
    except click.ClickException as exc:
        raise click.BadParameter(exc.message, param_hint="'--setup-file'") from None
    return base_url.strip().rstrip("/"), api_key.strip()


def _profile(api_key: str, router_base_url: str) -> dict:
    return {
        "inferenceProvider": "gateway",
        "inferenceGatewayBaseUrl": gateway_base_url(
            router_base_url,
            local_token=api_key.startswith(router_local_auth.TOKEN_PREFIX),
        ),
        "inferenceCredentialKind": "static",
        "inferenceGatewayApiKey": api_key,
        "inferenceGatewayAuthScheme": "bearer",
        "inferenceCustomHeaders": {
            GATEWAY_CLIENT_HEADER: GATEWAY_CLIENT,
            RAMP_CLI_VERSION_HEADER: __version__,
        },
        "modelDiscoveryEnabled": True,
        "claudeAiImport": {
            "enabled": True,
            "bannerBehavior": "show",
            "automatic3pImport": True,
        },
    }


def _merge_profile(existing: dict, written: dict) -> dict:
    """The CLI's fields written over a profile Desktop or the user extended.

    Fields Desktop adds in newer versions, and headers someone added, are
    kept; the CLI's own fields and headers always take the written values.
    """
    merged = {**existing, **written}
    headers = existing.get("inferenceCustomHeaders")
    if isinstance(headers, dict):
        merged["inferenceCustomHeaders"] = {
            **headers,
            **written["inferenceCustomHeaders"],
        }
    claude_ai_import = existing.get("claudeAiImport")
    written_import = written.get("claudeAiImport")
    if isinstance(claude_ai_import, dict) and isinstance(written_import, dict):
        merged["claudeAiImport"] = {
            **claude_ai_import,
            **written_import,
        }
    return merged


def _cli_settings(profile: dict) -> dict:
    """The profile with the CLI's headers, model discovery, and import settings restored."""
    current = _profile("placeholder", "https://router.invalid/v1")
    return _merge_profile(
        profile,
        {
            "inferenceCustomHeaders": current["inferenceCustomHeaders"],
            "modelDiscoveryEnabled": current["modelDiscoveryEnabled"],
            "claudeAiImport": current["claudeAiImport"],
        },
    )


def _host_supported() -> bool:
    return sys.platform in ("darwin", "win32")


def _ensure_supported_host() -> None:
    if not _host_supported():
        raise click.ClickException(_UNSUPPORTED_HOST)


def _run_quiet(command: list[str], *, timeout: float = 15) -> int:
    try:
        return subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        ).returncode
    except (OSError, subprocess.SubprocessError):
        return -1


def _system32_tool(name: str) -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return ntpath.join(root, "System32", name)


def _windows_image_path(pid: int) -> str | None:
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = ctypes.c_void_p
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = ctypes.c_ulong(len(path))
        if kernel.QueryFullProcessImageNameW(
            ctypes.c_void_p(handle), 0, path, ctypes.byref(size)
        ):
            return path.value
        return None
    finally:
        kernel.CloseHandle(ctypes.c_void_p(handle))


def _is_desktop_image(path: str | None) -> bool:
    lowered = (path or "").lower()
    return any(marker in lowered for marker in _WINDOWS_DESKTOP_IMAGE_MARKERS)


def _windows_claude_pids() -> list[int]:
    try:
        # Bytes, not text: tasklist writes in the console's OEM code page.
        # The image name and pid are ASCII, so Latin-1 reads them safely.
        result = subprocess.run(
            [
                _system32_tool("tasklist.exe"),
                "/FI",
                "IMAGENAME eq Claude.exe",
                "/FO",
                "CSV",
                "/NH",
            ],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids = []
    for row in csv.reader((result.stdout or b"").decode("latin-1").splitlines()):
        if len(row) >= 2 and row[0].lower() == "claude.exe" and row[1].isdigit():
            pids.append(int(row[1]))
    return [pid for pid in pids if _is_desktop_image(_windows_image_path(pid))]


def claude_pids() -> list[int]:
    """Claude Desktop's process ids (empty when it is not running)."""
    if _is_windows():
        return _windows_claude_pids()
    try:
        result = subprocess.run(
            ["pgrep", "-x", "Claude"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return [int(line) for line in result.stdout.split() if line.isdigit()]


def _claude_is_running() -> bool:
    return bool(claude_pids())


def _windows_claude_installed() -> bool:
    local = _windows_data_root("LOCALAPPDATA", "Local")
    return any(
        path.is_dir()
        for path in (
            *_windows_package_dirs(),
            local / "AnthropicClaude",
            _first_party_root(),
            _third_party_root(),
        )
    )


def _claude_installed() -> bool:
    if _is_windows():
        return _windows_claude_installed()
    return _run_quiet(["open", "-Ra", "Claude"], timeout=5) == 0


def _ensure_claude_installed() -> None:
    if not _claude_installed():
        machine = "PC" if _is_windows() else "Mac"
        raise click.ClickException(
            f"Claude Desktop is not installed on this {machine}."
        )


def preflight() -> None:
    """Validate host requirements before any authenticated Router request."""
    _ensure_supported_host()
    _ensure_claude_installed()


def is_available() -> bool:
    """Report whether this host can run automatic Cowork setup at all.

    Default setup and the configure picker use this to include Cowork only
    where it can run. It answers quietly where preflight raises, because a
    missing Claude Desktop should not block setup of other clients.
    """
    return _host_supported() and _claude_installed()


_WM_QUERYENDSESSION = 0x0011
_WM_ENDSESSION = 0x0016
_ENDSESSION_CLOSEAPP = 0x00000001
_SMTO_ABORTIFHUNG = 0x0002


def _windows_request_quit(pids: list[int]) -> bool:
    """Ask Windows Claude Desktop to quit cleanly via WM_ENDSESSION.

    Plain taskkill sends WM_CLOSE, which Electron hides to the system tray.
    Desktop handles Electron's session-end event (WM_QUERYENDSESSION /
    WM_ENDSESSION with ENDSESSION_CLOSEAPP) by running its normal quit flow.
    """
    if not pids:
        return True
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    from ctypes import wintypes  # noqa: PLC0415

    user32 = windll.user32
    user32.GetWindowThreadProcessId.argtypes = [
        wintypes.HWND,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.SendMessageTimeoutW.argtypes = [
        wintypes.HWND,
        wintypes.UINT,
        wintypes.WPARAM,
        wintypes.LPARAM,
        wintypes.UINT,
        wintypes.UINT,
        ctypes.POINTER(ctypes.c_size_t),
    ]
    user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t

    target_pids = set(pids)
    hwnds: list[int] = []
    enum_proc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _collect(hwnd: int, _lparam: int) -> bool:
        pid = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in target_pids:
            hwnds.append(hwnd)
        return True

    try:
        user32.EnumWindows(enum_proc(_collect), 0)
    except OSError:
        return False

    for hwnd in hwnds:
        result = ctypes.c_size_t(0)
        ok = user32.SendMessageTimeoutW(
            hwnd,
            _WM_QUERYENDSESSION,
            0,
            _ENDSESSION_CLOSEAPP,
            _SMTO_ABORTIFHUNG,
            2000,
            ctypes.byref(result),
        )
        if ok and result.value:
            user32.SendMessageTimeoutW(
                hwnd,
                _WM_ENDSESSION,
                1,
                _ENDSESSION_CLOSEAPP,
                _SMTO_ABORTIFHUNG,
                2000,
                ctypes.byref(result),
            )
            return True
    return False


def _request_quit() -> bool:
    if not _is_windows():
        script = f'tell application id "{CLAUDE_BUNDLE_ID}" to quit'
        return _run_quiet(["osascript", "-e", script]) == 0
    pids = claude_pids()
    if _windows_request_quit(pids):
        return True
    # Fallback: close request without /F so a session in progress is never
    # force-killed. Closing may only hide Desktop in the tray, which the wait
    # below reports.
    requested = False
    for pid in pids:
        requested |= (
            _run_quiet([_system32_tool("taskkill.exe"), "/PID", str(pid)], timeout=5)
            == 0
        )
    return requested or not _claude_is_running()


def _quit_claude() -> None:
    if not _claude_is_running():
        return
    quit_it = (
        "Quit it from the system tray" if _is_windows() else "Quit it"
    ) + " and run the command again."
    if not _request_quit():
        raise click.ClickException(f"Claude Desktop could not be closed. {quit_it}")
    deadline = time.monotonic() + 15
    while _claude_is_running() and time.monotonic() < deadline:
        time.sleep(0.25)
    if _claude_is_running():
        raise click.ClickException(f"Claude Desktop did not finish closing. {quit_it}")


def _windows_claude_protocol_registered() -> bool:
    if winreg is None:
        return True
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, "claude") as key:
            winreg.QueryValueEx(key, "URL Protocol")
        return True
    except OSError:
        return False


def _open_claude(fresh_cowork: bool) -> bool:
    if not _is_windows():
        command = ["open", "-b", CLAUDE_BUNDLE_ID]
        if fresh_cowork:
            command.append(CLAUDE_COWORK_URL)
        return _run_quiet(command, timeout=10) == 0
    if not _windows_claude_protocol_registered():
        return False
    # Desktop's installer registers the claude: link, which opens it wherever
    # it is installed. Launch detached via explorer.exe so Electron does not
    # inherit and write warnings into the caller's terminal.
    url = CLAUDE_COWORK_URL if fresh_cowork else _CLAUDE_URL
    explorer = ntpath.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    try:
        subprocess.Popen(
            [explorer, url],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=flags,
        )
    except OSError:
        return False
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if _claude_is_running():
            return True
        time.sleep(0.25)
    return _claude_is_running()


def _launch_claude(
    *, fresh_cowork: bool = False, failure_message: str | None = None
) -> None:
    if not _open_claude(fresh_cowork):
        raise click.ClickException(
            failure_message
            or "Ramp Router was configured, but Claude Desktop could not be reopened. "
            "Open Claude manually to finish setup."
        )


def _read_state() -> dict | None:
    path = state_path()
    if not path.exists():
        return None
    state, _ = _read_object(path, "Claude Desktop restore state")
    if state.get("version") != STATE_VERSION:
        raise click.ClickException(
            f"Could not read the Claude Desktop restore state {path}: "
            "unsupported version."
        )
    profile_id = state.get("profile_id")
    try:
        uuid.UUID(profile_id)
    except (AttributeError, TypeError, ValueError):
        raise click.ClickException(
            f"Could not read the Claude Desktop restore state {path}."
        ) from None
    return state


def _new_state(api_key: str, router_base_url: str) -> dict:
    desktop_config, desktop_existed = _read_object(
        _desktop_config_path(), "Claude Desktop configuration"
    )
    meta, meta_existed = _read_object(
        _config_meta_path(), "Claude Desktop configuration library"
    )
    entries = meta.get("entries", [])
    if not isinstance(entries, list):
        raise click.ClickException(
            f"Could not read Claude Desktop configuration library "
            f"{_config_meta_path()}: 'entries' must be an array."
        )
    if desktop_config.get("deploymentMode") == "3p" and not _applied_profile_usable(
        meta
    ):
        # A stranded 3P mode isn't a setting to restore later; restoring it
        # would leave Desktop pointed at nothing again.
        desktop_config = {
            key: value
            for key, value in desktop_config.items()
            if key != "deploymentMode"
        }
    return {
        "version": STATE_VERSION,
        "profile_id": str(uuid.uuid4()),
        **_credential_receipt(api_key, router_base_url),
        "gateway_base_url": gateway_base_url(
            router_base_url,
            local_token=api_key.startswith(router_local_auth.TOKEN_PREFIX),
        ),
        "desktop_config": {
            "existed": desktop_existed,
            "deploymentMode": _snapshot_key(desktop_config, "deploymentMode"),
            "awaitingSignIn": _snapshot_key(desktop_config, "awaitingSignIn"),
        },
        "config_library": {
            "existed": meta_existed,
            "appliedId": _snapshot_key(meta, "appliedId"),
        },
    }


def _restore_document(path: Path, value: dict, existed: bool) -> None:
    """Best-effort rollback for a document touched by one configure run."""
    try:
        if existed:
            _write_private_json(path, value)
        else:
            path.unlink(missing_ok=True)
    except OSError:
        pass


def _configure_stopped(
    api_key: str,
    router_base_url: str,
    profile: dict,
    *,
    connector_binding: str | None = None,
) -> Path:
    """Write the Cowork profile after Claude Desktop has stopped."""
    previous_state = _read_state()
    if previous_state is None:
        state = _new_state(api_key, router_base_url)
    else:
        # Keep the original restore snapshot across key rotations.
        state = json.loads(json.dumps(previous_state))
        state.update(_credential_receipt(api_key, router_base_url))
        state["gateway_base_url"] = profile["inferenceGatewayBaseUrl"]
    # The first-party account this setup's Router sessions belong to; kept
    # across reconfigure, and rolled back with the receipt if configure fails.
    first_root = _first_party_root()
    current_account = _code_session_account(first_root)
    if not state.get("first_party_account"):
        state["first_party_account"] = current_account
    if (
        not state.get("first_party_org")
        and current_account is not None
        and state.get("first_party_account") == current_account
    ):
        state["first_party_org"] = _active_org_uuid(first_root)

    profile_id = state["profile_id"]
    profile_path = _profile_path(profile_id)
    previous_profile, profile_existed = _read_object(
        profile_path, "Claude Desktop Router profile"
    )
    desktop_config, desktop_existed = _read_object(
        _desktop_config_path(), "Claude Desktop configuration"
    )
    previous_desktop = json.loads(json.dumps(desktop_config))
    meta, meta_existed = _read_object(
        _config_meta_path(), "Claude Desktop configuration library"
    )
    previous_meta = json.loads(json.dumps(meta))
    entries = meta.get("entries", [])
    if not isinstance(entries, list):
        raise click.ClickException(
            f"Could not read Claude Desktop configuration library "
            f"{_config_meta_path()}: 'entries' must be an array."
        )

    desktop_config["deploymentMode"] = "3p"
    desktop_config.pop("awaitingSignIn", None)
    if connector_binding is not None:
        from ramp_cli.router_connectors import harnesses  # noqa: PLC0415

        servers = desktop_config.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise click.ClickException(
                "Could not read Claude Desktop configuration: 'mcpServers' must be an object."
            )
        servers[harnesses.SERVER] = harnesses.registration_entry(
            "desktop", connector_binding, servers.get(harnesses.SERVER)
        )
    meta["entries"] = [
        entry
        for entry in entries
        if not (isinstance(entry, dict) and entry.get("id") == profile_id)
    ]
    meta["entries"].append({"id": profile_id, "name": PROFILE_NAME})
    meta["appliedId"] = profile_id

    try:
        # The receipt is first so an interrupted run can still be undone. The
        # deployment mode is last so Claude never starts against a missing
        # profile or library entry.
        _write_private_json(state_path(), state)
        _write_private_json(
            profile_path,
            _merge_profile(previous_profile, profile) if profile_existed else profile,
        )
        _write_private_json(_config_meta_path(), meta)
        _write_private_json(_desktop_config_path(), desktop_config)
    except BaseException as exc:
        _restore_document(_desktop_config_path(), previous_desktop, desktop_existed)
        _restore_document(_config_meta_path(), previous_meta, meta_existed)
        _restore_document(profile_path, previous_profile, profile_existed)
        _restore_document(
            state_path(), previous_state or {}, previous_state is not None
        )
        if isinstance(exc, OSError):
            raise click.ClickException(
                f"Could not configure Claude Desktop: {exc}"
            ) from None
        raise

    return profile_path


def _account_settings_paths() -> list[Path]:
    """Every Cowork account-settings document Claude Desktop keeps locally."""
    sessions_root = _third_party_root() / _LOCAL_AGENT_SESSIONS_DIR
    if not sessions_root.is_dir():
        return []
    return sorted(sessions_root.glob(f"*/*/{_ACCOUNT_SETTINGS_FILE}"))


def _model_id_base(identifier: str) -> str:
    """The model id without its trailing 1M-context markers."""
    base = identifier
    while base.lower().endswith(_ONE_MILLION_SUFFIX):
        base = base[: -len(_ONE_MILLION_SUFFIX)]
    return base


def _model_hash_token(identifier: str) -> str | None:
    """The catalog hash Router embeds as a model id's final segment.

    Router has renamed its model ids more than once, but every generation of
    the scheme ends with a hex digest of the catalog entry — sometimes
    truncated to six characters, sometimes longer. That digest is the only
    part of the id that survives a rename, so it is what stale-selection
    migration joins on. Ids whose final segment is not hex (Anthropic's own
    model names) have no token and never join.
    """
    token = _model_id_base(identifier).rsplit("-", 1)[-1].lower()
    if len(token) < _MODEL_HASH_MIN_CHARS:
        return None
    if not set(token) <= _MODEL_HASH_ALPHABET:
        return None
    return token


def _is_router_model_id(identifier: str) -> bool:
    """Whether an id follows Router's generated naming scheme.

    Anthropic's own dated ids also end in an all-hex segment (for example
    ``claude-opus-4-20250514``), so the catalog-hash join must be reserved
    for ids Router generated — every generation of that scheme carries a
    ``-router-`` marker. Joining on a date segment could silently switch a
    selection to an unrelated model.
    """
    return _ROUTER_MODEL_ID_MARKER in _model_id_base(identifier)


def _resolve_current_model_id(
    identifier: str, current_ids: tuple[str, ...]
) -> str | None:
    """Map one persisted model id to the id Router serves for it today.

    Claude sizes a model's context window from the id string alone: an id it
    does not recognize falls into a 200k-token fallback unless the id carries
    the ``[1m]`` marker. A selection persisted before a Router rename keeps
    the old id forever, so a 1M model quietly compacts at a fifth of its
    window. Returns the current id when exactly one entry matches, and None
    when the id is already current or no single match exists — guessing
    between two candidates could silently switch the user's model.
    """
    if identifier in current_ids:
        return None
    base = _model_id_base(identifier)
    renamed = [
        candidate for candidate in current_ids if _model_id_base(candidate) == base
    ]
    if len(renamed) == 1:
        return renamed[0]
    if renamed:
        return None
    if not _is_router_model_id(identifier):
        return None
    token = _model_hash_token(identifier)
    if token is None:
        return None
    matches = []
    for candidate in current_ids:
        if not _is_router_model_id(candidate):
            continue
        candidate_token = _model_hash_token(candidate)
        if candidate_token is None:
            continue
        if candidate_token.startswith(token) or token.startswith(candidate_token):
            matches.append(candidate)
    if len(matches) == 1:
        return matches[0]
    return None


def desktop_model_id(model: str, desktop_ids: tuple[str, ...]) -> str | None:
    """Desktop's id for a model Claude Code lists under its own id, if Desktop lists it.

    Anthropic names are the same in both projections, but Router aliases other
    models differently per client: Claude Code's
    ``claude-router-<slug>-<hash6>`` is Desktop's ``claude-router-model-<hash16>``,
    both from one hash of the request name. That hash is what joins them, as
    it joins a renamed id. A variant with the same 1M marker is preferred, so
    the join never trades a 1M row for its standard-window sibling.
    """
    if model in desktop_ids:
        return model
    extended = model.lower().endswith(_ONE_MILLION_SUFFIX)
    same_window = tuple(
        candidate
        for candidate in desktop_ids
        if candidate.lower().endswith(_ONE_MILLION_SUFFIX) == extended
    )
    for candidates in (same_window, desktop_ids):
        resolved = _resolve_current_model_id(model, candidates)
        if resolved is not None:
            return resolved
    return None


def _migrate_selector_state(selector: dict, current_ids: tuple[str, ...]) -> list[dict]:
    """Rewrite one ``__model_selector_state`` object in place."""
    changes = []
    for surface, preferences in selector.items():
        if not isinstance(preferences, dict):
            continue
        selected = preferences.get("model")
        if isinstance(selected, str):
            replacement = _resolve_current_model_id(selected, current_ids)
            if replacement is not None:
                preferences["model"] = replacement
                changes.append(
                    {
                        "surface": surface,
                        "field": "model",
                        "from": selected,
                        "to": replacement,
                    }
                )
        thinking = preferences.get("thinking_by_model")
        if isinstance(thinking, dict):
            for stale in list(thinking):
                if not isinstance(stale, str):
                    continue
                replacement = _resolve_current_model_id(stale, current_ids)
                if replacement is None or replacement in thinking:
                    continue
                thinking[replacement] = thinking.pop(stale)
                changes.append(
                    {
                        "surface": surface,
                        "field": "thinking_by_model",
                        "from": stale,
                        "to": replacement,
                    }
                )
    return changes


def _migrate_model_selections_stopped(
    model_ids: tuple[str, ...],
    still_safe: Callable[[], bool] | None = None,
) -> tuple[tuple[dict, ...], bool]:
    """Rewrite persisted model selections to ids Router serves today.

    Best-effort by design: these documents belong to Claude Desktop, so one
    that cannot be read or written is left for the app rather than failing
    the caller's configure or refresh. Runs only while Claude Desktop is
    stopped, because the app rewrites these documents from memory and would
    clobber a concurrent migration. ``still_safe`` is consulted immediately
    before each write so a launch that lands mid-pass aborts the remaining
    rewrites; the unavoidable residue — a launch inside the milliseconds
    between that check and the atomic replace — at worst restores the stale
    id when the app flushes, and the next configure or refresh converges it.
    Returns the changes written and whether the pass was aborted.
    """
    if not model_ids:
        return (), False
    migrated: list[dict] = []
    for path in _account_settings_paths():
        try:
            settings, existed = _read_object(path, "Claude Desktop account settings")
        except click.ClickException:
            continue
        if not existed:
            continue
        selector = settings.get(_MODEL_SELECTOR_KEY)
        if not isinstance(selector, dict):
            continue
        changes = _migrate_selector_state(selector, model_ids)
        if not changes:
            continue
        if still_safe is not None and not still_safe():
            return tuple(migrated), True
        try:
            _write_private_json(path, settings)
        except OSError:
            continue
        migrated.extend({"path": str(path), **change} for change in changes)
    return tuple(migrated), False


def _code_session_activity(entry: dict) -> float:
    value = entry.get("lastActivityAt")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _desktop_config_id(data_root: Path, key: str) -> str | None:
    """Read a validated directory identifier from Desktop's ``config.json``."""
    try:
        config = json.loads((data_root / "config.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    value = config.get(key) if isinstance(config, dict) else None
    return _safe_skill_name(value)


def _code_session_account(data_root: Path) -> str | None:
    """Desktop's last signed-in account folder in a mode."""
    return _desktop_config_id(data_root, "lastKnownAccountUuid")


def _active_org_uuid(data_root: Path) -> str | None:
    """Desktop's last active organization identifier in a mode."""
    return _desktop_config_id(data_root, "lastActiveOrgUuid")


def _read_ant_did(data_root: Path) -> str | None:
    """Read Desktop's 3P storageAccountUuid from ``ant-did`` (base64 UUID)."""
    try:
        raw = (data_root / _ANT_DID_FILE).read_text(encoding="utf-8").strip()
        if not raw:
            return None
        decoded = base64.b64decode(raw, validate=True).decode("utf-8").strip()
        return str(uuid.UUID(decoded))
    except (OSError, UnicodeError, ValueError):
        return None


def _ensure_ant_did(data_root: Path) -> str | None:
    """Return the 3P ``ant-did`` UUID, creating ``ant-did`` if absent."""
    existing = _read_ant_did(data_root)
    if existing is not None:
        return existing
    path = data_root / _ANT_DID_FILE
    if path.exists():
        return None
    account = str(uuid.uuid4())
    encoded = base64.b64encode(account.encode("utf-8")).decode("ascii")
    try:
        _write_private_text(path, encoded)
    except OSError:
        return None
    return account


def _code_session_index(data_root: Path) -> dict[str, dict[str, tuple[Path, dict]]]:
    """Each account's Code session entries by transcript id, read once."""
    index: dict[str, dict[str, tuple[Path, dict]]] = {}
    for path in (data_root / _CODE_SESSIONS_DIR).glob("*/*/local_*.json"):
        try:
            entry = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(entry, dict):
            continue
        session = entry.get("cliSessionId") or entry.get("sessionId")
        if not isinstance(session, str) or not session:
            continue
        entries = index.setdefault(path.parent.parent.name, {})
        current = entries.get(session)
        if current is None or _code_session_activity(entry) > _code_session_activity(
            current[1]
        ):
            entries[session] = (path, entry)
    return index


def _mirror_code_sessions(
    source: dict[str, tuple[Path, dict]],
    target_root: Path,
    index: dict[str, dict[str, tuple[Path, dict]]],
    account: str,
    *,
    add_only: bool,
    default_org: str | None = None,
) -> int:
    """Copy entries the target lacks or has stale into its most active org.

    The modes' account/org folders never match: third-party mode signs in as
    a local account. ``add_only`` leaves existing entries alone while Desktop
    runs, since it may write its in-memory copies back on quit.
    """
    target = index.get(account, {})
    # Sessions another account in the target mode already owns stay there.
    foreign = {key for other, e in index.items() if other != account for key in e}
    sessions = target_root / _CODE_SESSIONS_DIR / glob.escape(account)
    scopes = [p for p in sessions.glob("*") if p.is_dir()]
    if not scopes:
        if default_org is None:
            # Desktop hasn't signed in to that mode yet; a later pass retries.
            return 0
        scope = sessions / default_org
    elif target:
        newest = max(target.values(), key=lambda item: _code_session_activity(item[1]))
        scope = newest[0].parent
    else:
        scope = max(scopes, key=lambda path: path.stat().st_mtime)
    copied = 0
    for key, (path, entry) in source.items():
        if key in foreign:
            continue
        existing = target.get(key)
        if existing is not None and (
            add_only
            or _code_session_activity(existing[1]) >= _code_session_activity(entry)
        ):
            continue
        destination = existing[0] if existing is not None else scope / path.name
        try:
            _write_private_json(destination, entry)
        except OSError:
            continue
        copied += 1
    return copied


def _session_owners_path() -> Path:
    return _first_party_root() / _SESSION_OWNERS_FILE


def _session_owners() -> dict[str, str] | None:
    """Each Router-mode session's first-party account ("" when unknown), kept
    across unconfigure; None before any was recorded or when unreadable."""
    try:
        data = json.loads(_session_owners_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    return {key: value for key, value in data.items() if isinstance(value, str)}


def _sync_code_sessions(state: dict | None) -> int:
    """Keep the Code sidebar continuous across Desktop deployment modes.

    Claude Desktop keeps a separate data root per deployment mode (``Claude``
    for first-party, ``Claude-3p`` for third-party inference), and each root
    lists only its own Code sessions. The transcripts themselves live in
    ``~/.claude/projects`` and are shared, so switching modes would otherwise
    hide every session started in the other mode. Mirroring the index entries
    both ways makes the switch invisible; the most recently active copy of an
    entry wins. While Desktop runs it only adds missing entries, which Desktop
    lists after its next launch. A Router session belongs to the account
    Router was set up from when the sync first sees it, and is only ever
    mirrored into that account. Best effort: never blocks setup.
    """
    try:
        first, third = _first_party_root(), _third_party_root()
        first_account = _code_session_account(first)
        third_account = _code_session_account(third) or _read_ant_did(third)
        if first_account is None:
            return 0
        setup = (state or {}).get("first_party_account")
        add_only = _claude_is_running()
        firsts, thirds = _code_session_index(first), _code_session_index(third)
        routers = thirds.get(third_account, {}) if third_account else {}
        recorded = _session_owners()
        owners = recorded or {}
        new = {key: setup for key in routers if key not in owners} if setup else {}
        if recorded is None and setup:
            # Record the baseline before Desktop's first Router-mode launch,
            # even when it hasn't created that mode's account/config yet.
            # Sessions from before ownership was recorded belong to the one
            # account that already has them. Otherwise the owner is unknown:
            # they stay put, even if only one account has sessions here.
            for key in {key for entries in thirds.values() for key in entries}:
                having = [account for account, e in firsts.items() if key in e]
                new[key] = having[0] if len(having) == 1 else ""
        if setup == first_account:
            # This account's own sessions, which this pass may copy over.
            mine = firsts.get(first_account, {})
            new.update({key: setup for key in mine if key not in owners})
        if new or (recorded is None and setup):
            owners.update(new)
            try:
                _write_private_json(_session_owners_path(), owners)
            except OSError:
                return 0
        if third_account is None:
            if (
                setup == first_account
                and firsts.get(first_account)
                and not thirds
                and not add_only
            ):
                third_account = _ensure_ant_did(third)
            if third_account is None:
                # Ownership is recorded; mirroring waits for Desktop to sign in.
                return 0
        copied = _mirror_code_sessions(
            {k: v for k, v in routers.items() if owners.get(k) == first_account},
            first,
            firsts,
            first_account,
            add_only=add_only,
        )
        if setup == first_account:
            copied += _mirror_code_sessions(
                firsts.get(first_account, {}),
                third,
                thirds,
                third_account,
                add_only=add_only,
                default_org=_DEFAULT_THIRD_PARTY_ORG,
            )
        return copied
    except OSError:
        return 0


def sync_code_sessions() -> int:
    """Mirror Code sessions across Desktop modes; safe while Desktop runs."""
    if not _host_supported():
        return 0
    with transaction_lock():
        return _sync_code_sessions(_read_state())


def _safe_skill_name(name: object) -> str | None:
    if not isinstance(name, str) or not name or name in (".", ".."):
        return None
    if name.startswith(".") or any(ch in name for ch in ("/", "\\", "\x00")):
        return None
    return name if Path(name).name == name else None


def _is_custom_skill(entry: object) -> bool:
    if not isinstance(entry, dict) or _safe_skill_name(entry.get("name")) is None:
        return False
    if entry.get("syncManaged") is False:
        return True
    creator = entry.get("creatorType")
    source = entry.get("source")
    skill_id = entry.get("skillId")
    if creator == "anthropic" or source in ("anthropic", "anthropic-example"):
        return False
    if isinstance(skill_id, str) and skill_id.startswith("bundled:"):
        return False
    return True


def _skill_updated_key(entry: dict) -> str:
    value = entry.get("updatedAt")
    return value if isinstance(value, str) else ""


def _id_dir_candidates(identifier: str) -> tuple[str, ...]:
    """Return full and Desktop 8-char short UUID directory names for ``identifier``."""
    if len(identifier) == 36:
        try:
            uuid.UUID(identifier)
        except ValueError:
            return (identifier,)
        short = identifier[:8].lower()
        if short != identifier:
            return (identifier, short)
    return (identifier,)


def _unquote_yaml_scalar(value: str) -> str:
    value = value.strip()
    if len(value) >= 2 and value[0] == "'" and value[-1] == "'":
        return value[1:-1].replace("''", "'")
    if len(value) >= 2 and value[0] == '"' and value[-1] == '"':
        try:
            parsed = json.loads(value)
        except ValueError:
            return value[1:-1]
        return parsed if isinstance(parsed, str) else value[1:-1]
    return value


def _parse_skill_frontmatter(skill_md: Path) -> dict[str, str]:
    """Parse top-level string fields from a ``SKILL.md`` YAML frontmatter block."""
    try:
        with skill_md.open("r", encoding="utf-8") as handle:
            raw = handle.read(65536)
    except (OSError, UnicodeError):
        return {}
    raw = raw.lstrip("\ufeff")
    lines = raw.splitlines()
    if not lines or lines[0].strip() != "---":
        return {}
    body_lines: list[str] = []
    closed = False
    for line in lines[1:]:
        if line.strip() in ("---", "..."):
            closed = True
            break
        body_lines.append(line)
    if not closed:
        return {}

    fields: dict[str, str] = {}
    idx = 0
    while idx < len(body_lines):
        line = body_lines[idx]
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or line[0] in (" ", "\t", "-"):
            idx += 1
            continue
        colon = line.find(":")
        if colon <= 0:
            idx += 1
            continue
        key = line[:colon].strip().lower()
        rest = line[colon + 1 :].strip()
        idx += 1
        if rest in ("|", "|-", "|+", ">", ">-", ">+"):
            literal = rest.startswith("|")
            block: list[str] = []
            while idx < len(body_lines):
                nxt = body_lines[idx]
                if nxt.strip() == "":
                    block.append("")
                    idx += 1
                elif nxt[0] in (" ", "\t"):
                    block.append(nxt)
                    idx += 1
                else:
                    break
            non_empty = [b for b in block if b.strip()]
            if non_empty:
                indent = min(len(b) - len(b.lstrip(" \t")) for b in non_empty)
                dedented = [b[indent:] if b.strip() else "" for b in block]
                while dedented and dedented[-1] == "":
                    dedented.pop()
                fields[key] = (
                    "\n".join(dedented)
                    if literal
                    else " ".join(part.strip() for part in dedented if part.strip())
                )
            else:
                fields[key] = ""
            continue
        parts = [_unquote_yaml_scalar(rest)] if rest else []
        while idx < len(body_lines):
            nxt = body_lines[idx]
            if nxt and nxt[0] in (" ", "\t"):
                part = nxt.strip()
                if part and not part.startswith("#"):
                    parts.append(part)
                idx += 1
            else:
                break
        fields[key] = " ".join(parts).strip()
    return fields


def _clean_display_name(value: object, skill_name: str) -> str | None:
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if (
        not cleaned
        or cleaned == skill_name
        or len(cleaned) > 255
        or any(ch in cleaned for ch in ("\n", "\r", "\t"))
    ):
        return None
    return cleaned


def _rpm_enabled_plugins(org_dir: Path) -> dict[str, bool]:
    """Read ``enabledPlugins`` booleans from sibling ``cowork_settings.json``."""
    settings_path = org_dir / _COWORK_SETTINGS_FILE
    if settings_path.is_symlink() or not settings_path.is_file():
        return {}
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        return {}
    enabled = data.get("enabledPlugins") if isinstance(data, dict) else None
    if not isinstance(enabled, dict):
        return {}
    return {
        key: value
        for key, value in enabled.items()
        if isinstance(key, str) and isinstance(value, bool)
    }


def _is_rpm_plugin_enabled(plugin: dict, enabled_plugins: dict[str, bool]) -> bool:
    if plugin.get("onDiskState") == "stub":
        return False
    if plugin.get("enabled") is False:
        return False
    withheld = plugin.get("withheldFromApplications")
    if isinstance(withheld, list) and "non-chat-sessions" in withheld:
        return False
    if plugin.get("installationPreference") == "required":
        return True
    name = plugin.get("name")
    marketplace = plugin.get("marketplaceName")
    plugin_id = plugin.get("id")
    keys: list[str] = []
    if isinstance(name, str) and name:
        mp = marketplace if isinstance(marketplace, str) else ""
        keys.append(f"{name}@{mp}")
        keys.append(f"{name}@")
    if isinstance(plugin_id, str) and plugin_id:
        keys.append(plugin_id)
    for key in keys:
        if key in enabled_plugins:
            return enabled_plugins[key]
    return True


def _rpm_plugin_description(plugin_dir: Path, plugin: dict) -> str:
    meta_dir = plugin_dir / ".claude-plugin"
    meta_path = meta_dir / "plugin.json"
    if (
        not meta_dir.is_symlink()
        and meta_dir.is_dir()
        and not meta_path.is_symlink()
        and meta_path.is_file()
    ):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            meta = None
        if isinstance(meta, dict) and isinstance(meta.get("description"), str):
            desc = meta["description"].strip()
            if desc:
                return desc
    fallback = plugin.get("description")
    return fallback.strip() if isinstance(fallback, str) else ""


def _record_discovered_skill(
    found: dict[str, tuple[Path, dict]],
    skill_dir: Path,
    entry: dict,
) -> None:
    key = entry["name"].lower()
    current = found.get(key)
    if current is None or _skill_updated_key(entry) > _skill_updated_key(current[1]):
        found[key] = (skill_dir, entry)


def _first_party_rpm_org_dirs(
    sessions_root: Path, account: str, org: str | None
) -> list[Path]:
    if org is None:
        return []
    dirs: list[Path] = []
    seen: set[Path] = set()
    for acct_name in _id_dir_candidates(account):
        acct_dir = sessions_root / acct_name
        if acct_dir.is_symlink() or not acct_dir.is_dir():
            continue
        for name in _id_dir_candidates(org):
            org_dir = acct_dir / name
            if org_dir.is_symlink() or not org_dir.is_dir() or org_dir in seen:
                continue
            seen.add(org_dir)
            dirs.append(org_dir)
    return dirs


def _first_party_rpm_skills(
    first_root: Path,
    account: str,
    org: str | None,
    builtin_keys: frozenset[str],
) -> dict[str, tuple[Path, dict]]:
    """Return skills from enabled 1P ``rpm/`` plugins for ``account`` (and ``org``)."""
    found: dict[str, tuple[Path, dict]] = {}
    sessions_root = first_root / _LOCAL_AGENT_SESSIONS_DIR
    for org_dir in _first_party_rpm_org_dirs(sessions_root, account, org):
        rpm_dir = org_dir / _RPM_DIR
        if rpm_dir.is_symlink() or not rpm_dir.is_dir():
            continue
        manifest_path = rpm_dir / _SKILLS_MANIFEST_FILE
        if manifest_path.is_symlink() or not manifest_path.is_file():
            continue
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(manifest, dict) or not isinstance(
            manifest.get("plugins"), list
        ):
            continue
        enabled_plugins = _rpm_enabled_plugins(org_dir)
        for plugin in manifest["plugins"]:
            if not isinstance(plugin, dict):
                continue
            plugin_id = _safe_skill_name(plugin.get("id"))
            if plugin_id is None or not _is_rpm_plugin_enabled(plugin, enabled_plugins):
                continue
            plugin_dir = rpm_dir / plugin_id
            skills_dir = plugin_dir / "skills"
            if (
                plugin_dir.is_symlink()
                or not plugin_dir.is_dir()
                or skills_dir.is_symlink()
                or not skills_dir.is_dir()
            ):
                continue
            converted_skill = plugin.get("convertedSkill") is True
            plugin_desc = (
                _rpm_plugin_description(plugin_dir, plugin) if converted_skill else ""
            )
            updated_at = plugin.get("updatedAt")
            if not isinstance(updated_at, str) or not updated_at:
                created_at = plugin.get("createdAt")
                updated_at = created_at if isinstance(created_at, str) else ""
            try:
                skill_dirs = sorted(skills_dir.iterdir(), key=lambda p: p.name.lower())
            except OSError:
                continue
            for skill_dir in skill_dirs:
                skill_name = _safe_skill_name(skill_dir.name)
                if skill_name is None or skill_name.lower() in builtin_keys:
                    continue
                skill_md = skill_dir / _SKILL_MD_FILE
                if (
                    skill_dir.is_symlink()
                    or not skill_dir.is_dir()
                    or skill_md.is_symlink()
                    or not skill_md.is_file()
                ):
                    continue
                frontmatter = _parse_skill_frontmatter(skill_md)
                description = frontmatter.get("description") or plugin_desc
                display_name = _clean_display_name(
                    frontmatter.get("displayname") or frontmatter.get("title"),
                    skill_name,
                )
                if display_name is None and converted_skill:
                    display_name = _clean_display_name(
                        plugin.get("displayName"), skill_name
                    )
                entry: dict[str, object] = {
                    "skillId": skill_name,
                    "name": skill_name,
                    "description": description,
                    "creatorType": "user",
                    "syncManaged": False,
                    "enabled": True,
                }
                if updated_at:
                    entry["updatedAt"] = updated_at
                if display_name is not None:
                    entry["displayName"] = display_name
                _record_discovered_skill(found, skill_dir, entry)
    return found


def _first_party_skills_plugin_manifests(
    skills_root: Path, account: str, org: str | None
) -> list[Path]:
    manifests: list[Path] = []
    seen: set[Path] = set()
    acct_candidates = _id_dir_candidates(account)
    if org is not None:
        org_names = _id_dir_candidates(org)
        for org_name in org_names:
            org_dir = skills_root / org_name
            if org_dir.is_symlink() or not org_dir.is_dir():
                continue
            for acct_name in acct_candidates:
                acct_dir = org_dir / acct_name
                manifest_path = acct_dir / _SKILLS_MANIFEST_FILE
                if (
                    acct_dir.is_symlink()
                    or not acct_dir.is_dir()
                    or manifest_path.is_symlink()
                    or not manifest_path.is_file()
                    or manifest_path in seen
                ):
                    continue
                seen.add(manifest_path)
                manifests.append(manifest_path)
        return manifests
    for acct_name in acct_candidates:
        for manifest_path in sorted(
            skills_root.glob(f"*/{glob.escape(acct_name)}/{_SKILLS_MANIFEST_FILE}"),
            key=lambda p: str(p).lower(),
        ):
            if (
                manifest_path.parent.is_symlink()
                or manifest_path.parent.parent.is_symlink()
                or manifest_path.is_symlink()
                or not manifest_path.is_file()
                or manifest_path in seen
            ):
                continue
            seen.add(manifest_path)
            manifests.append(manifest_path)
    return manifests


def _first_party_custom_skills(
    first_root: Path, account: str, org: str | None = None
) -> dict[str, tuple[Path, dict]]:
    """Return non-Anthropic local Desktop skills for ``account``, keyed case-insensitively."""
    found: dict[str, tuple[Path, dict]] = {}
    builtin_keys: set[str] = set(_BUNDLED_ANTHROPIC_SKILLS)
    skills_root = first_root / _LOCAL_AGENT_SESSIONS_DIR / _SKILLS_PLUGIN_DIR
    for manifest_path in _first_party_skills_plugin_manifests(
        skills_root, account, org
    ):
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            continue
        if not isinstance(manifest, dict) or not isinstance(
            manifest.get("skills"), list
        ):
            continue
        skills_dir = manifest_path.parent / "skills"
        if skills_dir.is_symlink():
            continue
        for entry in manifest["skills"]:
            if not _is_custom_skill(entry):
                if isinstance(entry, dict):
                    builtin_name = _safe_skill_name(entry.get("name"))
                    if builtin_name is not None:
                        builtin_keys.add(builtin_name.lower())
                continue
            name = entry["name"]
            skill_dir = skills_dir / name
            skill_md = skill_dir / _SKILL_MD_FILE
            if (
                skill_dir.is_symlink()
                or not skill_dir.is_dir()
                or skill_md.is_symlink()
                or not skill_md.is_file()
            ):
                continue
            _record_discovered_skill(found, skill_dir, entry)

    for skill_dir, entry in _first_party_rpm_skills(
        first_root, account, org, frozenset(builtin_keys)
    ).values():
        _record_discovered_skill(found, skill_dir, entry)
    return found


def _copy_skill_tree(source_dir: Path, target_dir: Path) -> bool:
    """Copy a skill directory atomically, skipping symlinks."""
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(
        tempfile.mkdtemp(prefix=f".{target_dir.name}.", dir=target_dir.parent)
    )
    try:
        for root_str, dirnames, filenames in os.walk(source_dir, followlinks=False):
            root_path = Path(root_str)
            rel = root_path.relative_to(source_dir)
            dest_dir = temporary / rel
            dest_dir.mkdir(parents=True, exist_ok=True)
            dirnames[:] = [d for d in dirnames if not (root_path / d).is_symlink()]
            for filename in filenames:
                src_file = root_path / filename
                if src_file.is_symlink() or not src_file.is_file():
                    continue
                dst_file = dest_dir / filename
                shutil.copyfile(src_file, dst_file)
                if _is_windows():
                    router_winsec.secure(dst_file)
                else:
                    mode = 0o700 if (src_file.stat().st_mode & 0o100) else 0o600
                    os.chmod(dst_file, mode)
        if not _is_windows():
            os.chmod(temporary, 0o700)
        os.replace(temporary, target_dir)
        return True
    except OSError:
        shutil.rmtree(temporary, ignore_errors=True)
        return False


def _mirrored_skill_entry(entry: dict, name: str) -> dict:
    """Build a 3P local-skill manifest entry that Desktop preserves across syncs."""
    description = entry.get("description")
    updated_at = entry.get("updatedAt")
    enabled = entry.get("enabled")
    mirrored = {
        "skillId": name,
        "name": name,
        "description": description if isinstance(description, str) else "",
        "creatorType": "user",
        "syncManaged": False,
        "updatedAt": (
            updated_at
            if isinstance(updated_at, str) and updated_at
            else time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime())
        ),
        "enabled": enabled if isinstance(enabled, bool) else True,
    }
    display_name = entry.get("displayName")
    if isinstance(display_name, str) and display_name and display_name != name:
        mirrored["displayName"] = display_name
    return mirrored


def _sync_custom_skills(state: dict | None) -> int:
    """Mirror custom 1P Desktop and ``rpm/`` plugin skills into 3P as local skills.

    Claude Desktop keeps built-in and local skills under each deployment mode's
    ``local-agent-mode-sessions/skills-plugin/<org>/<account>`` directory and
    reconciles remote/bundled skills on startup, preserving entries marked
    ``syncManaged: false``. Newer Desktop releases also store uploaded custom
    skills and installed plugins under 1P
    ``local-agent-mode-sessions/<account>/<org>/rpm/``. Mirroring the active 1P
    account/org's custom and enabled plugin skills on setup/refresh keeps them
    available in Router mode without overwriting any existing 3P skill or
    colliding with Anthropic built-ins. Only runs while Desktop is stopped so
    its periodic skills sync cannot race manifest writes. Best effort: never
    blocks setup.
    """
    try:
        if _claude_is_running():
            return 0
        first, third = _first_party_root(), _third_party_root()
        first_account = _code_session_account(first)
        setup = (state or {}).get("first_party_account")
        if first_account is None or setup != first_account:
            return 0
        active_org = _active_org_uuid(first)
        setup_org = (state or {}).get("first_party_org")
        if (
            isinstance(setup_org, str)
            and setup_org
            and active_org is not None
            and active_org != setup_org
        ):
            return 0
        if isinstance(setup_org, str) and setup_org:
            first_org = setup_org
        else:
            first_org = active_org
            if first_org is not None and isinstance(state, dict):
                updated_state = dict(state)
                updated_state["first_party_org"] = first_org
                _write_private_json(state_path(), updated_state)
                state["first_party_org"] = first_org
        custom = _first_party_custom_skills(first, first_account, first_org)
        if not custom:
            return 0
        third_account = _code_session_account(third) or _read_ant_did(third)
        skills_root = third / _LOCAL_AGENT_SESSIONS_DIR / _SKILLS_PLUGIN_DIR
        if third_account is None:
            has_third_skills = any(skills_root.glob(f"*/*/{_SKILLS_MANIFEST_FILE}"))
            if not has_third_skills and not _code_session_index(third):
                third_account = _ensure_ant_did(third)
            if third_account is None:
                return 0
        candidates = [
            p for p in skills_root.glob(f"*/{glob.escape(third_account)}") if p.is_dir()
        ]
        if candidates:
            with_manifest = [
                p for p in candidates if (p / _SKILLS_MANIFEST_FILE).is_file()
            ]
            pool = with_manifest or candidates
            target_root = max(pool, key=lambda p: p.stat().st_mtime)
        else:
            target_root = skills_root / _DEFAULT_THIRD_PARTY_ORG / third_account
        manifest_path = target_root / _SKILLS_MANIFEST_FILE
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, ValueError):
                return 0
            if not isinstance(manifest, dict) or not isinstance(
                manifest.get("skills"), list
            ):
                return 0
        else:
            manifest = {"lastUpdated": int(time.time() * 1000), "skills": []}

        existing_keys = {
            entry["name"].lower()
            for entry in manifest["skills"]
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        }
        target_skills_dir = target_root / "skills"
        if target_skills_dir.is_dir():
            for existing_path in target_skills_dir.iterdir():
                existing_keys.add(existing_path.name.lower())

        copied_dirs: list[Path] = []
        for key, (source_dir, entry) in custom.items():
            if key in existing_keys:
                continue
            name = entry["name"]
            destination = target_skills_dir / name
            if not _copy_skill_tree(source_dir, destination):
                continue
            manifest["skills"].append(_mirrored_skill_entry(entry, name))
            existing_keys.add(key)
            copied_dirs.append(destination)

        if copied_dirs:
            if _claude_is_running():
                for created_dir in copied_dirs:
                    shutil.rmtree(created_dir, ignore_errors=True)
                return 0
            manifest["lastUpdated"] = int(time.time() * 1000)
            try:
                _write_private_json(manifest_path, manifest)
            except OSError:
                for created_dir in copied_dirs:
                    shutil.rmtree(created_dir, ignore_errors=True)
                return 0
        return len(copied_dirs)
    except OSError:
        return 0


def sync_custom_skills() -> int:
    """Mirror custom 1P Desktop skills into 3P while Desktop is stopped."""
    if not _host_supported():
        return 0
    with transaction_lock():
        return _sync_custom_skills(_read_state())


def claude_is_running() -> bool:
    """Whether Claude Desktop is currently running on this host."""
    return _claude_is_running()


@dataclass(frozen=True)
class ModelSelectionMigration:
    """What one opportunistic stale-selection migration pass did."""

    migrated: tuple[dict, ...]
    skipped_while_running: bool
    # The default model a pending request put in place, if this pass did.
    applied_default_model: str | None = None


def migrate_model_selections(model_ids: tuple[str, ...]) -> ModelSelectionMigration:
    """Migrate stale persisted Cowork model selections when it is safe.

    The refresh path calls this in the background, where quitting the user's
    Claude Desktop would be hostile, so a running app skips the pass instead;
    configure covers the deterministic case because it already stops the app.
    A default model requested while Desktop was open is put in place first.
    """
    if not _host_supported():
        return ModelSelectionMigration(migrated=(), skipped_while_running=False)
    with transaction_lock():
        if _claude_is_running():
            return ModelSelectionMigration(migrated=(), skipped_while_running=True)
        applied = _apply_pending_default_model_stopped(model_ids)
        migrated, aborted = _migrate_model_selections_stopped(
            model_ids, still_safe=lambda: not _claude_is_running()
        )
        return ModelSelectionMigration(
            migrated=migrated,
            skipped_while_running=aborted,
            applied_default_model=applied,
        )


def _pending_model_path() -> Path:
    return state_path().parent / _PENDING_MODEL_FILE


def _clear_pending_default_model() -> None:
    try:
        _pending_model_path().unlink()
    except FileNotFoundError:
        pass


def _selector_models() -> dict[str, dict[str, object]]:
    """Each account-settings document's saved model per surface, as now on disk."""
    snapshot: dict[str, dict[str, object]] = {}
    for path in _account_settings_paths():
        try:
            settings, existed = _read_object(path, "Claude Desktop account settings")
        except click.ClickException:
            continue
        if not existed:
            continue
        selector = settings.get(_MODEL_SELECTOR_KEY)
        snapshot[str(path)] = _surface_models(
            selector if isinstance(selector, dict) else {}
        )
    return snapshot


def _surface_models(selector: dict) -> dict[str, object]:
    surfaces = {
        name for name, value in selector.items() if isinstance(value, dict)
    } | set(_MODEL_SURFACES)
    models: dict[str, object] = {}
    for surface in sorted(surfaces):
        preferences = selector.get(surface)
        models[surface] = (
            preferences.get("model") if isinstance(preferences, dict) else None
        )
    return models


def _write_default_model_stopped(
    model: str,
    expected: dict[str, dict[str, object]] | None = None,
    *,
    still_safe: Callable[[], bool] | None = None,
) -> tuple[int, bool]:
    """Select ``model`` on every Desktop surface; best-effort while Desktop is closed.

    With ``expected``, only the documents it lists are considered, and a
    surface is changed only while it still holds the model it had when the
    request was made: a pick made in Desktop after the request is newer, and
    the newer choice wins. Returns the number of surfaces updated and whether
    the pass aborted because Desktop launched mid-pass.
    """
    changed = 0
    for path in _account_settings_paths():
        key = str(path)
        if expected is not None and key not in expected:
            continue
        try:
            settings, existed = _read_object(path, "Claude Desktop account settings")
        except click.ClickException:
            continue
        if not existed:
            continue
        selector = settings.get(_MODEL_SELECTOR_KEY)
        if selector is None:
            selector = settings[_MODEL_SELECTOR_KEY] = {}
        if not isinstance(selector, dict):
            continue
        seen = expected.get(key) if expected is not None else None
        writes = 0
        for surface in _surface_models(selector):
            preferences = selector.setdefault(surface, {})
            if not isinstance(preferences, dict):
                continue
            if isinstance(seen, dict) and preferences.get("model") != seen.get(surface):
                continue
            if preferences.get("model") == model:
                continue
            preferences["model"] = model
            writes += 1
        if writes:
            if still_safe is not None and not still_safe():
                return changed, True
            try:
                _write_private_json(path, settings)
            except OSError:
                continue
            changed += writes
    return changed, False


def _apply_pending_default_model_stopped(model_ids: tuple[str, ...]) -> str | None:
    """Put a model requested while Desktop was open in place; caller holds the lock."""
    path = _pending_model_path()
    try:
        pending, existed = _read_object(path, "Claude Desktop pending model")
    except click.ClickException:
        _clear_pending_default_model()
        return None
    if not existed:
        return None
    model, expected = pending.get("model"), pending.get("expected")
    if not isinstance(model, str) or not isinstance(expected, dict):
        _clear_pending_default_model()
        return None
    if not model_ids:
        # No catalog to check the model against: keep the request for a pass that has one.
        return None
    if model not in model_ids:
        # Router stopped serving it: there is nothing left to apply.
        _clear_pending_default_model()
        return None
    changed, aborted = _write_default_model_stopped(
        model, expected, still_safe=lambda: not _claude_is_running()
    )
    if not aborted:
        _clear_pending_default_model()
    return model if changed else None


def cancel_pending_default_model() -> None:
    """Drop a waiting request; a newer Claude Code choice supersedes it."""
    if not _pending_model_path().exists():
        return  # Nothing to drop, and no reason to create Desktop's directory.
    with transaction_lock():
        _clear_pending_default_model()


def set_default_model(model: str) -> str:
    """Make ``model`` Claude Desktop's saved model on every surface.

    The caller checks ``model`` against Desktop's own Router catalog first.
    Desktop rewrites these documents from memory while it runs, so a running
    app is never written to: the request is kept and the next refresh made
    while Desktop is closed puts it in place. Returns "applied", "unchanged",
    "pending", or "no_selections" when Desktop has not saved any model choices
    yet, so its own default already applies.
    """
    with transaction_lock():
        _clear_pending_default_model()
        snapshot = _selector_models()
        if not snapshot:
            return "no_selections"
        if _claude_is_running():
            _write_private_json(
                _pending_model_path(), {"model": model, "expected": snapshot}
            )
            return "pending"
        changed, aborted = _write_default_model_stopped(
            model, still_safe=lambda: not _claude_is_running()
        )
        if aborted:
            _write_private_json(
                _pending_model_path(), {"model": model, "expected": snapshot}
            )
            return "pending"
        return "applied" if changed else "unchanged"


def _make_crc32c_table() -> tuple[int, ...]:
    poly = 0x82F63B78
    table: list[int] = []
    for index in range(256):
        crc = index
        for _ in range(8):
            crc = (crc >> 1) ^ poly if (crc & 1) else (crc >> 1)
        table.append(crc)
    return tuple(table)


_CRC32C_TABLE = _make_crc32c_table()


def _leveldb_crc32c(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc = _CRC32C_TABLE[(crc ^ byte) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF


def _leveldb_mask_crc(crc: int) -> int:
    return ((((crc >> 15) | (crc << 17)) & 0xFFFFFFFF) + 0xA282EAD8) & 0xFFFFFFFF


def _leveldb_varint(value: int) -> bytes:
    encoded = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            encoded.append(byte | 0x80)
        else:
            encoded.append(byte)
            return bytes(encoded)


def _leveldb_length_prefixed(data: bytes) -> bytes:
    return _leveldb_varint(len(data)) + data


def _leveldb_log_record(payload: bytes) -> bytes:
    # LevelDB WAL/MANIFEST full record: masked CRC32C, uint16 length, kFullType (1).
    if len(payload) + 7 > _LEVELDB_BLOCK_SIZE:
        raise ValueError("LevelDB seed record exceeds a single 32 KiB block.")
    record_type = 1
    crc = _leveldb_mask_crc(_leveldb_crc32c(bytes([record_type]) + payload))
    return struct.pack("<IHB", crc, len(payload), record_type) + payload


def _leveldb_write_batch(
    sequence: int, entries: tuple[tuple[bytes, bytes], ...]
) -> bytes:
    batch = bytearray(struct.pack("<QI", sequence, len(entries)))
    for key, value in entries:
        batch.append(1)  # kTypeValue
        batch.extend(_leveldb_length_prefixed(key))
        batch.extend(_leveldb_length_prefixed(value))
    return bytes(batch)


def _local_storage_leveldb_dir() -> Path:
    return _third_party_root() / "Local Storage" / "leveldb"


def _seed_setup_hint_dismissed(*, still_safe: Callable[[], bool] | None = None) -> bool:
    """Pre-seed Chromium Local Storage so the Gateway hint does not hide import.

    Claude Desktop's 3P home page shares a single top banner slot where the
    "You're using Gateway" hint takes priority over "Pick up where you left off"
    until ``localStorage.seenInferenceSetupHint`` is truthy on ``app://localhost``.
    Only initializes a brand-new, empty LevelDB directory so an existing user's
    Local Storage database is never modified.
    """
    if still_safe is not None and not still_safe():
        return False
    leveldb_dir = _local_storage_leveldb_dir()
    try:
        if leveldb_dir.exists():
            if not leveldb_dir.is_dir() or any(leveldb_dir.iterdir()):
                return False
        local_storage_dir = leveldb_dir.parent
        local_storage_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return False

    # Build a spec-exact minimal LevelDB store (MANIFEST-000002 + 000003.log +
    # CURRENT) matching Chromium's DOM Storage v1 layout.
    manifest = _leveldb_log_record(
        b"\x01" + _leveldb_length_prefixed(b"leveldb.BytewiseComparator")
    ) + _leveldb_log_record(
        b"\x02"
        + _leveldb_varint(3)  # kLogNumber = 3
        + b"\x09"
        + _leveldb_varint(0)  # kPrevLogNumber = 0
        + b"\x03"
        + _leveldb_varint(4)  # kNextFileNumber = 4
        + b"\x04"
        + _leveldb_varint(0)  # kLastSequence = 0
    )

    now_win_us = int((time.time() + _WINDOWS_EPOCH_OFFSET_SECONDS) * 1_000_000)
    size_bytes = len(_SETUP_HINT_DISMISSED_KEY) + len(_SETUP_HINT_DISMISSED_VALUE)
    meta_value = (
        b"\x08" + _leveldb_varint(now_win_us) + b"\x10" + _leveldb_varint(size_bytes)
    )
    meta_access_value = b"\x08" + _leveldb_varint(now_win_us)
    wal = _leveldb_log_record(
        _leveldb_write_batch(1, ((b"VERSION", b"1"),))
    ) + _leveldb_log_record(
        _leveldb_write_batch(
            2,
            (
                (
                    b"_"
                    + _LOCAL_STORAGE_ORIGIN
                    + b"\x00\x01"
                    + _SETUP_HINT_DISMISSED_KEY,
                    b"\x01" + _SETUP_HINT_DISMISSED_VALUE,
                ),
                (b"META:" + _LOCAL_STORAGE_ORIGIN, meta_value),
                (b"METAACCESS:" + _LOCAL_STORAGE_ORIGIN, meta_access_value),
            ),
        )
    )

    staging_dir: Path | None = None
    try:
        staging_dir = Path(tempfile.mkdtemp(prefix=".leveldb.", dir=local_storage_dir))
        _write_private_bytes(staging_dir / "MANIFEST-000002", manifest)
        _write_private_bytes(staging_dir / "000003.log", wal)
        _write_private_bytes(staging_dir / "CURRENT", b"MANIFEST-000002\n")
        if still_safe is not None and not still_safe():
            return False
        if leveldb_dir.exists():
            # Remove only if still empty; rmdir raises OSError if populated.
            leveldb_dir.rmdir()
        os.rename(staging_dir, leveldb_dir)
        staging_dir = None
        return True
    except OSError:
        return False
    finally:
        if staging_dir is not None:
            shutil.rmtree(staging_dir, ignore_errors=True)


def configure(
    api_key: str,
    router_base_url: str,
    model_ids: tuple[str, ...] = (),
    *,
    connector_binding: str | None = None,
) -> tuple[Path, tuple[dict, ...]]:
    """Configure and relaunch Claude Desktop with a Cowork-safe Router profile."""
    preflight()
    api_key = api_key.strip()
    if not api_key:
        raise click.ClickException("The Ramp Router API key cannot be empty.")
    gateway_base_url(router_base_url)

    with transaction_lock():
        # Select the helper under the lock so a concurrent disable sees it.
        if os.environ.get("RAMP_ROUTER_DESKTOP_REQUIRE_OWNED") == "1":
            state = _read_state()
            if state is not None:
                _owned_profile(state)
        router_base_url, api_key = _desktop_credentials(router_base_url, api_key)
        profile = _profile(api_key, router_base_url)
        _quit_claude()
        try:
            if os.environ.get("RAMP_ROUTER_DESKTOP_REQUIRE_OWNED") == "1":
                state = _read_state()
                if state is not None:
                    _owned_profile(state)
            profile_path = _configure_stopped(
                api_key, router_base_url, profile, connector_binding=connector_binding
            )
        except BaseException:
            try:
                _launch_claude()
            except click.ClickException:
                pass
            raise

        # While the app is stopped anyway, heal selections that still name
        # ids Router no longer serves: Claude sizes context windows from the
        # id string, and a stale id lands in its 200k unknown-model fallback.
        # Guarded like the refresh pass: a manual Desktop launch between the
        # quit above and this rewrite aborts the remaining writes.
        # A model requested for an earlier connection may not be in this one's catalog.
        _clear_pending_default_model()
        migrated, _aborted = _migrate_model_selections_stopped(
            model_ids, still_safe=lambda: not _claude_is_running()
        )
        current_state = _read_state()
        _sync_code_sessions(current_state)
        _sync_custom_skills(current_state)
        _seed_setup_hint_dismissed(still_safe=lambda: not _claude_is_running())
        _launch_claude(fresh_cowork=True)
        return profile_path, migrated


def _applied_profile_usable(meta: dict) -> bool:
    """Whether the library applies one of its listed profiles.

    Profiles the user lists are theirs to manage; this only catches a 3P mode
    left with nothing applied at all.
    """
    applied = meta.get("appliedId")
    entries = meta.get("entries")
    if not isinstance(applied, str) or not applied or not isinstance(entries, list):
        return False
    return any(
        isinstance(entry, dict) and entry.get("id") == applied for entry in entries
    )


def desktop_status() -> str:
    """How Claude Desktop stands with Router, read without side effects.

    "connected": the CLI-owned profile is applied and Desktop is in 3P mode.
    "inactive": the receipt exists but Desktop isn't using its profile.
    "stranded": no receipt, yet Desktop is in 3P mode with no usable profile,
    so it silently falls back to first-party sign-in.
    "disconnected": none of the above.
    """
    try:
        desktop, _ = _read_object(
            _desktop_config_path(), "Claude Desktop configuration"
        )
        meta, _ = _read_object(
            _config_meta_path(), "Claude Desktop configuration library"
        )
        state = _read_state() if state_path().exists() else None
    except click.ClickException:
        return "disconnected"
    third_party = desktop.get("deploymentMode") == "3p"
    if state is not None:
        ours = meta.get("appliedId") == state.get("profile_id")
        if third_party and ours and _applied_profile_usable(meta):
            return "connected"
        return "inactive"
    if third_party and not _applied_profile_usable(meta):
        return "stranded"
    return "disconnected"


def configured_api_key() -> str:
    state = _read_state()
    if state is None:
        raise click.ClickException("Ramp Router is not configured in Claude Desktop.")
    profile, _ = _read_object(
        _profile_path(state["profile_id"]), "Claude Desktop Router profile"
    )
    api_key = _profile_key(profile.get("inferenceGatewayApiKey"), state)
    if api_key is None:
        raise click.ClickException(
            "The Claude Desktop Router credential changed after setup. "
            "Run 'ramp router configure desktop' to reconnect it."
        )
    return api_key


def configured_gateway_base_url() -> str:
    """The Router origin the configured Cowork profile points at.

    Validated against the live profile the way ``configured_api_key``
    validates the credential: an endpoint edited after setup would let a
    refresh fetch one endpoint's catalog and rewrite selections Claude
    resolves against another.
    """
    state = _read_state()
    if state is None:
        raise click.ClickException("Ramp Router is not configured in Claude Desktop.")
    base_url = state.get("gateway_base_url")
    if not isinstance(base_url, str) or not base_url:
        raise click.ClickException(
            f"Could not read the Claude Desktop restore state {state_path()}."
        )
    profile, _ = _read_object(
        _profile_path(state["profile_id"]), "Claude Desktop Router profile"
    )
    if profile.get("inferenceGatewayBaseUrl") != base_url:
        raise click.ClickException(
            "The Claude Desktop Router endpoint changed after setup. "
            "Run 'ramp router configure desktop' to reconnect it."
        )
    return base_url


def library_gateway_base_urls() -> list[object]:
    """Every Desktop profile's endpoint, including copies and edited ones."""
    library = _config_library_path()
    try:
        # Unlike glob(), iterdir() reports a library it cannot list instead of
        # returning nothing, which would read as "no profile uses the helper".
        paths = sorted(path for path in library.iterdir() if path.suffix == ".json")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise click.ClickException(
            f"Could not list Claude Desktop profiles in {library}: {exc}"
        ) from None
    urls = []
    for path in paths:
        if path != _config_meta_path():
            profile, _ = _read_object(path, "Claude Desktop profile")
            urls.append(profile.get("inferenceGatewayBaseUrl"))
    return urls


def configured_router_connection() -> tuple[str, str]:
    """Read a coherent CLI-owned credential and endpoint pair.

    A concurrent reconfigure can change both files. Holding the same lock as
    configure prevents refresh from fetching one generation's endpoint with
    another generation's key.
    """
    with transaction_lock():
        endpoint = configured_gateway_base_url()
        return (
            router_repo.upstream_api_key(configured_api_key(), endpoint),
            router_repo.unwrap_url(endpoint),
        )


def migrate_gateway_base_url(previous: str, replacement: str) -> bool:
    """Move an owned profile while Desktop is closed, without opening the app.

    Refresh can be launched by an agent's session-start hook, so it must not
    quit an active Cowork session just to update the production host. The
    receipt and profile must agree and still belong to this CLI before either
    is rewritten; an edited profile is the user's to reconfigure explicitly.
    """
    with transaction_lock():
        state = _read_state()
        current = state.get("gateway_base_url") if state else None
        if not isinstance(current, str) or router_repo.unwrap_url(current) != previous:
            return False
        key = router_repo.upstream_api_key(configured_api_key(), current)
        endpoint, token = _desktop_credentials(replacement, key)
        return _migrate_gateway_base_url(current, endpoint, api_key=token)


def _migrate_gateway_base_url(
    previous: str, replacement: str, *, api_key: str | None = None
) -> bool:
    if _claude_is_running():
        return False
    state = _read_state()
    if state is None or state.get("gateway_base_url") != previous:
        return False
    profile = _owned_profile(state)
    if profile is None:
        raise click.ClickException(
            "The Claude Desktop Router profile is missing. "
            "Run 'ramp router configure desktop' to repair it."
        )
    profile_path = _profile_path(state["profile_id"])
    updated_profile = _cli_settings({**profile, "inferenceGatewayBaseUrl": replacement})
    updated_state = {**state, "gateway_base_url": replacement}
    if api_key is not None:
        # replacement is already normalized; _profile strips one /v1 itself.
        updated_profile = _merge_profile(
            profile, _profile(api_key, replacement + "/v1")
        )
        updated_state.update(_credential_receipt(api_key, replacement))
    try:
        _write_private_json(profile_path, updated_profile)
        _write_private_json(state_path(), updated_state)
    except OSError as exc:
        _restore_document(profile_path, profile, True)
        _restore_document(state_path(), state, True)
        raise click.ClickException(
            f"Could not migrate the Claude Desktop Router profile: {exc}"
        ) from None
    return True


def refresh_agent_routing(*, restart: bool = False) -> None:
    """Keep the owned Desktop profile on the opt-in agent's endpoint/key pair."""
    with transaction_lock():
        previous = configured_gateway_base_url()
        profile_key = configured_api_key()
        api_key = router_repo.upstream_api_key(profile_key, previous)
        direct = router_repo.unwrap_url(previous)
        endpoint, token = _desktop_credentials(direct, api_key)
        # Already normalized: validate it without stripping a real /v1 again.
        endpoint = gateway_base_url(
            endpoint + "/v1",
            local_token=token.startswith(router_local_auth.TOKEN_PREFIX),
        )
        # A sealed direct key reads back as its local token.
        if endpoint == previous and token in (profile_key, api_key):
            _restore_cli_settings()
            return
        # An edited profile is rejected below; find out before quitting the app.
        state = _read_state()
        if state is None or _owned_profile(state) is None:
            raise click.ClickException(
                "The Claude Desktop Router profile is missing. "
                "Run 'ramp router configure desktop' to repair it."
            )
        running = _claude_is_running()
        if running and restart:
            if os.environ.get("CLAUDE_CODE_ENTRYPOINT", "").startswith(
                "claude-desktop"
            ):
                raise click.ClickException(
                    "Run the agent command from a separate terminal to restart "
                    "Claude Desktop safely."
                )
            _quit_claude()
        try:
            if not _migrate_gateway_base_url(previous, endpoint, api_key=token):
                raise click.ClickException(
                    "Quit Claude Desktop, run 'ramp router refresh', then reopen it "
                    "to apply the Router agent setting."
                )
        finally:
            if running and restart:
                _launch_claude()


def _restore_cli_settings() -> None:
    """Put back the CLI's headers and model discovery if they drifted.

    Only while Desktop is closed, so its own writes cannot race this one.
    """
    if _claude_is_running():
        return
    state = _read_state()
    profile = _owned_profile(state) if state is not None else None
    if profile is None:
        return
    updated = _cli_settings(profile)
    if updated == profile:
        return
    try:
        _write_private_json(_profile_path(state["profile_id"]), updated)
    except OSError as exc:
        raise click.ClickException(
            f"Could not update the Claude Desktop Router profile: {exc}"
        ) from None


def _owned_profile(state: dict) -> dict | None:
    profile, profile_exists = _read_object(
        _profile_path(state["profile_id"]), "Claude Desktop Router profile"
    )
    if not profile_exists:
        return None
    _validate_owned_profile_fields(profile, state)
    if _profile_key(profile.get("inferenceGatewayApiKey"), state) is None:
        raise click.ClickException(_PROFILE_CHANGED)
    return profile


_PROFILE_CHANGED = (
    "The Claude Desktop Router profile changed after setup. "
    "Run 'ramp router configure desktop' to reconnect it."
)


def _validate_owned_profile_fields(profile: dict, state: dict) -> None:
    """Reject edits someone made on purpose; tolerate everything else.

    A different endpoint or provider is a deliberate choice that automatic
    updates must not undo. Extra fields (Desktop adds them in new versions),
    headers, and model discovery are not: rewrites keep the extra fields and
    restore the CLI's own settings.
    """
    if (
        profile.get("inferenceProvider") != "gateway"
        or profile.get("inferenceCredentialKind") != "static"
        or profile.get("inferenceGatewayAuthScheme") != "bearer"
        or profile.get("inferenceGatewayBaseUrl") != state.get("gateway_base_url")
    ):
        raise click.ClickException(_PROFILE_CHANGED)


def _unconfigure_stopped(state: dict) -> None:
    """Restore the previous profile after Claude Desktop has stopped."""
    # Explicit removal trusts the recorded profile ID, not its mutable contents.
    # Desktop encrypts credentials after setup; disconnect must not need a key.
    previous_profile, profile_existed = _read_object(
        _profile_path(state["profile_id"]), "Claude Desktop Router profile"
    )

    meta, meta_existed = _read_object(
        _config_meta_path(), "Claude Desktop configuration library"
    )
    previous_meta = json.loads(json.dumps(meta))
    entries = meta.get("entries", [])
    if not isinstance(entries, list):
        raise click.ClickException(
            f"Could not read Claude Desktop configuration library "
            f"{_config_meta_path()}: 'entries' must be an array."
        )
    profile_id = state["profile_id"]
    profile_is_active = meta.get("appliedId") == profile_id
    entries = [
        entry
        for entry in entries
        if not (isinstance(entry, dict) and entry.get("id") == profile_id)
    ]
    meta["entries"] = entries
    library_snapshot = state.get("config_library")
    if not isinstance(library_snapshot, dict):
        raise click.ClickException("Could not read the Claude Desktop restore state.")
    if profile_is_active:
        applied_snapshot = library_snapshot.get("appliedId")
        if not isinstance(applied_snapshot, dict) or not isinstance(
            applied_snapshot.get("present"), bool
        ):
            raise click.ClickException(
                "Could not read the Claude Desktop restore state."
            )
        prior = applied_snapshot.get("value")
        ids = [
            entry.get("id")
            for entry in entries
            if isinstance(entry, dict) and isinstance(entry.get("id"), str)
        ]
        if not applied_snapshot["present"]:
            meta.pop("appliedId", None)
        elif prior in ids or prior is None or prior == "":
            meta["appliedId"] = prior
        else:
            meta["appliedId"] = ids[0] if ids else ""

    desktop_config, desktop_existed = _read_object(
        _desktop_config_path(), "Claude Desktop configuration"
    )
    previous_desktop = json.loads(json.dumps(desktop_config))
    desktop_snapshot = state.get("desktop_config")
    if not isinstance(desktop_snapshot, dict):
        raise click.ClickException("Could not read the Claude Desktop restore state.")
    if profile_is_active:
        _restore_owned_key(
            desktop_config,
            "deploymentMode",
            desktop_snapshot.get("deploymentMode"),
            written_present=True,
            written_value="3p",
        )
        _restore_owned_key(
            desktop_config,
            "awaitingSignIn",
            desktop_snapshot.get("awaitingSignIn"),
            written_present=False,
        )
    # Never leave 3P mode with nothing to apply: Desktop then drops to
    # first-party sign-in while looking configured. This happens when the
    # profile wasn't the applied one, or when setup snapshotted a stale "3p".
    if desktop_config.get("deploymentMode") == "3p" and not (
        _applied_profile_usable(meta) and meta.get("appliedId") != profile_id
    ):
        desktop_config.pop("deploymentMode")

    try:
        if desktop_snapshot.get("existed") is False and not desktop_config:
            _desktop_config_path().unlink(missing_ok=True)
        else:
            _write_private_json(_desktop_config_path(), desktop_config)

        meta_is_cli_created_and_empty = (
            library_snapshot.get("existed") is False
            and not entries
            and set(meta) <= {"entries", "appliedId"}
            and meta.get("appliedId", "") == ""
        )
        if meta_is_cli_created_and_empty:
            _config_meta_path().unlink(missing_ok=True)
        else:
            _write_private_json(_config_meta_path(), meta)
        _profile_path(profile_id).unlink(missing_ok=True)
        state_path().unlink()
    except BaseException as exc:
        _restore_document(_desktop_config_path(), previous_desktop, desktop_existed)
        _restore_document(_config_meta_path(), previous_meta, meta_existed)
        _restore_document(
            _profile_path(profile_id), previous_profile or {}, profile_existed
        )
        _restore_document(state_path(), state, True)
        if isinstance(exc, OSError):
            raise click.ClickException(
                f"Could not restore Claude Desktop: {exc}"
            ) from None
        raise


def unconfigure() -> None:
    """Remove the CLI-owned Router profile and restore the previous mode."""
    preflight()
    with transaction_lock():
        if not state_path().exists():
            raise click.ClickException(
                "Ramp Router is not configured in Claude Desktop."
            )

        _read_state()
        _quit_claude()
        try:
            state = _read_state()
            if state is None:
                raise click.ClickException(
                    "Ramp Router is not configured in Claude Desktop."
                )
            _unconfigure_stopped(state)
            _clear_pending_default_model()
        except BaseException:
            try:
                _launch_claude()
            except click.ClickException:
                pass
            raise

        _sync_code_sessions(state)
        _launch_claude(
            failure_message=(
                "Ramp Router was removed and the previous Cowork settings were "
                "restored, but Claude Desktop could not be reopened. Open Claude "
                "manually."
            )
        )
