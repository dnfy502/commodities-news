"""Repo-root development shim.

The production package lives in ``src/commodities`` (standard src layout).  This
tiny package only exists so the documented commands — notably
``python -m commodities --help`` — work from a fresh checkout without an
install step.  It points Python's package search path at the real source tree.

Installed distributions ignore this directory: setuptools is configured with
``where = ["src"]`` in pyproject.toml.
"""

from __future__ import annotations

from pathlib import Path

__version__ = "0.1.0"  # keep in sync with src/commodities/__init__.py

_SOURCE = Path(__file__).resolve().parent.parent / "src" / "commodities"
if _SOURCE.is_dir():
    __path__ = [str(_SOURCE)]
