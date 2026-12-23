"""Shared storage locations for Hippo's local data.

New extension tables (expenses, clipboard history, the vault, the assistant
profile, suggestions and the knowledge graph) live in the same SQLite database
as sessions, jobs and preferences, so one backup of ``data/`` keeps everything.
This module centralises three things:

- **Environment overrides.** Every ``HIPO_<NAME>`` value points a script or a
  test at an alternate location; the defaults live under ``data/``.
- **The config file path.** ``configs/hippo.yaml``.
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any, Sequence

ROOT = Path(__file__).resolve().parents[1]

logger = logging.getLogger("hippo.ext_store")

DEFAULT_DB_NAME = "hippo.db"


def get_env(name: str, default: Any = "") -> Any:
    """Return the ``HIPO_<name>`` value.

    The value is stripped; an empty or missing value falls through to
    *default*, which is returned unchanged (so a ``Path`` default stays a
    ``Path``). Names are passed without the prefix, for example ``"JOBS_DB"``.
    """
    value = os.environ.get("HIPO_" + name)
    if value is not None and value.strip():
        return value.strip()
    return default


def data_dir() -> Path:
    override = get_env("DATA_DIR")
    return Path(override) if override else ROOT / "data"


def resolve(env_names: Sequence[str]) -> Path:
    """Return the first path named by *env_names*, else the default database.

    Each name is checked as ``HIPO_<name>``. When no override is set, the
    default ``data/hippo.db`` is returned.
    """
    for name in env_names:
        value = get_env(name)
        if value:
            return Path(value)
    return data_dir() / DEFAULT_DB_NAME


def db_path() -> Path:
    """The shared database for extension tables.

    Precedence: ``HIPO_EXT_DB``, then ``DB_PATH``, then ``KNOWLEDGE_DB``,
    then ``JOBS_DB``, then ``data/hippo.db``.
    """
    return resolve(("EXT_DB", "DB_PATH", "KNOWLEDGE_DB", "JOBS_DB"))


def config_path() -> Path:
    """The main config file: ``configs/hippo.yaml`` (or ``HIPO_CONFIG``)."""
    override = get_env("CONFIG")
    if override:
        return Path(override)
    return ROOT / "configs" / "hippo.yaml"
