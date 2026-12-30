"""The reconcile is reported to the plugin host only when every step succeeded.

The host answers ``reconcile.status_url`` with the new sha only after
``report_reconciled()``, so "not reported" here means the sha does not advance.
"""

from __future__ import annotations

import json
from typing import Any
from urllib.parse import urlsplit

import pytest
from biffo_plugin_sdk import acting_as_plugin, reconcile
from biffo_plugin_sdk.plugin import load_manifest
from test_idea_scout_startup_service_routes import _CATALOG, _CONFIG, _Core, _start

from idea_scout import admin_app, app
from idea_scout import fan_in_workflow as fw
from idea_scout.definitions import ALL_AGENT_NAMES, SYNTHESIS_AGENT_NAME
from idea_scout.manifest import MANIFEST_PATH

_PLUGIN = "idea-scout"
_SYNTHESIS = f"{_CONFIG}/{SYNTHESIS_AGENT_NAME}"

# (method, path) -> the body field that must be present for it to fail (None: any).
_STEPS: dict[str, tuple[tuple[str, str], str | None]] = {
    "agent-config-seed": (("POST", f"{_CONFIG}/seed"), None),
    "catalog-read": (("GET", _CATALOG), None),
    "catalog-create": (("POST", _CATALOG), None),
    "catalog-update": (("PUT", f"{_CATALOG}/row-1"), None),
    "agent-model": (("PUT", _SYNTHESIS), "model"),
    "agent-prompt": (("PUT", _SYNTHESIS), "system_prompt"),
    "fan-in-workflow": (("POST", fw.WORKFLOWS_PATH), None),
}


@pytest.fixture(autouse=True)
def _acting_as_plugin(monkeypatch):
    """What the shared host binds around a plugin's startup."""
    monkeypatch.setattr(reconcile, "_reported", set())
    token = acting_as_plugin.set(_PLUGIN)
    yield
    acting_as_plugin.reset(token)


def _core_needing_every_step() -> _Core:
    core = _Core()
    assert ALL_AGENT_NAMES[0] not in core.agents  # so the seed route is used
    return core


@pytest.mark.parametrize("module", [app, admin_app], ids=["user-app", "admin-app"])
def test_full_success_is_reported(module: Any, monkeypatch):
    core = _core_needing_every_step()

    _start(module, core, monkeypatch)

    assert core.refused == []
    assert reconcile.has_reported_reconciled(_PLUGIN)


@pytest.mark.parametrize("module", [app, admin_app], ids=["user-app", "admin-app"])
@pytest.mark.parametrize("step", _STEPS)
def test_a_failed_step_is_not_reported(module: Any, step: str, monkeypatch):
    core = _core_needing_every_step()
    call, field = _STEPS[step]
    core.fail[call] = field

    _start(module, core, monkeypatch)

    assert (*call, 500) in core.refused
    assert not reconcile.has_reported_reconciled(_PLUGIN)


@pytest.mark.parametrize("step", ["catalog-read", "fan-in-workflow"])
def test_a_timed_out_step_is_not_reported(step: str, monkeypatch):
    core = _core_needing_every_step()
    core.time_out.add(_STEPS[step][0])

    _start(app, core, monkeypatch)

    assert not reconcile.has_reported_reconciled(_PLUGIN)


def test_manifest_declares_an_absolute_status_url_on_the_host_route():
    manifest = load_manifest(MANIFEST_PATH)
    url = urlsplit(json.loads(MANIFEST_PATH.read_text())["reconcile"]["status_url"])

    assert manifest.reconcile is not None
    assert url.scheme == "https" and url.netloc
    assert url.path == f"/api/v1/plugins/{manifest.name}/reconcile-status"
