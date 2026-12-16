"""`router workloads` passes coding workload reads and writes through to Router."""

import json

import pytest
from click.testing import CliRunner

from ramp_cli.client.router_user import RouterUserClient
from ramp_cli.errors import ApiError
from ramp_cli.main import cli

PATH = "/client/routing-profiles/coding-workloads"
SAVED = {
    "id": "p-1",
    "slug": "night-owl",
    "model": "night-owl",
    "harness_strategy": "switchyard",
}


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple] = []
    company = {"data": [{"id": "c-1", "slug": "frontier", "model": "org/frontier"}]}

    def get(self, path, **kwargs):
        seen.append(("GET", path, kwargs.get("params")))
        if path == "/admin/benchmarks":
            return {
                "max_selections": 3,
                "data": [{"id": "swe-bench", "name": "SWE-bench"}],
            }
        return company if path == "/client/coding-workloads" else SAVED

    def post(self, path, *, json, **_kwargs):
        seen.append(("POST", path, json))
        return SAVED

    def patch(self, path, *, json, **_kwargs):
        seen.append(("PATCH", path, json))
        return SAVED

    monkeypatch.setattr(RouterUserClient, "get", get)
    monkeypatch.setattr(RouterUserClient, "post", post)
    monkeypatch.setattr(RouterUserClient, "patch", patch)
    return seen


def answer(result) -> dict:
    """Router's answer, from the agent envelope."""
    return json.loads(result.output)["data"][0]


def run(*args):
    return CliRunner().invoke(cli, ["--agent", "router", "workloads", *args])


def test_create_sends_a_switchyard_pair_and_prints_routers_answer(calls):
    result = run("create", "--slug", "night-owl", "--capable-model", "gpt-sol")
    assert result.exit_code == 0, result.output
    assert calls == [
        (
            "POST",
            PATH,
            {"slug": "night-owl", "switchyard_settings": {"capable_model": "gpt-sol"}},
        )
    ]
    assert answer(result) == SAVED


def test_create_sends_a_model_list_in_order(calls):
    result = run("create", "--slug", "fallbacks", "--model", "b", "--model", "a")
    assert result.exit_code == 0, result.output
    assert calls[0][2] == {"slug": "fallbacks", "candidate_models": ["b", "a"]}


def test_edit_passes_any_strategy_through_as_json(calls):
    strategy = {"benchmarks": [{"benchmark_id": "coding_index", "weight": 100}]}
    result = run("edit", "p-1", "--json", json.dumps(strategy))
    assert result.exit_code == 0, result.output
    assert calls == [("PATCH", f"{PATH}/p-1", strategy)]


def test_the_cli_leaves_strategy_validation_to_router(calls):
    # Two strategies at once is Router's to reject; the CLI sends what it was given.
    result = run("edit", "p-1", "--capable-model", "a", "--model", "b")
    assert result.exit_code == 0, result.output
    assert calls[0][2] == {
        "switchyard_settings": {"capable_model": "a"},
        "candidate_models": ["b"],
    }


def test_show_reads_a_personal_workload_or_finds_a_company_one(calls):
    assert answer(run("show", "p-1")) == SAVED
    company = run("show", "c-1", "--company")
    assert company.exit_code == 0, company.output
    assert answer(company)["model"] == "org/frontier"
    assert [call[1] for call in calls] == [f"{PATH}/p-1", "/client/coding-workloads"]
    missing = run("show", "c-404", "--company")
    assert missing.exit_code != 0


@pytest.mark.parametrize("bad", ["../keys", "a/b", "."])
def test_ids_cannot_reach_other_paths(calls, bad):
    assert run("show", bad).exit_code != 0
    assert calls == []


def test_json_must_be_an_object(calls):
    assert run("edit", "p-1", "--json", "[1]").exit_code != 0
    assert run("edit", "p-1", "--json", "{").exit_code != 0
    assert calls == []


def test_benchmarks_passes_routers_list_through(calls):
    result = run("benchmarks")
    assert result.exit_code == 0, result.output
    assert calls == [("GET", "/admin/benchmarks", None)]
    assert answer(result)["max_selections"] == 3


def test_switchyard_models_passes_routers_list_through(calls):
    assert run("switchyard-models").exit_code == 0
    assert run("switchyard-models", "--capable", "openai:gpt-sol").exit_code == 0
    assert calls == [
        ("GET", f"{PATH}/switchyard-models", None),
        ("GET", f"{PATH}/switchyard-models", {"capable_model": "openai:gpt-sol"}),
    ]


def test_list_returns_personal_and_company_workloads(monkeypatch):
    personal = [
        {
            "id": "p-1",
            "slug": "auto-dev",
            "name": "Auto Dev",
            "model": "auto-dev",
            "preset_type": "custom",
            "harness_strategy": "auto",
            "is_coding_workload": True,
            "auto_routing_enabled": True,
            "auto_routing_settings": {
                "candidates": [
                    {
                        "model": "anthropic:claude-sonnet-4-6",
                        "description": "Fast daily coding",
                        "reasoning_effort": "medium",
                    }
                ]
            },
            "switchyard_settings": {"capable_model": "openai:gpt-sol"},
            "benchmark_alias": "coding-top",
            "benchmarks": [{"benchmark_id": "swe-bench", "weight": 100}],
            "candidate_models": ["anthropic:claude-sonnet-4-6"],
            "unusable_candidates": [],
        }
    ]
    company = [
        {
            "id": "c-1",
            "slug": "frontier",
            "name": "Frontier",
            "model": "org/frontier",
            "harness_strategy": "switchyard",
            "switchyard_settings": {
                "capable_model": "anthropic:claude-opus-4-6",
                "efficient_model": "openai:gpt-5-mini",
            },
            "benchmark_alias": None,
        }
    ]
    seen: list[str] = []

    def get(self, path, **_kwargs):
        seen.append(path)
        if path == "/client/routing-profiles":
            return {"data": personal}
        if path == "/client/coding-workloads":
            return {"data": company}
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = run("list")
    assert result.exit_code == 0, result.output
    assert seen == ["/client/routing-profiles", "/client/coding-workloads"]
    assert answer(result) == {"personal": personal, "company": company}


@pytest.mark.parametrize(
    ("personal_status", "company_status", "expected"),
    [
        (None, 404, {"personal": [{"id": "p-1"}], "company": []}),
        (None, 403, {"personal": [{"id": "p-1"}], "company": []}),
        (403, None, {"personal": [], "company": [{"id": "c-1"}]}),
        (404, None, {"personal": [], "company": [{"id": "c-1"}]}),
        (403, 404, {"personal": [], "company": []}),
    ],
)
def test_list_handles_403_and_404_gracefully_per_endpoint(
    monkeypatch, personal_status, company_status, expected
):
    def get(self, path, **_kwargs):
        if path == "/client/routing-profiles":
            if personal_status is not None:
                raise ApiError(personal_status, '{"error":"unavailable"}')
            return {"data": [{"id": "p-1"}]}
        if path == "/client/coding-workloads":
            if company_status is not None:
                raise ApiError(company_status, '{"error":"unavailable"}')
            return {"data": [{"id": "c-1"}]}
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = run("list")
    assert result.exit_code == 0, result.output
    assert answer(result) == expected


@pytest.mark.parametrize(
    ("failing_path", "status_code"),
    [
        ("/client/routing-profiles", 401),
        ("/client/routing-profiles", 500),
        ("/client/coding-workloads", 401),
        ("/client/coding-workloads", 500),
    ],
)
def test_list_propagates_non_403_404_errors(monkeypatch, failing_path, status_code):
    def get(self, path, **_kwargs):
        if path == failing_path:
            raise ApiError(status_code, '{"error":"boom"}')
        return {"data": []}

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = run("list")
    assert result.exit_code != 0


def _sample_models_payload() -> dict:
    return {
        "coding_agent_recommended_model_ids": ["anthropic:claude-sonnet-4-6"],
        "data": [
            {
                "id": "m-active",
                "public_model_id": "anthropic:claude-sonnet-4-6",
                "display_name": "Claude Sonnet 4.6",
                "provider": "anthropic",
                "status": "active",
                "surfaces": ["responses", "messages"],
                "context_window": 200000,
                "max_output_tokens": 64000,
                "input_modalities": ["text", "image"],
                "reasoning_efforts": ["low", "medium", "high"],
                "pricing": {"input": 3.0, "output": 15.0},
                "long_context_token_threshold": 200000,
                "long_context_pricing": {"input": 6.0, "output": 22.5},
                "byok_only": False,
                "policy_denial": None,
                "managed_aliases": ["claude-sonnet-latest"],
                "managed_alias": None,
                "requestable_models": [
                    {
                        "name": "anthropic:claude-sonnet-4-6",
                        "route": "anthropic:claude-sonnet-4-6",
                        "provider_display_name": "Anthropic",
                        "access_groups": ["default"],
                        "display_name": "Claude Sonnet 4.6",
                    }
                ],
                "benchmark_scores": {"swe-bench": 72.5},
                "description": "Verbose prose omitted in compact mode",
                "internal_metadata": {"raw": True},
            },
            {
                "id": "m-alias",
                "public_model_id": "claude-sonnet-latest",
                "display_name": "Claude Sonnet Latest",
                "provider": "anthropic",
                "managed_alias": "claude-sonnet-latest",
                "description": "Verbose alias description",
            },
            {
                "id": "m-denied",
                "public_model_id": "openai:gpt-denied",
                "status": "active",
                "policy_denial": {"reason": "blocked_by_org"},
                "requestable_models": [{"name": "openai:gpt-denied"}],
            },
            {
                "id": "m-inactive",
                "public_model_id": "openai:gpt-inactive",
                "status": "inactive",
                "requestable_models": [{"name": "openai:gpt-inactive"}],
            },
            {
                "id": "m-deprecated",
                "public_model_id": "openai:gpt-deprecated",
                "status": "deprecated",
                "requestable_models": [{"name": "openai:gpt-deprecated"}],
            },
            {
                "id": "m-replaced",
                "public_model_id": "openai:gpt-replaced",
                "status": "replaced",
                "requestable_models": [{"name": "openai:gpt-replaced"}],
            },
            {
                "id": "m-retired",
                "public_model_id": "openai:gpt-retired",
                "status": "retired",
                "requestable_models": [{"name": "openai:gpt-retired"}],
            },
            {
                "id": "m-unrequestable",
                "public_model_id": "openai:gpt-unrequestable",
                "status": "active",
                "policy_denial": None,
                "requestable_models": [],
            },
        ],
    }


def _mock_models_and_benchmarks(monkeypatch, **metadata) -> list[str]:
    seen: list[str] = []

    def get(self, path, **_kwargs):
        seen.append(path)
        if path == "/admin/models":
            return {**_sample_models_payload(), **metadata}
        if path == "/admin/benchmarks":
            return {
                "max_selections": 3,
                "data": [{"id": "swe-bench", "name": "SWE-bench"}],
            }
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(RouterUserClient, "get", get)
    return seen


def test_models_combines_models_and_benchmarks(monkeypatch):
    seen = _mock_models_and_benchmarks(monkeypatch)
    result = run("models")
    assert result.exit_code == 0, result.output
    assert seen == ["/admin/models", "/admin/benchmarks"]
    payload = answer(result)
    assert payload["benchmarks"] == [{"id": "swe-bench", "name": "SWE-bench"}]
    assert payload["coding_agent_recommended_model_ids"] == [
        "anthropic:claude-sonnet-4-6"
    ]
    assert "coding_agent_recommended_inventory_ids" not in payload
    assert len(payload["models"]) == len(_sample_models_payload()["data"])
    assert (
        payload["models"][0]["description"] == "Verbose prose omitted in compact mode"
    )


@pytest.mark.parametrize("flags", [(), ("--compact", "--callable-only")])
@pytest.mark.parametrize("inventory_ids", [["anthropic:claude-sonnet-4-6"], []])
def test_models_preserves_raw_and_resolved_recommendations(
    monkeypatch, flags, inventory_ids
):
    raw_ids = ["openai:gpt-denied", "claude-sonnet-4-6"]
    _mock_models_and_benchmarks(
        monkeypatch,
        coding_agent_recommended_model_ids=raw_ids,
        coding_agent_recommended_inventory_ids=inventory_ids,
    )
    result = run("models", *flags)
    assert result.exit_code == 0, result.output
    payload = answer(result)
    assert payload["coding_agent_recommended_model_ids"] == raw_ids
    assert payload["coding_agent_recommended_inventory_ids"] == inventory_ids


def test_models_callable_only_filters_non_callable_rows(monkeypatch):
    _mock_models_and_benchmarks(monkeypatch)
    result = run("models", "--callable-only")
    assert result.exit_code == 0, result.output
    ids = [row["id"] for row in answer(result)["models"]]
    assert ids == ["m-active", "m-alias"]


def test_models_compact_projects_selected_fields(monkeypatch):
    _mock_models_and_benchmarks(monkeypatch)
    result = run("models", "--compact")
    assert result.exit_code == 0, result.output
    models = answer(result)["models"]
    active = models[0]
    assert set(active.keys()) == {
        "id",
        "public_model_id",
        "display_name",
        "provider",
        "status",
        "surfaces",
        "context_window",
        "max_output_tokens",
        "input_modalities",
        "reasoning_efforts",
        "pricing",
        "long_context_token_threshold",
        "long_context_pricing",
        "byok_only",
        "policy_denial",
        "managed_aliases",
        "requestable_models",
        "benchmark_scores",
    }
    assert active["surfaces"] == ["responses", "messages"]
    assert active["requestable_models"] == [
        {
            "name": "anthropic:claude-sonnet-4-6",
            "route": "anthropic:claude-sonnet-4-6",
        }
    ]
    assert "managed_alias" not in active
    assert "description" not in active
    assert "internal_metadata" not in active

    alias_row = models[1]
    assert alias_row == {
        "id": "m-alias",
        "public_model_id": "claude-sonnet-latest",
        "display_name": "Claude Sonnet Latest",
        "provider": "anthropic",
        "managed_alias": "claude-sonnet-latest",
    }


def test_models_compact_trims_requestable_models_entries(monkeypatch):
    def get(self, path, **_kwargs):
        if path == "/admin/models":
            return {
                "data": [
                    {
                        "id": "m-mixed",
                        "public_model_id": "anthropic:claude-mixed",
                        "status": "active",
                        "surfaces": ["responses"],
                        "requestable_models": [
                            {
                                "name": "anthropic:claude-mixed",
                                "route": "anthropic:claude-mixed",
                                "provider_display_name": "Anthropic",
                                "access_groups": ["default", "beta"],
                            },
                            {
                                "name": "claude-mixed-alias",
                                "route": None,
                                "provider_display_name": "Anthropic",
                            },
                            {
                                "route": "anthropic:claude-route-only",
                                "access_groups": ["default"],
                            },
                            {
                                "name": "",
                                "route": None,
                                "provider_display_name": "Dropped",
                            },
                            {},
                            "legacy-string-entry",
                        ],
                    }
                ]
            }
        if path == "/admin/benchmarks":
            return {"data": []}
        raise AssertionError(f"Unexpected path {path}")

    monkeypatch.setattr(RouterUserClient, "get", get)
    result = run("models", "--compact")
    assert result.exit_code == 0, result.output
    model = answer(result)["models"][0]
    assert model["surfaces"] == ["responses"]
    assert model["requestable_models"] == [
        {
            "name": "anthropic:claude-mixed",
            "route": "anthropic:claude-mixed",
        },
        {"name": "claude-mixed-alias"},
        {"route": "anthropic:claude-route-only"},
        "legacy-string-entry",
    ]


def test_models_callable_only_and_compact_combined(monkeypatch):
    _mock_models_and_benchmarks(monkeypatch)
    result = run("models", "--callable-only", "--compact")
    assert result.exit_code == 0, result.output
    payload = answer(result)
    assert [row["id"] for row in payload["models"]] == ["m-active", "m-alias"]
    assert "description" not in payload["models"][0]
    assert "internal_metadata" not in payload["models"][0]
    assert "managed_alias" not in payload["models"][0]
    assert payload["models"][1]["managed_alias"] == "claude-sonnet-latest"
    assert payload["benchmarks"] == [{"id": "swe-bench", "name": "SWE-bench"}]
    assert payload["coding_agent_recommended_model_ids"] == [
        "anthropic:claude-sonnet-4-6"
    ]
