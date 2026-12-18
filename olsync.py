#!/usr/bin/env python
"""Launcher for onlinelatex-sync."""

from __future__ import annotations

import sys
from pathlib import Path

# Make the package importable when this script is run directly.
sys.path.insert(0, str(Path(__file__).resolve().parent))

from onlinelatex_sync.cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
