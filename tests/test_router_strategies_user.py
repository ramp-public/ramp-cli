"""Account-level `ramp router strategies` over the web's routing-profile endpoints."""

import asyncio
import copy
import json

import httpx
import pytest
from click.testing import CliRunner
from textual.widgets import (
    Checkbox,
    DataTable,
    Input,
    OptionList,
    Select,
    Tabs,
)

from ramp_cli.client.router_user import RouterUserClient
from ramp_cli.commands import router_user_strategies as router_profiles
from ramp_cli.commands.router_user_strategies import ProfileDraft, save_draft
from ramp_cli.errors import ApiError, RampCLIError
from ramp_cli.main import cli
from ramp_cli.router_ui.app import RouterApp
from ramp_cli.router_ui.benchmarks import BenchmarkFields
from ramp_cli.router_ui.service import RouterService
from ramp_cli.router_ui.tabs.coding import CodingSettings, ExperimentalModelsPage
from tests.test_router_harness_cells import choose
from tests.test_router_ui import settle

DEFAULT = "11111111-1111-1111-1111-111111111111"
CHEAP = "22222222-2222-2222-2222-222222222222"


def _profiles():
    return [
        {
            "id": DEFAULT,
            "name": "Account default",
            "is_default": True,
            "cost_efficient_routing_enabled": False,
            "switchyard_routing_enabled": False,
            "auto_routing_enabled": None,
            "assigned_api_key_ids": ["k1", "k2"],
        },
        {
            "id": CHEAP,
            "name": "Cheap",
            "slug": "cheap",
            "preset_type": "production-agents",
            "is_default": False,
            "cost_efficient_routing_enabled": True,
            "switchyard_routing_enabled": False,
            "auto_routing_enabled": True,
            "assigned_api_key_ids": ["k3"],
        },
    ]


KEYS = [
    {"id": "k1", "name": "Coding", "enabled": True},
    {"id": "k2", "name": "Ops", "enabled": True},
    {"id": "k3", "name": "Batch", "enabled": False},
]


@pytest.fixture
def router(monkeypatch):
    """Record every Router call; serve profiles and keys from memory."""
    state = {"profiles": _profiles(), "calls": [], "unavailable": False, "aliases": []}

    def find(profile_id):
        return next(p for p in state["profiles"] if p["id"] == profile_id)

    def detach(key_id):
        for profile in state["profiles"]:
            profile["assigned_api_key_ids"] = [
                key for key in profile["assigned_api_key_ids"] if key != key_id
            ]

    def get(self, path, **kwargs):
        state["calls"].append(("GET", path, None))
        if path == "/client/routing-profiles":
            if state["unavailable"]:
                raise ApiError(403, '{"error":{"code":"routing_profiles_unavailable"}}')
            return {"data": copy.deepcopy(state["profiles"])}
        if path == "/client/api-keys":
            return {"data": KEYS, "has_more": False}
        if path == "/client/api-key-grants":
            return {"data": [], "has_more": False}
        if path == "/admin/models":
            return state.get("inventory", {"data": []})
        if path == "/admin/me/auto-routing-config":
            return state.get("auto", {"candidates": []})
        if path == "/admin/model-aliases":
            return {"data": copy.deepcopy(state["aliases"])}
        if path == "/admin/benchmarks":
            return {
                "max_selections": 3,
                "data": [
                    {"id": "mmlu_pro", "name": "MMLU-Pro"},
                    {"id": "coding_index", "name": "Coding Index"},
                    {"id": "math_index", "name": "Math Index"},
                ],
            }
        if path.startswith("/client/routing-profiles/"):
            return copy.deepcopy(find(path.rsplit("/", 1)[1]))
        raise AssertionError(path)

    def post(self, path, *, json, **kwargs):
        state["calls"].append(("POST", path, json))
        if path == "/admin/model-aliases":
            created = {
                "id": f"alias-{len(state['aliases']) + 1}",
                **copy.deepcopy(json),
            }
            state["aliases"].append(created)
            return copy.deepcopy(created)
        if path == "/client/routing-profiles":
            created = {
                "id": "33333333-3333-3333-3333-333333333333",
                "is_default": False,
                "cost_efficient_routing_enabled": False,
                "switchyard_routing_enabled": False,
                "auto_routing_enabled": None,
                "assigned_api_key_ids": [],
                **json,
            }
            state["profiles"].append(created)
            return copy.deepcopy(created)
        raise AssertionError(path)

    def patch(self, path, *, json, **kwargs):
        state["calls"].append(("PATCH", path, json))
        profile = find(path.rsplit("/", 1)[1])
        profile.update(json)
        return copy.deepcopy(profile)

    def delete(self, path, **kwargs):
        state["calls"].append(("DELETE", path, None))
        if path.startswith("/client/api-keys/"):
            detach(path.split("/")[3])
        return {}

    def put(self, path, *, json, **kwargs):
        state["calls"].append(("PUT", path, json))
        alias = next(a for a in state["aliases"] if a["id"] == path.rsplit("/", 1)[1])
        alias.update(copy.deepcopy(json))
        return copy.deepcopy(alias)

    monkeypatch.setattr(
        RouterUserClient,
        "status",
        lambda self: {"authenticated": True, "origin": "http://localhost:3080"},
    )
    for name, method in (
        ("get", get),
        ("post", post),
        ("patch", patch),
        ("delete", delete),
        ("put", put),
    ):
        monkeypatch.setattr(RouterUserClient, name, method)
    return state


def writes(state):
    return [call for call in state["calls"] if call[0] != "GET"]


@pytest.mark.parametrize("existing", [False, True])
def test_harness_coding_settings_save_only_account_controls(router, existing):
    if existing:
        profile = router["profiles"][1]
        profile.update(
            preset_type="coding-agents", provider_routing_preference="favor_cost"
        )
        profile["benchmark_alias"] = "preserve-historical-setting"

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        service.harnesses = lambda: []
        app = RouterApp(service, page="harnesses")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            page = app.screen
            page.query_one("#coding-cost", Select).value = "off"
            page.query_one("#coding-provider", Select).value = "throughput_only"
            await pilot.pause()
            app.open("keys")
            await pilot.pause()
            app.screen.query_one("#cancel").press()
            await pilot.pause()
            assert app.screen is page
            assert page.query_one(CodingSettings).dirty
            page.query_one("#coding-save").press()
            await settle(app, pilot)
            saved = next(
                p for p in router["profiles"] if p.get("preset_type") == "coding-agents"
            )
            assert saved["cost_efficient_routing_enabled"] is False
            assert saved["provider_routing_preference"] == "throughput_only"
            assert len(writes(router)) == 1
            if existing:
                assert writes(router)[0] == (
                    "PATCH",
                    f"/client/routing-profiles/{CHEAP}",
                    {
                        "cost_efficient_routing_enabled": False,
                        "provider_routing_preference": "throughput_only",
                    },
                )
                assert saved["benchmark_alias"] == "preserve-historical-setting"
                assert saved["assigned_api_key_ids"] == ["k3"]
            else:
                assert writes(router)[0][0] == "POST"
                assert saved["assigned_api_key_ids"] == []
            assert not page.query_one(CodingSettings).dirty
        service.close()

    asyncio.run(run())


@pytest.mark.parametrize("experimental", [False, True])
def test_coding_retry_keeps_visible_reverts_after_lost_write_response(
    router, monkeypatch, experimental
):
    profile = router["profiles"][1]
    profile["preset_type"] = (
        "coding-agents-experimental" if experimental else "coding-agents"
    )
    if experimental:
        profile["auto_routing_settings"] = {
            "candidates": [
                {"model": "openai:gpt-6-luna", "description": "Routine coding"},
                {"model": "openai:gpt-6.1-sol", "description": "Complex coding"},
            ]
        }
    field = "auto_routing_enabled" if experimental else "cost_efficient_routing_enabled"
    selector = "#auto" if experimental else "#coding-cost"
    save_selector = "#editor-save" if experimental else "#coding-save"
    patch = RouterUserClient.patch
    attempts = []

    def lose_first_response(client, path, *, json, **kwargs):
        attempts.append(copy.deepcopy(json))
        result = patch(client, path, json=json, **kwargs)
        if len(attempts) == 1:
            raise ApiError(503, '{"error":{"message":"Try again"}}')
        return result

    monkeypatch.setattr(RouterUserClient, "patch", lose_first_response)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        service.harnesses = lambda: []
        app = RouterApp(service, page="harnesses")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            if experimental:
                app.screen.query_one("#experimental").press()
                await settle(app, pilot)
            app.screen.query_one(selector, Select).value = (
                False if experimental else "off"
            )
            await pilot.pause()
            app.screen.query_one(save_selector).press()
            await settle(app, pilot)
            app.screen.query_one(selector, Select).value = (
                True if experimental else "on"
            )
            await pilot.pause()
            assert not app.screen.query_one(save_selector).disabled
            app.screen.query_one(save_selector).press()
            await settle(app, pilot)
            assert attempts == [{field: False}, {field: True}]
            assert profile[field] is True
        service.close()

    asyncio.run(run())


def test_coding_create_rechecks_the_singleton_before_writing(router):
    service = RouterService({}, origin="http://localhost:3080")
    router["profiles"][1]["preset_type"] = "coding-agents"
    with pytest.raises(RampCLIError, match="Reopen"):
        service.save_coding_profile(
            "coding-agents", {"cost_efficient_routing_enabled": False}, None
        )
    assert not writes(router)
    service.close()


def test_new_coding_defaults_can_be_saved_without_toggling_a_control(router):
    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        service.harnesses = lambda: []
        app = RouterApp(service, page="harnesses")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            button = app.screen.query_one("#coding-save")
            assert not button.disabled
            button.press()
            await settle(app, pilot)
            assert len(writes(router)) == 1
            saved = router["profiles"][-1]
            assert saved["preset_type"] == "coding-agents"
            assert saved["cost_efficient_routing_enabled"] is True
            assert saved["provider_routing_preference"] == "favor_cost"
            assert button.disabled
            router["unavailable"] = True
            app.screen.action_reload()
            await settle(app, pilot)
            assert app.screen.query_one("#coding-cost", Select).value == "unavailable"
            assert app.screen.query_one("#coding-cost").disabled
            assert app.screen.query_one("#experimental").disabled
            assert app.screen.query_one("#harnesses", DataTable).is_mounted
            router["unavailable"] = False
            app.screen.action_reload()
            await settle(app, pilot)
            assert app.screen.query_one("#coding-cost", Select).value == "on"
            assert not app.screen.query_one("#experimental").disabled
        service.close()

    asyncio.run(run())


def test_tui_profile_creation_and_settings_survive_tab_changes(router):
    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            app.screen.query_one("#create").press()
            await settle(app, pilot)
            app.screen.query_one(OptionList).highlighted = 0
            await pilot.press("enter")
            await settle(app, pilot)
            app.screen.query_one("#name", Input).value = "Coding profile"
            await pilot.pause()
            app.screen.query_one("#provider", Select).value = "favor_throughput"
            app.screen.query_one("#cross-provider", Checkbox).value = False
            await pilot.pause()
            assert not app.screen.query_one("#provider-fields").display
            app.screen.query_one("#cross-provider", Checkbox).value = True
            await pilot.pause()
            assert app.screen.query_one("#provider-fields").display
            assert app.screen.query_one("#provider", Select).value == "favor_throughput"
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            profile = router["profiles"][-1]
            assert profile["preset_type"] == "production-agents"
            assert profile["slug"] == "coding-profile"
            assert profile["provider_routing_preference"] == "favor_throughput"
            assert profile["auto_routing_enabled"] is False
            table = app.screen.query_one("#table", DataTable)
            assert str(table.get_row_at(table.cursor_row)[0]) == "Coding profile"

            table.focus()
            await pilot.press("enter", "right", "enter")
            await choose(app, pilot, "Off")
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert profile["cost_efficient_routing_enabled"] is False
            assert writes(router)[-1][2] == {"cost_efficient_routing_enabled": False}

            await pilot.click("#nav-keys")
            await settle(app, pilot)
            await pilot.click("#nav-strategies")
            await settle(app, pilot)
            assert (
                str(app.screen.query_one("#table", DataTable).get_row(profile["id"])[4])
                == "0"
            )
            app.screen.edit_profile(profile)
            await settle(app, pilot)
            app.screen.query_one("#cross-provider", Checkbox).value = False
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert writes(router)[-1][2] == {"provider_routing_preference": None}
        service.close()

    asyncio.run(run())


def test_draft_tracks_changes_and_keeps_switchyard_and_auto_routing_exclusive():
    draft = ProfileDraft.from_profile(_profiles()[1])
    assert draft.changes() == [] and draft.patch_body() == {}
    draft.set_setting("switchyard_routing_enabled", True)
    assert draft.settings["auto_routing_enabled"] is False
    draft.keys.discard("k3")
    assert draft.patch_body() == {
        "switchyard_routing_enabled": True,
        "auto_routing_enabled": False,
    }
    assert draft.changes() == ["NVIDIA NeMo Switchyard", "Jev Auto Routing", "API keys"]


async def open_experimental(app, pilot):
    """Open Experimental models and wait until its staged load has finished.

    The load runs from a refresh callback, then a read, then a worker that
    mounts the Auto rows. settle() runs a fixed number of rounds, which a slow
    runner can exhaust before the last stage starts.
    """
    app.screen.query_one("#experimental").press()
    for _ in range(1000):
        form = app.screen
        # Nothing awaits after the baseline is set, so the load has finished.
        if isinstance(form, ExperimentalModelsPage) and form.baseline is not None:
            await settle(app, pilot)
            return form
        await pilot.pause(0.01)
    raise AssertionError("Experimental models never finished loading")


def test_experimental_preset_saves_model_pair_and_auto_without_legacy_toggle(router):
    router["inventory"] = {
        "data": [
            {
                "id": name,
                "provider": "openai",
                "provider_model": name,
                "display_name": name,
                "status": "active",
                "capabilities": ["tools", "reasoning"],
                "surfaces": ["responses"],
                "pricing": {"input_per_1m": "1", "output_per_1m": price},
                "requestable_models": [],
            }
            for name, price in (("gpt-6-luna", "1"), ("gpt-6.1-sol", "10"))
        ],
        # The class gate can differ from the caller-visible price.
        "switchyard_class_gate_output_per_1m": {"openai:gpt-6-luna": "3"},
    }
    router["auto"] = {
        "candidates": [
            {"model": "openai:gpt-6-luna", "description": "Routine coding"},
            {"model": "openai:gpt-6.1-sol", "description": "Complex coding"},
        ]
    }

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        service.harnesses = lambda: []
        app = RouterApp(service, page="harnesses")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            form = await open_experimental(app, pilot)
            assert form.query_one("#switchyard", Select).value is True
            assert form.query_one("#auto", Select).value is True
            form.query_one(Tabs).active = "auto-tab"
            await pilot.resize_terminal(94, 32)
            await pilot.pause()
            assert (
                form.query_one("#editor-save").region.bottom
                <= form.query_one("#experimental-dialog").content_region.bottom
            )
            await pilot.resize_terminal(120, 40)
            form.query_one("#auto-model-1", Select).value = Select.NULL
            # A slower runner can still be applying the change when this reads it.
            await settle(app, pilot)
            assert form.query_one("#editor-save").disabled
            with pytest.raises(ValueError, match="at least 2 different"):
                form.collect()
            form.query_one("#auto-model-1", Select).value = "openai:gpt-6-luna"
            with pytest.raises(ValueError, match="at least 2 different"):
                form.collect()
            form.query_one("#auto-model-1", Select).value = "openai:gpt-6.1-sol"
            form.query_one("#auto-description-0", Input).value = ""
            with pytest.raises(ValueError, match="Describe"):
                form.collect()
            form.query_one("#auto-description-0", Input).value = "Routine coding"
            form.query_one("#auto", Select).value = False
            form.query_one("#efficient", Select).value = Select.NULL
            with pytest.raises(ValueError, match="both an efficient and a frontier"):
                form.collect()
            form.query_one("#efficient", Select).value = "openai:gpt-6-luna"
            form.query_one("#auto", Select).value = True
            prices = app.screen.options["inventory"][
                "switchyard_class_gate_output_per_1m"
            ]
            prices["openai:gpt-6-luna"] = "6"
            with pytest.raises(ValueError, match="at least 2×"):
                form.collect()
            assert not writes(router)
            prices["openai:gpt-6-luna"] = "3"
            form.update_state()
            form.query_one("#editor-save").press()
            await settle(app, pilot)
            profile = router["profiles"][-1]
            assert profile["preset_type"] == "coding-agents-experimental"
            assert profile["switchyard_routing_enabled"] is False
            assert profile["auto_routing_enabled"] is True
            pair = profile["switchyard_settings"]
            assert pair["efficient_model"] == "openai:gpt-6-luna"
            assert pair["capable_model"] == "openai:gpt-6.1-sol"
            assert len(writes(router)) == 1  # No implicit key assignments.
            assert len(profile["auto_routing_settings"]["candidates"]) == 2

            profile["auto_routing_enabled"] = None
            profile["auto_routing_settings"] = None
            service.auto_routing_default = lambda: True
            service.invalidate()

            # Reopening resolves the saved singleton, without a key-assignment flow.
            await open_experimental(app, pilot)
            assert not app.screen.query("#sensitivity")
            assert not app.screen.query("#advanced")
            # Switching the V2 control off withdraws the stored pair, leaving Auto on.
            app.screen.query_one("#switchyard", Select).value = False
            await pilot.pause()
            app.screen.query_one("#editor-save").press()
            await settle(app, pilot)
            assert writes(router)[-1][2] == {
                "switchyard_routing_enabled": False,
                "switchyard_settings": {
                    "efficient_model": None,
                    "capable_model": None,
                    "effort": None,
                },
            }
            assert profile["auto_routing_enabled"] is None
            assert profile["auto_routing_settings"] is None

            assert len(writes(router)) == 2
            await open_experimental(app, pilot)
            app.screen.query_one("#experimental-tabs", Tabs).active = "auto-tab"
            await settle(app, pilot)
            app.screen.query_one("#up-1").press()
            # A slower runner can still be applying the move when save reads it.
            await settle(app, pilot)
            app.screen.query_one("#editor-save").press()
            await settle(app, pilot)
            assert writes(router)[-1][2] == {
                "auto_routing_settings": {
                    "candidates": list(reversed(router["auto"]["candidates"]))
                }
            }
        service.close()

    asyncio.run(run())


def test_experimental_resize_callback_ignores_dialog_teardown(router, monkeypatch):
    resized_during_teardown = []

    def on_unmount(self):
        # Textual keeps is_mounted true after removing the screen's children.
        # A queued refresh callback can run in exactly this teardown state.
        assert self.is_mounted
        assert not self.query("#experimental-dialog")
        self.fit_body()
        resized_during_teardown.append(self)

    monkeypatch.setattr(ExperimentalModelsPage, "on_unmount", on_unmount, raising=False)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        service.harnesses = lambda: []
        app = RouterApp(service, page="harnesses")
        try:
            async with app.run_test(size=(120, 40)) as pilot:
                await settle(app, pilot)
                # Teardown, not a load cut short, is what this test closes into.
                form = await open_experimental(app, pilot)
                form.fit_body()
                form.dismiss(None)
                await settle(app, pilot)
                assert resized_during_teardown == [form]
                assert app.screen is not form
                form.fit_body()
        finally:
            service.close()

    asyncio.run(run())


def test_closing_experimental_models_mid_load_stops_the_load(router, monkeypatch):
    held = asyncio.Event()
    populate = ExperimentalModelsPage.populate_candidates

    async def populate_across_close(self, candidates):
        container = self.query_one("#candidates")
        remove_children = container.remove_children

        async def remove_until_closed():
            await remove_children()
            held.set()
            # Resume once closing has torn the Auto rows down, which is before
            # the dialog's own unmount would cancel this load.
            await container._task

        container.remove_children = remove_until_closed
        await populate(self, candidates)

    monkeypatch.setattr(
        ExperimentalModelsPage, "populate_candidates", populate_across_close
    )

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        service.harnesses = lambda: []
        app = RouterApp(service, page="harnesses")
        try:
            async with app.run_test(size=(120, 40)) as pilot:
                await settle(app, pilot)
                app.screen.query_one("#experimental").press()
                await asyncio.wait_for(held.wait(), 10)
                form = app.screen
                assert isinstance(form, ExperimentalModelsPage)
                form.dismiss(None)
                # A worker failing here is re-raised, and fails the app too.
                await settle(app, pilot)
                assert app.screen is not form
                assert form.baseline is None
        finally:
            service.close()

    asyncio.run(run())


def test_leaving_a_profile_mid_benchmark_load_stops_the_load(router, monkeypatch):
    held = asyncio.Event()
    configure = BenchmarkFields.configure

    async def configure_across_leave(self, catalog, selections):
        mount = self.mount

        async def mount_until_left(*widgets):
            await mount(*widgets)
            held.set()
            # Resume once leaving has torn the benchmark rows down, which is
            # before the page's own unmount would cancel this load.
            await self._task

        self.mount = mount_until_left
        await configure(self, catalog, selections)

    monkeypatch.setattr(BenchmarkFields, "configure", configure_across_leave)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        try:
            async with app.run_test(size=(120, 40)) as pilot:
                await settle(app, pilot)
                app.screen.query_one("#create").press()
                await settle(app, pilot)
                app.screen.query_one(OptionList).highlighted = 3
                await pilot.press("enter")
                await asyncio.wait_for(held.wait(), 10)
                page = app.screen
                fields = page.query_one(BenchmarkFields)
                app.back()
                await settle(app, pilot)
                assert app.screen is not page
                assert not fields.ready
        finally:
            service.close()

    asyncio.run(run())


def test_research_preset_requires_benchmark_choice_or_explicit_opt_out(router):
    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            app.screen.query_one("#create").press()
            await settle(app, pilot)
            app.screen.query_one(OptionList).highlighted = 3
            await pilot.press("enter")
            await settle(app, pilot)
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            assert "Choose 1–3 benchmarks" in str(
                app.screen.query_one("#status").render()
            )
            assert not writes(router)
            app.screen.query_one("#benchmark", Checkbox).value = False
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert router["profiles"][-1]["preset_type"] == "knowledge-work"
        service.close()

    asyncio.run(run())


def test_benchmark_create_validates_weights_and_retries_partial_saves(
    router, monkeypatch
):
    post = RouterUserClient.post
    failures = {"alias": True, "profile": True}

    def failing_post(client, path, **kwargs):
        if path == "/admin/model-aliases" and failures["alias"]:
            raise ApiError(422, '{"error":{"message":"Alias unavailable"}}')
        if path == "/client/routing-profiles" and failures["profile"]:
            raise ApiError(422, '{"error":{"message":"Profile unavailable"}}')
        return post(client, path, **kwargs)

    monkeypatch.setattr(RouterUserClient, "post", failing_post)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 50)) as pilot:
            await settle(app, pilot)
            app.screen.query_one("#create").press()
            await settle(app, pilot)
            app.screen.query_one(OptionList).highlighted = 3
            await pilot.press("enter")
            await settle(app, pilot)
            form = app.screen
            form.query_one("#slug", Input).value = "my-research"
            form.query_one("#benchmark-0", Select).value = "mmlu_pro"
            form.query_one("#benchmark-1", Select).value = "coding_index"
            await pilot.pause()
            form.query_one("#weight-0", Input).value = "30"
            await pilot.pause()
            assert form.query_one("#weight-1", Input).value == "70"
            form.query_one("#benchmark-2", Select).value = "math_index"
            await pilot.pause()
            with pytest.raises(ValueError, match="totaling 100"):
                form.collect()
            form.query_one("#benchmark-2", Select).value = Select.NULL
            form.query_one("#benchmark-1", Select).value = "mmlu_pro"
            await pilot.pause()
            with pytest.raises(ValueError, match="distinct"):
                form.collect()
            form.query_one("#benchmark-1", Select).value = "coding_index"
            await pilot.pause()
            for phase in ("alias", "profile", "retry", "success"):
                if phase == "profile":
                    failures["alias"] = False
                if phase == "success":
                    failures["profile"] = False
                form.query_one("#save").press()
                await settle(app, pilot)
                app.screen.query_one("#accept").press()
                await settle(app, pilot)
                if phase == "alias":
                    assert not writes(router)
                    assert not form.uncertain
                elif phase != "success":
                    assert len(writes(router)) == 1
                    assert form.query_one("#benchmark-save-status").display
                    assert not form.uncertain
            assert writes(router)[0] == (
                "POST",
                "/admin/model-aliases",
                {
                    "name": "my-research",
                    "benchmarks": [
                        {"benchmark_id": "mmlu_pro", "weight": 30},
                        {"benchmark_id": "coding_index", "weight": 70},
                    ],
                },
            )
            assert len(writes(router)) == 2
            assert router["profiles"][-1]["benchmark_alias"] == "my-research"
        service.close()

    asyncio.run(run())


@pytest.mark.parametrize("applied", [False, True])
def test_retry_collects_reverted_auto_toggle_after_failed_profile_save(
    router, monkeypatch, applied
):
    profile = router["profiles"][1]
    profile["auto_routing_settings"] = {
        "candidates": [
            {"model": "openai:small", "description": "Routine"},
            {"model": "openai:large", "description": "Complex"},
        ]
    }
    patch = RouterUserClient.patch
    attempts = []

    def fail_once(client, path, *, json, **kwargs):
        attempts.append(copy.deepcopy(json))
        if len(attempts) == 1:
            if applied:
                profile.update(json)
            raise ApiError(503, '{"error":{"message":"Try again"}}')
        return patch(client, path, json=json, **kwargs)

    monkeypatch.setattr(RouterUserClient, "patch", fail_once)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            app.screen.edit_profile(profile)
            await settle(app, pilot)
            form = app.screen
            form.query_one("#auto", Select).value = "off"
            form.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert attempts == [{"auto_routing_enabled": False}]
            form.query_one("#auto", Select).value = "on"
            form.query_one("#name", Input).value = "Renamed"
            form.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert profile["auto_routing_enabled"] is True
            assert attempts[-1] == {
                "name": "Renamed",
                **({"auto_routing_enabled": True} if applied else {}),
            }
        service.close()

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["profile", "alias_before", "alias_after"])
def test_retry_restores_reverted_benchmark_weights_after_partial_save(
    router, monkeypatch, failure
):
    original = [
        {"benchmark_id": "mmlu_pro", "weight": 30},
        {"benchmark_id": "coding_index", "weight": 70},
    ]
    router["aliases"] = [
        {
            "id": "research-alias",
            "name": "research",
            "benchmarks": copy.deepcopy(original),
        }
    ]
    profile = router["profiles"][1]
    profile.update(
        slug="research",
        preset_type="knowledge-work",
        benchmark_alias="research",
        auto_routing_enabled=False,
    )
    patch = RouterUserClient.patch
    attempts = []

    def fail_once(client, path, *, json, **kwargs):
        attempts.append(copy.deepcopy(json))
        if len(attempts) == 1 and failure == "profile":
            raise ApiError(422, '{"error":{"message":"Profile unavailable"}}')
        return patch(client, path, json=json, **kwargs)

    monkeypatch.setattr(RouterUserClient, "patch", fail_once)
    put = RouterUserClient.put
    alias_attempts = []

    def fail_alias_once(client, path, **kwargs):
        alias_attempts.append(copy.deepcopy(kwargs["json"]))
        if len(alias_attempts) == 1 and failure.startswith("alias_"):
            if failure == "alias_after":
                put(client, path, **kwargs)
            raise httpx.ReadError("Alias response lost")
        return put(client, path, **kwargs)

    monkeypatch.setattr(RouterUserClient, "put", fail_alias_once)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 50)) as pilot:
            await settle(app, pilot)
            app.screen.edit_profile(profile)
            await settle(app, pilot)
            form = app.screen
            form.query_one("#weight-0", Input).value = "60"
            form.query_one("#name", Input).value = "Renamed research"
            await pilot.pause()
            form.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert router["aliases"][0]["benchmarks"] == (
                original
                if failure == "alias_before"
                else [
                    {"benchmark_id": "mmlu_pro", "weight": 60},
                    {"benchmark_id": "coding_index", "weight": 40},
                ]
            )
            assert form.query_one("#benchmark-save-status").display
            form.query_one("#weight-0", Input).value = "30"
            await pilot.pause()
            form.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert router["aliases"][0]["benchmarks"] == original
            assert profile["name"] == "Renamed research"
            assert not form.benchmark_uncertain
            assert [method for method, _, _ in writes(router)] == (
                ["PATCH"] if failure == "alias_before" else ["PUT", "PUT", "PATCH"]
            )
        service.close()

    asyncio.run(run())


def test_benchmark_edits_migrate_legacy_binding_without_rewriting_shared_alias(router):
    raw = [
        {"benchmark_id": "mmlu_pro", "weight": 1},
        {"benchmark_id": "coding_index", "weight": 49},
    ]
    router["aliases"] = [
        {"id": "legacy-alias", "name": "legacy-research", "benchmarks": raw}
    ]
    profile = router["profiles"][1]
    profile.update(
        slug="research",
        preset_type="knowledge-work",
        benchmark_alias="legacy-research",
        auto_routing_enabled=False,
    )

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 50)) as pilot:
            await settle(app, pilot)
            app.screen.edit_profile(profile)
            await settle(app, pilot)
            form = app.screen
            assert form.query_one("#weight-0", Input).value == "3"
            assert form.query_one("#weight-1", Input).value == "97"
            form.query_one("#name", Input).value = "Research"
            form.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert writes(router) == [
                ("PATCH", f"/client/routing-profiles/{CHEAP}", {"name": "Research"})
            ]
            assert router["aliases"][0]["benchmarks"] == raw

            app.screen.edit_profile(profile)
            await settle(app, pilot)
            app.screen.query_one("#benchmark-0", Select).value = Select.NULL
            await pilot.pause()
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert writes(router)[1:] == [
                (
                    "POST",
                    "/admin/model-aliases",
                    {
                        "name": "research",
                        "benchmarks": [{"benchmark_id": "coding_index", "weight": 100}],
                    },
                ),
                (
                    "PATCH",
                    f"/client/routing-profiles/{CHEAP}",
                    {"benchmark_alias": "research"},
                ),
            ]
            assert router["aliases"][0]["benchmarks"] == raw

            app.screen.edit_profile(profile)
            await settle(app, pilot)
            app.screen.query_one("#benchmark-0", Select).value = "math_index"
            await pilot.pause()
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert writes(router)[-1] == (
                "PUT",
                "/admin/model-aliases/alias-2",
                {"benchmarks": [{"benchmark_id": "math_index", "weight": 100}]},
            )
            assert len(writes(router)) == 4

            app.screen.edit_profile(profile)
            await settle(app, pilot)
            app.screen.query_one("#benchmark", Checkbox).value = False
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert writes(router)[-1][2] == {"benchmark_alias": None}
            assert len(router["aliases"]) == 2
        service.close()

    asyncio.run(run())


@pytest.mark.parametrize("alias_state", ["missing", "repurposed", "offline"])
def test_unrelated_profile_edit_preserves_unavailable_benchmark_binding(
    router, monkeypatch, alias_state
):
    profile = router["profiles"][1]
    profile.update(benchmark_alias="saved-alias", auto_routing_enabled=False)
    if alias_state == "repurposed":
        router["aliases"] = [{"id": "old", "name": "saved-alias", "benchmarks": []}]
    elif alias_state == "offline":
        get = RouterUserClient.get

        def offline(client, path, **kwargs):
            if path in ("/admin/benchmarks", "/admin/model-aliases"):
                raise httpx.ReadTimeout("offline")
            return get(client, path, **kwargs)

        monkeypatch.setattr(RouterUserClient, "get", offline)

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 40)) as pilot:
            await settle(app, pilot)
            app.screen.edit_profile(profile)
            await settle(app, pilot)
            app.screen.query_one("#name", Input).value = "Renamed"
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert writes(router) == [
                ("PATCH", f"/client/routing-profiles/{CHEAP}", {"name": "Renamed"})
            ]
        service.close()

    asyncio.run(run())


def test_benchmark_slug_collision_and_unchanged_ratio_reuse(router):
    router["aliases"] = [
        {"id": "collision", "name": "research-analysis", "benchmarks": []},
        {
            "id": "weighted",
            "name": "weighted",
            "benchmarks": [
                {"benchmark_id": "mmlu_pro", "weight": 1},
                {"benchmark_id": "coding_index", "weight": 49},
            ],
        },
    ]

    async def run():
        service = RouterService({}, origin="http://localhost:3080")
        app = RouterApp(service, page="strategies")
        async with app.run_test(size=(120, 50)) as pilot:
            await settle(app, pilot)
            app.screen.query_one("#create").press()
            await settle(app, pilot)
            app.screen.query_one(OptionList).highlighted = 5
            await pilot.press("enter")
            await settle(app, pilot)
            with pytest.raises(ValueError, match="non-benchmark alias"):
                app.screen.collect()
            app.screen.query_one("#slug", Input).value = "weighted"
            await pilot.pause()
            assert app.screen.query_one("#weight-0", Input).value == "3"
            app.screen.query_one("#save").press()
            await settle(app, pilot)
            app.screen.query_one("#accept").press()
            await settle(app, pilot)
            assert len(writes(router)) == 1
            assert writes(router)[0][1] == "/client/routing-profiles"
            assert router["profiles"][-1]["benchmark_alias"] == "weighted"
        # A stale picker must never overwrite an alias repurposed in the dashboard.
        with pytest.raises(RampCLIError, match="non-benchmark alias"):
            service.save_profile_benchmarks(
                "research-analysis", [{"benchmark_id": "mmlu_pro", "weight": 100}]
            )
        service.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    "desired,server_keys,expected",
    [
        ({"k3"}, {"k2", "k3"}, {"k2", "k3"}),
        ({"k3"}, set(), set()),
        (set(), {"k2", "k3"}, {"k2"}),
        (set(), {"k2"}, {"k2"}),
    ],
    ids=["remote-addition", "remote-removal", "local-removal", "removal-applied"],
)
def test_rebase_merges_only_local_key_removals(desired, server_keys, expected):
    profile = _profiles()[1]
    draft = ProfileDraft.from_profile(profile)
    draft.keys = desired
    draft.rebase({**profile, "assigned_api_key_ids": list(server_keys)})
    assert draft.original_keys == server_keys
    assert draft.keys == expected
    assert draft.removed_keys == server_keys - expected


def test_repeated_rebase_does_not_turn_remote_key_changes_into_local_edits():
    profile = _profiles()[1]
    draft = ProfileDraft.from_profile(profile)
    draft.keys.discard("k3")
    draft.rebase({**profile, "assigned_api_key_ids": ["k2", "k3"]})
    draft.rebase({**profile, "assigned_api_key_ids": ["k3"]})
    assert draft.keys == set()
    assert draft.removed_keys == {"k3"}


def test_rebase_preserves_unedited_dashboard_settings_after_a_partial_save():
    profile = {
        **_profiles()[1],
        "provider_routing_preference": "favor_cost",
        "shadow_settings": {"model": "original"},
    }
    draft = ProfileDraft.from_profile(profile)
    draft.set_setting("cost_efficient_routing_enabled", False)
    draft.rebase(
        {
            **profile,
            "name": "Dashboard rename",
            "provider_routing_preference": "throughput_only",
            "shadow_settings": {"model": "updated"},
        }
    )
    assert draft.name == "Dashboard rename"
    assert draft.settings["provider_routing_preference"] == "throughput_only"
    assert draft.settings["shadow_settings"] == {"model": "updated"}
    assert draft.patch_body() == {"cost_efficient_routing_enabled": False}


def _detach(key_id):
    return ("DELETE", f"/client/api-keys/{key_id}/routing-profile", None)


def test_save_sends_settings_then_key_removals_and_returns_fresh_profile(router):
    draft = ProfileDraft.from_profile(_profiles()[1])
    draft.set_setting("cost_efficient_routing_enabled", False)
    draft.keys = set()
    saved = save_draft(RouterUserClient.__new__(RouterUserClient), draft)
    assert writes(router) == [
        (
            "PATCH",
            f"/client/routing-profiles/{CHEAP}",
            {"cost_efficient_routing_enabled": False},
        ),
        _detach("k3"),
    ]
    assert saved["assigned_api_key_ids"] == []
    # Removed keys route by the account settings, not the default profile.
    assert router["profiles"][0]["assigned_api_key_ids"] == ["k1", "k2"]


def test_partial_save_rebases_settings_before_user_reverts(router, monkeypatch):
    client = RouterUserClient.__new__(RouterUserClient)
    draft = ProfileDraft.from_profile(_profiles()[1])
    draft.set_setting("cost_efficient_routing_enabled", False)
    draft.keys.discard("k3")
    delete = client.delete

    def fail(*_a, **_k):
        raise ApiError(503, "removal failed")

    monkeypatch.setattr(client, "delete", fail)
    with pytest.raises(ApiError):
        save_draft(client, draft)
    assert draft.original_settings["cost_efficient_routing_enabled"] is False
    assert draft.removed_keys == {"k3"}
    draft.set_setting("cost_efficient_routing_enabled", True)
    monkeypatch.setattr(client, "delete", delete)
    saved = save_draft(client, draft)
    assert saved["cost_efficient_routing_enabled"] is True
    assert [call[2] for call in writes(router) if call[0] == "PATCH"] == [
        {"cost_efficient_routing_enabled": False},
        {"cost_efficient_routing_enabled": True},
    ]
    assert draft.changes() == []


@pytest.mark.parametrize(
    "remote_keys,expected",
    [(["k2", "k3"], {"k2"}), ([], set())],
    ids=["preserve-remote-add", "preserve-remote-remove"],
)
def test_failed_save_retry_preserves_concurrent_key_changes(
    router, monkeypatch, remote_keys, expected
):
    client = RouterUserClient.__new__(RouterUserClient)
    draft = ProfileDraft.from_profile(_profiles()[1])
    draft.set_setting("cost_efficient_routing_enabled", False)
    draft.keys = set()
    delete = client.delete

    def fail_after_concurrent_change(*_a, **_k):
        router["profiles"][1]["assigned_api_key_ids"] = list(remote_keys)
        raise ApiError(503, "removal failed")

    monkeypatch.setattr(client, "delete", fail_after_concurrent_change)
    with pytest.raises(ApiError):
        save_draft(client, draft)
    assert draft.keys == expected
    before_retry = len(writes(router))
    monkeypatch.setattr(client, "delete", delete)
    saved = save_draft(client, draft)
    assert set(saved["assigned_api_key_ids"]) == expected
    assert writes(router)[before_retry:] == (
        [_detach("k3")] if "k3" in remote_keys else []
    )
    assert draft.changes() == []


@pytest.mark.parametrize("applied_before_failure", [False, True])
def test_partial_removal_retries_only_remaining_keys(
    router, monkeypatch, applied_before_failure
):
    client = RouterUserClient.__new__(RouterUserClient)
    profile = router["profiles"][1]
    profile["assigned_api_key_ids"] = ["k1", "k2", "k3"]
    draft = ProfileDraft.from_profile(profile)
    draft.keys = {"k3"}
    delete = client.delete

    def fail_second_removal(path, **kwargs):
        if path == _detach("k2")[1]:
            if applied_before_failure:
                delete(path, **kwargs)
            raise ApiError(503, "removal failed")
        return delete(path, **kwargs)

    monkeypatch.setattr(client, "delete", fail_second_removal)
    with pytest.raises(ApiError):
        save_draft(client, draft)
    assert draft.removed_keys == (set() if applied_before_failure else {"k2"})
    monkeypatch.setattr(client, "delete", delete)
    saved = save_draft(client, draft)
    assert saved["assigned_api_key_ids"] == ["k3"]
    assert writes(router).count(_detach("k1")) == 1


def test_partial_save_stops_when_server_state_cannot_be_reloaded(router, monkeypatch):
    client = RouterUserClient.__new__(RouterUserClient)
    draft = ProfileDraft.from_profile(_profiles()[1])
    draft.set_setting("cost_efficient_routing_enabled", False)
    draft.keys.discard("k3")

    def fail(*_a, **_k):
        raise ApiError(503, "unavailable")

    monkeypatch.setattr(client, "delete", fail)
    monkeypatch.setattr(client, "get", fail)
    with pytest.raises(RampCLIError, match="Editing stopped"):
        save_draft(client, draft)


def test_create_command_creates_strategy_without_keys(router):
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "strategies",
            "create",
            "--name",
            "Fast",
            "--switchyard",
        ],
    )
    assert result.exit_code == 0, result.output
    assert writes(router) == [
        (
            "POST",
            "/client/routing-profiles",
            {
                "name": "Fast",
                "cost_efficient_routing_enabled": False,
                "switchyard_routing_enabled": True,
            },
        ),
    ]
    data = json.loads(result.output)["data"][0]
    assert data["name"] == "Fast" and data["assigned_api_key_ids"] == []


def test_create_rejects_keys_conflicts_and_reserved_names(router):
    runner = CliRunner()
    keys = runner.invoke(
        cli,
        ["--agent", "router", "strategies", "create", "--name", "X", "--key", "k1"],
    )
    assert keys.exit_code == 2 and "No such option" in keys.output
    both = runner.invoke(
        cli,
        [
            "--agent",
            "router",
            "strategies",
            "create",
            "--name",
            "X",
            "--switchyard",
            "--auto-routing",
            "on",
        ],
    )
    assert both.exit_code != 0 and "can't both be on" in both.output
    reserved = runner.invoke(
        cli, ["--agent", "router", "strategies", "create", "--name", "account default"]
    )
    assert reserved.exit_code != 0 and "reserved" in reserved.output
    missing = runner.invoke(cli, ["--no-input", "router", "strategies", "create"])
    assert missing.exit_code != 0 and "--name" in missing.output
    assert writes(router) == []


def test_default_strategy_cannot_be_renamed_or_deleted(router):
    runner = CliRunner()
    rename = runner.invoke(
        cli,
        [
            "--agent",
            "router",
            "strategies",
            "edit",
            "Account default",
            "--name",
            "Mine",
        ],
    )
    assert rename.exit_code != 0 and "can't be renamed" in rename.output
    delete = runner.invoke(
        cli, ["--agent", "router", "strategies", "delete", "account default", "--yes"]
    )
    assert delete.exit_code != 0 and "can't be deleted" in delete.output
    assert writes(router) == []


def test_edit_remove_key_detaches_it(router):
    runner = CliRunner()
    added = runner.invoke(
        cli, ["--agent", "router", "strategies", "edit", "cheap", "--add-key", "k1"]
    )
    assert added.exit_code == 2 and "No such option" in added.output
    unowned = runner.invoke(
        cli, ["--agent", "router", "strategies", "edit", "cheap", "--remove-key", "x"]
    )
    assert unowned.exit_code != 0 and "Not one of your API keys" in unowned.output
    dry = runner.invoke(
        cli,
        ["--agent", "router", "strategies", "edit", "cheap", "--remove-key", "k3"]
        + ["--dry-run"],
    )
    assert dry.exit_code == 0, dry.output
    assert json.loads(dry.output)["data"] == [
        {"method": "DELETE", "path": "/client/api-keys/k3/routing-profile"}
    ]
    assert writes(router) == []
    # The default strategy's keys can leave it too.
    for profile, key in (("cheap", "k3"), (DEFAULT, "k1")):
        result = runner.invoke(
            cli,
            ["--agent", "router", "strategies", "edit", profile, "--remove-key", key],
        )
        assert result.exit_code == 0, result.output
    assert writes(router) == [_detach("k3"), _detach("k1")]
    assert router["profiles"][0]["assigned_api_key_ids"] == ["k2"]


def test_edit_dry_run_lists_requests_without_sending(router):
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "strategies",
            "edit",
            "Cheap",
            "--no-cost-efficient",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["data"] == [
        {
            "method": "PATCH",
            "path": f"/client/routing-profiles/{CHEAP}",
            "body": {"cost_efficient_routing_enabled": False},
        }
    ]
    assert writes(router) == []


def test_delete_releases_keys_and_requires_confirmation(router):
    runner = CliRunner()
    unconfirmed = runner.invoke(
        cli, ["--no-input", "router", "strategies", "delete", "Cheap"]
    )
    assert unconfirmed.exit_code != 0 and "--yes" in unconfirmed.output
    result = runner.invoke(
        cli, ["--agent", "router", "strategies", "delete", "Cheap", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert writes(router) == [("DELETE", f"/client/routing-profiles/{CHEAP}", None)]


def test_accounts_without_strategies_get_a_friendly_message(router):
    router["unavailable"] = True
    result = CliRunner().invoke(
        cli, ["--human", "router", "strategies", "list", "--account"]
    )
    assert result.exit_code != 0
    assert str(result.exception) == (
        "Routing profiles aren't available for your Router account yet."
    )


def test_human_list_shows_strategy_summary(router):
    result = CliRunner().invoke(
        cli, ["--human", "router", "strategies", "list", "--account"]
    )
    assert result.exit_code == 0, result.output
    assert "2 strategies" in result.output
    assert "Account default (default)" in result.output
    assert "Cost-efficient routing, Jev Auto Routing" in result.output


class _Answer:
    def __init__(self, value):
        self.value = value

    def ask(self):
        return self.value


def test_interactive_editor_requires_explicit_save_and_guards_unsaved_changes(
    router, monkeypatch
):
    prompts = []
    selects = iter(
        [
            CHEAP,  # choose the Cheap strategy
            "cost_efficient_routing_enabled",  # toggle it off (unsaved)
            router_profiles._BACK,  # try to leave: asked to discard
            router_profiles._SAVE,  # stay; explicitly save
            router_profiles._BACK,  # leave the strategy list
        ]
    )

    def select(message, choices, **kwargs):
        prompts.append(
            (
                message,
                {
                    getattr(c, "value", None): getattr(c, "disabled", None)
                    for c in choices
                },
            )
        )
        return _Answer(next(selects))

    confirms = iter([False])  # don't discard
    monkeypatch.setattr(router_profiles, "_interactive_keys", lambda _ctx: True)
    monkeypatch.setattr(router_profiles.questionary, "select", select)
    monkeypatch.setattr(
        router_profiles.questionary, "confirm", lambda *a, **k: _Answer(next(confirms))
    )
    result = CliRunner().invoke(cli, ["--human", "router", "strategies", "--account"])
    assert result.exit_code == 0, result.output
    editor = [options for message, options in prompts if message == "Edit Cheap"]
    assert editor[0][router_profiles._SAVE] == "No changes yet"
    assert editor[1][router_profiles._SAVE] is None
    assert writes(router) == [
        (
            "PATCH",
            f"/client/routing-profiles/{CHEAP}",
            {"cost_efficient_routing_enabled": False},
        ),
    ]
    assert "Saved Cheap." in result.output


def test_interactive_back_discards_when_confirmed(router, monkeypatch):
    selects = iter(
        [
            CHEAP,
            "switchyard_routing_enabled",
            router_profiles._BACK,
            router_profiles._BACK,
        ]
    )
    monkeypatch.setattr(router_profiles, "_interactive_keys", lambda _ctx: True)
    monkeypatch.setattr(
        router_profiles.questionary, "select", lambda *a, **k: _Answer(next(selects))
    )
    monkeypatch.setattr(
        router_profiles.questionary, "confirm", lambda *a, **k: _Answer(True)
    )
    result = CliRunner().invoke(cli, ["--human", "router", "strategies", "--account"])
    assert result.exit_code == 0, result.output
    assert next(selects, None) is None  # every prompt was consumed
    assert writes(router) == []


def test_strategies_keep_api_key_toggles_when_not_signed_in(router, monkeypatch):
    monkeypatch.setattr(
        RouterUserClient, "status", lambda self: {"authenticated": False}
    )
    seen = []
    monkeypatch.setattr(
        "ramp_cli.commands.router._resolve_strategy_api_key",
        lambda ctx, api_key, fmt: seen.append(api_key) or "rk-test",
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router._strategy_settings_request",
        lambda key, changes=None, base_url=None: {"allow_flex_tier_default": True},
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router._print_strategy_settings",
        lambda fmt, payload: seen.append(payload),
    )
    result = CliRunner().invoke(cli, ["--agent", "router", "strategies", "list"])
    assert result.exit_code == 0, result.output
    assert seen == [None, {"allow_flex_tier_default": True}]
    assert router["calls"] == []


def test_explicit_api_key_uses_key_toggles_even_when_signed_in(router, monkeypatch):
    monkeypatch.setattr(
        "ramp_cli.commands.router._resolve_strategy_api_key",
        lambda ctx, api_key, fmt: api_key,
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router._strategy_settings_request",
        lambda key, changes=None, base_url=None: {"key": key},
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router._print_strategy_settings",
        lambda fmt, payload: print(json.dumps(payload)),
    )
    result = CliRunner().invoke(
        cli, ["--agent", "router", "strategies", "list", "--api-key", "rk-explicit"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"key": "rk-explicit"}
    assert router["calls"] == []


@pytest.mark.parametrize("mode", [["--agent"], ["--output", "json"]])
@pytest.mark.parametrize("subcommand", [[], ["list"]])
def test_machine_strategy_contract_does_not_change_after_login(
    router, monkeypatch, mode, subcommand
):
    logged_in = False
    monkeypatch.setattr(
        RouterUserClient, "status", lambda self: {"authenticated": logged_in}
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router._resolve_strategy_api_key",
        lambda *_a: "stored-key",
    )
    monkeypatch.setattr(
        "ramp_cli.commands.router._strategy_settings_request",
        lambda *_a, **_kw: {
            "allow_flex_tier_default": True,
            "switchyard_routing_enabled": False,
        },
    )
    args = [*mode, "router", "strategies", *subcommand]
    before = CliRunner().invoke(cli, args)
    logged_in = True
    after = CliRunner().invoke(cli, args)
    assert before.exit_code == after.exit_code == 0, (before.output, after.output)
    assert json.loads(before.output) == json.loads(after.output)
    assert "strategies" in json.loads(after.output)["data"][0]
    assert router["calls"] == []


@pytest.mark.parametrize(
    "args", [["--account"], ["--account", "list"], ["list", "--account"]]
)
def test_machine_profiles_require_explicit_account_mode(router, args):
    result = CliRunner().invoke(cli, ["--agent", "router", "strategies", *args])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["data"] == _profiles()


@pytest.mark.parametrize(
    "args",
    [
        ["--account", "--api-key", "key"],
        ["--account", "list", "--api-key", "key"],
        ["--api-key", "key", "list", "--account"],
        ["list", "--account", "--api-key", "key"],
    ],
)
def test_account_and_api_key_modes_are_mutually_exclusive(router, args):
    result = CliRunner().invoke(cli, ["--agent", "router", "strategies", *args])
    assert result.exit_code == 2, result.output
    assert "--account cannot be combined with --api-key" in result.output
    assert router["calls"] == []


def test_account_mode_cannot_silently_enable_stored_key_settings(router):
    result = CliRunner().invoke(
        cli,
        [
            "--agent",
            "router",
            "strategies",
            "--account",
            "enable",
            "cost-efficient-routing",
        ],
    )
    assert result.exit_code == 2, result.output
    assert "use strategies edit" in result.output
    assert router["calls"] == []


def test_unreachable_router_names_the_url(monkeypatch):
    client = RouterUserClient.__new__(RouterUserClient)
    client.origin = "http://localhost:3080"

    def boom(*args, **kwargs):
        raise httpx.ConnectError("refused")

    monkeypatch.setattr(RouterUserClient, "_send", boom)
    with pytest.raises(
        RampCLIError, match="Can't reach Router at http://localhost:3080"
    ):
        client.get("/client/api-keys")


def test_account_flag_gives_signed_out_terminal_user_account_strategies(
    router, monkeypatch
):
    monkeypatch.setattr(
        RouterUserClient, "status", lambda self: {"authenticated": False}
    )
    real_client = router_profiles._client

    def terminal_client(ctx, ui_url=None):
        client = real_client(ctx, ui_url)
        client.interactive = True
        return client

    monkeypatch.setattr(router_profiles, "_client", terminal_client)
    monkeypatch.setattr(
        "ramp_cli.commands.router._resolve_strategy_api_key",
        lambda *_a: pytest.fail("stored-key strategies must not run"),
    )
    monkeypatch.setattr(router_profiles, "_interactive_keys", lambda _ctx: False)
    result = CliRunner().invoke(cli, ["--human", "router", "strategies", "--account"])
    assert result.exit_code == 0, result.output
    assert ("GET", "/client/routing-profiles", None) in router["calls"]
    assert "2 strategies" in result.output


def _edit(*args):
    return CliRunner().invoke(
        cli, ["--agent", "router", "strategies", "edit", CHEAP, *args]
    )
