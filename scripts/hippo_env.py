"""Environment and storage helpers for the Hippo helper scripts.

The scripts run with their own folder on ``sys.path``, not the project root,
so this module bootstraps the root and re-exports the shared helpers from
:mod:`orchestrator.ext_store`.
"""

from __future__ import annotations

import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from orchestrator.ext_store import (  # noqa: E402,F401
    config_path,
    data_dir,
    db_path,
    get_env,
    resolve,
)

__all__ = [
    "config_path",
    "data_dir",
    "db_path",
    "get_env",
    "resolve",
]
