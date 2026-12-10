#!/usr/bin/env python3
"""Estimate per-request and per-job cost for Router models from live catalog JSON.

Usage:
  estimate.py --in 200k --out 8k [--runs 500] [--models a,b,c] [--files] [--no-byok]
              [--benchmarks featured|id1,id2] [--top 20] [--include-aliases]
              [--include-free] [--catalog FILE|-] [--json]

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
rows, and reports exclusion reasons. Exit 0 ok, 2 bad args or unreadable catalog.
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
    if proc.returncode != 0 or not proc.stdout.strip():
        return None
    try:
        return json.loads(proc.stdout), "ramp router workloads models"
    except ValueError:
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
        try:
            raw = body_path.read_text(encoding="utf-8", errors="replace")
            return json.loads(raw), f"{base}/models"
        except ValueError:
            return None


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
        "provider_model": str(row.get("provider_model") or ""),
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
        "long_threshold": long_threshold,
        "long_rates": long_rates,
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


def evaluate_models(
    raw_models: list[dict[str, Any]],
    *,
    tin: int,
    tout: int,
    runs: int,
    require_files: bool = False,
    no_byok: bool = False,
    only_models: set[str] | None = None,
    include_aliases: bool = False,
    include_free: bool = False,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    eligible: list[dict[str, Any]] = []
    excluded: list[dict[str, str]] = []

    for row in raw_models:
        m = _normalize_model(row)
        if only_models is not None and not (m["aliases"] & only_models):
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
        if (
            "ramp-router-qa--" in m["display_id"]
            or "ramp-router-qa--" in m["provider_model"]
        ):
            reasons.append("internal QA endpoint")
        if m["surfaces"] is not None and "responses" not in m["surfaces"]:
            reasons.append(f"non-LLM surface ({','.join(m['surfaces'])})")
        elif m["provider"] in ("typesafe", "cloudflare"):
            reasons.append(f"non-LLM provider ({m['provider']})")
        elif m["max_output_tokens"] is not None and m["max_output_tokens"] <= 1:
            reasons.append(f"decision model (max out {m['max_output_tokens']})")
        if no_byok and m["byok_only"]:
            reasons.append("BYOK-only")
        if m["context_window"] is not None and tin + tout > m["context_window"]:
            reasons.append(f"context {_fmt_k(m['context_window'])}")
        if (
            m["max_output_tokens"] is not None
            and m["max_output_tokens"] > 1
            and tout > m["max_output_tokens"]
        ):
            reasons.append(f"max out {_fmt_k(m['max_output_tokens'])}")
        if require_files:
            mods = m["modalities"]
            if mods is None:
                reasons.append("files: unknown modalities")
            else:
                has_image = "image" in mods
                has_file = bool(mods & _FILE_MODALITIES)
                if not (has_image and has_file):
                    mod_desc = ",".join(sorted(mods)) if mods else "none"
                    reasons.append(f"files: modalities [{mod_desc}]")
        if m["base_rates"] is None:
            reasons.append("no pricing")
        elif not include_free:
            base_in, base_out = m["base_rates"]
            if base_in == 0 and base_out == 0:
                reasons.append("zero pricing (0/0)")
            elif base_out == 0:
                reasons.append("zero output pricing")

        if reasons:
            excluded.append({"id": m["display_id"], "reason": ", ".join(reasons)})
            continue

        assert m["base_rates"] is not None
        pin, pout = m["base_rates"]
        tier = ""
        if (
            m["long_threshold"] is not None
            and m["long_rates"] is not None
            and tin > m["long_threshold"]
        ):
            pin, pout = m["long_rates"]
            tier = f">{_fmt_k(m['long_threshold'])} tier"

        per_request = (tin * pin + tout * pout) / 1_000_000
        job_total = per_request * runs
        eligible.append(
            {
                "id": m["display_id"],
                "raw_id": m["id"],
                "public_model_id": m["public_model_id"],
                "provider": m["provider"],
                "per_request": per_request,
                "job_total": job_total,
                "input_per_1m": pin,
                "output_per_1m": pout,
                "long_context_tier": tier or None,
                "byok_only": m["byok_only"],
                "is_managed_alias": m["is_managed_alias"],
                "managed_alias_target": m["managed_alias_target"],
                "managed_aliases": m["managed_aliases"],
                "benchmark_scores": m["benchmark_scores"],
            }
        )

    eligible.sort(key=lambda item: (item["per_request"], item["id"]))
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
        raw = sys.stdin.read()
        if not raw.strip():
            raise ValueError("stdin was empty")
        return json.loads(raw), "stdin"
    if catalog_arg is not None:
        path = Path(catalog_arg)
        if not path.is_file():
            raise ValueError(f"catalog file not found: {catalog_arg}")
        return json.loads(path.read_text(encoding="utf-8")), str(path)
    if not sys.stdin.isatty():
        raw = sys.stdin.read()
        if raw.strip():
            return json.loads(raw), "stdin"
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--in",
        dest="tin",
        required=True,
        help="input tokens per request (e.g. 40k, 200k)",
    )
    parser.add_argument(
        "--out",
        dest="tout",
        required=True,
        help="output tokens per request, incl. reasoning (e.g. 4k)",
    )
    parser.add_argument(
        "--runs",
        type=int,
        default=1,
        help="requests in the job (default: 1)",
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
    if args.top is not None and args.top < 0:
        eprint("--top must be 0 or greater")
        return 2
    try:
        tin, tout = tokens(args.tin), tokens(args.tout)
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

    only_models = (
        {m.strip() for m in args.models.split(",") if m.strip()}
        if args.models
        else None
    )
    eligible, excluded = evaluate_models(
        raw_models,
        tin=tin,
        tout=tout,
        runs=args.runs,
        require_files=args.files,
        no_byok=args.no_byok,
        only_models=only_models,
        include_aliases=args.include_aliases,
        include_free=args.include_free,
    )
    bench_cols = _resolve_benchmark_columns(args.benchmarks, catalog_benchmarks)

    if args.as_json:
        json_models = eligible[: args.top] if args.top and args.top > 0 else eligible
        print(
            json.dumps(
                {
                    "source": source,
                    "input_tokens": tin,
                    "output_tokens": tout,
                    "runs": args.runs,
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

    print(
        f"Source: {source} | {tin:,} in + {tout:,} out per request x {args.runs:,} runs"
    )
    width = max([24, *(len(item["id"]) for item in shown)])
    formatted_rows = [
        (
            item,
            _format_usd(item["per_request"], 4),
            _format_usd(item["job_total"], 2),
            [
                _format_score((item.get("benchmark_scores") or {}).get(b))
                for b in bench_cols
            ],
        )
        for item in shown
    ]
    req_w = max([12, *(len(req) for _, req, _, _ in formatted_rows)])
    tot_w = max([12, *(len(tot) for _, _, tot, _ in formatted_rows)])
    bench_widths = [
        max([len(col), *(len(scores[i]) for _, _, _, scores in formatted_rows)])
        for i, col in enumerate(bench_cols)
    ]
    bench_hdr = (
        "  " + "  ".join(f"{col:>{w}}" for col, w in zip(bench_cols, bench_widths))
        if bench_cols
        else ""
    )
    print(
        f"{'model':{width}} {'per request':>{req_w}} {'job total':>{tot_w}}{bench_hdr}  notes"
    )
    for item, req_str, tot_str, b_scores in formatted_rows:
        note_parts = []
        if item["long_context_tier"]:
            note_parts.append(item["long_context_tier"])
        if item["byok_only"]:
            note_parts.append("BYOK-only")
        if item["is_managed_alias"]:
            target = item["managed_alias_target"]
            note_parts.append(f"alias -> {target}" if target else "managed alias")
        if item["managed_aliases"]:
            note_parts.append("aliases: " + ",".join(item["managed_aliases"]))
        notes = "; ".join(note_parts)
        bench_str = (
            "  " + "  ".join(f"{val:>{w}}" for val, w in zip(b_scores, bench_widths))
            if bench_cols
            else ""
        )
        print(
            f"{item['id']:{width}} {req_str:>{req_w}} {tot_str:>{tot_w}}{bench_str}  {notes}".rstrip()
        )
    if hidden_count > 0:
        print(f"... and {hidden_count} more eligible models (pass --top 0 to show all)")
    if only_models is not None or limit == 0 or len(excluded) <= 15:
        for item in excluded:
            print(f"excluded {item['id']}: {item['reason']}")
    else:
        summary = Counter(item["reason"] for item in excluded)
        top_reasons = ", ".join(
            f"{count} {reason}" for reason, count in summary.most_common(5)
        )
        print(
            f"excluded {len(excluded)} models ({top_reasons}; pass --top 0 or --models <id> for full list)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
