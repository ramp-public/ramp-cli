#!/usr/bin/env python3
"""Live-probe Router models for image / PDF / text input with tiny generated fixtures.

Usage:
  probe.py --models <model_a>,<model_b> [--tests image,pdf]
           [--reasoning-effort <level>] [--max-output-tokens 2000]

Each probe asks the model to read back a known string (PELICAN 4417 in a PNG, OTTER 9032 in a
one-page text-layer PDF, or OK for text) and passes only if the reply contains it. Costs a few
cents total. This proves the input path works; it does not prove quality on long or scanned PDFs.
Key: RAMP_ROUTER_API_KEY or ROUTER_API_KEY (env or .env.local / .env). Needs curl.
Secrets are never printed or passed on argv.
Exit: 0 all passed, 1 some failed, 2 no key / missing curl / bad args.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "https://api.router.com/v1"
KEY_VARS = ("RAMP_ROUTER_API_KEY", "ROUTER_API_KEY")
IMG_TEXT, PDF_TEXT = "PELICAN 4417", "OTTER 9032"

# 5x7 bitmap font for the characters we need, so no imaging library is required.
FONT = {
    "P": ["1110", "1001", "1001", "1110", "1000", "1000", "1000"],
    "E": ["1111", "1000", "1000", "1110", "1000", "1000", "1111"],
    "L": ["1000", "1000", "1000", "1000", "1000", "1000", "1111"],
    "I": ["111", "010", "010", "010", "010", "010", "111"],
    "C": ["0111", "1000", "1000", "1000", "1000", "1000", "0111"],
    "A": ["0110", "1001", "1001", "1111", "1001", "1001", "1001"],
    "N": ["1001", "1101", "1101", "1011", "1011", "1001", "1001"],
    " ": ["00", "00", "00", "00", "00", "00", "00"],
    "4": ["0010", "0110", "1010", "1111", "0010", "0010", "0010"],
    "1": ["010", "110", "010", "010", "010", "010", "111"],
    "7": ["1111", "0001", "0010", "0100", "0100", "0100", "0100"],
}


def read_env_file(path: Path) -> dict[str, str]:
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


def api_key() -> str | None:
    """Resolve Router API key from process env first, then .env.local / .env."""
    for var in KEY_VARS:
        val = os.environ.get(var)
        if val:
            return val
    for env_name in (".env.local", ".env"):
        vals = read_env_file(Path(env_name))
        for var in KEY_VARS:
            if vals.get(var):
                return vals[var]
    return None


def base_url() -> str:
    url = (os.environ.get("RAMP_ROUTER_BASE_URL") or "").strip() or DEFAULT_BASE_URL
    return url.rstrip("/")


def png(text: str, scale: int = 8) -> bytes:
    cols: list[list[bool]] = []
    for ch in text:
        glyph = FONT[ch]
        for x in range(len(glyph[0])):
            cols.append([glyph[y][x] == "1" for y in range(7)])
        cols.append([False] * 7)
    w, h = (len(cols) + 4) * scale, 11 * scale
    rows: list[bytes] = []
    for y in range(h):
        gy = y // scale - 2
        row = bytearray([0])
        for x in range(w):
            gx = x // scale - 2
            on = 0 <= gy < 7 and 0 <= gx < len(cols) and cols[gx][gy]
            row.append(0 if on else 255)
        rows.append(bytes(row))

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 0, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(b"".join(rows)))
        + chunk(b"IEND", b"")
    )


def pdf(text: str) -> bytes:
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 36 Tf 30 100 Td ({escaped}) Tj ET".encode()
    objs = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 200] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        f"<< /Length {len(stream)} >>\nstream\n".encode() + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offs = b"%PDF-1.4\n", []
    for i, obj in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref_pos = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{n:010d} 00000 n \n".encode() for n in offs)
    return (
        out
        + f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode()
    )


def content(test: str) -> tuple[list[dict[str, Any]], str]:
    if test == "image":
        url = "data:image/png;base64," + base64.b64encode(png(IMG_TEXT)).decode()
        return (
            [
                {"type": "input_image", "image_url": url},
                {
                    "type": "input_text",
                    "text": "What text is in this image? Reply with the text only.",
                },
            ],
            IMG_TEXT,
        )
    if test == "pdf":
        data = "data:application/pdf;base64," + base64.b64encode(pdf(PDF_TEXT)).decode()
        return (
            [
                {"type": "input_file", "filename": "probe.pdf", "file_data": data},
                {
                    "type": "input_text",
                    "text": "What text is in this PDF? Reply with the text only.",
                },
            ],
            PDF_TEXT,
        )
    return [{"type": "input_text", "text": "Reply with exactly: OK"}], "OK"


def _post_response(
    endpoint: str, key: str, body: dict[str, Any]
) -> tuple[str, dict[str, str], str]:
    """Send request via curl with Authorization on stdin (never argv)."""
    with tempfile.TemporaryDirectory() as td:
        req_file = Path(td) / "req.json"
        hdr_file = Path(td) / "hdrs.txt"
        out_file = Path(td) / "resp.json"
        req_file.write_text(json.dumps(body), encoding="utf-8")
        proc = subprocess.run(
            [
                "curl",
                "-sS",
                "-m",
                "180",
                "-D",
                str(hdr_file),
                "-o",
                str(out_file),
                "-w",
                "%{http_code}",
                endpoint,
                "-H",
                "@-",
                "-H",
                "Content-Type: application/json",
                "--data-binary",
                f"@{req_file}",
            ],
            input=f"Authorization: Bearer {key}\n",
            capture_output=True,
            text=True,
        )
        code = proc.stdout.strip() or "000"
        hdrs: dict[str, str] = {}
        if hdr_file.is_file():
            for line in hdr_file.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    hdrs[k.strip().lower()] = v.strip()
        raw = (
            out_file.read_text(encoding="utf-8", errors="replace")
            if out_file.is_file()
            else proc.stderr.strip()
        )
        return code, hdrs, raw


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    ap.add_argument("--models", required=True, help="comma-separated model IDs")
    ap.add_argument(
        "--tests",
        default="image,pdf",
        help="comma-separated tests: image, pdf, text (default: image,pdf)",
    )
    ap.add_argument(
        "--reasoning-effort", help="Responses reasoning effort (default: model default)"
    )
    ap.add_argument(
        "--max-output-tokens",
        type=int,
        default=2000,
        help="output token limit per probe (default: 2000)",
    )
    args = ap.parse_args(argv)
    if args.max_output_tokens < 1:
        ap.error("--max-output-tokens must be at least 1")
    if args.reasoning_effort is not None and not args.reasoning_effort.strip():
        ap.error("--reasoning-effort must be a nonempty level")

    models = [m.strip() for m in args.models.split(",") if m.strip()]
    if not models:
        print("--models must list at least one model", file=sys.stderr)
        return 2
    tests = [t.strip() for t in args.tests.split(",") if t.strip()]
    if not tests or any(t not in ("image", "pdf", "text") for t in tests):
        print("tests must be image, pdf, or text", file=sys.stderr)
        return 2

    key = api_key()
    if not key:
        print(
            "set RAMP_ROUTER_API_KEY or ROUTER_API_KEY (or place it in .env)",
            file=sys.stderr,
        )
        return 2
    if not shutil.which("curl"):
        print("curl not found", file=sys.stderr)
        return 2

    endpoint = f"{base_url()}/responses"
    failed = 0
    for model in models:
        for test in tests:
            parts, want = content(test)
            body = {
                "model": model,
                "input": [{"role": "user", "content": parts}],
                "max_output_tokens": args.max_output_tokens,
            }
            if args.reasoning_effort is not None:
                body["reasoning"] = {"effort": args.reasoning_effort.strip()}
            t0 = time.monotonic()
            code, hdrs, raw = _post_response(endpoint, key, body)
            elapsed = time.monotonic() - t0
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = {}
            txt = "".join(
                c.get("text", "")
                for o in parsed.get("output") or []
                for c in o.get("content") or []
                if c.get("type") == "output_text"
            ).strip()
            err = parsed.get("error")
            ok = want in txt
            failed += not ok
            served_provider = (
                parsed.get("provider") or hdrs.get("x-router-provider") or ""
            )
            served_model = parsed.get("model") or ""
            route_parts = []
            if served_provider:
                route_parts.append(f"provider={served_provider}")
            if served_model and served_model != model:
                route_parts.append(f"served={served_model}")
            route_info = f"  {' '.join(route_parts)}" if route_parts else ""
            detail = (
                txt[:60]
                if txt
                else (err.get("message") if isinstance(err, dict) else err) or raw[:120]
            )
            print(
                f"{'PASS' if ok else 'FAIL'}  elapsed={elapsed:.3f}s (single sample)  "
                f"{model:24} {test:6} http={code}{route_info}  {detail}"
            )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
