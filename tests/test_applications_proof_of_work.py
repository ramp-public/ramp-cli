"""Tests for the proof-of-work challenge in `ramp applications create`."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import httpx
import pytest
from click.testing import CliRunner

from ramp_cli.errors import ApiError, AuthRequiredError
from ramp_cli.main import cli

CREATE = "/developer/v1/applications"
CHALLENGE = f"{CREATE}/challenge"
BODY = {"applicant": {"email": "jane@example.com"}}
CHALLENGE_RESPONSE = {
    "algorithm": "sha256",
    "salt": "abc",
    "challenge": hashlib.sha256(b"abc42").hexdigest(),
}


def scrypt_challenge(**params):
    params = {"n": 4096, "r": 8, "p": 1, "dklen": 32, **params}
    digest = hashlib.scrypt(b"42", salt=b"a1b2c3d4", maxmem=2**28, **params)
    return {
        "algorithm": "scrypt",
        "params": params,
        "salt": "a1b2c3d4",
        "challenge": digest.hex(),
    }


@pytest.fixture
def api(monkeypatch):
    """Record POSTs; set api.challenge to bytes to return or an error to raise."""

    api = SimpleNamespace(challenge=json.dumps(CHALLENGE_RESPONSE).encode(), posts=[])

    def fake_post(self, path, json_body, headers=None):
        api.posts.append((path, json.loads(json_body)))
        if path != CHALLENGE:
            return b"{}"
        if isinstance(api.challenge, Exception):
            raise api.challenge
        return api.challenge

    monkeypatch.setattr("ramp_cli.client.api.RampClient.post", fake_post)
    return api


def create(body, *args):
    return CliRunner().invoke(
        cli,
        [
            "--env",
            "sandbox",
            "applications",
            "create",
            "--json",
            json.dumps(body),
            *args,
        ],
    )


def test_solves_challenge(api):
    assert create(BODY).exit_code == 0
    assert api.posts == [
        (CHALLENGE, {"email": "jane@example.com"}),
        (CREATE, {**BODY, "proof_of_work": 42}),
    ]


def test_uses_algorithm_from_challenge(api):
    api.challenge = json.dumps(
        {
            **CHALLENGE_RESPONSE,
            "algorithm": "sha512",
            "challenge": hashlib.sha512(b"abc42").hexdigest(),
        }
    ).encode()
    assert create(BODY).exit_code == 0
    assert api.posts[1] == (CREATE, {**BODY, "proof_of_work": 42})


@pytest.mark.parametrize(
    "params", [{}, {"n": 1024, "r": 4, "p": 2, "dklen": 64}, {"n": 32768}], ids=repr
)
def test_solves_scrypt_challenge_with_its_params(api, params):
    api.challenge = json.dumps(scrypt_challenge(**params)).encode()
    assert create(BODY).exit_code == 0
    assert api.posts[1] == (CREATE, {**BODY, "proof_of_work": 42})


def test_creates_without_solution_when_scrypt_is_missing(api, monkeypatch):
    api.challenge = json.dumps(scrypt_challenge()).encode()
    monkeypatch.delattr(hashlib, "scrypt")
    assert create(BODY).exit_code == 0
    assert api.posts[1] == (CREATE, BODY)


@pytest.mark.parametrize(
    "body,args",
    [
        ({**BODY, "intent": "Cards"}, []),
        (BODY, ["--intent", "Cards"]),
        ({**BODY, "intent": "Old"}, ["--intent", "Cards"]),
    ],
)
def test_sends_intent_only_with_challenge(api, body, args):
    assert create(body, *args).exit_code == 0
    assert api.posts == [
        (CHALLENGE, {"email": "jane@example.com", "intent": "Cards"}),
        (CREATE, {**BODY, "proof_of_work": 42}),
    ]


@pytest.mark.parametrize(
    "challenge",
    [
        ApiError(404, ""),
        ApiError(500, ""),
        AuthRequiredError("sandbox"),
        httpx.ConnectError("offline"),
        b"<html>",
        b"{}",
        *[
            json.dumps({**CHALLENGE_RESPONSE, **fields}).encode()
            for fields in (
                {"algorithm": "unknown"},
                {"algorithm": "shake_128"},
                {"algorithm": "scrypt"},
                {"algorithm": "scrypt", "params": {"n": 4096}},
                {
                    "algorithm": "scrypt",
                    "params": {"n": 3, "r": 8, "p": 1, "dklen": 32},
                },
            )
        ],
    ],
    ids=repr,
)
def test_creates_without_solution_when_challenge_fails(api, challenge):
    api.challenge = challenge
    assert create(BODY).exit_code == 0
    assert api.posts == [
        (CHALLENGE, {"email": "jane@example.com"}),
        (CREATE, BODY),
    ]


def test_creates_without_solution_at_time_limit(api, monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.applications._PROOF_OF_WORK_TIMEOUT_SECONDS", 0
    )
    assert create(BODY).exit_code == 0
    assert api.posts[1:] == [(CREATE, BODY)]


@pytest.mark.parametrize("body", [{**BODY, "proof_of_work": 1}, {}])
def test_skips_challenge_with_caller_solution_or_no_email(api, body):
    assert create(body).exit_code == 0
    assert api.posts == [(CREATE, body)]


def test_dry_run_sends_nothing(api):
    result = create(BODY, "--dry_run", "--intent", "Cards")
    assert result.exit_code == 0
    assert "Cards" not in result.output
    assert api.posts == []
