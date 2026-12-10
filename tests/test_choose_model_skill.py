"""Tests for the bundled choose-model skill and its helper scripts."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest
from click.testing import CliRunner

from ramp_cli import router_skills
from ramp_cli.main import cli
from ramp_cli.router_connectors import skill as connector_skill
from ramp_cli.skills import bundled_skill_names, managed_skill_names
from ramp_cli.specs import SKILLS_DIR

SKILL = SKILLS_DIR / "bundled" / "choose-model"
ESTIMATE = SKILL / "scripts" / "estimate.py"
PROBE = SKILL / "scripts" / "probe.py"
SECRET = "rk-test-0123456789abcdef0123456789abcdef"


def _load_script(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _admin_models_rows() -> list[dict]:
    return [
        {
            "id": "anthropic:claude-sonnet-4-6",
            "public_model_id": "claude-sonnet-4-6",
            "display_name": "Claude Sonnet 4.6",
            "provider": "anthropic",
            "status": "active",
            "surfaces": ["responses", "messages"],
            "context_window": 1_000_000,
            "max_output_tokens": 64_000,
            "input_modalities": ["text", "image", "pdf"],
            "reasoning_efforts": ["low", "medium", "high"],
            "pricing": {"input_per_1m": 3.0, "output_per_1m": 15.0},
            "long_context_token_threshold": 200_000,
            "long_context_pricing": {"input_per_1m": 6.0, "output_per_1m": 22.5},
            "byok_only": False,
            "policy_denial": None,
            "managed_aliases": [
                {
                    "name": "claude-sonnet-latest",
                    "display_name": "Claude Sonnet Latest",
                }
            ],
            "requestable_models": [
                {
                    "name": "anthropic:claude-sonnet-4-6",
                    "route": "anthropic:claude-sonnet-4-6",
                },
                {
                    "name": "claude-sonnet-4-6",
                    "route": "anthropic:claude-sonnet-4-6",
                },
            ],
            "benchmark_scores": {"swe-bench": 72.5, "gpqa": 84.1},
        },
        {
            "id": "openai:gpt-fast",
            "public_model_id": "gpt-fast",
            "display_name": "GPT Fast",
            "provider": "openai",
            "status": "active",
            "surfaces": ["responses", "messages"],
            "context_window": 128_000,
            "max_output_tokens": 16_000,
            "input_modalities": ["text", "image"],
            "reasoning_efforts": ["low", "medium"],
            "pricing": {"input": 0.5, "output": 2.0},
            "byok_only": False,
            "policy_denial": None,
            "managed_aliases": [],
            "requestable_models": [{"name": "gpt-fast", "route": "openai:gpt-fast"}],
            "benchmark_scores": {"swe-bench": 58.0},
        },
        {
            "id": "google:gemini-byok",
            "public_model_id": "gemini-byok",
            "display_name": "Gemini BYOK",
            "provider": "google",
            "status": "active",
            "surfaces": ["responses", "messages"],
            "context_window": 1_000_000,
            "max_output_tokens": 32_000,
            "input_modalities": ["text", "image", "file"],
            "pricing": {"input": 1.25, "output": 5.0},
            "byok_only": True,
            "policy_denial": None,
            "requestable_models": [{"name": "gemini-byok"}],
        },
        {
            "id": "openai:gpt-denied",
            "public_model_id": "gpt-denied",
            "status": "active",
            "context_window": 500_000,
            "max_output_tokens": 32_000,
            "input_modalities": ["text", "image", "pdf"],
            "pricing": {"input": 1.0, "output": 2.0},
            "policy_denial": {"reason": "blocked_by_org"},
            "requestable_models": [{"name": "openai:gpt-denied"}],
        },
        {
            "id": "openai:gpt-old",
            "public_model_id": "gpt-old",
            "status": "deprecated",
            "context_window": 500_000,
            "max_output_tokens": 32_000,
            "input_modalities": ["text", "image", "pdf"],
            "pricing": {"input": 0.2, "output": 0.8},
            "requestable_models": [{"name": "openai:gpt-old"}],
        },
        {
            "id": "claude-sonnet-latest",
            "public_model_id": "claude-sonnet-latest",
            "provider": "anthropic",
            "status": "active",
            "context_window": 1_000_000,
            "max_output_tokens": 64_000,
            "input_modalities": ["text", "image", "pdf"],
            "pricing": {"input_per_1m": 3.0, "output_per_1m": 15.0},
            "managed_alias": {"target": "anthropic:claude-sonnet-4-6"},
        },
        {
            "id": "openai:gpt-unrequestable",
            "public_model_id": "gpt-unrequestable",
            "status": "active",
            "context_window": 500_000,
            "max_output_tokens": 32_000,
            "pricing": {"input": 1.0, "output": 2.0},
            "requestable_models": [],
        },
    ]


def _v1_models_payload() -> dict:
    return {
        "object": "list",
        "data": [
            {
                "id": "anthropic:claude-sonnet-4-6",
                "object": "model",
                "router": {
                    "schema_version": 1,
                    "request_name": "anthropic:claude-sonnet-4-6",
                    "provider_model": "claude-sonnet-4-6",
                    "status": "active",
                    "limits": {
                        "context_window": 1_000_000,
                        "max_output_tokens": 64_000,
                    },
                    "capabilities": {
                        "modalities": {"input": ["text", "image", "pdf"]},
                    },
                    "pricing": {
                        "input": "3",
                        "output": "15",
                        "long_context_token_threshold": 200_000,
                        "long_context": {"input": "6", "output": "45/2"},
                    },
                },
            },
            {
                "id": "openai:gpt-mini",
                "object": "model",
                "router": {
                    "schema_version": 1,
                    "request_name": "openai:gpt-mini",
                    "provider_model": "gpt-mini",
                    "status": "active",
                    "limits": {
                        "context_window": 128_000,
                        "max_output_tokens": 8_000,
                    },
                    "capabilities": {
                        "modalities": {"input": ["text"]},
                    },
                    "pricing": {
                        "input": "1/4",
                        "output": "5/4",
                    },
                },
            },
        ],
    }


def _run_estimate(
    args: list[str],
    *,
    stdin: str | None = None,
    env: dict[str, str] | None = None,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ESTIMATE), *args],
        input=stdin,
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
    )


def test_bundled_discovery_install_and_router_sync(tmp_path):
    assert "choose-model" in bundled_skill_names()

    # Install via `ramp skills install choose-model`
    target = tmp_path / ".claude" / "skills"
    installed = CliRunner().invoke(
        cli, ["skills", "install", "choose-model", "--target", str(target)]
    )
    assert installed.exit_code == 0, installed.output
    dest = target / "ramp-choose-model"
    assert "name: ramp-choose-model\n" in (dest / "SKILL.md").read_text()
    assert "user-invocable: true" in (dest / "SKILL.md").read_text()
    assert (dest / "scripts" / "estimate.py").is_file()
    assert (dest / "scripts" / "probe.py").is_file()

    # Sync via router_skills for all supported Router skill harnesses
    for harness in ("claude-code", "codex", "opencode", "pi", "antigravity"):
        added = router_skills.sync(harness)
        assert "ramp-choose-model" in added
        harness_target = connector_skill.target_dir(harness)
        synced = harness_target / "ramp-choose-model"
        assert (synced / "SKILL.md").is_file()
        assert (synced / "scripts" / "estimate.py").is_file()
        assert (synced / "scripts" / "probe.py").is_file()
        assert "ramp-choose-model" in managed_skill_names(harness_target)


def test_skill_md_has_no_static_snapshots_or_third_party_quotes():
    text = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    lower = text.lower()
    for forbidden in (
        "models.json",
        "reddit",
        "hacker news",
        "references/labs",
        "router-model-guide",
        "refresh.py",
    ):
        assert forbidden not in lower, f"unexpected static reference: {forbidden}"
    assert not re.search(r"\bhn\b", lower)
    assert not re.search(r"\bvals\b", lower)
    # Key live workflows and safety rules must be present.
    assert "ramp --agent router workloads models --compact --callable-only" in text
    assert "ramp router workloads create --slug" in text
    assert "ramp router workloads edit" in text
    assert "0.70" in text
    assert "provider:provider_model" in text
    assert "input_image" in text
    assert "Hermes" not in text


@pytest.mark.parametrize(
    "wrap",
    [
        lambda rows: {"data": [{"models": rows, "benchmarks": []}]},
        lambda rows: {"data": {"models": rows}},
        lambda rows: {"models": rows},
        lambda rows: {"data": rows},
    ],
)
def test_estimate_parses_all_router_admin_envelope_shapes(tmp_path, wrap):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps(wrap(_admin_models_rows())), encoding="utf-8")

    proc = _run_estimate(
        [
            "--in",
            "100k",
            "--out",
            "10k",
            "--runs",
            "10",
            "--catalog",
            str(catalog),
            "--json",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)

    # Active, priced, requestable models sorted cheapest first.
    ids = [m["id"] for m in out["models"]]
    assert ids == [
        "openai:gpt-fast",
        "google:gemini-byok",
        "anthropic:claude-sonnet-4-6",
    ]
    # Standard pricing for sonnet at 100k in + 10k out: (0.1*3 + 0.01*15) = 0.45
    sonnet = next(m for m in out["models"] if m["id"] == "anthropic:claude-sonnet-4-6")
    assert sonnet["per_request"] == pytest.approx(0.45)
    assert sonnet["job_total"] == pytest.approx(4.5)
    assert sonnet["long_context_tier"] is None

    excluded = {e["id"]: e["reason"] for e in out["excluded"]}
    assert "policy denied" in excluded["openai:gpt-denied"]
    assert "status: deprecated" in excluded["openai:gpt-old"]
    assert (
        "managed alias (-> anthropic:claude-sonnet-4-6)"
        in excluded["claude-sonnet-latest"]
    )
    assert "unrequestable" in excluded["openai:gpt-unrequestable"]


def test_estimate_long_context_tier_and_filters(tmp_path):
    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"models": _admin_models_rows()}), encoding="utf-8")

    # At exactly 200k input, sonnet stays in standard pricing; at 200,001 it crosses into long-context tier.
    at_thresh = _run_estimate(
        [
            "--in",
            "200k",
            "--out",
            "10k",
            "--files",
            "--no-byok",
            "--catalog",
            str(catalog),
            "--json",
        ]
    )
    assert at_thresh.returncode == 0, at_thresh.stderr
    out_at = json.loads(at_thresh.stdout)
    assert [m["id"] for m in out_at["models"]] == ["anthropic:claude-sonnet-4-6"]
    assert out_at["models"][0]["long_context_tier"] is None
    assert out_at["models"][0]["per_request"] == pytest.approx(0.75)
    excluded_at = {e["id"]: e["reason"] for e in out_at["excluded"]}
    assert "BYOK-only" in excluded_at["google:gemini-byok"]
    assert "context 128k" in excluded_at["openai:gpt-fast"]
    assert "files:" in excluded_at["openai:gpt-fast"]

    above_thresh = _run_estimate(
        [
            "--in",
            "250k",
            "--out",
            "20k",
            "--files",
            "--no-byok",
            "--catalog",
            str(catalog),
            "--json",
        ]
    )
    assert above_thresh.returncode == 0, above_thresh.stderr
    out_above = json.loads(above_thresh.stdout)
    sonnet = out_above["models"][0]
    assert sonnet["long_context_tier"] == ">200k tier"
    # 0.25 * 6.0 + 0.02 * 22.5 = 1.50 + 0.45 = 1.95
    assert sonnet["per_request"] == pytest.approx(1.95)


def test_estimate_models_filter_and_max_output_and_stdin():
    payload = json.dumps({"models": _admin_models_rows()})
    # Filter using requestable name ("gpt-fast") and provider-qualified id ("anthropic:claude-sonnet-4-6")
    proc = _run_estimate(
        [
            "--in",
            "10k",
            "--out",
            "20k",
            "--models",
            "gpt-fast,anthropic:claude-sonnet-4-6",
            "--json",
        ],
        stdin=payload,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert [m["id"] for m in out["models"]] == ["anthropic:claude-sonnet-4-6"]
    excluded = {e["id"]: e["reason"] for e in out["excluded"]}
    assert list(excluded.keys()) == ["openai:gpt-fast"]
    assert "max out 16k" in excluded["openai:gpt-fast"]


def test_estimate_distinguishes_multi_provider_ids_and_filters_non_candidates():
    payload = {
        "benchmarks": [
            {"id": "swe-bench", "name": "SWE-bench", "featured": True},
            {"id": "gpqa", "name": "GPQA", "featured": False},
        ],
        "models": [
            {
                "id": "anthropic:claude-haiku-5-5",
                "public_model_id": "claude-haiku-5-5",
                "provider": "anthropic",
                "status": "active",
                "context_window": 200_000,
                "max_output_tokens": 64_000,
                "input_modalities": ["text", "image", "file"],
                "pricing": {"input_per_1m": 1.0, "output_per_1m": 5.0},
                "benchmark_scores": {"swe-bench": 65.2},
            },
            {
                "id": "bedrock:global.anthropic.claude-haiku-5-5",
                "public_model_id": "claude-haiku-5-5",
                "provider": "bedrock",
                "status": "active",
                "context_window": 200_000,
                "max_output_tokens": 64_000,
                "input_modalities": ["text", "image"],
                "pricing": {"input_per_1m": 1.0, "output_per_1m": 5.0},
            },
            {
                "id": "meta:muse-ember-1.1",
                "public_model_id": "muse-ember-1.1",
                "provider": "meta",
                "status": "active",
                "context_window": 200_000,
                "max_output_tokens": 32_000,
                "input_modalities": ["text", "image", "file"],
                "pricing": {"input_per_1m": 0.0, "output_per_1m": 0.0},
            },
            {
                "id": "typesafe:jev-1.1",
                "public_model_id": "jev-1.1",
                "provider": "typesafe",
                "status": "active",
                "context_window": 32_000,
                "max_output_tokens": 256,
                "input_modalities": ["text"],
                "pricing": {"input_per_1m": 0.1, "output_per_1m": 0.0},
            },
            {
                "id": "vertex:gemini-decision-1",
                "public_model_id": "gemini-decision-1",
                "provider": "vertex",
                "status": "active",
                "context_window": 100_000,
                "max_output_tokens": 1,
                "input_modalities": ["text"],
                "pricing": {"input_per_1m": 0.1, "output_per_1m": 0.4},
            },
            {
                "id": "cloudflare:clairic-1",
                "public_model_id": "clairic-1",
                "provider": "cloudflare",
                "status": "active",
                "context_window": 32_000,
                "max_output_tokens": 512,
                "input_modalities": ["text"],
                "pricing": {"input_per_1m": 0.05, "output_per_1m": 0.0},
            },
            {
                "id": "modal:ramp-router-qa--ep-test",
                "public_model_id": "ramp-router-qa--ep-test",
                "provider": "modal",
                "status": "active",
                "context_window": 128_000,
                "max_output_tokens": 8_000,
                "input_modalities": None,
                "pricing": {"input_per_1m": 0.5, "output_per_1m": 1.0},
            },
        ],
    }

    # Same public_model_id on two providers: output distinguishes them clearly.
    haiku = _run_estimate(
        [
            "--in",
            "10k",
            "--out",
            "2k",
            "--files",
            "--models",
            "claude-haiku-5-5",
            "--benchmarks",
            "featured",
        ],
        stdin=json.dumps(payload),
    )
    assert haiku.returncode == 0, haiku.stderr
    assert "anthropic:claude-haiku-5-5" in haiku.stdout
    assert "swe-bench" in haiku.stdout
    assert "65.2" in haiku.stdout
    assert "excluded bedrock:global.anthropic.claude-haiku-5-5: files:" in haiku.stdout

    # Non-candidate rows (0/0, typesafe/cloudflare non-LLM, decision max_out=1, QA endpoint) are excluded.
    full = _run_estimate(
        ["--in", "10k", "--out", "2k", "--json"],
        stdin=json.dumps(payload),
    )
    assert full.returncode == 0, full.stderr
    data = json.loads(full.stdout)
    assert [m["id"] for m in data["models"]] == [
        "anthropic:claude-haiku-5-5",
        "bedrock:global.anthropic.claude-haiku-5-5",
    ]
    excluded = {e["id"]: e["reason"] for e in data["excluded"]}
    assert "zero pricing" in excluded["meta:muse-ember-1.1"]
    assert "non-LLM provider (typesafe)" in excluded["typesafe:jev-1.1"]
    assert "non-LLM provider (cloudflare)" in excluded["cloudflare:clairic-1"]
    assert "decision model" in excluded["vertex:gemini-decision-1"]
    assert "internal QA endpoint" in excluded["modal:ramp-router-qa--ep-test"]

    # Even with --include-free, non-LLM providers and nested router.surfaces are excluded.
    v1_non_responses = _v1_models_payload()
    v1_non_responses["data"].append(
        {
            "id": "cloudflare:clairic-systemone",
            "object": "model",
            "router": {
                "schema_version": 1,
                "status": "active",
                "surfaces": ["systemone"],
                "limits": {"context_window": 32_000, "max_output_tokens": 512},
                "pricing": {"input": "0.05", "output": "0"},
            },
        }
    )
    v1_check = _run_estimate(
        ["--in", "10k", "--out", "2k", "--include-free", "--json"],
        stdin=json.dumps(v1_non_responses),
    )
    assert v1_check.returncode == 0, v1_check.stderr
    v1_data = json.loads(v1_check.stdout)
    assert "cloudflare:clairic-systemone" not in [m["id"] for m in v1_data["models"]]
    v1_excluded = {e["id"]: e["reason"] for e in v1_data["excluded"]}
    assert "non-LLM surface (systemone)" in v1_excluded["cloudflare:clairic-systemone"]

    # --top limits human table rows and notes hidden count.
    top1 = _run_estimate(
        ["--in", "10k", "--out", "2k", "--top", "1"],
        stdin=json.dumps(payload),
    )
    assert top1.returncode == 0, top1.stderr
    assert "anthropic:claude-haiku-5-5" in top1.stdout
    assert "... and 1 more eligible models" in top1.stdout


def test_estimate_v1_models_fallback_shape_and_fraction_rates():
    payload = json.dumps(_v1_models_payload())
    proc = _run_estimate(
        ["--in", "250k", "--out", "10k", "--runs", "2", "--catalog", "-", "--json"],
        stdin=payload,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert [m["id"] for m in out["models"]] == ["anthropic:claude-sonnet-4-6"]
    sonnet = out["models"][0]
    assert sonnet["long_context_tier"] == ">200k tier"
    # 0.25 * 6 + 0.01 * (45/2 = 22.5) = 1.5 + 0.225 = 1.725
    assert sonnet["per_request"] == pytest.approx(1.725)
    assert sonnet["job_total"] == pytest.approx(3.45)

    # Also test standard tier for gpt-mini with fraction rates (1/4, 5/4)
    small = _run_estimate(
        ["--in", "40k", "--out", "4k", "--catalog", "-", "--json"],
        stdin=payload,
    )
    assert small.returncode == 0, small.stderr
    mini = next(
        m for m in json.loads(small.stdout)["models"] if m["id"] == "openai:gpt-mini"
    )
    # 0.04 * 0.25 + 0.004 * 1.25 = 0.01 + 0.005 = 0.015
    assert mini["per_request"] == pytest.approx(0.015)

    # Human-readable table format also works cleanly.
    human = _run_estimate(
        ["--in", "250k", "--out", "10k", "--runs", "2", "--catalog", "-"],
        stdin=payload,
    )
    assert human.returncode == 0, human.stderr
    assert "anthropic:claude-sonnet-4-6" in human.stdout
    assert ">200k tier" in human.stdout
    assert "excluded openai:gpt-mini: context 128k" in human.stdout


@pytest.mark.posix_only(reason="stands in for ramp and curl with shell scripts")
def test_estimate_live_fetch_via_ramp_and_v1_models_fallback(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    admin_envelope = json.dumps(
        {"data": [{"models": _admin_models_rows(), "benchmarks": []}]}
    )
    fake_ramp = bin_dir / "ramp"
    fake_ramp.write_text(f"#!/bin/sh\nprintf '%s' '{admin_envelope}'\n")
    fake_ramp.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
    }
    # When stdin is empty, estimate.py invokes `ramp --agent router workloads models --compact`.
    proc = _run_estimate(["--in", "10k", "--out", "2k", "--json"], stdin="", env=env)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert out["source"] == "ramp router workloads models"
    assert "anthropic:claude-sonnet-4-6" in [m["id"] for m in out["models"]]

    # When `ramp` fails, estimate.py falls back to GET /v1/models via curl (key on stdin).
    fake_ramp.write_text("#!/bin/sh\nexit 1\n")
    fake_ramp.chmod(0o755)
    argv_log = tmp_path / "curl-argv"
    stdin_log = tmp_path / "curl-stdin"
    v1_body = json.dumps(_v1_models_payload())
    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{argv_log}"\n'
        f'cat > "{stdin_log}"\n'
        'out=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "-o" ]; then out="$2"; shift 2; else shift; fi\n'
        "done\n"
        f"printf '%s' '{v1_body}' > \"$out\"\n"
        'printf "200"\n'
    )
    fake_curl.chmod(0o755)

    fallback_env = {**env, "RAMP_ROUTER_API_KEY": SECRET}
    fallback_env.pop("ROUTER_API_KEY", None)
    fb = _run_estimate(
        ["--in", "10k", "--out", "2k", "--json"], stdin="", env=fallback_env
    )
    assert fb.returncode == 0, fb.stderr
    fb_out = json.loads(fb.stdout)
    assert fb_out["source"].endswith("/models")
    assert "openai:gpt-mini" in [m["id"] for m in fb_out["models"]]
    assert SECRET not in argv_log.read_text()
    assert SECRET not in fb.stdout + fb.stderr
    assert f"Authorization: Bearer {SECRET}" in stdin_log.read_text()


def test_scripts_ignore_dashboard_router_base_url_and_use_inference_url(monkeypatch):
    est = _load_script(ESTIMATE, "choose_model_estimate_url")
    prb = _load_script(PROBE, "choose_model_probe_url")

    # In Router-configured Claude Code sessions, ROUTER_BASE_URL is the dashboard origin.
    monkeypatch.setenv("ROUTER_BASE_URL", "https://app.router.com")
    monkeypatch.delenv("RAMP_ROUTER_BASE_URL", raising=False)
    assert est._base_url() == "https://api.router.com/v1"
    assert prb.base_url() == "https://api.router.com/v1"

    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://internal-api.router.com/v1/")
    assert est._base_url() == "https://internal-api.router.com/v1"
    assert prb.base_url() == "https://internal-api.router.com/v1"


def test_estimate_rejects_cli_error_envelope():
    error_envelope = json.dumps(
        {
            "schema_version": "1.0",
            "error": {"code": 4, "message": "Not logged in to Router"},
            "data": [],
            "pagination": None,
        }
    )
    proc = _run_estimate(["--in", "10k", "--out", "2k"], stdin=error_envelope)
    assert proc.returncode == 2
    assert "Not logged in to Router" in proc.stderr


def test_estimate_preserves_small_nonzero_costs_in_display():
    payload = _v1_models_payload()
    payload["data"].append(
        {
            "id": "local:free-model",
            "object": "model",
            "router": {
                "schema_version": 1,
                "status": "active",
                "limits": {"context_window": 128_000, "max_output_tokens": 8_000},
                "pricing": {"input": "0", "output": "0"},
            },
        }
    )
    proc = _run_estimate(
        [
            "--in",
            "100",
            "--out",
            "5",
            "--runs",
            "1",
            "--include-free",
            "--catalog",
            "-",
        ],
        stdin=json.dumps(payload),
    )
    assert proc.returncode == 0, proc.stderr
    lines = {
        line.split()[0]: line
        for line in proc.stdout.splitlines()
        if line and not line.startswith(("Source:", "model", "excluded"))
    }
    mini_cols = lines["openai:gpt-mini"].split()
    assert mini_cols[1:3] == ["$0.000031", "$0.000031"]

    free_cols = lines["local:free-model"].split()
    assert free_cols[1:3] == ["$0.0000", "$0.00"]


@pytest.mark.parametrize(
    "bad_args",
    [
        ["--in", "abc", "--out", "1k"],
        ["--in", "-10k", "--out", "1k"],
        ["--in", "10k", "--out", "1k", "--runs", "0"],
        ["--in", "10k", "--out", "1k", "--catalog", "/nonexistent/catalog.json"],
    ],
)
def test_estimate_bad_args_exit_2(bad_args):
    proc = _run_estimate(bad_args, stdin="")
    assert proc.returncode == 2


def test_probe_fixture_generation():
    mod = _load_script(PROBE, "choose_model_probe")

    png_bytes = mod.png(mod.IMG_TEXT)
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n")
    assert b"IHDR" in png_bytes
    assert b"IDAT" in png_bytes
    assert b"IEND" in png_bytes

    pdf_bytes = mod.pdf(mod.PDF_TEXT)
    assert pdf_bytes.startswith(b"%PDF-1.4\n")
    assert b"OTTER 9032" in pdf_bytes
    assert pdf_bytes.rstrip().endswith(b"%%EOF")

    img_parts, img_want = mod.content("image")
    assert img_want == "PELICAN 4417"
    assert img_parts[0]["type"] == "input_image"
    assert img_parts[0]["image_url"].startswith("data:image/png;base64,")

    pdf_parts, pdf_want = mod.content("pdf")
    assert pdf_want == "OTTER 9032"
    assert pdf_parts[0]["type"] == "input_file"
    assert pdf_parts[0]["file_data"].startswith("data:application/pdf;base64,")

    txt_parts, txt_want = mod.content("text")
    assert txt_want == "OK"
    assert txt_parts[0]["type"] == "input_text"


def test_probe_missing_key_and_bad_tests_exit_2(tmp_path):
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("RAMP_ROUTER_API_KEY", "ROUTER_API_KEY")
    }
    proc = subprocess.run(
        [sys.executable, str(PROBE), "--models", "openai:gpt-fast", "--tests", "text"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 2
    assert "RAMP_ROUTER_API_KEY" in proc.stderr or "ROUTER_API_KEY" in proc.stderr

    bad_test = subprocess.run(
        [sys.executable, str(PROBE), "--models", "openai:gpt-fast", "--tests", "audio"],
        cwd=tmp_path,
        env={**clean_env, "ROUTER_API_KEY": SECRET},
        capture_output=True,
        text=True,
    )
    assert bad_test.returncode == 2
    assert SECRET not in bad_test.stdout + bad_test.stderr


@pytest.mark.posix_only(reason="stands in for curl with a shell script")
def test_probe_passes_key_on_stdin_and_never_echoes_secret(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    argv_log = tmp_path / "curl-argv"
    stdin_log = tmp_path / "curl-stdin"
    fake_curl = bin_dir / "curl"
    fake_curl.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$@" > "{argv_log}"\n'
        f'cat > "{stdin_log}"\n'
        'out=""\n'
        'hdr=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "-o" ]; then out="$2"; shift 2;\n'
        '  elif [ "$1" = "-D" ]; then hdr="$2"; shift 2;\n'
        "  else shift; fi\n"
        "done\n"
        'if [ -n "$hdr" ]; then printf "HTTP/1.1 200 OK\\r\\nx-router-provider: openai\\r\\n\\r\\n" > "$hdr"; fi\n'
        'printf \'{"model":"openai:gpt-fast","output":[{"content":[{"type":"output_text","text":"OK"}]}]}\' > "$out"\n'
        'printf "200"\n'
    )
    fake_curl.chmod(0o755)

    env = {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        "RAMP_ROUTER_API_KEY": SECRET,
    }
    env.pop("ROUTER_API_KEY", None)

    proc = subprocess.run(
        [sys.executable, str(PROBE), "--models", "openai:gpt-fast", "--tests", "text"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "PASS" in proc.stdout
    assert "provider=openai" in proc.stdout
    # Secret must never be on argv or printed to stdout/stderr.
    assert SECRET not in argv_log.read_text()
    assert SECRET not in proc.stdout + proc.stderr
    assert f"Authorization: Bearer {SECRET}" in stdin_log.read_text()
