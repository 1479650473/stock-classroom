# -*- coding: utf-8 -*-
"""A-02 deployment bridge: import the shared registry gate from the pinned src tree.

Deployed by the W1 patch set. The shared-quant-data commit must be pinned; the
registry is a pinned local copy (config/udc_identity_registry.json) so production
does not read the mutable staging tree at runtime.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CFG = os.path.join(ROOT, "config", "udc_identity_registry.json")
if os.path.exists(_CFG):
    os.environ.setdefault("UDC_IDENTITY_REGISTRY", _CFG)

_SRC = os.environ.get("UDC_SRC_PATH", r"D:\小光工作区\projects\shared-quant-data\src")
if _SRC and _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from shared_quant_data.increment.identity_filter import filter_rows  # noqa: E402

__all__ = ["filter_rows"]
