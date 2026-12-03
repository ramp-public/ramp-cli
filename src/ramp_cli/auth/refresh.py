"""Silent token refresh helper."""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager
from pathlib import Path

from ramp_cli.auth import store
from ramp_cli.auth.constants import INVALID_GRANT
from ramp_cli.auth.oauth import OAuthTokenError, refresh_tokens
from ramp_cli.config import settings
from ramp_cli.errors import RefreshFailedError

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None

try:
    import msvcrt
except ImportError:  # pragma: no cover - POSIX fallback
    msvcrt = None


def try_refresh(env: str, *, profile: str | None = None) -> str | None:
    """Attempt to silently refresh tokens. Returns new access token or None."""
    _, refresh_token = _get_tokens(env, profile)
    if not refresh_token:
        return None
    current_refresh_token = refresh_token
    try:
        lock = _refresh_lock(env, profile) if profile else _refresh_lock(env)
        with lock:
            access_token, current_refresh_token = _get_tokens(env, profile)
            if not current_refresh_token:
                return None

            # Another CLI process may have already rotated this token family.
            if current_refresh_token != refresh_token and access_token:
                return access_token

            token_resp = refresh_tokens(env, current_refresh_token)
            if not token_resp.refresh_token:
                if _clear_tokens(env, profile, current_refresh_token):
                    return None
                return _get_tokens(env, profile)[0] or None

            if profile:
                saved = store.save_tokens(
                    env,
                    token_resp.access_token,
                    token_resp.refresh_token,
                    access_token_expires_in=token_resp.expires_in,
                    refresh_token_expires_in=token_resp.refresh_token_expires_in,
                    agent_key_uuid=token_resp.agent_key_uuid,
                    profile=profile,
                    expected_refresh_token=current_refresh_token,
                )
                if not saved:
                    return _get_tokens(env, profile)[0] or None
            else:
                store.save_tokens(
                    env,
                    token_resp.access_token,
                    token_resp.refresh_token,
                    access_token_expires_in=token_resp.expires_in,
                    refresh_token_expires_in=token_resp.refresh_token_expires_in,
                    agent_key_uuid=token_resp.agent_key_uuid,
                )
            return token_resp.access_token
    except OAuthTokenError as exc:
        if exc.error == INVALID_GRANT:
            if _clear_tokens(env, profile, current_refresh_token):
                return None
            return _get_tokens(env, profile)[0] or None
        raise RefreshFailedError(f"Token refresh failed: {exc}") from exc
    except Exception as exc:
        raise RefreshFailedError(f"Token refresh failed: {exc}") from exc


@contextmanager
def _refresh_lock(
    env: str,
    profile: str | None = None,
    *,
    wait: float | None = None,
    shared: bool = False,
):
    """Hold the lock. With ``wait``, give up after that many seconds with TimeoutError.

    ``shared`` is for holders that only present the current refresh token: they
    overlap each other, and a rotation, which holds the lock alone, waits for
    them. Without fcntl the lock is always exclusive.

    flock gives a waiting exclusive holder no priority over new shared ones, so a
    rotation could wait for as long as reads kept overlapping. Every holder takes
    a gate first, only while it waits for the lock: a rotation keeps the gate
    until it has the lock, so reads that arrive after it line up behind it."""
    lock_path = _refresh_lock_path(env, profile)
    # flock and msvcrt locks belong to an open file, not a thread, so a second
    # take of the same lock by this thread would wait for itself (and, with the
    # gate, for a rotation that waits for it): fail instead of hanging.
    held = _held_locks()
    if lock_path in held:
        raise RuntimeError(f"{lock_path.name} is already held by this thread.")
    held.add(lock_path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        deadline = None if wait is None else time.monotonic() + wait
        with lock_path.open("a+b") as lock_file:
            if fcntl is not None:
                _flock_gated(lock_path, lock_file, shared, deadline)
            elif msvcrt is not None:
                _lock_with_msvcrt(lock_file, deadline)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
                elif msvcrt is not None:
                    _unlock_with_msvcrt(lock_file)
    finally:
        held.discard(lock_path)


_held = threading.local()


def _held_locks() -> set[Path]:
    if not hasattr(_held, "paths"):
        _held.paths = set()
    return _held.paths


# Every holder passes the gate on its way in, and the gate is taken only for that
# instant, so even a holder with no wait left gets this long to pass it.
_GATE_GRACE = 0.02


def _flock_gated(lock_path: Path, lock_file, shared: bool, deadline: float | None):
    mode = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
    try:
        gate = lock_path.with_name(lock_path.name + ".gate").open("a+b")
    except OSError:
        # A config dir that takes no new files: the gate only orders waiters,
        # so lock without it, as older CLIs do.
        _flock(lock_file, mode, deadline)
        return
    with gate:
        gate_deadline = None
        if deadline is not None:
            gate_deadline = max(deadline, time.monotonic() + _GATE_GRACE)
        _flock(gate, fcntl.LOCK_EX, gate_deadline)
        try:
            _flock(lock_file, mode, deadline)
        finally:
            fcntl.flock(gate.fileno(), fcntl.LOCK_UN)


def _flock(lock_file, mode: int, deadline: float | None) -> None:
    """flock ``lock_file``, giving up with TimeoutError at ``deadline``."""
    if deadline is None:
        fcntl.flock(lock_file.fileno(), mode)
        return
    while True:
        try:
            fcntl.flock(lock_file.fileno(), mode | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Timed out waiting for the refresh lock.")
            time.sleep(min(0.05, left))


def _refresh_lock_path(env: str, profile: str | None = None) -> Path:
    if profile is None:
        return settings.config_dir() / f".{env}.refresh.lock"
    return settings.config_dir() / f".{env}.{profile}.refresh.lock"


def _get_tokens(env: str, profile: str | None) -> tuple[str, str]:
    if profile:
        return store.get_tokens(env, profile=profile)
    return store.get_tokens(env)


def _clear_tokens(env: str, profile: str | None, expected_refresh_token: str) -> bool:
    if profile:
        return store.clear_tokens(
            env,
            profile=profile,
            expected_refresh_token=expected_refresh_token,
        )
    return store.clear_tokens(env)


def _lock_with_msvcrt(lock_file, deadline: float | None = None):
    """Lock exclusively, giving up with TimeoutError at ``deadline``.

    LK_LOCK gives up with OSError after about 10 attempts a second apart, so poll
    the non-blocking lock instead: without a deadline it waits, as flock does."""
    lock_file.seek(0, 2)
    if lock_file.tell() == 0:
        lock_file.write(b"\0")
        lock_file.flush()
    while True:
        lock_file.seek(0)
        try:
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            return
        except OSError:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("Timed out waiting for the refresh lock.") from None
            time.sleep(0.05)


def _unlock_with_msvcrt(lock_file):
    lock_file.seek(0)
    msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
