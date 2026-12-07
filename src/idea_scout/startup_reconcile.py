"""Startup reconcile of the plugin's Core-side state, shared by both ingress apps.

Core-side rows (the ``agent_fan_in`` workflow and each agent's model) are state a
plugin deploy never replaces. Whichever ingress app the host starts must bring
them up to date, idempotently — the user app and the admin app both call this,
so the reconcile does not depend on which one the host happens to boot.

Each step is attempted independently: a model-selection failure must not stop the
fan-in definition (and its short ranking timeout) from being reconciled.

Success is logged at WARNING on purpose: the deployed plugin host drops INFO, so
an INFO line cannot confirm that the reconcile ran.
"""

from __future__ import annotations

import logging
from typing import Any

from . import fan_in_workflow, model_selection
from .adapter import (
    _OWN_MODEL_CATALOG,
    _PLUGIN_CONFIG,
    CoreHttpError,
    CoreHttpGateway,
    CoreNotFoundError,
)
from .definitions import SYNTHESIS_AGENT_NAME

_LOGGER = logging.getLogger(__name__)


def startup_backend(transport: Any) -> model_selection.RequestBackend:
    return model_selection.RequestBackend(
        transport.request,
        catalog_path=_OWN_MODEL_CATALOG,
        agents_path=_PLUGIN_CONFIG,
        seed_path=f"{_PLUGIN_CONFIG}/seed",
        not_found=CoreNotFoundError,
    )


async def reconcile_fan_in(transport: Any) -> None:
    """Upsert the fan-in definition to match the stored synthesis row.

    Needs only service-principal routes. A failed row read raises before anything
    is written: it is not evidence that the row is healthy.
    """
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


async def reconcile_core_state(transport: Any) -> None:
    """Reconcile agent models, then the fan-in workflow; log each outcome."""
    try:
        base = await model_selection.reconcile(startup_backend(transport))
        _LOGGER.warning("Reconciled agent models to %s", base)
    except (CoreHttpError, model_selection.ModelSelectionError) as exc:
        _LOGGER.exception("Failed to reconcile agent models at startup. Core's response: %s", exc)
    try:
        await reconcile_fan_in(transport)
    except CoreHttpError as exc:
        _LOGGER.exception(
            "Failed to reconcile the fan-in workflow at startup. Core's response: %s. "
            "Ranking may run on a stale definition until this succeeds.",
            exc,
        )
