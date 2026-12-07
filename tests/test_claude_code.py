"""Claude Code configuration must be reversible and must not disturb the user."""

import json
import stat

import click
import httpx
import pytest
from click.testing import CliRunner

import ramp_cli.commands.claude_code as claude_code
import ramp_cli.commands.router as router_module
from ramp_cli import __version__
from ramp_cli.main import cli
from tests.platform_support import assert_mode
from tests.test_router import _WINDOWS_RAMP, _simulate_windows

_STATUS_LINE_IS_POSIX_ONLY = pytest.mark.posix_only(
    reason="checks the POSIX status line command; Windows writes its own, tested below"
)


def _router_metadata(identifier):
    return {
        "schema_version": 1,
        "request_name": identifier,
        "display_name": identifier,
        "description": "",
        "listing": {"order": 0},
        "limits": {"context_window": 128000, "max_output_tokens": 16384},
        "capabilities": {
            "modalities": {"input": ["text", "image"]},
            "tools": {"supported": True},
            "reasoning": {"efforts": [], "default_effort": ""},
        },
    }


def _mock_models(monkeypatch, models=None, caps=None):
    models = models or [{"id": "gpt-5.4", "owned_by": "openai"}]
    # Router describes every model it serves, and the CLI now requires it.
    models = [
        {**model, "router": model.get("router", _router_metadata(model["id"]))}
        for model in models
    ]
    seen = []

    def get(url, *, headers, timeout):
        seen.append(headers)
        marked = caps and headers.get("X-Gateway-Client") == "claude-code"
        return httpx.Response(
            200,
            json={"data": models},
            headers={"X-Router-Context-Window-Caps": caps} if marked else {},
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)
    return seen


def test_settings_live_in_the_user_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Path.home() reads USERPROFILE on Windows.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert claude_code.settings_path() == tmp_path / ".claude" / "settings.json"

    # An isolated config directory is how a test run or a second profile keeps
    # its settings separate, so it has to win.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    assert claude_code.settings_path() == tmp_path / "elsewhere" / "settings.json"


def test_user_config_sits_beside_the_configured_settings(monkeypatch, tmp_path):
    # Claude Code keeps ~/.claude.json in the home directory itself, not under
    # ~/.claude where the settings live.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    # Path.home() reads USERPROFILE on Windows.
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    assert claude_code.user_config_path() == tmp_path / ".claude.json"

    # With an isolated config directory, the file moves to that root.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "elsewhere"))
    assert claude_code.user_config_path() == tmp_path / "elsewhere" / ".claude.json"


def test_scrub_removes_only_stale_fable_verdicts(tmp_path):
    path = tmp_path / ".claude.json"
    path.write_text(
        json.dumps(
            {
                "modelAccessCache": [
                    {"apiName": "claude-fable-5", "entitled": False},
                    {"apiName": "claude-fable-5-20260801", "entitled": False},
                    {"apiName": "claude-opus-5", "entitled": True},
                    {"apiName": "claude-fable-5", "entitled": True},
                ],
                "numStartups": 7,
            }
        ),
        encoding="utf-8",
    )

    assert claude_code.scrub_stale_fable_access(path)

    config = json.loads(path.read_text(encoding="utf-8"))
    # Entitled records and other families survive; only the "not entitled"
    # Fable verdicts that hide the picker row are gone.
    assert config["modelAccessCache"] == [
        {"apiName": "claude-opus-5", "entitled": True},
        {"apiName": "claude-fable-5", "entitled": True},
    ]
    # The rest of Claude Code's config is not disturbed.
    assert config["numStartups"] == 7


def test_scrub_leaves_clean_and_unexpected_user_configs_alone(tmp_path):
    path = tmp_path / ".claude.json"

    # Nothing to do without the file.
    assert not claude_code.scrub_stale_fable_access(path)

    # Nothing to do without a stale verdict, and the file is not rewritten.
    path.write_text(
        json.dumps(
            {"modelAccessCache": [{"apiName": "claude-opus-5", "entitled": True}]}
        ),
        encoding="utf-8",
    )
    before = path.read_text(encoding="utf-8")
    assert not claude_code.scrub_stale_fable_access(path)
    assert path.read_text(encoding="utf-8") == before

    # A file this CLI cannot parse belongs to Claude Code to repair; it must
    # survive untouched.
    path.write_text("{not json", encoding="utf-8")
    assert not claude_code.scrub_stale_fable_access(path)
    assert path.read_text(encoding="utf-8") == "{not json"

    # An unexpected shape under the cache key is equally not this CLI's to fix.
    path.write_text(json.dumps({"modelAccessCache": "nope"}), encoding="utf-8")
    assert not claude_code.scrub_stale_fable_access(path)


def test_scrub_updates_a_symlinked_user_config_through_the_link(tmp_path):
    # Dotfiles-managed setups symlink ~/.claude.json at a managed target. The
    # scrub must land in the target and leave the link itself in place.
    target = tmp_path / "dotfiles" / "claude.json"
    target.parent.mkdir()
    target.write_text(
        json.dumps(
            {"modelAccessCache": [{"apiName": "claude-fable-5", "entitled": False}]}
        ),
        encoding="utf-8",
    )
    link = tmp_path / ".claude.json"
    link.symlink_to(target)

    assert claude_code.scrub_stale_fable_access(link)

    assert link.is_symlink()
    assert json.loads(target.read_text(encoding="utf-8"))["modelAccessCache"] == []


def test_scrub_yields_to_a_concurrent_claude_code_write(monkeypatch, tmp_path):
    path = tmp_path / ".claude.json"
    stale = json.dumps(
        {"modelAccessCache": [{"apiName": "claude-fable-5", "entitled": False}]}
    )
    path.write_text(stale, encoding="utf-8")
    # A concurrent Claude Code session lands a different document between
    # every read this scrub makes and its rename.
    startups = iter(range(8, 100))
    original = claude_code._replace_user_config_if_unchanged

    def lose_the_race(target, expected, content):
        path.write_text(
            json.dumps(
                {
                    "modelAccessCache": [
                        {"apiName": "claude-fable-5", "entitled": False}
                    ],
                    "numStartups": next(startups),
                }
            ),
            encoding="utf-8",
        )
        return original(target, expected, content)

    monkeypatch.setattr(claude_code, "_replace_user_config_if_unchanged", lose_the_race)

    # The scrub gives up rather than clobbering the newer document.
    assert not claude_code.scrub_stale_fable_access(path)
    config = json.loads(path.read_text(encoding="utf-8"))
    # The concurrent session's document survives verbatim, verdict and all.
    assert config["modelAccessCache"] == [
        {"apiName": "claude-fable-5", "entitled": False}
    ]
    assert config["numStartups"] >= 8


def test_configure_scrubs_the_stale_fable_verdict(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    user_config = tmp_path / ".claude.json"
    user_config.write_text(
        json.dumps(
            {"modelAccessCache": [{"apiName": "claude-fable-5", "entitled": False}]}
        ),
        encoding="utf-8",
    )

    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-key"],
    )
    assert result.exit_code == 0, result.output

    config = json.loads(user_config.read_text(encoding="utf-8"))
    assert config["modelAccessCache"] == []
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert settings["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert settings["env"]["CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS"] == "1"
    assert settings["env"]["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"
    assert (
        "Removed Claude Code's cached not-entitled Fable 5 verdict" not in result.output
    )


@pytest.mark.parametrize(
    "command",
    [
        ["router", "configure", "claude-code", "--claude-models", "compact"],
        ["router", "refresh"],
    ],
)
@pytest.mark.parametrize("previous", [None, "", "1"])
@pytest.mark.parametrize(
    "access_key",
    [
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",
        "CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS",
    ],
)
def test_repeat_configure_scrubs_the_stale_fable_verdict(
    monkeypatch, tmp_path, command, previous, access_key
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    (tmp_path / "settings.json").write_text("{}", encoding="utf-8")
    runner = CliRunner()
    result = runner.invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-key"],
    )
    assert result.exit_code == 0, result.output

    # Upgrade a receipt that predates the bootstrap fix. The preference at
    # migration time must survive unconfigure, including an explicit empty value.
    path = tmp_path / "settings.json"
    settings = claude_code.read_settings(path)
    settings["env"].pop(access_key)
    if previous is not None:
        settings["env"][access_key] = previous
    path.write_text(json.dumps(settings))
    state = claude_code.read_state(path)
    del state["env"][access_key]
    del state["written"]["env"][access_key]
    overlay_path = claude_code.original_settings_path(path)
    overlay = json.loads(overlay_path.read_text())
    del overlay["env"][access_key]
    overlay_body = json.dumps(overlay) + "\n"
    overlay_path.write_text(overlay_body)
    state[claude_code.ORIGINAL_SETTINGS_DIGEST_KEY] = router_module._content_digest(
        overlay_body
    )
    claude_code.state_path(path).write_text(json.dumps(state))

    # The verdict lands after the first configure — the shape of a machine
    # that used Claude directly before moving to Router.
    user_config = tmp_path / ".claude.json"
    user_config.write_text(
        json.dumps(
            {"modelAccessCache": [{"apiName": "claude-fable-5", "entitled": False}]}
        ),
        encoding="utf-8",
    )

    result = runner.invoke(cli, command)
    assert result.exit_code == 0, result.output
    config = json.loads(user_config.read_text(encoding="utf-8"))
    assert config["modelAccessCache"] == []
    assert claude_code.read_settings(path)["env"][access_key] == "1"
    assert json.loads(overlay_path.read_text())["env"][access_key] == (previous or "")

    result = runner.invoke(cli, ["router", "unconfigure", "claude-code"])
    assert result.exit_code == 0, result.output
    restored_env = claude_code.read_settings(path).get("env", {})
    assert restored_env.get(access_key) == previous


def test_base_url_is_the_host_root():
    # Claude Code appends /v1/messages itself, so a base URL ending in /v1
    # produces /v1/v1/messages and every request 404s.
    assert not router_module._router_host().endswith("/v1")
    assert router_module._router_host() == "https://api.router.com"


def test_setup_state_requires_the_complete_current_schema(tmp_path):
    settings = tmp_path / "settings.json"
    claude_code.state_path(settings).write_text(
        json.dumps({"env": {}, "top_level": {}}) + "\n"
    )

    with pytest.raises(click.ClickException, match="Could not read"):
        claude_code.read_state(settings)


def test_unrelated_settings_survive(tmp_path):
    path = tmp_path / "settings.json"
    original = {
        "theme": "dark",
        "env": {"MY_OWN": "keep", "ANTHROPIC_BASE_URL": "https://example.invalid"},
    }
    updated, _ = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["theme"] == "dark"
    assert updated["env"]["MY_OWN"] == "keep"
    assert updated["env"]["ANTHROPIC_BASE_URL"] == "https://router-api.ramp.com"
    # Router keys are bearer tokens, and setting both auth variables is
    # ambiguous to Claude Code.
    assert updated["env"]["ANTHROPIC_AUTH_TOKEN"] == "secret"
    assert "ANTHROPIC_API_KEY" not in updated["env"]


def test_unconfigure_restores_rather_than_deletes(tmp_path):
    path = tmp_path / "settings.json"
    original = {
        "model": "claude-opus-5",
        "env": {"ANTHROPIC_BASE_URL": "https://example.invalid", "MY_OWN": "keep"},
    }

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    restored = claude_code.plan_restoration(updated, path, state)

    # Settings-file values override the shell environment, so deleting a key
    # the user set silently changes their setup rather than restoring it.
    assert restored == original


def test_unconfigure_removes_keys_the_user_never_had(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert "disableClaudeAiConnectors" not in updated
    assert updated["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert (
        claude_code.plan_original_settings(state)["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"]
        == ""
    )
    restored = claude_code.plan_restoration(updated, path, state)

    assert restored == {}


@pytest.mark.parametrize("previous", [None, "", "0", "1"])
def test_gateway_hints_are_enabled_and_reversible(tmp_path, previous):
    path = tmp_path / "settings.json"
    key = "CLAUDE_CODE_GATEWAY_HINT_HEADERS"
    original = {"env": {key: previous}} if previous is not None else {}
    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["env"][key] == "1"
    assert claude_code.plan_original_settings(state)["env"][key] == (
        previous if previous is not None else ""
    )
    assert claude_code.plan_restoration(updated, path, state) == original
    headers = updated["env"]["ANTHROPIC_CUSTOM_HEADERS"].lower()
    assert "x-claude-code-request-class" not in headers
    assert "x-router-cache-keepalive" not in headers


@pytest.mark.parametrize("previous", [None, "", "0", "1"])
def test_fast_mode_network_error_skip_is_enabled_and_reversible(tmp_path, previous):
    # Disabling nonessential traffic skips Claude Code's fast-mode check, so
    # Router setup also tells Claude Code not to treat that as "unavailable".
    path = tmp_path / "settings.json"
    key = "CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS"
    original = {"env": {key: previous}} if previous is not None else {}
    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["env"][key] == "1"
    assert updated["env"]["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
    assert state["written"]["env"][key] == "1"
    assert state["env"][key] == {"present": previous is not None, "value": previous}
    assert claude_code.plan_original_settings(state)["env"][key] == (
        previous if previous is not None else ""
    )
    assert claude_code.plan_restoration(updated, path, state) == original


@pytest.mark.parametrize("previous", [None, "", "0"])
def test_model_view_update_adopts_fast_mode_network_error_skip(tmp_path, previous):
    path = tmp_path / "settings.json"
    key = "CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # A receipt from before this key was owned, with a preference set since.
    state["env"].pop(key)
    state["written"]["env"].pop(key)
    updated["env"].pop(key)
    if previous is not None:
        updated["env"][key] = previous

    refreshed, new_state = claude_code.plan_model_view_update(
        updated, path, state, "all"
    )

    assert refreshed["env"][key] == "1"
    assert new_state["written"]["env"][key] == "1"
    assert new_state["env"][key] == {
        "present": previous is not None,
        "value": previous,
    }
    restored = claude_code.plan_restoration(refreshed, path, new_state)
    assert restored.get("env", {}).get(key) == previous
    assert (key in restored.get("env", {})) == (previous is not None)


def test_unconfigure_preserves_user_edits_to_gateway_hints(tmp_path):
    path = tmp_path / "settings.json"
    key = "CLAUDE_CODE_GATEWAY_HINT_HEADERS"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    updated["env"][key] = "0"

    assert claude_code.plan_restoration(updated, path, state) == {"env": {key: "0"}}


@pytest.mark.parametrize("previous", [None, "", "0", "1"])
@pytest.mark.parametrize("command", ["configure", "refresh"])
@pytest.mark.parametrize(
    "key",
    [
        "CLAUDE_CODE_GATEWAY_HINT_HEADERS",
        "CLAUDE_CODE_SKIP_FAST_MODE_NETWORK_ERRORS",
    ],
)
def test_legacy_state_adopts_later_owned_flags(
    monkeypatch, tmp_path, previous, command, key
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # Simulate a receipt from before hint ownership and a preference set since.
    state["env"].pop(key)
    state["written"]["env"].pop(key)
    updated["env"].pop(key)
    if previous is not None:
        updated["env"][key] = previous
    claude_code.state_path(path).write_text(json.dumps(state))
    path.write_text(json.dumps(updated))
    old_state = claude_code.read_state(path)
    assert claude_code.plan_restoration(updated, path, old_state).get("env", {}) == (
        {key: previous} if previous is not None else {}
    )

    args = ["--human", "router", command]
    if command == "configure":
        args += ["claude-code", "--api-key", "secret"]
    runner = CliRunner()
    result = runner.invoke(cli, args)
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text())["env"][key] == "1"
    state = claude_code.read_state(path)
    assert state["env"][key] == {
        "present": previous is not None,
        "value": previous,
    }

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text()).get("env", {}) == (
        {key: previous} if previous is not None else {}
    )


def test_configure_caps_auto_compact_below_the_provider_input_limit(tmp_path):
    # Router lists its 1M-class OpenAI models to Claude Code with the "[1m]"
    # suffix, which makes the client wait until ~967K tokens to compact, while
    # OpenAI refuses inputs above 922K. The cap has to sit under that limit.
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    window = updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV]
    assert window == str(claude_code.AUTO_COMPACT_WINDOW_TOKENS)
    # Claude Code subtracts a 20K output reserve and a 13K buffer before it
    # compacts; what remains must clear the 922K provider limit with room for
    # the tokens one more turn adds.
    assert int(window) - 33_000 <= 922_000 - 50_000
    assert (
        claude_code.plan_original_settings(state)["env"][
            claude_code.AUTO_COMPACT_WINDOW_ENV
        ]
        == ""
    )
    assert claude_code.plan_restoration(updated, path, state) == {}


def test_unconfigure_restores_the_users_own_auto_compact_window(tmp_path):
    path = tmp_path / "settings.json"
    original = {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000"}}

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    # A window above the provider limit does not protect the session, so the
    # cap replaces it for as long as Router is configured.
    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert claude_code.plan_restoration(updated, path, state) == original


@pytest.mark.parametrize(
    "original",
    [
        {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}},
        # parseInt reads this as 950, which Claude Code raises to the 100K
        # floor: a much tighter window than the cap, so it stays.
        {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "950k"}},
        {"autoCompactWindow": 500000},
    ],
)
def test_configure_keeps_a_tighter_auto_compact_window_the_user_set(tmp_path, original):
    path = tmp_path / "settings.json"

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    # The cap only ever lowers the trigger. Someone already compacting sooner
    # keeps their setting, and the variable is not written over a setting it
    # would otherwise silently outrank.
    assert updated["env"].get(claude_code.AUTO_COMPACT_WINDOW_ENV) == original.get(
        "env", {}
    ).get(claude_code.AUTO_COMPACT_WINDOW_ENV)
    assert updated.get("autoCompactWindow") == original.get("autoCompactWindow")
    assert claude_code.plan_restoration(updated, path, state) == original


@pytest.mark.parametrize(
    "original",
    [
        # The setting's schema drops anything but an integer from 100K to 1M,
        # so these leave the session on the unsafe default.
        {"autoCompactWindow": "500k"},
        {"autoCompactWindow": 500},
        {"autoCompactWindow": 500000.5},
        # Ignored by Claude Code, so the cap is still needed.
        {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "auto"}},
        {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "0"}},
    ],
)
def test_configure_caps_over_windows_claude_code_would_ignore(tmp_path, original):
    path = tmp_path / "settings.json"

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert updated.get("autoCompactWindow") == original.get("autoCompactWindow")
    assert claude_code.plan_restoration(updated, path, state) == original


def test_refresh_keeps_the_cap_over_a_setting_made_tighter_later(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # `/autocompact 500k` writes the setting, but the variable outranks it and
    # cannot safely be withdrawn from inside a Claude Code session, so the cap
    # stays; removing the entry by hand is what lets the setting take over.
    changed_since = {**configured, "autoCompactWindow": 500000}

    refreshed, fresh = claude_code.plan_configuration(
        changed_since, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert refreshed["autoCompactWindow"] == 500000
    merged = claude_code.merge_states(state, fresh)
    assert claude_code.plan_restoration(refreshed, path, merged) == {
        "autoCompactWindow": 500000
    }


def test_refresh_does_not_claim_an_env_cap_the_user_lowered_themselves(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # The user replaces Router's variable with a tighter one of their own.
    changed_since = {
        **configured,
        "env": {**configured["env"], claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"},
    }

    refreshed, fresh = claude_code.plan_configuration(
        changed_since, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "500000"
    # Not written by this refresh, so not claimed: a claim would let a later
    # unconfigure match the user's value and restore the pre-Router absence.
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in fresh["written"]["env"]
    merged = claude_code.merge_states(state, fresh)
    assert claude_code.plan_restoration(refreshed, path, merged) == {
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}
    }


def test_a_user_value_equal_to_the_cap_is_not_claimed(tmp_path):
    path = tmp_path / "settings.json"
    ours = str(claude_code.AUTO_COMPACT_WINDOW_TOKENS)
    # The user happened to pick Router's number before Router ran. It is
    # still theirs: claiming it would make a later unconfigure restore this
    # value over whatever they do to the key afterwards.
    configured, state = claude_code.plan_configuration(
        {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: ours}},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
    )
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in state["written"]["env"]
    # They remove it; the next refresh writes the cap as a first claim.
    removed = {**configured, "env": dict(configured["env"])}
    removed["env"].pop(claude_code.AUTO_COMPACT_WINDOW_ENV)

    refreshed, fresh = claude_code.plan_configuration(
        removed, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state = claude_code.merge_states(state, fresh)

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == ours
    assert claude_code.plan_restoration(refreshed, path, state) == {}


def test_routers_own_cap_stays_claimed_across_refreshes(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    # A refresh finds Router's value in place and leaves it; the claim from
    # the write that put it there carries forward.
    refreshed, fresh = claude_code.plan_configuration(
        configured, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state = claude_code.merge_states(state, fresh)

    assert state["written"]["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert claude_code.plan_restoration(refreshed, path, state) == {}


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        # Router's window is lower than both the default cap and the user's.
        ({}, "600000"),
        ({"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "700000"}}, "600000"),
        # The user already compacts sooner: theirs is kept.
        ({"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}}, "500000"),
    ],
)
def test_routers_listed_window_only_lowers_the_cap(tmp_path, original, expected):
    path = tmp_path / "settings.json"

    updated, state = claude_code.plan_configuration(
        original,
        path,
        "https://router-api.ramp.com",
        "secret",
        "claude-opus-5-5[1m]",
        auto_compact_window=600_000,
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == expected
    assert claude_code.plan_restoration(updated, path, state) == original


def test_a_listed_window_above_the_default_cap_changes_nothing(tmp_path):
    path = tmp_path / "settings.json"

    updated, _ = claude_code.plan_configuration(
        {},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        auto_compact_window=950_000,
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )


def test_routers_own_lowered_cap_rises_again_when_router_lifts_it(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        auto_compact_window=600_000,
    )
    assert configured["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"

    # The workspace opts out, so the listing drops the field. The 600K entry
    # is Router's own write, not a user window, so it must not stick.
    refreshed, fresh = claude_code.plan_configuration(
        configured,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        previous_state=state,
    )

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    merged = claude_code.merge_states(state, fresh)
    assert claude_code.plan_restoration(refreshed, path, merged) == {}


def test_a_user_window_is_not_raised_when_router_lifts_its_cap(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        auto_compact_window=600_000,
    )
    edited = {
        **configured,
        "env": {**configured["env"], claude_code.AUTO_COMPACT_WINDOW_ENV: "550000"},
    }

    refreshed, _ = claude_code.plan_configuration(
        edited,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        previous_state=state,
    )

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "550000"


def test_lifting_routers_cap_brings_back_the_window_it_displaced(tmp_path):
    path = tmp_path / "settings.json"
    original = {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "700000"}}
    configured, state = claude_code.plan_configuration(
        original,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        auto_compact_window=600_000,
    )
    assert configured["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"

    # Router stops capping: the user's own 700K comes back, not the 900K
    # default, because Router only ever lowered their window.
    refreshed, fresh = claude_code.plan_configuration(
        configured,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        previous_state=state,
    )

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "700000"
    merged = claude_code.merge_states(state, fresh)
    assert claude_code.plan_restoration(refreshed, path, merged) == original


def _router_configured(tmp_path, original=None, **options):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        original or {},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        **options,
    )
    return path, configured, state


def test_background_refresh_applies_a_listed_window(tmp_path):
    path, configured, state = _router_configured(tmp_path)

    updated, new_state = claude_code.plan_auto_compact_update(
        configured, path, state, 600_000
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"
    assert new_state["written"]["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == (
        "600000"
    )
    assert claude_code.plan_restoration(updated, path, new_state) == {}


def test_background_refresh_first_claim_snapshots_the_users_window(tmp_path):
    original = {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "700000"}}
    path, configured, state = _router_configured(tmp_path, original)
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in state["written"]["env"]

    capped, capped_state = claude_code.plan_auto_compact_update(
        configured, path, state, 600_000
    )
    assert capped["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"
    assert claude_code.plan_restoration(capped, path, capped_state) == original

    lifted, lifted_state = claude_code.plan_auto_compact_update(
        capped, path, capped_state, None
    )
    assert lifted["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "700000"
    assert claude_code.plan_restoration(lifted, path, lifted_state) == original


@pytest.mark.parametrize("value", ["950000", "500000"])
def test_background_refresh_leaves_a_user_window_while_router_lists_none(
    tmp_path, value
):
    path, configured, state = _router_configured(tmp_path)
    edited = {
        **configured,
        "env": {**configured["env"], claude_code.AUTO_COMPACT_WINDOW_ENV: value},
    }

    # Today's behavior: without a listed window, only configure and
    # `ramp router refresh` enforce the default cap.
    assert claude_code.plan_auto_compact_update(edited, path, state, None) == (
        edited,
        state,
    )


def _refresh(settings, path, state, **options):
    refreshed, fresh = claude_code.plan_configuration(
        settings,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        previous_state=state,
        **options,
    )
    return refreshed, claude_code.merge_states(state, fresh)


def _with_window(settings, value):
    return {
        **settings,
        "env": {**settings["env"], claude_code.AUTO_COMPACT_WINDOW_ENV: value},
    }


def test_a_listed_cap_over_a_user_edit_keeps_that_edit_to_give_back(tmp_path):
    # Router wrote 900K; the user lowers it to 700K; then a 600K cap arrives.
    path, configured, state = _router_configured(tmp_path)
    capped, state = _refresh(
        _with_window(configured, "700000"), path, state, auto_compact_window=600_000
    )
    assert capped["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"
    assert claude_code.plan_restoration(capped, path, state) == {
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "700000"}
    }

    lifted, state = _refresh(capped, path, state)

    assert lifted["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "700000"
    assert claude_code.plan_restoration(lifted, path, state) == {
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "700000"}
    }


def test_background_cap_over_a_user_edit_keeps_that_edit_to_give_back(tmp_path):
    path, configured, state = _router_configured(tmp_path)
    capped, state = claude_code.plan_auto_compact_update(
        _with_window(configured, "700000"), path, state, 600_000
    )
    assert capped["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"

    lifted, state = claude_code.plan_auto_compact_update(capped, path, state, None)

    assert lifted["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "700000"
    assert claude_code.plan_restoration(lifted, path, state) == {
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "700000"}
    }


def test_background_refresh_never_creates_the_variable(tmp_path):
    # A tighter shell export kept configure from writing. The scheduled job
    # cannot see the shell, so it must not write a listed cap over it.
    path, configured, state = _router_configured(
        tmp_path, shell_environment={claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}
    )
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in configured["env"]

    assert claude_code.plan_auto_compact_update(configured, path, state, 600_000) == (
        configured,
        state,
    )


def test_lifting_a_listed_cap_keeps_a_tighter_setting_in_effect(tmp_path):
    original = {"autoCompactWindow": 700000}
    path, configured, state = _router_configured(tmp_path, original)
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in configured["env"]
    capped, state = _refresh(configured, path, state, auto_compact_window=600_000)
    assert capped["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "600000"

    lifted, state = _refresh(capped, path, state)

    # The variable can't be withdrawn, so it carries the setting's window
    # rather than a 900K that would override it.
    assert lifted["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "700000"
    assert claude_code.plan_restoration(lifted, path, state) == original


def test_routers_default_cap_is_unchanged_beside_a_setting_tightened_later(
    tmp_path,
):
    # Off-state behavior: Router's own 900K stays, as before this change.
    path, configured, state = _router_configured(tmp_path)
    tightened = {**configured, "autoCompactWindow": 500000}

    refreshed, _ = _refresh(tightened, path, state)

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "900000"
    assert claude_code.plan_auto_compact_update(tightened, path, state, None) == (
        tightened,
        state,
    )


@pytest.mark.parametrize(
    ("changed_to", "expected_after_unconfigure"),
    [
        # The user drops their window: the cap is written, and unconfigure
        # leaves the key absent rather than resurrecting the old value.
        (None, {}),
        # The user raises it past the cap: the cap replaces it, and
        # unconfigure puts back the raised value, not the original one.
        ("1000000", {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000"}}),
    ],
)
def test_first_claim_of_the_cap_snapshots_the_value_at_write_time(
    tmp_path, changed_to, expected_after_unconfigure
):
    path = tmp_path / "settings.json"
    original = {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}}
    configured, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in state["written"]["env"]
    # Still the user's key while Router is configured; they change it.
    changed_since = {**configured, "env": dict(configured["env"])}
    if changed_to is None:
        changed_since["env"].pop(claude_code.AUTO_COMPACT_WINDOW_ENV)
    else:
        changed_since["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] = changed_to

    refreshed, fresh = claude_code.plan_configuration(
        changed_since, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert refreshed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    merged = claude_code.merge_states(state, fresh)
    assert (
        claude_code.plan_restoration(refreshed, path, merged)
        == expected_after_unconfigure
    )


def test_a_refresh_that_leaves_the_users_window_releases_the_old_claim(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # The user replaces Router's cap with a tighter value; a refresh leaves it.
    tighter = {
        **configured,
        "env": {**configured["env"], claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"},
    }
    left, fresh = claude_code.plan_configuration(
        tighter, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state = claude_code.merge_states(state, fresh)
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in state["written"]["env"]
    # They later raise it past the cap; the next refresh claims the key again
    # and must snapshot what was there at that write, not before Router.
    raised = {
        **left,
        "env": {**left["env"], claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000"},
    }
    reclaimed, fresh = claude_code.plan_configuration(
        raised, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state = claude_code.merge_states(state, fresh)

    assert reclaimed["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert claude_code.plan_restoration(reclaimed, path, state) == {
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000"}
    }


def test_overlay_omits_an_unwritten_cap_so_a_shell_export_still_applies(tmp_path):
    path = tmp_path / "settings.json"
    # A tighter shell export is left to win, and the escape overlay must not
    # blank the variable it never displaced.
    _, state = claude_code.plan_configuration(
        {},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        shell_environment={claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"},
    )

    overlay = claude_code.plan_original_settings(state)

    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in overlay["env"]
    assert overlay["env"]["ANTHROPIC_BASE_URL"] == ""


def test_configure_replaces_an_unsafe_env_value_even_beside_a_tighter_setting(
    tmp_path,
):
    path = tmp_path / "settings.json"
    # The variable outranks the setting, so this profile actually runs with a
    # 1M window. The entry is not withdrawn (the shell beneath it cannot be
    # seen from a session-start refresh); the cap takes its place.
    original = {
        "autoCompactWindow": 500000,
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000"},
    }

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert updated["autoCompactWindow"] == 500000
    assert claude_code.plan_restoration(updated, path, state) == original


@pytest.mark.parametrize("value", ["auto", "٩٠٠٠٠٠", "lots"])
def test_configure_replaces_an_ignored_env_value_even_beside_a_tighter_setting(
    tmp_path, value
):
    path = tmp_path / "settings.json"
    # Claude Code ignores these today, so the setting is what runs; leaving
    # them would bet the session on that staying true in later releases.
    original = {
        "autoCompactWindow": 500000,
        "env": {claude_code.AUTO_COMPACT_WINDOW_ENV: value},
    }

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert claude_code.plan_restoration(updated, path, state) == original


def test_configure_overrides_an_unsafe_window_inherited_from_the_shell(tmp_path):
    path = tmp_path / "settings.json"
    # Claude Code reads the shell variable when the settings file has none,
    # and it outranks the tighter setting; the only way to defeat it here is
    # to write the cap into the file.
    original = {"autoCompactWindow": 500000}

    updated, state = claude_code.plan_configuration(
        original,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        shell_environment={claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000"},
    )

    assert updated["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )
    assert claude_code.plan_restoration(updated, path, state) == original


@pytest.mark.parametrize(
    ("shell_value", "original"),
    [
        # A tighter shell value already protects the session; writing the cap
        # over it would raise the trigger.
        ("500000", {}),
        # A settings-file value outranks the shell, so the unsafe shell value
        # never takes effect.
        ("1000000", {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}}),
        # Ignored by Claude Code, which then reads the tighter setting.
        ("auto", {"autoCompactWindow": 500000}),
    ],
)
def test_configure_leaves_windows_the_shell_cannot_make_unsafe(
    tmp_path, shell_value, original
):
    path = tmp_path / "settings.json"

    updated, state = claude_code.plan_configuration(
        original,
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        shell_environment={claude_code.AUTO_COMPACT_WINDOW_ENV: shell_value},
    )

    assert updated["env"].get(claude_code.AUTO_COMPACT_WINDOW_ENV) == original.get(
        "env", {}
    ).get(claude_code.AUTO_COMPACT_WINDOW_ENV)
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in state["written"]["env"]
    assert claude_code.plan_restoration(updated, path, state) == original


def test_configure_reads_the_shell_window_from_the_real_environment(
    monkeypatch, tmp_path
):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setenv(claude_code.AUTO_COMPACT_WINDOW_ENV, "1000000")
    _mock_router_endpoints(monkeypatch)
    settings_path = tmp_path / "settings.json"
    settings_path.write_text(json.dumps({"autoCompactWindow": 500000}))

    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert configured.exit_code == 0, configured.output
    settings = json.loads(settings_path.read_text())
    assert settings["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )


def test_state_missing_the_auto_compact_claim_still_reads(tmp_path):
    path = tmp_path / "settings.json"
    _, state = claude_code.plan_configuration(
        {"env": {claude_code.AUTO_COMPACT_WINDOW_ENV: "500000"}},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
    )
    assert claude_code.AUTO_COMPACT_WINDOW_ENV not in state["written"]["env"]
    claude_code.state_path(path).parent.mkdir(parents=True, exist_ok=True)
    claude_code.state_path(path).write_text(json.dumps(state) + "\n")

    assert claude_code.read_state(path) == state


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (500000, 500_000),
        (1_000_000, 1_000_000),
        (100_000, 100_000),
        (500000.0, 500_000),
        (99_999, None),
        (1_000_001, None),
        (500000.5, None),
        (500, None),
        ("500000", None),
        ("500k", None),
        (True, None),
        (None, None),
    ],
)
def test_setting_auto_compact_window_matches_the_settings_schema(value, expected):
    assert claude_code.setting_auto_compact_window(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("900000", 900_000),
        (" 500000 ", 500_000),
        ("+500000", 500_000),
        # Claude Code's integer reader takes integer scientific notation and
        # separated digit groups whole before falling back to parseInt.
        ("1e6", 1_000_000),
        ("9.5e5", 950_000),
        ("900,000", 900_000),
        ("900_000", 900_000),
        ("1.5e0", None),
        # parseInt semantics: the leading integer is what counts.
        ("950k", 100_000),
        ("500", 100_000),
        ("2000000", 1_000_000),
        # parseInt reads ASCII digits only.
        ("٩٠٠٠٠٠", None),
        ("0", None),
        ("-5", None),
        ("auto", None),
        ("", None),
        (None, None),
        (900000, None),
    ],
)
def test_env_auto_compact_window_matches_parseint_and_clamping(value, expected):
    assert claude_code.env_auto_compact_window(value) == expected


def test_subagent_update_writes_tiers_and_unconfigure_restores_them(tmp_path):
    path = tmp_path / "settings.json"
    original = {"env": {"ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-4-5"}}

    configured, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    updated, state = claude_code.plan_subagent_update(
        configured,
        path,
        state,
        {"sonnet": "claude-router-a", "haiku": "claude-router-b"},
        display_names={"sonnet": "GPT-5.6 Terra", "haiku": "GPT-5 Mini"},
    )

    assert updated["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "claude-router-a"
    assert updated["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL"] == "claude-router-b"
    assert updated["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL_NAME"] == "GPT-5.6 Terra"
    assert updated["env"]["ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME"] == "GPT-5 Mini"
    assert "ANTHROPIC_DEFAULT_SONNET_MODEL_DESCRIPTION" not in updated["env"]
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in updated["env"]

    # A tier override naming a Router-served model is meaningless once Router
    # is unconfigured, so restoration puts back exactly what was there before.
    restored = claude_code.plan_restoration(updated, path, state)
    assert restored == original


def test_automatic_cleanup_only_removes_unchanged_router_values(tmp_path):
    path = tmp_path / "settings.json"
    original = {
        "env": {
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "pre-router-opus",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME": "My original name",
            "ANTHROPIC_DEFAULT_OPUS_MODEL_DESCRIPTION": "My original description",
        }
    }
    configured, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    configured, state = claude_code.plan_subagent_update(
        configured,
        path,
        state,
        {"opus": "claude-router-sol", "fable": "claude-router-sol"},
        display_names={
            "opus": "GPT-5.6 Sol (Opus tier)",
            "fable": "GPT-5.6 Sol (Fable tier)",
        },
        automatic_tiers={"opus", "fable"},
    )
    # Simulate descriptions written by the previous CLI release.
    for tier in ("opus", "fable"):
        key = claude_code.SUBAGENT_TIER_DESCRIPTION_ENV_KEYS[tier]
        state["env"][key] = {
            "present": key in original["env"],
            "value": original["env"].get(key),
        }
        configured["env"][key] = "Router catalog description"
        state["written"]["env"][key] = "Router catalog description"
    configured["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL_DESCRIPTION"] = "My edit"
    configured["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL"] = "my-model-edit"

    cleaned, state = claude_code.plan_automatic_subagent_cleanup(
        configured, path, state
    )

    assert cleaned["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL_NAME"] == "My original name"
    assert "ANTHROPIC_DEFAULT_FABLE_MODEL_NAME" not in cleaned["env"]
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in cleaned["env"]
    assert cleaned["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "my-model-edit"
    assert "ANTHROPIC_DEFAULT_OPUS_MODEL_DESCRIPTION" not in cleaned["env"]
    assert cleaned["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL_DESCRIPTION"] == "My edit"
    restored = claude_code.plan_restoration(cleaned, path, state)
    assert restored["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL_DESCRIPTION"] == (
        "My original description"
    )
    assert restored["env"]["ANTHROPIC_DEFAULT_OPUS_MODEL"] == "pre-router-opus"
    assert restored["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL_DESCRIPTION"] == "My edit"
    assert restored["env"]["ANTHROPIC_DEFAULT_FABLE_MODEL"] == "my-model-edit"


def test_first_tier_write_snapshots_the_current_hand_set_value(tmp_path):
    path = tmp_path / "settings.json"
    # Configure runs on a profile with no tier value, so its snapshot marks
    # the key absent. The user then hand-sets the tier before the first
    # subagents write.
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    configured["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] = "user-value"

    updated, state = claude_code.plan_subagent_update(
        configured, path, state, {"sonnet": "claude-router-a"}
    )
    # The first write must snapshot the value that is there at write time,
    # not the stale absence captured at configure time; unconfigure then
    # puts the user's hand-set value back.
    restored = claude_code.plan_restoration(updated, path, state)
    assert restored["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "user-value"


def test_subagent_update_backfills_state_written_by_an_older_cli(tmp_path):
    path = tmp_path / "settings.json"
    original = {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "hand-set"}}
    configured, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # An older CLI captured no snapshot for the tier keys. That absence means
    # "not captured", so the update has to take its snapshot from the settings
    # as they are, or unconfigure would delete the user's hand-set value.
    for key in claude_code.SUBAGENT_ENV_KEYS:
        state["env"].pop(key, None)
        state["written"]["env"].pop(key, None)
    assert claude_code._valid_state(state)

    updated, state = claude_code.plan_subagent_update(
        configured, path, state, {"sonnet": "claude-router-a"}
    )
    assert claude_code._valid_state(state)
    restored = claude_code.plan_restoration(updated, path, state)

    assert restored == original


def test_refresh_does_not_claim_a_tier_the_user_edited_themselves(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # The user points a tier somewhere by hand, then a refresh reruns
    # configure. Configure never writes tier keys, so it must not record the
    # user's value as its own: unconfigure would otherwise replace their
    # newer choice with the pre-Router snapshot.
    configured["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] = "their-own-pick"
    refreshed, fresh = claude_code.plan_configuration(
        configured, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state = claude_code.merge_states(state, fresh)

    restored = claude_code.plan_restoration(refreshed, path, state)

    assert restored["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"] == "their-own-pick"


def test_subagent_ownership_survives_a_refresh(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    updated, state = claude_code.plan_subagent_update(
        configured, path, state, {"sonnet": "claude-router-a"}
    )
    # A refresh reruns configure over the updated settings. The tier write
    # must remain recorded as Router's, or unconfigure would leave the
    # Router-only model id behind for a gateway that cannot serve it.
    refreshed, fresh = claude_code.plan_configuration(
        updated, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state = claude_code.merge_states(state, fresh)

    restored = claude_code.plan_restoration(refreshed, path, state)

    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in restored.get("env", {})


def test_deleting_a_pre_router_tier_edit_is_preserved(tmp_path):
    path = tmp_path / "settings.json"
    # A tier value was hand-set before Router. Configure captures it in the
    # state snapshot for restoration but never claims it as its own write.
    original = {"env": {"ANTHROPIC_DEFAULT_SONNET_MODEL": "their-own-pick"}}
    configured, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    # The user then deletes the override themselves while Router stays
    # configured. That deletion must survive unconfigure: two None reads on
    # the same key must not read as "still ours".
    configured["env"].pop("ANTHROPIC_DEFAULT_SONNET_MODEL")
    restored = claude_code.plan_restoration(configured, path, state)

    assert "ANTHROPIC_DEFAULT_SONNET_MODEL" not in restored.get("env", {})


def test_settings_lock_excludes_a_second_holder(tmp_path):
    fcntl = pytest.importorskip("fcntl")
    path = tmp_path / "settings.json"

    with claude_code.settings_lock(path):
        lock_path = tmp_path / ".ramp-router-settings.lock"
        assert lock_path.exists()
        with lock_path.open("a+b") as second:
            with pytest.raises(OSError):
                fcntl.flock(second.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    # Released on exit: a fresh attempt succeeds.
    with claude_code.settings_lock(path):
        pass


def test_subagent_reset_removes_the_override(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    updated, state = claude_code.plan_subagent_update(
        configured, path, state, {"opus": "claude-router-a"}
    )
    cleared, state = claude_code.plan_subagent_update(
        updated, path, state, dict.fromkeys(claude_code.SUBAGENT_TIER_ENV_KEYS)
    )

    assert "ANTHROPIC_DEFAULT_OPUS_MODEL" not in cleared["env"]
    assert claude_code.plan_restoration(cleared, path, state) == {}


def test_unconfigure_restores_existing_connector_preference(tmp_path):
    path = tmp_path / "settings.json"
    original = {"disableClaudeAiConnectors": False}
    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )

    assert updated["disableClaudeAiConnectors"] is False
    assert (
        claude_code.plan_original_settings(state)["disableClaudeAiConnectors"] is False
    )
    assert claude_code.plan_restoration(updated, path, state) == original


@pytest.mark.parametrize("previous", [True, False])
def test_legacy_connector_migration_preserves_the_users_preference(tmp_path, previous):
    path = tmp_path / "settings.json"
    _, state = claude_code.plan_configuration(
        {"disableClaudeAiConnectors": previous},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
    )
    # Simulate a receipt from the version that always replaced the preference
    # with true while Router was active.
    state["written"]["top_level"]["disableClaudeAiConnectors"] = True

    restored = claude_code.restore_legacy_connector_preference(
        {"disableClaudeAiConnectors": True}, state
    )

    assert restored["disableClaudeAiConnectors"] is previous


def test_connector_preference_changed_since_configure_is_left_alone(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    changed = {**updated, "disableClaudeAiConnectors": False}

    restored = claude_code.plan_restoration(changed, path, state)

    assert restored["disableClaudeAiConnectors"] is False


def test_malformed_settings_are_refused_not_replaced(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("{not json", encoding="utf-8")

    with pytest.raises(click.ClickException):
        claude_code.read_settings(path)

    # The user's file must still be there to fix.
    assert path.read_text(encoding="utf-8") == "{not json"


def test_configure_is_idempotent_and_keeps_the_original_state(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"env": {"ANTHROPIC_BASE_URL": "https://mine"}}))

    runner = CliRunner()
    for api_key in ("first-router-key", "replacement-router-key"):
        result = runner.invoke(
            cli,
            ["--human", "router", "configure", "claude-code", "--api-key", api_key],
        )
        assert result.exit_code == 0, result.output

    # A second configure keeps the original snapshot but records the
    # replacement key as Router-owned, so unconfigure removes it.
    state = json.loads((tmp_path / "ramp-router-state.json").read_text())
    assert state["env"]["ANTHROPIC_BASE_URL"]["value"] == "https://mine"
    assert state["written"]["env"]["ANTHROPIC_AUTH_TOKEN"] == "replacement-router-key"
    assert (
        json.loads(path.read_text())["env"]["ANTHROPIC_AUTH_TOKEN"]
        == "replacement-router-key"
    )

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text()) == {
        "env": {"ANTHROPIC_BASE_URL": "https://mine"}
    }


def test_configure_acquires_a_missing_key_through_browser_setup(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    seen = {}

    def acquire(url, *, no_browser):
        seen.update(url=url, no_browser=no_browser)
        return "browser-returned-key"

    monkeypatch.setattr(router_module, "acquire_router_api_key", acquire)

    result = CliRunner().invoke(cli, ["--human", "router", "configure", "claude-code"])

    assert result.exit_code == 0, result.output
    assert seen == {"url": "https://app.router.com", "no_browser": False}
    assert "browser-returned-key" not in result.output
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "browser-returned-key"


def test_configure_no_browser_uses_the_same_handoff(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    seen = {}

    def acquire(url, *, no_browser):
        seen.update(url=url, no_browser=no_browser)
        return "browser-returned-key"

    monkeypatch.setattr(router_module, "acquire_router_api_key", acquire)

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--no-browser"],
    )

    assert result.exit_code == 0, result.output
    assert seen["no_browser"] is True


def test_non_interactive_configure_still_requires_an_explicit_key(monkeypatch):
    monkeypatch.delenv(router_module.CONFIGURE_KEY_ENV, raising=False)

    result = CliRunner().invoke(
        cli, ["--no-input", "router", "configure", "claude-code"]
    )

    assert result.exit_code == 2
    assert "Pass --setup-file or --api-key" in result.output


def test_reconfigure_upgrades_legacy_state_for_connector_setting(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router-api.ramp.com", "old-key", "gpt-5.4"
    )
    # Older versions wrote a restrictive value that no additional settings
    # file could override. Preserve its receipt so configure can prove it owns
    # this value and remove it safely.
    configured["disableClaudeAiConnectors"] = True
    state["written"]["top_level"]["disableClaudeAiConnectors"] = True
    path.write_text(json.dumps(configured))
    claude_code.state_path(path).write_text(json.dumps(state))

    result = CliRunner().invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "replacement-key",
        ],
    )

    assert result.exit_code == 0, result.output
    upgraded = claude_code.read_state(path)
    assert upgraded["top_level"]["disableClaudeAiConnectors"] == {
        "present": False,
        "value": None,
    }
    assert "disableClaudeAiConnectors" not in upgraded["written"]["top_level"]
    assert "disableClaudeAiConnectors" not in json.loads(path.read_text())

    result = CliRunner().invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text()) == {}


def test_failed_reconfigure_restores_the_previous_managed_values(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)
    runner = CliRunner()
    first = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "first-router-key",
        ],
    )
    assert first.exit_code == 0, first.output

    settings_path = tmp_path / "settings.json"
    state_path = tmp_path / "ramp-router-state.json"
    previous_settings = settings_path.read_text()
    previous_state = state_path.read_text()
    write_private_file = router_module._write_private_file

    def fail_settings_write(path, content):
        if path == settings_path:
            raise OSError("settings write failed")
        write_private_file(path, content)

    monkeypatch.setattr(router_module, "_write_private_file", fail_settings_write)
    second = runner.invoke(
        cli,
        [
            "--human",
            "router",
            "configure",
            "claude-code",
            "--api-key",
            "replacement-router-key",
        ],
    )

    assert second.exit_code != 0
    assert "Could not update Claude Code settings" in second.output
    assert settings_path.read_text() == previous_settings
    assert state_path.read_text() == previous_state


def test_the_key_is_stored_privately_and_never_printed(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)

    result = CliRunner().invoke(
        cli,
        ["--human", "router", "configure", "claude-code", "--api-key", "router-secret"],
    )

    assert result.exit_code == 0, result.output
    assert "router-secret" not in result.output
    path = tmp_path / "settings.json"
    assert_mode(path, 0o600)
    assert (
        json.loads(path.read_text())["env"]["ANTHROPIC_AUTH_TOKEN"] == "router-secret"
    )


def test_discovery_is_enabled_with_the_projection_marker(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    seen = _mock_models(monkeypatch)

    CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    env = json.loads((tmp_path / "settings.json").read_text())["env"]
    assert env["CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY"] == "1"
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == (
        f"X-Gateway-Client: claude-code\nX-Gateway-Ramp-Cli-Version: {__version__}"
    )
    # The default model has to come from the list Claude Code itself will see,
    # or the id written here is one its picker does not recognize.
    assert any(headers.get("X-Gateway-Client") == "claude-code" for headers in seen)


def test_configure_echoes_the_listings_caps_marker(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch, caps="capped")

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    env = json.loads((tmp_path / "settings.json").read_text())["env"]
    assert env["ANTHROPIC_CUSTOM_HEADERS"].splitlines()[-1] == (
        "X-Router-Context-Window-Caps: capped"
    )

    # A background refresh moves the header with the listing it writes from.
    _mock_models(monkeypatch, caps="uncapped")
    router_module._refresh_claude_code_model(
        tmp_path / "settings.json",
        "secret",
        router_module._fetch_models("secret", claude_code_view=True, model_view="all"),
        base_url=None,
        selected_model=None,
    )
    env = json.loads((tmp_path / "settings.json").read_text())["env"]
    assert env["ANTHROPIC_CUSTOM_HEADERS"].splitlines()[-1] == (
        "X-Router-Context-Window-Caps: uncapped"
    )


def test_caps_marker_follows_refreshes_and_is_restored(tmp_path):
    path = tmp_path / "settings.json"
    original = {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Unrelated: keep"}}
    configured, state = claude_code.plan_configuration(
        original,
        path,
        "https://router.example",
        "secret",
        "model",
        context_window_caps="capped",
    )
    assert "X-Router-Context-Window-Caps: capped" in (
        configured["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    )

    refreshed, state = claude_code.plan_context_window_caps_update(
        configured, path, state, "uncapped"
    )
    assert "X-Router-Context-Window-Caps: uncapped" in (
        refreshed["env"]["ANTHROPIC_CUSTOM_HEADERS"].splitlines()
    )
    assert claude_code.plan_restoration(refreshed, path, state) == original

    # A listing without a marker (an older Router) sends no header.
    unmarked, state = claude_code.plan_context_window_caps_update(
        refreshed, path, state, None
    )
    assert (
        "X-Router-Context-Window-Caps"
        not in (unmarked["env"]["ANTHROPIC_CUSTOM_HEADERS"])
    )
    assert claude_code.plan_restoration(unmarked, path, state) == original


def test_configuration_merges_custom_headers_and_restores_them(tmp_path):
    path = tmp_path / "settings.json"
    original = {
        "env": {
            "ANTHROPIC_CUSTOM_HEADERS": ("X-Unrelated: keep\nX-Gateway-Model-View: all")
        }
    }

    configured, state = claude_code.plan_configuration(
        original, path, "https://router.example", "secret", "model"
    )

    assert configured["env"]["ANTHROPIC_CUSTOM_HEADERS"] == (
        "X-Unrelated: keep\nX-Gateway-Client: claude-code\n"
        f"X-Gateway-Ramp-Cli-Version: {__version__}"
    )
    assert claude_code.plan_restoration(configured, path, state) == original


def test_model_view_update_preserves_unrelated_header_edits(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Unrelated: old"}},
        path,
        "https://router.example",
        "secret",
        "model",
    )
    configured["env"]["ANTHROPIC_CUSTOM_HEADERS"] = (
        "X-Unrelated: new\nX-Added-Later: keep\nX-Gateway-Client: claude-code"
    )

    expanded, state = claude_code.plan_model_view_update(configured, path, state, "all")

    assert expanded["env"]["ANTHROPIC_CUSTOM_HEADERS"].endswith(
        "X-Gateway-Model-View: all"
    )
    restored = claude_code.plan_restoration(expanded, path, state)
    assert restored["env"]["ANTHROPIC_CUSTOM_HEADERS"] == (
        "X-Unrelated: new\nX-Added-Later: keep"
    )


def test_refresh_does_not_claim_a_user_edited_model_view(tmp_path):
    path = tmp_path / "settings.json"
    configured, state = claude_code.plan_configuration(
        {}, path, "https://router.example", "secret", "model"
    )
    configured["env"]["ANTHROPIC_CUSTOM_HEADERS"] += "\nX-Gateway-Model-View: all"
    refreshed, fresh = claude_code.plan_configuration(
        configured,
        path,
        "https://router.example",
        "secret",
        "model",
        model_view_all=True,
    )
    state = claude_code.merge_states(state, fresh, preserve_model_view_ownership=True)

    restored = claude_code.plan_restoration(refreshed, path, state)

    assert restored["env"]["ANTHROPIC_CUSTOM_HEADERS"] == ("X-Gateway-Model-View: all")


def test_a_refresh_after_an_upgrade_rewrites_the_version_it_still_owns(
    tmp_path, monkeypatch
):
    # The header is Router's to keep current and Router's to remove: a refresh
    # by a newer CLI must replace the older value rather than orphan it, and
    # unconfigure must then recognize the newer value as its own.
    path = tmp_path / "settings.json"
    original = {"env": {"ANTHROPIC_CUSTOM_HEADERS": "X-Unrelated: keep"}}
    configured, state = claude_code.plan_configuration(
        original, path, "https://router.example", "secret", "model"
    )
    monkeypatch.setattr(claude_code, "__version__", "9.9.9")

    refreshed, fresh = claude_code.plan_configuration(
        configured, path, "https://router.example", "secret", "model"
    )
    state = claude_code.merge_states(state, fresh, preserve_model_view_ownership=True)

    assert refreshed["env"]["ANTHROPIC_CUSTOM_HEADERS"] == (
        "X-Unrelated: keep\nX-Gateway-Client: claude-code\n"
        "X-Gateway-Ramp-Cli-Version: 9.9.9"
    )
    assert claude_code.plan_restoration(refreshed, path, state) == original


def test_capability_overrides_are_not_written(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_models(monkeypatch)

    CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    # These have no effect behind ANTHROPIC_BASE_URL, so writing them would
    # only imply a per-model effort UI that Claude Code cannot render.
    env = json.loads((tmp_path / "settings.json").read_text())["env"]
    assert not [key for key in env if key.endswith("_SUPPORTED_CAPABILITIES")]


def test_an_existing_api_key_is_cleared_and_restored(tmp_path):
    # Two auth variables at once is ambiguous to Claude Code, so a profile that
    # previously used an API key could send the stale credential instead of the
    # Router token.
    path = tmp_path / "settings.json"
    original = {"env": {"ANTHROPIC_API_KEY": "sk-old", "MY_OWN": "keep"}}

    updated, state = claude_code.plan_configuration(
        original, path, "https://router-api.ramp.com", "router-secret", "gpt-5.4"
    )

    assert "ANTHROPIC_API_KEY" not in updated["env"]
    assert updated["env"]["ANTHROPIC_AUTH_TOKEN"] == "router-secret"
    assert updated["env"]["MY_OWN"] == "keep"

    # It was the user's, so unconfigure has to give it back.
    assert claude_code.plan_restoration(updated, path, state) == original


def test_settings_are_read_after_the_model_request(monkeypatch, tmp_path):
    # The settings are rewritten whole, so a snapshot taken before the network
    # call would discard anything written while the request was in flight.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"env": {}}))

    def get(url, *, headers, timeout):
        path.write_text(json.dumps({"theme": "written-mid-flight", "env": {}}))
        return httpx.Response(
            200,
            json={
                "data": [
                    {
                        "id": "gpt-5.4",
                        "owned_by": "openai",
                        "router": _router_metadata("gpt-5.4"),
                    }
                ]
            },
            request=httpx.Request("GET", url),
        )

    monkeypatch.setattr(router_module.httpx, "get", get)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(path.read_text())["theme"] == "written-mid-flight"


def test_a_model_chosen_after_configuring_survives_unconfigure(tmp_path):
    # Claude Code writes this itself when someone picks a different model.
    # Replacing it with the snapshot from before Router was configured would
    # silently undo their choice.
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {"model": "claude-opus-4-8"}, path, "https://router.example", "k", "gpt-5.6-sol"
    )
    assert updated["model"] == "gpt-5.6-sol"

    chosen_since = {**updated, "model": "claude-sonnet-4-6"}
    restored = claude_code.plan_restoration(chosen_since, path, state)

    assert restored["model"] == "claude-sonnet-4-6"


def test_a_different_router_model_selected_since_configure_is_still_removed(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router.example", "k", "claude-router-gpt-5-6-sol"
    )

    switched = {**updated, "model": "claude-router-deepseek-v4-flash"}
    restored = claude_code.plan_restoration(switched, path, state)

    assert "model" not in restored


def test_a_stale_router_model_is_not_captured_as_the_original_setup(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {"model": "claude-router-deepseek-v4-flash"},
        path,
        "https://router.example",
        "k",
        "claude-router-gpt-5-6-sol",
    )

    assert state["top_level"]["model"] == {"present": False, "value": None}
    assert "model" not in claude_code.plan_original_settings(state)
    assert "model" not in claude_code.plan_restoration(updated, path, state)


@pytest.mark.parametrize(
    "stale",
    [
        "claude-fable-router-5-6-sol-419255[1m]",
        "claude-fable-router-model-1e3b36d63ed19af0",
        "claude-router-switchyard-3e865a[1m]",
    ],
)
def test_cowork_shaped_router_ids_are_router_models_too(tmp_path, stale):
    # Claude Desktop writes Router's claude-fable-router- ids into the shared
    # settings; only the claude-router- prefix used to be recognized, so a
    # Desktop selection was captured as the user's own pre-Router model.
    assert claude_code._is_router_model(stale)
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {"model": stale}, path, "https://router.example", "k", "claude-router-sol"
    )

    assert state["top_level"]["model"] == {"present": False, "value": None}
    assert "model" not in claude_code.plan_original_settings(state)
    assert "model" not in claude_code.plan_restoration(
        {**updated, "model": stale}, path, state
    )


def test_legacy_state_cannot_restore_a_stale_router_model(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router.example", "k", "claude-router-gpt-5-6-sol"
    )
    # Older receipts could capture a Router model as if it predated Router.
    state["top_level"]["model"] = {
        "present": True,
        "value": "claude-router-deepseek-v4-flash",
    }

    assert "model" not in claude_code.plan_original_settings(state)
    assert "model" not in claude_code.plan_restoration(updated, path, state)


def test_an_untouched_setting_is_still_put_back(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {"model": "claude-opus-4-8"}, path, "https://router.example", "k", "gpt-5.6-sol"
    )

    restored = claude_code.plan_restoration(updated, path, state)

    assert restored["model"] == "claude-opus-4-8"
    assert "ANTHROPIC_BASE_URL" not in restored.get("env", {})


def test_a_gateway_pointed_elsewhere_since_is_left_alone(tmp_path):
    path = tmp_path / "settings.json"
    updated, state = claude_code.plan_configuration(
        {}, path, "https://router.example", "k", "gpt-5.6-sol"
    )

    moved = {
        **updated,
        "env": {**updated["env"], "ANTHROPIC_BASE_URL": "https://elsewhere"},
    }
    restored = claude_code.plan_restoration(moved, path, state)

    assert restored["env"]["ANTHROPIC_BASE_URL"] == "https://elsewhere"


_STATUSLINE_SCRIPT = "#!/usr/bin/env python3\nprint('router statusline')\n"


def _mock_router_endpoints(monkeypatch, script=_STATUSLINE_SCRIPT):
    """Serve both the model list and the status line asset."""
    models = [
        {
            "id": "gpt-5.4",
            "owned_by": "openai",
            "router": _router_metadata("gpt-5.4"),
        }
    ]
    urls = []

    def get(url, *, headers, timeout):
        urls.append(url)
        request = httpx.Request("GET", url)
        if url.endswith("/claude-code-statusline"):
            if script is None:
                raise httpx.ConnectError("unreachable", request=request)
            return httpx.Response(200, text=script, request=request)
        return httpx.Response(200, json={"data": models}, request=request)

    monkeypatch.setattr(router_module.httpx, "get", get)
    return urls


@_STATUS_LINE_IS_POSIX_ONLY
def test_configure_installs_the_status_line(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    urls = _mock_router_endpoints(monkeypatch)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    # Served by the dashboard origin, not the data plane the gateway URL names.
    assert "https://app.router.com/claude-code-statusline" in urls
    script = tmp_path / "ramp-router-statusline"
    assert script.read_text() == _STATUSLINE_SCRIPT
    assert script.stat().st_mode & stat.S_IXUSR
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert settings["statusLine"] == {
        "type": "command",
        "command": claude_code.statusline_command(tmp_path / "settings.json"),
    }
    # The script's ANTHROPIC_BASE_URL fallback points at the data plane, which
    # does not serve the session-usage endpoint, so the control-plane origin
    # has to be written explicitly.
    assert settings["env"]["ROUTER_BASE_URL"] == "https://app.router.com"


def test_a_status_line_the_user_configured_is_left_alone(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    theirs = {"type": "command", "command": "/home/me/my-statusline.sh"}
    settings_path = tmp_path / "settings.json"
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"statusLine": theirs}))

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    assert json.loads(settings_path.read_text())["statusLine"] == theirs


@_STATUS_LINE_IS_POSIX_ONLY
def test_a_repeat_configure_refreshes_the_status_line(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    runner = CliRunner()
    _mock_router_endpoints(monkeypatch)
    first = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert first.exit_code == 0, first.output

    fixed = "#!/usr/bin/env python3\nprint('fixed')\n"
    _mock_router_endpoints(monkeypatch, script=fixed)
    second = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert second.exit_code == 0, second.output
    assert (tmp_path / "ramp-router-statusline").read_text() == fixed
    # Still wired: our own entry is ours to rewrite.
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert settings["statusLine"]["command"] == claude_code.statusline_command(
        tmp_path / "settings.json"
    )


def test_a_failed_status_line_download_does_not_fail_configure(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch, script=None)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    assert "Skipping the Claude Code Router status line" in result.output
    assert not (tmp_path / "ramp-router-statusline").exists()
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert "statusLine" not in settings
    # The gateway configuration itself still went through.
    assert settings["env"]["ANTHROPIC_AUTH_TOKEN"] == "secret"


def test_a_block_page_is_not_installed_as_the_status_line(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch, script="<html>blocked</html>")

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "ramp-router-statusline").exists()
    assert "statusLine" not in json.loads((tmp_path / "settings.json").read_text())


@_STATUS_LINE_IS_POSIX_ONLY
def test_a_missing_python3_skips_the_status_line(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    monkeypatch.setattr(router_module.shutil, "which", lambda name: None)

    result = CliRunner().invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert result.exit_code == 0, result.output
    assert "python3 was not found" in result.output
    assert not (tmp_path / "ramp-router-statusline").exists()


def test_unconfigure_removes_the_status_line(monkeypatch, tmp_path):
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert configured.exit_code == 0, configured.output

    result = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])

    assert result.exit_code == 0, result.output
    assert not (tmp_path / "ramp-router-statusline").exists()
    settings = json.loads((tmp_path / "settings.json").read_text())
    assert "statusLine" not in settings
    assert "ROUTER_BASE_URL" not in settings.get("env", {})


def test_windows_runs_the_status_line_through_ramp(monkeypatch, tmp_path):
    _simulate_windows(monkeypatch)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    runner = CliRunner()
    settings_path = tmp_path / "settings.json"

    configured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )

    assert configured.exit_code == 0, configured.output
    original = json.loads(settings_path.read_text())
    script = (tmp_path / "ramp-router-statusline").as_posix()
    assert original["statusLine"] == {
        "type": "command",
        "command": f"{_WINDOWS_RAMP} router run-cost-script {script}",
    }

    for action in ("disable", "enable"):
        toggled = runner.invoke(cli, ["--human", "router", "harness-widget", action])
        assert toggled.exit_code == 0, toggled.output
        settings = json.loads(settings_path.read_text())
        assert ("statusLine" in settings) is (action == "enable")
    assert settings == original

    removed = runner.invoke(cli, ["--human", "router", "unconfigure", "claude-code"])

    assert removed.exit_code == 0, removed.output
    assert "statusLine" not in json.loads(settings_path.read_text())
    assert not (tmp_path / "ramp-router-statusline").exists()


def test_a_status_line_changed_since_is_left_by_unconfigure(tmp_path):
    path = tmp_path / "settings.json"
    ours = claude_code.statusline_command(path)
    updated, state = claude_code.plan_configuration(
        {},
        path,
        "https://router-api.ramp.com",
        "secret",
        "gpt-5.4",
        statusline=ours,
    )
    assert updated["statusLine"] == {"type": "command", "command": ours}

    theirs = {"type": "command", "command": "/home/me/mine.sh"}
    changed_since = {**updated, "statusLine": theirs}
    restored = claude_code.plan_restoration(changed_since, path, state)

    assert restored["statusLine"] == theirs


def _legacy_state(path, settings):
    """Write the state a CLI predating the status line would have left."""
    updated, state = claude_code.plan_configuration(
        settings, path, "https://router-api.ramp.com", "secret", "gpt-5.4"
    )
    state["env"].pop("ROUTER_BASE_URL")
    state["written"]["env"].pop("ROUTER_BASE_URL")
    state.pop("statusLine", None)
    claude_code.state_path(path).parent.mkdir(parents=True, exist_ok=True)
    claude_code.state_path(path).write_text(json.dumps(state) + "\n")
    return updated


def test_state_written_before_the_status_line_still_reads(tmp_path):
    # A state file from a CLI predating the status line lacks its snapshots.
    # It must still read, and restoring from it must not delete values this
    # older configure never wrote.
    path = tmp_path / "settings.json"
    updated = _legacy_state(path, {})

    read = claude_code.read_state(path)
    later = {
        **updated,
        "statusLine": {"type": "command", "command": "/home/me/mine.sh"},
        "env": {**updated["env"], "ROUTER_BASE_URL": "https://mine.example"},
    }
    restored = claude_code.plan_restoration(later, path, read)

    assert restored["statusLine"]["command"] == "/home/me/mine.sh"
    assert restored["env"]["ROUTER_BASE_URL"] == "https://mine.example"


def test_a_reconfigure_over_legacy_state_keeps_values_set_since(monkeypatch, tmp_path):
    # A pre-status-line state file has no snapshot for the newly owned keys.
    # A repeat configure must adopt fresh snapshots for them, or unconfigure
    # restores their presumed absence and deletes what the user set since.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    settings_path = tmp_path / "settings.json"
    theirs = {"type": "command", "command": "/home/me/my-statusline.sh"}
    settings = {
        "statusLine": theirs,
        "env": {"ROUTER_BASE_URL": "https://mine.example"},
    }
    updated = _legacy_state(settings_path, settings)
    settings_path.write_text(
        json.dumps(
            {
                **updated,
                "statusLine": theirs,
                "env": {**updated["env"], "ROUTER_BASE_URL": "https://mine.example"},
            }
        )
    )

    runner = CliRunner()
    reconfigured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert reconfigured.exit_code == 0, reconfigured.output
    # The user's own status line survives the reconfigure untouched, while the
    # usage origin is Router's to overwrite.
    settings = json.loads(settings_path.read_text())
    assert settings["statusLine"] == theirs
    assert settings["env"]["ROUTER_BASE_URL"] == "https://app.router.com"

    unconfigured = runner.invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert unconfigured.exit_code == 0, unconfigured.output
    settings = json.loads(settings_path.read_text())
    assert settings["statusLine"] == theirs
    assert settings["env"]["ROUTER_BASE_URL"] == "https://mine.example"


def test_a_reconfigure_over_legacy_state_adds_the_auto_compact_cap(
    monkeypatch, tmp_path
):
    # Existing setups gain the cap through the same configure/refresh path
    # the session-start sync runs, and a state file predating it must still
    # read and must not make unconfigure delete a window the user set since.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    settings_path = tmp_path / "settings.json"
    updated = _legacy_state(settings_path, {})
    updated["env"].pop(claude_code.AUTO_COMPACT_WINDOW_ENV)
    state = json.loads(claude_code.state_path(settings_path).read_text())
    state["env"].pop(claude_code.AUTO_COMPACT_WINDOW_ENV)
    state["written"]["env"].pop(claude_code.AUTO_COMPACT_WINDOW_ENV)
    claude_code.state_path(settings_path).write_text(json.dumps(state) + "\n")
    settings_path.write_text(
        json.dumps(
            {
                **updated,
                "env": {
                    **updated["env"],
                    claude_code.AUTO_COMPACT_WINDOW_ENV: "1000000",
                },
            }
        )
    )

    runner = CliRunner()
    reconfigured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert reconfigured.exit_code == 0, reconfigured.output
    settings = json.loads(settings_path.read_text())
    assert settings["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == str(
        claude_code.AUTO_COMPACT_WINDOW_TOKENS
    )

    unconfigured = runner.invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert unconfigured.exit_code == 0, unconfigured.output
    settings = json.loads(settings_path.read_text())
    assert settings["env"][claude_code.AUTO_COMPACT_WINDOW_ENV] == "1000000"


def test_a_user_status_line_never_becomes_router_state(monkeypatch, tmp_path):
    # A user with their own status line configures Router, then changes their
    # status line, then reconfigures. The slot was never Router's, so neither
    # configure may record it, and unconfigure must leave the newest choice.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    _mock_router_endpoints(monkeypatch)
    settings_path = tmp_path / "settings.json"
    first = {"type": "command", "command": "/home/me/first.sh"}
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    settings_path.write_text(json.dumps({"statusLine": first}))

    runner = CliRunner()
    configured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert configured.exit_code == 0, configured.output
    assert "statusLine" not in json.loads(
        (tmp_path / "ramp-router-state.json").read_text()
    )

    second = {"type": "command", "command": "/home/me/second.sh"}
    settings = json.loads(settings_path.read_text())
    settings_path.write_text(json.dumps({**settings, "statusLine": second}))
    reconfigured = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert reconfigured.exit_code == 0, reconfigured.output
    assert json.loads(settings_path.read_text())["statusLine"] == second

    unconfigured = runner.invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert unconfigured.exit_code == 0, unconfigured.output
    assert json.loads(settings_path.read_text())["statusLine"] == second


@_STATUS_LINE_IS_POSIX_ONLY
def test_a_slot_taken_since_the_first_configure_is_freed_again(monkeypatch, tmp_path):
    # First configure could not install the status line; the user still has
    # none when a repeat configure succeeds and takes the empty slot. The
    # merged state must adopt that fresh snapshot so unconfigure frees it.
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    runner = CliRunner()
    _mock_router_endpoints(monkeypatch, script=None)
    first = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert first.exit_code == 0, first.output
    settings_path = tmp_path / "settings.json"
    assert "statusLine" not in json.loads(settings_path.read_text())

    _mock_router_endpoints(monkeypatch)
    second = runner.invoke(
        cli, ["--human", "router", "configure", "claude-code", "--api-key", "secret"]
    )
    assert second.exit_code == 0, second.output
    assert json.loads(settings_path.read_text())["statusLine"] == {
        "type": "command",
        "command": claude_code.statusline_command(settings_path),
    }

    unconfigured = runner.invoke(
        cli, ["--human", "router", "unconfigure", "claude-code"]
    )

    assert unconfigured.exit_code == 0, unconfigured.output
    assert "statusLine" not in json.loads(settings_path.read_text())


def test_the_status_line_origin_follows_a_base_url_override(monkeypatch):
    monkeypatch.delenv("RAMP_ROUTER_BASE_URL", raising=False)
    assert router_module._statusline_origin() == "https://app.router.com"

    # A base-URL override names a single-origin deployment, so the same host
    # serves the script and the usage endpoint.
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://qa-router.ramp.dev/v1")
    assert router_module._statusline_origin() == "https://qa-router.ramp.dev"

    # Known deployments have their own dashboard host.
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://internal-api.router.com/v1")
    assert router_module._statusline_origin() == "https://internal.router.com"

    # An explicitly configured UI URL wins over any derivation.
    monkeypatch.setenv("RAMP_ROUTER_UI_URL", "https://dashboard.example/")
    assert router_module._statusline_origin() == "https://dashboard.example"


def test_the_browser_handoff_follows_the_base_url_deployment(monkeypatch):
    monkeypatch.setenv("RAMP_ROUTER_BASE_URL", "https://internal-api.router.com/v1")
    assert router_module.router_ui_url() == "https://internal.router.com"


_SYNC_COMMAND = (
    "[ -x /opt/ramp-cli/bin/ramp ] && /opt/ramp-cli/bin/ramp "
    "router sync --hook --client claude-code || true"
)


def test_plan_session_start_hook_is_idempotent_and_repairs_the_command():
    settings, state = claude_code.plan_session_start_hook({}, {}, _SYNC_COMMAND)
    again, state = claude_code.plan_session_start_hook(settings, state, _SYNC_COMMAND)

    assert again == settings
    (entry,) = again["hooks"]["SessionStart"]
    assert entry["hooks"][0]["command"] == _SYNC_COMMAND
    assert state[claude_code.SESSION_START_HOOK_STATE_KEY] == entry

    moved = "[ -x /new/ramp ] && /new/ramp router sync --hook || true"
    repaired, state = claude_code.plan_session_start_hook(again, state, moved)

    (entry,) = repaired["hooks"]["SessionStart"]
    assert entry["hooks"][0]["command"] == moved
    assert state[claude_code.SESSION_START_HOOK_STATE_KEY] == entry


def test_plan_session_start_hook_leaves_an_unreadable_layout_alone():
    for hooks in ("not-an-object", {"SessionStart": "not-a-list"}):
        settings = {"hooks": hooks}
        updated, state = claude_code.plan_session_start_hook(
            settings, {}, _SYNC_COMMAND
        )
        assert updated == settings
        assert claude_code.SESSION_START_HOOK_STATE_KEY not in state


def test_removal_requires_the_receipt_and_spares_mixed_entries():
    ours = claude_code.session_start_hook_entry(_SYNC_COMMAND)
    settings = {"hooks": {"SessionStart": [ours]}}
    # Without the state key the entry was authored by the user and stays.
    assert claude_code.plan_session_start_hook_removal(settings, {}) == settings

    mixed = {
        "matcher": "startup",
        "hooks": [
            {"type": "command", "command": _SYNC_COMMAND},
            {"type": "command", "command": "/home/me/context.sh"},
        ],
    }
    settings = {"hooks": {"SessionStart": [mixed, ours]}}
    state = {claude_code.SESSION_START_HOOK_STATE_KEY: ours}

    restored = claude_code.plan_session_start_hook_removal(settings, state)

    # The user's arrangement — even one that invokes the sync — survives.
    assert restored == {"hooks": {"SessionStart": [mixed]}}


def test_hook_ownership_consumes_only_one_identical_entry():
    ours = claude_code.session_start_hook_entry(_SYNC_COMMAND)
    settings = {"hooks": {"SessionStart": [ours, ours]}}
    state = {claude_code.SESSION_START_HOOK_STATE_KEY: ours}

    refreshed, refreshed_state = claude_code.plan_session_start_hook(
        settings, state, _SYNC_COMMAND
    )

    assert refreshed == {"hooks": {"SessionStart": [ours]}}
    assert refreshed_state[claude_code.SESSION_START_HOOK_STATE_KEY] == "user-managed"
    assert claude_code.plan_session_start_hook_removal(settings, state) == {
        "hooks": {"SessionStart": [ours]}
    }


def test_hook_removal_restores_preexisting_empty_containers():
    for original in ({"hooks": {}}, {"hooks": {"SessionStart": []}}):
        configured, state = claude_code.plan_session_start_hook(
            original, {}, _SYNC_COMMAND
        )

        assert (
            claude_code.plan_session_start_hook_removal(configured, state) == original
        )


def test_hook_detection_ignores_commands_that_only_mention_sync():
    for command in ("echo 'router sync --hook'", "ramp router sync --hooked"):
        mentioned = {
            "matcher": "startup",
            "hooks": [{"type": "command", "command": command}],
        }
        updated, state = claude_code.plan_session_start_hook(
            {"hooks": {"SessionStart": [mentioned]}}, {}, _SYNC_COMMAND
        )

        assert updated["hooks"]["SessionStart"] == [
            mentioned,
            claude_code.session_start_hook_entry(_SYNC_COMMAND),
        ]
        assert state[claude_code.SESSION_START_HOOK_STATE_KEY] != "user-managed"


def test_plan_session_start_hook_defers_to_a_user_wrapper():
    wrapper = {
        "matcher": "startup",
        "hooks": [
            {"type": "command", "command": "nice /custom/ramp router sync --hook"}
        ],
    }
    settings = {"hooks": {"SessionStart": [wrapper]}}

    updated, state = claude_code.plan_session_start_hook(settings, {}, _SYNC_COMMAND)

    assert updated == settings
    assert state[claude_code.SESSION_START_HOOK_STATE_KEY] == "user-managed"

    # A wrapper added after ours supersedes it: keeping both would run the
    # sync twice per session start.
    ours = claude_code.session_start_hook_entry(_SYNC_COMMAND)
    settings = {"hooks": {"SessionStart": [ours, wrapper]}}
    state = {claude_code.SESSION_START_HOOK_STATE_KEY: ours}

    updated, state = claude_code.plan_session_start_hook(settings, state, _SYNC_COMMAND)

    assert updated["hooks"]["SessionStart"] == [wrapper]
    assert state[claude_code.SESSION_START_HOOK_STATE_KEY] == "user-managed"

    # And once the user removes their wrapper, registration resumes.
    updated, state = claude_code.plan_session_start_hook(
        {"hooks": {"SessionStart": []}}, state, _SYNC_COMMAND
    )

    assert updated["hooks"]["SessionStart"] == [ours]
    assert state[claude_code.SESSION_START_HOOK_STATE_KEY] == ours


_STOP_SYNC_COMMAND = (
    "[ -x /opt/ramp-cli/bin/ramp ] && /opt/ramp-cli/bin/ramp "
    "router sync --hook --client claude-code --event stop || true"
)


def test_plan_stop_hook_registers_and_removes_a_matcherless_entry():
    settings, state = claude_code.plan_session_start_hook({}, {}, _SYNC_COMMAND)
    settings, state = claude_code.plan_stop_hook(settings, state, _STOP_SYNC_COMMAND)

    (entry,) = settings["hooks"]["Stop"]
    assert entry == claude_code.stop_hook_entry(_STOP_SYNC_COMMAND)
    assert "matcher" not in entry
    assert (
        entry["hooks"][0]["timeout"] == claude_code.SESSION_START_HOOK_TIMEOUT_SECONDS
    )
    assert state[claude_code.STOP_HOOK_STATE_KEY] == entry
    assert state[claude_code.STOP_PRESENT_STATE_KEY] is False
    again, again_state = claude_code.plan_stop_hook(settings, state, _STOP_SYNC_COMMAND)
    assert (again, again_state) == (settings, state)

    # Removing both entries also removes the hooks object this CLI created.
    restored = claude_code.plan_session_start_hook_removal(settings, state)
    restored = claude_code.plan_stop_hook_removal(restored, state)
    assert restored == {}


def test_plan_stop_hook_keeps_the_users_stop_entries_and_defers_to_a_wrapper():
    theirs = {"hooks": [{"type": "command", "command": "/home/me/notify.sh"}]}
    settings = {"hooks": {"Stop": [theirs]}}

    configured, state = claude_code.plan_stop_hook(settings, {}, _STOP_SYNC_COMMAND)

    assert configured["hooks"]["Stop"] == [
        theirs,
        claude_code.stop_hook_entry(_STOP_SYNC_COMMAND),
    ]
    assert claude_code.plan_stop_hook_removal(configured, state) == settings

    # A session-start registration is not a Stop registration: the event
    # flag tells them apart, so the user's SessionStart wrapper does not
    # stand the Stop hook down...
    wrapper = {"hooks": [{"type": "command", "command": _SYNC_COMMAND}]}
    configured, state = claude_code.plan_stop_hook(
        {"hooks": {"Stop": [wrapper]}}, {}, _STOP_SYNC_COMMAND
    )
    assert len(configured["hooks"]["Stop"]) == 2
    # ...while a user wrapper for the Stop event does, but only one naming
    # Claude Code: the reset the hook exists for runs for that client alone.
    other = {
        "hooks": [
            {
                "type": "command",
                "command": "nice /custom/ramp router sync --hook --event stop",
            }
        ]
    }
    configured, state = claude_code.plan_stop_hook(
        {"hooks": {"Stop": [other]}}, {}, _STOP_SYNC_COMMAND
    )
    assert len(configured["hooks"]["Stop"]) == 2
    assert state[claude_code.STOP_HOOK_STATE_KEY] != "user-managed"
    wrapper = {
        "hooks": [
            {
                "type": "command",
                "command": (
                    "nice /custom/ramp router sync --hook "
                    "--client claude-code --event stop"
                ),
            }
        ]
    }
    configured, state = claude_code.plan_stop_hook(
        {"hooks": {"Stop": [wrapper]}}, {}, _STOP_SYNC_COMMAND
    )
    assert configured == {"hooks": {"Stop": [wrapper]}}
    assert state[claude_code.STOP_HOOK_STATE_KEY] == "user-managed"


def test_original_settings_command_uses_a_quoted_absolute_path_on_windows(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(claude_code.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(claude_code.os, "name", "nt")
    settings = tmp_path / ".claude" / "settings.json"

    command = claude_code.original_settings_command(settings, use_default_model=True)

    expected = claude_code.original_settings_path(settings)
    assert command == f'claude --settings "{expected}" --model default'
