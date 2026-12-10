"""Opt-in Claude Code test. Only the Router catalog is simulated."""

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from ramp_cli.router_integrations import integration_package_path


@pytest.mark.skipif(not os.getenv("TEST_CLAUDE_BIN"), reason="needs Claude Code")
def test_sdk_switch_applies_ultracode_before_next_prompt(tmp_path):
    model = "claude-router-model-1234567890abcdef[1m]"
    option = {"model": model, "label": "test", "behavesAs": "claude-opus-5-5"}

    class Catalog(BaseHTTPRequestHandler):
        def do_GET(self):
            enabled = self.headers.get("X-Gateway-Client") == "claude-cowork"
            entry = {"id": model, "router": {"ultracode_enabled": enabled}}
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": [entry]}).encode())

    requests = [
        {"subtype": "initialize"},
        {"subtype": "set_model", "model": model},
        {"subtype": "get_settings"},
        {"subtype": "set_model", "model": "claude-opus-5-5"},
        {"subtype": "get_settings"},
    ]
    lines = [
        json.dumps({"type": "control_request", "request_id": str(i), "request": req})
        for i, req in enumerate(requests)
    ]
    with HTTPServer(("127.0.0.1", 0), Catalog) as server:
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            with subprocess.Popen(
                [
                    os.environ["TEST_CLAUDE_BIN"],
                    "-p",
                    "--verbose",
                    "--input-format=stream-json",
                    "--output-format=stream-json",
                    "--strict-mcp-config",
                    "--model=claude-opus-5-5",
                    "--settings",
                    json.dumps({"modelPicker": {"options": [option]}}),
                    "--plugin-dir",
                    str(integration_package_path("claude-code-ultracode").resolve()),
                ],
                cwd=tmp_path,
                env={
                    "PATH": os.environ["PATH"],
                    "HOME": str(tmp_path),
                    "CLAUDE_CONFIG_DIR": str(tmp_path / "config"),
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{server.server_port}",
                    "ANTHROPIC_AUTH_TOKEN": "test-only",
                },
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                text=True,
            ) as process:
                timer = threading.Timer(20, process.kill)
                timer.start()
                responses = []
                try:
                    for line in lines:
                        print(line, file=process.stdin, flush=True)
                        for raw in process.stdout:
                            msg = json.loads(raw)
                            if msg["type"] == "control_response":
                                reply = msg["response"]
                                assert reply["subtype"] == "success", reply
                                responses.append(reply.get("response"))
                                break
                        else:
                            pytest.fail("Claude stopped before responding")
                finally:
                    process.stdin.close()
                    process.wait(timeout=5)
                    timer.cancel()
        finally:
            server.shutdown()
            thread.join()
    assert responses[2]["applied"]["ultracode"] is True
    assert responses[4]["applied"]["ultracode"] is False
