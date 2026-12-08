"""Stage 5 entry point: 24/7 Market Alert Bot runner (Capital.com DEMO — Alerts Only)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from market_bot.stage5_runner import main

if __name__ == "__main__":
    raise SystemExit(main())
