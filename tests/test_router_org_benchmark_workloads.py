"""Regression and E2E tests for Router's benchmark-routed org/* aliases.

Covers the 4 pre-configured org-wide benchmark aliases (org/writing,
org/research, org/building, org/design) ordered ahead of existing org-level
Switchyard configs, the 4 new benchmarks (Elo and %, featured ramp_swebench_v2),
harness config generation against a real local HTTP mock Router, Cursor list
reordering on refresh, harness model pickers, Switchyard push safety,
workloads CLI/snapshot pass-through, TUI BenchmarkFields, and choose-model
estimate.py.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import subprocess
import sys
import threading
import tomllib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from click.testing import CliRunner
from textual.app import App
from textual.widgets import Select

from ramp_cli import admin_defaults, claude_cowork
from ramp_cli.client.router_user import RouterUserClient
from ramp_cli.commands import antigravity, cursor, router, router_user
from ramp_cli.main import cli
from ramp_cli.router_ui import harness as harness_mod
from ramp_cli.router_ui.benchmarks import BenchmarkFields
from ramp_cli.router_ui.service import RouterService
from ramp_cli.specs import SKILLS_DIR

BENCHMARK_ALIASES = (
    ("org/writing", "Writing", "writing", "arena_creative_writing", 1_700_000_010),
    ("org/research", "Research", "research", "hle_diamond", 1_700_000_020),
    ("org/building", "Building", "building", "ramp_swebench_v2", 1_700_000_030),
    ("org/design", "Design", "design", "designarena_agentic_design", 1_700_000_040),
)
SWITCHYARD_ALIASES = (
    ("org/coding-openai", "Coding OpenAI", "openai", 1_760_000_100),
    ("org/coding-anthropic", "Coding Anthropic", "anthropic", 1_760_000_200),
    ("org/frontier-switchyard", "Frontier Switchyard", None, 1_760_000_300),
)
ORG_ORDER = [
    *[slug for slug, *_ in BENCHMARK_ALIASES],
    *[slug for slug, *_ in SWITCHYARD_ALIASES],
]
NEW_BENCHMARKS = [
    {
        "id": "arena_creative_writing",
        "name": "Arena Creative Writing",
        "description": "Human preference Elo on creative writing prompts.",
        "unit": "Elo",
        "higher_is_better": True,
        "featured": False,
    },
    {
        "id": "hle_diamond",
        "name": "HLE Diamond (Scale)",
        "description": "Hard academic reasoning across disciplines.",
        "unit": "%",
        "higher_is_better": True,
        "featured": False,
    },
    {
        "id": "ramp_swebench_v2",
        "name": "Ramp SWE-bench v2",
        "description": "Real-world engineering tasks evaluated by Ramp.",
        "unit": "%",
        "higher_is_better": True,
        "featured": True,
    },
    {
        "id": "designarena_agentic_design",
        "name": "DesignArena Agentic Design",
        "description": "Human preference Elo on agentic UI/UX design.",
        "unit": "Elo",
        "higher_is_better": True,
        "featured": False,
    },
]
ESTIMATE = SKILLS_DIR / "bundled" / "choose-model" / "scripts" / "estimate.py"
API_KEY = "sk-router-e2e-secret-0123456789abcdef"


def _claude_code_id(request_name: str) -> str:
    digest = hashlib.sha256(request_name.encode()).hexdigest()[:6]
    slug = request_name.replace("/", "-")
    return f"claude-router-{slug}-{digest}"


def _claude_cowork_id(request_name: str) -> str:
    digest = hashlib.sha256(request_name.encode()).hexdigest()[:16]
    return f"claude-router-model-{digest}"


def _cursor_id(request_name: str) -> str:
    return request_name if request_name.startswith("org/") else f"ramp-{request_name}"


def _openai_row(
    model_id: str,
    *,
    request_name: str | None = None,
    display_name: str | None = None,
    order: int,
    created: int,
    owned_by: str = "router",
    efforts: tuple[str, ...] = ("medium", "high"),
    extra_router: dict | None = None,
) -> dict:
    req = request_name or model_id
    return {
        "id": model_id,
        "object": "model",
        "owned_by": owned_by,
        "created": created,
        "router": {
            "schema_version": 1,
            "request_name": req,
            "provider_model": req,
            "display_name": display_name or req,
            "provider_display_name": "Ramp Router"
            if owned_by == "router"
            else owned_by,
            "description": f"Served model {req}",
            "listing": {"order": order},
            "limits": {"context_window": 200_000, "max_output_tokens": 32_000},
            "capabilities": {
                "modalities": {"input": ["text", "image"], "output": ["text"]},
                "tools": {"supported": True},
                "reasoning": {
                    "efforts": [{"value": e, "description": e} for e in efforts],
                    "default_effort": efforts[0] if efforts else "",
                },
            },
            "pricing": {"input": "3", "output": "15", "cache_read_input": "0.3"},
            "status": "active",
            **(extra_router or {}),
        },
    }


def _company_workloads_payload() -> list[dict]:
    rows: list[dict] = []
    for idx, (model, name, template_id, bench_id, _created) in enumerate(
        BENCHMARK_ALIASES, start=1
    ):
        rows.append(
            {
                "id": f"cw-bench-{idx}",
                "name": name,
                "slug": model.removeprefix("org/"),
                "model": model,
                "harness_strategy": "benchmark",
                "ramp_template_id": template_id,
                "benchmarks": [{"benchmark_id": bench_id, "weight": 100}],
                "cost_efficient_routing_enabled": False,
                "provider_routing_preference": None,
                "switchyard_settings": {
                    "efficient_model": None,
                    "capable_model": None,
                    "effort": None,
                },
                "auto_routing_enabled": None,
                "auto_routing_settings": None,
                "candidate_models": None,
                "version": 1,
            }
        )
    for idx, (model, name, template_id, _created) in enumerate(
        SWITCHYARD_ALIASES, start=1
    ):
        rows.append(
            {
                "id": f"cw-sy-{idx}",
                "name": name,
                "slug": model.removeprefix("org/"),
                "model": model,
                "harness_strategy": "switchyard",
                "ramp_template_id": template_id,
                "benchmarks": None,
                "cost_efficient_routing_enabled": True,
                "provider_routing_preference": "favor_cost",
                "switchyard_settings": {
                    "efficient_model": "openai:gpt-5-mini",
                    "capable_model": "openai:gpt-6.1-sol",
                    "effort": None,
                },
                "auto_routing_enabled": None,
                "auto_routing_settings": None,
                "candidate_models": None,
                "version": 1,
            }
        )
    return rows


class _MockRouterServer:
    """Real local HTTP server mimicking Router's views with org/* benchmark aliases."""

    def __init__(self) -> None:
        self.cursor_prepend_benchmark_aliases = True
        self.include_fixed_switchyard = False
        self.switchyard_offered = False
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def _send_json(self, body: dict, status: int = 200) -> None:
                raw = json.dumps(body).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self) -> None:
                parsed = urlsplit(self.path)
                headers = {k.lower(): v for k, v in self.headers.items()}
                server_ref.requests.append(("GET", parsed.path, headers))

                if parsed.path == "/v1/models":
                    client = headers.get("x-gateway-client", "")
                    view = headers.get("x-gateway-model-view", "all")
                    self._send_json(server_ref.models_response(client, view))
                    return
                if parsed.path == "/self-service/coding-agent-settings":
                    self._send_json(
                        {
                            "harnesses": {},
                            "fallback_models": {"default": "gpt-6.1-sol"},
                            "switchyard_offered": server_ref.switchyard_offered,
                        }
                    )
                    return
                if parsed.path == "/v1/client/coding-routing":
                    options = [
                        {
                            "kind": "company_workload",
                            "id": row["id"],
                            "name": row["name"],
                            "model": row["model"],
                            "harness_strategy": row["harness_strategy"],
                            "ramp_template_id": row["ramp_template_id"],
                        }
                        for row in _company_workloads_payload()
                    ]
                    self._send_json(
                        {
                            "object": "coding_routing",
                            "active": {"kind": "global_settings"},
                            "options": options,
                        }
                    )
                    return
                self._send_json({"error": "not_found"}, status=404)

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.origin = f"http://127.0.0.1:{self.port}"
        self.base_url = f"{self.origin}/v1"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    def _base_entries(self, *, include_benchmark_aliases: bool = True) -> list[tuple]:
        entries: list[tuple] = []
        if include_benchmark_aliases:
            for slug, label, _tpl, _bench, created in BENCHMARK_ALIASES:
                entries.append((slug, label, created, "router", True))
        for slug, label, _tpl, created in SWITCHYARD_ALIASES:
            entries.append((slug, label, created, "router", True))
        if self.include_fixed_switchyard:
            entries.append(("switchyard", "Switchyard", 1_760_000_050, "router", True))
        # Concrete recommended models with NEWER created timestamps than org/* aliases.
        entries.extend(
            [
                ("gpt-6.1-sol", "GPT-6.1 Sol", 1_780_000_200, "openai", True),
                (
                    "claude-opus-4-6",
                    "Claude Opus 4.6",
                    1_780_000_300,
                    "anthropic",
                    True,
                ),
                (
                    "claude-sonnet-4-6",
                    "Claude Sonnet 4.6",
                    1_780_000_100,
                    "anthropic",
                    True,
                ),
                ("gemini-4-flash", "Gemini 4 Flash", 1_780_000_050, "google", True),
            ]
        )
        # 35 extra non-compact models to exceed Antigravity's 32-slot pool.
        for i in range(35):
            entries.append(
                (
                    f"extra-model-{i:02d}",
                    f"Extra Model {i:02d}",
                    1_770_000_000 + i,
                    "openai",
                    False,
                )
            )
        return entries

    def models_response(self, client: str, view: str) -> dict:
        compact = view == "compact"
        if client == "codex":
            models = []
            for idx, (slug, label, _created, _owner, _rec) in enumerate(
                self._base_entries()
            ):
                models.append(
                    {
                        "slug": slug,
                        "display_name": label,
                        "visibility": "list",
                        "priority": idx,
                        "context_window": 200_000,
                        "base_instructions": "Follow instructions.",
                        "supported_reasoning_levels": [
                            {"effort": "medium", "description": "Balanced"}
                        ],
                    }
                )
            return {"models": models}

        if client == "cursor":
            entries = self._base_entries(
                include_benchmark_aliases=self.cursor_prepend_benchmark_aliases
            )
            data = []
            for idx, (slug, label, created, owner, rec) in enumerate(entries):
                if compact and not rec:
                    continue
                cid = _cursor_id(slug)
                data.append(
                    _openai_row(
                        cid,
                        request_name=slug,
                        display_name=label,
                        order=idx,
                        created=created,
                        owned_by=owner,
                        extra_router={
                            "cursor": {
                                "base_model": slug,
                                "reasoning_effort": "",
                                "variant_of": "",
                                "recommended": rec,
                                "recommended_effort": False,
                            }
                        },
                    )
                )
            return {"object": "list", "data": data}

        if client == "claude-code":
            data = []
            order = 0
            for slug, label, created, owner, rec in self._base_entries():
                if compact and not rec:
                    continue
                if slug.startswith("org/"):
                    cid = _claude_code_id(slug)
                elif owner == "anthropic":
                    cid = slug
                elif slug == "switchyard":
                    cid = _claude_code_id(slug)
                else:
                    continue
                data.append(
                    _openai_row(
                        cid,
                        request_name=slug,
                        display_name=label,
                        order=order,
                        created=created,
                        owned_by=owner,
                    )
                )
                order += 1
            return {"object": "list", "data": data}

        if client == "claude-cowork":
            data = []
            order = 0
            for slug, label, created, owner, rec in self._base_entries():
                if slug.startswith("org/"):
                    cid = _claude_cowork_id(slug)
                elif owner == "anthropic":
                    cid = slug
                else:
                    continue
                data.append(
                    _openai_row(
                        cid,
                        request_name=slug,
                        display_name=label,
                        order=order,
                        created=created,
                        owned_by=owner,
                    )
                )
                order += 1
            return {"object": "list", "data": data}

        # Standard OpenAI / OpenCode / Pi / Antigravity view.
        data = []
        order = 0
        for slug, label, created, owner, rec in self._base_entries():
            if compact and not rec:
                continue
            data.append(
                _openai_row(
                    slug,
                    request_name=slug,
                    display_name=label,
                    order=order,
                    created=created,
                    owned_by=owner,
                )
            )
            order += 1
        return {"object": "list", "data": data}


@pytest.fixture
def mock_router():
    server = _MockRouterServer()
    try:
        yield server
    finally:
        server.close()


def _seed_cursor_db(user_dir: Path, ai_settings: dict) -> Path:
    db_path = user_dir / "globalStorage" / "state.vscdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path) as conn:
        conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
        conn.execute(
            "INSERT INTO ItemTable VALUES (?, ?)",
            (cursor._SETTINGS_KEY, json.dumps({"aiSettings": ai_settings})),
        )
    return db_path


def _read_cursor_lists(db_path: Path) -> tuple[list[str], list[str]]:
    with sqlite3.connect(db_path) as conn:
        raw = conn.execute(
            "SELECT value FROM ItemTable WHERE key = ?", (cursor._SETTINGS_KEY,)
        ).fetchone()[0]
    ai = json.loads(raw)["aiSettings"]
    return ai.get("userAddedModels", []), ai.get("modelOverrideEnabled", [])


def test_e2e_cli_harnesses_against_local_mock_router(
    tmp_path, monkeypatch, mock_router
):
    """Drive real ramp router CLI commands against a local HTTP mock Router."""
    claude_dir = tmp_path / "claude"
    codex_dir = tmp_path / "codex"
    opencode_cfg = tmp_path / "opencode" / "opencode.json"
    pi_dir = tmp_path / "pi"
    gemini_dir = tmp_path / "gemini"
    app_support = tmp_path / "antigravity-support"

    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))
    monkeypatch.setenv("CODEX_HOME", str(codex_dir))
    monkeypatch.setenv("OPENCODE_CONFIG", str(opencode_cfg))
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(pi_dir))
    monkeypatch.setenv(antigravity.GEMINI_DIR_ENV, str(gemini_dir))
    monkeypatch.setenv(antigravity.APP_SUPPORT_ENV, str(app_support))
    monkeypatch.setattr(
        router, "_require_truthful_claude_code_model_names", lambda: None
    )
    monkeypatch.setattr(router, "_claude_code_supports_model_picker", lambda: True)
    monkeypatch.setattr(router, "_install_claude_code_statusline", lambda *a, **k: None)
    monkeypatch.setattr(router, "_install_codex_cost_hook", lambda *a, **k: None)
    monkeypatch.setattr(router, "session_sync_hook_command", lambda *a, **k: None)
    monkeypatch.setattr(router, "_scrub_stale_fable_verdict", lambda: None)
    monkeypatch.setattr(
        router.claude_code_default, "builtin_default_model", lambda *a: None
    )
    monkeypatch.setattr(router.codex_default, "builtin_default_model", lambda *a: None)
    monkeypatch.setattr(router.claude_code_ultracode_mod, "install", lambda *a: None)
    monkeypatch.setattr(antigravity, "is_running", lambda: False)
    monkeypatch.setattr(router, "_statusline_origin", lambda _base: mock_router.origin)
    monkeypatch.setattr(router, "_router_key_origin", lambda _base: mock_router.origin)
    admin_defaults.clear_cache()

    runner = CliRunner()

    # 1. Claude Code (compact & all)
    for view in ("compact", "all"):
        res = runner.invoke(
            cli,
            [
                "--agent",
                "router",
                "configure",
                "claude-code",
                "--base-url",
                mock_router.base_url,
                "--api-key",
                API_KEY,
                "--claude-models",
                view,
                "--no-input",
            ],
        )
        assert res.exit_code == 0, res.output
        settings = json.loads((claude_dir / "settings.json").read_text())
        picker_ids = [opt["model"] for opt in settings["modelPicker"]["options"]]
        expected_org_cc = [_claude_code_id(slug) for slug in ORG_ORDER]
        assert picker_ids[: len(expected_org_cc)] == expected_org_cc
        # Default model falls back to Claude Opus, NOT org/writing.
        assert settings["model"] == "claude-opus-4-6"

    # `ramp router configure models claude-code` keeps org/* in Router's order ahead of concrete models.
    cc_models_res = runner.invoke(
        cli, ["--agent", "router", "configure", "models", "claude-code"]
    )
    assert cc_models_res.exit_code == 0, cc_models_res.output
    cc_listed = [m["id"] for m in json.loads(cc_models_res.output)["data"][0]["models"]]
    assert cc_listed[: len(ORG_ORDER)] == [_claude_code_id(slug) for slug in ORG_ORDER]
    # Concrete models after org/* still sort newest-first.
    assert cc_listed[len(ORG_ORDER) :] == ["claude-opus-4-6", "claude-sonnet-4-6"]

    # 2. Codex (compact & all)
    for view in ("compact", "all"):
        res = runner.invoke(
            cli,
            [
                "--agent",
                "router",
                "configure",
                "codex",
                "--base-url",
                mock_router.base_url,
                "--api-key",
                API_KEY,
                "--codex-models",
                view,
                "--no-input",
            ],
        )
        assert res.exit_code == 0, res.output
        cfg = tomllib.loads((codex_dir / "config.toml").read_text())
        assert cfg["model"] == "gpt-6.1-sol"
        catalog = json.loads((codex_dir / "ramp-router-models.json").read_text())
        visible = sorted(
            (m for m in catalog["models"] if m.get("visibility", "list") == "list"),
            key=lambda m: m["priority"],
        )
        assert [m["slug"] for m in visible[: len(ORG_ORDER)]] == ORG_ORDER

    codex_models_res = runner.invoke(
        cli, ["--agent", "router", "configure", "models", "codex"]
    )
    assert codex_models_res.exit_code == 0, codex_models_res.output
    codex_listed = [
        m["id"] for m in json.loads(codex_models_res.output)["data"][0]["models"]
    ]
    assert codex_listed[: len(ORG_ORDER)] == ORG_ORDER

    # 3. OpenCode & Pi
    for client in ("opencode", "pi"):
        res = runner.invoke(
            cli,
            [
                "--agent",
                "router",
                "configure",
                client,
                "--base-url",
                mock_router.base_url,
                "--api-key",
                API_KEY,
                "--no-input",
            ],
        )
        assert res.exit_code == 0, res.output
        models_res = runner.invoke(
            cli, ["--agent", "router", "configure", "models", client]
        )
        assert models_res.exit_code == 0, models_res.output
        data = json.loads(models_res.output)["data"][0]
        assert data["default_model"] == "gpt-6.1-sol"
        listed_ids = [m["id"] for m in data["models"]]
        assert listed_ids[: len(ORG_ORDER)] == ORG_ORDER

    # 4. Antigravity (compact & all with >32 models total)
    for view in ("compact", "all"):
        res = runner.invoke(
            cli,
            [
                "--agent",
                "router",
                "configure",
                "antigravity",
                "--base-url",
                mock_router.base_url,
                "--api-key",
                API_KEY,
                "--antigravity-models",
                view,
                "--no-input",
            ],
        )
        assert res.exit_code == 0, res.output
        ag_cfg = json.loads(antigravity.config_path().read_text())
        ag_ids = [entry["modelId"] for entry in ag_cfg["models"]["list"]]
        # All 4 benchmark aliases lead ahead of existing Switchyard configs and fit well inside 32 slots.
        assert ag_ids[: len(ORG_ORDER)] == ORG_ORDER
        assert ag_cfg["models"]["defaultModelId"] == "gpt-6.1-sol"
        if view == "all":
            assert len(ag_ids) > antigravity.CUSTOM_PLACEHOLDER_LIMIT

    ag_models_res = runner.invoke(
        cli, ["--agent", "router", "configure", "models", "antigravity"]
    )
    assert ag_models_res.exit_code == 0, ag_models_res.output
    ag_listed = [m["id"] for m in json.loads(ag_models_res.output)["data"][0]["models"]]
    assert ag_listed[: len(ORG_ORDER)] == ORG_ORDER

    # 5. `ramp router keys workloads --harness codex` preserves Router's org/* order.
    kw_res = runner.invoke(
        cli, ["--agent", "router", "keys", "workloads", "--harness", "codex"]
    )
    assert kw_res.exit_code == 0, kw_res.output
    kw_options = json.loads(kw_res.output)["data"][0]["options"]
    assert [opt["model"] for opt in kw_options] == ORG_ORDER
    assert [opt["harness_strategy"] for opt in kw_options[:4]] == ["benchmark"] * 4
    assert [opt["ramp_template_id"] for opt in kw_options[:4]] == [
        "writing",
        "research",
        "building",
        "design",
    ]


def test_cursor_fresh_and_refresh_keep_org_benchmark_aliases_before_switchyard(
    tmp_path, monkeypatch, mock_router
):
    """Cursor orders org/writing..org/design before Switchyard on both fresh setup and refresh."""
    user_dir = tmp_path / "cursor-user"
    db_path = _seed_cursor_db(user_dir, {"userAddedModels": ["mine"]})
    monkeypatch.setattr(cursor, "user_dir", lambda: user_dir)
    monkeypatch.setattr(cursor, "is_running", lambda: False)
    monkeypatch.setattr(cursor, "running_pids", lambda: [])
    monkeypatch.setattr(cursor, "encrypt_with_cursor", lambda _key, prompt=True: b"enc")
    monkeypatch.setattr(router, "_cursor_writes_supported", lambda: True)
    monkeypatch.setattr(router, "_statusline_origin", lambda _base: mock_router.origin)
    monkeypatch.setattr(router, "_router_key_origin", lambda _base: mock_router.origin)
    admin_defaults.clear_cache()

    # Step 1: Initial setup BEFORE Router exposes the 4 new benchmark aliases.
    mock_router.cursor_prepend_benchmark_aliases = False
    plan_before = router._plan_cursor_models(
        API_KEY,
        mock_router.base_url,
        router._CursorOptions(models_view="compact", efforts="off"),
        writes=True,
    )
    cursor.configure(
        API_KEY,
        mock_router.base_url,
        plan_before.names,
        model_scope=plan_before.scope.to_json(),
    )
    added_before, enabled_before = _read_cursor_lists(db_path)
    assert added_before[0] == "mine"
    assert added_before[1:4] == [slug for slug, *_ in SWITCHYARD_ALIASES]

    # Step 2: Router rolls out org/writing, org/research, org/building, org/design ahead of Switchyard.
    mock_router.cursor_prepend_benchmark_aliases = True
    plan_after = router._plan_cursor_models(
        API_KEY,
        mock_router.base_url,
        router._CursorOptions(models_view="compact", efforts="off"),
        writes=True,
    )
    # Suggested model stays ramp-gpt-6.1-sol, NOT org/writing.
    assert (
        router._cursor_suggested_model(plan_after, router_fallback="gpt-6.1-sol")
        == "ramp-gpt-6.1-sol"
    )
    result = cursor.apply_model_list(
        mock_router.base_url,
        plan_after.names,
        model_scope=plan_after.scope.to_json(),
        expected_scope=plan_before.scope.to_json(),
    )
    assert result["changed"] is True
    added_after, enabled_after = _read_cursor_lists(db_path)
    assert added_after[0] == "mine"
    assert added_after[1 : 1 + len(ORG_ORDER)] == ORG_ORDER
    assert enabled_after[: len(ORG_ORDER)] == ORG_ORDER

    # Idempotent when nothing changed.
    again = cursor.apply_model_list(
        mock_router.base_url,
        plan_after.names,
        model_scope=plan_after.scope.to_json(),
        expected_scope=plan_after.scope.to_json(),
    )
    assert again["changed"] is False

    # Pure reorder (same set of models, different order) is also detected and applied.
    reordered_names = [plan_after.names[1], plan_after.names[0], *plan_after.names[2:]]
    reordered = cursor.apply_model_list(
        mock_router.base_url,
        reordered_names,
        model_scope=plan_after.scope.to_json(),
        expected_scope=plan_after.scope.to_json(),
    )
    assert reordered["changed"] is True
    assert _read_cursor_lists(db_path)[0][1:3] == reordered_names[:2]


def test_cursor_reorder_keeps_interleaved_user_model_in_place(tmp_path, monkeypatch):
    """Interleaved user-owned models stay at their exact index across no-op, reorder, and prepend."""
    user_dir = tmp_path / "cursor-user"
    db_path = _seed_cursor_db(
        user_dir, {"userAddedModels": [], "modelOverrideEnabled": []}
    )
    monkeypatch.setattr(cursor, "user_dir", lambda: user_dir)
    monkeypatch.setattr(cursor, "is_running", lambda: False)
    monkeypatch.setattr(cursor, "running_pids", lambda: [])
    monkeypatch.setattr(cursor, "encrypt_with_cursor", lambda _key, prompt=True: b"enc")

    base_url = "https://router.example.test/v1"
    scope = {"view": "compact", "efforts": "off"}

    # Setup owns org/writing first.
    cursor.configure(API_KEY, base_url, ["org/writing"], model_scope=scope)

    # User adds org/coding-openai themselves after org/writing.
    with sqlite3.connect(db_path) as conn:
        raw = conn.execute(
            "SELECT value FROM ItemTable WHERE key = ?", (cursor._SETTINGS_KEY,)
        ).fetchone()[0]
        settings = json.loads(raw)
        settings["aiSettings"]["userAddedModels"].append("org/coding-openai")
        settings["aiSettings"]["modelOverrideEnabled"].append("org/coding-openai")
        conn.execute(
            "UPDATE ItemTable SET value = ? WHERE key = ?",
            (json.dumps(settings), cursor._SETTINGS_KEY),
        )

    # Setup adds org/coding-anthropic after the user-owned middle entry.
    initial = ["org/writing", "org/coding-openai", "org/coding-anthropic"]
    added_third = cursor.apply_model_list(
        base_url, initial, model_scope=scope, expected_scope=scope
    )
    assert added_third["changed"] is True
    assert _read_cursor_lists(db_path) == (initial, initial)

    # Already in Router order: interleaved user-owned model stays at index 1 and changed is False.
    noop = cursor.apply_model_list(
        base_url, initial, model_scope=scope, expected_scope=scope
    )
    assert noop["changed"] is False
    assert _read_cursor_lists(db_path) == (initial, initial)

    # Reordering setup-owned models swaps only owned slots, keeping user-owned model at index 1.
    swapped = ["org/coding-anthropic", "org/coding-openai", "org/writing"]
    reordered = cursor.apply_model_list(
        base_url, swapped, model_scope=scope, expected_scope=scope
    )
    assert reordered["changed"] is True
    assert _read_cursor_lists(db_path) == (swapped, swapped)

    # Prepending a new setup-owned model keeps user-owned model at index 1 and orders owned slots.
    prepended = cursor.apply_model_list(
        base_url,
        ["org/research", "org/writing", "org/coding-openai", "org/coding-anthropic"],
        model_scope=scope,
        expected_scope=scope,
    )
    assert prepended["changed"] is True
    expected_after_prepend = [
        "org/research",
        "org/coding-openai",
        "org/writing",
        "org/coding-anthropic",
    ]
    assert _read_cursor_lists(db_path) == (
        expected_after_prepend,
        expected_after_prepend,
    )

    # Idempotent once prepended.
    again = cursor.apply_model_list(
        base_url,
        ["org/research", "org/writing", "org/coding-openai", "org/coding-anthropic"],
        model_scope=scope,
        expected_scope=scope,
    )
    assert again["changed"] is False
    assert _read_cursor_lists(db_path) == (
        expected_after_prepend,
        expected_after_prepend,
    )


def test_cursor_reorder_owned_handles_duplicates_and_extra_entries():
    """Duplicate setup-owned entries and extra owned entries are preserved without moving user rows."""
    items = ["u0", "a", "u1", "b", "a"]
    cursor._reorder_owned(items, {"a", "b"}, ["b", "a"])
    assert items == ["u0", "b", "u1", "a", "a"]

    items_with_extra = ["u0", "extra", "b", "u1", "extra", "a"]
    cursor._reorder_owned(items_with_extra, {"a", "b", "extra"}, ["a", "b", "a"])
    assert items_with_extra == ["u0", "a", "b", "u1", "extra", "extra"]

    untouched = ["u0", "u1"]
    cursor._reorder_owned(untouched, {"a"}, ["a"])
    assert untouched == ["u0", "u1"]


def test_claude_desktop_cowork_maps_org_benchmark_alias_hash(mock_router):
    """Claude Code -> Claude Desktop model follow matches org/* aliases via catalog hash."""
    cc_models = router._fetch_models(
        API_KEY, claude_code_view=True, base_url=mock_router.base_url
    )
    cowork_models = router._fetch_models(
        API_KEY,
        gateway_client=claude_cowork.GATEWAY_CLIENT,
        base_url=mock_router.base_url,
    )
    assert [m.metadata.request_name for m in cc_models[: len(ORG_ORDER)]] == ORG_ORDER
    assert [
        m.metadata.request_name for m in cowork_models[: len(ORG_ORDER)]
    ] == ORG_ORDER
    cowork_ids = tuple(m.id for m in cowork_models)
    for slug, *_ in BENCHMARK_ALIASES:
        assert claude_cowork.desktop_model_id(
            _claude_code_id(slug), cowork_ids
        ) == _claude_cowork_id(slug)


def test_switchyard_push_never_pushes_leading_org_benchmark_aliases(
    monkeypatch, mock_router
):
    """Switchyard push targets only request_name=='switchyard', never leading org/* rows."""
    monkeypatch.setattr(router, "_statusline_origin", lambda _base: mock_router.origin)
    mock_router.switchyard_offered = True

    # Case 1: Named org/* workloads omit the fixed `switchyard` row.
    mock_router.include_fixed_switchyard = False
    admin_defaults.clear_cache()
    models_without_sy = router._fetch_models(API_KEY, base_url=mock_router.base_url)
    assert models_without_sy[0].id == "org/writing"
    push = router._SwitchyardPush(("opencode",))
    assert (
        push.plan(
            "opencode",
            API_KEY,
            mock_router.base_url,
            origin=mock_router.origin,
            models=models_without_sy,
        )
        is None
    )

    # Case 2: Fixed `switchyard` row is listed AFTER org/writing..org/design.
    mock_router.include_fixed_switchyard = True
    admin_defaults.clear_cache()
    models_with_sy = router._fetch_models(API_KEY, base_url=mock_router.base_url)
    assert models_with_sy[0].id == "org/writing"
    push2 = router._SwitchyardPush(("pi",))
    planned = push2.plan(
        "pi",
        API_KEY,
        mock_router.base_url,
        origin=mock_router.origin,
        models=models_with_sy,
    )
    push2.settle(written=False)
    assert planned == "switchyard"


def test_workloads_cli_and_snapshot_preserve_benchmark_company_workloads_and_order(
    monkeypatch,
):
    """`workloads list|show|benchmarks|models` and `app snapshot` preserve order and new fields."""
    company = _company_workloads_payload()

    def fake_get(self, path, **_kwargs):
        if path == "/client/coding-workloads":
            return {"data": company}
        if path == "/client/routing-profiles":
            return {"data": []}
        if path == "/admin/benchmarks":
            return {"max_selections": 3, "data": NEW_BENCHMARKS}
        if path == "/admin/models":
            return {
                "coding_agent_recommended_model_ids": ["anthropic:claude-opus-4-6"],
                "data": [
                    {
                        "id": "anthropic:claude-opus-4-6",
                        "public_model_id": "claude-opus-4-6",
                        "display_name": "Claude Opus 4.6",
                        "provider": "anthropic",
                        "status": "active",
                        "surfaces": ["responses", "messages"],
                        "context_window": 200_000,
                        "max_output_tokens": 32_000,
                        "input_modalities": ["text", "image"],
                        "pricing": {"input_per_1m": 5.0, "output_per_1m": 25.0},
                        "requestable_models": [
                            {
                                "name": "anthropic:claude-opus-4-6",
                                "route": "anthropic:claude-opus-4-6",
                            }
                        ],
                        "benchmark_scores": {
                            "arena_creative_writing": 1445,
                            "hle_diamond": 36.2,
                            "ramp_swebench_v2": 82.4,
                            "designarena_agentic_design": 1398,
                        },
                    }
                ],
            }
        raise AssertionError(f"Unexpected GET {path}")

    monkeypatch.setattr(RouterUserClient, "get", fake_get)
    runner = CliRunner()

    listed = runner.invoke(cli, ["--agent", "router", "workloads", "list"])
    assert listed.exit_code == 0, listed.output
    company_out = json.loads(listed.output)["data"][0]["company"]
    assert [row["model"] for row in company_out] == ORG_ORDER
    assert [row["harness_strategy"] for row in company_out[:4]] == ["benchmark"] * 4
    assert [row["ramp_template_id"] for row in company_out[:4]] == [
        "writing",
        "research",
        "building",
        "design",
    ]

    shown = runner.invoke(
        cli, ["--agent", "router", "workloads", "show", "cw-bench-3", "--company"]
    )
    assert shown.exit_code == 0, shown.output
    building = json.loads(shown.output)["data"][0]
    assert building["model"] == "org/building"
    assert building["harness_strategy"] == "benchmark"
    assert building["ramp_template_id"] == "building"
    assert building["benchmarks"] == [
        {"benchmark_id": "ramp_swebench_v2", "weight": 100}
    ]

    benches = runner.invoke(cli, ["--agent", "router", "workloads", "benchmarks"])
    assert benches.exit_code == 0, benches.output
    assert [b["id"] for b in json.loads(benches.output)["data"][0]["data"]] == [
        "arena_creative_writing",
        "hle_diamond",
        "ramp_swebench_v2",
        "designarena_agentic_design",
    ]

    wm = runner.invoke(
        cli,
        ["--agent", "router", "workloads", "models", "--compact", "--callable-only"],
    )
    assert wm.exit_code == 0, wm.output
    wm_data = json.loads(wm.output)["data"][0]
    assert wm_data["models"][0]["benchmark_scores"] == {
        "arena_creative_writing": 1445,
        "hle_diamond": 36.2,
        "ramp_swebench_v2": 82.4,
        "designarena_agentic_design": 1398,
    }

    # Verify `ramp router app snapshot --workloads --workload-details` streams benchmark company workloads in order.
    session = {
        "origin": "https://router.test",
        "authenticated": True,
        "user": {"id": "u-1"},
        "access_token_expired": False,
    }
    monkeypatch.setattr(RouterUserClient, "status", lambda self: dict(session))
    monkeypatch.setattr(
        harness_mod,
        "summaries",
        lambda: [{"harness": "codex", "installed": True, "connected": True}],
    )
    monkeypatch.setattr(
        harness_mod,
        "connected",
        lambda _h: type("Conn", (), {"base_url": router.router_base_url()})(),
    )
    monkeypatch.setattr(
        RouterService,
        "account",
        lambda self, days, group_by, client, last=None: {
            "session": session,
            "usage": {"days": days, "group_by": group_by},
            "billing": None,
        },
    )
    monkeypatch.setattr(
        router_user,
        "_harness_workloads",
        lambda h: {
            "harness": h,
            "options": [
                {
                    "kind": "company_workload",
                    "id": row["id"],
                    "model": row["model"],
                    "harness_strategy": row["harness_strategy"],
                }
                for row in company
            ],
        },
    )
    snap = runner.invoke(
        cli,
        [
            "--no-input",
            "--output",
            "json",
            "router",
            "app",
            "snapshot",
            "--workloads",
            "--workload-details",
        ],
    )
    assert snap.exit_code == 0, snap.output
    lines = [json.loads(line) for line in snap.output.splitlines()]
    wk_line = next(line for line in lines if line["section"] == "workloads")
    assert [opt["model"] for opt in wk_line["data"]["options"]] == ORG_ORDER
    details = {
        line["id"]: line["data"] for line in lines if line["section"] == "workload"
    }
    assert details["cw-bench-1"]["model"] == "org/writing"
    assert details["cw-bench-1"]["harness_strategy"] == "benchmark"
    assert details["cw-bench-1"]["ramp_template_id"] == "writing"
    assert details["cw-bench-3"]["benchmarks"] == [
        {"benchmark_id": "ramp_swebench_v2", "weight": 100}
    ]


def test_tui_benchmark_fields_accept_new_benchmarks():
    """TUI BenchmarkFields mounts and validates the 4 new Elo/% benchmarks."""
    catalog = {"max_selections": 3, "data": NEW_BENCHMARKS}
    saved = [{"benchmark_id": "ramp_swebench_v2", "weight": 100}]

    class BenchApp(App):
        def live(self, _page) -> bool:
            return True

        def compose(self):
            yield BenchmarkFields()

    async def run() -> None:
        app = BenchApp()
        async with app.run_test(size=(100, 30)) as pilot:
            fields = app.query_one(BenchmarkFields)
            await fields.configure(catalog, saved)
            await pilot.pause()
            assert fields.collect() == [
                {"benchmark_id": "ramp_swebench_v2", "weight": 100}
            ]
            # Switch to an Elo benchmark cleanly.
            select = fields.query_one("#benchmark-0", Select)
            select.value = "arena_creative_writing"
            await pilot.pause()
            assert fields.collect() == [
                {"benchmark_id": "arena_creative_writing", "weight": 100}
            ]

    asyncio.run(run())


def test_choose_model_estimate_supports_new_elo_and_percent_benchmarks():
    """estimate.py surfaces units, featured ramp_swebench_v2, and Elo/% min-score & sort."""
    catalog = {
        "data": [
            {
                "benchmarks": NEW_BENCHMARKS,
                "models": [
                    {
                        "id": "anthropic:claude-opus-4-6",
                        "public_model_id": "claude-opus-4-6",
                        "provider": "anthropic",
                        "status": "active",
                        "surfaces": ["responses", "messages"],
                        "context_window": 200_000,
                        "max_output_tokens": 32_000,
                        "input_modalities": ["text", "image"],
                        "pricing": {"input_per_1m": 5.0, "output_per_1m": 25.0},
                        "requestable_models": [{"name": "anthropic:claude-opus-4-6"}],
                        "benchmark_scores": {
                            "arena_creative_writing": 1452,
                            "hle_diamond": 38.5,
                            "ramp_swebench_v2": 81.2,
                            "designarena_agentic_design": 1410,
                        },
                    },
                    {
                        "id": "openai:gpt-6.1-sol",
                        "public_model_id": "gpt-6.1-sol",
                        "provider": "openai",
                        "status": "active",
                        "surfaces": ["responses"],
                        "context_window": 400_000,
                        "max_output_tokens": 64_000,
                        "input_modalities": ["text", "image"],
                        "pricing": {"input_per_1m": 2.0, "output_per_1m": 10.0},
                        "requestable_models": [{"name": "openai:gpt-6.1-sol"}],
                        "benchmark_scores": {
                            "arena_creative_writing": 1390,
                            "hle_diamond": 41.0,
                            "ramp_swebench_v2": 84.7,
                            "designarena_agentic_design": 1340,
                        },
                    },
                ],
            }
        ]
    }
    raw = json.dumps(catalog)

    # --list-benchmarks includes unit when provided by Router.
    listed = subprocess.run(
        [sys.executable, str(ESTIMATE), "--list-benchmarks", "--json"],
        input=raw,
        capture_output=True,
        text=True,
        check=True,
    )
    benches = json.loads(listed.stdout)["benchmarks"]
    assert [(b["id"], b["unit"], b["featured"]) for b in benches] == [
        ("arena_creative_writing", "Elo", False),
        ("hle_diamond", "%", False),
        ("ramp_swebench_v2", "%", True),
        ("designarena_agentic_design", "Elo", False),
    ]

    # --benchmarks featured picks up ramp_swebench_v2 automatically.
    featured = subprocess.run(
        [
            sys.executable,
            str(ESTIMATE),
            "--in",
            "20k",
            "--out",
            "4k",
            "--benchmarks",
            "featured",
        ],
        input=raw,
        capture_output=True,
        text=True,
        check=True,
    )
    assert "ramp_swebench_v2" in featured.stdout
    assert "84.7" in featured.stdout

    # Elo sort + Elo min-score works cleanly without [0, 100] assumptions.
    elo = subprocess.run(
        [
            sys.executable,
            str(ESTIMATE),
            "--in",
            "20k",
            "--out",
            "4k",
            "--sort",
            "arena_creative_writing",
            "--min-score",
            "arena_creative_writing=1400",
            "--json",
        ],
        input=raw,
        capture_output=True,
        text=True,
        check=True,
    )
    elo_models = json.loads(elo.stdout)["models"]
    assert [m["id"] for m in elo_models] == ["anthropic:claude-opus-4-6"]
