from __future__ import annotations

from typing import Any


def task_outcome(stats: dict[str, Any] | None) -> str:
    """Classify work separately from whether its runner exited normally."""
    if not isinstance(stats, dict):
        return 'succeeded'
    if any(stats.get(key) for key in ('aborted_reason', 'truncated', 'failed', 'failed_users', 'failed_assets', 'partial_result')):
        return 'partial'
    if stats.get('incomplete') and not stats.get('rotation_pending'):
        return 'partial'
    return 'succeeded'
