"""Startup reconcile of the fan-in workflow and agent models: stale -> current,
second startup changes nothing."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from idea_scout import fan_in_workflow as fw
from idea_scout import model_selection as ms
from idea_scout import startup_reconcile
from idea_scout.adapter import CoreHttpError
from idea_scout.definitions import (
    ALL_AGENT_NAMES,
    DEFAULT_SYNTHESIS_MODEL,
    LEGACY_SYNTHESIS_PROMPT_MARKER,
    SYNTHESIS_AGENT_NAME,
    SYNTHESIS_INSTRUCTIONS,
    effective_model,
)


class _Core:
    """In-memory Core: catalog, agent rows and workflow definitions."""

    def __init__(self) -> None:
        self.workflows: dict[str, dict[str, Any]] = {
            "idea-scout-fan-in": {
                "definition_key": "idea-scout-fan-in",
                "name": fw.WORKFLOW_NAME,
                "action_config": {"agent_name": SYNTHESIS_AGENT_NAME, "timeout_seconds": 240},
            }
        }
        self.writes = 0
        self.calls: list[tuple[str, str]] = []

    async def request(self, method: str, path: str, json: Any = None) -> Any:
        self.calls.append((method, path))
        assert (method, path) == ("POST", "/api/v1/internal/plugins/me/workflows/seed")
        out = []
        for d in json:
            key = d["definition_key"]
            old = self.workflows.get(key)
            if old != d:
                self.workflows[key] = dict(d)
                self.writes += 1
            out.append({"created": old is None, "updated": old is not None and old != d})
        return out


class _Backend:
    def __init__(self) -> None:
        self.catalog: list[dict[str, Any]] = [
            {
                "id": "c9",
                "model_id": "moonshotai/kimi-k3:online",
                "label": "k",
                "active": True,
                "is_default": True,
            }
        ]
        self.agents: dict[str, str] = {n: "moonshotai/kimi-k3:online" for n in ALL_AGENT_NAMES}
        self.writes = 0

    async def list_catalog(self):
        return [dict(r) for r in self.catalog]

    async def create_catalog(self, row):
        self.writes += 1
        self.catalog.append({"id": f"n{len(self.catalog)}", "is_default": False, **row})

    async def update_catalog(self, row_id, fields):
        self.writes += 1
        for r in self.catalog:
            if str(r["id"]) == row_id:
                r.update(fields)

    async def get_agent_models(self) -> dict[str, str | None]:
        return dict(self.agents)

    async def seed_agents(self, payloads):
        for p in payloads:
            self.writes += 1
            self.agents[p["agent_key"]] = p["model"]

    async def set_agent_model(self, agent_key, model):
        self.writes += 1
        self.agents[agent_key] = model

    async def get_agent_prompts(self):
        return {}

    async def set_agent_prompt(self, agent_key, prompt):
        self.writes += 1


def test_stale_definition_and_kimi_online_row_end_current_and_second_run_is_a_noop():
    core, backend = _Core(), _Backend()

    async def startup() -> str:
        base = await ms.reconcile(backend)
        await fw.reconcile_workflow(core.request)
        return base

    base = asyncio.run(startup())

    wf = core.workflows[fw.DEFINITION_KEY]
    assert wf == fw.definition()
    assert wf["action_config"]["timeout_seconds"] == fw.SYNTHESIS_TIMEOUT_SECONDS
    assert backend.agents == {n: effective_model(base, n) for n in ALL_AGENT_NAMES}
    assert not backend.agents[SYNTHESIS_AGENT_NAME].endswith(":online")

    before = (core.writes, backend.writes)
    asyncio.run(startup())
    assert (core.writes, backend.writes) == before


def test_missing_definition_is_created_once():
    core = _Core()
    core.workflows = {}
    assert asyncio.run(fw.reconcile_workflow(core.request)) == "created"
    assert asyncio.run(fw.reconcile_workflow(core.request)) == "unchanged"
    assert core.writes == 1


def test_core_reporting_no_per_row_detail_is_seeded():
    async def request(method: str, path: str, json: Any = None) -> Any:
        return []

    assert asyncio.run(fw.reconcile_workflow(request)) == "seeded"

    async def non_dict(method: str, path: str, json: Any = None) -> Any:
        return ["ok"]

    assert asyncio.run(fw.reconcile_workflow(non_dict)) == "seeded"


def test_ranking_timeout_is_well_under_the_old_240s_hard_stop():
    assert fw.definition()["action_config"]["timeout_seconds"] <= 150


def test_both_ingress_apps_reconcile_core_state_at_startup(monkeypatch):
    """Whichever app the host boots must reconcile the workflow and models."""
    from idea_scout import admin_app, app, startup_reconcile

    class _Gateway:
        def __init__(self, *args: object, **kwargs: object) -> None: ...

        async def seed_own_config(self, *, config: object) -> list[dict[str, bool]]:
            return []

    for module in (app, admin_app):
        seen: list[object] = []

        async def fake(transport: object, _seen: list[object] = seen) -> None:
            _seen.append(transport)

        monkeypatch.setattr(module, "CoreTransport", lambda **kwargs: "T")
        monkeypatch.setattr(module, "CoreHttpGateway", _Gateway)
        monkeypatch.setattr(startup_reconcile, "reconcile_core_state", fake)
        asyncio.run(module._seed_agent_config())
        assert seen == ["T"], module.__name__


def test_startup_reconcile_logs_and_continues_when_a_step_fails(monkeypatch, caplog):
    """A model-selection failure must not stop the workflow step, and a workflow
    failure must be logged rather than raised."""
    from idea_scout import startup_reconcile
    from idea_scout.adapter import CoreHttpError

    calls: list[str] = []

    async def bad_models(backend: object) -> str:
        calls.append("models")
        raise CoreHttpError("models down")

    async def bad_workflow(request: object, overrides: object) -> str:
        calls.append("workflow")
        raise CoreHttpError("workflow down")

    class _Transport:
        async def request(self, method: str, path: str, json: Any = None) -> Any:
            return {"system_prompt": "p", "model": "a/one"}

    monkeypatch.setattr(startup_reconcile.model_selection, "reconcile", bad_models)
    monkeypatch.setattr(startup_reconcile.fan_in_workflow, "reconcile_workflow", bad_workflow)
    asyncio.run(startup_reconcile.reconcile_core_state(_Transport()))

    assert calls == ["models", "workflow"]
    assert "Failed to reconcile agent models" in caplog.text
    assert "Failed to reconcile the fan-in workflow" in caplog.text


class _DevCore:
    """A Core where the model reconcile fails: the catalog is 401, the agent row
    is readable but not writable, and the workflow seed upserts, reporting only
    ``created``."""

    def __init__(self, row: dict[str, str], *, row_status: int = 200) -> None:
        self.row = row
        self.row_status = row_status
        self.workflows: dict[str, dict[str, Any]] = {
            fw.DEFINITION_KEY: {"action_config": {"timeout_seconds": 240}}
        }

    async def request(self, method: str, path: str, json: Any = None, params: Any = None) -> Any:
        if path.endswith("idea_scout_model_catalog"):
            raise CoreHttpError(f"{method} {path} -> 401")
        if (method, path) == ("GET", f"/api/v1/internal/plugins/me/config/{SYNTHESIS_AGENT_NAME}"):
            if self.row_status != 200:
                raise CoreHttpError(f"{method} {path} -> {self.row_status}")
            return dict(self.row)
        assert (method, path) == ("POST", fw.WORKFLOWS_PATH)
        out = []
        for d in json:
            created = d["definition_key"] not in self.workflows
            self.workflows[d["definition_key"]] = d
            out.append({"definition_key": d["definition_key"], "created": created})
        return out

    def ranking_run(self) -> dict[str, Any]:
        """Core's precedence: the definition's value, else the agent row's."""
        config = self.workflows[fw.DEFINITION_KEY]["action_config"]
        return {
            "instructions": config.get("instructions") or self.row["system_prompt"],
            "model": config.get("model") or self.row["model"],
            "timeout_seconds": config["timeout_seconds"],
        }


_STALE_ROW = {
    "system_prompt": f"Rank the ideas, each {LEGACY_SYNTHESIS_PROMPT_MARKER}.",
    "model": "moonshotai/kimi-k3:online",
}


def test_ranking_runs_split_and_offline_when_the_stale_row_cannot_be_rewritten(caplog):
    core = _DevCore(_STALE_ROW)

    with caplog.at_level(logging.WARNING):
        asyncio.run(startup_reconcile.reconcile_core_state(core))

    assert core.ranking_run() == {
        "instructions": SYNTHESIS_INSTRUCTIONS,
        "model": DEFAULT_SYNTHESIS_MODEL,
        "timeout_seconds": fw.SYNTHESIS_TIMEOUT_SECONDS,
    }
    assert not core.ranking_run()["model"].endswith(":online")
    # WARNING, because the deployed host drops INFO.
    assert "Fan-in workflow definition: idea-scout-fan-in updated" in caplog.text
    assert "overriding the stored synthesis row's: instructions, model" in caplog.text

    before = dict(core.workflows)
    asyncio.run(startup_reconcile.reconcile_core_state(core))
    assert core.workflows == before


def test_a_healthy_row_is_not_overridden_so_admin_edits_stay_live():
    core = _DevCore({"system_prompt": "An admin's own ranking prompt.", "model": "a/one"})

    asyncio.run(startup_reconcile.reconcile_fan_in(core))

    config = core.workflows[fw.DEFINITION_KEY]["action_config"]
    assert "instructions" not in config
    assert "model" not in config


def test_each_stale_field_is_overridden_on_its_own():
    assert fw.stale_row_overrides({"system_prompt": "p", "model": "x/y:online"}) == {
        "model": DEFAULT_SYNTHESIS_MODEL
    }
    assert fw.stale_row_overrides({**_STALE_ROW, "model": "a/one"}) == {
        "instructions": SYNTHESIS_INSTRUCTIONS
    }
    assert fw.stale_row_overrides(None) == {}


def test_a_failed_row_read_writes_no_definition_and_is_logged(caplog):
    core = _DevCore(_STALE_ROW, row_status=500)
    before = dict(core.workflows)

    asyncio.run(startup_reconcile.reconcile_core_state(core))

    assert core.workflows == before
    assert "Failed to reconcile the fan-in workflow" in caplog.text


def test_successful_model_reconcile_is_logged_at_warning(monkeypatch, caplog):
    async def ok_models(backend: object) -> str:
        return "a/one"

    monkeypatch.setattr(startup_reconcile.model_selection, "reconcile", ok_models)

    with caplog.at_level(logging.WARNING):
        asyncio.run(startup_reconcile.reconcile_core_state(_DevCore(_STALE_ROW)))

    assert "Reconciled agent models to a/one" in caplog.text
