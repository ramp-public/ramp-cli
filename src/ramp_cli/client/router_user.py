"""Router web-user authentication, deliberately separate from inference keys.

Refresh credentials reference a dedicated Router CLI session. The server's ordinary
guard can require browser recovery; no client-side TTL can override that verdict.
Credentials use the Core CLI baseline: private plaintext files and atomic writes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from http.cookiejar import CookieJar, DefaultCookiePolicy
from pathlib import Path
from threading import Event, Lock, Thread
from urllib.parse import urlencode, urlsplit

import click
import httpx
from prompt_toolkit import PromptSession
from prompt_toolkit.output import DummyOutput

from ramp_cli.auth import oauth
from ramp_cli.auth.refresh import _refresh_lock
from ramp_cli.commands import router_winsec
from ramp_cli.config import settings
from ramp_cli.errors import EXIT_AUTH_REQUIRED, ApiError, RampCLIError

DEFAULT_ORIGIN = "https://app.router.com"
# Seconds reads reuse a passed session check. Writes always check first, so a
# revoked session stops every change at once and reads within this window.
SESSION_CHECK_REUSE_SECONDS = 60.0

# Internal Routers sit behind Cloudflare Access, which redirects every request
# without an Access token, API calls included, to its own sign-in page.
_ACCESS_DOMAIN = "cloudflareaccess.com"
# Access tokens `cloudflared` issued this process, with when to stop using them.
_edge_tokens: dict[str, tuple[str, float]] = {}
# Origins seen behind Access this process, even before `cloudflared` knew them.
_edge_origins: set[str] = set()
# Access tokens an origin turned away. cloudflared keeps handing back a token
# until it expires, so having one is no proof Access still accepts it.
_edge_rejected: dict[str, set[str]] = {}


def _edge_redirect(response: httpx.Response) -> bool:
    if not response.is_redirect:
        return False
    host = urlsplit(response.headers.get("location", "")).hostname or ""
    return host == _ACCESS_DOMAIN or host.endswith("." + _ACCESS_DOMAIN)


def _single_token(token: str) -> bool:
    return bool(token) and token.isascii() and not any(c.isspace() for c in token)


def _token_expiry(token: str) -> float:
    try:
        part = token.split(".")[1]
        expiry = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))[
            "exp"
        ]
        return float(expiry)
    except (IndexError, KeyError, TypeError, ValueError):
        return time.time() + 300


def _edge_token(origin: str, *, cached_only: bool = False) -> str | None:
    """A current Access token for ``origin`` from `cloudflared`, if it has one."""
    cached = _edge_tokens.get(origin)
    if cached is not None and time.time() < cached[1]:
        return cached[0]
    binary = shutil.which("cloudflared")
    host = urlsplit(origin).hostname or ""
    if cached_only:
        # `cloudflared access token` can initiate login when its cache expires.
        # A bridge may reuse a cached credential, but must never run that helper.
        for path in (Path.home() / ".cloudflared").glob(f"{host}-*-token"):
            try:
                if path.stat().st_size > 16384:
                    continue
                token = path.read_text().strip()
            except (OSError, UnicodeError):
                continue
            if (
                _single_token(token)
                and token.count(".") == 2
                and _token_expiry(token) > time.time() + 60
                and token not in _edge_rejected.get(origin, ())
            ):
                _edge_tokens[origin] = (token, _token_expiry(token) - 60)
                return token
        return None
    # Only ask about apps cloudflared already signed in to, or that redirected,
    # so a public Router never pays for a subprocess.
    known = origin in _edge_origins or any(
        (Path.home() / ".cloudflared").glob(f"{host}-*-token")
    )
    if binary is None or not known:
        return None
    try:
        result = subprocess.run(
            [binary, "access", "token", f"--app={origin}"],
            capture_output=True,
            text=True,
            timeout=15,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    token = result.stdout.strip()
    if result.returncode != 0 or not _single_token(token) or token.count(".") != 2:
        return None
    if token in _edge_rejected.get(origin, ()):
        return None
    _edge_tokens[origin] = (token, _token_expiry(token) - 60)
    return token


def _cached_expiry(path: Path) -> float:
    try:
        token = path.read_text().strip() if path.stat().st_size <= 16384 else ""
    except (OSError, UnicodeError):
        return 0
    return _token_expiry(token) if token.count(".") == 2 else 0


def edge_renewal_due(origin: str) -> float | None:
    host = urlsplit(origin).hostname or ""
    cache = Path.home() / ".cloudflared"
    if not shutil.which("cloudflared") or not host:
        return None
    if not any(cache.glob(f"{host}-*-token*")):
        return None
    if not any(
        _cached_expiry(p) > time.time() + 600
        for p in cache.glob("*.cloudflareaccess.com-org-token")
    ):
        return None
    tokens = cache.glob(f"{host}-*-token")
    return max((_cached_expiry(p) for p in tokens), default=0) - 7200


def renew_edge_access(origin: str) -> bool:
    due = edge_renewal_due(origin)
    binary = shutil.which("cloudflared")
    if due is None or due > time.time() or binary is None:
        return False
    host = urlsplit(origin).hostname or ""
    tokens = list((Path.home() / ".cloudflared").glob(f"{host}-*-token"))
    for path in tokens:
        path.rename(path.with_name(path.name + ".old"))
    try:
        result = subprocess.run(
            [binary, "access", "login", "--quiet", origin],
            capture_output=True,
            timeout=30,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "PATH": ""},
        )
        renewed = (
            result.returncode == 0 and (edge_renewal_due(origin) or 0) > time.time()
        )
    except (OSError, subprocess.SubprocessError):
        renewed = False
    for path in tokens:
        old = path.with_name(path.name + ".old")
        if renewed or path.exists():
            old.unlink(missing_ok=True)
        else:
            old.rename(path)
    return renewed


def _target_path(profile: str | None) -> Path:
    key = hashlib.sha256((profile or "").encode()).hexdigest()[:16]
    return settings.config_dir() / "router-users" / f"target-{key}.json"


def selected_origin(explicit: str | None = None, *, profile: str | None = None) -> str:
    """Explicit flag > environment > last successful login > public default."""
    override = explicit or os.environ.get("RAMP_ROUTER_UI_URL")
    if override:
        return validate_origin(override)
    return saved_origin(profile=profile) or DEFAULT_ORIGIN


def saved_origin(*, profile: str | None = None) -> str | None:
    """The Router last signed in to or chosen in the TUI's Settings, if any."""
    path = _target_path(profile)
    if not path.exists():
        return None
    try:
        origin = json.loads(path.read_text())["origin"]
        if not isinstance(origin, str):
            raise ValueError("invalid origin")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise RampCLIError(
            "Invalid saved Router target; pass --ui-url to login."
        ) from exc
    return validate_origin(origin)


def saved_origins() -> set[str]:
    origins = set()
    for path in (settings.config_dir() / "router-users").glob("target-*.json"):
        try:
            origins.add(validate_origin(json.loads(path.read_text())["origin"]))
        except (OSError, KeyError, TypeError, ValueError, RampCLIError):
            continue
    return origins


def remember_origin(origin: str, *, profile: str | None = None) -> None:
    """Make ``origin`` the Router target later runs pick up (see selected_origin)."""
    _atomic_write(_target_path(profile), {"origin": validate_origin(origin)})


def _atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        if sys.platform == "win32":
            # mkstemp's 0600 means nothing on Windows: this user and SYSTEM
            # only, set before any content (a rename keeps it).
            router_winsec.secure(Path(temporary))
        with os.fdopen(descriptor, "w") as output:
            json.dump(data, output)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def validate_origin(value: str) -> str:
    parsed = urlsplit(value)
    loopback = parsed.hostname in ("localhost", "127.0.0.1")
    if (
        not parsed.hostname
        or parsed.scheme not in (("http", "https") if loopback else ("https",))
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise click.BadParameter(
            "Router URL must be an HTTPS origin (HTTP is allowed for localhost)"
        )
    return value.rstrip("/")


def _error_code(response: httpx.Response) -> str | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, str) else None


def _jwt_account(token: str) -> tuple[str, str | None] | None:
    """Continuity check only; the API still verifies the JWT's authenticity."""
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = json.loads(
            base64.urlsafe_b64decode(parts[1] + "=" * (-len(parts[1]) % 4))
        )
        if not isinstance(payload, dict):
            return None
        subject, business = payload.get("sub"), payload.get("rampBusinessUuid")
        if not isinstance(subject, str) or not subject:
            return None
        if business is not None and (not isinstance(business, str) or not business):
            return None
        return subject, business
    except (TypeError, ValueError):
        return None


_RECOVERY = {
    "signed_out": (
        "Not signed in to Router. Run 'ramp router login'.",
        "You're not signed in to Router.",
    ),
    "expired": (
        "Router login has expired or was revoked. Run 'ramp router login'.",
        "Your Router sign-in has expired.",
    ),
    "reauth": (
        "Router needs browser reauthorization. Run 'ramp router login'.",
        "Router needs you to sign in again.",
    ),
    "business_revoked": (
        "Your access to this Ramp business has ended. Run 'ramp router login'.",
        "Your access to this Ramp business has ended.",
    ),
}


def _stdin_is_terminal() -> bool:
    try:
        return click.get_text_stream("stdin").isatty()
    except (OSError, ValueError):
        return False


def _read_pasted_callback(
    callback: oauth.PkceCallback, *, timeout: float, cancel: Event | None = None
) -> None:
    """Also accept the callback address typed into the terminal.

    Race a cancellable terminal prompt against browser completion. Await its
    teardown before returning so no reader can steal the next picker's input.
    Hide the pasted address: it contains an authorization code.
    """

    async def read() -> None:
        session: PromptSession[str] = PromptSession(output=DummyOutput())
        deadline = time.monotonic() + timeout

        async def completed() -> None:
            while not callback._event.is_set():
                if cancel is not None and cancel.is_set():
                    raise click.ClickException("Router sign-in cancelled.")
                if time.monotonic() >= deadline:
                    raise click.ClickException("Router user login timed out.")
                await asyncio.sleep(0.05)

        completion = asyncio.create_task(completed())
        prompt = None
        try:
            while not callback._event.is_set():
                click.echo(
                    "If the browser can't reach this machine, paste its callback "
                    "address here (input hidden): ",
                    err=True,
                    nl=False,
                )
                prompt = asyncio.create_task(session.prompt_async("", is_password=True))
                done, _ = await asyncio.wait(
                    {prompt, completion}, return_when=asyncio.FIRST_COMPLETED
                )
                if completion in done:
                    await completion
                    return
                try:
                    url = await prompt
                except EOFError:
                    return  # the browser can still complete the sign-in
                if not url.strip():
                    continue
                try:
                    callback.submit_url(url)
                except click.ClickException as error:
                    click.echo(error.format_message(), err=True)
        finally:
            tasks = [completion, *([prompt] if prompt is not None else [])]
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            click.echo(err=True)

    asyncio.run(read())


class _NeedsSharedLock(Exception):
    """An exclusive holder has only a session check left: retry it shared."""


class _NeedsExclusiveLock(Exception):
    """Held the shared refresh lock, but the login must be rotated or cleared.

    ``rejected`` is the refresh secret Router turned down, when that is why;
    ``error`` is what to raise once it is cleared (otherwise sign in again)."""

    def __init__(self, rejected: str | None = None, error: RampCLIError | None = None):
        super().__init__()
        self.rejected = rejected
        self.error = error


class RouterUserClient:
    def __init__(
        self,
        origin: str,
        *,
        profile: str | None = None,
        no_input: bool = False,
        interactive: bool = False,
        passive_edge: bool = False,
    ):
        self.origin = validate_origin(origin)
        self.profile = profile
        self.no_input = no_input
        self.passive_edge = passive_edge
        # A person at a terminal can approve a browser sign-in, so a missing,
        # expired, or revoked login signs in instead of failing.
        self.interactive = interactive and not no_input
        self.namespace = (
            "router-user-"
            + hashlib.sha256(f"{self.origin}\n{profile or ''}".encode()).hexdigest()[
                :32
            ]
        )
        self.path = settings.config_dir() / "router-users" / f"{self.namespace}.json"
        # Keep multi-request operations (read, edit, write) on the account whose
        # data they first used, even if another process replaces the login file.
        self._request_account: tuple[str, str | None] | None = None
        # (refresh token, access token it returned, monotonic deadline) from
        # the last passed session check; read and written under the refresh lock.
        self._session_check: tuple[str, str, float] | None = None
        # The refresh lock is shared between session checks, so it no longer lines
        # up this client's own threads. They line up here instead: one check at a
        # time, so a late success can't overwrite a newer rejection in
        # ``_session_check``, and threads that may reuse a check wait for it.
        self._session_gate = Lock()
        self._http: httpx.Client | None = None
        self._http_lock = Lock()
        self._closed = False

    def _pool(self) -> httpx.Client:
        """One connection pool per client, so requests reuse TLS connections.

        Timeouts and Access headers go on each request; they can differ. No
        cookies are kept: every request authenticates with its own headers.
        """
        with self._http_lock:
            if self._closed:
                raise RampCLIError("Router client is closed.")
            if self._http is None:
                self._http = httpx.Client(
                    trust_env=False,
                    follow_redirects=False,
                    event_hooks=self._edge_hooks(),
                    cookies=CookieJar(policy=DefaultCookiePolicy(allowed_domains=[])),
                )
            return self._http

    def close(self) -> None:
        with self._http_lock:
            self._closed = True
            pool, self._http = self._http, None
        if pool is not None:
            pool.close()

    def _access_headers(self) -> dict[str, str]:
        """Opt-in edge auth, bound to one origin and never persisted by the CLI."""
        origin = os.environ.get("RAMP_ROUTER_ACCESS_ORIGIN", "").strip().rstrip("/")
        token = os.environ.get("RAMP_ROUTER_ACCESS_TOKEN", "").strip()
        if token and not origin:
            raise RampCLIError(
                "Set RAMP_ROUTER_ACCESS_ORIGIN when providing RAMP_ROUTER_ACCESS_TOKEN.",
                code=4,
            )
        if origin != self.origin:
            edge = (
                _edge_token(self.origin, cached_only=True)
                if self.passive_edge
                else _edge_token(self.origin)
            )
            return {"cf-access-token": edge} if edge else {}
        if not _single_token(token):
            raise RampCLIError(
                "Set RAMP_ROUTER_ACCESS_TOKEN to a single valid Access token.", code=4
            )
        return {"cf-access-token": token}

    def _edge_hooks(self) -> dict:
        """Turn an Access redirect into a sign-in prompt, not an API error."""

        def check(response: httpx.Response) -> None:
            if _edge_redirect(response):
                _edge_origins.add(self.origin)
                _edge_tokens.pop(self.origin, None)
                sent = response.request.headers.get("cf-access-token")
                if sent:
                    # Login must run Access sign-in again, not reload this.
                    _edge_rejected.setdefault(self.origin, set()).add(sent)
                raise RampCLIError(
                    f"{self.origin} is behind Cloudflare Access. "
                    "Run 'ramp router login' to sign in.",
                    code=EXIT_AUTH_REQUIRED,
                )

        return {"response": [check]}

    def _edge_protected(self) -> bool:
        if self.origin in _edge_origins:
            return True
        try:
            with httpx.Client(
                timeout=10, trust_env=False, follow_redirects=False
            ) as http:
                response = http.post(self.origin + "/api/auth/cli/session")
        except httpx.HTTPError:
            # Unreachable is for the next request to report.
            return False
        if _edge_redirect(response):
            _edge_origins.add(self.origin)
            return True
        return False

    def ensure_edge_access(
        self,
        *,
        progress: Callable[[str], None] | None = None,
        cancel: Event | None = None,
        timeout: int = 900,
    ) -> None:
        """Sign in to Cloudflare Access first when this Router sits behind it."""
        if self._access_headers() or not self._edge_protected():
            return
        binary = shutil.which("cloudflared")
        if binary is None:
            raise RampCLIError(
                f"{self.origin} is behind Cloudflare Access. Install cloudflared, "
                "or set RAMP_ROUTER_ACCESS_ORIGIN and RAMP_ROUTER_ACCESS_TOKEN.",
                code=EXIT_AUTH_REQUIRED,
            )
        message = "Approve Cloudflare Access in your browser to continue..."
        if progress is not None:
            progress(message)
        else:
            click.echo(message, err=True)
        # Its output would draw over a full-screen UI, so it goes nowhere.
        process = subprocess.Popen(
            [binary, "access", "login", self.origin],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    process.wait(timeout=0.1)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if cancel is not None and cancel.is_set():
                    raise click.ClickException("Router sign-in cancelled.")
                if time.monotonic() >= deadline:
                    raise click.ClickException("Cloudflare Access sign-in timed out.")
        finally:
            if process.poll() is None:
                process.kill()
        _edge_tokens.pop(self.origin, None)
        if not self._access_headers():
            raise RampCLIError(
                f"Couldn't sign in to Cloudflare Access for {self.origin}.",
                code=EXIT_AUTH_REQUIRED,
            )

    def _load(self) -> dict:
        # One stat, not exists() then stat(): readers that hold no lock can race
        # a sign-out that removes the file in between.
        try:
            mode = self.path.stat().st_mode
        except FileNotFoundError:
            return {}
        if os.name != "nt" and mode & 0o077:
            raise RampCLIError(
                "Router login file is not private; restrict its permissions to 600."
            )
        try:
            data = json.loads(self.path.read_text())
        except (ValueError, OSError) as exc:
            raise RampCLIError("Could not read the Router login file.") from exc
        if not isinstance(data, dict) or data.get("origin") != self.origin:
            raise RampCLIError("Invalid Router login file.")
        return data

    def _save(self, data: dict) -> None:
        _atomic_write(self.path, {**data, "origin": self.origin})

    def _clear(self) -> None:
        self._session_check = None
        self.path.unlink(missing_ok=True)

    def _token_response(
        self, response: httpx.Response, *, cached_refresh_token: str | None = None
    ) -> dict:
        if response.status_code != 200:
            raise ApiError(response.status_code, response.text)
        try:
            data = response.json()
            if cached_refresh_token is not None:
                data["refresh_token"] = cached_refresh_token
            access = data["access_token"]
            refresh = data["refresh_token"]
            lifetime = data["expires_in"]
            refresh_lifetime = data["refresh_token_expires_in"]
            if (
                not isinstance(access, str)
                or not access
                or not isinstance(refresh, str)
                or not refresh
                or type(lifetime) is not int
                or lifetime <= 0
                or type(refresh_lifetime) is not int
                or refresh_lifetime <= 0
                or data.get("token_type", "").lower() != "bearer"
            ):
                raise ValueError("invalid credentials")
        except (KeyError, TypeError, ValueError) as exc:
            raise RampCLIError(
                "Router returned an incomplete token response; sign in again."
            ) from exc
        return {**data, "issued_at": int(time.time()), "origin": self.origin}

    def login(
        self,
        *,
        no_browser: bool = False,
        timeout: int = 900,
        progress: Callable[[str], None] | None = None,
        cancel: Event | None = None,
        on_callback: Callable[[oauth.PkceCallback], None] | None = None,
        connectors: bool = False,
    ) -> dict:
        """Sign in through the browser.

        ``on_callback`` receives the pending callback, so a caller can finish
        it from a pasted address when the browser can't reach this machine.
        Without one, an interactive terminal is asked for that address.
        """
        connector_params = {}
        if connectors:
            from ramp_cli.router_connectors.auth import (  # noqa: PLC0415
                CLIENT_ID,
                resource_for_origin,
                validate_authorization,
            )

            connector_params = {
                "connectors": "1",
                "resource": resource_for_origin(self.origin),
                "client_id": CLIENT_ID,
            }
        self.ensure_edge_access(progress=progress, cancel=cancel, timeout=timeout)
        access_headers = self._access_headers()
        # Connectors still need their "Connected" switches turned on in the
        # Router UI, so the browser lands there instead of on a static page.
        callback = oauth.start_pkce_callback(
            success_redirect=self.origin + "/connectors" if connectors else None
        )
        if on_callback is not None:
            on_callback(callback)
        url = (
            self.origin
            + "/api/auth/cli/authorize?"
            + urlencode(
                {
                    "redirect_uri": callback.redirect_uri,
                    "state": callback.state,
                    "code_challenge": callback.code_challenge,
                    "code_challenge_method": "S256",
                    **connector_params,
                }
            )
        )
        deadline = time.monotonic() + timeout

        def left() -> float:
            # Never more than ``timeout``: float rounding can make
            # (now + timeout) - now come out just over it, e.g. when a coarse
            # clock (Windows) hasn't ticked since ``deadline`` was set.
            return min(timeout, max(0.0, deadline - time.monotonic()))

        try:
            if not no_browser:
                oauth._open_browser(url)
            # Always show the URL: a launcher can start fine yet open nothing
            # (SSH, containers). One message: a progress display replaces the
            # last one, and the URL must stay visible until sign-in completes.
            message = (
                f"Open this URL to sign in:\n\n  {url}\n\n"
                "Approve the sign-in in your browser to continue..."
            )
            if progress is not None:
                progress(message)
            else:
                click.echo(message, err=True)
                if on_callback is None and _stdin_is_terminal():
                    _read_pasted_callback(callback, timeout=left(), cancel=cancel)
            if cancel is not None:
                while not callback._event.wait(timeout=0.1):
                    if cancel.is_set():
                        raise click.ClickException("Router sign-in cancelled.")
                    if time.monotonic() >= deadline:
                        raise click.ClickException("Router user login timed out.")
                if cancel.is_set():
                    raise click.ClickException("Router sign-in cancelled.")
            code = callback.wait_for_code(
                left(), timeout_message="Router user login timed out."
            )
        finally:
            callback.shutdown()
        with httpx.Client(
            timeout=30,
            trust_env=False,
            follow_redirects=False,
            headers=access_headers,
            event_hooks=self._edge_hooks(),
        ) as http:
            response = http.post(
                self.origin + "/api/auth/cli/token",
                json={
                    "grant_type": "authorization_code",
                    "code": code,
                    "code_verifier": callback._verifier,
                    "redirect_uri": callback.redirect_uri,
                },
            )
            if connectors and response.status_code != 200:
                raise RampCLIError(
                    "Router connector sign-in failed; retry explicit authorization.",
                    code=4 if response.status_code in (400, 401, 403) else 1,
                )
            data = self._token_response(response)
            if connectors:
                validate_authorization(self.origin, data.get("connector_authorization"))
            with _refresh_lock(self.namespace):
                old = self._load()
                self._save(data)
                _atomic_write(_target_path(self.profile), {"origin": self.origin})
            if old.get("refresh_token"):
                # Revoke only this machine's previous grant, not the web session.
                http.post(
                    self.origin + "/api/auth/cli/logout",
                    headers={
                        "Authorization": "Bearer " + old["refresh_token"],
                    },
                )
        return self.status()

    def status(self) -> dict:
        state = self._load()
        now = int(time.time())
        return {
            "origin": self.origin,
            "authenticated": bool(state.get("refresh_token"))
            and now
            < state.get("issued_at", 0) + state.get("refresh_token_expires_in", 0),
            "user": state.get("user"),
            "access_token_expired": now
            >= state.get("issued_at", 0) + state.get("expires_in", 0),
            "connectors_authorized": bool(state.get("connector_authorization")),
        }

    def business(self) -> str | None:
        """The Ramp business the stored sign-in is bound to, from its access token."""
        account = _jwt_account(self._load().get("access_token") or "")
        return account[1] if account else None

    def logout(self) -> None:
        with _refresh_lock(self.namespace):
            state = self._load()
            if state.get("refresh_token"):
                with httpx.Client(
                    timeout=30,
                    trust_env=False,
                    follow_redirects=False,
                    headers=self._access_headers(),
                    event_hooks=self._edge_hooks(),
                ) as http:
                    response = http.post(
                        self.origin + "/api/auth/cli/logout",
                        headers={
                            "Authorization": "Bearer " + state["refresh_token"],
                        },
                    )
                    if response.status_code not in (200, 400, 401):
                        raise ApiError(response.status_code, response.text)
            self._clear()

    def access_token(
        self,
        *,
        force: bool = False,
        rejected_token: str | None = None,
        check_session: bool = False,
        recover: bool = True,
        sign_in: bool = True,
        timeout: float = 30,
        reuse_session: bool = False,
        lock_wait: float | None = None,
        deadline: float | None = None,
    ) -> str:
        """``sign_in=False`` never opens a browser for this call, whatever the
        client allows: a login that needs one raises the sign-in instruction
        (exit 4) instead. Other threads using the client keep their recovery.

        ``lock_wait`` bounds the wait for the refresh lock (TimeoutError past it).

        A ``deadline`` (``time.monotonic()``) replaces ``timeout`` with what is
        left of it once the lock is held.

        Uses that only present the stored refresh secret (a cached token, a
        session check) share the lock, so they don't wait for an AI spend read.
        Rotating the grant, and clearing a login Router rejected, hold it alone.
        flock can't upgrade a shared lock atomically, so a shared holder that
        must do either lets go and starts over exclusively, re-reading the state
        another process may have changed in between; if that left only a session
        check, it goes back to sharing for it.
        """
        lock_deadline = None if lock_wait is None else time.monotonic() + lock_wait
        options = {
            "force": force,
            "rejected_token": rejected_token,
            "check_session": check_session,
            "recover": recover,
            "sign_in": sign_in,
            "timeout": timeout,
            "reuse_session": reuse_session,
            "deadline": deadline,
        }
        # One session check per client at a time; waiting for it counts as
        # waiting for the lock.
        if check_session:
            if not self._session_gate.acquire(
                timeout=-1 if lock_wait is None else max(0.0, lock_wait)
            ):
                raise TimeoutError("Timed out waiting for the refresh lock.")
            if lock_deadline is not None:
                lock_wait = max(0.0, lock_deadline - time.monotonic())
        try:
            # A shared attempt that must rotate or clear lets go and starts over
            # alone. By then another process may have done it, leaving only a
            # session check, which goes back to sharing instead of holding every
            # read up. The last pass, alone, does whatever is left.
            exclusive = False
            for settle in (False, False, False, True):
                try:
                    return self._access_token(
                        exclusive=exclusive or settle,
                        settle=settle,
                        lock_wait=lock_wait,
                        **options,
                    )
                except _NeedsSharedLock:
                    exclusive = False
                except _NeedsExclusiveLock as handover:
                    exclusive = True
                    if handover.rejected is not None:
                        # One wait for every pass: each gets what is left of it.
                        if lock_deadline is not None:
                            lock_wait = max(0.0, lock_deadline - time.monotonic())
                        # Router's answer stands; don't ask again, which a passing
                        # outage could turn into keeping a revoked login.
                        with _refresh_lock(self.namespace, wait=lock_wait):
                            rejected = (
                                self._load().get("refresh_token") == handover.rejected
                            )
                            if rejected:
                                self._clear()
                        if rejected:
                            if handover.error is not None:
                                raise handover.error
                            if not (recover and sign_in):
                                raise RampCLIError(_RECOVERY["expired"][0], code=4)
                            return self.recover_login("expired")
                        # Another process signed in or rotated in between: use that.
                if lock_deadline is not None:
                    lock_wait = max(0.0, lock_deadline - time.monotonic())
            raise AssertionError("the last pass holds the lock alone and settles")
        finally:
            if check_session:
                self._session_gate.release()

    def _access_token(
        self,
        *,
        exclusive: bool,
        settle: bool = True,
        force: bool = False,
        rejected_token: str | None = None,
        check_session: bool = False,
        recover: bool = True,
        sign_in: bool = True,
        timeout: float = 30,
        reuse_session: bool = False,
        lock_wait: float | None = None,
        deadline: float | None = None,
    ) -> str:
        reason: str
        with _refresh_lock(self.namespace, wait=lock_wait, shared=not exclusive):
            state = self._load()
            now = int(time.time())
            access = state.get("access_token")
            pending = state.get("pending_refresh_token")
            # Finish a durable pending rotation before using the old secret
            # anywhere, including /session. The response may have been lost.
            cached_valid = (
                not pending
                and access
                and (
                    (rejected_token and access != rejected_token)
                    or (
                        not force
                        and now
                        < state.get("issued_at", 0)
                        + state.get("expires_in", 0)
                        - (30 if recover else 0)
                    )
                )
            )
            if cached_valid and not check_session:
                return access
            checked = self._session_check
            if (
                cached_valid
                and reuse_session
                and not force
                and rejected_token is None
                and checked is not None
                and checked[0] == state.get("refresh_token")
                and time.monotonic() < checked[2]
            ):
                return checked[1]
            self._session_check = None
            if not recover and not cached_valid:
                raise RampCLIError("Router access token needs renewal.", code=4)
            if not state.get("refresh_token"):
                reason = "signed_out"
            else:
                # Only a session check runs under the shared lock; a rotation
                # retries exclusively before it starts anything.
                if not exclusive and not (cached_valid and check_session):
                    raise _NeedsExclusiveLock
                # Alone, with only a session check left: share the lock for it.
                if exclusive and not settle and cached_valid and check_session:
                    raise _NeedsSharedLock
                http = self._pool()
                access_headers = self._access_headers()
                if deadline is not None:
                    timeout = deadline - time.monotonic()
                    if timeout <= 0:
                        raise httpx.TimeoutException("Router token renewal timed out.")
                if cached_valid and check_session:
                    response = http.post(
                        self.origin + "/api/auth/cli/session",
                        headers={
                            **access_headers,
                            "Authorization": "Bearer " + state["refresh_token"],
                        },
                        timeout=timeout,
                    )
                else:
                    if not pending:
                        pending = (
                            state["refresh_token"].split(".")[0]
                            + "."
                            + secrets.token_urlsafe(32)
                        )
                        state["pending_refresh_token"] = pending
                        # If this write fails, do not consume the current
                        # credential on the server. The refresh lock covers
                        # preparation, HTTP, and committing its response.
                        self._save(state)
                    response = http.post(
                        self.origin + "/api/auth/cli/token",
                        json={
                            "grant_type": "refresh_token",
                            "refresh_token": state["refresh_token"],
                            "next_refresh_token": pending,
                        },
                        headers=access_headers,
                        timeout=timeout,
                    )
                if response.status_code == 200:
                    try:
                        data = self._token_response(
                            response,
                            cached_refresh_token=(
                                state["refresh_token"]
                                if cached_valid and check_session
                                else None
                            ),
                        )
                    except RampCLIError as error:
                        # A malformed answer clears the login: exclusively, so no
                        # other holder reads the file while it goes.
                        if not exclusive:
                            raise _NeedsExclusiveLock(
                                state["refresh_token"], error
                            ) from None
                        self._clear()
                        raise
                    # Keep the original access-token clock on a session check;
                    # otherwise frequent reads could postpone rotation forever.
                    if cached_valid and check_session:
                        # Reuse ends early if the token it returned would expire.
                        lifetime = min(
                            SESSION_CHECK_REUSE_SECONDS,
                            float(data.get("expires_in") or 0) - 30,
                        )
                        self._session_check = (
                            state["refresh_token"],
                            data["access_token"],
                            time.monotonic() + lifetime,
                        )
                    else:
                        self._save(data)
                    return data["access_token"]
                try:
                    error = response.json()
                except ValueError:
                    error = {}
                code = error.get("code") or error.get("error")
                if code == "RAMP_REAUTH_REQUIRED":
                    reason = "reauth"
                elif code in (
                    "invalid_grant",
                    "RAMP_ACCESS_REVOKED",
                    "RAMP_SESSION_UNLINKED",
                ):
                    if not exclusive:
                        raise _NeedsExclusiveLock(state["refresh_token"])
                    self._clear()
                    reason = "expired"
                else:
                    # Timeouts, outages and concurrent refreshes keep credentials.
                    raise ApiError(response.status_code, response.text)
        # Sign-in runs outside the refresh lock, which login() takes itself.
        if not (recover and sign_in):
            raise RampCLIError(_RECOVERY[reason][0], code=4)
        return self.recover_login(reason)

    def ai_spend(
        self,
        timeout: float = 20,
        params: dict[str, str | list[str]] | None = None,
        path: str = "",
    ) -> httpx.Response:
        """The signed-in user's AI spend. Router wants the refresh grant as bearer.

        ``path`` is appended to Router's AI spend route (``/tags/keys`` for one);
        a list in ``params`` repeats that parameter. ``timeout`` is one deadline
        for renewing the token, the lock waits and the whole read; past it, this
        raises ``httpx.TimeoutException``.
        """
        deadline = time.monotonic() + timeout
        # httpx times connecting and each read, not a whole request, so work on a
        # thread and stop waiting at the deadline. A rotation cut short is
        # finished on the next sign-in use, as when its response is lost.
        outcome: list = []

        def run() -> None:
            try:
                outcome.append(self._read_ai_spend(deadline, params, path))
            except BaseException as error:  # handed to the caller below
                outcome.append(error)

        worker = Thread(target=run, daemon=True)
        worker.start()
        worker.join(timeout)
        if not outcome:
            raise httpx.TimeoutException("AI spend timed out.")
        if isinstance(outcome[0], BaseException):
            raise outcome[0]
        return outcome[0]

    def _read_ai_spend(
        self,
        deadline: float,
        params: dict[str, str | list[str]] | None,
        path: str = "",
    ) -> httpx.Response:
        def remaining() -> float:
            left = deadline - time.monotonic()
            if left <= 0:
                raise httpx.TimeoutException("AI spend timed out.")
            return left

        # Complete any pending rotation first; never open a browser to sign in.
        # Per call, not on the client: its other threads keep their recovery.
        try:
            for _ in range(2):
                self.access_token(
                    sign_in=False, deadline=deadline, lock_wait=remaining()
                )
                # Under the shared lock, so no other process rotates the grant
                # mid-request, while other reads of this login keep going.
                with _refresh_lock(self.namespace, wait=remaining(), shared=True):
                    state = self._load()
                    refresh = state.get("refresh_token")
                    # A rotation cut short, or a sign-out, since access_token
                    # returned: never present a secret that may be rotated away.
                    # access_token finishes the one and explains the other.
                    if not refresh or state.get("pending_refresh_token"):
                        continue
                    result = self._read_ai_spend_body(path, params, refresh, remaining)
                    break
            else:
                raise RampCLIError(
                    "Router sign-in changed during the AI spend read; try again."
                )
            # Router also answers 404 for a revoked grant. Before a 404 counts as
            # "unsupported", check the session within the same deadline: a revoked
            # sign-in raises the login instruction (exit 4) instead.
            if result.status_code == 404:
                self.access_token(
                    check_session=True,
                    sign_in=False,
                    deadline=deadline,
                    lock_wait=remaining(),
                )
            return result
        except TimeoutError as error:  # a lock; httpx's own timeouts aren't one
            raise httpx.TimeoutException("AI spend timed out.") from error

    def _read_ai_spend_body(
        self,
        path: str,
        params: dict[str, str | list[str]] | None,
        refresh: str,
        remaining: Callable[[], float],
    ) -> httpx.Response:
        """The AI spend request with ``refresh`` as bearer, read to the end."""
        with self._pool().stream(
            "GET",
            self.origin + "/api/auth/ramp/ai-spend" + path,
            headers={**self._access_headers(), "Authorization": "Bearer " + refresh},
            params=params or None,
            timeout=remaining(),
        ) as response:
            body = b""
            for chunk in response.iter_bytes():
                remaining()
                body += chunk
            # The body is decoded now, so don't let the copy decode it again.
            headers = httpx.Headers(response.headers)
            for name in ("content-encoding", "content-length"):
                headers.pop(name, None)
            return httpx.Response(
                response.status_code,
                headers=headers,
                content=body,
                request=response.request,
            )

    def recover_login(self, reason: str) -> str:
        """Sign in again when a person can approve it; otherwise explain how."""
        error, notice = _RECOVERY[reason]
        # Router-requested reauthorization has always opened the browser unless
        # prompts are off; other recoveries also need an interactive terminal.
        allowed = not self.no_input if reason == "reauth" else self.interactive
        if not allowed:
            raise RampCLIError(error, code=4)
        click.echo(f"{notice} Opening your browser to sign in...", err=True)
        self.login()
        return self.access_token()

    def get(
        self,
        path: str,
        *,
        params: dict | None = None,
        timeout: float = 30,
        refresh: bool = True,
    ) -> dict:
        return self._request(
            "GET", path, params=params, timeout=timeout, refresh=refresh
        )

    def post(
        self,
        path: str,
        *,
        json: dict,
        idempotency_key: str | None = None,
        headers: dict | None = None,
        timeout: float = 30,
    ) -> dict:
        # A 401 retry only follows a rejected request; key creation also sends
        # an idempotency key so a retry can never mint a second secret.
        if idempotency_key:
            headers = {**(headers or {}), "Idempotency-Key": idempotency_key}
        return self._request("POST", path, json=json, headers=headers, timeout=timeout)

    def patch(self, path: str, *, json: dict, timeout: float = 30) -> dict:
        return self._request("PATCH", path, json=json, timeout=timeout)

    def put(self, path: str, *, json: dict, timeout: float = 30) -> dict:
        return self._request("PUT", path, json=json, timeout=timeout)

    def delete(
        self, path: str, *, params: dict | None = None, timeout: float = 30
    ) -> dict:
        return self._request("DELETE", path, params=params, timeout=timeout)

    def _request(self, method: str, path: str, **kwargs) -> dict:
        try:
            return self._send(method, path, **kwargs)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            raise RampCLIError(
                f"Can't reach Router at {self.origin}. Check your connection, "
                "or that the Router URL is right."
            ) from error

    def _send(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        json: dict | None = None,
        headers: dict | None = None,
        timeout: float = 30,
        refresh: bool = True,
    ) -> dict:
        if (
            not path.startswith(("/client/", "/admin/"))
            or ".." in path
            or "?" in path
            or "#" in path
        ):
            raise ValueError("Expected a Router user API path")
        stored_token = self._load().get("access_token")
        expected_account = self._request_account or (
            _jwt_account(stored_token) if isinstance(stored_token, str) else None
        )
        is_write = method.upper() not in ("GET", "HEAD", "OPTIONS")
        # Reads may reuse a recent session check; writes always make their own.
        reuse_session = not is_write
        if refresh:
            token = self.access_token(
                check_session=True, timeout=timeout, reuse_session=reuse_session
            )
        else:
            state = self._load()
            if not state.get("access_token") or int(time.time()) >= state.get(
                "issued_at", 0
            ) + state.get("expires_in", 0):
                raise RampCLIError("Router access token needs renewal.", code=4)
            token = self.access_token(
                check_session=True,
                recover=False,
                timeout=timeout,
                reuse_session=reuse_session,
            )

        original_account = _jwt_account(token)
        if (is_write or self._request_account is not None) and (
            (expected_account is not None and original_account != expected_account)
            or (
                is_write
                and stored_token
                and stored_token != token
                and expected_account is None
            )
        ):
            raise RampCLIError(
                "Router account or business changed during sign-in. "
                "The request was not sent; review the account and run the command again.",
                code=4,
            )

        access_headers = self._access_headers()

        def send(http: httpx.Client, bearer: str) -> httpx.Response:
            return http.request(
                method,
                self.origin + path,
                params=params,
                json=json,
                headers={
                    **access_headers,
                    **(headers or {}),
                    "Authorization": "Bearer " + bearer,
                },
                timeout=timeout,
            )

        http = self._pool()
        response = send(http, token)
        if response.status_code == 401 and refresh:
            token = self.access_token(
                force=True,
                rejected_token=token,
                check_session=True,
                timeout=timeout,
            )
            if (is_write or self._request_account is not None) and (
                original_account is None or _jwt_account(token) != original_account
            ):
                raise RampCLIError(
                    "Router account or business changed during sign-in. "
                    "The write was not retried; review the account and run the command again.",
                    code=4,
                )
            response = send(http, token)
        if (
            response.status_code == 403
            and refresh
            and _error_code(response) == "business_access_revoked"
        ):
            # The session's Ramp business link was revoked; a fresh sign-in
            # binds a live one. Safe to retry: nothing was written.
            token = self.recover_login("business_revoked")
            if (is_write or self._request_account is not None) and (
                original_account is None or _jwt_account(token) != original_account
            ):
                raise RampCLIError(
                    "Router account or business changed during sign-in. "
                    "The write was not retried; review the account and run the command again.",
                    code=4,
                )
            response = send(http, token)
        if not response.is_success:
            raise ApiError(response.status_code, response.text)
        self._request_account = _jwt_account(token)
        if response.status_code == 204 or not response.content:
            return {}
        return response.json()
