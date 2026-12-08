"""Verify immutable files against recorded EVENT output metadata."""
from __future__ import annotations

from backtest_lab.event_output.verify import verify_output


def verify_event_output(output_dir, **kwargs):
    """Compatibility entry point for :func:`verify_output`."""
    return verify_output(output_dir, **kwargs)
