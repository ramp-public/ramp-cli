"""Unit tests for ramp_cli.specs.sync — fetch_spec and maybe_sync."""

import json
import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest

from ramp_cli.specs.sync import _COOLDOWN_SECONDS, fetch_spec, maybe_sync
from ramp_cli.tools import registry
from ramp_cli.tools.registry import list_tools

FAKE_SPEC = {
    "paths": {
        "/v1/agent-tools/a": {
            "post": {"x-platforms": ["cli"], "responses": {"200": {}}}
        },
        "/developer/v1/applications": {
            "get": {"x-platforms": ["cli"], "responses": {"200": {}}}
        },
        "/mcp-only": {"get": {"x-platforms": ["mcp"], "responses": {"200": {}}}},
    }
}


def _mock_response(*, json_body=None, status_code=200, headers=None):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_body or {}
    resp.raise_for_status = MagicMock()
    if status_code >= 400:
        resp.raise_for_status.side_effect = httpx.HTTPStatusError(
            "err", request=MagicMock(), response=resp
        )
    return resp


@pytest.fixture()
def _mock_httpx(request):
    """Patch httpx.Client to return pre-configured responses.

    Set ``request.param`` to a list of responses that will be returned
    by successive ``client.get()`` calls.
    """
    responses = request.param
    client_instance = MagicMock()
    client_instance.get.side_effect = responses
    client_instance.__enter__ = MagicMock(return_value=client_instance)
    client_instance.__exit__ = MagicMock(return_value=False)
    with patch("ramp_cli.specs.sync.httpx.Client", return_value=client_instance):
        yield client_instance


@pytest.fixture()
def sync_paths(tmp_path, monkeypatch):
    """Point local_agent_tool_spec and local_agent_tool_hash at tmp_path."""
    monkeypatch.setattr("ramp_cli.specs.config_dir", lambda: tmp_path)
    return tmp_path


class TestFetchSpec:
    @pytest.mark.parametrize(
        "_mock_httpx",
        [
            [
                _mock_response(json_body=FAKE_SPEC),
                _mock_response(json_body={"content_hash": "abc123"}),
            ]
        ],
        indirect=True,
    )
    def test_writes_spec_and_hash(self, _mock_httpx, sync_paths):
        count = fetch_spec("production")

        assert count == 2
        spec_file = sync_paths / "agent-tool-production.json"
        hash_file = sync_paths / "agent-tool-production-hash.txt"
        assert json.loads(spec_file.read_text()) == FAKE_SPEC
        assert hash_file.read_text() == "abc123"

    @pytest.mark.parametrize(
        "_mock_httpx",
        [
            [
                _mock_response(json_body=FAKE_SPEC),
                _mock_response(json_body={}),
            ]
        ],
        indirect=True,
    )
    def test_no_content_hash_writes_empty(self, _mock_httpx, sync_paths):
        fetch_spec("sandbox")
        assert (sync_paths / "agent-tool-sandbox-hash.txt").read_text() == ""

    @pytest.mark.parametrize(
        "_mock_httpx",
        [
            [
                _mock_response(json_body=FAKE_SPEC),
                _mock_response(json_body={"content_hash": "prod_hash"}),
                _mock_response(
                    json_body={
                        "paths": {
                            "/v1/agent-tools/x": {
                                "post": {
                                    "x-platforms": ["cli"],
                                    "responses": {"200": {}},
                                }
                            }
                        }
                    }
                ),
                _mock_response(json_body={"content_hash": "sandbox_hash"}),
            ]
        ],
        indirect=True,
    )
    def test_per_env_isolation(self, _mock_httpx, sync_paths):
        """Production and sandbox get separate cache files."""
        fetch_spec("production")
        fetch_spec("sandbox")

        prod_spec = json.loads((sync_paths / "agent-tool-production.json").read_text())
        sandbox_spec = json.loads((sync_paths / "agent-tool-sandbox.json").read_text())
        assert prod_spec != sandbox_spec

        assert (
            sync_paths / "agent-tool-production-hash.txt"
        ).read_text() == "prod_hash"
        assert (
            sync_paths / "agent-tool-sandbox-hash.txt"
        ).read_text() == "sandbox_hash"

    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body=FAKE_SPEC)]],
        indirect=True,
    )
    def test_known_hash_skips_hash_request(self, _mock_httpx, sync_paths):
        """When known_hash is provided, only one request (spec) is made."""
        fetch_spec("production", known_hash="pre-fetched")

        assert (
            sync_paths / "agent-tool-production-hash.txt"
        ).read_text() == "pre-fetched"
        # Only one get() call (spec), not two
        assert _mock_httpx.get.call_count == 1

    @pytest.mark.parametrize(
        "_mock_httpx",
        [
            [
                _mock_response(json_body=FAKE_SPEC),
                _mock_response(json_body={"content_hash": "abc123"}),
            ]
        ],
        indirect=True,
    )
    def test_sends_extra_auth_headers(self, _mock_httpx, sync_paths, monkeypatch):
        monkeypatch.setattr(
            "ramp_cli.specs.sync.extra_auth_headers",
            lambda env: {"X-Rampy-Auth": f"{env}-token"},
        )

        fetch_spec("production")

        assert [call.kwargs["headers"] for call in _mock_httpx.get.call_args_list] == [
            {"X-Rampy-Auth": "production-token"},
            {"X-Rampy-Auth": "production-token"},
        ]


class TestMaybeSync:
    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body={"content_hash": "newhash"})]],
        indirect=True,
    )
    @patch("ramp_cli.specs.sync.fetch_spec")
    def test_hash_file_missing_triggers_fetch(
        self, mock_fetch, _mock_httpx, sync_paths
    ):
        maybe_sync("production")
        mock_fetch.assert_called_once_with("production", known_hash="newhash")

    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body={"content_hash": "newhash"})]],
        indirect=True,
    )
    @patch("ramp_cli.specs.sync.fetch_spec")
    def test_hash_check_sends_extra_auth_headers(
        self, mock_fetch, _mock_httpx, sync_paths, monkeypatch
    ):
        monkeypatch.setattr(
            "ramp_cli.specs.sync.extra_auth_headers",
            lambda env: {"X-Rampy-Auth": f"{env}-token"},
        )

        maybe_sync("production")

        mock_fetch.assert_called_once_with("production", known_hash="newhash")
        assert _mock_httpx.get.call_args.kwargs["headers"] == {
            "X-Rampy-Auth": "production-token"
        }

    def test_fresh_hash_file_skips_network(self, sync_paths):
        (sync_paths / "agent-tool-production.json").write_text(json.dumps(FAKE_SPEC))
        hash_file = sync_paths / "agent-tool-production-hash.txt"
        hash_file.write_text("somehash")

        with patch("ramp_cli.specs.sync.httpx.Client") as mock_cls:
            maybe_sync("production")
            mock_cls.assert_not_called()

    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body={"content_hash": "newhash"})]],
        indirect=True,
    )
    @patch("ramp_cli.specs.sync.fetch_spec")
    def test_force_bypasses_fresh_hash_file(self, mock_fetch, _mock_httpx, sync_paths):
        hash_file = sync_paths / "agent-tool-production-hash.txt"
        hash_file.write_text("oldhash")

        maybe_sync("production", force=True)

        mock_fetch.assert_called_once_with("production", known_hash="newhash")

    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body={"content_hash": "samehash"})]],
        indirect=True,
    )
    @patch("ramp_cli.specs.sync.fetch_spec")
    def test_stale_hash_same_value_touches_file(
        self, mock_fetch, _mock_httpx, sync_paths
    ):
        hash_file = sync_paths / "agent-tool-production-hash.txt"
        hash_file.write_text("samehash")
        (sync_paths / "agent-tool-production.json").write_text(json.dumps(FAKE_SPEC))
        old_time = time.time() - _COOLDOWN_SECONDS - 100
        os.utime(hash_file, (old_time, old_time))

        maybe_sync("production")

        mock_fetch.assert_not_called()
        assert time.time() - hash_file.stat().st_mtime < 10

    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body={"content_hash": "newhash"})]],
        indirect=True,
    )
    @patch("ramp_cli.specs.sync.fetch_spec")
    def test_stale_hash_different_value_fetches(
        self, mock_fetch, _mock_httpx, sync_paths
    ):
        hash_file = sync_paths / "agent-tool-production-hash.txt"
        hash_file.write_text("oldhash")
        old_time = time.time() - _COOLDOWN_SECONDS - 100
        os.utime(hash_file, (old_time, old_time))

        maybe_sync("production")

        mock_fetch.assert_called_once_with("production", known_hash="newhash")

    @pytest.mark.parametrize(
        "_mock_httpx",
        [[_mock_response(json_body={})]],
        indirect=True,
    )
    @patch("ramp_cli.specs.sync.fetch_spec")
    def test_empty_remote_hash_triggers_fetch(
        self, mock_fetch, _mock_httpx, sync_paths
    ):
        """When the server returns no content_hash, fetch the full spec
        instead of treating empty == empty as a match."""
        hash_file = sync_paths / "agent-tool-production-hash.txt"
        hash_file.write_text("")
        old_time = time.time() - _COOLDOWN_SECONDS - 100
        os.utime(hash_file, (old_time, old_time))

        maybe_sync("production")

        mock_fetch.assert_called_once_with("production", known_hash=None)

    def test_network_error_silently_returns(self, sync_paths):
        client_instance = MagicMock()
        client_instance.get.side_effect = httpx.ConnectError("offline")
        client_instance.__enter__ = MagicMock(return_value=client_instance)
        client_instance.__exit__ = MagicMock(return_value=False)

        with patch("ramp_cli.specs.sync.httpx.Client", return_value=client_instance):
            maybe_sync("production")  # should not raise

    def test_stale_production_does_not_suppress_sandbox(self, sync_paths):
        """Per-env cooldown: a fresh production hash must not block sandbox checks."""
        prod_hash = sync_paths / "agent-tool-production-hash.txt"
        prod_hash.write_text("prod_hash")  # fresh — written just now

        with patch("ramp_cli.specs.sync.httpx.Client") as mock_cls:
            client_instance = MagicMock()
            mock_cls.return_value = client_instance
            client_instance.__enter__ = MagicMock(return_value=client_instance)
            client_instance.__exit__ = MagicMock(return_value=False)
            client_instance.get.return_value = _mock_response(
                json_body={"content_hash": "sandbox_hash"}
            )

            with patch("ramp_cli.specs.sync.fetch_spec") as mock_fetch:
                maybe_sync("sandbox")
                mock_fetch.assert_called_once_with("sandbox", known_hash="sandbox_hash")


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("damaged", [None, "", '{"paths":', "{}", '{"paths": []}'])
@pytest.mark.parametrize(
    "_mock_httpx",
    [
        [
            _mock_response(json_body={"content_hash": "same"}),
            _mock_response(json_body=FAKE_SPEC),
        ]
    ],
    indirect=True,
)
def test_matching_hash_repairs_unusable_spec(sync_paths, _mock_httpx, damaged, force):
    spec = sync_paths / "agent-tool-production.json"
    if damaged is not None:
        spec.write_text(damaged)
    (sync_paths / "agent-tool-production-hash.txt").write_text("same")

    maybe_sync("production", force=force)

    assert _mock_httpx.get.call_count == 2
    assert json.loads(spec.read_text()) == FAKE_SPEC
    assert list_tools("production") == ["a", "applications"]


@pytest.mark.parametrize(
    "_mock_httpx",
    [
        [_mock_response(json_body=body)]
        for body in (
            {"error": "unavailable"},
            {"paths": {}},
            {"paths": {"/bad": None}},
            {"paths": {"/bad": {"get": {"x-platforms": ["mcp"]}}}},
        )
    ],
    indirect=True,
)
def test_bad_response_preserves_previous_cache(sync_paths, _mock_httpx):
    spec = sync_paths / "agent-tool-production.json"
    marker = sync_paths / "agent-tool-production-hash.txt"
    spec.write_text(json.dumps(FAKE_SPEC))
    marker.write_text("old")

    with pytest.raises(ValueError):
        fetch_spec("production", known_hash="new")

    assert json.loads(spec.read_text()) == FAKE_SPEC
    assert marker.read_text() == "old"


@pytest.mark.parametrize(
    "_mock_httpx", [[_mock_response(json_body=FAKE_SPEC)]], indirect=True
)
def test_interrupted_publication_is_retried(sync_paths, _mock_httpx, monkeypatch):
    marker = sync_paths / "agent-tool-production-hash.txt"
    marker.write_text("old")
    replace = Path.replace

    def interrupt(path, target):
        if target == marker:
            raise OSError("interrupted")
        return replace(path, target)

    with monkeypatch.context() as m:
        m.setattr(Path, "replace", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            fetch_spec("production", known_hash="new")

    assert not marker.exists()
    assert (
        json.loads((sync_paths / "agent-tool-production.json").read_text()) == FAKE_SPEC
    )
    assert not any(path.is_dir() for path in sync_paths.iterdir())
    _mock_httpx.get.side_effect = [
        _mock_response(json_body={"content_hash": "old"}),
        _mock_response(json_body=FAKE_SPEC),
    ]
    maybe_sync("production")
    assert marker.read_text() == "old"


def test_warm_cache_reuses_parse_and_detects_replacement(sync_paths, monkeypatch):
    monkeypatch.setattr(registry, "_registry", registry._Registry())
    spec = sync_paths / "agent-tool-production.json"
    spec.write_text(json.dumps(FAKE_SPEC))
    (sync_paths / "agent-tool-production-hash.txt").write_text("same")
    with (
        patch.object(registry, "parse_spec", wraps=registry.parse_spec) as parse,
        patch("ramp_cli.specs.sync.httpx.Client") as client,
    ):
        for _ in range(2):
            maybe_sync("production")
            assert list_tools("production") == ["a", "applications"]
        assert parse.call_count == 1
        client.assert_not_called()
        spec.write_text("bad")
        client.return_value.__enter__.return_value.get.side_effect = [
            _mock_response(json_body={"content_hash": "same"}),
            _mock_response(json_body=FAKE_SPEC),
        ]
        maybe_sync("production")
        assert json.loads(spec.read_text()) == FAKE_SPEC


@pytest.mark.parametrize(
    "_mock_httpx", [[_mock_response(json_body=FAKE_SPEC)]], indirect=True
)
def test_staging_failure_leaves_live_files_untouched(
    sync_paths, _mock_httpx, monkeypatch
):
    spec = sync_paths / "agent-tool-production.json"
    marker = sync_paths / "agent-tool-production-hash.txt"
    original = json.dumps(FAKE_SPEC)
    spec.write_text(original)
    marker.write_text("old")
    write = Path.write_text

    def partial_write(path, data):
        write(path, data[:5])
        assert spec.read_text() == original
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_text", partial_write)
    with pytest.raises(OSError, match="disk full"):
        fetch_spec("production", known_hash="new")
    assert spec.read_text() == original
    assert marker.read_text() == "old"
    assert not any(path.is_dir() for path in sync_paths.iterdir())
