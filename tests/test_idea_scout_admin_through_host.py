"""The admin app behind the real plugin host, as an admin who is not a founder.

The admin app's reads of the plugin's own tables go back through the host, which
applies the founder group to any table rule that names no role. Only Cognito and
Core are replaced: the fake Core applies the manifest's ``required_role`` as
Core does (any one of the listed roles).
"""

from __future__ import annotations

import functools
import json
import shutil
from typing import Any

import httpx
import pytest
from biffo_plugin_sdk import ForwardedUser
from plugin_host.app import build_plugin_host
from plugin_host.mount import GateError

from idea_scout import admin_app
from idea_scout.definitions import ALL_AGENT_NAMES, CURATED_MODELS
from idea_scout.manifest import MANIFEST_PATH

_ROLES = {"admin-token": ["admin"], "founder-token": ["founder"], "other-token": []}
_PUBLIC = "/api/v1/plugins"


def _authorize(token: str, required_group: str) -> None:
    if required_group not in _ROLES[token]:
        raise GateError(403, f"This surface requires the '{required_group}' group.")


def _allows(token: str, table_name: str, operation: str) -> bool:
    manifest = json.loads(MANIFEST_PATH.read_text())
    table = next(t for t in manifest["tables"] if t["name"] == table_name)
    required = table["permissions"][operation]["required_role"]
    return not required or bool(set(required) & set(_ROLES[token]))


async def _send_to_core(
    *, method: str, path: str, body: bytes | None, user_token: str
) -> tuple[int, bytes, str]:
    manifest = json.loads(MANIFEST_PATH.read_text())
    route_path = path.removeprefix("/api/v1/internal/plugins/idea-scout")
    for route in manifest["api_routes"]:
        template = route["path"].split("/{")[0]
        is_item = "{" in route["path"]
        matched = route_path.rpartition("/")[0] if is_item else route_path
        if route["method"] == method and matched == template:
            if not _allows(user_token, route["table"], route["operation"]):
                return 403, b'{"detail": "no role"}', "application/json"
            break
    else:
        return 404, b'{"detail": "Not found"}', "application/json"
    rows = [
        {"id": f"row-{i}", "active": True, "is_default": i == 0, **model}
        for i, model in enumerate(CURATED_MODELS)
    ]
    payload = json.loads(body) if body else rows if method == "GET" else {}
    return 200, json.dumps(payload).encode(), "application/json"


@pytest.fixture
def host(tmp_path, monkeypatch) -> Any:
    plugin_dir = tmp_path / "idea-scout"
    (plugin_dir / "web" / "dist").mkdir(parents=True)
    shutil.copy(MANIFEST_PATH, plugin_dir / "biffo.plugin.json")
    host = build_plugin_host(str(tmp_path), authorize=_authorize, send_to_core=_send_to_core)

    monkeypatch.setitem(
        admin_app.app.dependency_overrides,
        admin_app.require_admin,
        lambda: ForwardedUser(sub="a", groups=["admin"], token="admin-token"),
    )

    async def no_refresh() -> None:
        return None

    monkeypatch.setattr(admin_app, "_refresh_ranking_definition", no_refresh)

    real_client = httpx.AsyncClient
    via_host = real_client(transport=httpx.ASGITransport(app=host), base_url="http://host")

    async def core(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith(f"{_PUBLIC}/"):
            # The API gateway sends all of /api/v1/plugins/* back to the host.
            return await via_host.request(
                request.method,
                path.removeprefix(_PUBLIC),
                content=request.content,
                headers={"Authorization": request.headers["authorization"]},
            )
        if request.method == "GET":
            return httpx.Response(200, json=[{"agent_key": n} for n in ALL_AGENT_NAMES])
        return httpx.Response(200, json=json.loads(request.content))

    monkeypatch.setattr(admin_app, "_CORE_API_URL", "http://core.test")
    monkeypatch.setattr(
        admin_app.httpx,
        "AsyncClient",
        functools.partial(real_client, transport=httpx.MockTransport(core)),
    )
    return via_host


async def _call(host: Any, method: str, path: str, token: str, **kwargs: Any) -> httpx.Response:
    return await host.request(
        method, f"/idea-scout{path}", headers={"Authorization": f"Bearer {token}"}, **kwargs
    )


async def test_an_admin_who_is_not_a_founder_can_read_and_set_the_model(host):
    got = await _call(host, "GET", "/admin/model", "admin-token")
    assert got.status_code == 200, got.text
    assert got.json()["options"]

    model_id = got.json()["options"][-1]["model_id"]
    put = await _call(host, "PUT", "/admin/model", "admin-token", json={"model_id": model_id})
    assert put.status_code == 200, put.text


@pytest.mark.parametrize("path", ["/build-types", "/business-models", "/idea_scout_model_catalog"])
@pytest.mark.parametrize(
    ("token", "status"), [("admin-token", 200), ("founder-token", 200), ("other-token", 403)]
)
async def test_table_reads_admit_admins_and_founders_only(host, path, token, status):
    got = await _call(host, "GET", path, token)
    assert got.status_code == status, got.text
