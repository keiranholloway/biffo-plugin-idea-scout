"""Idea Scout's admin-facing ASGI app (ADR-0021 ``admin_ingress``).

**This app serves the built admin UI and built-in configuration data.**

``idea_scout_build_types`` already declares its five CRUD routes in
``biffo.plugin.json``'s ``api_routes``, so **Core** generates them and the plugin
host forwards them (biffo-template#684), authorised by the table's own
admin-only permissions. The UI calls
``/api/v1/plugins/idea-scout/build-types`` directly — one hop.

``/builtin-agents`` is served from here because it returns static configuration
(DEFAULT_INSTRUCTIONS, built-in models) that the UI merges with stored rows to
show a complete view — which prompts are code-defined and which have been
promoted to the database. This pattern follows ideation's
``builtin_chat_agents()`` endpoint and is necessary for the "Store a copy to edit"
button to write the real prompt rather than a placeholder.

**Chat-agent CRUD is proxied through here again (#69), and the reasoning that
removed it was half right.** The previous version of this docstring said:

    The previous version of this file proxied CRUD routes through here with
    httpx [...] the host calls itself and then forwards to Core — three hops
    [...] We avoid that by calling Core's declared routes directly.

The cost is real, but it is the cost of the host calling *itself* through the
public path (biffo-template#652). Calling Core directly at ``BIFFO_CORE_API_URL``
is one hop, which is what ``_core_request`` below does and what ideation has
always done.

What "calling Core's declared routes directly" could not survive is the browser:
``/api/v1/admin/*`` **is not routed to Core at all** from ``dev.biffo.io``. The
CDN carries exactly one API behaviour, ``api/v1/plugins/*``; everything else
falls through to the portal origin, which answered those calls with its own HTML
shell and a 403. Build types work because they are declared ``api_routes`` under
``/api/v1/plugins/idea-scout/``; chat agents are Core admin routes and are not.
The portal's own admin pages dodge this by calling an absolute
``NEXT_PUBLIC_API_URL``, which a plugin SPA served from the CDN cannot do without
introducing cross-origin.

So the routes below are plugin-scoped — ``/api/v1/plugins/idea-scout/admin/…`` —
and forward to Core server-side **as the calling admin**, which is the shape
ideation has and the only one of the three that needs no infrastructure change.

Reinstated after biffo-plugin-idea-scout#22, which removed the previous
declaration because it promised a UI that did not exist. Both defects that issue
identified are fixed here: there is now a real ``web-admin/`` tree, and the
static path is resolved from ``BIFFO_PLUGINS_ROOT`` rather than from
``__file__``.
"""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
from biffo_plugin_sdk import ForwardedUser, require_group
from fastapi import Depends, FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from idea_scout import model_selection, startup_reconcile
from idea_scout.adapter import _OWN_MODEL_CATALOG, CoreHttpError
from idea_scout.definitions import (
    CANDIDATE_WRITER_AGENT_NAME,
    COMMUNITY_AGENT_NAME,
    COMPETITIVE_AGENT_NAME,
    DEFAULT_INSTRUCTIONS,
    DEFAULT_PRD_INTERVIEWER_MODEL,
    DEFAULT_PRD_WRITER_MODEL,
    DEFAULT_RESEARCH_MODEL,
    DEFAULT_SYNTHESIS_MODEL,
    NARRATIVE_AGENT_NAME,
    PRD_INTERVIEWER_AGENT_NAME,
    PRD_WRITER_AGENT_NAME,
    RESEARCH_AGENT_NAMES,
    SYNTHESIS_AGENT_NAME,
)
from idea_scout.transport import CoreTransport

require_admin = require_group("admin")

_CORE_API_URL = os.environ.get("BIFFO_CORE_API_URL", "")
_PLUGIN_NAME = "idea-scout"
_CHAT_AGENTS_BASE = f"/api/v1/admin/plugins/{_PLUGIN_NAME}/chat-agents"
# Core's own mount of the manifest-declared catalog reads, reached server-side as
# the calling admin (the same one-hop shape as the chat agents above).
_CATALOG_BASE = f"/api/v1/plugins/{_PLUGIN_NAME}/idea_scout_model_catalog"
# Core's admin-only list of every agent run in the tenant, whoever started it.
_AGENT_RUNS_BASE = "/api/v1/admin/agent-runs"
#: A scout's agents, in the order it runs them, so one that moves on to the next
#: stage while these are being read is still seen.
_SCOUT_AGENT_NAMES = (*RESEARCH_AGENT_NAMES, SYNTHESIS_AGENT_NAME, CANDIDATE_WRITER_AGENT_NAME)
#: Core's non-terminal run statuses, also in the order a run passes through them.
_ACTIVE_RUN_STATUSES = ("pending", "running")
_FINISHED_RUN_STATUSES = ("completed", "failed")
#: How long finished research may wait for its ranking run before the scout is
#: treated as abandoned, so that it cannot block model changes for good. Core
#: creates the ranking run within moments; past this the handoff has failed.
_RANKING_GRACE = timedelta(minutes=10)
#: The most time between the creation of two research runs of one chain: a single
#: ``start_run`` call requests them all, and Lambda ends a call after 15 minutes.
_CHAIN_START_SPAN = timedelta(minutes=15)
#: The largest page Core's agent-run list returns (newest first).
_AGENT_RUNS_PAGE = 200

#: How long to wait on Core. Explicit, and matching ideation's equivalent: a bare
#: ``httpx.AsyncClient()`` silently carries httpx's own 5s default that nobody
#: chose, and Core cold-starts in ~4.3s of init before it runs a line of handler,
#: so the unchosen default expires on exactly the requests that most need it
#: (biffo-template#652/#724).
_CORE_TIMEOUT_SECONDS = 30.0

#: The characters a path this app asks Core for may contain. Part of a path is a
#: caller's ``agent_key``, so ``?``, ``#`` and ``%`` are refused; ``_core_request``
#: also refuses a segment that starts with a dot (``..`` would climb to another
#: Core route). The router already keeps ``/`` out of a key. One character class
#: and one quantifier on purpose: nothing in it can backtrack polynomially.
_CORE_PATH = re.compile(r"[A-Za-z0-9_./-]+")

app = FastAPI(title="Idea Scout Admin", docs_url=None, redoc_url=None)


async def _core_request(
    method: str,
    path: str,
    *,
    admin: ForwardedUser,
    json: dict[str, Any] | None = None,
    params: dict[str, str] | None = None,
) -> Any:
    """Forward one call to Core, authenticated as the calling admin.

    **As the admin, not as this plugin's service principal.** Core's
    ``require_admin`` then authorises the real human on every one of these, so
    proxying adds a hop and no privilege: an operator who is not in the ``admin``
    group gets Core's own 403 back, unchanged.

    This is one hop (host → Core), not the three-hop self-call through the public
    path that cost biffo-template#652 — the URL is Core's own, taken from
    ``BIFFO_CORE_API_URL``.
    """
    if (
        not _CORE_PATH.fullmatch(path)
        or not path.startswith("/")
        or path.endswith("/")
        or "//" in path
        or "/." in path
    ):
        raise HTTPException(status_code=422, detail="Invalid agent key.")
    url = f"{_CORE_API_URL.rstrip('/')}{path}"
    try:
        async with httpx.AsyncClient(timeout=_CORE_TIMEOUT_SECONDS) as client:
            resp = await client.request(
                method,
                url,
                json=json,
                params=params,
                headers={"Authorization": f"Bearer {admin.token}"},
            )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502, detail=f"{method} {path} -> {type(exc).__name__}: {exc}"
        ) from exc
    if resp.status_code >= 400:
        # Carry Core's status AND body through. The panel renders the detail, and
        # a bare status is what made #69 unreadable: the UI could only say
        # "no agents stored" because nothing told it why the request failed.
        raise HTTPException(status_code=resp.status_code, detail=resp.text)
    return resp.json() if resp.content else None


@app.on_event("startup")
async def _seed_agent_config() -> None:
    """Bring Core's agent rows and fan-in workflow up to date.

    Missing rows are seeded and existing ones written without being read; a failed
    step is logged with Core's actual response and never stops the app starting.
    See ``startup_reconcile``.
    """
    await startup_reconcile.reconcile_core_state(CoreTransport(founder_token=""))


def _resolve_static_dir(plugins_root: str | None) -> Path:
    """Where the built ``web-admin/dist`` actually lands, in either context.

    The deployed plugin-host Lambda flattens this package's ``src/`` into its own
    task root (biffo-platform's ``deploy-app.yml``: ``cp -r "$plugin_dir"/src/.
    "$pkg/"``), so this file ends up at ``<task-root>/idea_scout/admin_app.py``
    — one directory shallower than in a source checkout
    (``<repo>/src/idea_scout/admin_app.py``). **A fixed relative parent count
    cannot resolve correctly in both shapes**, which is the second of the two
    defects in #22: the old code used
    ``Path(__file__).parent.parent.parent / "web-admin" / "dist"`` and would
    have 404'd even once the assets existed.

    ``BIFFO_PLUGINS_ROOT`` is the deployed anchor instead — already set on the
    Lambda for ``discover_plugins()``'s manifest scan, and the same deploy step
    copies this plugin's built output to ``services/idea-scout/web-admin/dist``
    beside the manifest.

    Falls back to the source-repo-relative path when the variable is unset —
    local dev, and this app's own tests.

    Ported from ideation's identical helper (biffo-template#627/#632). That fix
    existed for months before this copy received it; the guard in
    ``tests/test_idea_scout_manifest.py`` now fails if anyone reintroduces the
    ``__file__``-relative form.
    """
    if plugins_root:
        return Path(plugins_root) / "idea-scout" / "web-admin" / "dist"
    return Path(__file__).resolve().parent.parent.parent / "web-admin" / "dist"


def _admin_backend(admin: ForwardedUser) -> model_selection.ModelBackend:
    async def request(method: str, path: str, json: dict[str, Any] | None = None) -> Any:
        return await _core_request(method, path, admin=admin, json=json)

    async def write_catalog(method: str, path: str, json: dict[str, Any]) -> Any:
        # Core validates no model id, so it serves the catalog's create and update
        # to this plugin's service principal only. Core must first accept the
        # caller as an admin: the chat-agents list is admin-only.
        await request("GET", _CHAT_AGENTS_BASE)
        try:
            return await CoreTransport(founder_token="").request(method, path, json=json)
        except CoreHttpError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return model_selection.RequestBackend(
        request,
        catalog_path=_CATALOG_BASE,
        agents_path=_CHAT_AGENTS_BASE,
        catalog_write=write_catalog,
        catalog_write_path=_OWN_MODEL_CATALOG,
    )


def _catalog_error(exc: model_selection.ModelSelectionError) -> HTTPException:
    missing = isinstance(exc, model_selection.CatalogRowNotFoundError)
    return HTTPException(status_code=404 if missing else 422, detail=str(exc))


class CatalogEntryBody(BaseModel):
    model_id: str | None = None
    label: str | None = None
    active: bool | None = None
    is_default: bool | None = None
    web_capable: bool | None = None


@app.post("/model-catalog", status_code=201)
async def create_catalog_entry(
    body: CatalogEntryBody, admin: ForwardedUser = Depends(require_admin)
) -> None:
    fields = body.model_dump(exclude_none=True)
    if not fields.get("label"):
        raise HTTPException(status_code=422, detail="A label is required.")
    try:
        await model_selection.create_entry(_admin_backend(admin), fields)
    except model_selection.ModelSelectionError as exc:
        raise _catalog_error(exc) from exc


@app.put("/model-catalog/{row_id}", status_code=204)
async def update_catalog_entry(
    row_id: str, body: CatalogEntryBody, admin: ForwardedUser = Depends(require_admin)
) -> None:
    fields = body.model_dump(exclude_none=True)
    try:
        await model_selection.update_entry(_admin_backend(admin), row_id, fields)
    except model_selection.ModelSelectionError as exc:
        raise _catalog_error(exc) from exc


async def _refresh_ranking_definition() -> None:
    """Re-derive the fan-in definition after a write to the synthesis row.

    The definition may be overriding a stale row; without this the admin's write
    would not reach the ranking run until the next cold start.
    """
    try:
        await startup_reconcile.reconcile_fan_in(CoreTransport(founder_token=""))
    except CoreHttpError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"Saved, but the ranking workflow was not refreshed; save again. {exc}",
        ) from exc


class ModelSelectionBody(BaseModel):
    model_id: str


@app.get("/model")
async def get_model_selection(admin: ForwardedUser = Depends(require_admin)) -> Any:
    """The selected model, the selectable options, and each agent's effective
    model beside the model its stored row actually holds (drift)."""
    return await model_selection.describe(_admin_backend(admin))


async def _agent_runs(
    admin: ForwardedUser, agent_name: str, run_status: str | None = None
) -> list[dict[str, Any]]:
    """One agent's recent runs, newest first, without dry runs."""
    params = {"agent_name": agent_name, "limit": str(_AGENT_RUNS_PAGE)}
    if run_status is not None:
        params["status"] = run_status
    runs = await _core_request("GET", _AGENT_RUNS_BASE, admin=admin, params=params)
    return [run for run in runs if not run.get("dry_run")]


def _moment(timestamp: str | None) -> datetime | None:
    if not timestamp:
        return None
    moment = datetime.fromisoformat(timestamp)
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _is_since(timestamp: str | None, cutoff: datetime) -> bool:
    moment = _moment(timestamp)
    return moment is not None and moment >= cutoff


def _may_share_a_chain(created: datetime | None, others: list[datetime | None]) -> bool:
    """Whether a run was created close enough to a chain's runs to be one of them.

    An unknown creation time rules nothing out.
    """
    return any(
        created is None or other is None or abs(created - other) <= _CHAIN_START_SPAN
        for other in others
    )


async def _chain_of(admin: ForwardedUser, run: dict[str, Any]) -> str | None:
    """A run's ``causation_id``, which only Core's single-run read carries."""
    detail = await _core_request("GET", f"{_AGENT_RUNS_BASE}/{run['id']}", admin=admin)
    return detail.get("causation_id")


async def _awaiting_ranking(admin: ForwardedUser) -> bool:
    """Whether a scout's research has just finished and has no ranking run yet.

    A scout counts when all its research runs have finished, at least one
    successfully, the last of them within ``_RANKING_GRACE``, and no finished
    synthesis run shares its chain. A run that finished earlier is read only if
    it was created within ``_CHAIN_START_SPAN`` of a chain still missing its agent.
    """
    cutoff = datetime.now(UTC) - _RANKING_GRACE
    recent: list[tuple[str, str, dict[str, Any]]] = []
    older: list[tuple[str, str, dict[str, Any]]] = []
    for agent_name in RESEARCH_AGENT_NAMES:
        for run_status in _FINISHED_RUN_STATUSES:
            for run in await _agent_runs(admin, agent_name, run_status):
                group = recent if _is_since(run.get("completed_at"), cutoff) else older
                group.append((agent_name, run_status, run))
    older.sort(key=lambda item: item[2].get("created_at") or "", reverse=True)
    agents: dict[str, set[str]] = {}
    succeeded: set[str] = set()
    created: dict[str, list[datetime | None]] = {}
    # The recent runs name the chains that count; older runs only complete them.
    for is_recent, group in ((True, recent), (False, older)):
        for agent_name, run_status, run in group:
            started = _moment(run.get("created_at"))
            # Each chain read is a call to Core: skip runs no chain can be missing.
            if not is_recent and not any(
                agent_name not in names and _may_share_a_chain(started, created[chain])
                for chain, names in agents.items()
            ):
                continue
            chain = await _chain_of(admin, run)
            if chain is None or not (is_recent or chain in agents):
                continue
            agents.setdefault(chain, set()).add(agent_name)
            if is_recent:
                created.setdefault(chain, []).append(started)
            if run_status == "completed":
                succeeded.add(chain)
    unranked = {c for c in succeeded if len(agents[c]) == len(RESEARCH_AGENT_NAMES)}
    if not unranked:
        return False
    for run in await _agent_runs(admin, SYNTHESIS_AGENT_NAME):
        # A still-active ranking run does not release its chain: it may have been
        # created after the active-run reads.
        if run["status"] in _ACTIVE_RUN_STATUSES:
            continue
        if _is_since(run.get("created_at"), cutoff):
            unranked.discard(await _chain_of(admin, run))
    return bool(unranked)


async def _scout_in_progress(admin: ForwardedUser) -> bool:
    """Whether any founder's scout has an unfinished agent run or awaits ranking.

    Read from Core's agent runs, not the scout run rows: those are owner-scoped,
    and only advance when their founder polls them, so an abandoned one would
    block model changes for good. A failed read raises, so nothing is changed.
    """
    for agent_name in _SCOUT_AGENT_NAMES:
        for run_status in _ACTIVE_RUN_STATUSES:
            if await _agent_runs(admin, agent_name, run_status):
                return True
    # Read after the active runs, so research that finished meanwhile is seen.
    return await _awaiting_ranking(admin)


async def _refuse_during_scout(admin: ForwardedUser) -> None:
    if await _scout_in_progress(admin):
        raise HTTPException(
            status_code=409,
            detail=(
                "A scout is in progress, so the model cannot be changed. "
                "Try again when it finishes."
            ),
        )


@app.put("/model")
async def set_model_selection(
    body: ModelSelectionBody, admin: ForwardedUser = Depends(require_admin)
) -> Any:
    """Make one active catalog model the model of every agent.

    Refused while a scout is running: Core reads the synthesis model from the
    stored row when research finishes, so a switch would mix models in one run.

    The change is marked as in progress first, so no scout can start on it, then
    checked again: a scout that started before the mark is visible by then, and
    the change is abandoned before any agent row is written.
    """
    await _refuse_during_scout(admin)
    backend = _admin_backend(admin)
    try:
        previous = await model_selection.begin_change(backend, body.model_id)
    except model_selection.ModelSelectionError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        await _refuse_during_scout(admin)
    except Exception:
        await model_selection.abandon_change(backend, previous)
        raise
    try:
        await model_selection.apply_selection(backend, body.model_id)
    except Exception:
        # Restores the rows and removes the mark, which would block every scout.
        await model_selection.apply_selection(backend, previous)
        raise
    await _refresh_ranking_definition()
    return await model_selection.describe(backend)


def _refuse_variant_model(model: Any) -> None:
    """Refuse a ``:`` model for an agent whose model this plugin does not derive."""
    if ":" in str(model or ""):
        raise HTTPException(
            status_code=422,
            detail=(
                f"{model!r} is not allowed: variant suffixes such as ':online' "
                "are decided per agent in code and cannot be saved."
            ),
        )


@app.get("/chat-agents")
async def list_chat_agents(admin: ForwardedUser = Depends(require_admin)) -> Any:
    return await _core_request("GET", _CHAT_AGENTS_BASE, admin=admin)


@app.post("/chat-agents", status_code=201)
async def create_chat_agent(
    body: dict[str, Any], admin: ForwardedUser = Depends(require_admin)
) -> Any:
    # A stored copy always carries its agent's effective model; a model typed
    # (or copied from a stale built-in) is replaced, never stored.
    if "model" in body:
        effective = await model_selection.effective_for_agent(
            _admin_backend(admin), str(body.get("agent_key") or body.get("agent_name") or "")
        )
        if effective is None:
            _refuse_variant_model(body["model"])
        else:
            body = {**body, "model": effective}
    return await _core_request("POST", _CHAT_AGENTS_BASE, admin=admin, json=body)


@app.get("/chat-agents/{agent_key}")
async def get_chat_agent(agent_key: str, admin: ForwardedUser = Depends(require_admin)) -> Any:
    return await _core_request("GET", f"{_CHAT_AGENTS_BASE}/{agent_key}", admin=admin)


@app.put("/chat-agents/{agent_key}")
async def update_chat_agent(
    agent_key: str, body: dict[str, Any], admin: ForwardedUser = Depends(require_admin)
) -> Any:
    path = f"{_CHAT_AGENTS_BASE}/{agent_key}"
    effective = await model_selection.effective_for_agent(_admin_backend(admin), agent_key)
    if body.get("model") is None:
        # The panel never sends a model, and Core's update is a full replace that
        # requires one. An agent this plugin does not know keeps its stored model.
        model = effective or (await _core_request("GET", path, admin=admin))["model"]
        body = {**body, "model": model}
    elif effective is None:
        _refuse_variant_model(body["model"])
    elif body["model"] != effective:
        raise HTTPException(
            status_code=422,
            detail=(
                f"An agent's model is not set per agent. It is {effective!r}, "
                "derived from the single selected model; change it with PUT /model."
            ),
        )
    saved = await _core_request("PUT", path, admin=admin, json=body)
    if agent_key == SYNTHESIS_AGENT_NAME:
        await _refresh_ranking_definition()
    return saved


@app.delete("/chat-agents/{agent_key}", status_code=204)
async def delete_chat_agent(agent_key: str, admin: ForwardedUser = Depends(require_admin)) -> None:
    await _core_request("DELETE", f"{_CHAT_AGENTS_BASE}/{agent_key}", admin=admin)


@app.get("/chat-agents/{agent_key}/history")
async def chat_agent_history(agent_key: str, admin: ForwardedUser = Depends(require_admin)) -> Any:
    """Who changed this prompt, when, and what it said before.

    Missed by #69, which proxied CRUD and stopped there — so the panel's own base
    404'd on history and the "an admin can see a prompt's history" criterion of
    biffo-template#909 was unreachable even though Core records every edit.
    Found by trying it, not by review.
    """
    return await _core_request("GET", f"{_CHAT_AGENTS_BASE}/{agent_key}/history", admin=admin)


# RELATIVE path, deliberately. This app is mounted under
# `/api/v1/plugins/idea-scout/admin`, so the absolute path this route used to
# declare — `/api/v1/admin/plugins/idea-scout/builtin-agents` — actually served
# it at `/api/v1/plugins/idea-scout/admin/api/v1/admin/plugins/idea-scout/
# builtin-agents`, a URL nothing calls and nothing could. The route existed, the
# tests passed, and the endpoint was unreachable (#69).
@app.get("/builtin-agents")
def builtin_agents() -> dict:
    """The five code-defined agent roles with their real prompts.

    The UI merges these with stored rows to show the complete picture: which
    prompts are still defined in code and which have been promoted to the
    database. The "Store a copy to edit" button writes the real prompt from here,
    not a placeholder.

    Ported from ideation's equivalent endpoint (builtin_chat_agents).
    """
    return {
        "agents": [
            {
                "agent_key": COMMUNITY_AGENT_NAME,
                "agent_name": COMMUNITY_AGENT_NAME,
                "role": COMMUNITY_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[COMMUNITY_AGENT_NAME],
                "model": DEFAULT_RESEARCH_MODEL,
                "required_group": "founder",
                "active": True,
                "max_history_messages": 10,
                "max_output_tokens": 2000,
                "timeout_seconds": 30,
            },
            {
                "agent_key": NARRATIVE_AGENT_NAME,
                "agent_name": NARRATIVE_AGENT_NAME,
                "role": NARRATIVE_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[NARRATIVE_AGENT_NAME],
                "model": DEFAULT_RESEARCH_MODEL,
                "required_group": "founder",
                "active": True,
                "max_history_messages": 10,
                "max_output_tokens": 2000,
                "timeout_seconds": 30,
            },
            {
                "agent_key": COMPETITIVE_AGENT_NAME,
                "agent_name": COMPETITIVE_AGENT_NAME,
                "role": COMPETITIVE_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[COMPETITIVE_AGENT_NAME],
                "model": DEFAULT_RESEARCH_MODEL,
                "required_group": "founder",
                "active": True,
                "max_history_messages": 10,
                "max_output_tokens": 2000,
                "timeout_seconds": 30,
            },
            {
                "agent_key": SYNTHESIS_AGENT_NAME,
                "agent_name": SYNTHESIS_AGENT_NAME,
                "role": SYNTHESIS_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[SYNTHESIS_AGENT_NAME],
                "model": DEFAULT_SYNTHESIS_MODEL,
                "required_group": "founder",
                "active": True,
                "max_history_messages": 10,
                "max_output_tokens": 2000,
                "timeout_seconds": 30,
            },
            {
                "agent_key": CANDIDATE_WRITER_AGENT_NAME,
                "agent_name": CANDIDATE_WRITER_AGENT_NAME,
                "role": CANDIDATE_WRITER_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[CANDIDATE_WRITER_AGENT_NAME],
                "model": DEFAULT_SYNTHESIS_MODEL,
                "required_group": "founder",
                "active": True,
                "max_history_messages": 10,
                "max_output_tokens": 4000,
                "timeout_seconds": 120,
            },
            {
                "agent_key": PRD_INTERVIEWER_AGENT_NAME,
                "agent_name": PRD_INTERVIEWER_AGENT_NAME,
                "role": PRD_INTERVIEWER_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[PRD_INTERVIEWER_AGENT_NAME],
                "model": DEFAULT_PRD_INTERVIEWER_MODEL,
                "required_group": "founder",
                "active": True,
                # Holds the whole interview: the dossier plus up to PRD_MAX_TURNS
                # founder turns and replies.
                "max_history_messages": 40,
                "max_output_tokens": 2000,
                "timeout_seconds": 60,
            },
            {
                "agent_key": PRD_WRITER_AGENT_NAME,
                "agent_name": PRD_WRITER_AGENT_NAME,
                "role": PRD_WRITER_AGENT_NAME,
                "system_prompt": DEFAULT_INSTRUCTIONS[PRD_WRITER_AGENT_NAME],
                "model": DEFAULT_PRD_WRITER_MODEL,
                "required_group": "founder",
                "active": True,
                "max_history_messages": 10,
                "max_output_tokens": 8000,
                "timeout_seconds": 240,
            },
        ]
    }


# ── static UI, mounted LAST ──────────────────────────────────────────────────
#
# Order is load-bearing and was the third half of #69. Starlette matches routes
# in REGISTRATION order and `Mount("/")` matches every path, so anything declared
# after it is unreachable — there is no fall-through to a later route. This block
# used to sit above the API routes, which is why even a correctly-pathed
# `/builtin-agents` would still have returned the SPA's index.html.
#
# Ideation mounts last for the same reason. `tests/test_admin_app.py` asserts the
# ordering rather than trusting a comment: a mount that creeps back up the file
# takes the whole API down silently, and every unit test would still pass because
# they call the app object directly.
#
# Mounted conditionally: `web-admin/dist` is a build artefact, absent in a source
# checkout and in this app's own tests. An unbuilt UI must not stop the app
# importing — but note that a *deployed* plugin declaring `admin_ingress` with no
# `web-admin/` now fails the deploy outright (biffo-template#793), so this
# fallback can no longer hide a missing UI in production the way it did in #22.
_STATIC_DIR = _resolve_static_dir(os.environ.get("BIFFO_PLUGINS_ROOT"))
if _STATIC_DIR.is_dir():  # pragma: no cover — depends on a build having run
    app.mount("/", StaticFiles(directory=str(_STATIC_DIR), html=True), name="admin-ui")
