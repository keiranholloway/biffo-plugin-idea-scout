"""Startup with no user token, against a Core that serves only what the template
serves a plugin's service principal.

The real ``CoreTransport`` signs and sends every request; only the network is
replaced. The catalog routes exist only for the operations this repo's manifest
grants under ``plugin_service_access``, as in Core's
``routing/plugin_service_router.py``. The agent-row and workflow routes follow
``routers/internal_plugin_config.py`` and ``internal_plugin_workflows.py``.
Everything else is refused and recorded.
"""

from __future__ import annotations

import asyncio
import copy
import functools
import json
import logging
from typing import Any

import httpx
import pytest
from botocore.credentials import Credentials

from idea_scout import admin_app, app
from idea_scout import fan_in_workflow as fw
from idea_scout.definitions import (
    ALL_AGENT_NAMES,
    CURATED_MODELS,
    DEFAULT_INSTRUCTIONS,
    DEFAULT_SELECTED_MODEL,
    LEGACY_SYNTHESIS_PROMPT_MARKER,
    PRD_WRITER_AGENT_NAME,
    SYNTHESIS_AGENT_NAME,
    effective_model,
    seed_config_payloads,
)
from idea_scout.manifest import MANIFEST_PATH
from idea_scout.transport import CoreTransport

_TABLE = "idea_scout_model_catalog"
_CATALOG = f"/api/v1/internal/plugins/me/tables/{_TABLE}"
_CONFIG = "/api/v1/internal/plugins/me/config"
_STALE_MODEL = "moonshotai/kimi-k3:online"


def _catalog_manifest() -> dict[str, Any]:
    manifest = json.loads(MANIFEST_PATH.read_text())
    return next(t for t in manifest["tables"] if t["name"] == _TABLE)


class _Core:
    """Core's state and the service-principal routes over it. ``changes`` counts
    writes that altered something; ``requests`` records every request, ``seeded``
    every agent key sent to the seed route, and ``refused`` every rejected
    request. ``fail`` makes a ``(method, path)`` answer 500, optionally only when
    the body carries a given field; ``time_out`` makes one raise ``ReadTimeout``."""

    def __init__(self, *, retired_rows: int = 0) -> None:
        table = _catalog_manifest()
        self.granted = set(table.get("plugin_service_access", {}).get("operations", []))
        self.columns = {c["name"] for c in table["columns"]}
        self.changes = 0
        self.requests: list[tuple[str, str]] = []
        self.seeded: list[str] = []
        self.refused: list[tuple[str, str, int]] = []
        self.fail: dict[tuple[str, str], str | None] = {}
        self.time_out: set[tuple[str, str]] = set()

        # Oldest first. Core lists newest first, so retired rows added after the
        # curated one push it off the first page.
        self.catalog: list[dict[str, Any]] = []
        self._add_row(model_id=CURATED_MODELS[0]["model_id"], label="Kept", active=True)
        self._add_row(model_id=_STALE_MODEL, label="Kimi", active=True, is_default=True)
        for i in range(retired_rows):
            self._add_row(model_id=f"retired/{i}", label=f"Retired {i}", active=False)

        self.agents: dict[str, dict[str, Any]] = {
            p["agent_key"]: {**p, "model": _STALE_MODEL} for p in seed_config_payloads()
        }
        self.agents[SYNTHESIS_AGENT_NAME]["system_prompt"] = (
            f"Rank the ideas, each {LEGACY_SYNTHESIS_PROMPT_MARKER}."
        )
        del self.agents[ALL_AGENT_NAMES[0]]
        self.agents[PRD_WRITER_AGENT_NAME]["active"] = False

        self.workflows: dict[str, dict[str, Any]] = {
            fw.DEFINITION_KEY: {
                **fw.definition(),
                "action_config": {"agent_name": SYNTHESIS_AGENT_NAME, "timeout_seconds": 240},
            }
        }

    def _add_row(self, **fields: Any) -> dict[str, Any]:
        row = {
            "id": f"row-{len(self.catalog)}",
            "tenant_id": "default",
            "created_at": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
            "is_default": False,
            "web_capable": None,
            **fields,
        }
        self.catalog.append(row)
        return row

    def agent_reads(self) -> list[str]:
        return [p for m, p in self.requests if m == "GET" and p.startswith(f"{_CONFIG}/")]

    def snapshot(self) -> tuple[Any, ...]:
        return copy.deepcopy((self.catalog, self.agents, self.workflows))

    def handle(self, request: httpx.Request) -> httpx.Response:
        method, path = request.method, request.url.path
        assert request.headers["authorization"].startswith("AWS4-HMAC-SHA256 ")
        assert not request.headers.get("x-biffo-user-token"), "startup has no user"
        body = json.loads(request.content) if request.content else None
        self.requests.append((method, path))
        if (method, path) in self.time_out:
            raise httpx.ReadTimeout("", request=request)
        field = self.fail.get((method, path), "")
        if (method, path) in self.fail and (field is None or field in (body or {})):
            status, payload = 500, {"detail": "boom"}
        else:
            status, payload = self._route(method, path, dict(request.url.params), body)
        # An absent agent row is a normal 404 on the by-role PUT.
        if status >= 400 and not (
            status == 404 and method == "PUT" and path.startswith(f"{_CONFIG}/")
        ):
            self.refused.append((method, path, status))
        return httpx.Response(status, json=payload)

    def _route(self, method: str, path: str, params: dict[str, str], body: Any) -> tuple[int, Any]:
        if path == _CATALOG:
            if method == "GET" and "list" in self.granted:
                return self._list(params)
            if method == "POST" and "create" in self.granted:
                return self._create(body)
        elif path.startswith(f"{_CATALOG}/"):
            if method in ("PUT", "PATCH") and "update" in self.granted:
                return self._update(path.removeprefix(f"{_CATALOG}/"), body)
        elif path == f"{_CONFIG}/seed" and method == "POST":
            return self._seed(body)
        elif path.startswith(f"{_CONFIG}/"):
            key = path.removeprefix(f"{_CONFIG}/")
            row = self.agents.get(key)
            if method == "GET":
                if row is None or not row["active"]:
                    return 404, {"detail": "Not found"}
                return 200, dict(row)
            if method == "PUT":
                return self._update_agent(row, body)
        elif path == fw.WORKFLOWS_PATH and method == "POST":
            return self._seed_workflows(body)
        elif path.startswith("/api/v1/internal/plugins/idea-scout/"):
            return 401, {"detail": "Authentication required"}
        return 404, {"detail": "Not found"}

    def _list(self, params: dict[str, str]) -> tuple[int, Any]:
        if set(params) - {"limit", "offset"}:
            return 400, {"detail": "Unsupported query parameter(s)"}
        limit, offset = int(params.get("limit", 50)), int(params.get("offset", 0))
        if not 1 <= limit <= 200:
            return 400, {"detail": "limit must be between 1 and 200"}
        return 200, [dict(r) for r in self.catalog[::-1][offset : offset + limit]]

    def _create(self, body: dict[str, Any]) -> tuple[int, Any]:
        if set(body) - self.columns:
            return 422, {"detail": "Unwritable or unknown field(s)"}
        if any(r["model_id"] == body["model_id"] for r in self.catalog):
            return 400, {"detail": "That value conflicts with an existing record."}
        self.changes += 1
        return 201, dict(self._add_row(**body))

    def _update(self, row_id: str, body: dict[str, Any]) -> tuple[int, Any]:
        if set(body) - self.columns:
            return 422, {"detail": "Unwritable or unknown field(s)"}
        row = next((r for r in self.catalog if r["id"] == row_id), None)
        if row is None:
            return 404, {"detail": "Not found"}
        if any(row.get(k) != v for k, v in body.items()):
            self.changes += 1
            row.update(body)
        return 200, dict(row)

    def _seed(self, definitions: list[dict[str, Any]]) -> tuple[int, Any]:
        results = []
        self.seeded.extend(d["agent_key"] for d in definitions)
        for d in definitions:
            created = d["agent_key"] not in self.agents
            if created:
                self.changes += 1
                self.agents[d["agent_key"]] = dict(d)
            results.append({"role": d["role"], "created": created})
        return 200, results

    def _update_agent(self, row: dict[str, Any] | None, body: dict[str, Any]) -> tuple[int, Any]:
        wanted = {k: body[k] for k in ("model", "system_prompt") if body.get(k) is not None}
        if not wanted:
            return 422, {"detail": "Provide model, system_prompt, or both."}
        if row is None:
            return 404, {"detail": "Not found"}
        if any(row[k] != v for k, v in wanted.items()):
            self.changes += 1
            row.update(wanted)
        return 200, dict(row)

    def _seed_workflows(self, definitions: list[dict[str, Any]]) -> tuple[int, Any]:
        results = []
        for d in definitions:
            key = d["definition_key"]
            created = key not in self.workflows
            if self.workflows.get(key) != d:
                self.changes += 1
                self.workflows[key] = d
            results.append({"definition_key": key, "definition_id": "w1", "created": created})
        return 200, results


def _start(module: Any, core: _Core, monkeypatch: pytest.MonkeyPatch) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(core.handle))
    monkeypatch.setattr(
        module,
        "CoreTransport",
        functools.partial(
            CoreTransport,
            base_url="https://core.test",
            region="eu-west-1",
            credentials=Credentials("AKIDEXAMPLE", "secret"),
            client=client,
        ),
    )
    asyncio.run(module._seed_agent_config())


@pytest.mark.parametrize("module", [app, admin_app], ids=["user-app", "admin-app"])
@pytest.mark.parametrize("retired_rows", [0, 205], ids=["one-page", "two-pages"])
def test_startup_with_no_user_brings_stale_state_current_and_is_then_a_noop(
    module, retired_rows, monkeypatch, caplog
):
    core = _Core(retired_rows=retired_rows)

    with caplog.at_level(logging.WARNING):
        _start(module, core, monkeypatch)

    assert core.refused == []
    assert "Failed to" not in caplog.text
    assert core.agent_reads() == []
    # Only the missing row goes to the seed route; the inactive one does not.
    assert core.seeded == [ALL_AGENT_NAMES[0]]

    # Catalog: every curated model once, the legacy row off, one default.
    ids = [r["model_id"] for r in core.catalog]
    assert all(ids.count(m["model_id"]) == 1 for m in CURATED_MODELS)
    legacy = next(r for r in core.catalog if r["model_id"] == _STALE_MODEL)
    assert (legacy["active"], legacy["is_default"]) == (False, False)
    assert [r["model_id"] for r in core.catalog if r["is_default"]] == [DEFAULT_SELECTED_MODEL]

    # Agent rows, including the one that was absent and the inactive one.
    assert {k: v["model"] for k, v in core.agents.items()} == {
        n: effective_model(DEFAULT_SELECTED_MODEL, n) for n in ALL_AGENT_NAMES
    }
    assert core.agents[PRD_WRITER_AGENT_NAME]["active"] is False
    assert (
        core.agents[SYNTHESIS_AGENT_NAME]["system_prompt"]
        == DEFAULT_INSTRUCTIONS[SYNTHESIS_AGENT_NAME]
    )

    # Fan-in definition: current, with nothing pinned over the repaired row.
    assert core.workflows == {fw.DEFINITION_KEY: fw.definition()}

    # WARNING or above, because the deployed plugin host drops INFO.
    recorded = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    reconciled = f"Reconciled agent models to {DEFAULT_SELECTED_MODEL}"
    assert reconciled in recorded
    assert any(m.startswith("Fan-in workflow definition: ") for m in recorded)

    before, changes = core.snapshot(), core.changes
    core.seeded.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        _start(module, core, monkeypatch)

    assert core.refused == []
    assert core.agent_reads() == []
    assert core.seeded == []
    assert (core.snapshot(), core.changes) == (before, changes)
    assert reconciled in caplog.text
    assert "Fan-in workflow definition: " in caplog.text


def test_an_inactive_synthesis_row_still_has_its_stale_prompt_replaced(monkeypatch, caplog):
    core = _Core()
    core.agents[SYNTHESIS_AGENT_NAME]["active"] = False

    _start(app, core, monkeypatch)

    row = core.agents[SYNTHESIS_AGENT_NAME]
    assert row["system_prompt"] == DEFAULT_INSTRUCTIONS[SYNTHESIS_AGENT_NAME]
    assert row["active"] is False
    assert row["model"] == effective_model(DEFAULT_SELECTED_MODEL, SYNTHESIS_AGENT_NAME)
    assert core.agent_reads() == []
    assert SYNTHESIS_AGENT_NAME not in core.seeded
    assert core.workflows == {fw.DEFINITION_KEY: fw.definition()}
    assert core.refused == []
    assert "Failed to" not in caplog.text


def test_a_current_synthesis_row_with_a_stale_prompt_is_repaired_when_others_are_absent(
    monkeypatch,
):
    """Seeding an absent row must not drop the rows already read from the
    stale-prompt check."""
    core = _Core()
    core.agents[SYNTHESIS_AGENT_NAME]["model"] = DEFAULT_SELECTED_MODEL

    _start(app, core, monkeypatch)

    assert (
        core.agents[SYNTHESIS_AGENT_NAME]["system_prompt"]
        == DEFAULT_INSTRUCTIONS[SYNTHESIS_AGENT_NAME]
    )


def test_a_missing_synthesis_row_is_seeded_and_used_for_the_definition(monkeypatch, caplog):
    core = _Core()
    del core.agents[SYNTHESIS_AGENT_NAME]

    _start(app, core, monkeypatch)

    assert core.seeded == [ALL_AGENT_NAMES[0], SYNTHESIS_AGENT_NAME]
    assert core.agents[SYNTHESIS_AGENT_NAME]["model"] == effective_model(
        DEFAULT_SELECTED_MODEL, SYNTHESIS_AGENT_NAME
    )
    assert core.agent_reads() == []
    assert core.workflows == {fw.DEFINITION_KEY: fw.definition()}
    assert "Failed to" not in caplog.text


@pytest.mark.parametrize("module", [app, admin_app], ids=["user-app", "admin-app"])
def test_an_agent_step_failing_before_the_synthesis_row_reads_it_for_the_definition(
    module, monkeypatch, caplog
):
    core = _Core()
    core.fail[("GET", _CATALOG)] = None

    _start(module, core, monkeypatch)

    assert "Failed to reconcile agent models" in caplog.text
    assert core.agent_reads() == [f"{_CONFIG}/{SYNTHESIS_AGENT_NAME}"]
    # The unrepaired row is overridden by the definition.
    assert core.workflows == {
        fw.DEFINITION_KEY: fw.definition(fw.stale_row_overrides(core.agents[SYNTHESIS_AGENT_NAME]))
    }
    assert "instructions" in core.workflows[fw.DEFINITION_KEY]["action_config"]
    # A run cannot start without its row, so the missing one is still seeded.
    assert ALL_AGENT_NAMES[0] in core.agents


@pytest.mark.parametrize(
    ("failing_agent", "failing_field", "pinned"),
    [
        (PRD_WRITER_AGENT_NAME, "model", set()),
        (SYNTHESIS_AGENT_NAME, "system_prompt", {"instructions"}),
    ],
    ids=["later-agent", "prompt-repair"],
)
def test_an_agent_step_failing_after_the_synthesis_row_uses_the_written_row(
    failing_agent, failing_field, pinned, monkeypatch, caplog
):
    """The row is inactive, so reading it back would find nothing to override."""
    core = _Core()
    core.agents[SYNTHESIS_AGENT_NAME]["active"] = False
    core.fail[("PUT", f"{_CONFIG}/{failing_agent}")] = failing_field

    _start(app, core, monkeypatch)

    assert "Failed to reconcile agent models" in caplog.text
    assert core.agent_reads() == []
    config = core.workflows[fw.DEFINITION_KEY]["action_config"]
    assert {"instructions", "model"} & set(config) == pinned
    assert config["timeout_seconds"] == fw.SYNTHESIS_TIMEOUT_SECONDS


@pytest.mark.parametrize("module", [app, admin_app], ids=["user-app", "admin-app"])
def test_a_timeout_during_startup_still_runs_the_remaining_steps(module, monkeypatch, caplog):
    core = _Core()
    core.time_out.add(("PUT", f"{_CONFIG}/{ALL_AGENT_NAMES[0]}"))

    _start(module, core, monkeypatch)

    assert "Failed to reconcile agent models" in caplog.text
    assert "ReadTimeout" in caplog.text
    # The missing-row seed fallback ran.
    assert ALL_AGENT_NAMES[0] in core.agents
    config = core.workflows[fw.DEFINITION_KEY]["action_config"]
    assert config["timeout_seconds"] == fw.SYNTHESIS_TIMEOUT_SECONDS


def test_startup_completes_when_every_step_times_out(monkeypatch, caplog):
    core = _Core()
    core.time_out |= {
        ("GET", _CATALOG),
        ("POST", f"{_CONFIG}/seed"),
        ("GET", f"{_CONFIG}/{SYNTHESIS_AGENT_NAME}"),
    }

    _start(app, core, monkeypatch)

    assert "Failed to reconcile agent models" in caplog.text
    assert "Failed to seed agent config" in caplog.text
    assert "Failed to reconcile the fan-in workflow" in caplog.text
