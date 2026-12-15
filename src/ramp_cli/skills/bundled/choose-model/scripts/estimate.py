#!/usr/bin/env python3
"""Estimate per-request and per-job cost for Router models from live catalog JSON.

Usage:
  estimate.py --list-benchmarks [--catalog FILE|-] [--json]
  estimate.py --in 200k --out 8k [--runs 500] [--models a,b,c] [--images] [--pdf]
              [--turns 10 --in-growth 12k --cache] [--recommended] [--dedupe-weights]
              [--benchmarks featured|id1,id2] [--sort id] [--min-score id=80]
              [--top 20] [--catalog FILE|-] [--json]

Catalog input order:
  1. --catalog <file> (or --catalog - for stdin)
  2. Piped stdin when stdin is not a TTY
  3. Live fetch via `ramp --agent router workloads models --compact`, falling back
     to GET ${RAMP_ROUTER_BASE_URL:-https://api.router.com/v1}/models with
     $RAMP_ROUTER_API_KEY or $ROUTER_API_KEY (or .env.local / .env).

Displays provider-qualified catalog IDs (e.g. `anthropic:claude-haiku-5-5` vs
`bedrock:global.anthropic.claude-haiku-5-5`) so multi-provider models are never
confused. Filters out models that fail context, max output, file modalities
(--files), BYOK (--no-byok), policy_denial, non-active status, non-LLM surfaces,
internal QA endpoints, missing/zero pricing, or duplicate managed -latest alias
rows, and reports exclusion reasons. Explicit --models includes otherwise hidden
priced rows for audits, with warnings; requested filters and limits still apply.
Exit 0 ok, 2 bad args or unreadable catalog.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from fractions import Fraction
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://api.router.com/v1"
DEFAULT_TOP = 20
KEY_VARS = ("RAMP_ROUTER_API_KEY", "ROUTER_API_KEY")
_PRICE_KEY_PAIRS = (
    ("input_per_1m", "output_per_1m"),
    ("input", "output"),
    ("input_cost_per_million", "output_cost_per_million"),
    ("prompt", "completion"),
)
_FILE_MODALITIES = frozenset({"file", "pdf", "document"})


def eprint(*args: Any) -> None:
    print(*args, file=sys.stderr)


def tokens(value: str) -> int:
    raw = value.strip().lower().replace(",", "")
    if not raw:
        raise ValueError("empty token count")
    mult = {"k": 1_000, "m": 1_000_000}.get(raw[-1], 1)
    num_part = raw[:-1] if mult > 1 else raw
    parsed = float(num_part) * mult
    if not math.isfinite(parsed) or parsed < 0:
        raise ValueError(f"invalid token count: {value!r}")
    return int(parsed)


def _parse_rate(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        rate = float(value)
        return rate if math.isfinite(rate) and rate >= 0 else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        try:
            rate = float(Fraction(text))
        except (ValueError, ZeroDivisionError, OverflowError):
            return None
        return rate if math.isfinite(rate) and rate >= 0 else None
    return None


def _parse_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, float) and math.isfinite(value) and value > 0:
        return int(value)
    return None


def _extract_rate_pair(obj: Any) -> tuple[float, float] | None:
    if not isinstance(obj, dict):
        return None
    for in_key, out_key in _PRICE_KEY_PAIRS:
        if in_key in obj or out_key in obj:
            pin = _parse_rate(obj.get(in_key))
            pout = _parse_rate(obj.get(out_key))
            if pin is not None and pout is not None:
                return pin, pout
    return None


def _cache_rates(pricing: dict[str, Any] | None) -> tuple[float | None, float | None]:
    pricing = pricing or {}
    return (
        _parse_rate(pricing.get("cache_read_per_1m", pricing.get("cache_read_input"))),
        _parse_rate(
            pricing.get("cache_write_5m_per_1m", pricing.get("cache_write_input_5m"))
        )
        or _parse_rate(
            pricing.get("cache_write_per_1m", pricing.get("cache_write_input"))
        ),
    )


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        if s.startswith("export "):
            s = s[7:]
        k, v = s.split("=", 1)
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
            v = v[1:-1]
        out[k.strip()] = v
    return out


def _resolve_api_key() -> str | None:
    for var in KEY_VARS:
        val = os.environ.get(var)
        if val:
            return val
    for env_name in (".env.local", ".env"):
        vals = _read_env_file(Path(env_name))
        for var in KEY_VARS:
            if vals.get(var):
                return vals[var]
    return None


def _base_url() -> str:
    url = (os.environ.get("RAMP_ROUTER_BASE_URL") or "").strip() or DEFAULT_BASE_URL
    return url.rstrip("/")


def _ramp_bin() -> str | None:
    found = shutil.which("ramp")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "ramp"
    return str(local) if local.is_file() else None


def _parse_catalog(raw: str, source: str) -> tuple[Any, str]:
    if not raw.strip():
        raise ValueError(f"{source} was empty; expected Router catalog JSON")
    try:
        return json.loads(raw), source
    except json.JSONDecodeError as exc:
        raise ValueError(f"invalid Router catalog JSON from {source}: {exc}") from exc


def _fetch_via_ramp() -> tuple[Any, str] | None:
    rb = _ramp_bin()
    if not rb:
        return None
    try:
        proc = subprocess.run(
            [rb, "--agent", "router", "workloads", "models", "--compact"],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        return _parse_catalog(proc.stdout, "ramp router workloads models")
    except ValueError as exc:
        eprint(exc)
        return None


def _fetch_via_v1_models() -> tuple[Any, str] | None:
    key = _resolve_api_key()
    if not key or not shutil.which("curl"):
        return None
    base = _base_url()
    with tempfile.TemporaryDirectory() as td:
        body_path = Path(td) / "body.json"
        cmd = [
            "curl",
            "-sS",
            "--max-time",
            "60",
            "-o",
            str(body_path),
            "-w",
            "%{http_code}",
            f"{base}/models",
            "-H",
            "@-",
        ]
        try:
            proc = subprocess.run(
                cmd,
                input=f"Authorization: Bearer {key}\n",
                capture_output=True,
                text=True,
                timeout=65,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode != 0 or proc.stdout.strip() != "200":
            return None
        raw = body_path.read_text(encoding="utf-8", errors="replace")
        return _parse_catalog(raw, f"{base}/models")


def _unwrap_envelope(payload: Any) -> dict[str, Any] | list[Any]:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        raise ValueError("catalog JSON must be an object or array")
    error = payload.get("error")
    if error:
        if isinstance(error, dict):
            msg = error.get("message") or error.get("detail") or str(error)
            code = error.get("code")
            detail = f"{msg} (code {code})" if code is not None else str(msg)
        else:
            detail = str(error)
        raise ValueError(f"catalog error: {detail}")
    data = payload.get("data")
    if isinstance(data, dict) and isinstance(data.get("models"), list):
        return data
    if (
        isinstance(data, list)
        and len(data) == 1
        and isinstance(data[0], dict)
        and isinstance(data[0].get("models"), list)
    ):
        return data[0]
    return payload


def extract_models(payload: Any) -> list[dict[str, Any]]:
    """Unwrap models from ramp --agent envelopes, workloads models, /admin/models, or /v1/models."""
    unwrapped = _unwrap_envelope(payload)
    if isinstance(unwrapped, list):
        return [m for m in unwrapped if isinstance(m, dict)]
    if isinstance(unwrapped.get("models"), list):
        return [m for m in unwrapped["models"] if isinstance(m, dict)]
    if isinstance(unwrapped.get("data"), list):
        return [m for m in unwrapped["data"] if isinstance(m, dict)]
    raise ValueError("unrecognized Router catalog JSON shape")


def extract_benchmarks(payload: Any) -> list[dict[str, Any]]:
    """Extract benchmark metadata list when present in a workloads models payload."""
    try:
        unwrapped = _unwrap_envelope(payload)
    except ValueError:
        return []
    if isinstance(unwrapped, dict) and isinstance(unwrapped.get("benchmarks"), list):
        return [b for b in unwrapped["benchmarks"] if isinstance(b, dict)]
    return []


def _alias_name(item: Any) -> str | None:
    if isinstance(item, str) and item.strip():
        return item.strip()
    if isinstance(item, dict):
        name = item.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


def _normalize_model(row: dict[str, Any]) -> dict[str, Any]:
    router = row.get("router") if isinstance(row.get("router"), dict) else {}
    limits = router.get("limits") if isinstance(router.get("limits"), dict) else {}
    caps = (
        router.get("capabilities")
        if isinstance(router.get("capabilities"), dict)
        else {}
    )
    caps_modalities = (
        caps.get("modalities") if isinstance(caps.get("modalities"), dict) else {}
    )

    provider = str(row.get("provider") or "").strip().lower()
    raw_id = str(row.get("id") or "").strip()
    public_id = str(
        row.get("public_model_id") or router.get("request_name") or raw_id or ""
    ).strip()
    if raw_id:
        display_id = raw_id
    elif provider and public_id and ":" not in public_id:
        display_id = f"{provider}:{public_id}"
    else:
        display_id = public_id or "<unknown>"

    if not provider and ":" in display_id:
        provider = display_id.split(":", 1)[0]

    managed_alias_raw = row.get("managed_alias")
    is_managed_alias = bool(managed_alias_raw)
    managed_alias_target: str | None = None
    if isinstance(managed_alias_raw, dict):
        target = managed_alias_raw.get("target")
        if isinstance(target, str) and target.strip():
            managed_alias_target = target.strip()

    aliases: set[str] = set()
    for val in (
        raw_id,
        display_id,
        display_id.partition(":")[2],
        row.get("public_model_id"),
        row.get("provider_model"),
        router.get("request_name"),
        router.get("provider_model"),
    ):
        if isinstance(val, str) and val.strip():
            aliases.add(val.strip())
    if isinstance(managed_alias_raw, str) and managed_alias_raw.strip():
        aliases.add(managed_alias_raw.strip())

    managed_aliases: list[str] = []
    if isinstance(row.get("managed_aliases"), list):
        for item in row["managed_aliases"]:
            name = _alias_name(item)
            if name:
                aliases.add(name)
                if name not in managed_aliases:
                    managed_aliases.append(name)

    has_requestable_field = "requestable_models" in row
    requestable_list = row.get("requestable_models")
    unrequestable = has_requestable_field and not requestable_list
    if isinstance(requestable_list, list):
        for entry in requestable_list:
            if isinstance(entry, str) and entry.strip():
                aliases.add(entry.strip())
            elif isinstance(entry, dict):
                for key in ("name", "route"):
                    val = entry.get(key)
                    if isinstance(val, str) and val.strip():
                        aliases.add(val.strip())

    status_raw = row.get("status") if "status" in row else router.get("status")
    status = (
        status_raw.strip().lower()
        if isinstance(status_raw, str) and status_raw.strip()
        else None
    )

    surfaces_raw = row.get("surfaces") if "surfaces" in row else router.get("surfaces")
    surfaces: list[str] | None = None
    if isinstance(surfaces_raw, list):
        surfaces = [
            s.strip().lower() for s in surfaces_raw if isinstance(s, str) and s.strip()
        ]

    policy_denial = row.get("policy_denial")
    if policy_denial is None:
        policy_denial = router.get("policy_denial")

    byok_only = bool(row.get("byok_only") or router.get("byok_only"))

    context_window = _parse_int(row.get("context_window"))
    if context_window is None:
        context_window = _parse_int(limits.get("context_window"))

    max_output_tokens = _parse_int(row.get("max_output_tokens"))
    if max_output_tokens is None:
        max_output_tokens = _parse_int(limits.get("max_output_tokens"))

    raw_mods = (
        row.get("input_modalities")
        if "input_modalities" in row
        else caps_modalities.get("input")
    )
    modalities: set[str] | None = None
    if isinstance(raw_mods, list):
        modalities = {
            m.strip().lower() for m in raw_mods if isinstance(m, str) and m.strip()
        }

    pricing_obj = row.get("pricing") if isinstance(row.get("pricing"), dict) else None
    if pricing_obj is None and isinstance(router.get("pricing"), dict):
        pricing_obj = router["pricing"]
    base_rates = _extract_rate_pair(pricing_obj)

    long_threshold = _parse_int(row.get("long_context_token_threshold"))
    if long_threshold is None and isinstance(pricing_obj, dict):
        long_threshold = _parse_int(pricing_obj.get("long_context_token_threshold"))

    long_pricing_obj = (
        row.get("long_context_pricing")
        if isinstance(row.get("long_context_pricing"), dict)
        else None
    )
    if long_pricing_obj is None and isinstance(pricing_obj, dict):
        for key in ("long_context", "long_context_pricing"):
            if isinstance(pricing_obj.get(key), dict):
                long_pricing_obj = pricing_obj[key]
                break
    long_rates = _extract_rate_pair(long_pricing_obj)

    benchmark_scores = (
        row.get("benchmark_scores")
        if isinstance(row.get("benchmark_scores"), dict)
        else {}
    )

    return {
        "id": raw_id or display_id,
        "display_id": display_id,
        "public_model_id": public_id,
        "provider": provider or None,
        "provider_model": str(
            row.get("provider_model") or router.get("provider_model") or ""
        ),
        "aliases": aliases,
        "managed_aliases": managed_aliases,
        "is_managed_alias": is_managed_alias,
        "managed_alias_target": managed_alias_target,
        "status": status,
        "surfaces": surfaces,
        "policy_denial": policy_denial,
        "unrequestable": unrequestable,
        "byok_only": byok_only,
        "context_window": context_window,
        "max_output_tokens": max_output_tokens,
        "modalities": modalities,
        "base_rates": base_rates,
        "cache_rates": _cache_rates(pricing_obj),
        "long_threshold": long_threshold,
        "long_rates": long_rates,
        "long_cache_rates": _cache_rates(long_pricing_obj),
        "benchmark_scores": benchmark_scores,
    }


def _policy_denial_reason(denial: Any) -> str:
    if isinstance(denial, dict):
        detail = denial.get("reason") or denial.get("message") or denial.get("code")
        if isinstance(detail, str) and detail.strip():
            return f"policy denied ({detail.strip()})"
    elif isinstance(denial, str) and denial.strip():
        return f"policy denied ({denial.strip()})"
    return "policy denied"


def _fmt_k(n: int) -> str:
    return f"{n // 1000}k" if n >= 1000 else str(n)


def _format_usd(amount: float, min_decimals: int) -> str:
    """Format a USD amount without rounding small positive costs down to zero."""
    if amount <= 0:
        return f"${0.0:,.{min_decimals}f}"
    if amount >= 10 ** (-min_decimals):
        return f"${amount:,.{min_decimals}f}"
    leading_zeros = -math.floor(math.log10(amount)) - 1
    decimals = max(min_decimals, leading_zeros + 2)
    formatted = f"{amount:.{decimals}f}".rstrip("0").rstrip(".")
    return f"${formatted}"


def _format_score(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return "-"
    if isinstance(value, (int, float)) and math.isfinite(value):
        return f"{value:.1f}" if isinstance(value, float) else str(value)
    return str(value)


def _score(row: dict[str, Any], benchmark: str) -> float | None:
    value = (row.get("benchmark_scores") or {}).get(benchmark)
    if (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    ):
        return value
    return None


def _is_qa(model: dict[str, Any]) -> bool:
    return any("ramp-router-qa--" in model[k] for k in ("display_id", "provider_model"))


def _select_models(
    models: list[dict[str, Any]], requested: set[str]
) -> list[dict[str, Any]]:
    matches = {name: [] for name in sorted(requested)}
    selected = []
    for model in models:
        names = model["aliases"] & requested
        if names:
            selected.append(model)
            for name in names:
                matches[name].append(
                    model["display_id"] + (" (QA)" if _is_qa(model) else "")
                )
    unknown = []
    for name, ids in matches.items():
        if not ids:
            unknown.append(f"unknown model id: {name}")
        elif len(ids) > 1 and ":" not in name:
            eprint(f"{name} expands to: {', '.join(ids)}")
    if unknown:
        raise ValueError("\n".join(unknown))
    return selected


def _exclusion(model_id: str, reasons: list[str]) -> dict[str, str]:
    # Count each row once, without grouping by provider, limit, or policy details.
    primary = reasons[0].partition(" (")[0].partition(":")[0]
    for limit in ("context", "max out"):
        if primary.startswith(limit + " "):
            primary = limit
    return {"id": model_id, "reason": "; ".join(reasons), "primary_reason": primary}


def _price_run(
    model: dict[str, Any], tin: int, tout: int, turns: int, growth: int, cache: bool
) -> dict[str, Any]:
    threshold = model["long_threshold"]
    cost = 0.0
    previous = 0
    uncached = False
    for turn in range(turns):
        current = tin + turn * growth
        long = (
            threshold is not None
            and current > threshold
            and model["long_rates"] is not None
        )
        pin, pout = model["long_rates"] if long else model["base_rates"]
        read, write = model["long_cache_rates"] if long else model["cache_rates"]
        if cache and read:
            # The previous prompt is the cached prefix. Automatic caches bill new
            # tokens at the input rate rather than a separate write rate.
            cost += previous * read + (current - previous) * (write or pin)
        else:
            uncached |= cache
            cost += current * pin
        cost += tout * pout
        previous = current
    per_run = cost / 1_000_000
    return {
        "per_run": per_run,
        "per_request": per_run / turns,
        "input_per_1m": pin,
        "output_per_1m": pout,
        "long_context_tier": f">{_fmt_k(threshold)} tier" if long else None,
        "cache_unavailable": uncached,
    }


def evaluate_models(
    raw_models: list[dict[str, Any]],
    *,
    tin: int,
    tout: int,
    runs: int,
    turns: int = 1,
    growth: int = 0,
    cache: bool = False,
    require_images: bool = False,
    require_pdf: bool = False,
    no_byok: bool = False,
    recommended: set[str] | None = None,
    recommended_inventory_ids: set[str] | None = None,
    dedupe_weights: bool = False,
    sort_by: str | None = None,
    higher_is_better: bool = True,
    min_scores: dict[str, float] | None = None,
    only_models: set[str] | None = None,
    include_aliases: bool = False,
    include_free: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []

    peak_tokens = tin + (turns - 1) * growth + tout
    models = [_normalize_model(row) for row in raw_models]
    if only_models is not None:
        models = _select_models(models, only_models)

    for m in models:
        if (
            recommended_inventory_ids is not None
            and m["id"] not in recommended_inventory_ids
        ):
            continue
        if recommended is not None and not (m["aliases"] & recommended):
            continue
        reasons: list[str] = []
        if m["is_managed_alias"] and only_models is None and not include_aliases:
            target = m["managed_alias_target"]
            reasons.append(
                f"managed alias (-> {target})" if target else "managed alias"
            )
        if m["policy_denial"]:
            reasons.append(_policy_denial_reason(m["policy_denial"]))
        if m["status"] and m["status"] != "active":
            reasons.append(f"status: {m['status']}")
        if m["unrequestable"]:
            reasons.append("unrequestable")
        if _is_qa(m):
            reasons.append("internal QA endpoint")
        if m["surfaces"] is not None and "responses" not in m["surfaces"]:
            reasons.append(f"non-LLM surface ({','.join(m['surfaces'])})")
        elif m["provider"] in ("typesafe", "cloudflare"):
            reasons.append(f"non-LLM provider ({m['provider']})")
        elif m["max_output_tokens"] is not None and m["max_output_tokens"] <= 1:
            reasons.append(f"decision model (max out {m['max_output_tokens']})")
        if m["base_rates"] and not include_free:
            base_in, base_out = m["base_rates"]
            if base_in == 0 and base_out == 0:
                reasons.append("zero pricing (0/0)")
            elif base_out == 0:
                reasons.append("zero output pricing")

        notes: list[str] = []
        if (
            only_models is not None
            and recommended is None
            and recommended_inventory_ids is None
        ):
            notes, reasons = reasons, []
        if m["base_rates"] is None:
            reasons.append("no pricing")
        if no_byok and m["byok_only"]:
            reasons.append("BYOK-only")
        if m["context_window"] is not None and peak_tokens > m["context_window"]:
            reasons.append(f"context {_fmt_k(m['context_window'])}")
        if m["max_output_tokens"] is not None and tout > m["max_output_tokens"]:
            reasons.append(f"max out {_fmt_k(m['max_output_tokens'])}")
        mods = m["modalities"] or set()
        if (require_images and "image" not in mods) or (
            require_pdf and not mods & _FILE_MODALITIES
        ):
            detail = (
                f"modalities [{','.join(sorted(mods))}]"
                if mods
                else "unknown modalities"
            )
            reasons.append(f"files: {detail}")
        for benchmark, minimum in (min_scores or {}).items():
            score = _score(m, benchmark)
            if score is None or score < minimum:
                reasons.append(f"minimum score ({benchmark} >= {minimum:g})")

        if reasons:
            excluded.append(_exclusion(m["display_id"], reasons + notes))
            continue

        price = _price_run(m, tin, tout, turns, growth, cache)
        if price["cache_unavailable"]:
            notes.append("no cache read rate: used regular input pricing")
        eligible.append(
            {
                "id": m["display_id"],
                "raw_id": m["id"],
                "public_model_id": m["public_model_id"],
                "provider": m["provider"],
                "input_modalities": sorted(mods)
                if m["modalities"] is not None
                else None,
                "status": m["status"],
                "notes": notes,
                "long_context_token_threshold": m["long_threshold"],
                **price,
                "job_total": price["per_run"] * runs,
                "byok_only": m["byok_only"],
                "is_managed_alias": m["is_managed_alias"],
                "managed_alias_target": m["managed_alias_target"],
                "managed_aliases": m["managed_aliases"],
                "benchmark_scores": m["benchmark_scores"],
            }
        )

    def sort_key(item: dict[str, Any]) -> tuple:
        score = _score(item, sort_by) if sort_by else None
        rank = (
            (-score if higher_is_better else score) if score is not None else math.inf
        )
        return rank, item["job_total"], item["id"]

    eligible.sort(key=sort_key)
    if recommended is not None or dedupe_weights:
        distinct = []
        seen = set()
        for item in eligible:
            weights = item["public_model_id"]
            # Resolve bare recommendations once, but keep each qualified recommendation.
            qualified = recommended is not None and item["id"] in recommended
            if weights in seen and (dedupe_weights or not qualified):
                excluded.append(_exclusion(item["id"], ["duplicate weights"]))
                continue
            seen.add(weights)
            distinct.append(item)
        eligible = distinct
    return eligible, excluded


def _resolve_benchmark_columns(
    benchmarks_arg: str | None,
    catalog_benchmarks: list[dict[str, Any]],
) -> list[str]:
    if not benchmarks_arg:
        return []
    requested = [b.strip() for b in benchmarks_arg.split(",") if b.strip()]
    if requested == ["featured"]:
        featured = [
            str(b["id"])
            for b in catalog_benchmarks
            if b.get("featured") and b.get("id")
        ]
        if featured:
            return featured
        return [str(b["id"]) for b in catalog_benchmarks if b.get("id")][:5]
    return requested


def load_catalog(catalog_arg: str | None) -> tuple[Any, str]:
    if catalog_arg == "-":
        return _parse_catalog(sys.stdin.read(), "stdin")
    if catalog_arg is not None:
        path = Path(catalog_arg)
        if not path.is_file():
            raise ValueError(f"catalog file not found: {catalog_arg}")
        return _parse_catalog(path.read_text(encoding="utf-8"), str(path))
    if not sys.stdin.isatty():
        raw = sys.stdin.read()
        if raw.strip():
            return _parse_catalog(raw, "stdin")
    fetched = _fetch_via_ramp()
    if fetched is not None:
        return fetched
    fetched = _fetch_via_v1_models()
    if fetched is not None:
        return fetched
    raise ValueError(
        "could not load Router model catalog: pass --catalog <file>, pipe JSON on stdin, "
        "log in with `ramp router account login`, or set RAMP_ROUTER_API_KEY / ROUTER_API_KEY"
    )


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    table = [headers, *rows]
    widths = [max(map(len, column)) for column in zip(*table)]
    for row in table:
        print(
            "  ".join(value.ljust(width) for value, width in zip(row, widths)).rstrip()
        )


def _list_benchmarks(
    benchmarks: list[dict[str, Any]], models: list[dict[str, Any]], as_json: bool
) -> None:
    has_unit = any(
        isinstance(b.get("unit"), str) and b["unit"].strip() for b in benchmarks
    )
    rows = [
        {
            "id": b["id"],
            "name": b.get("name", b["id"]),
            **({"unit": b.get("unit") or ""} if has_unit else {}),
            "higher_is_better": b.get("higher_is_better", True),
            "featured": b.get("featured", False),
            "coverage": sum(_score(model, b["id"]) is not None for model in models),
        }
        for b in benchmarks
        if b.get("id")
    ]
    if as_json:
        print(json.dumps({"benchmarks": rows}, indent=2))
    elif rows:
        _print_table(list(rows[0]), [list(map(str, row.values())) for row in rows])
    else:
        print("No benchmark metadata in this catalog.")


def _min_score(value: str) -> tuple[str, float]:
    name, _, raw = value.partition("=")
    try:
        score = float(raw)
    except ValueError:
        score = math.nan
    if not name.strip() or not math.isfinite(score):
        raise argparse.ArgumentTypeError("expected benchmark_id=number")
    return name.strip(), score


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--in",
        dest="tin",
        help="input tokens on the first turn (e.g. 40k, 200k)",
    )
    parser.add_argument(
        "--out",
        dest="tout",
        help="output tokens per turn, incl. reasoning (e.g. 4k)",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="independent runs in the job (default: 1)",
    )
    parser.add_argument(
        "--turns", type=int, default=1, help="requests per run (default: 1)"
    )
    parser.add_argument(
        "--in-growth",
        default="0",
        help="extra input tokens each turn, including prior output and tools (default: 0)",
    )
    parser.add_argument(
        "--cache",
        action="store_true",
        help="write new input and read the previous prompt from cache within each run",
    )
    parser.add_argument(
        "--models",
        help="comma-separated model ids/aliases to compare (default: all)",
    )
    parser.add_argument(
        "--files",
        action="store_true",
        help="require PDF/file and image input modalities",
    )
    parser.add_argument("--images", action="store_true", help="require image input")
    parser.add_argument("--pdf", action="store_true", help="require PDF/file input")
    parser.add_argument(
        "--recommended",
        action="store_true",
        help="only callable coding agent recommendations",
    )
    parser.add_argument(
        "--dedupe-weights",
        action="store_true",
        help="keep the best ranked provider per public model ID",
    )
    parser.add_argument(
        "--no-byok",
        action="store_true",
        help="exclude BYOK-only models",
    )
    parser.add_argument(
        "--benchmarks",
        help="comma-separated benchmark IDs to show, or 'featured'",
    )
    parser.add_argument(
        "--list-benchmarks",
        action="store_true",
        help="list benchmarks and coverage across catalog rows, then exit",
    )
    parser.add_argument(
        "--sort",
        metavar="ID",
        help="rank by benchmark, best first, missing scores last",
    )
    parser.add_argument(
        "--min-score",
        type=_min_score,
        action="append",
        default=[],
        metavar="ID=N",
        help="require a score of at least N (repeatable)",
    )
    parser.add_argument(
        "--top",
        type=int,
        default=None,
        help=f"max rows to display (default: {DEFAULT_TOP} in table mode unless --models is set; 0 for all)",
    )
    parser.add_argument(
        "--include-aliases",
        action="store_true",
        help="include managed -latest alias rows alongside their targets",
    )
    parser.add_argument(
        "--include-free",
        action="store_true",
        help="include 0/0 or zero-output-priced models",
    )
    parser.add_argument(
        "--catalog",
        help="path to Router catalog JSON file, or '-' for stdin",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="emit machine-readable JSON output",
    )
    args = parser.parse_args(argv)

    if args.runs < 1:
        eprint("--runs must be at least 1")
        return 2
    if args.turns < 1:
        parser.error("--turns must be at least 1")
    if args.top is not None and args.top < 0:
        eprint("--top must be 0 or greater")
        return 2
    if not args.list_benchmarks:
        if args.tin is None or args.tout is None:
            parser.error("--in and --out are required for estimates")
        try:
            tin, tout = tokens(args.tin), tokens(args.tout)
            growth = tokens(args.in_growth)
        except ValueError as exc:
            eprint(f"bad token count: {exc}")
            return 2

    try:
        payload, source = load_catalog(args.catalog)
        raw_models = extract_models(payload)
        catalog_benchmarks = extract_benchmarks(payload)
    except (OSError, ValueError) as exc:
        eprint(str(exc))
        return 2

    if args.list_benchmarks:
        _list_benchmarks(catalog_benchmarks, raw_models, args.as_json)
        return 0

    only_models = None
    if args.models is not None:
        only_models = {m.strip() for m in args.models.split(",") if m.strip()}
        if not only_models:
            parser.error("--models must list at least one model")
    recommended = None
    recommended_inventory_ids = None
    if args.recommended:
        catalog = _unwrap_envelope(payload)
        if (
            isinstance(catalog, dict)
            and "coding_agent_recommended_inventory_ids" in catalog
        ):
            recommended_inventory_ids = set(
                catalog["coding_agent_recommended_inventory_ids"] or []
            )
        elif (
            isinstance(catalog, dict)
            and "coding_agent_recommended_model_ids" in catalog
        ):
            recommended = set(catalog["coding_agent_recommended_model_ids"] or [])
        else:
            parser.error(
                "no coding agent recommendations in this catalog; use ramp router workloads models"
            )

    definitions = {b["id"]: b for b in catalog_benchmarks if b.get("id")}
    min_scores = dict(args.min_score)
    bench_cols = _resolve_benchmark_columns(args.benchmarks, catalog_benchmarks)
    for name in [args.sort, *min_scores]:
        if name is None:
            continue
        if name not in definitions and not any(
            _score(row, name) is not None for row in raw_models
        ):
            parser.error(f"unknown benchmark id: {name} (see --list-benchmarks)")
        if name not in bench_cols:
            bench_cols.append(name)
    try:
        eligible, excluded = evaluate_models(
            raw_models,
            tin=tin,
            tout=tout,
            runs=args.runs,
            turns=args.turns,
            growth=growth,
            cache=args.cache,
            require_images=args.images or args.files,
            require_pdf=args.pdf or args.files,
            no_byok=args.no_byok,
            only_models=only_models,
            include_aliases=args.include_aliases,
            include_free=args.include_free,
            recommended=recommended,
            recommended_inventory_ids=recommended_inventory_ids,
            dedupe_weights=args.dedupe_weights,
            sort_by=args.sort,
            higher_is_better=definitions.get(args.sort, {}).get(
                "higher_is_better", True
            ),
            min_scores=min_scores,
        )
    except ValueError as exc:
        eprint(exc)
        return 2

    if args.as_json:
        json_models = eligible[: args.top] if args.top and args.top > 0 else eligible
        print(
            json.dumps(
                {
                    "source": source,
                    "input_tokens": tin,
                    "output_tokens": tout,
                    "runs": args.runs,
                    "turns": args.turns,
                    "in_growth": growth,
                    "cache": args.cache,
                    "total_eligible": len(eligible),
                    "models": json_models,
                    "excluded": excluded,
                },
                indent=2,
            )
        )
        return 0

    limit = (
        args.top
        if args.top is not None
        else (0 if only_models is not None else DEFAULT_TOP)
    )
    shown = eligible[:limit] if limit > 0 else eligible
    hidden_count = len(eligible) - len(shown)

    inputs = f"{tin:,} in"
    if args.turns > 1:
        inputs += f" (+{growth:,} per turn)"
    print(
        f"Source: {source} | {inputs}, {tout:,} out per turn x {args.turns:,} turns x {args.runs:,} runs"
        + (" | cached prefix" if args.cache else "")
    )
    rows = []
    for item in shown:
        note_parts = list(item["notes"])
        if item["long_context_tier"]:
            note_parts.append(item["long_context_tier"])
        if item["byok_only"]:
            note_parts.append("BYOK-only")
        if item["is_managed_alias"]:
            target = item["managed_alias_target"]
            note_parts.append(f"alias -> {target}" if target else "managed alias")
        if item["managed_aliases"]:
            note_parts.append("aliases: " + ",".join(item["managed_aliases"]))
        modalities = set(item["input_modalities"] or [])
        if modalities & _FILE_MODALITIES:
            modalities = (modalities - _FILE_MODALITIES) | {"pdf"}
        threshold = item["long_context_token_threshold"]
        rows.append(
            [
                item["id"],
                _format_usd(item["per_run"], 4),
                _format_usd(item["job_total"], 2),
                item["provider"] or "-",
                "/".join(sorted(modalities, key=lambda m: (m != "text", m))) or "-",
                f"{threshold:,}" if threshold else "-",
                *[_format_score(_score(item, b)) for b in bench_cols],
                "; ".join(note_parts),
            ]
        )
    unit = "per run" if args.turns > 1 else "per request"
    _print_table(
        [
            "model",
            unit,
            "job total",
            "provider",
            "input",
            "long context >",
            *bench_cols,
            "notes",
        ],
        rows,
    )
    if hidden_count > 0:
        print(f"... and {hidden_count} more eligible models (pass --top 0 to show all)")
    if only_models is not None or limit == 0 or len(excluded) <= 15:
        for item in excluded:
            print(f"excluded {item['id']}: {item['reason']}")
    else:
        summary = Counter(item["primary_reason"] for item in excluded)
        counts = ", ".join(
            f"{count} {reason}" for reason, count in summary.most_common()
        )
        print(
            f"excluded {len(excluded)} models by primary reason ({counts}; pass --top 0 for full list)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
