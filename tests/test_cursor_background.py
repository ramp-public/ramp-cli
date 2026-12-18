"""The background keeps Cursor's model list current without ever quitting it.

Only ``userAddedModels`` and ``modelOverrideEnabled`` change; the URL, the key
and the Keychain are never touched, and nothing is written while Cursor runs.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import replace as dataclass_replace

import pytest
from click.testing import CliRunner

from ramp_cli.commands import cursor, router_repo
from ramp_cli.commands import router as router_module
from ramp_cli.commands import router_schedule as schedule
from ramp_cli.commands import update as update_module
from ramp_cli.main import cli
from tests.test_router_cursor import _cursor_model

BASE_URL = "https://api.router.com/v1"
KEY = "rk_cursor"
CIPHERTEXT = '{"type":"Buffer","data":[1]}'
SERVED = [_cursor_model("ramp-opus-5-5", "claude-opus-5-5")]


@pytest.fixture
def cursor_setup(monkeypatch):
    """A Mac where configure wrote Cursor's settings, Cursor closed."""
    monkeypatch.setattr("sys.platform", "darwin")
    path = cursor.state_db_path()
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE ItemTable (key TEXT PRIMARY KEY, value BLOB)")
        db.execute(
            "INSERT INTO ItemTable VALUES (?, ?)",
            (
                cursor._SETTINGS_KEY,
                json.dumps({"aiSettings": {"userAddedModels": ["mine"]}}),
            ),
        )
    cursor.configure(
        KEY, BASE_URL, ["ramp-opus-5-5"], encrypt=lambda key, prompt=True: CIPHERTEXT
    )
    router_repo.bind_cursor(BASE_URL, KEY, cursor.user_dir())

    # From here on, nothing may reach the key or the Keychain.
    def keychain(*_args, **_kwargs):
        pytest.fail("touched the Keychain")

    monkeypatch.setattr(cursor, "encrypt_with_cursor", keychain)
    monkeypatch.setattr(cursor, "_keychain_password", keychain)
    served = list(SERVED)
    monkeypatch.setattr(
        router_module, "_fetch_cursor_models", lambda api_key, **kwargs: list(served)
    )
    return served


def _rows():
    with sqlite3.connect(cursor.state_db_path()) as db:
        return dict(db.execute("SELECT key, value FROM ItemTable"))


def _added():
    return json.loads(_rows()[cursor._SETTINGS_KEY])["aiSettings"]["userAddedModels"]


def test_a_closed_cursor_gets_new_models_without_its_key_being_touched(cursor_setup):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    before = _rows()
    result = router_module._refresh_cursor_models()
    assert result["changed"] is True
    assert result["model_names_added"] == ["ramp-grok-4-7"]
    assert _added() == ["mine", "ramp-opus-5-5", "ramp-grok-4-7"]
    settings = json.loads(_rows()[cursor._SETTINGS_KEY])
    assert settings["openAIBaseUrl"] == BASE_URL and settings["useOpenAIKey"] is True
    # Only the settings row changed: the key's secret and index are as they were.
    after = _rows()
    assert {k: v for k, v in after.items() if k != cursor._SETTINGS_KEY} == {
        k: v for k, v in before.items() if k != cursor._SETTINGS_KEY
    }
    # Nothing new: nothing written.
    assert router_module._refresh_cursor_models()["changed"] is False


def test_nothing_is_written_while_cursor_runs_until_it_closes(
    cursor_setup, monkeypatch
):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    monkeypatch.setattr(cursor, "running_pids", lambda: [4242])
    before = _rows()
    assert router_module._refresh_cursor_models() == {
        "client": "cursor",
        "pending": True,
    }
    assert _rows() == before
    # The agent waits on Cursor's processes, and writes once they are gone.
    schedule.save_state({"cursor_pending": True})
    monkeypatch.setattr(schedule, "agent_executable", lambda: "ramp-router-agent")
    router_module._write_agent_manifest([])
    manifest = json.loads(schedule.manifest_path().read_text())
    assert manifest["cursor_wait_pids"] == [4242]

    monkeypatch.setattr(cursor, "running_pids", lambda: [])
    state = router_module._retry_pending_cursor(schedule.load_state())
    assert "cursor_pending" not in state
    assert "ramp-grok-4-7" in _added()
    router_module._write_agent_manifest([])
    assert json.loads(schedule.manifest_path().read_text())["cursor_wait_pids"] == []


def test_a_cursor_opened_during_the_write_keeps_the_change_pending(
    cursor_setup, monkeypatch
):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    checks = iter([[], [4242]])  # closed before the write, open after it
    monkeypatch.setattr(cursor, "running_pids", lambda: next(checks, [4242]))
    schedule.save_state({"cursor_pending": True})
    assert router_module._refresh_cursor_models()["pending"] is True
    # Cursor may save its old list over this one on quit: the pass runs again.
    monkeypatch.setattr(cursor, "running_pids", lambda: [4242])
    assert router_module._retry_pending_cursor(schedule.load_state())["cursor_pending"]


def test_a_cursor_pointed_elsewhere_is_left_alone(cursor_setup):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    with sqlite3.connect(cursor.state_db_path()) as db:
        settings = json.loads(
            db.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (cursor._SETTINGS_KEY,)
            ).fetchone()[0]
        )
        settings["openAIBaseUrl"] = "https://api.openai.com/v1"
        db.execute(
            "UPDATE ItemTable SET value = ? WHERE key = ?",
            (json.dumps(settings), cursor._SETTINGS_KEY),
        )
    before = _rows()
    assert router_module._refresh_cursor_models()["skipped"] == "not_using_router"
    assert router_module._cursor_sync_connection() is None
    assert _rows() == before


def test_names_cursor_drops_after_a_launch_are_reported_not_re_added(cursor_setup):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    router_module._refresh_cursor_models()
    # Cursor's next launch deletes one of them.
    with sqlite3.connect(cursor.state_db_path()) as db:
        settings = json.loads(
            db.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (cursor._SETTINGS_KEY,)
            ).fetchone()[0]
        )
        settings["aiSettings"]["userAddedModels"].remove("ramp-grok-4-7")
        db.execute(
            "UPDATE ItemTable SET value = ? WHERE key = ?",
            (json.dumps(settings), cursor._SETTINGS_KEY),
        )
    result = router_module._refresh_cursor_models()
    assert result["model_names_dropped"] == ["ramp-grok-4-7"]
    assert any(
        "dropped ramp-grok-4-7" in line
        for line in router_module._cursor_refresh_lines(result)
    )
    assert "ramp-grok-4-7" not in _added()
    # Said once, and still not added back.
    again = router_module._refresh_cursor_models()
    assert again["changed"] is False and "model_names_dropped" not in again
    assert "ramp-grok-4-7" not in _added()


def _edit_settings(edit):
    _edit_settings_row(lambda settings: edit(settings["aiSettings"]))


def _enabled():
    return json.loads(_rows()[cursor._SETTINGS_KEY])["aiSettings"][
        "modelOverrideEnabled"
    ]


def _edit_settings_row(edit):
    with sqlite3.connect(cursor.state_db_path()) as db:
        settings = json.loads(
            db.execute(
                "SELECT value FROM ItemTable WHERE key = ?", (cursor._SETTINGS_KEY,)
            ).fetchone()[0]
        )
        edit(settings)
        db.execute(
            "UPDATE ItemTable SET value = ? WHERE key = ?",
            (json.dumps(settings), cursor._SETTINGS_KEY),
        )


def test_a_model_the_user_turned_off_stays_off(cursor_setup):
    _edit_settings(lambda ai: ai["modelOverrideEnabled"].remove("ramp-opus-5-5"))
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    assert router_module._refresh_cursor_models()["changed"] is True
    assert "ramp-grok-4-7" in _enabled()
    assert "ramp-opus-5-5" not in _enabled()


def test_a_cursor_with_its_openai_key_turned_off_is_left_alone(cursor_setup):
    _edit_settings_row(lambda settings: settings.update(useOpenAIKey=False))
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    before = _rows()
    assert router_module._refresh_cursor_models()["skipped"] == "not_using_router"
    assert _rows() == before


def test_a_dropped_name_stays_out_after_leaving_and_rejoining_the_list(cursor_setup):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    router_module._refresh_cursor_models()
    _edit_settings(lambda ai: ai["userAddedModels"].remove("ramp-grok-4-7"))
    router_module._refresh_cursor_models()
    # Router stops listing it while another change is written, then lists it again.
    cursor_setup[:] = [*SERVED, _cursor_model("ramp-kimi-k3", "kimi-k3")]
    router_module._refresh_cursor_models()
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    router_module._refresh_cursor_models()
    assert "ramp-grok-4-7" not in _added()


def test_a_name_dropped_while_router_omits_it_stays_out_when_it_returns(
    cursor_setup,
):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    router_module._refresh_cursor_models()

    def drop(ai):
        ai["userAddedModels"].remove("ramp-grok-4-7")
        ai["modelOverrideEnabled"].remove("ramp-grok-4-7")

    _edit_settings(drop)
    cursor_setup.pop()
    assert router_module._refresh_cursor_models()["changed"] is False
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    router_module._refresh_cursor_models()
    assert "ramp-grok-4-7" not in _added()


def test_a_failed_pass_is_retried_on_the_backoff(cursor_setup, monkeypatch):
    def unreachable(*_args, **_kwargs):
        raise router_module.click.ClickException("We couldn't reach Ramp Router.")

    monkeypatch.setattr(router_module, "_fetch_cursor_models", unreachable)
    state = router_module._retry_pending_cursor({"cursor_pending": True})
    # Cursor is closed, so there is no process to watch: a deadline instead.
    assert state["cursor_pending"] is True
    assert isinstance(state["retry_after"], float)
    digest = router_module._SyncConnection(BASE_URL, KEY).digest
    assert state["retry_connections"] == [digest]
    # Another setup's retry that is already due stays due for the tick after.
    due = {"cursor_pending": True, "retry_connections": ["other"], "retry_after": 1.0}
    state = router_module._retry_pending_cursor(due)
    assert state["retry_after"] == 1.0
    assert state["retry_connections"] == sorted(["other", digest])


def test_ramp_router_refresh_writes_a_closed_cursor_and_queues_an_open_one(
    cursor_setup, monkeypatch
):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert result.exit_code == 0, result.output
    assert "ramp-grok-4-7" in _added()

    cursor_setup.append(_cursor_model("ramp-kimi-k3", "kimi-k3"))
    monkeypatch.setattr(cursor, "running_pids", lambda: [4242])
    before = _rows()
    result = CliRunner().invoke(cli, ["--human", "router", "refresh"])
    assert result.exit_code == 0, result.output
    assert "Cursor is open" in result.output
    assert _rows() == before
    assert schedule.load_state().get("cursor_pending") is True


def test_the_scheduled_sync_waits_for_cursor_to_close_then_writes(
    cursor_setup, monkeypatch
):
    pids = [4242]
    monkeypatch.setattr(cursor, "running_pids", lambda: list(pids))
    monkeypatch.setattr(schedule, "background_enabled", lambda: True)
    monkeypatch.setattr(schedule, "install", lambda: None)
    monkeypatch.setattr(router_module, "_reconcile_helper_endpoints", lambda: None)
    monkeypatch.setattr(
        router_module, "_fetch_sync_version", lambda *_: ("ok", "v2", False)
    )
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    before = _rows()

    def sync():
        result = CliRunner().invoke(cli, ["router", "sync", "--scheduled"])
        assert result.exit_code == 0, result.output

    sync()  # Router's version moved, but Cursor is open: queued
    assert _rows() == before
    assert schedule.load_state().get("cursor_pending") is True

    pids.clear()
    sync()  # Cursor closed; Router's version is unchanged
    assert "ramp-grok-4-7" in _added()
    assert "cursor_pending" not in schedule.load_state()


def test_a_configure_during_the_pass_wins(cursor_setup, monkeypatch):
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    fetch = router_module._fetch_cursor_models

    def configure_meanwhile(*args, **kwargs):
        models = fetch(*args, **kwargs)
        cursor.configure(
            KEY,
            BASE_URL,
            ["ramp-opus-5-5"],
            encrypt=lambda key, prompt=True: CIPHERTEXT,
            model_scope={"view": "compact", "efforts": True},
        )
        return models

    monkeypatch.setattr(router_module, "_fetch_cursor_models", configure_meanwhile)
    assert router_module._refresh_cursor_models()["skipped"] == "set_up_again"
    assert "ramp-grok-4-7" not in _added()
    assert cursor.saved_model_scope() == {"view": "compact", "efforts": True}


def test_saying_yes_to_model_updates_does_not_turn_on_tagging(monkeypatch):
    enabled = []
    monkeypatch.setattr("sys.platform", "darwin")
    monkeypatch.setattr(schedule, "background_enabled", lambda: False)
    monkeypatch.setattr(schedule, "opted_out", lambda: False)
    monkeypatch.setattr(router_repo, "service_supported", lambda: True)
    monkeypatch.setattr(schedule, "enable_background", lambda: enabled.append(True))
    monkeypatch.setattr(
        router_repo, "enable", lambda *a, **k: pytest.fail("turned on tagging")
    )
    monkeypatch.setattr(router_module.click, "confirm", lambda *a, **k: True)
    router_module._offer_cursor_background_updates(None)
    assert enabled == [True]


def test_a_cursor_set_up_in_its_own_folder_is_kept_without_the_variable(
    cursor_setup, monkeypatch
):
    # The scheduled job doesn't have the RAMP_CURSOR_USER_DIR setup ran with.
    monkeypatch.delenv(cursor.USER_DIR_ENV)
    cursor_setup.append(_cursor_model("ramp-grok-4-7", "grok-4.7"))
    assert router_module._refresh_cursor_models()["changed"] is True
    # ramp update also finds it, so it still runs the refresh.
    assert update_module._cursor_list_kept() is True
    monkeypatch.setenv(cursor.USER_DIR_ENV, str(router_repo.cursor_bound_user_dir()))
    assert "ramp-grok-4-7" in _added()


def _tick(monkeypatch, state, *, cursor_check="ok"):
    connection = router_module._SyncConnection(BASE_URL, KEY)
    other = router_module._SyncConnection("https://other.example/v1", "rk_other")
    outcomes = {connection.digest: cursor_check, other.digest: "ok"}
    monkeypatch.setattr(
        router_module,
        "_connection_version",
        lambda conn, stored=None: (outcomes[conn.digest], "v2"),
    )
    monkeypatch.setattr(router_module, "refresh_version_cache", lambda: None)
    monkeypatch.setattr(router_module, "touch_cooldown", lambda: None)
    ctx = router_module.click.Context(cli, obj={"format": "json", "env": "prod"})
    router_module._scheduled_tick(ctx, [connection, other], state)
    return schedule.load_state()


def test_a_queued_change_survives_a_run_that_skips_cursors_connection(
    cursor_setup, monkeypatch
):
    monkeypatch.setattr(router_module, "_refresh_clients", lambda *a, **k: [])
    state = _tick(
        monkeypatch,
        {"cursor_pending": True},
        cursor_check=router_module._SYNC_UNAVAILABLE,
    )
    assert state["cursor_pending"] is True


def test_a_failing_cursor_pass_backs_off_longer_each_time(cursor_setup, monkeypatch):
    monkeypatch.setattr(
        router_module,
        "_refresh_clients",
        lambda *a, **k: [{"client": router_module.CURSOR_CLIENT, "error": "down"}],
    )
    state = _tick(monkeypatch, {"retry_delay": 3600.0, "retry_after": 1.0})
    assert state["retry_delay"] == 7200.0


def test_a_queued_change_is_due_once_cursor_has_closed(cursor_setup, monkeypatch):
    monkeypatch.setattr(schedule, "agent_executable", lambda *a: cursor.user_dir())
    schedule.save_state({"cursor_pending": True, "last_full_refresh": 1e12})
    router_module._write_agent_manifest(router_module._scheduled_sync_connections())
    manifest = json.loads(schedule.manifest_path().read_text())
    assert manifest["cursor_wait_pids"] == []
    assert manifest["due_at"] < 1e12
    # With Cursor's key turned off nothing is left to write: no rerun loop.
    _edit_settings_row(lambda settings: settings.update(useOpenAIKey=False))
    router_module._write_agent_manifest(router_module._scheduled_sync_connections())
    manifest = json.loads(schedule.manifest_path().read_text())
    assert manifest["due_at"] > time.time() + 3000


def test_a_revoked_cursor_key_does_not_loop_with_another_healthy_connection(
    cursor_setup, monkeypatch
):
    monkeypatch.setattr(schedule, "agent_executable", lambda *a: cursor.user_dir())
    cursor_conn = router_module._SyncConnection(BASE_URL, KEY)
    other = router_module._SyncConnection("https://other.example/v1", "rk_other")
    calls = 0

    def fail_if_called(*_args, **_kwargs):
        nonlocal calls
        calls += 1
        return {"client": router_module.CURSOR_CLIENT, "error": "revoked"}

    monkeypatch.setattr(router_module, "_refresh_cursor_models", fail_if_called)
    now = time.time()
    state = {
        "cursor_pending": True,
        "last_full_refresh": now,
        "revoked": {cursor_conn.digest: now},
    }
    schedule.save_state(state)
    # Revoked Cursor key stays in its cooldown instead of re-fetching models.
    assert router_module._retry_pending_cursor(state) == state
    assert calls == 0
    # Even with another healthy connection, manifest does not force immediate rerun.
    router_module._write_agent_manifest([cursor_conn, other])
    manifest = json.loads(schedule.manifest_path().read_text())
    assert manifest["due_at"] >= now + schedule.SCHEDULED_SYNC_SECONDS


def test_a_refresh_keeps_chosen_levels_with_the_opt_in(cursor_setup, monkeypatch):
    cursor.configure(
        KEY,
        BASE_URL,
        ["ramp-opus-5-5"],
        encrypt=lambda key, prompt=True: CIPHERTEXT,
        model_scope={"view": "all", "efforts": True, "effort_levels": ["low"]},
    )
    asked = []

    def fetch(api_key, **kwargs):
        asked.append(kwargs.get("every_level"))
        return [
            _cursor_model("ramp-opus-5-5", "claude-opus-5-5"),
            _cursor_model(
                "ramp-opus-5-5-low", variant_of="ramp-opus-5-5", effort="low"
            ),
            dataclass_replace(
                _cursor_model(
                    "ramp-opus-5-5-xhigh", variant_of="ramp-opus-5-5", effort="xhigh"
                ),
                recommended_effort=True,
            ),
        ]

    monkeypatch.setattr(router_module, "_fetch_cursor_models", fetch)
    router_module._refresh_cursor_models()
    assert asked == [True]
    assert _added() == ["mine", "ramp-opus-5-5", "ramp-opus-5-5-low"]
    assert cursor.saved_model_scope()["effort_levels"] == ["low"]
