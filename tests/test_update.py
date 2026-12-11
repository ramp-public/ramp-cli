"""Tests for the ramp update command."""

from __future__ import annotations

import json
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from click.testing import CliRunner

from ramp_cli import install_record, version_check
from ramp_cli.commands import update as update_module
from ramp_cli.commands.update import _is_homebrew_install
from ramp_cli.main import cli, main
from ramp_cli.router_connectors import skill as connector_skill
from ramp_cli.skills import get_skill_content, record_receipt
from ramp_cli.skills.remote import active_skills_dir
from ramp_cli.version_check import (
    UpdateCheckError,
    _write_cache,
    latest_version,
    parse_version,
)


@pytest.fixture(autouse=True)
def _posix_update_flow_on_windows_hosts(monkeypatch):
    """Keep the POSIX update tests POSIX when the suite runs on Windows.

    On Windows the update runs the real PowerShell installer, so an unmocked
    test would install over the developer's own profile. Tests that cover the
    Windows flow patch the platform back themselves.
    """
    if sys.platform == "win32":
        monkeypatch.setattr("ramp_cli.commands.update.sys.platform", "linux")


def _invoke(args, **kwargs):
    runner = CliRunner()
    return runner.invoke(cli, args, catch_exceptions=False, **kwargs)


_DEFAULT_MANAGED_TARGET = Path("/managed/skills")


@contextmanager
def _interactive_update(targets=(_DEFAULT_MANAGED_TARGET,)):
    with (
        patch("ramp_cli.commands.update.__version__", "0.1.3"),
        patch("ramp_cli.commands.update.latest_version", return_value="0.2.0"),
        patch("ramp_cli.commands.update.shutil.which") as mock_which,
        patch("ramp_cli.commands.update.subprocess.run") as mock_run,
        patch("ramp_cli.commands.update.suppress_next_update_notice"),
        patch("ramp_cli.commands.update._is_homebrew_install", return_value=False),
        patch("ramp_cli.commands.update._is_interactive", return_value=True),
        patch(
            "ramp_cli.commands.update.managed_skill_targets",
            return_value=list(targets),
        ),
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/usr/local/bin/ramp",
        }[command]
        yield mock_run


class TestUpdateAlreadyCurrent:
    @patch("ramp_cli.commands.update.latest_version", return_value="0.1.3")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_up_to_date(self, mock_latest, isolated_config):
        result = _invoke(["update"])
        assert result.exit_code == 0
        assert "Already up to date" in result.output

    @patch("ramp_cli.commands.update.latest_version", return_value="0.1.2")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_ahead_of_latest(self, mock_latest, isolated_config):
        result = _invoke(["update"])
        assert result.exit_code == 0
        assert "Already up to date" in result.output


class TestUpdateAvailable:
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which", return_value="/usr/bin/curl")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_runs_install_script(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        isolated_config,
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/usr/local/bin/ramp",
        }[command]
        mock_run.return_value = MagicMock(returncode=0)
        result = _invoke(["update"], env={"RAMP_INSTALL_DIR": "/usr/local/bin"})
        assert result.exit_code == 0
        assert "v0.1.3" in result.output
        assert "v0.2.0" in result.output
        assert "installed binary passed checksum verification" in result.output
        mock_run.assert_called_once()
        cmd = mock_run.call_args_list[0].args[0]
        assert "agents.ramp.com/install.sh" in cmd[-1]
        assert 'sh "$tmp" --no-skills' in cmd[-1]
        assert "agent skills" not in result.output
        mock_notice.assert_called_once_with()

    def test_declining_skills_update_does_not_install_skills(self, isolated_config):
        with _interactive_update() as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = _invoke(
                ["--human", "update"],
                input="n\n",
                env={"RAMP_INSTALL_DIR": "/usr/local/bin"},
            )

        assert result.exit_code == 0
        assert str(_DEFAULT_MANAGED_TARGET) in result.output
        assert "latest version? [y/N]: n" in result.output
        assert "Ramp skills were not updated." in result.output
        mock_run.assert_called_once()

    def test_no_managed_targets_skips_skills_update(self, isolated_config):
        with _interactive_update(targets=()) as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = _invoke(
                ["--human", "update"], env={"RAMP_INSTALL_DIR": "/usr/local/bin"}
            )

        assert result.exit_code == 0
        assert "Update these skills" not in result.output
        mock_run.assert_called_once()

    def test_no_input_skips_skills_update(self, isolated_config):
        with _interactive_update() as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = _invoke(
                ["--human", "--no-input", "update"],
                env={"RAMP_INSTALL_DIR": "/usr/local/bin"},
            )

        assert result.exit_code == 0
        assert "Ramp-managed skills are installed in" not in result.output
        mock_run.assert_called_once()

    def test_json_output_skips_skills_update(self, isolated_config):
        with _interactive_update() as mock_run:
            mock_run.return_value = MagicMock(returncode=0)
            result = _invoke(
                ["--output", "json", "update"],
                env={"RAMP_INSTALL_DIR": "/usr/local/bin"},
            )

        assert result.exit_code == 0
        assert "Ramp-managed skills are installed in" not in result.output
        mock_run.assert_called_once()

    def test_accepting_skills_update_refreshes_only_managed_skills(
        self, isolated_config, monkeypatch
    ):
        monkeypatch.delenv("RAMP_NO_SKILLS_UPDATE_CHECK", raising=False)
        monkeypatch.delenv("RAMP_SKILLS_VERSION", raising=False)
        connector_skill.refresh()
        catalog = active_skills_dir()
        for name in ("manage-bills", "spend-analysis"):
            skill = catalog / name / "SKILL.md"
            skill.parent.mkdir()
            skill.write_text(f"---\nname: ramp-{name}\n---\nOther skill\n")
        targets = (isolated_config / "claude-skills", isolated_config / "codex-skills")
        for target, name in zip(
            targets, ("ramp-prefer-ramp-connectors", "prefer-ramp-connectors")
        ):
            skill = target / name / "SKILL.md"
            skill.parent.mkdir(parents=True)
            skill.write_text("Old guidance\n")
            record_receipt(target, name)
            # A user-deleted skill still has a receipt; updating must not restore it.
            record_receipt(target, "ramp-spend-analysis")

        def run_installed_cli(command, **_kwargs):
            if command[1:3] == ["skills", "install"]:
                installed = _invoke(command[1:])
                assert installed.exit_code == 0, installed.output
            return MagicMock(returncode=0)

        with (
            _interactive_update(targets) as mock_run,
            patch("ramp_cli.output.formatter.is_tty", return_value=True),
            patch("ramp_cli.commands.skills._is_interactive", return_value=True),
            patch(
                "ramp_cli.commands.skills.latest_skills_version",
                return_value=catalog.name,
            ) as mock_latest,
        ):
            mock_run.side_effect = run_installed_cli
            result = _invoke(
                ["--human", "update"],
                input="y\n",
                env={"RAMP_INSTALL_DIR": "/usr/local/bin"},
            )

        mock_latest.assert_not_called()
        assert result.exit_code == 0
        assert all(str(target) in result.output for target in targets)
        assert "latest version? [y/N]: y" in result.output
        for target in targets:
            assert sorted(path.name for path in target.iterdir()) == [
                "ramp-prefer-ramp-connectors"
            ]
            assert (
                target / "ramp-prefer-ramp-connectors" / "SKILL.md"
            ).read_text() == get_skill_content("prefer-ramp-connectors")

    def test_skills_catalog_failure_does_not_touch_skill_directories(
        self, isolated_config
    ):
        with _interactive_update() as mock_run:
            mock_run.side_effect = [
                MagicMock(returncode=0),
                MagicMock(returncode=1),
            ]
            result = _invoke(
                ["--human", "update"],
                input="y\n",
                env={"RAMP_INSTALL_DIR": "/usr/local/bin"},
            )

        assert result.exit_code == 0
        assert "optional skills catalog could not be updated" in result.output
        assert [call.args[0] for call in mock_run.call_args_list[1:]] == [
            ["/usr/local/bin/ramp", "skills", "update"]
        ]

    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.8")
    @patch("ramp_cli.commands.update.sys.argv", ["/repo/.venv/bin/ramp"])
    def test_warns_when_updated_binary_is_shadowed_on_path(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        isolated_config,
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/repo/.venv/bin/ramp",
        }[command]
        mock_run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=0, stdout="ramp-cli, version 0.2.0\n"),
        ]

        result = _invoke(["update"], env={"RAMP_INSTALL_DIR": "/home/user/.local/bin"})

        assert result.exit_code == 0
        assert "WARNING: The updated ramp CLI is shadowed on PATH." in result.output
        assert "Resolved ramp:  /repo/.venv/bin/ramp (v0.1.8)" in result.output
        assert "Installed ramp: /home/user/.local/bin/ramp (v0.2.0)" in result.output
        assert "/home/user/.local/bin/ramp --version" in result.output
        assert "export PATH=/home/user/.local/bin:$PATH && hash -r" in result.output
        assert ["/repo/.venv/bin/ramp", "--version"] not in [
            call.args[0] for call in mock_run.call_args_list
        ]

    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("opencode",),
    )
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which", return_value="/usr/bin/curl")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_router_update_refreshes_only_configured_agents(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        mock_configured,
        isolated_config,
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/usr/local/bin/ramp",
        }[command]
        mock_run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=0),
        ]

        result = _invoke(["update"], env={"RAMP_INSTALL_DIR": "/usr/local/bin"})

        assert result.exit_code == 0
        assert "configured agents only: OpenCode" in result.output
        assert result.output.index(
            "installed binary passed checksum verification"
        ) < result.output.index("configured agents only: OpenCode")
        assert mock_run.call_count == 2
        install_command = mock_run.call_args_list[0].args[0][-1]
        assert mock_run.call_args_list[0].kwargs == {
            "capture_output": True,
            "text": True,
        }
        assert 'sh "$tmp" --no-skills' in install_command
        assert "--router" not in install_command
        assert mock_run.call_args_list[1].args[0] == [
            "/usr/local/bin/ramp",
            "router",
            "refresh",
        ]

    @patch("ramp_cli.commands.update._cowork_configured", return_value=True)
    @patch("ramp_cli.commands.update._cursor_agent_installed", return_value=False)
    @patch("ramp_cli.commands.update._cursor_list_kept", return_value=False)
    @patch("ramp_cli.commands.update.configured_router_clients", return_value=())
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which", return_value="/usr/bin/curl")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_background_update_refreshes_desktop_only_agent_models_only(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        mock_clients,
        mock_cursor_list,
        mock_cursor_agent,
        mock_cowork,
        isolated_config,
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/usr/local/bin/ramp",
        }[command]
        mock_run.side_effect = [MagicMock(returncode=0), MagicMock(returncode=0)]

        result = _invoke(
            ["update", "--background"],
            env={"RAMP_INSTALL_DIR": "/usr/local/bin"},
        )

        assert result.exit_code == 0, result.output
        assert mock_run.call_args_list[1].args[0] == [
            str(Path("/usr/local/bin") / "ramp"),
            "--no-input",
            "router",
            "refresh",
            "--models-only",
        ]
        mock_notice.assert_called_once_with()

    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("opencode",),
    )
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    @patch("ramp_cli.commands.update.sys.platform", "win32")
    def test_windows_update_uses_the_powershell_installer(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        mock_configured,
        isolated_config,
    ):
        # Windows has no sh or curl requirement; the .cmd launcher is reachable.
        mock_which.side_effect = lambda command: {
            "ramp": "C:/Users/user/.local/bin/ramp.cmd",
        }.get(command)
        mock_run.side_effect = [
            MagicMock(returncode=0),
            MagicMock(returncode=0),
        ]

        result = _invoke(
            ["update"], env={"RAMP_INSTALL_DIR": "C:/Users/user/.local/bin"}
        )

        assert result.exit_code == 0, result.output
        install = mock_run.call_args_list[0]
        assert install.args[0][0] == "powershell.exe"
        assert install.args[0][-1] == "irm https://agents.ramp.com/install.ps1 | iex"
        assert install.kwargs["env"]["RAMP_NO_SKILLS"] == "1"
        # Like the sh installer, its output shows only when it fails.
        assert install.kwargs["capture_output"] is True
        assert install.kwargs["text"] is True
        assert result.output.index(
            "installed binary passed checksum verification"
        ) < result.output.index("configured agents only: OpenCode")
        assert mock_run.call_args_list[1].args[0] == [
            str(Path("C:/Users/user/.local/bin") / "ramp.cmd"),
            "router",
            "refresh",
        ]

    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which", return_value=None)
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    @patch("ramp_cli.commands.update.sys.platform", "win32")
    def test_windows_install_failure_shows_installer_output(
        self, mock_latest, mock_which, mock_run, mock_brew, isolated_config
    ):
        mock_run.return_value = MagicMock(
            returncode=1,
            stdout="error Checksum verification failed.\n",
            stderr="Ramp CLI was not installed.\n",
        )

        result = _invoke(["update"])

        assert result.exit_code != 0
        assert "Checksum verification failed." in result.output
        assert "Ramp CLI was not installed." in result.output
        assert (
            'powershell -ExecutionPolicy ByPass -c "irm '
            'https://agents.ramp.com/install.ps1 | iex"'
        ) in result.output
        assert "curl" not in result.output

    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("opencode",),
    )
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which", return_value=None)
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    @patch("ramp_cli.commands.update.sys.platform", "win32")
    def test_windows_refresh_failure_hint_uses_powershell_syntax(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        mock_configured,
        isolated_config,
    ):
        mock_run.side_effect = [MagicMock(returncode=0), MagicMock(returncode=1)]

        result = _invoke(
            ["update"], env={"RAMP_INSTALL_DIR": "C:/Users/user/.local/bin"}
        )

        assert result.exit_code != 0
        launcher = str(Path("C:/Users/user/.local/bin") / "ramp.cmd")
        assert f"& '{launcher}' 'router' 'refresh'" in result.output

    @patch("ramp_cli.commands.update.sys.platform", "win32")
    def test_windows_git_bash_install_runs_through_sh(self):
        assert update_module._installed_invocation(
            Path("C:/Users/user/.local/bin/ramp"), "--version"
        ) == ["sh", str(Path("C:/Users/user/.local/bin/ramp")), "--version"]

    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which", return_value="/usr/bin/curl")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_install_failure(
        self, mock_latest, mock_which, mock_run, mock_brew, isolated_config
    ):
        mock_run.return_value = MagicMock(
            returncode=1, stdout="", stderr="error Checksum verification failed!\n"
        )
        result = _invoke(["update"])
        assert result.exit_code != 0
        assert "Checksum verification failed!" in result.output
        assert "Update failed" in result.output

    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("opencode", "pi", "conductor"),
    )
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_router_refresh_rejected_key_does_not_suggest_rerunning_refresh(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        mock_configured,
        isolated_config,
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/usr/local/bin/ramp",
        }[command]
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=4),
        ]

        result = _invoke(["update"], env={"RAMP_INSTALL_DIR": "/usr/local/bin"})

        assert result.exit_code == 4
        assert "installed binary passed checksum verification" in result.output
        assert "/usr/local/bin/ramp router refresh" not in result.output

    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("opencode",),
    )
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=False)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.shutil.which")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_router_refresh_non_auth_failure_suggests_retry(
        self,
        mock_latest,
        mock_which,
        mock_run,
        mock_notice,
        mock_brew,
        mock_configured,
        isolated_config,
    ):
        mock_which.side_effect = lambda command: {
            "curl": "/usr/bin/curl",
            "ramp": "/usr/local/bin/ramp",
        }[command]
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=1),
        ]

        result = _invoke(["update"], env={"RAMP_INSTALL_DIR": "/usr/local/bin"})

        assert result.exit_code == 1
        assert "/usr/local/bin/ramp router refresh" in result.output


class TestUpdateNpm:
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.latest_version")
    @patch(
        "ramp_cli.commands.update.npm_install_record",
        return_value={"owner": "@ramp/cli", "package": "@ramp/router"},
    )
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_npm_managed_install_prints_npm_command(
        self, mock_record, mock_latest, mock_run, isolated_config
    ):
        result = _invoke(["update"])
        assert result.exit_code == 0
        assert "installed by npm (@ramp/router)" in result.output
        assert "npm update -g @ramp/router" in result.output
        mock_latest.assert_not_called()
        mock_run.assert_not_called()

    def test_npm_managed_update_executes_helper_without_curl_or_skills(
        self, isolated_config
    ):
        command = ["/usr/bin/node", "/managed/npm-update.js"]
        with (
            patch(
                "ramp_cli.commands.update.npm_install_record",
                return_value={"owner": "@ramp/cli", "package": "@ramp/router"},
            ),
            patch("ramp_cli.commands.update.npm_update_command", return_value=command),
            patch("ramp_cli.commands.update.os.execv") as mock_exec,
            patch("ramp_cli.commands.update.sys.argv", ["ramp", "--quiet", "update"]),
            patch("ramp_cli.commands.update.subprocess.run") as mock_run,
            patch("ramp_cli.commands.update.latest_version") as mock_latest,
            patch(
                "ramp_cli.commands.update._offer_optional_skills_update"
            ) as mock_skills,
        ):
            result = _invoke(["--quiet", "update"])
        assert result.exit_code == 0
        mock_exec.assert_called_once_with(command[0], [*command, "--quiet", "update"])
        mock_run.assert_not_called()
        mock_latest.assert_not_called()
        mock_skills.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            ["update", "--dry-run"],
            ["update", "bogus"],
            ["--env", "bogus", "update"],
            ["update", "--output", "bogus"],
            ["--profile", "bogus", "update"],
            ["--agent", "--human", "update"],
        ],
    )
    def test_native_validation_rejects_bad_arguments_before_updating(
        self, args, isolated_config
    ):
        with (
            patch("ramp_cli.commands.update.os.execv") as mock_exec,
            patch("ramp_cli.commands.update.subprocess.run") as mock_run,
            patch("ramp_cli.commands.update.latest_version") as mock_latest,
        ):
            result = _invoke([*args, "--_npm-validate"])
        assert result.exit_code == 2
        mock_exec.assert_not_called()
        mock_run.assert_not_called()
        mock_latest.assert_not_called()

    @pytest.mark.parametrize(
        "args",
        [
            ["update"],
            ["--env=sandbox", "-ojson", "update"],
            ["-qo", "json", "update"],
            ["update", "--quiet", "--no-input", "--profile", "human"],
            ["--", "update"],
        ],
    )
    def test_native_validation_of_valid_flags_is_side_effect_free(
        self, args, isolated_config
    ):
        with (
            patch("ramp_cli.commands.update.os.execv") as mock_exec,
            patch("ramp_cli.commands.update.subprocess.run") as mock_run,
            patch("ramp_cli.commands.update.latest_version") as mock_latest,
        ):
            result = _invoke([*args, "--_npm-validate"])
        assert result.exit_code == 0
        assert "Current version" not in result.output
        mock_exec.assert_not_called()
        mock_run.assert_not_called()
        mock_latest.assert_not_called()

    @pytest.mark.parametrize(
        "args, expected_exit",
        [
            (["update", "--help"], 0),
            (["--env=sandbox", "-ojson", "update", "--help"], 0),
            (["-qo", "json", "update", "--help"], 0),
            (["--quiet", "--no-input", "update", "--help"], 0),
            (["--", "update", "--help"], 0),
            (["--env", "bogus", "update", "--help"], 2),
            (["--output", "bogus", "update", "--help"], 2),
            (["--profile", "bogus", "update", "--help"], 2),
            (["--agent", "--human", "update", "--help"], 2),
        ],
    )
    def test_legacy_help_validation_checks_root_values_without_updating(
        self, args, expected_exit, isolated_config
    ):
        # npm's legacy fallback rejects command-specific arguments first; these
        # safe help forms must still run real root callbacks, not any updater.
        with (
            patch("ramp_cli.commands.update.os.execv") as mock_exec,
            patch("ramp_cli.commands.update.subprocess.run") as mock_run,
            patch("ramp_cli.commands.update.latest_version") as mock_latest,
        ):
            result = _invoke(args)
        assert result.exit_code == expected_exit
        mock_exec.assert_not_called()
        mock_run.assert_not_called()
        mock_latest.assert_not_called()

    def test_failed_helper_does_not_fall_back_to_curl(self, isolated_config):
        with (
            patch(
                "ramp_cli.commands.update.npm_install_record",
                return_value={"owner": "@ramp/cli"},
            ),
            patch(
                "ramp_cli.commands.update.npm_update_command",
                return_value=["/usr/bin/node", "/managed/npm-update.js"],
            ),
            patch("ramp_cli.commands.update.os.execv", side_effect=OSError("missing")),
            patch("ramp_cli.commands.update.subprocess.run") as mock_run,
        ):
            result = _invoke(["update"])
        assert result.exit_code != 0
        assert "Could not start the npm updater" in result.output
        mock_run.assert_not_called()


class TestUpdateHomebrew:
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=True)
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_homebrew_install_routes_to_brew_upgrade(
        self, mock_latest, mock_brew, mock_run, isolated_config
    ):
        result = _invoke(["update"])
        assert result.exit_code == 0
        assert "Homebrew" in result.output
        assert "brew upgrade ramp-cli" in result.output
        mock_run.assert_not_called()

    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("pi",),
    )
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=True)
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_homebrew_update_refreshes_only_existing_router_configurations(
        self, mock_latest, mock_brew, mock_configured, isolated_config
    ):
        result = _invoke(["update"])

        assert result.exit_code == 0
        assert "brew upgrade ramp-cli && ramp router refresh" in result.output

    @patch("ramp_cli.commands.update._cowork_configured", return_value=False)
    @patch("ramp_cli.commands.update._cursor_agent_installed", return_value=False)
    @patch("ramp_cli.commands.update._cursor_list_kept", return_value=False)
    @patch(
        "ramp_cli.commands.update.configured_router_clients",
        return_value=("pi",),
    )
    @patch("ramp_cli.commands.update._homebrew_ramp_executable")
    @patch("ramp_cli.commands.update._homebrew_brew_executable")
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=True)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_homebrew_background_update_runs_brew_and_models_only_refresh(
        self,
        mock_latest,
        mock_run,
        mock_notice,
        mock_is_brew,
        mock_brew_bin,
        mock_brew_ramp,
        mock_clients,
        mock_cursor_list,
        mock_cursor_agent,
        mock_cowork,
        isolated_config,
    ):
        mock_brew_bin.return_value = Path("/opt/homebrew/bin/brew")
        mock_brew_ramp.return_value = Path("/opt/homebrew/bin/ramp")
        mock_run.side_effect = [
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=0, stdout="", stderr=""),
            MagicMock(returncode=0),
        ]

        result = _invoke(["update", "--background"])

        assert result.exit_code == 0, result.output
        assert [c.args[0] for c in mock_run.call_args_list] == [
            [str(Path("/opt/homebrew/bin/brew")), "update"],
            [str(Path("/opt/homebrew/bin/brew")), "upgrade", "ramp-cli"],
            [
                str(Path("/opt/homebrew/bin/ramp")),
                "--no-input",
                "router",
                "refresh",
                "--models-only",
            ],
        ]

    @patch("ramp_cli.commands.update._homebrew_brew_executable")
    @patch("ramp_cli.commands.update._is_homebrew_install", return_value=True)
    @patch("ramp_cli.commands.update.suppress_next_update_notice")
    @patch("ramp_cli.commands.update.subprocess.run")
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_homebrew_background_update_surfaces_brew_failure(
        self,
        mock_latest,
        mock_run,
        mock_notice,
        mock_is_brew,
        mock_brew_bin,
        isolated_config,
    ):
        mock_brew_bin.return_value = Path("/opt/homebrew/bin/brew")
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr="brew error")

        result = _invoke(["update", "--background"])

        assert result.exit_code != 0
        assert "Homebrew update failed" in result.output

    def test_npm_update_command_falls_back_to_recorded_node_path(
        self, tmp_path, monkeypatch
    ):
        dist = tmp_path / "dist"
        dist.mkdir()
        fake_node = tmp_path / "nvm" / "node"
        fake_node.parent.mkdir()
        fake_node.write_text("#!/bin/sh\n")
        fake_node.chmod(0o755)
        helper = dist / "npm-update.js"
        helper.write_text("// helper\n")
        (dist / "install.json").write_text(
            json.dumps(
                {
                    "owner": "@ramp/cli",
                    "package": "@ramp/router",
                    "nodePath": str(fake_node),
                }
            )
        )
        fake_exe = dist / "ramp-darwin-arm64"
        fake_exe.write_text("#!/bin/sh\n")
        monkeypatch.setattr(install_record.sys, "platform", "darwin")
        monkeypatch.setattr(install_record.sys, "executable", str(fake_exe))
        monkeypatch.setattr(install_record.shutil, "which", lambda _: None)

        assert install_record.npm_update_command() == [str(fake_node), str(helper)]

    @patch("ramp_cli.commands.update.sys")
    def test_detects_apple_silicon_homebrew_path(self, mock_sys):
        mock_sys.executable = (
            "/opt/homebrew/Cellar/ramp-cli/0.1.7/libexec/ramp-darwin-arm64"
        )
        assert _is_homebrew_install()

    @patch("ramp_cli.commands.update.sys")
    def test_detects_intel_homebrew_path(self, mock_sys):
        mock_sys.executable = (
            "/usr/local/Cellar/ramp-cli/0.1.7/libexec/ramp-darwin-amd64"
        )
        assert _is_homebrew_install()

    @patch("ramp_cli.commands.update.sys")
    def test_ignores_install_sh_path(self, mock_sys):
        mock_sys.executable = "/Users/zfield/.local/lib/ramp-cli/ramp-darwin-arm64"
        assert not _is_homebrew_install()

    @patch("ramp_cli.commands.update.sys")
    def test_ignores_brew_python_for_source_install(self, mock_sys):
        # uv / pip / source install on a Homebrew-managed Python: sys.executable
        # is the interpreter, not the ramp binary, so it lives under
        # Cellar/python@X.Y/... — we must NOT route to `brew upgrade ramp-cli`.
        mock_sys.executable = (
            "/opt/homebrew/Cellar/python@3.12/3.12.7/Frameworks/"
            "Python.framework/Versions/3.12/bin/python3.12"
        )
        assert not _is_homebrew_install()

    @patch("ramp_cli.commands.update.sys")
    def test_ignores_venv_python(self, mock_sys):
        mock_sys.executable = "/Users/zfield/code/ramp-cli/.venv/bin/python3"
        assert not _is_homebrew_install()


class TestUpdateNetworkError:
    @patch(
        "ramp_cli.commands.update.latest_version",
        side_effect=UpdateCheckError("Could not reach GitHub to check for updates."),
    )
    def test_version_check_fails_with_its_reason(self, mock_latest, isolated_config):
        result = _invoke(["update"])
        assert result.exit_code != 0
        assert "Could not reach GitHub to check for updates." in result.output
        mock_latest.assert_called_once_with(raise_errors=True)


class TestUpdateNoCurl:
    @patch("ramp_cli.commands.update.shutil.which", return_value=None)
    @patch("ramp_cli.commands.update.latest_version", return_value="0.2.0")
    @patch("ramp_cli.commands.update.__version__", "0.1.3")
    def test_no_curl_available(self, mock_latest, mock_which, isolated_config):
        result = _invoke(["update"])
        assert result.exit_code != 0
        assert "curl is required" in result.output


class TestUpdateSuppressesPassiveNotice:
    @pytest.mark.parametrize("mode_flag", ["--human", "--agent"])
    def test_version_check_failure_does_not_emit_update_notice(
        self, mode_flag, isolated_config, monkeypatch, capsys
    ):
        _write_cache("999.0.0")
        monkeypatch.setattr("ramp_cli.main.check_for_update", lambda: None)

        def unavailable(**_kwargs):
            raise UpdateCheckError("Could not reach GitHub to check for updates.")

        monkeypatch.setattr("ramp_cli.commands.update.latest_version", unavailable)
        monkeypatch.setattr(sys, "argv", ["ramp", mode_flag, "update"])

        with pytest.raises(SystemExit) as exc_info:
            main()

        captured = capsys.readouterr()
        assert exc_info.value.code != 0
        assert "Update available" not in captured.err
        assert "update_available" not in captured.err

    def test_install_failure_does_not_emit_update_notice(
        self, isolated_config, monkeypatch, capsys
    ):
        _write_cache("999.0.0")
        monkeypatch.setattr("ramp_cli.main.check_for_update", lambda: None)
        monkeypatch.setattr("ramp_cli.commands.update.__version__", "0.1.3")
        monkeypatch.setattr(
            "ramp_cli.commands.update.latest_version", lambda **_kwargs: "0.2.0"
        )
        monkeypatch.setattr(
            "ramp_cli.commands.update._is_homebrew_install", lambda: False
        )
        monkeypatch.setattr(
            "ramp_cli.commands.update.shutil.which", lambda _cmd: "/usr/bin/curl"
        )
        monkeypatch.setattr(
            "ramp_cli.commands.update.subprocess.run",
            lambda _cmd, **_kwargs: MagicMock(returncode=1),
        )
        monkeypatch.setattr(sys, "argv", ["ramp", "--human", "update"])

        with pytest.raises(SystemExit) as exc_info:
            main()

        captured = capsys.readouterr()
        assert exc_info.value.code != 0
        assert "Update failed" in captured.err
        assert "Update available" not in captured.err

    def test_homebrew_route_does_not_emit_passive_update_notice(
        self, isolated_config, monkeypatch, capsys
    ):
        _write_cache("999.0.0")
        monkeypatch.setattr("ramp_cli.main.check_for_update", lambda: None)
        monkeypatch.setattr("ramp_cli.commands.update.__version__", "0.1.3")
        monkeypatch.setattr(
            "ramp_cli.commands.update.latest_version", lambda **_kwargs: "0.2.0"
        )
        monkeypatch.setattr(
            "ramp_cli.commands.update._is_homebrew_install", lambda: True
        )
        monkeypatch.setattr(sys, "argv", ["ramp", "--human", "update"])

        main()

        captured = capsys.readouterr()
        assert "brew upgrade ramp-cli" in captured.out
        assert captured.err == ""


def _github(monkeypatch, page=None, api=None):
    """Fake GitHub: ``page`` and ``api`` map a request to a response or raise.

    Returns the paths asked for, in order."""
    asked = []
    real_client = httpx.Client

    def handle(request):
        asked.append(request.url.host + request.url.path)
        answer = page if request.url.host == "github.com" else api
        if answer is None:
            raise AssertionError(f"unexpected request to {request.url}")
        return answer(request)

    monkeypatch.setattr(
        version_check.httpx,
        "Client",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    return asked


def _unreachable(request):
    raise httpx.ConnectError("no route to host", request=request)


def _latest_tag(tag):
    return lambda request: httpx.Response(
        302,
        headers={
            "location": f"https://github.com/ramp-public/ramp-cli/releases/tag/{tag}"
        },
    )


class TestLatestVersionLookup:
    def test_reads_the_release_page_redirect_without_the_api(self, monkeypatch):
        asked = _github(monkeypatch, page=_latest_tag("v0.3.0"))
        assert latest_version() == "0.3.0"
        assert asked == ["github.com/ramp-public/ramp-cli/releases/latest"]

    def test_falls_back_to_the_api(self, monkeypatch):
        asked = _github(
            monkeypatch,
            page=_unreachable,
            api=lambda r: httpx.Response(200, json={"tag_name": "v0.3.0"}),
        )
        assert latest_version() == "0.3.0"
        assert asked[-1] == "api.github.com/repos/ramp-public/ramp-cli/releases/latest"

    def test_a_redirect_that_names_no_version_falls_back_to_the_api(self, monkeypatch):
        _github(
            monkeypatch,
            page=lambda r: httpx.Response(
                302, headers={"location": "https://github.com/login"}
            ),
            api=lambda r: httpx.Response(200, json={"tag_name": "v0.3.1"}),
        )
        assert latest_version() == "0.3.1"

    @pytest.mark.parametrize(
        "location",
        [
            "https://portal.example/ramp-public/ramp-cli/releases/tag/v9.9.9",
            "https://github.com/someone/else/releases/tag/v9.9.9",
            "http://github.com/ramp-public/ramp-cli/releases/tag/v9.9.9",
            "https://github.com/ramp-public/ramp-cli/releases/tag/v9.9.9-rc1",
        ],
    )
    def test_only_github_tag_pages_count(self, monkeypatch, location):
        # A proxy or captive portal redirecting elsewhere names no version.
        _github(
            monkeypatch,
            page=lambda r: httpx.Response(302, headers={"location": location}),
            api=lambda r: httpx.Response(200, json={"tag_name": "v0.3.1"}),
        )
        assert latest_version() == "0.3.1"

    def test_a_relative_redirect_counts(self, monkeypatch):
        _github(
            monkeypatch,
            page=lambda r: httpx.Response(
                302, headers={"location": "/ramp-public/ramp-cli/releases/tag/v0.4.0"}
            ),
        )
        assert latest_version() == "0.4.0"

    def test_one_budget_for_the_page_and_the_api(self, monkeypatch):
        monkeypatch.setattr(version_check, "_LOOKUP_SECONDS", 0.2)

        def slow(request):
            time.sleep(0.3)  # the page used the whole budget, then timed out
            raise httpx.ReadTimeout("timed out", request=request)

        asked = _github(monkeypatch, page=slow, api=lambda r: httpx.Response(503))
        with pytest.raises(UpdateCheckError, match="Could not reach GitHub"):
            latest_version(raise_errors=True)
        assert asked == ["github.com/ramp-public/ramp-cli/releases/latest"]

    def test_network_failure(self, monkeypatch):
        _github(monkeypatch, page=_unreachable, api=_unreachable)
        assert latest_version() is None
        with pytest.raises(UpdateCheckError, match="Could not reach GitHub"):
            latest_version(raise_errors=True)

    def test_rate_limit_says_so_and_when_to_retry(self, monkeypatch):
        reset = time.time() + 9.5 * 60
        _github(
            monkeypatch,
            page=lambda r: httpx.Response(200, text="<html>"),
            api=lambda r: httpx.Response(
                403,
                headers={
                    "x-ratelimit-remaining": "0",
                    "x-ratelimit-reset": str(int(reset)),
                },
                json={"message": "API rate limit exceeded"},
            ),
        )
        assert latest_version() is None
        with pytest.raises(UpdateCheckError) as error:
            latest_version(raise_errors=True)
        message = str(error.value)
        assert "limit on update checks from your network" in message
        assert "about 10 minutes" in message

    def test_too_many_requests_uses_retry_after(self, monkeypatch):
        _github(
            monkeypatch,
            page=_unreachable,
            api=lambda r: httpx.Response(429, headers={"retry-after": "60"}),
        )
        with pytest.raises(UpdateCheckError, match="about 1 minute\\."):
            latest_version(raise_errors=True)

    def test_a_secondary_limit_waits_for_retry_after(self, monkeypatch):
        # Secondary limit: a 403 with Retry-After, while the primary window
        # (x-ratelimit-reset) still has 50 minutes to run.
        _github(
            monkeypatch,
            page=_unreachable,
            api=lambda r: httpx.Response(
                403,
                headers={
                    "retry-after": "60",
                    "x-ratelimit-remaining": "41",
                    "x-ratelimit-reset": str(int(time.time() + 50 * 60)),
                },
            ),
        )
        with pytest.raises(UpdateCheckError) as error:
            latest_version(raise_errors=True)
        assert "limit on update checks" in str(error.value)
        assert "about 1 minute." in str(error.value)

    @pytest.mark.parametrize(
        "answer",
        [
            lambda r: httpx.Response(200, text="<html>Sign in to the Wi-Fi</html>"),
            lambda r: httpx.Response(200, json=["not", "an", "object"]),
        ],
    )
    def test_an_answer_that_is_not_githubs_says_so(self, monkeypatch, answer):
        _github(monkeypatch, page=_unreachable, api=answer)
        with pytest.raises(UpdateCheckError, match="isn't GitHub's"):
            latest_version(raise_errors=True)

    def test_other_http_errors_name_the_status(self, monkeypatch):
        _github(monkeypatch, page=_unreachable, api=lambda r: httpx.Response(503))
        with pytest.raises(UpdateCheckError, match="HTTP 503"):
            latest_version(raise_errors=True)

    def test_a_forbidden_answer_that_is_not_the_rate_limit_names_the_status(
        self, monkeypatch
    ):
        _github(
            monkeypatch,
            page=_unreachable,
            api=lambda r: httpx.Response(403, headers={"x-ratelimit-remaining": "12"}),
        )
        with pytest.raises(UpdateCheckError, match="HTTP 403"):
            latest_version(raise_errors=True)

    def test_an_answer_without_a_version_is_explained(self, monkeypatch):
        _github(
            monkeypatch,
            page=_unreachable,
            api=lambda r: httpx.Response(200, json={"tag_name": "nightly"}),
        )
        with pytest.raises(UpdateCheckError, match="named no release version"):
            latest_version(raise_errors=True)

    def test_update_prints_the_reason(self, monkeypatch, isolated_config):
        _github(
            monkeypatch,
            page=_unreachable,
            api=lambda r: httpx.Response(
                403,
                headers={"x-ratelimit-remaining": "0", "x-ratelimit-reset": "0"},
            ),
        )
        result = _invoke(["update"])
        assert result.exit_code != 0
        assert "limit on update checks from your network" in result.output
        assert "internet connection" not in result.output


class TestParseVersion:
    def test_simple(self):
        assert parse_version("0.1.3") == (0, 1, 3)
        assert parse_version("1.0.0") == (1, 0, 0)
        assert parse_version("0.2.0") > parse_version("0.1.3")
        assert parse_version("0.1.3") == parse_version("0.1.3")
        assert parse_version("0.1.2") < parse_version("0.1.3")


@patch("ramp_cli.commands.update.sys.platform", "win32")
def test_windows_shadow_hint_uses_powershell_syntax(capsys):
    with (
        patch(
            "ramp_cli.commands.update.shutil.which",
            return_value="C:/Old/ramp.cmd",
        ),
        patch("ramp_cli.commands.update._same_executable", return_value=False),
        patch("ramp_cli.commands.update._running_version", return_value="0.1.0"),
        patch("ramp_cli.commands.update._installed_version", return_value="0.2.0"),
    ):
        update_module._warn_if_shadowed(Path("C:/Users/it's me/.local/bin/ramp.cmd"))

    output = capsys.readouterr().out
    installed = str(Path("C:/Users/it's me/.local/bin/ramp.cmd")).replace("'", "''")
    folder = str(Path("C:/Users/it's me/.local/bin")).replace("'", "''")
    assert f"  & '{installed}' '--version'" in output
    assert f"  $env:Path = '{folder};' + $env:Path" in output
    assert "Run the updated CLI directly in PowerShell:" in output
    assert "Use the updated CLI in this PowerShell window with:" in output


def test_background_update_skips_path_modification_on_windows_and_posix(monkeypatch):
    for platform in ("win32", "darwin"):
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append((cmd, kwargs))
            return MagicMock(returncode=0, stdout="", stderr="")

        monkeypatch.setattr(update_module.sys, "platform", platform)
        monkeypatch.setattr(update_module, "npm_install_record", lambda: None)
        monkeypatch.setattr(update_module, "latest_version", lambda **_: "99.0.0")
        monkeypatch.setattr(update_module, "_is_homebrew_install", lambda: False)
        monkeypatch.setattr(update_module, "configured_router_clients", lambda: [])
        monkeypatch.setattr(update_module, "_cursor_list_kept", lambda: False)
        monkeypatch.setattr(update_module, "_cursor_agent_installed", lambda: False)
        monkeypatch.setattr(update_module, "_cowork_configured", lambda: False)
        monkeypatch.setattr(update_module, "_warn_if_shadowed", lambda _: None)
        monkeypatch.setattr(
            update_module, "_offer_optional_skills_update", lambda _: None
        )
        monkeypatch.setattr(update_module.shutil, "which", lambda name: "/usr/bin/curl")
        monkeypatch.setattr(update_module.subprocess, "run", fake_run)

        result = CliRunner().invoke(update_module.update_cmd, ["--background"])
        assert result.exit_code == 0, result.output
        assert len(calls) == 1
        cmd, kwargs = calls[0]
        if platform == "win32":
            assert kwargs["env"].get("RAMP_NO_MODIFY_PATH") == "1"
            assert kwargs["env"].get("RAMP_NO_SKILLS") == "1"
        else:
            assert "--no-modify-path" in cmd[-1]
            assert "--no-skills" in cmd[-1]
