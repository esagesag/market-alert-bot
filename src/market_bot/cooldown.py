"""Persistent 15-minute cooldown tracker so the same signal on the same asset never repeats."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path


class CooldownTracker:
    """Stores last-sent UTC timestamps per (epic, signal_type, direction) on disk."""

    def __init__(self, state_path: Path) -> None:
        self._path = state_path
        self._entries: dict[str, str] = self._load()

    @staticmethod
    def _make_key(epic: str, signal_type: str, direction: str) -> str:
        return f"{epic.upper()}:{signal_type.upper()}:{direction.lower()}"

    def _load(self) -> dict[str, str]:
        if not self._path.exists():
            return {}
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): str(v) for k, v in raw.items()}
        except Exception:
            pass
        return {}

    def _save(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(self._entries, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self._path)

    def is_in_cooldown(
        self,
        epic: str,
        signal_type: str,
        direction: str,
        now_utc: datetime,
        cooldown_minutes: int = 15,
    ) -> bool:
        """Return True if this exact signal was sent within `cooldown_minutes`."""
        key = self._make_key(epic, signal_type, direction)
        ts_str = self._entries.get(key)
        if not ts_str:
            return False
        try:
            last_dt = datetime.fromisoformat(ts_str)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return False
        aware_now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
        return (aware_now - last_dt) < timedelta(minutes=cooldown_minutes)

    def remaining_seconds(
        self,
        epic: str,
        signal_type: str,
        direction: str,
        now_utc: datetime,
        cooldown_minutes: int = 15,
    ) -> int:
        key = self._make_key(epic, signal_type, direction)
        ts_str = self._entries.get(key)
        if not ts_str:
            return 0
        try:
            last_dt = datetime.fromisoformat(ts_str)
            if last_dt.tzinfo is None:
                last_dt = last_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            return 0
        aware_now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
        rem = (last_dt + timedelta(minutes=cooldown_minutes) - aware_now).total_seconds()
        return max(0, int(rem))

    def record_alert(
        self,
        epic: str,
        signal_type: str,
        direction: str,
        now_utc: datetime,
    ) -> None:
        """Persist the UTC timestamp of a sent alert."""
        aware_now = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
        key = self._make_key(epic, signal_type, direction)
        self._entries[key] = aware_now.isoformat()
        self._save()
