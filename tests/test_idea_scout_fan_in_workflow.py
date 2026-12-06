"""Startup reconcile of the fan-in workflow and agent models: stale -> current,
second startup changes nothing."""

from __future__ import annotations

import asyncio
from typing import Any

from idea_scout import fan_in_workflow as fw
from idea_scout import model_selection as ms
from idea_scout.definitions import ALL_AGENT_NAMES, SYNTHESIS_AGENT_NAME, effective_model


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

    async def bad_workflow(request: object) -> str:
        calls.append("workflow")
        raise CoreHttpError("workflow down")

    class _Transport:
        request = None

    monkeypatch.setattr(startup_reconcile.model_selection, "reconcile", bad_models)
    monkeypatch.setattr(startup_reconcile.fan_in_workflow, "reconcile_workflow", bad_workflow)
    asyncio.run(startup_reconcile.reconcile_core_state(_Transport()))

    assert calls == ["models", "workflow"]
    assert "Failed to reconcile agent models" in caplog.text
    assert "Failed to reconcile the fan-in workflow" in caplog.text
