"""Provider-neutral event-study persistence and local reporting."""
from __future__ import annotations

from typing import Any

from .contracts import CONTRACT_NAME, CONTRACT_VERSION, ContractError
from .query import query_events
from .report import render_html, render_verified_report
from .verify import verify_output
from .writer import write_event_output

__all__ = [
    "CONTRACT_NAME", "CONTRACT_VERSION", "ContractError", "query_events",
    "render_html", "render_verified_report", "verify_output", "write_event_output",
]


def save_event_result(
    result: Any, *, input_provenance: Any, assumptions: Any,
    output_dir: str, run_id: str, strategy_id: str, revision: str,
) -> dict[str, Any]:
    """Persist an :class:`EventStudyResult` through the canonical EVENT API."""
    return write_event_output(
        events=result.events, event_returns=result.event_returns,
        horizon_summary=result.horizon_summary, coverage=result.coverage,
        summary=result.summary, input_provenance=input_provenance,
        assumptions=assumptions, output_dir=output_dir, run_id=run_id,
        strategy_id=strategy_id, revision=revision,
    )
