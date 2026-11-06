"""Bootstrap for running the protocol stack without Home Assistant.

``protocol.py``, ``transport.py``, ``host.py`` and ``const.py`` deliberately
contain no Home Assistant import, but ``import custom_components.iezu.protocol``
still executes the integration's ``__init__.py`` - and that one needs Home
Assistant, ``voluptuous`` and friends.

This module registers the package as a plain namespace whose ``__path__`` points
at ``custom_components/iezu``, so the submodules can be loaded on their own.  It
is used by ``scripts/iezu_cli.py``, ``scripts/iezu_simulator.py`` and the tests;
Home Assistant itself never imports it.

    import dev_bootstrap                      # side effect: registers the package
    from custom_components.iezu import protocol
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PACKAGE = "custom_components.iezu"
SOURCE = ROOT / "custom_components" / "iezu"


def install() -> None:
    """Make ``custom_components.iezu`` importable without running its ``__init__``."""
    if PACKAGE in sys.modules:
        return
    module = types.ModuleType(PACKAGE)
    module.__path__ = [str(SOURCE)]  # type: ignore[attr-defined]
    sys.modules[PACKAGE] = module
    # ``custom_components`` is a namespace package; register it explicitly so the
    # bootstrap also works when the repository root is not on sys.path.
    parent = sys.modules.get("custom_components")
    if parent is None:
        parent = types.ModuleType("custom_components")
        parent.__path__ = [str(ROOT / "custom_components")]  # type: ignore[attr-defined]
        sys.modules["custom_components"] = parent


install()
