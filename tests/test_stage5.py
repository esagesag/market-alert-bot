"""Offline unit tests for Stage 5: 5m scheduler alignment, secret-safe logging, health JSON, and config."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from market_bot.config import load_app_config
from market_bot.stage5_runner import (
    HealthTracker,
    SecretRedactingFilter,
    seconds_until_next_5m_close,
)


def test_stage5_config_loads_from_yaml():
    root = Path(__file__).resolve().parents[1]
    cfg = load_app_config(root / "config.yaml")
    assert cfg.environment == "demo"
    assert cfg.stage5.poll_buffer_seconds >= 1
    assert cfg.stage5.max_consecutive_errors >= 1
    assert cfg.stage5.log_dir == "logs"
    assert cfg.stage5.health_file.endswith("bot_health.json")


def test_seconds_until_next_5m_close_alignment():
    # At 12:00:00 with buffer=8 -> 8.0s until 12:00:08
    t1 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    assert seconds_until_next_5m_close(t1, buffer_seconds=8) == 8.0

    # At 12:00:08 (already at target) -> 300.0s until 12:05:08
    t2 = datetime(2026, 12, 8, 12, 0, 8, tzinfo=timezone.utc)
    assert seconds_until_next_5m_close(t2, buffer_seconds=8) == 300.0

    # At 12:04:59 with buffer=8 -> 9.0s until 12:05:08
    t3 = datetime(2026, 12, 8, 12, 4, 59, tzinfo=timezone.utc)
    assert seconds_until_next_5m_close(t3, buffer_seconds=8) == 9.0

    # Midnight rollover: 23:59:55 with buffer=8 -> 13.0s until 00:00:08 next day
    t4 = datetime(2026, 12, 8, 23, 59, 55, tzinfo=timezone.utc)
    assert seconds_until_next_5m_close(t4, buffer_seconds=8) == 13.0


def test_secret_redacting_filter():
    flt = SecretRedactingFilter(["SUPER_SECRET_KEY_123", "MyPass999"])
    rec = logging.LogRecord(
        name="test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Failed calling https://api.telegram.org/bot123456:ABC_def-99/sendMessage with key SUPER_SECRET_KEY_123 and pass MyPass999",
        args=(),
        exc_info=None,
    )
    assert flt.filter(rec) is True
    assert "123456:ABC_def-99" not in str(rec.msg)
    assert "SUPER_SECRET_KEY_123" not in str(rec.msg)
    assert "MyPass999" not in str(rec.msg)
    assert "***REDACTED***" in str(rec.msg)


def test_health_tracker_atomic_json(tmp_path: Path):
    health_path = tmp_path / "bot_health.json"
    tracker = HealthTracker(health_path)
    t0 = datetime(2026, 12, 8, 12, 0, 0, tzinfo=timezone.utc)
    tracker.write(
        status="ok",
        started_utc=t0,
        last_cycle_utc=t0,
        next_cycle_utc=None,
        cycles_completed=3,
        consecutive_errors=0,
    )
    data = json.loads(health_path.read_text(encoding="utf-8"))
    assert data["status"] == "ok"
    assert data["environment"] == "demo"
    assert data["alerts_only"] is True
    assert data["cycles_completed"] == 3
    assert data["consecutive_errors"] == 0
