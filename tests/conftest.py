"""Pytest path setup so custom_components can be imported."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Import Home Assistant before any test module imports voluptuous, the order
# Home Assistant itself loads them in. Otherwise it warns that its voluptuous
# replacement is shadowing an already-imported copy.
import homeassistant  # noqa: E402,F401
