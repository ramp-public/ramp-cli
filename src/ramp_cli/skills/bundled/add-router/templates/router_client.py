"""Router client + spend tags. Copy into the app (e.g. app/llm/router_client.py) and adapt.

One place builds the client and the request metadata, so every LLM call is tagged the
same way. Code that runs a tool or step wraps itself in `router_tags(...)`; every Router
call made inside that block (including deep inside libraries you call) carries those tags.

    from app.llm.router_client import client, create_response, router_tags, tagged

    @tagged(tool="search_invoices")          # every LLM call this tool makes is tagged
    def search_invoices(q): ...

    with router_tags(feature="invoice-qa", user=current_user.email, product="invoice-assistant"):
        resp = create_response(input="...")  # metadata merged + X-Request-Id sent
"""

from __future__ import annotations

import contextvars
import functools
import inspect
import logging
import os
import re
import uuid
from contextlib import contextmanager
from typing import Any, Iterator

from openai import OpenAI

log = logging.getLogger(__name__)

BASE_URL = "https://api.router.com/v1"

client = OpenAI(api_key=os.environ["RAMP_ROUTER_API_KEY"], base_url=BASE_URL)

# Defaults stamped on every request. Stable, short, low-cardinality labels only.
DEFAULT_TAGS: dict[str, str] = {
    "app": os.environ.get("ROUTER_APP", "my-app"),
    "environment": os.environ.get("ROUTER_ENV")
    or os.environ.get("APP_ENV", "development"),
}
if os.environ.get("ROUTER_TEAM"):
    DEFAULT_TAGS["team"] = os.environ["ROUTER_TEAM"]
if os.environ.get("GIT_SHA"):
    DEFAULT_TAGS["version"] = os.environ["GIT_SHA"][:12]

_tags: contextvars.ContextVar[dict[str, str]] = contextvars.ContextVar(
    "router_tags", default={}
)
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_KEY = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@contextmanager
def router_tags(**tags: str | None) -> Iterator[None]:
    """Add tags for every Router call made inside this block. Inner blocks override outer."""
    merged = {**_tags.get(), **{k: v for k, v in tags.items() if v is not None}}
    token = _tags.set(merged)
    try:
        yield
    finally:
        _tags.reset(token)


def tagged(**tags: str):
    """Decorator form of router_tags, for tool functions and pipeline steps."""

    def wrap(fn):
        if inspect.iscoroutinefunction(fn):
            # Calling an async function only creates its coroutine. Await it
            # inside the block, or its Router calls run after the tags are gone.
            @functools.wraps(fn)
            async def inner_async(*a, **kw):
                with router_tags(**tags):
                    return await fn(*a, **kw)

            return inner_async

        if inspect.isasyncgenfunction(fn):
            # A generator's body runs while it is iterated, after the call
            # returned. Tag each step, and nothing the consumer does between.
            # Values and exceptions the consumer sends in are passed on, and
            # closing early runs the generator's cleanup with the tags on.
            @functools.wraps(fn)
            async def inner_async_gen(*a, **kw):
                gen = fn(*a, **kw)
                step, arg = gen.asend, None
                try:
                    while True:
                        with router_tags(**tags):
                            try:
                                item = await step(arg)
                            except StopAsyncIteration:
                                return
                        try:
                            arg = yield item
                            step = gen.asend
                        except GeneratorExit:
                            raise
                        except BaseException as exc:
                            step, arg = gen.athrow, exc
                finally:
                    with router_tags(**tags):
                        await gen.aclose()

            return inner_async_gen

        if inspect.isgeneratorfunction(fn):

            @functools.wraps(fn)
            def inner_gen(*a, **kw):
                gen = fn(*a, **kw)
                step, arg = gen.send, None
                try:
                    while True:
                        with router_tags(**tags):
                            try:
                                item = step(arg)
                            except StopIteration as stop:
                                return stop.value
                        try:
                            arg = yield item
                            step = gen.send
                        except GeneratorExit:
                            raise
                        except BaseException as exc:
                            step, arg = gen.throw, exc
                finally:
                    with router_tags(**tags):
                        gen.close()

            return inner_gen

        @functools.wraps(fn)
        def inner(*a, **kw):
            with router_tags(**tags):
                return fn(*a, **kw)

        return inner

    return wrap


def router_metadata(**extra: str | None) -> dict[str, str]:
    """Defaults + context tags + per-call extras, validated. Never raises: bad tags are dropped and logged."""
    meta = {
        **DEFAULT_TAGS,
        **_tags.get(),
        **{k: v for k, v in extra.items() if v is not None},
    }
    clean: dict[str, str] = {}
    for k, v in meta.items():
        v = str(v)
        if not _KEY.match(k) or len(v) > 512:
            log.warning("router metadata: dropping invalid tag %r", k)
            continue
        if k == "user" and not _EMAIL.match(v):
            log.warning("router metadata: 'user' must be an email; dropping it")
            continue
        clean[k] = v
    if len(clean) > 16:
        log.warning("router metadata: %d tags, keeping the first 16", len(clean))
        clean = dict(list(clean.items())[:16])
    if "feature" not in clean:
        log.warning("router metadata: call without a 'feature' tag")
    return clean


def create_response(
    *,
    model: str | None = None,
    metadata: dict[str, str] | None = None,
    request_id: str | None = None,
    router_fields: dict[str, Any] | None = None,
    **kwargs: Any,
):
    """client.responses.create with tags, a correlation id, and Router-only fields in extra_body."""
    rid = request_id or f"{DEFAULT_TAGS['app']}-{uuid.uuid4().hex[:16]}"
    resp = client.responses.create(
        model=model or os.environ["RAMP_ROUTER_MODEL"],
        metadata=router_metadata(**(metadata or {})),
        extra_headers={"X-Request-Id": rid, **kwargs.pop("extra_headers", {})},
        extra_body={**(router_fields or {}), **kwargs.pop("extra_body", {})},
        **kwargs,
    )
    usage = getattr(resp, "usage", None)
    log.info(
        "router call id=%s model=%s cost=%s",
        rid,
        getattr(resp, "model", None),
        getattr(usage, "cost", None) if usage else None,
    )
    return resp
