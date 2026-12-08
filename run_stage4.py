"""Convenience entry point for Stage 4: 5m signals, Confluence Score, 4-chart album & backtest."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from market_bot.stage4_signals import main

if __name__ == "__main__":
    raise SystemExit(main())
