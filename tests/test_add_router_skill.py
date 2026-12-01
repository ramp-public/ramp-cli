"""The bundled add-router skill's own script and client template."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import types

import pytest

from ramp_cli.specs import SKILLS_DIR

SKILL = SKILLS_DIR / "bundled" / "add-router"
SECRET = "rk-test-0123456789abcdef0123456789abcdef"

pytestmark = pytest.mark.posix_only(reason="stands in for ramp with a shell script")


@pytest.fixture
def app(tmp_path):
    """A git repository for an app, and a fake ``ramp`` that records being run."""
    repo = tmp_path / "app"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    ramp = bin_dir / "ramp"
    ramp.write_text(
        "#!/bin/sh\n"
        f'echo "$@" >> "{tmp_path}/ramp-calls"\n'
        f'echo \'{{"schema_version":"1.0","data":{{"id":"key_1","secret":"{SECRET}"}}}}\'\n'
    )
    ramp.chmod(0o755)
    return repo, bin_dir, tmp_path / "ramp-calls"


def _key_create(repo, bin_dir, *options):
    return subprocess.run(
        [sys.executable, str(SKILL / "scripts/add_router.py"), "key-create"]
        + ["--name", "support-bot-dev", *options],
        cwd=repo,
        env={**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}"},
        capture_output=True,
        text=True,
    )


def test_key_create_no_longer_accepts_a_routing_profile(app):
    repo, bin_dir, calls = app

    result = _key_create(repo, bin_dir, "--routing-profile", "Cheap")

    assert result.returncode == 2
    assert "--routing-profile" in result.stderr
    assert not calls.exists()


def test_key_create_refuses_a_tracked_env_file_before_creating_a_key(app):
    repo, bin_dir, calls = app
    (repo / ".env").write_text("EXISTING=1\n")
    subprocess.run(["git", "-C", str(repo), "add", ".env"], check=True)

    # Ignoring a tracked file does not untrack it, so --add-gitignore is no way out.
    result = _key_create(repo, bin_dir, "--add-gitignore")

    assert result.returncode == 2, result.stdout + result.stderr
    assert "tracked by git" in result.stderr
    assert (repo / ".env").read_text() == "EXISTING=1\n"
    assert not (repo / ".gitignore").exists()
    assert not calls.exists()


def test_key_create_ignores_an_untracked_env_file_then_writes_the_key(app):
    repo, bin_dir, calls = app

    result = _key_create(repo, bin_dir, "--add-gitignore")

    assert result.returncode == 0, result.stdout + result.stderr
    assert f"RAMP_ROUTER_API_KEY={SECRET}" in (repo / ".env").read_text()
    assert ".env" in (repo / ".gitignore").read_text().split()
    assert "keys create --name support-bot-dev --show-key" in calls.read_text()
    # The key goes to the file, never to the agent's transcript.
    assert SECRET not in result.stdout + result.stderr


def test_key_create_fills_in_an_empty_placeholder(app):
    repo, bin_dir, _calls = app
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".env").write_text("OTHER=1\nRAMP_ROUTER_API_KEY=\n")

    result = _key_create(repo, bin_dir)

    # Refusing after the key exists would throw away its one-time secret.
    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / ".env").read_text() == f"OTHER=1\nRAMP_ROUTER_API_KEY={SECRET}\n"


def test_key_create_keeps_a_key_that_is_already_set(app):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".env").write_text("RAMP_ROUTER_API_KEY=rk-already-here\n")

    result = _key_create(repo, bin_dir)

    assert result.returncode == 2
    assert (repo / ".env").read_text() == "RAMP_ROUTER_API_KEY=rk-already-here\n"
    assert not calls.exists()


def test_key_create_makes_an_existing_env_file_private(app):
    repo, bin_dir, _calls = app
    (repo / ".gitignore").write_text(".env\n")
    env_file = repo / ".env"
    env_file.write_text("OTHER=1\n")
    env_file.chmod(0o644)

    result = _key_create(repo, bin_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert env_file.stat().st_mode & 0o777 == 0o600
    assert "restricted .env to its owner" in result.stdout


def test_key_create_creates_no_key_for_a_file_it_cannot_make_private(app):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text("shared/\n")
    # A file that others can read, in a directory that no longer allows any
    # change to it.
    shared = repo / "shared"
    shared.mkdir()
    env_file = shared / ".env"
    env_file.write_text("OTHER=1\n")
    env_file.chmod(0o644)
    fake_chmod = bin_dir / "sitecustomize.py"
    fake_chmod.write_text(
        "import os\n"
        "def _denied(*a, **k):\n"
        "    raise PermissionError(1, 'Operation not permitted')\n"
        "os.chmod = _denied\n"
    )

    result = subprocess.run(
        [sys.executable, str(SKILL / "scripts/add_router.py"), "key-create"]
        + ["--name", "support-bot-dev", "--env-file", str(env_file)],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(bin_dir),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 2, result.stdout + result.stderr
    assert "could not be made private" in result.stderr
    assert env_file.read_text() == "OTHER=1\n"
    assert not calls.exists()


@pytest.mark.parametrize(
    ("env_file", "prepare", "reason"),
    [
        ("config/.env", lambda path: None, "does not exist"),
        ("invalid.env", lambda path: path.write_bytes(b"NOTE=caf\xe9\n"), "as text"),
        ("folder.env", lambda path: path.mkdir(), "not a regular file"),
    ],
)
def test_key_create_creates_no_key_for_a_file_it_cannot_write(
    app, env_file, prepare, reason
):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text("config/\n*.env\n")
    prepare(repo / env_file)

    result = _key_create(repo, bin_dir, "--env-file", env_file)

    # Found before the key exists: afterwards its one-time secret would be lost.
    assert result.returncode == 2, result.stdout + result.stderr
    assert reason in result.stderr
    assert not calls.exists()


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0, reason="root can write any file"
)
def test_key_create_creates_no_key_for_a_read_only_env_file(app):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text(".env\n")
    env_file = repo / ".env"
    env_file.write_text("OTHER=1\n")
    env_file.chmod(0o400)

    result = _key_create(repo, bin_dir)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "not writable" in result.stderr
    assert not calls.exists()


def test_key_create_names_the_key_when_its_secret_cannot_be_written(app):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text(".env\n")
    # The file is new, so the first chmod is the one that follows its creation,
    # after the key was made.
    (bin_dir / "sitecustomize.py").write_text(
        "import os\n"
        "def _denied(*a, **k):\n"
        "    raise PermissionError(1, 'Operation not permitted')\n"
        "os.chmod = _denied\n"
    )

    result = subprocess.run(
        [sys.executable, str(SKILL / "scripts/add_router.py"), "key-create"]
        + ["--name", "support-bot-dev"],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(bin_dir),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert calls.exists()
    assert "Router key 'support-bot-dev' (id key_1) was created" in result.stderr
    assert "Lock or delete that key" in result.stderr
    assert "Traceback" not in result.stderr
    assert SECRET not in result.stdout + result.stderr


def test_key_create_keeps_the_env_file_whole_when_its_rewrite_fails(app):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text(".env\n")
    env_file = repo / ".env"
    before = "DATABASE_URL=postgres://keep-me\nRAMP_ROUTER_API_KEY=\n"
    env_file.write_text(before)
    env_file.chmod(0o600)
    # The disk fills up while the new contents are being saved.
    (bin_dir / "sitecustomize.py").write_text(
        "import os\n"
        "def _full(*a, **k):\n"
        "    raise OSError(28, 'No space left on device')\n"
        "os.fsync = _full\n"
    )

    result = subprocess.run(
        [sys.executable, str(SKILL / "scripts/add_router.py"), "key-create"]
        + ["--name", "support-bot-dev"],
        cwd=repo,
        env={
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(bin_dir),
        },
        capture_output=True,
        text=True,
    )

    assert result.returncode == 1, result.stdout + result.stderr
    assert calls.exists()
    assert "was created, but its secret could not be written" in result.stderr
    # Writing in place would have emptied the file before failing.
    assert env_file.read_text() == before
    assert sorted(path.name for path in repo.iterdir() if path.name != ".git") == [
        ".env",
        ".gitignore",
    ]


def test_key_create_appends_a_new_variable_and_touches_nothing_else(app):
    repo, bin_dir, _calls = app
    (repo / ".gitignore").write_text(".env\n")
    env_file = repo / ".env"
    # Windows line endings, and no newline after the last line.
    before = b"DATABASE_URL=postgres://keep-me\r\nDEBUG=1"
    env_file.write_bytes(before)
    env_file.chmod(0o600)
    inode = env_file.stat().st_ino

    result = _key_create(repo, bin_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    after = env_file.read_bytes()
    assert after == before + f"\nRAMP_ROUTER_API_KEY={SECRET}\n".encode()
    # Appended to, never emptied and rewritten: there is no moment at which a
    # failed write could have lost what the file held.
    assert env_file.stat().st_ino == inode


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: 1)() == 0, reason="root can write any directory"
)
def test_key_create_creates_no_key_when_it_could_not_replace_a_placeholder(app):
    repo, bin_dir, calls = app
    (repo / ".gitignore").write_text("locked/\n")
    locked = repo / "locked"
    locked.mkdir()
    env_file = locked / ".env"
    env_file.write_text("RAMP_ROUTER_API_KEY=\n")
    env_file.chmod(0o600)
    # The file can be written, but replacing a line needs a new file beside it.
    locked.chmod(0o500)
    try:
        result = _key_create(repo, bin_dir, "--env-file", "locked/.env")
    finally:
        locked.chmod(0o700)

    assert result.returncode == 2, result.stdout + result.stderr
    assert "needs a new file" in result.stderr
    assert not calls.exists()


@pytest.mark.parametrize("before", ["OTHER=1\n", "OTHER=1\nRAMP_ROUTER_API_KEY=\n"])
def test_key_create_writes_through_a_symlinked_env_file(app, before):
    repo, bin_dir, _calls = app
    (repo / ".gitignore").write_text(".env\nshared.env\n")
    shared = repo / "shared.env"
    shared.write_text(before)
    shared.chmod(0o600)
    (repo / ".env").symlink_to("shared.env")

    result = _key_create(repo, bin_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (repo / ".env").is_symlink()
    assert shared.read_text() == f"OTHER=1\nRAMP_ROUTER_API_KEY={SECRET}\n"
    assert shared.stat().st_mode & 0o777 == 0o600


def test_key_create_ignores_a_path_git_would_read_as_a_pattern(app):
    repo, bin_dir, _calls = app
    (repo / "conf[1]").mkdir()

    result = _key_create(repo, bin_dir, "--env-file", "conf[1]/.env", "--add-gitignore")

    assert result.returncode == 0, result.stdout + result.stderr
    ignored = subprocess.run(
        ["git", "-C", str(repo), "check-ignore", "-q", "conf[1]/.env"]
    )
    assert ignored.returncode == 0
    assert SECRET in (repo / "conf[1]" / ".env").read_text()


def test_key_create_creates_no_key_when_its_ignore_rule_does_not_work(app):
    repo, bin_dir, calls = app
    # Git drops a rule's trailing space, so this one cannot match its file.
    env_file = ".env "

    result = _key_create(repo, bin_dir, "--env-file", env_file, "--add-gitignore")

    assert result.returncode == 2, result.stdout + result.stderr
    assert "still not ignored by git" in result.stderr
    assert not (repo / env_file).exists()
    assert not calls.exists()


def _script(repo, bin_dir, *args, **env):
    return subprocess.run(
        [sys.executable, str(SKILL / "scripts/add_router.py"), *args],
        cwd=repo,
        env={
            **{k: v for k, v in os.environ.items() if not k.startswith("RAMP_ROUTER_")},
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            # Nothing listens here: no request leaves the test.
            "RAMP_ROUTER_BASE_URL": "http://127.0.0.1:9/v1",
            **env,
        },
        capture_output=True,
        text=True,
    )


def test_check_looks_at_the_env_file_that_holds_the_key(app):
    repo, bin_dir, _calls = app
    (repo / ".gitignore").write_text(".env\n")
    (repo / ".env.local").write_text("RAMP_ROUTER_API_KEY=rk-in-a-tracked-file\n")
    subprocess.run(["git", "-C", str(repo), "add", ".env.local"], check=True)

    result = _script(repo, bin_dir, "check")

    assert "found in env file .env.local" in result.stdout
    assert ".env.local is TRACKED" in result.stdout
    assert ".env is gitignored" not in result.stdout
    assert result.returncode != 0


@pytest.mark.parametrize("command", ["models", "smoke"])
def test_models_and_smoke_say_when_they_use_the_harness_key(app, command):
    repo, bin_dir, _calls = app

    result = _script(
        repo, bin_dir, command, "--env-file", ".env", RAMP_ROUTER_API_KEY="harness"
    )

    # An agent's shell can hold the harness's own key; the app has none yet.
    assert "process environment (may be your agent harness's key" in result.stderr
    assert "process environment" not in result.stdout


def _scan(repo, bin_dir):
    result = _script(repo, bin_dir, "scan", ".", "--json")
    return result.returncode, json.loads(result.stdout)["call_sites"]


def test_scan_passes_an_app_wired_with_the_typescript_template(app):
    repo, bin_dir, _calls = app
    source = repo / "src"
    (source / "llm").mkdir(parents=True)
    shutil.copy(SKILL / "templates/router_client.ts", source / "llm" / "router.ts")
    (source / "handler.ts").write_text(
        'import { generateText } from "ai";\n'
        'import { router, withRouterTags, createResponse } from "./llm/router";\n'
        "export const answer = (q: string) =>\n"
        '  withRouterTags({ feature: "invoice-qa" }, async () => [\n'
        "    await createResponse({ input: q }),\n"
        "    await generateText({ model: router.responses(MODEL), prompt: q }),\n"
        "  ]);\n"
    )

    code, calls = _scan(repo, bin_dir)

    assert [call for call in calls if call["tagged"] is not True] == []
    # The template's commented usage line is an example, not a call site.
    assert sorted((call["file"], call["kind"]) for call in calls) == [
        ("src/handler.ts", "ai-sdk"),
        ("src/llm/router.ts", "responses"),
    ]
    assert code == 0


@pytest.mark.parametrize(
    ("name", "source"),
    [
        (
            "direct.ts",
            'import { generateText } from "ai";\n'
            'import { openai } from "@ai-sdk/openai";\n'
            "export const answer = (q: string) =>\n"
            '  generateText({ model: openai("gpt-4o-mini"), prompt: q });\n',
        ),
        # A `router` that is not the template's provider tags nothing.
        (
            "settings.py",
            "def answer(client, router, q):\n"
            "    return client.responses.create(model=router.model, input=q)\n",
        ),
        (
            "settings.ts",
            "export const answer = (q: string) =>\n"
            "  generateText({ model: openai(router.model), prompt: q });\n",
        ),
        # Named like the template's provider, but nothing here adds any tags.
        (
            "lookalike.ts",
            "const router = createOpenAI({ apiKey: KEY, baseURL: ROUTER_URL });\n"
            "export const answer = (q: string) =>\n"
            "  generateText({ model: router.responses(MODEL), prompt: q });\n",
        ),
        (
            "imported.ts",
            'import { router } from "./somewhere-not-scanned";\n'
            "export const answer = (q: string) =>\n"
            "  generateText({ model: router.responses(MODEL), prompt: q });\n",
        ),
    ],
)
def test_scan_still_flags_a_call_that_bypasses_the_router_provider(app, name, source):
    repo, bin_dir, _calls = app
    (repo / name).write_text(source)

    code, calls = _scan(repo, bin_dir)

    assert [call["tagged"] for call in calls] == [False]
    assert code == 1


_TS_TEMPLATE_PROBE = """
import { readFileSync, writeFileSync } from "node:fs";
import { stripTypeScriptTypes } from "node:module";
writeFileSync("router.mjs", stripTypeScriptTypes(readFileSync(process.argv[2], "utf8")));
const { taggedTool, withRouterTags, routerMetadata } = await import("./router.mjs");
const seen = () => { const m = routerMetadata(); return [m.tool ?? "", m.feature ?? ""].join("/"); };
const sleep = () => new Promise((resolve) => setTimeout(resolve, 1));
const cleanup = [];
const stream = taggedTool("stream", async function* () {
  try { yield seen(); await sleep(); yield seen(); } finally { await sleep(); cleanup.push(seen()); }
});
const count = taggedTool("count", function* () {
  try { const sent = yield seen(); yield [sent, seen()]; return "end"; } finally { cleanup.push(seen()); }
});
const out = { asyncSteps: [], syncSteps: [] };
for await (const step of stream()) out.asyncSteps.push([step, seen()]);
for (const step of count()) out.syncSteps.push([step, seen()]);
const called = withRouterTags({ feature: "invoice-qa" }, () => stream());
out.iteratedElsewhere = (await called.next()).value;
await called.return();
const sending = count();
sending.next();
out.sent = sending.next("sent").value;
out.returned = sending.next().value;
const recovering = taggedTool("recover", function* () {
  try { yield 1; } catch { yield seen(); }
})();
recovering.next();
out.thrown = recovering.throw(new Error("stop")).value;
for await (const step of stream()) break;
out.cleanup = cleanup;
out.plain = await taggedTool("plain", async () => { await sleep(); return seen(); })();
out.kinds = [Object.prototype.toString.call(count()), Object.prototype.toString.call(stream())];
console.log(JSON.stringify(out));
"""


def _node_strips_types() -> bool:
    node = shutil.which("node")
    if not node:
        return False
    check = "process.exit(require('node:module').stripTypeScriptTypes ? 0 : 1)"
    return subprocess.run([node, "-e", check], capture_output=True).returncode == 0


@pytest.mark.skipif(
    not _node_strips_types(), reason="needs a Node that can strip TypeScript types"
)
def test_tagged_tool_keeps_its_tags_while_a_generator_runs(tmp_path):
    for package, source in (
        ("openai", "export default class OpenAI {}"),
        ("@ai-sdk/openai", "export const createOpenAI = (options) => options;"),
    ):
        folder = tmp_path / "node_modules" / package
        folder.mkdir(parents=True)
        (folder / "package.json").write_text('{"type": "module", "main": "index.js"}')
        (folder / "index.js").write_text(source)
    (tmp_path / "probe.mjs").write_text(_TS_TEMPLATE_PROBE)

    result = subprocess.run(
        ["node", "--no-warnings", "probe.mjs"]
        + [str(SKILL / "templates/router_client.ts")],
        cwd=tmp_path,
        env={**os.environ, "RAMP_ROUTER_API_KEY": "unused"},
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    out = json.loads(result.stdout)
    # A streaming tool's calls happen while it is iterated, after the call that
    # created it returned. What the consumer does between items is not the tool's.
    assert out["asyncSteps"] == [["stream/", "/"], ["stream/", "/"]]
    assert out["syncSteps"] == [["count/", "/"], [[None, "count/"], "/"]]
    # Tags in effect where the tool was called stay with it wherever it is iterated.
    assert out["iteratedElsewhere"] == "stream/invoice-qa"
    assert out["sent"] == ["sent", "count/"]
    assert out["returned"] == "end"
    assert out["thrown"] == "recover/"
    # Stopping early (return(), break, or running to the end) cleans up with the tags on.
    assert out["cleanup"] == [
        "stream/",
        "count/",
        "stream/invoice-qa",
        "count/",
        "stream/",
    ]
    assert out["plain"] == "plain/"
    assert out["kinds"] == ["[object Generator]", "[object AsyncGenerator]"]


@pytest.fixture
def template(monkeypatch):
    """The Python client template, imported with a stand-in for the OpenAI SDK."""
    monkeypatch.setenv("RAMP_ROUTER_API_KEY", "unused")
    openai = types.ModuleType("openai")
    openai.OpenAI = lambda **kwargs: None
    monkeypatch.setitem(sys.modules, "openai", openai)
    # Importing the template must not leave a bytecode cache in the package.
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    spec = importlib.util.spec_from_file_location(
        "router_client_template", SKILL / "templates/router_client.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_tagged_keeps_its_tags_while_a_generator_runs(template):
    def tool():
        return template.router_metadata(feature="invoice-qa").get("tool")

    @template.tagged(tool="stream_answer")
    def stream():
        yield tool()
        yield tool()
        return "done"

    @template.tagged(tool="stream_answer_async")
    async def stream_async():
        yield tool()
        await asyncio.sleep(0)
        yield tool()

    async def consume():
        return [(item, tool()) async for item in stream_async()]

    def drain(generator):
        seen = []
        while True:
            try:
                seen.append((next(generator), tool()))
            except StopIteration as stop:
                return seen, stop.value

    # A streaming tool's calls happen while it is iterated. What the consumer
    # does between two items is not the tool's work, so it stays untagged.
    assert drain(stream()) == ([("stream_answer", None)] * 2, "done")
    assert asyncio.run(consume()) == [("stream_answer_async", None)] * 2


def test_tagged_passes_on_what_the_consumer_sends_into_a_generator(template):
    def tool():
        return template.router_metadata(feature="invoice-qa").get("tool")

    @template.tagged(tool="stream_answer")
    def stream():
        try:
            received = yield "first"
        except KeyError:
            received = "recovered"
        yield (received, tool())
        yield (yield "ask")

    @template.tagged(tool="stream_answer_async")
    async def stream_async():
        try:
            received = yield "first"
        except KeyError:
            received = "recovered"
        yield (received, tool())
        yield (yield "ask")

    generator = stream()
    assert next(generator) == "first"
    assert generator.send("sent") == ("sent", "stream_answer")
    assert next(generator) == "ask"
    assert generator.send("answer") == "answer"
    thrown = stream()
    next(thrown)
    assert thrown.throw(KeyError()) == ("recovered", "stream_answer")
    with pytest.raises(ValueError, match="not handled"):
        thrown.throw(ValueError("not handled"))

    async def drive():
        generator = stream_async()
        results = [await generator.__anext__(), await generator.asend("sent")]
        results += [await generator.__anext__(), await generator.asend("answer")]
        thrown = stream_async()
        await thrown.__anext__()
        results.append(await thrown.athrow(KeyError()))
        with pytest.raises(ValueError, match="not handled"):
            await thrown.athrow(ValueError("not handled"))
        return results

    assert asyncio.run(drive()) == [
        "first",
        ("sent", "stream_answer_async"),
        "ask",
        "answer",
        ("recovered", "stream_answer_async"),
    ]


def test_tagged_keeps_its_tags_while_a_closed_generator_cleans_up(template):
    cleanup = []

    def tool():
        return template.router_metadata(feature="invoice-qa").get("tool")

    @template.tagged(tool="stream_answer")
    def stream():
        try:
            yield "first"
            yield "second"
        finally:
            cleanup.append(tool())

    @template.tagged(tool="stream_answer_async")
    async def stream_async():
        try:
            yield "first"
            yield "second"
        finally:
            cleanup.append(tool())

    async def stop_early():
        generator = stream_async()
        await generator.__anext__()
        await generator.aclose()

    generator = stream()
    next(generator)
    generator.close()
    asyncio.run(stop_early())

    # A consumer that stops early still runs the tool's own cleanup, and a
    # Router call made there belongs to the tool.
    assert cleanup == ["stream_answer", "stream_answer_async"]
    assert tool() is None


def test_tagged_keeps_its_tags_while_an_async_function_runs(template):
    @template.tagged(tool="search_invoices")
    async def search():
        await asyncio.sleep(0)
        return template.router_metadata(feature="invoice-qa")

    @template.tagged(tool="summarize")
    def summarize():
        return template.router_metadata(feature="invoice-qa")

    assert asyncio.run(search())["tool"] == "search_invoices"
    assert summarize()["tool"] == "summarize"
