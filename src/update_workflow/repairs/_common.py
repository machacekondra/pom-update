"""Shared entry work for every repair node."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..config import load_config
from ..git import ensure_repository

# Retries for the *container* around a build, not repair attempts. These are
# two different things; passing MAX_ATTEMPT here used to conflate them.
DOCKER_BUILD_RETRIES = 2


def prepare(state: dict[str, Any]) -> None:
    """Load configuration and make sure the checkout is a Git repository."""
    load_config()
    ensure_repository(Path(state["pipeline"]["clientFolder"]))
