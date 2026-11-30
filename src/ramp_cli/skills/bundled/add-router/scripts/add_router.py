#!/usr/bin/env python3
"""add-router: mechanical helpers for putting an app's LLM calls on Ramp Router.

Subcommands (all stdlib; HTTP goes through curl so corporate TLS inspection works):
  check       preflight: ramp CLI, Router login, key present, env file ignored by git
  scan        find LLM SDKs, call sites, provider keys and base URLs; flag untagged calls
  key-create  create a dedicated Router key and write it straight into an env file
  models      list the model IDs the key can call (GET /v1/models)
  smoke       send one tiny tagged request and print served model, provider, ids, cost

Exit codes: 0 ok, 1 findings / failed check, 2 usage or environment error.
Secrets are never printed: keys are read from the environment or an env file and passed
to curl on stdin.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

BASE_URL = os.environ.get("RAMP_ROUTER_BASE_URL", "https://api.router.com/v1")
DEFAULT_VAR = "RAMP_ROUTER_API_KEY"

# ---------------------------------------------------------------- helpers


def eprint(*a):
    print(*a, file=sys.stderr)


def ramp_bin() -> str | None:
    return shutil.which("ramp") or (
        str(Path.home() / ".local/bin/ramp")
        if (Path.home() / ".local/bin/ramp").exists()
        else None
    )


def read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for line in path.read_text(errors="replace").splitlines():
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


def resolve_key(var: str, env_file: str | None) -> tuple[str | None, str, Path | None]:
    """Project env file first: inside an agent harness the process env may hold the
    harness's own Router key, which is not the app's key.

    Returns the key, where it came from, and the env file that holds it (if one does)."""
    for cand in [env_file] if env_file else [".env.local", ".env"]:
        p = Path(cand)
        v = read_env_file(p).get(var)
        if v:
            return v, f"env file {p}", p
    if os.environ.get(var):
        return (
            os.environ[var],
            "process environment (may be your agent harness's key, not the app's)",
            None,
        )
    return None, "not found", None


def git_ignored(path: Path) -> bool | None:
    """True/False if inside a git repo, None if not a repo."""
    d = path.resolve().parent
    r = subprocess.run(
        ["git", "-C", str(d), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if r.returncode != 0:
        return None
    r = subprocess.run(
        ["git", "-C", str(d), "check-ignore", "-q", str(path.resolve())],
        capture_output=True,
        text=True,
    )
    return r.returncode == 0


def git_tracked(path: Path) -> bool:
    """True if git already tracks the file. An ignore rule does not untrack it."""
    r = subprocess.run(
        [
            "git",
            "-C",
            str(path.resolve().parent),
            "ls-files",
            "--error-unmatch",
            "--",
            str(path.resolve()),
        ],
        capture_output=True,
        text=True,
    )
    return r.returncode == 0


def curl_json(
    method: str,
    path: str,
    key: str,
    body: dict | None = None,
    headers: dict | None = None,
    timeout: int = 120,
):
    """Call Router via curl. Key goes in on stdin (never argv). Returns (status, headers, json|text)."""
    if not shutil.which("curl"):
        raise SystemExit("curl not found")
    with tempfile.TemporaryDirectory() as td:
        hdr_out = Path(td) / "h"
        cmd = [
            "curl",
            "-sS",
            "-X",
            method,
            f"{BASE_URL}{path}",
            "-D",
            str(hdr_out),
            "-o",
            str(Path(td) / "b"),
            "-w",
            "%{http_code}",
            "--max-time",
            str(timeout),
            "-H",
            "@-",
        ]
        stdin = f"Authorization: Bearer {key}\n"
        for k, v in (headers or {}).items():
            stdin += f"{k}: {v}\n"
        if body is not None:
            bf = Path(td) / "req.json"
            bf.write_text(json.dumps(body))
            cmd += ["-H", "Content-Type: application/json", "--data-binary", f"@{bf}"]
        r = subprocess.run(cmd, input=stdin, capture_output=True, text=True)
        if r.returncode != 0:
            raise SystemExit(f"curl failed: {r.stderr.strip()}")
        status = int(r.stdout.strip() or 0)
        hdrs: dict[str, str] = {}
        for line in hdr_out.read_text(errors="replace").splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        raw = (Path(td) / "b").read_text(errors="replace")
        try:
            return status, hdrs, json.loads(raw)
        except json.JSONDecodeError:
            return status, hdrs, raw


def parse_meta(pairs: list[str]) -> dict[str, str]:
    meta = {}
    for p in pairs or []:
        if "=" not in p:
            raise SystemExit(f"--meta expects key=value, got {p!r}")
        k, v = p.split("=", 1)
        meta[k.strip()] = v.strip()
    return meta


META_KEY_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def validate_meta(meta: dict[str, str]) -> list[str]:
    problems = []
    if len(meta) > 16:
        problems.append(f"{len(meta)} keys; keep to 16 or fewer")
    for k, v in meta.items():
        if not META_KEY_RE.match(k):
            problems.append(f"key {k!r}: use lowercase snake_case, <=64 chars, no ':'")
        if not isinstance(v, str):
            problems.append(f"{k}: values must be strings")
        elif len(v) > 512:
            problems.append(f"{k}: value over 512 chars")
    if "user" in meta and not EMAIL_RE.match(meta["user"]):
        problems.append(
            "user must be the person's email address (Token Spend Management)"
        )
    return problems


# ---------------------------------------------------------------- check


def cmd_check(a) -> int:
    ok = True
    rb = ramp_bin()
    if rb:
        v = (
            subprocess.run([rb, "--version"], capture_output=True, text=True)
            .stdout.strip()
            .splitlines()
        )
        print(f"ramp CLI       : {rb} ({v[0] if v else '?'})")
        st = subprocess.run(
            [rb, "--agent", "router", "account", "status"],
            capture_output=True,
            text=True,
        )
        try:
            data = json.loads(st.stdout)
            # --agent wraps results as {"data": [ {...} ]}; older/error output is flat
            if isinstance(data.get("data"), list) and data["data"]:
                data = data["data"][0]
            auth = data.get("authenticated")
            email = (data.get("user") or {}).get("email")
            print(
                f"Router login   : {'ok' if auth else 'NOT logged in'}{f' ({email})' if email else ''}"
            )
            if not auth:
                print(
                    "                 -> run `ramp router account login` (needed for key-create)"
                )
        except json.JSONDecodeError:
            print(
                "Router login   : unknown (could not parse `ramp router account status`)"
            )
    else:
        ok = False
        print(
            "ramp CLI       : MISSING -> curl -fsSL https://agents.ramp.com/install.sh | sh"
        )
    print(f"curl           : {'ok' if shutil.which('curl') else 'MISSING'}")
    key, src, key_file = resolve_key(a.var, a.env_file)
    print(f"router key     : {('found in ' + src) if key else 'not set'} [{a.var}]")
    model = os.environ.get("RAMP_ROUTER_MODEL") or read_env_file(
        Path(a.env_file or ".env")
    ).get("RAMP_ROUTER_MODEL")
    print(f"router model   : {model or 'not set'} [RAMP_ROUTER_MODEL]")
    # The file that holds the key is the one git must not pick up.
    ef = key_file or Path(a.env_file or ".env")
    ig = git_ignored(ef)
    if ig is False and git_tracked(ef):
        ok = False
        print(
            f"git            : {ef} is TRACKED -> `git rm --cached {ef}` and ignore it before writing a key"
        )
    elif ig is False:
        ok = False
        print(
            f"git            : {ef} is NOT gitignored -> add it to .gitignore before writing a key"
        )
    elif ig is True:
        print(f"git            : {ef} is gitignored")
    if key:
        status, _, body = curl_json("GET", "/models", key, timeout=30)
        n = len(body.get("data", [])) if isinstance(body, dict) else 0
        print(
            f"GET /v1/models : HTTP {status}"
            + (f", {n} models" if status == 200 else f" {str(body)[:200]}")
        )
        ok = ok and status == 200
    return 0 if ok else 1


# ---------------------------------------------------------------- scan

SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "env",
    "dist",
    "build",
    ".next",
    "out",
    "__pycache__",
    "vendor",
    "site-packages",
    "coverage",
    ".turbo",
    ".cache",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
    "target",
    ".idea",
    ".vscode",
}
CODE_EXT = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs"}
CONF_GLOBS = (".env", ".toml", ".yaml", ".yml", ".ini", ".cfg", "Dockerfile")

SDK_PATTERNS = [
    (
        "openai",
        re.compile(
            r"from openai import|import openai\b|from ['\"]openai['\"]|require\(['\"]openai['\"]\)"
        ),
    ),
    (
        "anthropic",
        re.compile(r"from anthropic import|import anthropic\b|@anthropic-ai/sdk"),
    ),
    (
        "langchain",
        re.compile(
            r"langchain_openai|langchain_anthropic|@langchain/(openai|anthropic)"
        ),
    ),
    ("vercel-ai-sdk", re.compile(r"from ['\"]ai['\"]|@ai-sdk/")),
    ("litellm", re.compile(r"\bimport litellm\b|from litellm import")),
    ("pydantic-ai", re.compile(r"from pydantic_ai|import pydantic_ai")),
    ("llamaindex", re.compile(r"llama_index\.llms")),
    (
        "google-genai",
        re.compile(
            r"google\.generativeai|from google import genai|@google/(genai|generative-ai)"
        ),
    ),
    ("bedrock", re.compile(r"bedrock-runtime|BedrockRuntime")),
    (
        "other-provider",
        re.compile(
            r"from (mistralai|groq|together|cohere) import|['\"](groq-sdk|@mistralai/mistralai|cohere-ai)['\"]"
        ),
    ),
]
CALL_PATTERNS = [
    ("responses", re.compile(r"\.responses\.(create|stream|parse)\s*\(")),
    (
        "chat.completions",
        re.compile(
            r"\.chat\.completions\.(create|stream|parse)\s*\(|\.beta\.chat\.completions\.parse\s*\("
        ),
    ),
    ("messages", re.compile(r"\.messages\.(create|stream|count_tokens)\s*\(")),
    (
        "ai-sdk",
        re.compile(r"\b(generateText|streamText|generateObject|streamObject)\s*\("),
    ),
    (
        "litellm",
        re.compile(r"\blitellm\.a?completion\s*\(|\ba?completion\s*\(\s*model="),
    ),
    (
        "langchain-model",
        re.compile(r"\b(ChatOpenAI|ChatAnthropic|AzureChatOpenAI)\s*\("),
    ),
    (
        "google-genai",
        re.compile(r"\.generate_content\s*\(|\.models\.generate_content\s*\("),
    ),
    (
        "pydantic-ai-model",
        re.compile(
            r"\b(OpenAIResponsesModel|OpenAIChatModel|OpenAIModel|AnthropicModel)\s*\("
        ),
    ),
]
KEY_VARS = re.compile(
    r"\b(OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|GOOGLE_API_KEY|XAI_API_KEY|"
    r"FIREWORKS_API_KEY|GROQ_API_KEY|MISTRAL_API_KEY|TOGETHER_API_KEY|OPENROUTER_API_KEY|"
    r"AZURE_OPENAI_API_KEY|DEEPSEEK_API_KEY|RAMP_ROUTER_API_KEY)\b"
)
BASE_URLS = re.compile(
    r"(api\.openai\.com|api\.anthropic\.com|openrouter\.ai|generativelanguage\.googleapis\.com|"
    r"api\.fireworks\.ai|api\.groq\.com|api\.x\.ai|api\.together\.xyz|api\.router\.com)"
)
COMMENT_LINE = re.compile(r"^\s*(//|#|/\*|\*)")
TAGGED_CALL = re.compile(r"metadata|router_meta|routerMeta|routerFetch", re.I)
# The client template's AI SDK provider adds the tags in its fetch, so a call
# made with `model: router.responses(...)` carries them without naming them.
# A name alone proves nothing: the scanned code must also define that provider
# with the tags in it.
ROUTER_PROVIDER_MODEL = re.compile(
    r"\bmodel\s*:\s*router\s*(\(|\.(responses|chat|completion|languageModel)\s*\()"
)
ROUTER_PROVIDER_DEF = re.compile(r"\b(?:const|let|var)\s+router\s*=\s*create\w+\s*\(")
ENCLOSING = re.compile(
    r"^\s*(?:async\s+)?def\s+(\w+)|^\s*(?:export\s+)?(?:async\s+)?function\s+(\w+)|"
    r"^\s*(?:export\s+)?const\s+(\w+)\s*=\s*(?:async\s*)?\(|^\s*class\s+(\w+)"
)


def iter_files(root: Path):
    for dp, dns, fns in os.walk(root):
        dns[:] = [
            d
            for d in dns
            if d not in SKIP_DIRS and not d.startswith(".") or d in (".github",)
        ]
        for fn in fns:
            yield Path(dp) / fn


def call_text(text: str, start: int, limit: int = 6000) -> str:
    """Text of a call from its opening paren to the matching close (best effort)."""
    i = text.find("(", start)
    if i < 0:
        return ""
    depth = 0
    for j in range(i, min(len(text), i + limit)):
        c = text[j]
        if c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return text[i : j + 1]
    return text[i : i + limit]


def kebab(name: str) -> str:
    s = re.sub(r"(?<!^)(?=[A-Z])", "-", name).replace("_", "-").lower()
    return re.sub(r"-+", "-", s).strip("-")


def cmd_scan(a) -> int:
    root = Path(a.path).resolve()
    sdks: dict[str, set[str]] = {}
    calls, keys, urls = [], [], []
    tagging_provider = False
    for f in iter_files(root):
        rel = str(f.relative_to(root))
        is_code = f.suffix in CODE_EXT
        is_conf = (
            f.name.startswith(".env") or f.suffix in CONF_GLOBS or f.name in CONF_GLOBS
        )
        if not (is_code or is_conf):
            continue
        try:
            if f.stat().st_size > 2_000_000:
                continue
            text = f.read_text(errors="replace")
        except OSError:
            continue
        lines = text.splitlines()
        for ln, line in enumerate(lines, 1):
            m = KEY_VARS.search(line)
            if m:
                keys.append(
                    {"file": rel, "line": ln, "var": m.group(1)}
                )  # name only, never the value
            m = BASE_URLS.search(line)
            if m:
                urls.append({"file": rel, "line": ln, "host": m.group(1)})
        if not is_code:
            continue
        for name, pat in SDK_PATTERNS:
            if pat.search(text):
                sdks.setdefault(name, set()).add(rel)
        tagging_provider = tagging_provider or any(
            TAGGED_CALL.search(call_text(text, m.start()))
            for m in ROUTER_PROVIDER_DEF.finditer(text)
        )
        for kind, pat in CALL_PATTERNS:
            for m in pat.finditer(text):
                ln = text.count("\n", 0, m.start()) + 1
                if ln <= len(lines) and COMMENT_LINE.match(lines[ln - 1]):
                    continue  # a usage example, not a call
                body = call_text(text, m.start())
                tagged = bool(TAGGED_CALL.search(body))
                via_provider = (
                    kind == "ai-sdk"
                    and not tagged
                    and bool(ROUTER_PROVIDER_MODEL.search(body))
                )
                if kind in ("langchain-model", "pydantic-ai-model") and not tagged:
                    tagged = None  # construction site: tags may be bound per call; check by hand
                enclosing = None
                for back in range(ln - 1, max(-1, ln - 200), -1):
                    em = ENCLOSING.match(lines[back]) if back < len(lines) else None
                    if em:
                        enclosing = next(g for g in em.groups() if g)
                        break
                suggest = kebab(enclosing) if enclosing else kebab(f.stem)
                calls.append(
                    {
                        "file": rel,
                        "line": ln,
                        "kind": kind,
                        "tagged": tagged,
                        "in": enclosing,
                        "suggested_feature": suggest,
                        "via_provider": via_provider,
                    }
                )
    for c in calls:
        # Decided last: the provider may be defined in a file scanned later.
        if c.pop("via_provider") and tagging_provider:
            c["tagged"] = True
    calls.sort(key=lambda c: (c["file"], c["line"]))
    report = {
        "root": str(root),
        "sdks": {k: sorted(v) for k, v in sdks.items()},
        "call_sites": calls,
        "key_refs": keys,
        "base_urls": urls,
    }
    if a.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"# Router scan: {root}\n")
        print(
            "SDKs: "
            + (
                ", ".join(f"{k} ({len(v)} files)" for k, v in report["sdks"].items())
                or "none found"
            )
        )
        print(f"\nLLM call sites: {len(calls)}")
        for c in calls:
            t = {True: "tagged", False: "UNTAGGED", None: "check"}[c["tagged"]]
            print(
                f"  [{t:8}] {c['file']}:{c['line']}  {c['kind']:<17} in {c['in'] or '-'}  -> feature={c['suggested_feature']}"
            )
        prov = [k for k in keys if k["var"] != DEFAULT_VAR]
        print(f"\nProvider key references (remove after migration): {len(prov)}")
        for k in prov[:60]:
            print(f"  {k['file']}:{k['line']}  {k['var']}")
        router_refs = [k for k in keys if k["var"] == DEFAULT_VAR]
        print(f"\n{DEFAULT_VAR} references: {len(router_refs)}")
        print(
            f"\nHard-coded provider base URLs: {len([u for u in urls if u['host'] != 'api.router.com'])}"
        )
        for u in urls[:40]:
            print(f"  {u['file']}:{u['line']}  {u['host']}")
    untagged = [c for c in calls if c["tagged"] is False]
    return (
        1
        if (untagged or (a.strict and any(k["var"] != DEFAULT_VAR for k in keys)))
        else 0
    )


# ---------------------------------------------------------------- key-create

KEY_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
SECRET_HINT = re.compile(
    r"(api_?key|secret|token|plaintext|raw_?key|^key$|^value$)", re.I
)


def find_secret(obj, path=""):
    """Return (path, value) of the most likely secret string in a JSON blob."""
    best = None
    if isinstance(obj, dict):
        for k, v in obj.items():
            p = f"{path}.{k}"
            if (
                isinstance(v, str)
                and SECRET_HINT.search(k)
                and len(v) >= 20
                and " " not in v
            ):
                if not k.lower().endswith("id"):
                    return p, v
            r = find_secret(v, p)
            if r and not best:
                best = r
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            r = find_secret(v, f"{path}[{i}]")
            if r:
                return r
    return best


def redact(obj):
    if isinstance(obj, dict):
        return {k: redact(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [redact(v) for v in obj[:3]]
    if isinstance(obj, str):
        return f"<str len={len(obj)}>"
    return obj


def var_line(var: str) -> re.Pattern:
    """A line of an env file that assigns ``var``."""
    return re.compile(rf"^\s*(export\s+)?{re.escape(var)}\s*=")


def env_file_problem(path: Path, var: str) -> str | None:
    """Why a key could not be written to ``path``, or None when it can be.

    Asked before a key is created: a write that fails afterwards loses the
    key's one-time secret and leaves the key behind.
    """
    if not path.exists():
        if not os.access(path.parent, os.W_OK | os.X_OK):
            return f"its directory {path.parent} is not writable"
        return None
    try:
        text = path.read_text()
    except (OSError, UnicodeError) as exc:
        return f"it cannot be read as text ({exc})"
    if not os.access(path, os.W_OK):
        return "it is not writable"
    folder = Path(os.path.realpath(path)).parent
    if any(var_line(var).match(line) for line in text.splitlines()) and not os.access(
        folder, os.W_OK | os.X_OK
    ):
        # A new line is appended; a line that is already there is replaced
        # through a new file beside this one.
        return f"replacing its {var} line needs a new file in {folder}, which is not writable"
    return None


def gitignore_rule(rel: str) -> str:
    """``rel`` as a .gitignore line that matches exactly that path."""
    rule = re.sub(r"([\\*?\[\]])", r"\\\1", rel.replace(os.sep, "/"))
    return "\\" + rule if rule.startswith(("#", "!")) else rule


def write_env_var(path: Path, var: str, value: str, force: bool) -> str:
    """Set ``var`` in an env file without ever emptying a file that exists.

    Rewriting in place truncates first, so a failed write (a full disk) would
    destroy the settings and secrets already there. A new variable is appended
    instead, which also leaves every existing byte as it was; an existing line
    is replaced through a temporary file.
    """
    if not path.exists():
        # Private from its first byte; key-create made an existing file so
        # before it asked for the key.
        path.touch(mode=0o600)
        os.chmod(path, 0o600)
        path.write_text(f"{var}={value}\n")
        return "added"
    text = path.read_text()
    out, replaced = [], False
    for line in text.splitlines():
        if var_line(var).match(line):
            if not force:
                raise SystemExit(
                    f"{var} already set in {path}; pass --force to replace it"
                )
            out.append(f"{var}={value}")
            replaced = True
        else:
            out.append(line)
    if replaced:
        replace_file(path, "\n".join(out) + "\n")
        return "replaced"
    with path.open("a") as fh:
        fh.write(("" if not text or text.endswith("\n") else "\n") + f"{var}={value}\n")
    return "added"


def replace_file(path: Path, content: str) -> None:
    """Put ``content`` in place of an existing file in one step.

    The new contents are complete on disk before they take the file's name, so
    a failure at any point leaves the file as it was.
    """
    target = Path(os.path.realpath(path))  # keep a symlinked env file a symlink
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, target.stat().st_mode & 0o777)
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def cmd_key_create(a) -> int:
    if not KEY_NAME_RE.match(a.name):
        eprint(
            "--name: 1-32 chars, lowercase letters, digits and '-' (e.g. support-bot-prod)"
        )
        return 2
    rb = ramp_bin()
    if not rb:
        eprint("ramp CLI missing: curl -fsSL https://agents.ramp.com/install.sh | sh")
        return 2
    ef = Path(a.env_file)
    if not ef.parent.is_dir():
        # Also keeps the git checks honest: they run from this directory.
        eprint(f"{ef.parent} does not exist. Create it, or pass another --env-file.")
        return 2
    if ef.exists() and not ef.is_file():
        eprint(f"{ef} is not a regular file. Pass another --env-file.")
        return 2
    ig = git_ignored(ef)
    if ig is False and git_tracked(ef):
        # Ignoring a tracked file does not untrack it: the key would still be
        # staged with the next commit. Refuse before a key is created.
        eprint(
            f"{ef} is tracked by git, so a key written there can be committed. "
            f"Stop tracking it (`git rm --cached {ef}`) and ignore it, or pass another --env-file."
        )
        return 2
    if ig is False:
        if a.add_gitignore:
            gi = (
                Path(
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            str(ef.resolve().parent),
                            "rev-parse",
                            "--show-toplevel",
                        ],
                        capture_output=True,
                        text=True,
                    ).stdout.strip()
                )
                / ".gitignore"
            )
            rule = gitignore_rule(os.path.relpath(ef.resolve(), gi.parent))
            if a.dry_run:
                print(f"would add {rule} to {gi}")
            else:
                with gi.open("a") as fh:
                    fh.write(f"\n{rule}\n")
                print(f"added {rule} to {gi}")
                if git_ignored(ef) is not True:
                    # Checked before a key exists, like every other refusal here.
                    eprint(
                        f"{ef} is still not ignored by git after that rule. "
                        f"Fix {gi}, or pass another --env-file."
                    )
                    return 2
        else:
            eprint(
                f"{ef} is not ignored by git. Add it to .gitignore or pass --add-gitignore."
            )
            return 2
    existing = read_env_file(ef).get(a.var)
    if not a.force and existing:
        eprint(
            f"{a.var} already set in {ef}; pass --force to replace it (the old key stays valid until you lock/revoke it)"
        )
        return 2
    if (
        os.name != "nt"  # Windows has no owner-only mode for chmod to set
        and ef.exists()
        and not a.dry_run
        and ef.stat().st_mode & 0o077
    ):
        # The file is about to hold a secret, so only its owner may read it.
        # Done before a key exists: if the file cannot be made private, no
        # key is created to be written where others can read it.
        try:
            os.chmod(ef, 0o600)
        except OSError as exc:
            eprint(
                f"{ef} is readable by other users and could not be made private: {exc}. "
                "Fix its permissions (chmod 600) or pass another --env-file."
            )
            return 2
        print(f"restricted {ef} to its owner (mode 600)")
    problem = env_file_problem(ef, a.var)
    if problem:
        eprint(
            f"A key cannot be written to {ef}: {problem}. "
            "Fix that, or pass another --env-file."
        )
        return 2
    cmd = [
        rb,
        "--agent",
        "--no-input",
        "router",
        "keys",
        "create",
        "--name",
        a.name,
        "--show-key",
    ]
    if a.routing_profile:
        cmd += ["--routing-profile", a.routing_profile]
    if a.dry_run:
        cmd.append("--dry-run")
    r = subprocess.run(cmd, capture_output=True, text=True)
    if a.dry_run:
        print(r.stdout.strip() or r.stderr.strip())
        return r.returncode
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        data = None
    if isinstance(data, dict) and data.get("error"):
        eprint(f"ramp: {data['error'].get('message', data['error'])}")
        if "login" in json.dumps(data["error"]).lower():
            eprint("-> run `ramp router account login`, then retry")
        return 1
    found = find_secret(data) if data is not None else None
    if not found and data is None:
        toks = re.findall(r"[A-Za-z0-9_\-]{32,}", r.stdout)
        found = ("stdout", toks[0]) if len(toks) == 1 else None
    if not found:
        eprint(
            "Key may have been created, but I couldn't find the secret in the CLI output."
        )
        eprint(
            "Output shape (values redacted):",
            json.dumps(redact(data))[:1500] if data is not None else "<non-JSON>",
        )
        eprint(
            "Check `ramp router keys list`; copy the key from app.router.com/keys into the env file yourself."
        )
        return 1
    path, secret = found
    # An empty `VAR=` placeholder is not a key: fill it in. Refusing here would
    # throw away the one-time secret of a key that now exists.
    key_id = None
    if isinstance(data, dict):
        d = data.get("data", data)
        if isinstance(d, list) and d:
            d = d[0]
        if isinstance(d, dict):
            key_id = d.get("id") or d.get("key_id")
    label = f"Router key '{a.name}'" + (f" (id {key_id})" if key_id else "")
    try:
        how = write_env_var(ef, a.var, secret, a.force or not existing)
    except (OSError, UnicodeError) as exc:
        # The secret is shown once and is gone now. Name the key so it is not
        # left active and forgotten.
        eprint(
            f"{label} was created, but its secret could not be written to {ef}: {exc}"
        )
        eprint(
            "The secret cannot be shown again. Lock or delete that key at "
            "https://app.router.com/keys, fix the file, then run key-create again."
        )
        return 1
    print(f"created {label}")
    print(f"{how} {a.var} in {ef} ({len(secret)} chars; value not shown)")
    print(
        "next: set a spend cap on this key at https://app.router.com/keys, then run `smoke`"
    )
    return 0


# ---------------------------------------------------------------- models / smoke


def need_key(a) -> str:
    key, src, _ = resolve_key(a.var, a.env_file)
    if not key:
        raise SystemExit(
            f"{a.var} not found in the environment or env file; run key-create first"
        )
    # On stderr, so `models --json` stays parseable.
    eprint(f"router key     : {src} [{a.var}]")
    return key


def cmd_models(a) -> int:
    key = need_key(a)
    status, _, body = curl_json("GET", "/models", key, timeout=30)
    if status != 200 or not isinstance(body, dict):
        print(f"HTTP {status}: {str(body)[:2000]}")
        return 1
    data = body.get("data", [])
    if a.json:
        print(json.dumps(data, indent=2))
        return 0
    for m in data:
        rt = m.get("router") or {}
        surf = (
            ",".join(rt.get("surfaces", []))
            if isinstance(rt.get("surfaces"), list)
            else ""
        )
        print(f"{m.get('id'):<45} {m.get('owned_by', ''):<12} {surf}")
    print(
        f"\n{len(data)} models. Put the chosen ID in RAMP_ROUTER_MODEL; never hardcode IDs at call sites."
    )
    return 0


def cmd_smoke(a) -> int:
    key = need_key(a)
    model = (
        a.model
        or os.environ.get("RAMP_ROUTER_MODEL")
        or read_env_file(Path(a.env_file or ".env")).get("RAMP_ROUTER_MODEL")
    )
    if not model:
        raise SystemExit(
            "no model: pass --model or set RAMP_ROUTER_MODEL (see `models`)"
        )
    meta = {"feature": "router-smoke-test", "environment": "development"}
    meta.update(parse_meta(a.meta))
    problems = validate_meta(meta)
    if problems:
        print("metadata problems:\n  " + "\n  ".join(problems))
        return 2
    rid = f"smoke-{uuid.uuid4().hex[:12]}"
    body = {
        "model": model,
        "input": "Reply with exactly one word: pong.",
        "max_output_tokens": a.max_tokens,
        "metadata": meta,
    }
    if a.workload:
        body["workload_slug"] = a.workload
    t0 = time.time()
    status, hdrs, resp = curl_json(
        "POST", "/responses", key, body, {"X-Request-Id": rid}
    )
    dt = time.time() - t0
    print(f"HTTP {status} in {dt:.1f}s")
    print(f"x-request-id : {hdrs.get('x-request-id')}")
    print(f"x-trace-id   : {hdrs.get('x-trace-id')}")
    if status != 200 or not isinstance(resp, dict):
        print(
            json.dumps(resp, indent=2)[:2000]
            if isinstance(resp, dict)
            else str(resp)[:2000]
        )
        return 1
    text = resp.get("output_text")
    if not text:
        parts = [
            c.get("text", "")
            for o in resp.get("output", [])
            if isinstance(o, dict)
            for c in (o.get("content") or [])
            if isinstance(c, dict)
        ]
        text = "".join(parts)
    usage = resp.get("usage") or {}
    print(
        f"served model : {resp.get('model')}  provider: {resp.get('provider') or hdrs.get('x-router-provider')}"
    )
    print(
        f"tokens       : in {usage.get('input_tokens')} / out {usage.get('output_tokens')}  cost: {usage.get('cost', 'n/a')} USD"
    )
    print(f"output       : {text!r}")
    print(f"metadata sent: {json.dumps(meta)}")
    print(
        f"verify       : open https://app.router.com/logs, find {hdrs.get('x-request-id')}, check 'Request metadata'"
    )
    return 0


# ---------------------------------------------------------------- main


def main() -> int:
    ap = argparse.ArgumentParser(
        prog="add_router.py", description="Put an app's LLM calls on Ramp Router."
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    def keyopts(p):
        p.add_argument(
            "--var", default=DEFAULT_VAR, help="env var holding the Router key"
        )
        p.add_argument(
            "--env-file",
            default=None,
            help="env file to read (default .env, .env.local)",
        )

    p = sub.add_parser("check", help="preflight checks")
    keyopts(p)
    p = sub.add_parser("scan", help="inventory LLM call sites and provider keys")
    p.add_argument("path", nargs="?", default=".")
    p.add_argument("--json", action="store_true")
    p.add_argument(
        "--strict", action="store_true", help="also fail while provider keys remain"
    )
    p = sub.add_parser(
        "key-create", help="create a dedicated Router key into an env file"
    )
    p.add_argument("--name", required=True, help="<app>-<env>, 1-32 chars")
    p.add_argument("--env-file", default=".env")
    p.add_argument("--var", default=DEFAULT_VAR)
    p.add_argument("--routing-profile", help="routing profile (workload) name or ID")
    p.add_argument("--add-gitignore", action="store_true")
    p.add_argument("--force", action="store_true", help="replace an existing value")
    p.add_argument("--dry-run", action="store_true")
    p = sub.add_parser("models", help="list callable model IDs")
    keyopts(p)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("smoke", help="one tagged test request")
    keyopts(p)
    p.add_argument("--model")
    p.add_argument("--meta", action="append", default=[], help="key=value (repeatable)")
    p.add_argument("--workload", help="workload_slug to apply")
    p.add_argument("--max-tokens", type=int, default=32)

    a = ap.parse_args()
    return {
        "check": cmd_check,
        "scan": cmd_scan,
        "key-create": cmd_key_create,
        "models": cmd_models,
        "smoke": cmd_smoke,
    }[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
