"""Test package bootstrap.

Puts the repository root on ``sys.path`` and installs the Home-Assistant-free
import shim, so the tests never need a HA checkout or ``voluptuous``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import dev_bootstrap  # noqa: E402,F401 - side effect: registers custom_components.iezu
