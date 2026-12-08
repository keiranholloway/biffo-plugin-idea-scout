"""The HTTP ``CoreGateway`` — binds the orchestration's port to Core's seams.

The adapter side of the hexagon: it translates each :class:`CoreGateway` method
into a call to a Core endpoint and parses the response back into a domain object.
It is deliberately **pure** — it takes a ``Transport`` and does no signing, HTTP
or AWS itself — so the whole mapping is testable with a fake transport.

Seam mapping:

- run/candidate/cadence rows -> ``/api/v1/internal/owner-data/<table>``
  (ADR-0017 §5). The owner is stamped by Core from the forwarded token, so
  ``owner_sub`` is **never** sent in a body or param; the adapter relies on
  Core's owner-scoping and ignores the ``owner_sub`` the port passes (fakes use
  it instead).
- agent runs -> ``/api/v1/internal/agent-runs`` (ADR-0017 §4), created with an
  ``input_payload`` and **no thread**: Idea Scout has no conversation.
- the founder's profile -> ``/api/v1/internal/user-profile/mine``.
- admin-editable agent config -> ``/api/v1/internal/plugins/me/config/<role>``.
- build types -> the plugin's own generic-CRUD route, which is tenant-scoped and
  admin-managed rather than owner-scoped.

JSON-bearing columns are stored as ``Text`` (Core's plugin-table type map has no
JSON type — an unknown type silently degrades to ``String`` and would truncate),
so they are serialised here on the way out and parsed on the way back in. Nothing
above this file should know that.
"""

from __future__ import annotations

import json
from typing import Any, Protocol

from .definitions import DEFAULT_CADENCE_DAYS
from .models import (
    RESEARCHING,
    AgentRunView,
    BuildType,
    BusinessModel,
    CadencePreference,
    Candidate,
    ModelCatalogEntry,
    PrdRecord,
    ScoutRun,
    UserProfile,
)

_ROOT = "/api/v1/internal"
_RUNS = f"{_ROOT}/owner-data/idea_scout_runs"
_CANDIDATES = f"{_ROOT}/owner-data/idea_scout_candidates"
_CADENCE = f"{_ROOT}/owner-data/idea_scout_cadence"
_PRDS = f"{_ROOT}/owner-data/idea_scout_prds"
# Ideation's own owner-scoped tables, read under the grant Ideation's manifest
# gives ``system:idea-scout`` in ``owner_scoped_service.allowed_principals``
# (#180). Ideation's ``GET /linked/{candidate_id}`` is a route on its own app,
# not a Core-mounted one, so Idea Scout cannot reach it; the grant is on the rows.
_IDEATION_SESSIONS = f"{_ROOT}/owner-data/ideation_sessions"
_IDEATION_REPORTS = f"{_ROOT}/owner-data/ideation_reports"
_IDEATION_BRAINSTORMS = f"{_ROOT}/owner-data/brainstorm_sessions"
_IDEATION_OPPORTUNITIES = f"{_ROOT}/owner-data/brainstorm_opportunities"
_AGENT_RUNS = f"{_ROOT}/agent-runs"
_AGENT_CHAT = f"{_ROOT}/agent-chat"
_USER_PROFILE = f"{_ROOT}/user-profile/mine"
_PLUGIN_CONFIG = f"{_ROOT}/plugins/me/config"
# The manifest declares /build-types as a Core-generated CRUD route, so Core
# serves it twice: publicly at /api/v1/plugins/idea-scout/build-types, and again
# under /api/v1/internal/ (Core's #652 mount). Only the internal one is
# reachable from here — API Gateway routes ALL of /api/v1/plugins/* to the shared
# plugin host (ADR-0021), so the public path sends this plugin's own call back
# into the host, whose founder gate reads Authorization/X-Biffo-Founder-Token and
# not the X-Biffo-User-Token this transport forwards. Hence 401, and every run
# failing at start. Like every other constant here, it must go to Core.
_BUILD_TYPES = f"{_ROOT}/plugins/idea-scout/build-types"
_BUSINESS_MODELS = f"{_ROOT}/plugins/idea-scout/business-models"
_MODEL_CATALOG = f"{_ROOT}/plugins/idea-scout/idea_scout_model_catalog"
# The same table with no user token, for the startup reconcile: Core serves it to
# this plugin's service principal alone, for the operations the manifest's
# ``plugin_service_access`` lists. ``_MODEL_CATALOG`` above is 401 without a user.
_OWN_MODEL_CATALOG = f"{_ROOT}/plugins/me/tables/idea_scout_model_catalog"


class CoreHttpError(Exception):
    """A Core call failed: no response, or a non-2xx other than the not-found the
    adapter handles."""


class CoreNotFoundError(CoreHttpError):
    """A Core call returned 404 — mapped to ``None`` for the optional reads."""


class Transport(Protocol):
    """The one network boundary. An implementation SigV4-signs the request as the
    plugin's service principal and forwards the founder's Cognito token; it returns
    the parsed JSON body on 2xx, raises :class:`CoreNotFoundError` on 404, and
    :class:`CoreHttpError` on any other non-2xx or a network failure."""

    async def request(
        self,
        method: str,
        path: str,
        *,
        json: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
    ) -> Any: ...


def _load_json(value: Any, *, default: Any) -> Any:
    """Parse a Text column holding JSON. Tolerates an already-parsed value (a
    JSON-typed transport, or a fake) and a null/empty column."""
    if value is None or value == "":
        return default
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (json.JSONDecodeError, RecursionError):
            # A column that isn't valid JSON is corrupt data, not a reason to
            # 500 a founder's whole run listing — degrade to the default.
            return default
    return value


def _run_from_row(row: dict[str, Any]) -> ScoutRun:
    return ScoutRun(
        id=row["id"],
        owner_sub=row["owner_sub"],
        build_type=row["build_type"],
        complexity=row["complexity"],
        chain_id=row["chain_id"],
        status=row["status"],
        research_run_ids=_load_json(row.get("research_run_ids"), default=[]),
        synthesis_run_id=row.get("synthesis_run_id"),
        profile_snapshot=_load_json(row.get("profile_snapshot"), default=None),
        preferences=_load_json(row.get("preferences"), default=[]) or [],
        failure_reason=row.get("failure_reason"),
        created_at=row.get("created_at"),
        deleted=row.get("deleted") or False,
        research_model=row.get("research_model"),
        business_model=row.get("business_model"),
    )


def _cadence_from_row(row: dict[str, Any]) -> CadencePreference:
    """Both value columns are nullable, for the declared-default reason in the
    manifest: the generated DDL applies no defaults, so a row written by an
    older revision (or by anything other than this service) can carry NULL.

    ``enabled`` reads NULL as false, matching how ``deleted`` is treated on a
    run. ``cadence_days`` reads NULL as the built-in default rather than 0 —
    zero would mean "always due", which is the one interpretation that spends
    money on every page load.
    """
    days = row.get("cadence_days")
    return CadencePreference(
        id=row["id"],
        enabled=bool(row.get("enabled")),
        cadence_days=int(days) if days is not None else DEFAULT_CADENCE_DAYS,
    )


def _candidate_from_row(row: dict[str, Any]) -> Candidate:
    return Candidate(
        id=row["id"],
        run_id=row["run_id"],
        rank=row["rank"],
        title=row["title"],
        pitch=row["pitch"],
        scorecard=_load_json(row.get("scorecard"), default=None),
        sources=_load_json(row.get("sources"), default=[]),
        model=row.get("model"),
    )


def _prd_from_row(row: dict[str, Any]) -> PrdRecord:
    turns = row.get("turn_count")
    return PrdRecord(
        id=row["id"],
        candidate_id=row["candidate_id"],
        run_id=row["run_id"],
        status=row.get("status"),
        thread_id=row.get("thread_id"),
        turn_count=int(turns) if turns is not None else 0,
        compile_run_id=row.get("compile_run_id"),
        prd=_load_json(row.get("prd"), default=None),
        failure_reason=row.get("failure_reason"),
        deleted=bool(row.get("deleted")),
    )


def _build_type_from_row(row: dict[str, Any]) -> BuildType:
    return BuildType(
        id=row["id"],
        key=row["key"],
        label=row["label"],
        description=row.get("description"),
        active=bool(row.get("active")),
        sort_order=row.get("sort_order"),
    )


def _business_model_from_row(row: dict[str, Any]) -> BusinessModel:
    return BusinessModel(
        id=row["id"],
        key=row["key"],
        label=row["label"],
        description=row.get("description"),
        active=bool(row.get("active")),
        sort_order=row.get("sort_order"),
    )


def _model_entry_from_row(row: dict[str, Any]) -> ModelCatalogEntry:
    return ModelCatalogEntry(
        id=row["id"],
        model_id=row["model_id"],
        label=row["label"],
        active=bool(row.get("active")),
        is_default=bool(row.get("is_default")),
    )


class CoreHttpGateway:
    """A :class:`~idea_scout.ports.CoreGateway` backed by Core's HTTP seams."""

    def __init__(self, transport: Transport) -> None:
        self._t = transport

    # ── The founder ──────────────────────────────────────────────────────────

    async def get_user_profile(self, *, owner_sub: str) -> UserProfile:
        """Core returns 200 with an all-empty shape when the founder has saved
        nothing, so there is no not-found case to handle. A 404 would mean the
        seam is missing entirely (an un-upgraded Core) — surfaced rather than
        silently treated as an empty profile, because a run briefed on nothing
        looks identical to one where the read broke."""
        row = await self._t.request("GET", _USER_PROFILE)
        return UserProfile(
            headline=row.get("headline"),
            years_experience=row.get("years_experience"),
            founder_before=bool(row.get("founder_before")),
            founder_history=row.get("founder_history"),
            commitment_level=row.get("commitment_level"),
            bio=row.get("bio"),
            focus_areas=list(row.get("focus_areas") or []),
            strengths=list(row.get("strengths") or []),
        )

    # ── Admin-configured inputs ──────────────────────────────────────────────

    async def list_build_types(self, *, active_only: bool = True) -> list[BuildType]:
        rows = await self._t.request("GET", _BUILD_TYPES)
        types = [_build_type_from_row(row) for row in rows]
        if active_only:
            types = [t for t in types if t.active]
        # sort_order is optional and admin-entered; fall back to label so the
        # picker is never in insertion order.
        return sorted(
            types, key=lambda t: (t.sort_order if t.sort_order is not None else 0, t.label)
        )

    async def list_business_models(self, *, active_only: bool = True) -> list[BusinessModel]:
        rows = await self._t.request("GET", _BUSINESS_MODELS)
        models = [_business_model_from_row(row) for row in rows]
        if active_only:
            models = [m for m in models if m.active]
        # Same fallback as build types: sort_order is optional and admin-entered.
        return sorted(
            models, key=lambda m: (m.sort_order if m.sort_order is not None else 0, m.label)
        )

    async def list_model_catalog(self, *, active_only: bool = True) -> list[ModelCatalogEntry]:
        rows = await self._t.request("GET", _MODEL_CATALOG)
        entries = [_model_entry_from_row(row) for row in rows]
        if active_only:
            entries = [e for e in entries if e.active]
        # Sort by label for consistent ordering in the UI
        return sorted(entries, key=lambda e: e.label)

    async def get_own_config(self, *, role: str) -> dict[str, Any] | None:
        """SigV4-only internal read (this data isn't founder-owned). ``None`` when
        never configured — the caller falls back to the built-in default."""
        try:
            row = await self._t.request("GET", f"{_PLUGIN_CONFIG}/{role}")
        except CoreNotFoundError:
            return None
        return {"system_prompt": row["system_prompt"], "model": row["model"]}

    async def seed_own_config(self, *, config: list[dict[str, Any]]) -> list[dict[str, bool]]:
        """Seed all roles at once, insert-if-absent. Returns created/skipped status per role."""
        rows = await self._t.request(
            "POST",
            f"{_PLUGIN_CONFIG}/seed",
            json=config,  # type: ignore[arg-type]
        )
        return rows

    # ── Runs ─────────────────────────────────────────────────────────────────

    async def create_run(
        self,
        *,
        owner_sub: str,
        build_type: str,
        complexity: int,
        profile_snapshot: dict[str, Any],
        preferences: list[str],
        research_run_ids: list[str],
        chain_id: str,
        research_model: str | None = None,
        business_model: str | None = None,
    ) -> ScoutRun:
        row = await self._t.request(
            "POST",
            _RUNS,
            json={
                "build_type": build_type,
                "complexity": complexity,
                "chain_id": chain_id,
                "status": RESEARCHING,
                "research_run_ids": json.dumps(research_run_ids),
                "profile_snapshot": json.dumps(profile_snapshot),
                "preferences": json.dumps(preferences),
                "deleted": False,
                "research_model": research_model,
                "business_model": business_model,
            },
        )
        return _run_from_row(row)

    async def get_run(self, *, owner_sub: str, run_id: str) -> ScoutRun | None:
        try:
            row = await self._t.request("GET", f"{_RUNS}/{run_id}")
        except CoreNotFoundError:
            return None
        return _run_from_row(row)

    async def list_runs(self, *, owner_sub: str) -> list[ScoutRun]:
        # No params: Core's owner-data list route already scopes to the caller
        # via the forwarded token.
        rows = await self._t.request("GET", _RUNS)
        return [_run_from_row(row) for row in rows]

    async def update_run(self, *, run_id: str, **fields: Any) -> None:
        body = dict(fields)
        # The two JSON-bearing columns are the caller's plain Python values;
        # serialise here so no caller has to know the column is Text.
        for column in ("research_run_ids", "profile_snapshot", "preferences"):
            if column in body and not isinstance(body[column], str):
                body[column] = json.dumps(body[column])
        await self._t.request("PATCH", f"{_RUNS}/{run_id}", json=body)

    # ── Cadence preference (#50) ─────────────────────────────────────────────

    async def get_cadence(self, *, owner_sub: str) -> CadencePreference | None:
        """The founder's cadence row, or ``None`` if they have never saved one.

        No params and no ``owner_sub`` in the query, exactly like ``list_runs``:
        Core's owner-data list route scopes to the caller from the forwarded
        token, and that scoping — not anything this adapter sends — is what
        stops one founder reading another's. Sending an owner here would be a
        *second*, weaker filter that could be trusted by mistake.

        One row per founder is a service-layer invariant (there is no unique
        constraint to lean on), so a duplicate is possible in principle. The
        first row wins deterministically rather than raising: a founder should
        not be locked out of their own settings by a stray row.
        """
        rows = await self._t.request("GET", _CADENCE)
        if not rows:
            return None
        return _cadence_from_row(rows[0])

    async def create_cadence(
        self, *, owner_sub: str, enabled: bool, cadence_days: int
    ) -> CadencePreference:
        # No owner_sub in the body — Core stamps it from the forwarded token,
        # the same as every other owner-scoped write in this file.
        row = await self._t.request(
            "POST", _CADENCE, json={"enabled": enabled, "cadence_days": cadence_days}
        )
        return _cadence_from_row(row)

    async def update_cadence(
        self, *, cadence_id: str, enabled: bool, cadence_days: int
    ) -> CadencePreference:
        """Both columns are sent on every write, never just the one that changed.

        ``enabled`` and ``cadence_days`` are the two halves of one setting, and
        a PATCH carrying only half leaves the row in a state no screen ever
        showed the founder.
        """
        await self._t.request(
            "PATCH",
            f"{_CADENCE}/{cadence_id}",
            json={"enabled": enabled, "cadence_days": cadence_days},
        )
        # Built from what was written rather than from the response body: Core's
        # PATCH response shape is not something this plugin should depend on for
        # a value it already knows, and a non-2xx would have raised above.
        return CadencePreference(id=cadence_id, enabled=enabled, cadence_days=cadence_days)

    # ── Agent runs ───────────────────────────────────────────────────────────

    async def request_agent_run(
        self,
        *,
        agent_name: str,
        definition: dict[str, Any],
        output_tool: dict[str, Any],
        input_payload: dict[str, Any],
        causation_id: str,
        idempotency_key: str | None = None,
    ) -> str:
        # No thread_id: this run's whole context is input_payload. The output
        # tool rides on the definition snapshot as `output_tools`, which is what
        # makes it a structured-output tool rather than a registry lookup.
        #
        # causation_id is what makes the parallel research runs a *set*. Without
        # it each would be its own chain root and the engine's fan-in would
        # never recognise them as siblings.
        #
        # idempotency_key makes the create a create-or-get in Core: a second
        # request with the same key returns the first run instead of paying for
        # another.
        snapshot = {**definition, "output_tools": [output_tool]}
        body = {
            "agent_name": agent_name,
            "definition_snapshot": snapshot,
            "input_payload": input_payload,
            "causation_id": causation_id,
        }
        if idempotency_key is not None:
            body["idempotency_key"] = idempotency_key
        run = await self._t.request("POST", _AGENT_RUNS, json=body)
        return run["id"]

    async def find_chain_run(self, *, chain_id: str, agent_name: str) -> AgentRunView | None:
        """Look up a run the orchestration engine created in this chain.

        The chain listing returns *summaries* (no transcript), so this fetches
        the full run once it finds one — the caller needs the messages to
        extract the structured output.
        """
        rows = await self._t.request(
            "GET", _AGENT_RUNS, params={"causation_id": chain_id, "agent_name": agent_name}
        )
        if not rows:
            return None
        return await self.get_agent_run(run_id=rows[0]["id"])

    async def get_agent_run(self, *, run_id: str) -> AgentRunView | None:
        try:
            run = await self._t.request("GET", f"{_AGENT_RUNS}/{run_id}")
        except CoreNotFoundError:
            return None
        result = run.get("result") or {}
        model = result.get("model") or (run.get("definition_snapshot") or {}).get("model")
        return AgentRunView(
            id=run["id"],
            status=run["status"],
            messages=run.get("messages") or [],
            model=model,
            started_at=run.get("started_at"),
            agent_name=run.get("agent_name"),
        )

    # ── Candidates ───────────────────────────────────────────────────────────

    async def save_candidates(
        self, *, run_id: str, candidates: list[dict[str, Any]], model: str | None
    ) -> None:
        """One POST per candidate: generic CRUD has no bulk create. Sequential
        rather than gathered — these are writes through a single founder request,
        and a burst of parallel POSTs buys little against Core's own latency
        while making a partial failure harder to reason about."""
        for rank, candidate in enumerate(candidates, start=1):
            await self._t.request(
                "POST",
                _CANDIDATES,
                json={
                    "run_id": run_id,
                    "rank": rank,
                    "title": candidate["title"],
                    "pitch": candidate["pitch"],
                    "scorecard": json.dumps(candidate.get("scorecard")),
                    "sources": json.dumps(candidate.get("sources") or []),
                    "model": model,
                },
            )

    async def list_owner_candidates(self, *, owner_sub: str) -> list[Candidate]:
        # No params, same as list_runs: Core's owner-data list route scopes to
        # the caller via the forwarded token, so this cannot reach another
        # founder's candidates even though it spans runs.
        rows = await self._t.request("GET", _CANDIDATES)
        return [_candidate_from_row(row) for row in rows]

    async def list_candidates(self, *, owner_sub: str, run_id: str) -> list[Candidate]:
        rows = await self._t.request("GET", _CANDIDATES, params={"run_id": run_id})
        # Two polls finishing a run at once each store its candidates, and the
        # table has no unique key to stop the second. One row per rank, oldest
        # first, so the ids a founder has already seen stay the ones shown.
        by_rank: dict[int, Candidate] = {}
        for row in sorted(rows, key=lambda r: (str(r.get("created_at") or ""), str(r["id"]))):
            by_rank.setdefault(row["rank"], _candidate_from_row(row))
        return [by_rank[rank] for rank in sorted(by_rank)]

    async def get_candidate(self, *, owner_sub: str, candidate_id: str) -> Candidate | None:
        # Core's owner-data read 404s on another owner's row, which is the
        # whole ownership check — nothing here compares owners.
        try:
            row = await self._t.request("GET", f"{_CANDIDATES}/{candidate_id}")
        except CoreNotFoundError:
            return None
        return _candidate_from_row(row)

    # ── Linked Ideation content (#180) ───────────────────────────────────────

    async def get_linked_ideation(
        self, *, owner_sub: str, candidate_id: str
    ) -> dict[str, Any] | None:
        # Best-effort: no grant (403), nothing linked, or any Ideation failure
        # must leave the PRD unblocked, so every error is "no section".
        try:
            return await self._read_linked_ideation(owner_sub, candidate_id)
        except Exception:
            return None

    async def _read_linked_ideation(
        self, owner_sub: str, candidate_id: str
    ) -> dict[str, Any] | None:
        link = {"source_candidate_id": candidate_id}

        def mine(rows: Any) -> list[dict[str, Any]]:
            # Core scopes these lists to the forwarded founder; this is the
            # adapter's own second lock, so a row that is not the caller's or
            # not linked to this candidate is dropped whatever Core returned.
            if not isinstance(rows, list):
                return []
            return [
                r
                for r in rows
                if isinstance(r, dict)
                and r.get("owner_sub") == owner_sub
                and r.get("source_candidate_id") == candidate_id
                and not r.get("deleted")
            ]

        def latest(rows: list[dict[str, Any]]) -> dict[str, Any] | None:
            return max(rows, key=lambda r: str(r.get("created_at") or "")) if rows else None

        linked: dict[str, Any] = {}

        sessions = mine(await self._t.request("GET", _IDEATION_SESSIONS, params=link))
        session = latest([r for r in sessions if r.get("status") == "complete"])
        if session is not None:
            reports = await self._t.request(
                "GET", _IDEATION_REPORTS, params={"session_id": session["id"]}
            )
            row = next(
                (
                    r
                    for r in (reports if isinstance(reports, list) else [])
                    if isinstance(r, dict) and r.get("owner_sub") == owner_sub
                ),
                None,
            )
            if row is not None:
                report = {
                    "title": session.get("title") or session.get("seed_idea"),
                    "scorecard": _load_json(row.get("scorecard"), default=None),
                    "thin_prd": _load_json(row.get("prd"), default=None),
                }
                if report["scorecard"] or report["thin_prd"]:
                    linked["report"] = report

        brainstorm = latest(mine(await self._t.request("GET", _IDEATION_BRAINSTORMS, params=link)))
        if brainstorm is not None:
            opps = await self._t.request(
                "GET", _IDEATION_OPPORTUNITIES, params={"session_id": brainstorm["id"]}
            )
            opportunities = [
                {
                    "title": o.get("title"),
                    "pitch": o.get("pitch"),
                    "rationale": o.get("rationale"),
                }
                for o in sorted(
                    (
                        o
                        for o in (opps if isinstance(opps, list) else [])
                        if isinstance(o, dict) and o.get("owner_sub") == owner_sub
                    ),
                    key=lambda o: o.get("rank") or 0,
                )
            ]
            research = {
                "title": brainstorm.get("title"),
                "problem": brainstorm.get("problem"),
                "findings": _load_json(brainstorm.get("research_findings"), default=None),
                "opportunities": opportunities,
            }
            if research["findings"] or opportunities:
                linked["research"] = research

        return linked or None

    # ── PRDs ─────────────────────────────────────────────────────────────────

    async def get_prd_for_candidate(self, *, owner_sub: str, candidate_id: str) -> PrdRecord | None:
        rows = await self._t.request("GET", _PRDS, params={"candidate_id": candidate_id})
        for row in rows or []:
            prd = _prd_from_row(row)
            if prd.candidate_id == candidate_id and not prd.deleted:
                return prd
        return None

    async def list_prds(self, *, owner_sub: str, run_id: str) -> list[PrdRecord]:
        rows = await self._t.request("GET", _PRDS, params={"run_id": run_id})
        prds = (_prd_from_row(row) for row in rows or [])
        return [p for p in prds if p.run_id == run_id and not p.deleted]

    async def get_prd(self, *, owner_sub: str, prd_id: str) -> PrdRecord | None:
        # Core's owner-data read 404s on another owner's row: the ownership check.
        try:
            row = await self._t.request("GET", f"{_PRDS}/{prd_id}")
        except CoreNotFoundError:
            return None
        prd = _prd_from_row(row)
        return None if prd.deleted else prd

    async def create_prd(
        self, *, owner_sub: str, candidate_id: str, run_id: str, thread_id: str
    ) -> PrdRecord:
        # No owner in the body (Core stamps it). Every other column is explicit:
        # the generated migration does not apply declared defaults.
        row = await self._t.request(
            "POST",
            _PRDS,
            json={
                "candidate_id": candidate_id,
                "run_id": run_id,
                "status": "interviewing",
                "thread_id": thread_id,
                "turn_count": 0,
                "compile_run_id": None,
                "prd": None,
                "failure_reason": None,
                "deleted": False,
            },
        )
        return _prd_from_row(row)

    async def update_prd(self, *, prd_id: str, **fields: Any) -> None:
        body = dict(fields)
        if "prd" in body and body["prd"] is not None and not isinstance(body["prd"], str):
            body["prd"] = json.dumps(body["prd"])
        await self._t.request("PATCH", f"{_PRDS}/{prd_id}", json=body)

    async def run_chat_turn(self, *, agent_name: str, thread_id: str, message: str) -> str:
        # Prompt and model are the registered chat agent's (chat_agents_dynamic);
        # this call carries neither.
        resp = await self._t.request(
            "POST",
            f"{_AGENT_CHAT}/{agent_name}",
            json={"message": message, "thread_id": thread_id},
        )
        return str(resp["reply"])

    async def read_thread_messages(self, *, thread_id: str) -> list[dict[str, Any]]:
        resp = await self._t.request("GET", f"{_AGENT_RUNS}/threads/{thread_id}/messages")
        return [m for m in (resp or {}).get("messages", []) if isinstance(m, dict)]
