"""Root launcher for Stage 2 Daily & 1H BID charts."""

from __future__ import annotations

import sys
from pathlib import Path

SRC_DIR = Path(__file__).resolve().parent / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from market_bot.stage2_charts import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
