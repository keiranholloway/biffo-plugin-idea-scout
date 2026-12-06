"""Startup reconcile of the plugin's Core-side state, shared by both ingress apps.

Core-side rows (the ``agent_fan_in`` workflow and each agent's model) are state a
plugin deploy never replaces. Whichever ingress app the host starts must bring
them up to date, idempotently — the user app and the admin app both call this,
so the reconcile does not depend on which one the host happens to boot.

Each step is attempted independently: a model-selection failure must not stop the
fan-in definition (and its short ranking timeout) from being reconciled.
"""

from __future__ import annotations

import logging
from typing import Any

from . import fan_in_workflow, model_selection
from .adapter import _MODEL_CATALOG, _PLUGIN_CONFIG, CoreHttpError, CoreNotFoundError

_LOGGER = logging.getLogger(__name__)


def startup_backend(transport: Any) -> model_selection.RequestBackend:
    return model_selection.RequestBackend(
        transport.request,
        catalog_path=_MODEL_CATALOG,
        agents_path=_PLUGIN_CONFIG,
        seed_path=f"{_PLUGIN_CONFIG}/seed",
        not_found=CoreNotFoundError,
    )


async def reconcile_core_state(transport: Any) -> None:
    """Reconcile agent models, then the fan-in workflow; log each outcome."""
    try:
        base = await model_selection.reconcile(startup_backend(transport))
        _LOGGER.info("Reconciled agent models to %s", base)
    except (CoreHttpError, model_selection.ModelSelectionError) as exc:
        _LOGGER.exception("Failed to reconcile agent models at startup. Core's response: %s", exc)
    try:
        outcome = await fan_in_workflow.reconcile_workflow(transport.request)
        _LOGGER.info(
            "Fan-in workflow definition %s: %s (ranking timeout %ss)",
            fan_in_workflow.DEFINITION_KEY,
            outcome,
            fan_in_workflow.SYNTHESIS_TIMEOUT_SECONDS,
        )
    except CoreHttpError as exc:
        _LOGGER.exception(
            "Failed to reconcile the fan-in workflow at startup. Core's response: %s. "
            "Ranking may run on a stale definition until this succeeds.",
            exc,
        )
