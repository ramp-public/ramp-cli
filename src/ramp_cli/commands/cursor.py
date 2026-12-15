"""Cursor's local provider settings for Ramp Router setup.

Cursor keeps its Models / API Keys screen in a SQLite state database. While
Cursor is quit, ``ramp router configure cursor`` writes the OpenAI base-URL
override, turns the OpenAI key on, stores the key encrypted the way Cursor
does (on macOS and Windows), and adds Router's model names. A receipt keeps
the settings from before the first write so ``unconfigure`` can restore them.
"""

import base64
import contextlib
import copy
import csv
import ctypes
import hashlib
import json
import ntpath
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Iterable
from ctypes import wintypes
from dataclasses import dataclass, field
from pathlib import Path

# Redirects Cursor's user-data directory. Tests set it so detection never
# reads a developer's real Cursor state, and the app bundle is then ignored.
USER_DIR_ENV = "RAMP_CURSOR_USER_DIR"
_APP_BUNDLE = Path("/Applications/Cursor.app")
# The name of Cursor's main process.
_PROCESS_NAME = "Cursor"
# How long setup waits for a Cursor that is still quitting, and how often it
# checks in the meantime.
QUIT_WAIT_SECONDS = 5.0
_QUIT_POLL_SECONDS = 0.5
# Other Cursor builds, each with its own user-data folder beside Cursor's.
_OTHER_BUILDS = ("Cursor Nightly",)
# Cursor's macOS bundle id. Quitting and reopening by id never touches
# Cursor Nightly, which is a separate app.
APP_BUNDLE_ID = "com.todesktop.230313mzl4w4u92"
# How long setup waits for Cursor to quit once asked. Cursor may first ask
# the user to confirm, for example while agents are running.
QUIT_CONFIRM_SECONDS = 30.0
# The quit request itself can wait on macOS asking whether this terminal may
# control Cursor, which it asks only once.
_QUIT_REQUEST_TIMEOUT = 60
# AppleScript errors for Automation access refused. Any other answer to the
# quit event says nothing reliable: Electron answers it before Cursor has
# closed, or shown its own confirm dialog. Whether Cursor exits decides.
_APPLE_EVENTS_DENIED = ("-1743", "-1744")
QUIT_DONE = "quit"
QUIT_DENIED = "denied"
QUIT_TIMEOUT = "timeout"
QUIT_FAILED = "failed"
# After a quit didn't happen and the user agreed to force it.
QUIT_FORCED = "force_quit"
QUIT_FORCE_FAILED = "force_quit_failed"
# How long a force quit waits after SIGTERM before SIGKILL, and after SIGKILL.
FORCE_TERM_SECONDS = 5.0
FORCE_KILL_SECONDS = 5.0
# The row of Cursor's state database holding its application settings as JSON,
# the OpenAI base-URL override among them.
_SETTINGS_KEY = (
    "src.vs.platform.reactivestorage.browser.reactiveStorageServiceImpl"
    ".persistentStorage.applicationUser"
)
# The encrypted OpenAI key and the secret-storage index that lists it.
_OPENAI_KEY_SECRET = "secret://cursorAuth/openAIKey"
_SECRET_INDEX_KEY = "secret://storage"
_RECEIPT_FILENAME = "cursor-router-state.json"
# Rows where Cursor caches its team's admin settings as JSON. Their
# "byokDisabled" flag means the team blocks personal API keys, and Cursor then
# ignores the OpenAI key and base-URL override.
_ADMIN_SETTINGS_KEYS = ("adminSettings.cached", "autorun.cachedAdminSettings")


class CursorSettingsError(RuntimeError):
    """Cursor's local settings could not be read or written."""


class CursorKeychainError(CursorSettingsError):
    """The keychain did not hand over Cursor's encryption key."""


def settings_shortcut() -> str:
    """The keys that open Cursor Settings on this platform."""
    return "Cmd+Shift+J" if sys.platform == "darwin" else "Ctrl+Shift+J"


def quit_instruction() -> str:
    """How to close Cursor completely here; closing its windows isn't enough."""
    if sys.platform == "darwin":
        return "Quit Cursor (Cmd+Q)"
    return "Close Cursor fully (File > Exit)"


def user_dir() -> Path:
    """Locate Cursor's user-data directory for this platform."""
    configured = os.environ.get(USER_DIR_ENV)
    if configured:
        return Path(configured).expanduser()
    if sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    elif sys.platform == "win32":
        base = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming")
    else:
        base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "Cursor" / "User"


def is_installed() -> bool:
    """Report whether Cursor appears to be present on this machine."""
    if user_dir().exists():
        return True
    if USER_DIR_ENV in os.environ:
        return False
    return _APP_BUNDLE.exists() or shutil.which("cursor") is not None


def override_base_url() -> str | None:
    """Return Cursor's OpenAI base-URL override, or None when unset or unreadable.

    The database is opened read-only: Cursor may be running and owns it.
    """
    return read_override_base_url()[1]


def _connect_to_read(path: Path) -> sqlite3.Connection:
    """Open Cursor's state database to read it.

    Read-only while Cursor may be running, since it owns the file. Once Cursor
    is known to be closed on macOS, read-write without creating the file: a
    Cursor that was force quit may have left a journal mid-write, and only a
    writable connection can roll it back (or replay a WAL) before reading.
    """
    mode = "rw" if sys.platform == "darwin" and running_pids() == [] else "ro"
    return sqlite3.connect(f"{path.as_uri()}?mode={mode}", uri=True, timeout=1)


def read_override_base_url(user: Path | None = None) -> tuple[bool, str | None]:
    """(whether Cursor's settings were read, the override or None when unset).

    Tells "Cursor has no override" from "Cursor's settings could not be read",
    for example while a running Cursor holds the database's write lock.
    ``user`` is Cursor's user-data directory, this process's by default.
    """
    path = state_db_path(user)
    if not path.is_file():
        return False, None
    try:
        connection = _connect_to_read(path)
        try:
            row = connection.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (_SETTINGS_KEY,)
            ).fetchone()
        finally:
            connection.close()
        settings = json.loads(row[0]) if row else {}
    except (sqlite3.Error, OSError, UnicodeError, ValueError, TypeError):
        return False, None
    value = settings.get("openAIBaseUrl") if isinstance(settings, dict) else None
    if not isinstance(value, str):
        return True, None
    return True, value.strip().rstrip("/") or None


def personal_keys_blocked(user: Path | None = None) -> bool:
    """Whether Cursor's team blocks personal API keys, as Cursor last cached it.

    Cursor refreshes the cache while it runs, so a change an admin just made
    shows up once Cursor has been open. False when the settings can't be read.
    """
    path = state_db_path(user)
    if not path.is_file():
        return False
    try:
        connection = _connect_to_read(path)
        try:
            rows = connection.execute(
                "SELECT value FROM ItemTable WHERE key IN (?, ?)", _ADMIN_SETTINGS_KEYS
            ).fetchall()
        finally:
            connection.close()
        settings = [json.loads(value) for (value,) in rows]
    except (sqlite3.Error, OSError, UnicodeError, ValueError, TypeError):
        return False
    return any(
        isinstance(item, dict) and item.get("byokDisabled") is True for item in settings
    )


def state_db_path(user: Path | None = None) -> Path:
    """Return the SQLite file holding Cursor's application settings."""
    return (user or user_dir()) / "globalStorage" / "state.vscdb"


# Cursor's model list in its settings: rows of availableDefaultModels2 (and
# any later availableDefaultModels* key). Cursor's own models carry a
# ``vendor``; the names the user added have ``vendor: null``. An own row's
# ``idAliases`` and ``legacySlugs`` are names Cursor claims too.
_BUILTIN_LIST_PREFIX = "availableDefaultModels"


def builtin_names(settings: dict) -> set[str]:
    """Names Cursor ships as its own models, from its cached model list.

    Cursor deletes a name the user added that matches one of these as it
    starts, then serves its own model under it, so setup never writes one.
    Empty when Cursor hasn't cached its list.
    """
    names: set[str] = set()
    for key, value in settings.items():
        if not key.startswith(_BUILTIN_LIST_PREFIX) or not isinstance(value, list):
            continue
        for row in value:
            if not isinstance(row, dict) or row.get("vendor") is None:
                continue
            if isinstance(row.get("name"), str):
                names.add(row["name"])
            for key_name in ("idAliases", "legacySlugs"):
                names.update(_names(row.get(key_name)))
    return names


def other_build_user_dirs() -> list[tuple[str, Path]]:
    """Other Cursor builds' user-data folders that hold settings, by build name.

    Cursor Nightly keeps its own folder beside Cursor's, so a missing Cursor
    database can mean the user runs that build instead. Empty when the user
    directory is redirected, as detection then ignores the real machine.
    """
    if os.environ.get(USER_DIR_ENV):
        return []
    base = user_dir().parent.parent
    found = []
    for name in _OTHER_BUILDS:
        user = base / name / "User"
        if state_db_path(user).is_file():
            found.append((name, user))
    return found


def running_pids() -> list[int] | None:
    """Process ids of this user's Cursor main process: [] when none run, and
    None when that can't be told, which callers treat as running.

    Only the main process matters: it rewrites the settings from memory on
    quit. Its helpers are named "Cursor Helper (…)" and are not matched.
    macOS pgrep leaves out its own ancestors unless given -a, and Cursor is
    one when this runs in Cursor's terminal. On Linux, -a means something else.
    """
    if sys.platform == "win32":
        return _running_pids_windows()
    command = ["pgrep", "-u", str(os.getuid()), "-x", _PROCESS_NAME]
    if sys.platform == "darwin":
        command.insert(1, "-a")
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode == 1:
        # pgrep's answer for "no process matched".
        return []
    if completed.returncode != 0:
        return None
    pids = []
    for line in (completed.stdout or "").split():
        try:
            pids.append(int(line))
        except ValueError:
            continue
    return pids


def is_running() -> bool:
    """Whether Cursor is, or may be, running; it rewrites its settings from
    memory on quit."""
    return running_pids() != []


def wait_until_quit(timeout: float = QUIT_WAIT_SECONDS) -> list[int] | None:
    """Give a Cursor that is quitting time to exit.

    After a quit the main process stays alive while it closes windows, stops
    extension hosts, and saves its state, which can take a few seconds.
    Returns [] once it has exited, else what ``running_pids`` last said.
    """
    deadline = time.monotonic() + timeout
    pids = running_pids()
    while pids != [] and time.monotonic() < deadline:
        time.sleep(_QUIT_POLL_SECONDS)
        pids = running_pids()
    return pids


def _parent_pid(pid: int) -> int:
    try:
        completed = subprocess.run(
            ["ps", "-o", "ppid=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
        return int(completed.stdout.strip() or 0)
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0


def runs_inside_cursor() -> bool:
    """Whether Cursor started this process, as in its terminal or an agent.

    Quitting Cursor would then end this process too.
    """
    cursor_pids = set(running_pids() or [])
    if not cursor_pids:
        return False
    pid, seen = os.getppid(), set()
    if sys.platform == "win32":
        parents = _windows_parent_pids()
        if parents is None:
            # The CLI may be in Cursor's terminal. Keep the app open.
            return True
    while pid > 1 and pid not in seen and len(seen) < 64:
        if pid in cursor_pids:
            return True
        seen.add(pid)
        pid = parents.get(pid, 0) if sys.platform == "win32" else _parent_pid(pid)
    return False


def request_quit(timeout: float = QUIT_CONFIRM_SECONDS) -> str:
    """Ask Cursor to close normally, and wait for it to exit.

    Cursor saves unsaved files for its next launch and may ask the user to
    confirm, for example while agents are running. A cancel in that dialog
    looks the same as a dialog left unanswered. Never force-quits. Returns
    one of the QUIT_* outcomes.
    """
    if sys.platform == "win32":
        return _taskkill_cursor(force=False, timeout=timeout)
    if sys.platform != "darwin":
        return QUIT_FAILED
    # Checked first so that a Cursor which exited meanwhile is not launched
    # only to be told to quit.
    script = (
        f'if application id "{APP_BUNDLE_ID}" is running then '
        f'tell application id "{APP_BUNDLE_ID}" to quit'
    )
    try:
        completed = subprocess.run(
            ["osascript", "-e", script],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_QUIT_REQUEST_TIMEOUT,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return QUIT_DONE if running_pids() == [] else QUIT_TIMEOUT
    except (OSError, subprocess.SubprocessError):
        return QUIT_FAILED
    error = completed.stderr or ""
    if completed.returncode != 0 and any(
        code in error for code in _APPLE_EVENTS_DENIED
    ):
        return QUIT_DONE if running_pids() == [] else QUIT_DENIED
    return QUIT_DONE if wait_until_quit(timeout) == [] else QUIT_TIMEOUT


def force_quit(
    term_wait: float = FORCE_TERM_SECONDS, kill_wait: float = FORCE_KILL_SECONDS
) -> str:
    """Stop this user's Cursor main process without asking.

    On Unix, only the pids ``running_pids`` names are signalled, and only while they
    still are Cursor, so Cursor Nightly, other apps and a reused pid are never
    touched. SIGTERM comes first: Electron handles it the way it handles
    app.quit(), so Cursor saves its state when nothing vetoes the quit. It can
    still be stopped by Cursor's own confirm dialog, so whatever is left after
    ``term_wait`` gets SIGKILL.

    Returns QUIT_FORCED once Cursor is gone, QUIT_DONE when it had already
    quit and nothing was signalled, and QUIT_FORCE_FAILED otherwise.
    """
    if sys.platform == "win32":
        return _taskkill_cursor(force=True, timeout=kill_wait)
    found = running_pids()
    if found is None:
        return QUIT_FORCE_FAILED
    targets = set(found)
    signalled = False

    def alive() -> set[int]:
        pids = running_pids()
        # When pgrep can't answer, assume every target is still there.
        return targets if pids is None else targets & set(pids)

    for sig, wait in ((signal.SIGTERM, term_wait), (signal.SIGKILL, kill_wait)):
        left = alive()
        if not left:
            break
        for pid in sorted(left):
            try:
                os.kill(pid, sig)
            except ProcessLookupError:
                continue
            except OSError:
                return QUIT_FORCE_FAILED
            signalled = True
        deadline = time.monotonic() + wait
        while alive() and time.monotonic() < deadline:
            time.sleep(_QUIT_POLL_SECONDS)
    # Settings are written only once no Cursor is left, including one that
    # started meanwhile.
    if running_pids() != []:
        return QUIT_FORCE_FAILED
    return QUIT_FORCED if signalled else QUIT_DONE


def reopen() -> bool:
    """Open Cursor again after setup quit it."""
    if sys.platform == "win32":
        paths = [_windows_cursor_image]
        if local := os.environ.get("LOCALAPPDATA"):
            paths.append(ntpath.join(local, "Programs", "cursor", "Cursor.exe"))
        for path in paths:
            if not path or not ntpath.isabs(path):
                continue
            try:
                subprocess.Popen(
                    [path],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=subprocess.DETACHED_PROCESS,
                )
                return True
            except OSError:
                continue
        return False
    if sys.platform != "darwin":
        return False
    try:
        completed = subprocess.run(
            ["open", "-b", APP_BUNDLE_ID],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0


_windows_cursor_image: str | None = None


def _windows_image_path(pid: int) -> str | None:
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.restype = wintypes.HANDLE
    handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return None
    try:
        path = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(path))
        if (
            kernel.QueryFullProcessImageNameW(
                wintypes.HANDLE(handle), 0, path, ctypes.byref(size)
            )
            and ntpath.basename(path.value).lower() == "cursor.exe"
        ):
            return path.value
        return None
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


class _ProcessEntry(ctypes.Structure):
    """PROCESSENTRY32W used by the Tool Help process snapshot."""

    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", wintypes.LONG),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * 260),
    ]


def _windows_parent_pids() -> dict[int, int] | None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if snapshot == wintypes.HANDLE(-1).value:
        return None
    handle = wintypes.HANDLE(snapshot)
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        parents = {}
        found = kernel.Process32FirstW(handle, ctypes.byref(entry))
        while found:
            parents[entry.th32ProcessID] = entry.th32ParentProcessID
            found = kernel.Process32NextW(handle, ctypes.byref(entry))
        return parents if ctypes.get_last_error() == 18 else None  # ERROR_NO_MORE_FILES
    finally:
        kernel.CloseHandle(handle)


def _system32_tool(name: str) -> str:
    root = os.environ.get("SystemRoot") or r"C:\Windows"
    return ntpath.join(root, "System32", name)


def _taskkill_cursor(*, force: bool, timeout: float) -> str:
    global _windows_cursor_image
    failure = QUIT_FORCE_FAILED if force else QUIT_FAILED
    pids = running_pids()
    if pids is None:
        return failure
    if not pids:
        return QUIT_DONE
    # Remember custom installations before taskkill can close the process.
    image = next((path for pid in pids if (path := _windows_image_path(pid))), None)
    if image or not force:
        _windows_cursor_image = image
    flags = ["/F", "/T"] if force else []
    requested = False
    for pid in pids:
        try:
            result = subprocess.run(
                [
                    _system32_tool("taskkill.exe"),
                    *flags,
                    "/PID",
                    str(pid),
                    "/FI",
                    "IMAGENAME eq Cursor.exe",
                ],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                check=False,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
            requested |= result.returncode == 0
        except subprocess.TimeoutExpired:
            # The close message may already be at Cursor's confirmation dialog.
            requested = True
        except OSError:
            continue
    if wait_until_quit(timeout) == []:
        return QUIT_FORCED if force and requested else QUIT_DONE
    return QUIT_TIMEOUT if requested and not force else failure


def _running_pids_windows() -> list[int] | None:
    """Process ids of this user's Cursor.exe, like ``running_pids``.

    Unknown is None and counts as running: a write while Cursor is open would
    be lost when it quits, so a failed check falls back to the paste-in steps.
    Every Cursor.exe is listed, its helpers included, as they share the name.
    """
    command = [
        _system32_tool("tasklist.exe"),
        "/FI",
        f"IMAGENAME eq {_PROCESS_NAME}.exe",
        "/FO",
        "CSV",
        "/NH",
    ]
    username = os.environ.get("USERNAME", "")
    if username:
        command += ["/FI", f"USERNAME eq {username}"]
    try:
        # Bytes, not text: tasklist writes in the console's OEM code page,
        # which may not decode as the ANSI one on localized Windows. The
        # image name and pid are ASCII, so Latin-1 reads them safely.
        completed = subprocess.run(
            command,
            capture_output=True,
            timeout=5,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    pids = []
    lines = (completed.stdout or b"").decode("latin-1").splitlines()
    for row in csv.reader(lines):
        if len(row) < 2 or row[0].lower() != f"{_PROCESS_NAME.lower()}.exe":
            continue
        try:
            pids.append(int(row[1]))
        except ValueError:
            # Cursor is listed, but not readably: count it as running.
            return None
    return pids


def configure(
    api_key: str,
    base_url: str,
    model_names: list[str],
    *,
    encrypt=None,
    prompt: bool = True,
    model_scope: dict | None = None,
) -> dict:
    """Point Cursor's OpenAI override at Router and list ``model_names``.
    Cursor must be quit.

    ``prompt=False`` never shows the macOS permission dialog: the write then
    succeeds only if the Keychain item was already allowed.

    ``model_names`` is the whole list setup wants in Cursor, from Router's
    Cursor view. Anything setup put in Cursor earlier that isn't in it goes
    (see ``_sync_lists``); what the user added or turned on stays.
    ``model_scope`` is saved in the receipt for the next run.

    The key is encrypted first, since the keychain dialog can stay open for
    minutes. Only then is Cursor checked, and the settings read and written
    back to back; a Cursor that started during the write is reported too.
    """
    encrypted = encrypt(api_key) if encrypt else encrypt_with_cursor(api_key, prompt)
    if is_running():
        raise CursorSettingsError("Quit Cursor before configuring it.")
    path = state_db_path()
    settings, secret, index = _read(path)
    receipt = _read_receipt()
    # A receipt from before Router computed Cursor's names: what this run
    # takes out is 0.2.108's, said once.
    migrated = receipt is not None and receipt.get("version") != RECEIPT_VERSION
    receipt = receipt or {
        "models_added": [],
        "enabled_added": [],
        "previous": {
            "openAIBaseUrl": settings.get("openAIBaseUrl"),
            "useOpenAIKey": settings.get("useOpenAIKey"),
            "openAIKeySecret": secret,
        },
    }
    if model_scope is not None:
        receipt["model_scope"] = model_scope
    receipt["version"] = RECEIPT_VERSION
    receipt["base_url"] = base_url.rstrip("/")
    change = _sync_lists(receipt, settings, model_names)
    settings["openAIBaseUrl"] = base_url.rstrip("/")
    settings["useOpenAIKey"] = True
    index[_OPENAI_KEY_SECRET] = 1
    # Save the originals before changing anything, so a failed write can
    # still be undone and a retry cannot record Router's values as previous.
    # Names this run removes stay in it until the write lands, so a failed
    # write never leaves them in Cursor with nothing to undo them.
    _write_receipt(change.everything)
    _write(path, settings, encrypted, index)
    if is_running():
        # Cursor may have loaded the settings from before the write, and
        # would then save those back over Router's on quit.
        raise CursorSettingsError("Cursor was opened while setup wrote its settings.")
    # What Cursor holds now, for the background pass to tell what Cursor
    # dropped after it starts. A full setup lists every name again.
    receipt["applied"] = change.listed
    receipt.pop("dropped", None)
    _prune_receipt(receipt, change.everything)
    return {**receipt, **change.report(), "migrated": migrated}


class CursorRunningError(CursorSettingsError):
    """Cursor is open, or opened during the write: its lists wait for it to quit."""


class CursorSetupChangedError(CursorSettingsError):
    """A configure changed Cursor's setup while a background pass ran."""


def router_base_url() -> str | None:
    """The Router URL Cursor sends to, while it is the one setup wrote.

    None when setup never wrote Cursor's settings, or the user has since
    pointed Cursor elsewhere or turned the key off: Cursor isn't using
    Router through setup any more, so its list is left alone.
    """
    receipt = _read_receipt()
    if receipt is None:
        return None
    try:
        settings = _read_settings(state_db_path())
    except CursorSettingsError:
        return None
    current = settings.get("openAIBaseUrl")
    if not isinstance(current, str) or settings.get("useOpenAIKey") is not True:
        return None
    recorded = receipt.get("base_url")
    if isinstance(recorded, str) and recorded.rstrip("/") != current.rstrip("/"):
        return None
    return current.rstrip("/")


def apply_model_list(
    base_url: str,
    model_names: list[str],
    *,
    model_scope: dict | None = None,
    expected_scope: object = None,
) -> dict:
    """Bring Cursor's model lists in line with ``model_names``, and nothing else.

    The background's writer: only ``aiSettings.userAddedModels`` and
    ``modelOverrideEnabled`` change. The URL, the key, its secret row and the
    Keychain are never read or written, so it never shows a dialog, and it
    never quits Cursor.

    The change is worked out from what Cursor's database holds, not from what
    setup last wrote. Names setup listed that Cursor has since dropped (it
    deletes names that clash with its own models as it starts) are reported
    in ``dropped_now`` and not added back until the next full setup.

    ``expected_scope`` is the saved model-list choice ``model_names`` was
    read for; a configure that saved another one meanwhile wins, and this
    raises CursorSetupChangedError with nothing written.

    Returns ``{"changed": False}`` when the lists already match. Raises
    CursorRunningError, with nothing written, while Cursor runs and there is
    something to write, or after the write when Cursor started meanwhile.
    """
    path = state_db_path()
    receipt = _read_receipt()
    if receipt is None:
        raise CursorSettingsError("Cursor isn't set up for Router.")
    settings = _read_settings(path)
    if not _uses_router(settings, base_url):
        raise CursorSettingsError("Cursor no longer uses this Router.")
    migrated = receipt.get("version") != RECEIPT_VERSION
    plan = copy.deepcopy(receipt)
    wanted, dropped_now = _without_dropped(plan, settings, model_names)
    change = _sync_lists(plan, copy.deepcopy(settings), wanted, enable_existing=False)
    scope_changed = (
        model_scope is not None and receipt.get("model_scope") != model_scope
    )
    if not (
        change.added
        or change.removed
        or change.reordered
        or dropped_now
        or migrated
        or scope_changed
    ):
        # Nothing to write, but a name Cursor dropped since is remembered
        # even when Router doesn't list it now, so it stays out if it returns.
        updated = {**receipt, "applied": change.listed}
        if plan.get("dropped"):
            updated["dropped"] = plan["dropped"]
        else:
            updated.pop("dropped", None)
        _prune_receipt(updated, receipt)
        return {"changed": False, **change.report(), "dropped_now": []}
    if is_running():
        raise CursorRunningError("Cursor is open.")
    with _settings_transaction(path) as (current, save):
        # Read again under the write lock: what Cursor's database holds now.
        if not _uses_router(current, base_url):
            raise CursorSettingsError("Cursor no longer uses this Router.")
        receipt = _read_receipt()
        if receipt is None or receipt.get("model_scope") != expected_scope:
            raise CursorSetupChangedError("Cursor was set up again meanwhile.")
        wanted, dropped_now = _without_dropped(receipt, current, model_names)
        if model_scope is not None:
            receipt["model_scope"] = model_scope
        receipt["version"] = RECEIPT_VERSION
        receipt["base_url"] = base_url.rstrip("/")
        change = _sync_lists(receipt, current, wanted, enable_existing=False)
        # As in configure: the receipt names every row before the write.
        _write_receipt(change.everything)
        save(current)
    if is_running():
        raise CursorRunningError("Cursor was opened while its model list was written.")
    receipt["applied"] = change.listed
    _prune_receipt(receipt, change.everything)
    return {
        "changed": True,
        **change.report(),
        "dropped_now": dropped_now,
        "migrated": migrated,
    }


def _without_dropped(
    receipt: dict, settings: dict, model_names: Iterable[str]
) -> tuple[list[str], list[str]]:
    """``model_names`` less what Cursor dropped after setup listed it; also
    returns the names first seen dropped now. Edits ``receipt["dropped"]``.

    A name counts as dropped when setup wrote it (``applied``) and Cursor's
    list no longer has it. Cursor or the user took it out; either way adding
    it back would only be undone again.
    """
    ai_settings = settings.get("aiSettings")
    added = (
        (ai_settings or {}).get("userAddedModels")
        if isinstance(ai_settings, dict)
        else None
    )
    present = set(added) if isinstance(added, list) else set()
    names = list(dict.fromkeys(model_names))
    applied = receipt.get("applied")
    previous = set(receipt.get("dropped") or [])
    gone = {
        name
        for name in (applied if isinstance(applied, list) else [])
        if name not in present
    }
    # Kept whether or not Router still lists them, so a name that leaves the
    # catalog and comes back stays out; only a full configure resets this.
    # One the user added back themselves is theirs again.
    dropped = sorted((previous | gone) - present)
    if dropped:
        receipt["dropped"] = dropped
    else:
        receipt.pop("dropped", None)
    return (
        [name for name in names if name not in dropped],
        [name for name in names if name in gone - previous],
    )


@contextlib.contextmanager
def _settings_transaction(path: Path):
    """Cursor's settings row under SQLite's write lock: yields the settings
    and a ``save`` that writes them back in the same transaction. Only that
    one row is read or written."""
    try:
        connection = sqlite3.connect(
            path.as_uri() + "?mode=rw", uri=True, timeout=5, isolation_level=None
        )
    except sqlite3.Error as exc:
        raise CursorSettingsError("Cursor's settings could not be read.") from exc
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT value FROM ItemTable WHERE key = ?", (_SETTINGS_KEY,)
        ).fetchone()
        try:
            settings = json.loads(row[0]) if row else None
        except (UnicodeError, ValueError):
            settings = None
        if not isinstance(settings, dict):
            raise CursorSettingsError("Cursor's settings could not be read.")

        def save(updated: dict) -> None:
            connection.execute(
                "UPDATE ItemTable SET value = ? WHERE key = ?",
                (_stringify(updated), _SETTINGS_KEY),
            )

        yield settings, save
        connection.execute("COMMIT")
    except BaseException as exc:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        if isinstance(exc, sqlite3.Error):
            raise CursorSettingsError(
                "Cursor's settings could not be written."
            ) from exc
        raise
    finally:
        connection.close()


# The receipt's shape since Router computes Cursor's names. Version 1, from
# 0.2.108, has the same fields bar these two and model_scope's efforts.
RECEIPT_VERSION = 2


@dataclass
class ListChange:
    """What one write does to Cursor's model lists."""

    # The receipt as it must stand until Cursor's database has the new lists:
    # every row setup ever put there, removals included.
    everything: dict
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    # Names Router listed that are Cursor's own models, so never written.
    builtin: list[str] = field(default_factory=list)
    # The names Cursor lists once written: the wanted ones, less built-ins.
    listed: list[str] = field(default_factory=list)
    # Whether setup-owned rows changed order even when the set of names matched.
    reordered: bool = False

    def report(self) -> dict:
        return {
            "added_now": self.added,
            "removed_now": self.removed,
            "builtin_collisions": self.builtin,
        }


def _sync_lists(
    receipt: dict,
    settings: dict,
    model_names: Iterable[str],
    *,
    enable_existing: bool = True,
) -> ListChange:
    """Make Cursor's lists hold ``model_names``; edits receipt and settings.

    Setup's rows are the ones the receipt says it added (``models_added``)
    or turned on (``enabled_added``). A wanted name is added and turned on;
    one of setup's rows that isn't wanted goes, and a row the user added
    that setup only turned on is turned off again. Nothing else changes, so
    the user's own models and toggles stay as they are. A name Cursor ships
    as its own is never written: Cursor would delete it and serve its own.

    Without ``enable_existing`` (the background's pass), only names added now
    are turned on: one already listed that the user turned off stays off.
    """
    ai_settings = settings.setdefault("aiSettings", {})
    if not isinstance(ai_settings, dict):
        ai_settings = settings["aiSettings"] = {}
    added = _list(ai_settings, "userAddedModels")
    enabled = _list(ai_settings, "modelOverrideEnabled")
    added_before = list(added)
    enabled_before = list(enabled)
    models_added = receipt.setdefault("models_added", [])
    enabled_added = receipt.setdefault("enabled_added", list(models_added))
    builtin = builtin_names(settings)
    wanted = list(dict.fromkeys(model_names))
    change = ListChange(everything={}, builtin=[n for n in wanted if n in builtin])
    wanted = [name for name in wanted if name not in builtin]
    change.listed = list(wanted)
    for name in wanted:
        if name not in added:
            added.append(name)
            change.added.append(name)
            if name not in models_added:
                models_added.append(name)
        if name not in enabled and (enable_existing or name in change.added):
            enabled.append(name)
            if name not in enabled_added:
                enabled_added.append(name)
    change.everything = copy.deepcopy(receipt)
    change.removed = _remove(receipt, added, enabled, set(wanted))
    _reorder_owned(added, set(models_added), wanted)
    _reorder_owned(enabled, set(enabled_added), wanted)
    change.reordered = added != added_before or enabled != enabled_before
    return change


def _reorder_owned(items: list[str], owned: set[str], wanted: list[str]) -> None:
    """Keep setup-owned rows in Router's ``wanted`` order without moving user rows."""
    owned_indices = [i for i, name in enumerate(items) if name in owned]
    if not owned_indices:
        return
    counts = Counter(items[i] for i in owned_indices)
    wanted_set = set(wanted)
    ordered_owned: list[str] = []
    for name in wanted:
        count = counts.pop(name, 0)
        if count:
            ordered_owned.extend([name] * count)
    extra_owned = [items[i] for i in owned_indices if items[i] not in wanted_set]
    for idx, name in zip(owned_indices, [*ordered_owned, *extra_owned], strict=True):
        items[idx] = name


def _list(ai_settings: dict, key: str) -> list:
    value = ai_settings.get(key)
    if not isinstance(value, list):
        value = ai_settings[key] = []
    return value


def _prune_receipt(receipt: dict, everything: dict) -> None:
    """Drop removed names from the receipt once Cursor's lists are written.

    Cleanup only: if it fails, the receipt still names every row setup
    added, which unconfigure and the next run handle the same way.
    """
    if receipt == everything:
        return
    try:
        _write_receipt(receipt)
    except CursorSettingsError:
        pass


def _remove(receipt: dict, added: list, enabled: list, keep: set[str]) -> list[str]:
    """Take setup's rows that aren't in ``keep`` out; edits all three in place."""
    models_added = receipt.setdefault("models_added", [])
    enabled_added = receipt.setdefault("enabled_added", list(models_added))
    removed: list[str] = []
    for name in [name for name in models_added if name not in keep]:
        # Setup added the row, so the row goes, and its toggle with it when
        # setup turned that on. A toggle the user had on already stays theirs.
        present = name in added or name in enabled
        while name in added:
            added.remove(name)
        if name in enabled_added:
            while name in enabled:
                enabled.remove(name)
            enabled_added.remove(name)
        models_added.remove(name)
        if present:
            removed.append(name)
    for name in [name for name in enabled_added if name not in keep]:
        # The user added the row and setup only turned it on: turn it off.
        present = name in enabled
        while name in enabled:
            enabled.remove(name)
        enabled_added.remove(name)
        if present:
            removed.append(name)
    return removed


def _names(value: object) -> list[str]:
    return [n for n in value if isinstance(n, str)] if isinstance(value, list) else []


def saved_model_scope() -> dict | None:
    """The model-list choice the last configure saved, if any."""
    receipt = _read_receipt()
    scope = receipt.get("model_scope") if receipt else None
    return scope if isinstance(scope, dict) else None


def unconfigure() -> bool:
    """Restore the settings from before the first configure.

    Returns False when this CLI never wrote Cursor's settings.
    """
    receipt = _read_receipt()
    if receipt is None:
        return False
    if is_running():
        raise CursorSettingsError(
            f"Cursor is open. {quit_instruction()}, keep it closed, and run this again."
        )
    path = state_db_path()
    settings, _, index = _read(path)
    previous = receipt["previous"]
    for key in ("openAIBaseUrl", "useOpenAIKey"):
        if previous.get(key) is None:
            settings.pop(key, None)
        else:
            settings[key] = previous[key]
    added = set(receipt.get("models_added") or [])
    removals = {
        "userAddedModels": added,
        "modelOverrideEnabled": set(receipt.get("enabled_added", added)),
    }
    ai_settings = settings.get("aiSettings") or {}
    for list_key, names in removals.items():
        if isinstance(ai_settings.get(list_key), list):
            ai_settings[list_key] = [m for m in ai_settings[list_key] if m not in names]
    secret = previous.get("openAIKeySecret")
    if secret is None:
        index.pop(_OPENAI_KEY_SECRET, None)
    _write(path, settings, secret, index)
    _receipt_path().unlink(missing_ok=True)
    return True


# Cursor's encryption key once the keychain handed it over, so that setup can
# ask for it before quitting Cursor and not again when it writes.
_encryption_key: bytes | None = None


def unlock(prompt: bool = True) -> None:
    """Get Cursor's encryption key from the keychain now, for this process.

    Raises CursorKeychainError when the keychain doesn't hand it over.
    """
    _cursor_encryption_key(prompt)


def _cursor_encryption_key(prompt: bool) -> bytes:
    global _encryption_key
    if sys.platform != "darwin":
        raise CursorSettingsError("Writing Cursor's settings needs macOS.")
    if _encryption_key is None:
        password = _keychain_password(prompt)
        _encryption_key = hashlib.pbkdf2_hmac("sha1", password, b"saltysalt", 1003, 16)
    return _encryption_key


def encrypt_with_cursor(api_key: str, prompt: bool = True) -> str:
    """Encrypt a key the way Cursor's Electron safeStorage does.

    Stored as ``JSON.stringify`` of a Node Buffer holding Chromium's "v10"
    format. On macOS: the "Cursor Safe Storage" Keychain password, PBKDF2-SHA1
    (salt "saltysalt", 1003 rounds, 16 bytes), and AES-128-CBC with a 16-space
    IV. On Windows: the AES-256 key in Cursor's "Local State", protected with
    DPAPI, and AES-256-GCM as nonce + ciphertext + tag.
    """
    if sys.platform == "darwin":
        key = _cursor_encryption_key(prompt)
        payload = _aes_128_cbc_encrypt(key, b" " * 16, api_key.encode())
    elif sys.platform == "win32":
        nonce = os.urandom(12)
        payload = nonce + _aes_256_gcm_encrypt(
            _windows_safe_storage_key(), nonce, api_key.encode()
        )
    else:
        raise CursorSettingsError("Writing Cursor's settings needs macOS or Windows.")
    data = list(b"v10" + payload)
    return json.dumps({"type": "Buffer", "data": data}, separators=(",", ":"))


def _windows_safe_storage_key() -> bytes:
    """Cursor's safeStorage key from its "Local State", unwrapped with DPAPI.

    Chromium keeps it base64-encoded with a "DPAPI" prefix under
    ``os_crypt.encrypted_key``. Cursor creates it the first time it stores a
    secret, so a Cursor that has never run has none yet.
    """
    local_state = user_dir().parent / "Local State"
    try:
        state = json.loads(local_state.read_text(encoding="utf-8"))
        wrapped = base64.b64decode(state["os_crypt"]["encrypted_key"])
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise CursorSettingsError(
            "Cursor's encryption key was not found. Open Cursor once, then retry."
        ) from exc
    if not wrapped.startswith(b"DPAPI"):
        raise CursorSettingsError("Cursor's encryption key is in an unknown format.")
    key = _dpapi_unprotect(wrapped[len(b"DPAPI") :])
    if len(key) != 32:
        raise CursorSettingsError("Cursor's encryption key is in an unknown format.")
    return key


class _DataBlob(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.c_uint32),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _dpapi_unprotect(data: bytes) -> bytes:
    """Decrypt a DPAPI blob for the current Windows user, in-process."""
    crypt32 = ctypes.WinDLL("crypt32")  # type: ignore[attr-defined]
    kernel32 = ctypes.WinDLL("kernel32")  # type: ignore[attr-defined]
    buffer = ctypes.create_string_buffer(data, len(data))
    source = _DataBlob(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    result = _DataBlob()
    ok = crypt32.CryptUnprotectData(
        ctypes.byref(source), None, None, None, None, 0, ctypes.byref(result)
    )
    if not ok:
        raise CursorSettingsError("Cursor's encryption key could not be unlocked.")
    try:
        return ctypes.string_at(result.pbData, result.cbData)
    finally:
        kernel32.LocalFree(result.pbData)


class _AuthenticatedCipherModeInfo(ctypes.Structure):
    # BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO
    _fields_ = [
        ("cbSize", ctypes.c_ulong),
        ("dwInfoVersion", ctypes.c_ulong),
        ("pbNonce", ctypes.c_void_p),
        ("cbNonce", ctypes.c_ulong),
        ("pbAuthData", ctypes.c_void_p),
        ("cbAuthData", ctypes.c_ulong),
        ("pbTag", ctypes.c_void_p),
        ("cbTag", ctypes.c_ulong),
        ("pbMacContext", ctypes.c_void_p),
        ("cbMacContext", ctypes.c_ulong),
        ("cbAAD", ctypes.c_ulong),
        ("cbData", ctypes.c_ulonglong),
        ("dwFlags", ctypes.c_ulong),
    ]


def _aes_256_gcm_encrypt(key: bytes, nonce: bytes, plaintext: bytes) -> bytes:
    """AES-256-GCM through Windows CNG (bcrypt.dll), returning ciphertext + tag.

    In-process for the same reason as on macOS: the key never reaches a
    subprocess or the process list.
    """
    bcrypt = ctypes.WinDLL("bcrypt")  # type: ignore[attr-defined]
    algorithm = ctypes.c_void_p()
    handle = ctypes.c_void_p()

    def check(status: int) -> None:
        if status != 0:
            raise CursorSettingsError("Cursor's key could not be encrypted.")

    check(bcrypt.BCryptOpenAlgorithmProvider(ctypes.byref(algorithm), "AES", None, 0))
    try:
        mode = ctypes.create_unicode_buffer("ChainingModeGCM")
        check(
            bcrypt.BCryptSetProperty(
                algorithm, "ChainingMode", mode, ctypes.sizeof(mode), 0
            )
        )
        key_buffer = ctypes.create_string_buffer(key, len(key))
        check(
            bcrypt.BCryptGenerateSymmetricKey(
                algorithm, ctypes.byref(handle), None, 0, key_buffer, len(key), 0
            )
        )
        try:
            nonce_buffer = ctypes.create_string_buffer(nonce, len(nonce))
            tag = ctypes.create_string_buffer(16)
            info = _AuthenticatedCipherModeInfo()
            info.cbSize = ctypes.sizeof(info)
            info.dwInfoVersion = 1  # BCRYPT_AUTHENTICATED_CIPHER_MODE_INFO_VERSION
            info.pbNonce = ctypes.cast(nonce_buffer, ctypes.c_void_p)
            info.cbNonce = len(nonce)
            info.pbTag = ctypes.cast(tag, ctypes.c_void_p)
            info.cbTag = len(tag)
            source = ctypes.create_string_buffer(plaintext, len(plaintext))
            out = ctypes.create_string_buffer(len(plaintext))
            written = ctypes.c_ulong()
            check(
                bcrypt.BCryptEncrypt(
                    handle,
                    source,
                    len(plaintext),
                    ctypes.byref(info),
                    None,
                    0,
                    out,
                    len(out),
                    ctypes.byref(written),
                    0,
                )
            )
            return out.raw[: written.value] + tag.raw
        finally:
            bcrypt.BCryptDestroyKey(handle)
    finally:
        bcrypt.BCryptCloseAlgorithmProvider(algorithm, 0)


def _aes_128_cbc_encrypt(key: bytes, iv: bytes, plaintext: bytes) -> bytes:
    """Encrypt with PKCS7 padding through macOS CommonCrypto, in-process.

    Keeping the key out of a subprocess keeps it out of the process list.
    """
    common_crypto = ctypes.cdll.LoadLibrary("/usr/lib/system/libcommonCrypto.dylib")
    out = ctypes.create_string_buffer(len(plaintext) + 16)
    moved = ctypes.c_size_t()
    status = common_crypto.CCCrypt(
        ctypes.c_uint32(0),  # kCCEncrypt
        ctypes.c_uint32(0),  # kCCAlgorithmAES
        ctypes.c_uint32(1),  # kCCOptionPKCS7Padding
        key,
        ctypes.c_size_t(len(key)),
        iv,
        plaintext,
        ctypes.c_size_t(len(plaintext)),
        out,
        ctypes.c_size_t(len(out)),
        ctypes.byref(moved),
    )
    if status != 0 or not moved.value:
        raise CursorSettingsError("Cursor's key could not be encrypted.")
    return out.raw[: moved.value]


def _keychain_password(prompt: bool) -> bytes:
    """Read the "Cursor Safe Storage" password through the Security framework.

    Reading it in this process makes the macOS dialog name Ramp rather than
    the ``security`` tool. Without ``prompt``, user interaction is disabled so
    an unattended run fails fast instead of opening a dialog nobody answers.
    """
    security = ctypes.cdll.LoadLibrary(
        "/System/Library/Frameworks/Security.framework/Security"
    )
    service = b"Cursor Safe Storage"
    length = ctypes.c_uint32()
    data = ctypes.c_void_p()
    result: dict = {}

    def find() -> None:
        result["status"] = security.SecKeychainFindGenericPassword(
            None,
            ctypes.c_uint32(len(service)),
            service,
            ctypes.c_uint32(0),
            None,
            ctypes.byref(length),
            ctypes.byref(data),
            None,
        )

    if not prompt:
        security.SecKeychainSetUserInteractionAllowed(ctypes.c_bool(False))
    try:
        # The call blocks until the dialog is answered; a dialog left open
        # behind other windows falls back after two minutes.
        reader = threading.Thread(target=find, daemon=True)
        reader.start()
        reader.join(timeout=120)
    finally:
        if not prompt:
            security.SecKeychainSetUserInteractionAllowed(ctypes.c_bool(True))
    if result.get("status") != 0 or not data.value:
        raise CursorKeychainError(
            "Cursor's encryption key was not available from the keychain."
        )
    try:
        return ctypes.string_at(data.value, length.value)
    finally:
        security.SecKeychainItemFreeContent(None, data)


def _read_settings(path: Path) -> dict:
    """Cursor's settings row alone, read the way ``_connect_to_read`` opens
    the file: read-only while Cursor may be running."""
    try:
        connection = _connect_to_read(path)
        try:
            row = connection.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (_SETTINGS_KEY,)
            ).fetchone()
        finally:
            connection.close()
        settings = json.loads(row[0]) if row else {}
    except (sqlite3.Error, OSError, UnicodeError, ValueError) as exc:
        raise CursorSettingsError("Cursor's settings could not be read.") from exc
    if not isinstance(settings, dict):
        raise CursorSettingsError("Cursor's settings could not be read.")
    return settings


def _uses_router(settings: dict, base_url: str) -> bool:
    return (
        settings.get("openAIBaseUrl") == base_url.rstrip("/")
        and settings.get("useOpenAIKey") is True
    )


def _read(path: Path) -> tuple[dict, str | None, dict]:
    """Return Cursor's settings, the encrypted OpenAI key, and the secret index.

    Opened read-write, without creating the file: after a force quit SQLite may
    find a journal Cursor left mid-write, and only a writable connection can
    roll it back (or replay a WAL) before reading. A read-only one fails.
    """
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=5)
        try:
            rows = dict(
                connection.execute(
                    "SELECT key, value FROM ItemTable WHERE key IN (?, ?, ?)",
                    (_SETTINGS_KEY, _OPENAI_KEY_SECRET, _SECRET_INDEX_KEY),
                )
            )
        finally:
            connection.close()
        settings = json.loads(rows.get(_SETTINGS_KEY) or "{}")
        index = json.loads(rows.get(_SECRET_INDEX_KEY) or "{}")
    except (sqlite3.Error, OSError, UnicodeError, ValueError) as exc:
        raise CursorSettingsError("Cursor's settings could not be read.") from exc
    if not isinstance(settings, dict) or not isinstance(index, dict):
        raise CursorSettingsError("Cursor's settings could not be read.")
    return settings, rows.get(_OPENAI_KEY_SECRET), index


def _write(path: Path, settings: dict, secret: str | None, index: dict) -> None:
    upsert = (
        "INSERT INTO ItemTable (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value"
    )
    try:
        with sqlite3.connect(path, timeout=5) as connection:
            connection.execute(upsert, (_SETTINGS_KEY, _stringify(settings)))
            connection.execute(upsert, (_SECRET_INDEX_KEY, _stringify(index)))
            if secret is None:
                connection.execute(
                    "DELETE FROM ItemTable WHERE key = ?", (_OPENAI_KEY_SECRET,)
                )
            else:
                connection.execute(upsert, (_OPENAI_KEY_SECRET, secret))
    except sqlite3.Error as exc:
        raise CursorSettingsError("Cursor's settings could not be written.") from exc


def _receipt_path() -> Path:
    return user_dir() / _RECEIPT_FILENAME


def _read_receipt() -> dict | None:
    try:
        receipt = json.loads(_receipt_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(receipt, dict) or not isinstance(receipt.get("previous"), dict):
        return None
    return receipt


def _stringify(value: object) -> str:
    """JSON as Cursor writes it (JSON.stringify), so a restore is byte-exact."""
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def legacy_model_names() -> list[str]:
    """The names a receipt from before Router named Cursor's models says
    setup added or turned on; empty once a run has migrated it."""
    receipt = _read_receipt()
    if receipt is None or receipt.get("version") == RECEIPT_VERSION:
        return []
    names = [
        *(receipt.get("models_added") or []),
        *(receipt.get("enabled_added") or []),
    ]
    return list(dict.fromkeys(name for name in names if isinstance(name, str)))


def has_receipt() -> bool:
    """Whether configure wrote Cursor's settings and they can be restored."""
    return _read_receipt() is not None


def _write_receipt(receipt: dict) -> None:
    path = _receipt_path()
    temporary = path.with_suffix(".tmp")
    try:
        temporary.write_text(json.dumps(receipt), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        raise CursorSettingsError(
            "Cursor's restore record could not be saved."
        ) from exc
