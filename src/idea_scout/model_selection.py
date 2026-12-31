"""One model for every Idea Scout agent.

The admin picks one **base** model id from the curated catalog. Which agents
search the web is decided in code (``definitions.AGENT_WEB_SEARCH``), so each
agent's *effective* model is ``effective_model(base, agent)``.

The catalog's single active ``is_default`` row is the selected model. Research
and PRD-writer runs read it directly; synthesis (Core's fan-in workflow) and the
PRD interviewer (a Core chat turn) read their stored agent rows, so applying a
selection also writes every agent's effective model into its row.

This module is transport-agnostic: the admin routes talk to a
:class:`ModelBackend` bound to the calling admin's token, and the startup path to
a :class:`StartupBackend` bound to the plugin's service principal. Startup writes
agent rows without reading them first, because Core's own-row read answers 404 for
an inactive row while its write does not. Tests bind a fake that records the
writes.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from .definitions import (
    AGENT_WEB_SEARCH,
    ALL_AGENT_NAMES,
    CURATED_MODELS,
    DEFAULT_INSTRUCTIONS,
    DEFAULT_SELECTED_MODEL,
    LEGACY_SYNTHESIS_PROMPT_MARKER,
    SYNTHESIS_AGENT_NAME,
    InvalidBaseModelError,
    effective_model,
    seed_config_payloads,
    validate_base_model,
)

_LOGGER = logging.getLogger(__name__)


class ModelSelectionError(Exception):
    """The requested model cannot be selected (maps to HTTP 422)."""


class CatalogRowNotFoundError(ModelSelectionError):
    """No catalog row has that id (maps to HTTP 404)."""


class CatalogBackend(Protocol):
    async def list_catalog(self) -> list[dict[str, Any]]:
        """Every catalog row (active or not): id, model_id, label, active, is_default."""
        ...

    async def create_catalog(self, row: dict[str, Any]) -> None: ...

    async def update_catalog(self, row_id: str, fields: dict[str, Any]) -> None: ...


class ModelBackend(CatalogBackend, Protocol):
    """What the admin ``/model`` routes need."""

    async def get_agent_models(self) -> dict[str, str | None]:
        """``{agent_key: stored model}`` for the agent rows that exist."""
        ...

    async def seed_agents(self, payloads: list[dict[str, Any]]) -> None:
        """Create the given agent rows where absent. Never overwrites."""
        ...

    async def set_agent_model(self, agent_key: str, model: str) -> None: ...

    async def get_agent_prompts(self) -> dict[str, str]:
        """``{agent_key: stored system prompt}`` for the agent rows that exist."""
        ...

    async def set_agent_prompt(self, agent_key: str, prompt: str) -> None: ...


class StartupBackend(CatalogBackend, Protocol):
    """What the startup reconcile needs. It has no way to read an agent row."""

    async def write_agent(self, agent_key: str, fields: dict[str, str]) -> dict[str, Any] | None:
        """Update the row and return it as stored, or None if it does not exist."""
        ...

    async def seed_agents(self, payloads: list[dict[str, Any]]) -> None:
        """Create the given agent rows where absent. Never overwrites."""
        ...


def _is_active(row: dict[str, Any]) -> bool:
    return bool(row.get("active"))


def _is_base(row: dict[str, Any]) -> bool:
    return ":" not in str(row.get("model_id", ""))


def selectable(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Catalog rows that may be offered: active, base id."""
    return sorted(
        (r for r in rows if _is_active(r) and _is_base(r)),
        key=lambda r: (str(r.get("label", "")), str(r.get("model_id", ""))),
    )


def selected_row(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The single active base-id default row, or None."""
    return next((r for r in selectable(rows) if r.get("is_default")), None)


def selected_base_model(rows: list[dict[str, Any]]) -> str:
    """The selected base model id, falling back to the built-in default."""
    row = selected_row(rows)
    return str(row["model_id"]) if row else DEFAULT_SELECTED_MODEL


def effective_models(base: str) -> dict[str, str]:
    return {name: effective_model(base, name) for name in ALL_AGENT_NAMES}


async def seed_catalog(backend: CatalogBackend) -> None:
    """Insert the curated list where absent; deactivate legacy ``:`` rows."""
    rows = await backend.list_catalog()
    have = {str(r.get("model_id")) for r in rows}
    for model in CURATED_MODELS:
        if model["model_id"] in have:
            continue
        await backend.create_catalog(
            {
                "model_id": model["model_id"],
                "label": model["label"],
                "active": True,
                "is_default": False,
            }
        )
    for row in rows:
        if not _is_base(row) and (_is_active(row) or row.get("is_default")):
            await backend.update_catalog(str(row["id"]), {"active": False, "is_default": False})


async def _write_agents(backend: ModelBackend, base: str) -> dict[str, str]:
    wanted = effective_models(base)
    stored = await backend.get_agent_models()
    absent = [n for n in ALL_AGENT_NAMES if n not in stored]
    if absent:
        payloads = seed_config_payloads(
            research_model=wanted[ALL_AGENT_NAMES[0]],
            synthesis_model=wanted["idea-scout-synthesis"],
            interviewer_model=wanted["idea-scout-prd-interviewer"],
            writer_model=wanted["idea-scout-prd-writer"],
        )
        for payload in payloads:
            payload["model"] = wanted[payload["agent_key"]]
        await backend.seed_agents([p for p in payloads if p["agent_key"] in absent])
    for name in ALL_AGENT_NAMES:
        if stored.get(name) != wanted[name]:
            await backend.set_agent_model(name, wanted[name])
    await _refresh_stale_synthesis_prompt(backend)
    return wanted


async def _refresh_stale_synthesis_prompt(backend: ModelBackend) -> None:
    """Replace a stored synthesis prompt that still asks for the whole candidate set.

    Seeding is insert-if-absent, so a deployment seeded before the ranking/
    write-up split keeps the old prompt, and Core's fan-in runs synthesis from
    that stored row. The old prompt asks for rationales, competitors and sources
    for every idea (10k+ output tokens) against a ranking-only schema, which is
    the 240s wall-clock failure. Only a prompt carrying the legacy marker is
    replaced; an admin's own edit of the new prompt is left alone.
    """
    get = getattr(backend, "get_agent_prompts", None)
    put = getattr(backend, "set_agent_prompt", None)
    if get is None or put is None:
        return
    if _is_stale_synthesis_prompt((await get()).get(SYNTHESIS_AGENT_NAME)):
        await put(SYNTHESIS_AGENT_NAME, DEFAULT_INSTRUCTIONS[SYNTHESIS_AGENT_NAME])


def _is_stale_synthesis_prompt(prompt: str | None) -> bool:
    stale = LEGACY_SYNTHESIS_PROMPT_MARKER in (prompt or "")
    if stale:
        _LOGGER.warning("Replacing the stale full-candidate-set synthesis prompt")
    return stale


async def _write_agents_at_startup(backend: StartupBackend, base: str) -> None:
    """Write every agent's model without reading its row, seeding the missing ones.

    The write's response is the stored row, so the stale-prompt check (see
    :func:`_refresh_stale_synthesis_prompt`) reads the prompt from it.
    """
    wanted = effective_models(base)
    for payload in seed_config_payloads():
        name = payload["agent_key"]
        fields = {"model": wanted[name]}
        row = await backend.write_agent(name, fields)
        if row is None:
            _LOGGER.warning("Seeding the missing agent row %s", name)
            await backend.seed_agents([{**payload, **fields}])
            row = await backend.write_agent(name, fields)
            if row is None:
                raise ModelSelectionError(f"Agent row {name!r} is still missing after seeding.")
        if name == SYNTHESIS_AGENT_NAME and _is_stale_synthesis_prompt(row.get("system_prompt")):
            await backend.write_agent(name, {"system_prompt": DEFAULT_INSTRUCTIONS[name]})


def _target_row(rows: list[dict[str, Any]], model_id: str) -> dict[str, Any]:
    """The catalog row that selecting ``model_id`` would make the default."""
    try:
        validate_base_model(model_id)
    except InvalidBaseModelError as exc:
        raise ModelSelectionError(str(exc)) from exc
    target = next((r for r in selectable(rows) if r.get("model_id") == model_id), None)
    if target is None:
        raise ModelSelectionError(f"{model_id!r} is not an active model in the catalog.")
    return target


async def begin_change(backend: CatalogBackend, model_id: str) -> str:
    """Mark a change to ``model_id`` as in progress, and return the previous model.

    The mark is a second default row, which ``start_run`` refuses to start on.
    :func:`apply_selection` or :func:`abandon_change` removes it. Nothing is
    written when validation fails.
    """
    rows = await backend.list_catalog()
    target = _target_row(rows, model_id)
    previous = selected_base_model(rows)
    if model_id != previous:
        if selected_row(rows) is None:
            await backend.update_catalog(
                str(_target_row(rows, previous)["id"]), {"is_default": True}
            )
        await backend.update_catalog(str(target["id"]), {"is_default": True})
    return previous


async def abandon_change(backend: CatalogBackend, previous: str) -> None:
    """Remove the mark, writing no agent row."""
    rows = await backend.list_catalog()
    await _set_only_default(backend, rows, str(_target_row(rows, previous)["id"]))


async def apply_selection(backend: ModelBackend, model_id: str) -> str:
    """``PUT /model``: validate, write rows, make ``model_id`` the only default.

    The default is written last, so the in-progress mark outlasts the row writes.
    Nothing is written when validation fails.
    """
    rows = await backend.list_catalog()
    target = _target_row(rows, model_id)
    await _write_agents(backend, model_id)
    await _set_only_default(backend, rows, str(target["id"]))
    return model_id


async def _set_only_default(
    backend: CatalogBackend, rows: list[dict[str, Any]], row_id: str
) -> None:
    for row in rows:
        if row.get("is_default") and str(row["id"]) != row_id:
            await backend.update_catalog(str(row["id"]), {"is_default": False})
    for row in rows:
        if str(row["id"]) == row_id and not row.get("is_default"):
            await backend.update_catalog(row_id, {"is_default": True})


async def _catalog_row(backend: CatalogBackend, row_id: str) -> tuple[dict[str, Any], bool]:
    """The row, and whether it is the selected model."""
    rows = await backend.list_catalog()
    row = next((r for r in rows if str(r["id"]) == row_id), None)
    if row is None:
        raise CatalogRowNotFoundError("No such model in the catalog.")
    selected = selected_row(rows)
    return row, selected is not None and str(selected["id"]) == row_id


def _check_model_id(model_id: str) -> None:
    try:
        validate_base_model(model_id)
    except InvalidBaseModelError as exc:
        raise ModelSelectionError(str(exc)) from exc


_SELECTION_ONLY = "The selected model is changed only with the Agents dropdown (PUT /model)."


async def create_entry(backend: CatalogBackend, fields: dict[str, Any]) -> None:
    """Add a catalog row. It is never the selected one."""
    _check_model_id(str(fields.get("model_id", "")))
    if fields.get("is_default"):
        raise ModelSelectionError(_SELECTION_ONLY)
    await backend.create_catalog({**fields, "is_default": False})


async def update_entry(backend: CatalogBackend, row_id: str, fields: dict[str, Any]) -> None:
    """Edit a catalog row without changing which model the agents run on."""
    row, is_selected = await _catalog_row(backend, row_id)
    renamed = "model_id" in fields and fields["model_id"] != row.get("model_id")
    # Only a changed id is checked, so a legacy ':' row can still be deactivated.
    if renamed:
        _check_model_id(str(fields["model_id"]))
    if "is_default" in fields and bool(fields["is_default"]) != bool(row.get("is_default")):
        raise ModelSelectionError(_SELECTION_ONLY)
    if is_selected and (renamed or ("active" in fields and not fields["active"])):
        raise ModelSelectionError(
            "This is the selected model. Choose another in the Agents dropdown first."
        )
    await backend.update_catalog(row_id, fields)


async def describe(backend: ModelBackend) -> dict[str, Any]:
    """``GET /model``: the selection, the options, and each agent's models."""
    rows = await backend.list_catalog()
    base = selected_base_model(rows)
    stored = await backend.get_agent_models()
    agents = []
    for name in ALL_AGENT_NAMES:
        want = effective_model(base, name)
        have = stored.get(name)
        agents.append(
            {
                "agent_key": name,
                "effective_model": want,
                "stored_model": have,
                "web_search": AGENT_WEB_SEARCH[name],
                "stored": name in stored,
                "drift": name in stored and have != want,
            }
        )
    return {
        "selected_model_id": base,
        "options": [
            {"id": r["id"], "model_id": r["model_id"], "label": r["label"]}
            for r in selectable(rows)
        ],
        "agents": agents,
    }


async def effective_for_agent(backend: ModelBackend, agent_key: str) -> str | None:
    """The model ``agent_key`` must carry, or None for an unknown agent."""
    if agent_key not in AGENT_WEB_SEARCH:
        return None
    rows = await backend.list_catalog()
    return effective_model(selected_base_model(rows), agent_key)


async def reconcile(backend: StartupBackend) -> str:
    """Startup: seed the catalog, ensure a default exists, rewrite agent rows."""
    await seed_catalog(backend)
    rows = await backend.list_catalog()
    row = selected_row(rows)
    if row is None:
        target = next(
            (r for r in selectable(rows) if r.get("model_id") == DEFAULT_SELECTED_MODEL), None
        )
        if target is None:
            raise ModelSelectionError(f"{DEFAULT_SELECTED_MODEL!r} is missing from the catalog.")
        await _set_only_default(backend, rows, str(target["id"]))
        base = DEFAULT_SELECTED_MODEL
    else:
        base = str(row["model_id"])
        # More than one default is repaired to exactly one.
        extras = [r for r in selectable(rows) if r.get("is_default") and r["id"] != row["id"]]
        for extra in extras:
            await backend.update_catalog(str(extra["id"]), {"is_default": False})
    await _write_agents_at_startup(backend, base)
    return base


# ── HTTP binding ─────────────────────────────────────────────────────────────

_WRITE_DROP = ("id", "created_at", "updated_at", "tenant_id")
#: The largest page Core's generic list route returns.
_CATALOG_PAGE = 200


class RequestBackend:
    """A backend over a ``request(method, path, json=...)`` callable.

    Two shapes share it:

    - **admin** (``seed_path=None``, a :class:`ModelBackend`): agent rows are the
      admin chat-agents list, absent rows are created with ``POST``; the caller's
      own token authorises.
    - **startup** (``seed_path`` set, a :class:`StartupBackend`): the plugin's
      service principal, no user token. The catalog is read page by page; agent
      rows are never read: a write sends only the changed field and keeps the row
      Core answers with, and absent rows go through the insert-if-absent seed
      route.
    """

    def __init__(
        self,
        request: Any,
        *,
        catalog_path: str,
        agents_path: str,
        seed_path: str | None = None,
        not_found: type[Exception] = LookupError,
        catalog_write: Any = None,
        catalog_write_path: str | None = None,
    ) -> None:
        self._request = request
        self._catalog = catalog_path
        # Core serves no user-token create or update for the catalog, so the
        # admin binding writes it through another caller and path.
        self._catalog_write = catalog_write or request
        self._catalog_write_path = catalog_write_path or catalog_path
        self._agents = agents_path
        self._seed = seed_path
        self._not_found = not_found
        self._rows: dict[str, dict[str, Any]] = {}

    async def list_catalog(self) -> list[dict[str, Any]]:
        if self._seed is None:
            return list(await self._request("GET", self._catalog) or [])
        # Core pages this list (50 by default); a row left off would look absent
        # and be created again.
        rows: list[dict[str, Any]] = []
        while True:
            params = {"limit": _CATALOG_PAGE, "offset": len(rows)}
            page = list(await self._request("GET", self._catalog, params=params) or [])
            rows.extend(page)
            if len(page) < _CATALOG_PAGE:
                return rows

    async def create_catalog(self, row: dict[str, Any]) -> None:
        await self._catalog_write("POST", self._catalog_write_path, json=row)

    async def update_catalog(self, row_id: str, fields: dict[str, Any]) -> None:
        current = next((r for r in await self.list_catalog() if str(r["id"]) == row_id), None)
        body = {k: v for k, v in (current or {}).items() if k not in _WRITE_DROP}
        body.update(fields)
        await self._catalog_write("PUT", f"{self._catalog_write_path}/{row_id}", json=body)

    async def get_agent_models(self) -> dict[str, str | None]:
        found: dict[str, dict[str, Any]] = {}
        for row in await self._request("GET", self._agents) or []:
            found[str(row.get("agent_key"))] = row
        self._rows = found
        return {k: v.get("model") for k, v in found.items()}

    async def write_agent(self, agent_key: str, fields: dict[str, str]) -> dict[str, Any] | None:
        # Core's own-row update works on an inactive row, which its GET reports
        # as 404, and answers with the stored row. Its 404 means no row at all.
        try:
            row = await self._request("PUT", f"{self._agents}/{agent_key}", json=fields)
        except self._not_found:
            return None
        self._rows[agent_key] = row
        return row

    def written_row(self, agent_key: str) -> dict[str, Any] | None:
        """The row as Core last returned it from a write, or None."""
        return self._rows.get(agent_key)

    async def seed_agents(self, payloads: list[dict[str, Any]]) -> None:
        if self._seed is not None:
            await self._request("POST", self._seed, json=payloads)
        else:
            for payload in payloads:
                await self._request("POST", self._agents, json=payload)

    async def get_agent_prompts(self) -> dict[str, str]:
        if not self._rows:
            await self.get_agent_models()
        return {k: str(v["system_prompt"]) for k, v in self._rows.items() if v.get("system_prompt")}

    async def set_agent_prompt(self, agent_key: str, prompt: str) -> None:
        await self._set_agent_field(agent_key, "system_prompt", prompt)

    async def set_agent_model(self, agent_key: str, model: str) -> None:
        await self._set_agent_field(agent_key, "model", model)

    async def _set_agent_field(self, agent_key: str, field: str, value: str) -> None:
        path = f"{self._agents}/{agent_key}"
        row = self._rows.get(agent_key)
        if row is None:
            row = await self._request("GET", path) or {}
        body = {k: v for k, v in row.items() if k not in _WRITE_DROP}
        body.update({"agent_key": agent_key, field: value})
        await self._request("PUT", path, json=body)
        self._rows[agent_key] = {**row, field: value}
