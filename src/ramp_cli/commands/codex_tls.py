"""Codex's loopback trust bundle. No keychain or system trust changes."""

from __future__ import annotations

import json
import os
import re
import socket
import ssl
import subprocess
import time
from collections.abc import Callable
from contextlib import ExitStack
from pathlib import Path

import certifi

from ramp_cli.commands import router_local_auth as private
from ramp_cli.commands import router_schedule
from ramp_cli.config.settings import config_dir

IDENTITY = "router-codex-tls.json"
DEFAULT_PORT = 47318
BUNDLE = "router-codex-ca.pem"
RENEW_BEFORE = 30 * 86400


def configured_port() -> int | None:
    try:
        port = json.loads(private.read_private(config_dir() / IDENTITY))["port"]
        if isinstance(port, int) and 1024 <= port <= 65535:
            return port
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def _check_available(port: int) -> None:
    # Only a preflight. The authenticated handshake below is authoritative
    # if the port changes hands before the service manager claims it.
    with socket.socket() as candidate:
        candidate.bind(("127.0.0.1", port))


def _issue() -> dict:
    binary = router_schedule.agent_executable()
    if binary is None:
        raise OSError("No local agent")
    result = subprocess.run(
        [str(binary), "--issue-codex-tls"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=5,
        check=True,
    )
    return json.loads(result.stdout)


def _block() -> bytes:
    path = (config_dir() / BUNDLE).absolute().as_posix()
    if any(char in path for char in "'\r\n"):
        raise ValueError("Cannot represent trust path in Codex environment")
    return f"\n# Ramp Router Codex HTTPS\nSSL_CERT_FILE='{path}'\n".encode()


def _environment(home: Path) -> bytes:
    path = home / ".env"
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise OSError("Not a regular Codex environment file")
    if not path.exists():
        return b""
    raw = path.read_bytes()
    return raw.replace(b"\r\n", b"\n") if os.name == "nt" else raw


def _verify(port: int, ca: str) -> None:
    # Trust only this issuer for the readiness check, not the machine roots.
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_verify_locations(cadata=ca)
    deadline = time.monotonic() + 2
    while True:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5) as conn:
                with ctx.wrap_socket(conn, server_hostname="127.0.0.1"):
                    return
        except OSError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.1)


def _restore(path: Path, previous: str | None) -> None:
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        private.write_private(path, previous)


def _remove_block(home: Path, keep_empty: bool) -> None:
    content = _environment(home)
    if _block() in content:
        remaining = content.replace(_block(), b"", 1)
        if remaining or keep_empty:
            private.write_private(home / ".env", remaining.decode())
        else:
            (home / ".env").unlink()


def provision(
    home: Path, reload_agent: Callable[[], object], rollback: ExitStack
) -> tuple[int, bool]:
    """Return the verified port and whether Codex needs to reload local trust."""
    directory = config_dir()
    private.make_directory(directory)
    private.check_directory(directory)
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    private.check_directory(home)
    env = _environment(home)
    block = _block()
    bundle = (directory / BUNDLE).absolute()
    inherited = os.environ.get("SSL_CERT_FILE")
    # Codex prefers inherited settings over .env, and CODEX_CA_CERTIFICATE
    # over SSL_CERT_FILE. Never shadow a user's or administrator's selection.
    if (
        os.environ.get("CODEX_CA_CERTIFICATE")
        or (inherited is not None and Path(inherited) != bundle)
        or re.search(
            rb"(?m)^\s*(?:export\s+)?(?:CODEX_CA_CERTIFICATE|SSL_CERT_FILE)\s*=",
            env.replace(block, b"", 1),
        )
    ):
        raise ValueError("Existing Codex trust setting")
    identity = directory / IDENTITY
    previous = None
    try:
        previous = private.read_private(identity)
    except FileNotFoundError:
        pass
    current = json.loads(previous) if previous else {}
    if not isinstance(current, dict) or current.get("home", str(home)) != str(home):
        raise ValueError("TLS identity belongs to another Codex home")
    keep_empty = current.get("existing_env", (home / ".env").exists())
    issued_identity = not current or current["expires"] < time.time() + RENEW_BEFORE
    if issued_identity:
        port = current["port"] if current else DEFAULT_PORT
        if not current:
            _check_available(port)
        issued = _issue()
        current = dict(issued, port=port, home=str(home), existing_env=keep_empty)
        private.write_private(identity, json.dumps(current))
        rollback.callback(reload_agent)
        rollback.callback(_restore, identity, previous)
        reload_agent()
    _verify(current["port"], current["ca"])
    # SSL_CERT_FILE can be inherited by shell tools. Include the standard
    # roots so those tools don't end up trusting only the loopback issuer.
    chain = Path(certifi.where()).read_text(encoding="ascii") + "\n" + current["ca"]
    if bundle.is_symlink():
        raise OSError("Refusing a symlinked Codex trust bundle")
    old = bundle.read_text(encoding="ascii") if bundle.exists() else None
    if old != chain:
        private.write_private(bundle, chain)
        rollback.callback(_restore, bundle, old)
    if block not in env:
        if env != _environment(home):
            raise OSError("Codex environment changed during setup")
        private.write_private(home / ".env", (env + block).decode())
        rollback.callback(_remove_block, home, keep_empty)
    return current["port"], issued_identity or block not in env


def remove(home: Path) -> None:
    identity = config_dir() / IDENTITY
    try:
        current = (
            json.loads(private.read_private(identity)) if identity.exists() else {}
        )
    except ValueError as exc:
        raise OSError("Invalid local Codex TLS identity") from exc
    if current and current.get("home") != str(home):
        return
    _remove_block(home, current.get("existing_env", False))
    identity.unlink(missing_ok=True)
    (config_dir() / BUNDLE).unlink(missing_ok=True)
