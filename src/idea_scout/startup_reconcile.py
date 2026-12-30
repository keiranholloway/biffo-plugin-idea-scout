"""Startup reconcile of the plugin's Core-side state, shared by both ingress apps.

Core-side rows (the ``agent_fan_in`` workflow and each agent's model) are state a
plugin deploy never replaces. Whichever ingress app the host starts must bring
them up to date, idempotently — the user app and the admin app both call this,
so the reconcile does not depend on which one the host happens to boot.

Each step is attempted independently: a model-selection failure must not stop the
fan-in definition (and its short ranking timeout) from being reconciled.

Agent rows are written without being read first, and the fan-in step reuses the
synthesis row those writes returned (``model_selection.StartupBackend``).

The plugin host is told the reconcile succeeded only when no step failed; it then
serves the vendored sha on the manifest's ``reconcile.status_url``.

Success is logged at WARNING on purpose: the deployed plugin host drops INFO, so
an INFO line cannot confirm that the reconcile ran.
"""

from __future__ import annotations

import logging
from typing import Any

from biffo_plugin_sdk.reconcile import report_reconciled

from . import fan_in_workflow, model_selection
from .adapter import (
    _OWN_MODEL_CATALOG,
    _PLUGIN_CONFIG,
    CoreHttpError,
    CoreHttpGateway,
    CoreNotFoundError,
)
from .definitions import SYNTHESIS_AGENT_NAME, seed_config_payloads

_LOGGER = logging.getLogger(__name__)


def startup_backend(transport: Any) -> model_selection.RequestBackend:
    return model_selection.RequestBackend(
        transport.request,
        catalog_path=_OWN_MODEL_CATALOG,
        agents_path=_PLUGIN_CONFIG,
        seed_path=f"{_PLUGIN_CONFIG}/seed",
        not_found=CoreNotFoundError,
    )


async def reconcile_fan_in(transport: Any, row: dict[str, Any] | None = None) -> None:
    """Upsert the fan-in definition to match the stored synthesis row.

    Needs only service-principal routes. ``row`` is the synthesis row when the
    caller already has it from a write; without it the row is read, which Core
    answers 404 for an inactive one. A failed row read raises before anything is
    written: it is not evidence that the row is healthy.
    """
    if row is None:
        row = await CoreHttpGateway(transport).get_own_config(role=SYNTHESIS_AGENT_NAME)
    overrides = fan_in_workflow.stale_row_overrides(row)
    outcome = await fan_in_workflow.reconcile_workflow(transport.request, overrides)
    _LOGGER.warning(
        "Fan-in workflow definition: %s %s (ranking timeout %ss; overriding the stored "
        "synthesis row's: %s)",
        fan_in_workflow.DEFINITION_KEY,
        outcome,
        fan_in_workflow.SYNTHESIS_TIMEOUT_SECONDS,
        ", ".join(sorted(overrides)) or "nothing",
    )


async def _seed_absent_agent_rows(transport: Any) -> None:
    """Insert-if-absent every agent row, for when the model reconcile failed.

    It may have stopped before reaching a missing row, and a run cannot start
    without one.
    """
    try:
        await CoreHttpGateway(transport).seed_own_config(config=seed_config_payloads())
    except CoreHttpError as exc:
        _LOGGER.exception(
            "Failed to seed agent config at startup. Core's response: %s. "
            "Agent runs will fail loudly when started until the rows exist.",
            exc,
        )


async def reconcile_core_state(transport: Any) -> None:
    """Reconcile agent models, then the fan-in workflow; log each outcome.

    Reports the reconcile to the host only if every step succeeded.
    """
    backend = startup_backend(transport)
    succeeded = True
    try:
        base = await model_selection.reconcile(backend)
        _LOGGER.warning("Reconciled agent models to %s", base)
    except (CoreHttpError, model_selection.ModelSelectionError) as exc:
        succeeded = False
        _LOGGER.exception("Failed to reconcile agent models at startup. Core's response: %s", exc)
        await _seed_absent_agent_rows(transport)
    try:
        await reconcile_fan_in(transport, backend.written_row(SYNTHESIS_AGENT_NAME))
    except CoreHttpError as exc:
        succeeded = False
        _LOGGER.exception(
            "Failed to reconcile the fan-in workflow at startup. Core's response: %s. "
            "Ranking may run on a stale definition until this succeeds.",
            exc,
        )
    if succeeded:
        report_reconciled()
