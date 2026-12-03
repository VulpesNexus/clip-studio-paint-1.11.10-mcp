"""Run the unit tests against the tracked configuration, never this machine's own.

*config/config.local.json* is a developer's real configuration: a machine set to
`"backend": "hidden"` makes the server refuse foreground-only tools, so a test that
loads settings would pass or fail depending on whose machine runs it. Every test
module imports this first. Tests of the local-configuration precedence clear
CSP_MCP_CONFIG themselves, inside `patch.dict`, which restores it afterwards.
"""

from __future__ import annotations

import os
from pathlib import Path

TRACKED_CONFIG = Path(__file__).resolve().parent.parent / "config" / "config.json"

os.environ["CSP_MCP_CONFIG"] = str(TRACKED_CONFIG)
