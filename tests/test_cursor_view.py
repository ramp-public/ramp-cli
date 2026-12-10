"""Cursor setup writes Router's Cursor view as served, and upgrades 0.2.108.

Router computes every name Cursor lists; setup copies the ids. These tests
run the real configure command against recorded responses and a simulated
Cursor database.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from ramp_cli.commands import cursor, cursor_models
from ramp_cli.commands import router as router_module
from ramp_cli.main import cli

FIXTURES = Path(__file__).parent / "fixtures"
VIEW = json.loads((FIXTURES / "cursor_view.json").read_text())
LEGACY = json.loads((FIXTURES / "cursor_0_2_108.json").read_text())
CIPHERTEXT = '{"type":"Buffer","data":[1]}'
BASE_URL = "https://api.router.com/v1"


def _builtin(name, vendor, **extra):
    return {
        "name": name,
        "vendor": {"id": 1, "displayName": vendor},
        "idAliases": extra.get("aliases", []),
        "legacySlugs": extra.get("slugs", []),
        "defaultOn": True,
    }


# Cursor's own models, as Cursor 3.x caches them: every name it took back
# from setup on internal Router in November 2026, plus its Claude names.
CURSOR_BUILTINS = [
    _builtin(name, vendor)
    for vendor, names in {
        "OpenAI": ["gpt-6.2-astra", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-6-luna"],
        "Google": ["gemini-4-argon", "gemini-4-carbon", "gemini-3.8-flash"],
        "Cursor": ["grok-4.7", "default", "composer-3"],
        "ZAI": ["glm-5p3", "glm-5p3-flash"],
        "Moonshot": ["kimi-k3", "kimi-k3-fast"],
        "Anthropic": ["claude-opus-5-5", "claude-sonnet-5-5", "claude-fable-5-2"],
    }.items()
    for name in names
]


@pytest.fixture
def served(monkeypatch):
    """Serve ``served.view`` for the Cursor view and record each request."""

    class Served:
        view: object = None
        requests: list[dict] = []

    state = Served()
    state.requests = []

    def get(url, headers=None, **_kwargs):
        state.requests.append({"url": url, **(headers or {})})
        payload = state.view(headers) if callable(state.view) else state.view
        return httpx.Response(200, json=payload, request=httpx.Request("GET", url))

    monkeypatch.setattr(router_module.httpx, "get", get)
    monkeypatch.setattr(router_module, "_router_fallback_model", lambda *a: None)
    monkeypatch.setattr(router_module, "_fetch_configure_summary", lambda *a, **k: None)
    monkeypatch.setattr(router_module, "_copy_to_clipboard", lambda text: True)
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(
        cursor, "encrypt_with_cursor", lambda key, prompt=True: CIPHERTEXT
    )
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", BASE_URL)
    return state


def _cursor_db(rows: dict[str, str]) -> Path:
    path = cursor.state_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)")
        db.executemany("INSERT INTO ItemTable VALUES (?, ?)", rows.items())
    return path


def _fresh_cursor(**ai_settings) -> Path:
    settings = {"aiSettings": ai_settings, "availableDefaultModels2": CURSOR_BUILTINS}
    return _cursor_db({cursor._SETTINGS_KEY: json.dumps(settings)})


def _rows(path: Path) -> dict[str, str]:
    with sqlite3.connect(path) as db:
        return dict(db.execute("SELECT key, value FROM ItemTable"))


def _lists(path: Path) -> tuple[list[str], list[str]]:
    ai = json.loads(_rows(path)[cursor._SETTINGS_KEY]).get("aiSettings", {})
    return ai.get("userAddedModels", []), ai.get("modelOverrideEnabled", [])


def _configure(*flags):
    result = CliRunner().invoke(
        cli,
        ["--agent", "router", "configure", "cursor", "--api-key", "router-key", *flags],
    )
    assert result.exit_code == 0, result.output
    return json.loads(result.output)["data"][0]


@pytest.mark.parametrize("view", ["compact", "all"])
@pytest.mark.parametrize("efforts", ["on", "off"])
def test_the_recorded_view_is_written_as_served(served, view, efforts):
    served.view = VIEW[view]
    db = _fresh_cursor(userAddedModels=["mine"])
    result = _configure("--cursor-models", view, "--cursor-efforts", efforts)

    rows = VIEW[view]["data"]
    wanted = [
        row["id"]
        for row in rows
        if efforts == "on" or not row["router"]["cursor"]["variant_of"]
    ]
    added, enabled = _lists(db)
    # Exactly Router's ids, in Router's order, after what the user had.
    assert added == ["mine", *wanted]
    assert enabled == wanted
    builtin = cursor.builtin_names({"availableDefaultModels2": CURSOR_BUILTINS})
    assert not [name for name in added if name.startswith("claude-")]
    assert not set(added) & builtin
    assert "builtin_collisions" not in result
    # One request for the view, asking for Cursor's names and the chosen list.
    (request,) = [r for r in served.requests if r["url"].endswith("/models")]
    assert request["X-Gateway-Client"] == "cursor"
    assert request["X-Gateway-Model-View"] == view


def test_a_name_cursor_ships_is_never_written(served):
    # A Router bug: the view lists one of Cursor's own names.
    served.view = {
        "data": [
            *VIEW["compact"]["data"][:1],
            {"id": "gemini-4-argon", "router": {"cursor": {"base_model": "x"}}},
        ]
    }
    db = _fresh_cursor()
    result = _configure()
    assert "gemini-4-argon" not in _lists(db)[0]
    assert result["builtin_collisions"] == ["gemini-4-argon"]


def test_a_router_without_the_view_leaves_cursor_untouched(served):
    # An older Router ignores the client header and answers with its catalog.
    served.view = {"object": "list", "data": [{"id": "gpt-6.1-sol", "router": {}}]}
    db = _fresh_cursor(userAddedModels=["mine"])
    before = _rows(db)
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "cursor", "--api-key", "router-key"]
    )
    assert result.exit_code == 1
    assert "Router needs updating" in result.output
    assert _rows(db) == before
    assert not cursor.has_receipt()


def test_names_and_toggles_the_user_owns_are_never_removed(served):
    served.view = lambda headers: VIEW[headers["X-Gateway-Model-View"]]
    # The user's own model, a toggle they turned on, and a Router name they
    # had typed in by hand before setup.
    db = _fresh_cursor(
        userAddedModels=["mine", "ramp-opus-5-5"],
        modelOverrideEnabled=["default", "ramp-opus-5-5"],
    )
    _configure("--cursor-models", "all")
    # Narrowing the list takes out only what setup added.
    _configure("--cursor-models", "compact")
    added, enabled = _lists(db)
    assert "ramp-gpt-6-astra" in added
    assert {"mine", "ramp-opus-5-5"} <= set(added)
    assert {"default", "ramp-opus-5-5"} <= set(enabled)
    only_in_all = {row["id"] for row in VIEW["all"]["data"]} - {
        row["id"] for row in VIEW["compact"]["data"]
    }
    assert not only_in_all & set(added)
    assert cursor.unconfigure() is True
    assert _lists(db) == (["mine", "ramp-opus-5-5"], ["default", "ramp-opus-5-5"])


def _upgrade_from_0_2_108() -> Path:
    """A Mac as 0.2.108 left it: its receipts, and Cursor after a launch."""
    db = _cursor_db(LEGACY["after_0_2_108"])
    (cursor.user_dir() / "cursor-router-state.json").write_text(
        json.dumps(LEGACY["receipt"])
    )
    path = cursor_models.legacy_variants_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(LEGACY["variants_receipt"]))
    return db


def test_an_upgrade_keeps_the_variants_it_chose_under_routers_names(served):
    served.view = VIEW["compact"]
    db = _upgrade_from_0_2_108()
    result = _configure()

    # 0.2.108 listed variants, so this machine opted in: saved as on.
    assert result["model_scope"] == {"view": "compact", "efforts": True}
    assert cursor.saved_model_scope() == {"view": "compact", "efforts": True}
    # Matched by model and effort, not by spelling: the dotted GPT variant
    # becomes the view's dashed one, and raw names become Router's.
    assert result["model_names_renamed"] == {
        "gpt-6.1-sol": "ramp-gpt-6-1-sol",
        "gemini-4-argon": "ramp-gemini-4-argon",
        "grok-4.7": "ramp-grok-4-7",
        "glm-5p3": "ramp-glm-5p3",
        "ramp-gpt-6.1-sol-high": "ramp-gpt-6-1-sol-high",
    }
    added, enabled = _lists(db)
    for name in ("ramp-gpt-6-1-sol-high", "ramp-opus-5-5-xhigh"):
        assert name in added and name in enabled
    assert "ramp-gpt-6.1-sol-high" not in added + enabled
    # Raw names setup turned on would reach Cursor's own models: off now.
    # The user's own toggles, gpt-6.1-sol among them, stay on.
    assert not {"gemini-4-argon", "grok-4.7", "glm-5p3"} & set(enabled)
    assert {"mine", "gpt-6.1-sol", "default"} <= set(enabled)
    assert not cursor_models.legacy_variants_path().exists()

    # The next run has nothing left to migrate and keeps the saved choice.
    again = _configure()
    assert "model_names_renamed" not in again and "migrated" not in again
    assert _lists(db) == (added, enabled)

    # Unconfigure gives back Cursor exactly as it was before 0.2.108.
    assert cursor.unconfigure() is True
    assert _rows(db) == LEGACY["before"]


def test_a_fresh_setup_leaves_effort_variants_off(served):
    served.view = VIEW["compact"]
    db = _fresh_cursor()
    result = _configure()
    assert result["model_scope"]["efforts"] is False
    assert not [name for name in _lists(db)[0] if name.endswith(("-high", "-xhigh"))]
    assert result["note_lines"] == [router_module._CURSOR_EFFORTS_HINT]


def test_an_upgrade_leaves_variants_the_user_typed_in_alone(served):
    # 0.2.108's steps had some users type a variant into Cursor themselves:
    # its variants receipt names it, its settings receipt doesn't.
    served.view = VIEW["compact"]
    db = _upgrade_from_0_2_108()
    with sqlite3.connect(db) as connection:
        settings = json.loads(LEGACY["after_0_2_108"][cursor._SETTINGS_KEY])
        settings["aiSettings"]["userAddedModels"].append("ramp-fable-5-2-high")
        settings["aiSettings"]["modelOverrideEnabled"].append("ramp-fable-5-2-high")
        connection.execute(
            "UPDATE ItemTable SET value = ? WHERE key = ?",
            (json.dumps(settings), cursor._SETTINGS_KEY),
        )
    variants = json.loads(json.dumps(LEGACY["variants_receipt"]))
    variants["accounts"][0]["variants"]["ramp-fable-5-2-high"] = {
        "model": "claude-fable-5-2",
        "effort": "high",
        "created": True,
    }
    cursor_models.legacy_variants_path().write_text(json.dumps(variants))
    _configure("--cursor-models", "compact", "--cursor-efforts", "off")
    assert "ramp-fable-5-2-high" in _lists(db)[0]
    assert cursor.unconfigure() is True
    added, enabled = _lists(db)
    assert "ramp-fable-5-2-high" in added and "ramp-fable-5-2-high" in enabled


def test_the_retired_prune_command_still_answers_in_json():
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "cursor",
            "prune-variants",
            "--base-url",
            "https://router.example.test/v1",
            "--yes",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)["data"][0]
    assert payload["orphans"] == [] and payload["deleted"] == []


@pytest.mark.parametrize("platform", ["darwin", "win32"])
def test_unconfigure_never_writes_while_cursor_runs(served, monkeypatch, platform):
    monkeypatch.setattr("sys.platform", platform)
    served.view = VIEW["compact"]
    db = _fresh_cursor(userAddedModels=["mine"])
    _configure()
    configured = _rows(db)
    pids = [4242]
    monkeypatch.setattr(cursor, "running_pids", lambda: list(pids))

    def unconfigure():
        return CliRunner().invoke(cli, ["--human", "router", "unconfigure", "cursor"])

    # Nobody to ask: Cursor stays open and nothing is restored.
    result = unconfigure()
    assert result.exit_code != 0
    assert "Cursor is open" in result.output
    assert _rows(db) == configured and cursor.has_receipt()

    # Asked, and yes: Cursor is quit, restored, then reopened.
    reopened = []
    monkeypatch.setattr(router_module, "_can_prompt", lambda *a: True)
    monkeypatch.setattr(router_module.click, "confirm", lambda *a, **k: True)
    monkeypatch.setattr(cursor, "runs_inside_cursor", lambda: False)
    monkeypatch.setattr(cursor, "request_quit", lambda *a, **k: pids.clear() or "quit")
    monkeypatch.setattr(cursor, "reopen", lambda: reopened.append(True) or True)
    result = unconfigure()
    assert result.exit_code == 0, result.output
    assert ("macOS asks" in result.output) == (platform == "darwin")
    assert not cursor.has_receipt() and reopened == [True]
    assert _lists(db) == (["mine"], [])


def test_an_upgrade_names_the_variants_router_no_longer_offers(served):
    # gpt-6.1-sol isn't Recommended here, so the view has no variant for it.
    served.view = {
        **VIEW["compact"],
        "data": [
            row
            for row in VIEW["compact"]["data"]
            if row["id"] != "ramp-gpt-6-1-sol-high"
        ],
    }
    _upgrade_from_0_2_108()
    # Efforts off: the Claude variant Router still offers goes by choice, so
    # only the one Router has no row for is named.
    result = _configure("--cursor-efforts", "off")
    assert result["effort_variants_removed"] == ["ramp-gpt-6.1-sol-high"]
    assert "effort_variants_removed" not in _configure()


# === Effort names: none, Router's recommended ones, or chosen levels ===


def _row(identifier, base, effort=None, of=None, marked=False, recommended=True):
    meta = {
        "base_model": base,
        "reasoning_effort": effort,
        "variant_of": of,
        "recommended": recommended,
    }
    if marked:
        # As Router sends it: only when true, and only with the opt-in.
        meta["recommended_effort"] = True
    return {"id": identifier, "router": {"cursor": meta}}


_OPT_IN_ROWS = [
    _row("ramp-claude-opus-5-5", "claude-opus-5-5"),
    _row("ramp-claude-opus-5-5-low", "claude-opus-5-5", "low", "ramp-claude-opus-5-5"),
    _row(
        "ramp-claude-opus-5-5-xhigh",
        "claude-opus-5-5",
        "xhigh",
        "ramp-claude-opus-5-5",
        marked=True,
    ),
    _row("ramp-gpt-6-1-sol", "gpt-6.1-sol"),
    _row("ramp-gpt-6-1-sol-low", "gpt-6.1-sol", "low", "ramp-gpt-6-1-sol"),
    _row("ramp-gpt-6-1-sol-high", "gpt-6.1-sol", "high", "ramp-gpt-6-1-sol", True),
    # Router recommends no variant of Terra: it gets none at any level.
    _row("ramp-gpt-6-1-terra", "gpt-6.1-terra", recommended=False),
    _row(
        "ramp-gpt-6-1-terra-low",
        "gpt-6.1-terra",
        "low",
        "ramp-gpt-6-1-terra",
        recommended=False,
    ),
]
# Today's Router, or one ignoring the opt-in: its recommended variants alone,
# unmarked.
_DEFAULT_ROWS = [
    _row(r["id"], c["base_model"], c["reasoning_effort"], c["variant_of"])
    for r in _OPT_IN_ROWS
    for c in [r["router"]["cursor"]]
    if not c["variant_of"] or c.get("recommended_effort")
    if c["recommended"]
]
_BASES = ["ramp-claude-opus-5-5", "ramp-gpt-6-1-sol", "ramp-gpt-6-1-terra"]


def _efforts_view(headers):
    every = (headers or {}).get(cursor_models.EFFORTS_HEADER) == "all"
    rows = _OPT_IN_ROWS if every else _DEFAULT_ROWS
    return {"data": rows}


@pytest.mark.parametrize(
    ("rows", "levels", "variants"),
    [
        (_DEFAULT_ROWS, "off", []),
        (
            _DEFAULT_ROWS,
            "recommended",
            ["ramp-claude-opus-5-5-xhigh", "ramp-gpt-6-1-sol-high"],
        ),
        # Below-default levels for each model Router recommends a variant of.
        (
            _OPT_IN_ROWS,
            ("low",),
            ["ramp-claude-opus-5-5-low", "ramp-gpt-6-1-sol-low"],
        ),
        # Today's Router marks none: every variant it lists is recommended.
        (_DEFAULT_ROWS, ("xhigh", "max"), ["ramp-claude-opus-5-5-xhigh"]),
    ],
)
def test_effort_names_follow_the_chosen_levels(rows, levels, variants):
    scope = cursor_models.ModelScope(
        efforts=levels != "off",
        effort_levels=levels if isinstance(levels, tuple) else None,
    )
    names = cursor_models.names(cursor_models.parse_view({"data": rows}), scope)
    assert [name for name in names if name not in _BASES] == variants


@pytest.mark.parametrize(
    ("flag", "variants", "saved"),
    [
        # "on" is "recommended": no opt-in, saved as older releases read it.
        ("on", ["ramp-claude-opus-5-5-xhigh", "ramp-gpt-6-1-sol-high"], {}),
        (
            "LOW",
            ["ramp-claude-opus-5-5-low", "ramp-gpt-6-1-sol-low"],
            {"effort_levels": ["low"]},
        ),
    ],
)
def test_effort_flags_ask_for_every_level_only_for_chosen_levels(
    served, flag, variants, saved
):
    served.view = _efforts_view
    db = _fresh_cursor()
    result = _configure("--cursor-models", "all", "--cursor-efforts", flag)
    added, _enabled = _lists(db)
    assert [name for name in added if name not in _BASES] == variants
    (request,) = [r for r in served.requests if r["url"].endswith("/models")]
    assert (cursor_models.EFFORTS_HEADER in request) == bool(saved)
    assert cursor.saved_model_scope() == {"view": "all", "efforts": True, **saved}
    assert result["model_scope"] == cursor.saved_model_scope()


@pytest.mark.parametrize(
    ("flag", "message"),
    [
        ("high,ultra", "none, minimal, low, medium, high, xhigh, max"),
        # "none" alone reads as no effort names, which "off" is.
        ("none", "did you mean 'off'?"),
    ],
)
def test_bad_effort_flags_stop_before_cursor_is_written(served, flag, message):
    served.view = _efforts_view
    db = _fresh_cursor(userAddedModels=["mine"])
    before = _rows(db)
    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "cursor",
            "--api-key",
            "k",
            "--cursor-efforts",
            flag,
        ],
    )
    assert result.exit_code == 2
    assert message in " ".join(result.output.split())
    assert _rows(db) == before


def test_saved_scopes_read_old_and_chosen_levels():
    # As older releases saved it: the efforts switch alone.
    for efforts in (True, False):
        assert cursor_models.ModelScope.from_json(
            {"view": "all", "efforts": efforts}
        ) == cursor_models.ModelScope(view="all", efforts=efforts)
    chosen = cursor_models.ModelScope(efforts=True, effort_levels=("xhigh", "low"))
    assert chosen.to_json() == {
        "view": "all",
        "efforts": True,
        "effort_levels": ["low", "xhigh"],
    }
    assert cursor_models.ModelScope.from_json(chosen.to_json()) == chosen


_REAL_PICK_SCOPE = router_module._pick_cursor_model_scope


def _answer(value):
    return type("Question", (), {"ask": lambda self: value})()


@pytest.mark.parametrize(
    ("saved", "current"),
    [
        (cursor_models.ModelScope(view="all"), "No (current)"),
        (
            cursor_models.ModelScope(view="all", efforts=True),
            "Yes, at high and xhigh (current)",
        ),
        (
            cursor_models.ModelScope(
                view="all", efforts=True, effort_levels=("low", "high")
            ),
            "Yes, at low and high (current)",
        ),
    ],
)
def test_one_enter_keeps_the_saved_effort_choice(monkeypatch, saved, current):
    defaults = []

    def select(message, choices, default=None, **_kwargs):
        defaults.append(next(c.title for c in choices if c.value == default))
        return _answer(default)

    monkeypatch.setattr(router_module.questionary, "select", select)
    monkeypatch.setattr(
        router_module,
        "_agent_checkbox",
        lambda *a, **k: pytest.fail("asked for levels"),
    )
    assert _REAL_PICK_SCOPE(saved) == saved
    assert defaults[1] == current


@pytest.mark.parametrize("cancelled", ["efforts", "levels"])
def test_cancelling_an_effort_question_leaves_cursor_untouched(
    served, monkeypatch, cancelled
):
    served.view = _efforts_view
    db = _fresh_cursor(userAddedModels=["mine"])
    before = _rows(db)
    monkeypatch.setattr(router_module, "_pick_cursor_model_scope", _REAL_PICK_SCOPE)
    monkeypatch.setattr(router_module, "_can_prompt", lambda *a: True)

    def select(message, choices, default=None, **_kwargs):
        if message.startswith("Which models"):
            return _answer(default)
        return _answer(None if cancelled == "efforts" else "choose")

    monkeypatch.setattr(router_module.questionary, "select", select)
    monkeypatch.setattr(router_module, "_agent_checkbox", lambda *a, **k: _answer(None))
    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "cursor", "--api-key", "k"]
    )
    assert result.exit_code != 0 and "Aborted" in result.output
    assert _rows(db) == before and not cursor.has_receipt()
    assert not served.requests


_DOWN, _ENTER = "\x1b[B", "\r"


@pytest.mark.parametrize(
    ("level_keys", "expected"),
    [
        # Enter toggles: low on, high off, xhigh off, max on, then Submit.
        (
            _DOWN * 2
            + _ENTER
            + _DOWN * 2
            + _ENTER
            + _DOWN
            + _ENTER
            + _DOWN
            + _ENTER
            + _DOWN
            + _ENTER,
            cursor_models.ModelScope(
                view="compact", efforts=True, effort_levels=("low", "max")
            ),
        ),
        # Submit right away keeps the preselected high and xhigh.
        (_DOWN * 7 + _ENTER, cursor_models.ModelScope(view="compact", efforts=True)),
        # Ctrl-C cancels.
        ("\x03", None),
    ],
)
def test_effort_levels_toggle_until_submit(level_keys, expected):
    saved = cursor_models.ModelScope(view="compact", efforts=True)
    with (
        create_pipe_input() as pipe,
        create_app_session(input=pipe, output=DummyOutput()),
    ):
        # "Yes, choose levels…" sits below the current answer.
        pipe.send_text(_DOWN + _ENTER + level_keys)
        assert router_module._pick_cursor_efforts(saved, first_run=False) == expected
