"""Shared entry work for every repair node."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import load_config
from ..git import ensure_repository


def prepare(state: dict[str, Any]) -> None:
    """Load configuration and make sure the checkout is a Git repository."""
    load_config()
    ensure_repository(
        Path(state["pipeline"]["clientFolder"]),
        start_from_original=state.get("attemptNumber", 1) == 1,
    )


def reject_model_response(reason: str) -> dict[str, str]:
    return {"failureCategory": "ERROR_MODEL_RESPONSE",
            "lastError": f"Model reply rejected: {reason}"}
