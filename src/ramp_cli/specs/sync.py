"""Fetch and cache OpenAPI documents used for generated CLI tools."""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx

from ramp_cli.auth.environment import extra_auth_headers
from ramp_cli.config.constants import environment_cache_key
from ramp_cli.specs import AGENT_TOOL_DEFINITION, GeneratedToolSpec
from ramp_cli.tools.parser import parse_spec_dict
from ramp_cli.tools.registry import has_cached_tools, reload

log = logging.getLogger(__name__)

_COOLDOWN_SECONDS = 3600  # 1 hour


def fetch_spec(env: str, *, known_hash: str | None = None) -> int:
    """Fetch the full spec and cache it with its content hash.

    If *known_hash* is provided (e.g. from a prior ``/hash`` check),
    it is stored directly and no extra hash request is made.
    """
    spec = _fetch_spec(env, AGENT_TOOL_DEFINITION, known_hash=known_hash)
    return sum(
        1
        for path_item in spec.get("paths", {}).values()
        for method, operation in path_item.items()
        if method in {"get", "post", "put", "patch", "delete"}
        and isinstance(operation, dict)
        and (operation.get("x-platforms") is None or "cli" in operation["x-platforms"])
    )


def _fetch_spec(
    env: str,
    definition: GeneratedToolSpec,
    *,
    known_hash: str | None,
) -> dict:
    cache_key = environment_cache_key(env)
    spec_path = definition.local_spec(cache_key)
    hash_path = definition.local_hash(cache_key)
    headers = extra_auth_headers(env)

    with httpx.Client(timeout=30.0) as client:
        resp = client.get(definition.spec_url(env), headers=headers)
        resp.raise_for_status()
        spec = resp.json()

        if known_hash is None:
            hash_resp = client.get(definition.hash_url(env), headers=headers)
            hash_resp.raise_for_status()
            known_hash = hash_resp.json().get("content_hash", "")

    # A 200 response can still be an error envelope or an unusable schema.
    try:
        tools = parse_spec_dict(
            spec,
            source=definition.source,
            path_prefix=definition.path_prefix,
            synthesize_cli_tools=definition.synthesize_cli_tools,
        )
    except (TypeError, AttributeError, KeyError, ValueError) as exc:
        raise ValueError("Invalid agent-tool spec") from exc
    if not tools:
        raise ValueError("Agent-tool spec contains no CLI tools")

    from ramp_cli.commands.claude_code import advisory_lock  # noqa: PLC0415

    document = json.dumps(spec, separators=(",", ":")) + "\n"
    spec_path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=spec_path.parent) as stage:
        staged_spec = Path(stage) / spec_path.name
        staged_hash = Path(stage) / hash_path.name
        staged_spec.write_text(document)
        staged_hash.write_text(known_hash)
        # Serialize only publication. Remove the old marker first so an
        # interruption between replacements leaves a retryable cache miss.
        with advisory_lock(spec_path.with_suffix(".lock")):
            hash_path.unlink(missing_ok=True)
            staged_spec.replace(spec_path)
            staged_hash.replace(hash_path)

    return spec


def maybe_sync(env: str, *, force: bool = False) -> None:
    """Check the hash endpoint and refresh if the spec changed.

    The normal path uses a 1h cooldown. Callers that must validate user input
    against the latest schema can force a hash check before proceeding.
    """
    definition = AGENT_TOOL_DEFINITION
    hash_path = definition.local_hash(environment_cache_key(env))

    try:
        if not force and hash_path.exists():
            age = time.time() - hash_path.stat().st_mtime
            if age < _COOLDOWN_SECONDS and has_cached_tools(env):
                return
    except Exception:
        log.debug("spec sync: failed to check cooldown", exc_info=True)
        return

    try:
        headers = extra_auth_headers(env)
        with httpx.Client(timeout=3.0) as client:
            resp = client.get(definition.hash_url(env), headers=headers)
            resp.raise_for_status()
            remote_hash = resp.json().get("content_hash", "")
    except Exception:
        log.debug("spec sync: hash check failed", exc_info=True)
        return

    try:
        local_hash = hash_path.read_text().strip() if hash_path.exists() else ""
    except Exception:
        local_hash = ""

    if remote_hash and remote_hash == local_hash and has_cached_tools(env):
        try:
            os.utime(hash_path, None)
        except Exception:
            log.debug("spec sync: failed to touch hash file", exc_info=True)
        return

    try:
        fetch_spec(env, known_hash=remote_hash or None)
        reload(env)
    except Exception:
        log.debug("spec sync: fetch failed", exc_info=True)
