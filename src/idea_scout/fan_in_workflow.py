"""Startup reconcile of the plugin's own ``agent_fan_in`` workflow definition.

Core's workflow row is state a plugin deploy never replaces, so a hand-run seed
script left stale definitions (old single-call ranking, 240s timeout) live on
dev. The plugin now brings that row up to date itself, idempotently.
"""

from __future__ import annotations

from typing import Any

from idea_scout.definitions import (
    DEFAULT_INSTRUCTIONS,
    DEFAULT_SYNTHESIS_MODEL,
    LEGACY_SYNTHESIS_PROMPT_MARKER,
    RESEARCH_AGENT_NAMES,
    SYNTHESIS_AGENT_NAME,
    SYNTHESIS_MAX_TURNS,
    WEB_SEARCH_SUFFIX,
    candidates_tool_schema,
)

#: Ranking is one short call (<= MAX_CALL_OUTPUT_TOKENS of output); 120s keeps it
#: far under the 80%-of-timeout bar and well below the old 240s hard stop.
SYNTHESIS_TIMEOUT_SECONDS = 120

WORKFLOW_NAME = "Idea Scout — synthesise once research completes"

#: Internal (SigV4) route that upserts this plugin's own workflow definitions.
WORKFLOWS_PATH = "/api/v1/internal/plugins/me/workflows/seed"

DEFINITION_KEY = "idea-scout-fan-in"


def stale_row_overrides(row: dict[str, Any] | None) -> dict[str, str]:
    """``action_config`` keys that must win over the stored synthesis row.

    Core takes ``instructions`` and ``model`` from the definition when present,
    otherwise from the row. The row cannot always be rewritten at startup, so pin
    only what it demonstrably has wrong: the old full-candidate-set prompt, or a
    web-search model on an agent that has no use for one. A healthy row gets no
    pin, so an admin's edits to it stay live.
    """
    row = row or {}
    overrides: dict[str, str] = {}
    if LEGACY_SYNTHESIS_PROMPT_MARKER in str(row.get("system_prompt") or ""):
        overrides["instructions"] = DEFAULT_INSTRUCTIONS[SYNTHESIS_AGENT_NAME]
    if str(row.get("model") or "").endswith(WEB_SEARCH_SUFFIX):
        overrides["model"] = DEFAULT_SYNTHESIS_MODEL
    return overrides


def definition(overrides: dict[str, str] | None = None) -> dict[str, Any]:
    return {
        "definition_key": DEFINITION_KEY,
        "name": WORKFLOW_NAME,
        "trigger_source": "biffo.core",
        "trigger_detail_type": "agent.run.completed",
        "action_type": "agent_fan_in",
        "action_config": {
            "expect_agents": ",".join(RESEARCH_AGENT_NAMES),
            "agent_name": SYNTHESIS_AGENT_NAME,
            "max_turns": SYNTHESIS_MAX_TURNS,
            "output_tools": [candidates_tool_schema()],
            "timeout_seconds": SYNTHESIS_TIMEOUT_SECONDS,
            **(overrides or {}),
        },
        "enabled": True,
    }


async def reconcile_workflow(request: Any, overrides: dict[str, str] | None = None) -> str:
    """Seed the fan-in definition through Core's idempotent seed route.

    Core upserts by ``definition_key`` (adopting a same-name unowned row), so
    repeating this on every startup converges on the current definition.
    Returns ``"created"``, ``"updated"`` or ``"unchanged"`` from Core's per-row
    result, or ``"seeded"`` when Core reports no detail. Core reports only
    ``created``; an existing row is overwritten every time, so that is
    ``"updated"``.
    """
    result = await request("POST", WORKFLOWS_PATH, json=[definition(overrides)])
    row = result[0] if isinstance(result, list) and result else None
    if not isinstance(row, dict):
        return "seeded"
    if row.get("created"):
        return "created"
    if "updated" in row:
        return "updated" if row["updated"] else "unchanged"
    if "created" in row:
        return "updated"
    return "seeded"
