"""Free economic calendar client (Forex Factory weekly JSON) with local caching."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Sequence

import httpx

_IMPACT_RANK = {
    "low": 1,
    "medium": 2,
    "high": 3,
}


@dataclass(frozen=True)
class EconomicEvent:
    """Scheduled macroeconomic event with aware UTC timestamp."""

    title: str
    country: str
    impact: str
    time_utc: datetime
    forecast: str = ""
    previous: str = ""


def parse_forex_factory_events(raw_items: Sequence[dict[str, Any]]) -> list[EconomicEvent]:
    """Parse Forex Factory JSON calendar rows into sorted aware-UTC EconomicEvent objects."""
    events: list[EconomicEvent] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        date_str = str(row.get("date") or "").strip()
        title = str(row.get("title") or "").strip()
        if not date_str or not title:
            continue
        try:
            iso = date_str[:-1] + "+00:00" if date_str.endswith("Z") else date_str
            dt = datetime.fromisoformat(iso)
            dt_utc = dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
        except ValueError:
            continue
        events.append(
            EconomicEvent(
                title=title,
                country=str(row.get("country") or "").strip().upper(),
                impact=str(row.get("impact") or "").strip(),
                time_utc=dt_utc,
                forecast=str(row.get("forecast") or "").strip(),
                previous=str(row.get("previous") or "").strip(),
            )
        )
    events.sort(key=lambda e: e.time_utc)
    return events


def _save_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)


def _load_cached_calendar(cache_path: Path) -> tuple[datetime | None, list[EconomicEvent]]:
    if not cache_path.exists():
        return None, []
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        fetched_raw = data.get("fetched_at_utc")
        fetched_dt = datetime.fromisoformat(fetched_raw) if fetched_raw else None
        if fetched_dt and fetched_dt.tzinfo is None:
            fetched_dt = fetched_dt.replace(tzinfo=timezone.utc)
        events = parse_forex_factory_events(data.get("events") or [])
        return fetched_dt, events
    except Exception:
        return None, []


def fetch_economic_calendar(
    url: str,
    cache_path: Path,
    *,
    cache_minutes: int = 45,
    timeout_sec: float = 12.0,
    now_utc: datetime | None = None,
    http_client: httpx.Client | None = None,
) -> tuple[list[EconomicEvent], bool]:
    """Fetch weekly economic calendar JSON with local cache and stale-cache fallback.

    Returns `(events, used_cache)`.
    """
    ref_now = now_utc or datetime.now(timezone.utc)
    fetched_at, cached_events = _load_cached_calendar(cache_path)
    if fetched_at is not None and cached_events:
        age = ref_now - fetched_at
        if age <= timedelta(minutes=max(1, cache_minutes)):
            return cached_events, True

    owns_client = http_client is None
    client = http_client or httpx.Client(
        timeout=timeout_sec,
        follow_redirects=True,
        headers={"User-Agent": "MarketAlertBot/1.0"},
    )
    try:
        resp = client.get(url)
        if resp.status_code == 200:
            raw_list = resp.json()
            if isinstance(raw_list, list):
                events = parse_forex_factory_events(raw_list)
                _save_json_atomic(
                    cache_path,
                    {
                        "fetched_at_utc": ref_now.astimezone(timezone.utc).isoformat(),
                        "events": raw_list,
                    },
                )
                return events, False
    except Exception:
        pass
    finally:
        if owns_client:
            client.close()

    # Fallback to stale cache if rate-limited or offline
    return cached_events, True


def _matches_event(
    event: EconomicEvent,
    currencies: Sequence[str],
    min_impact: str,
) -> bool:
    allowed = {c.strip().upper() for c in currencies if c.strip()}
    if allowed and event.country not in allowed:
        return False
    req_rank = _IMPACT_RANK.get(min_impact.strip().lower(), 3)
    ev_rank = _IMPACT_RANK.get(event.impact.strip().lower(), 0)
    return ev_rank >= req_rank


def find_active_news_blackout(
    events: Sequence[EconomicEvent],
    now_utc: datetime,
    *,
    currencies: Sequence[str] = ("USD",),
    before_minutes: int = 30,
    after_minutes: int = 15,
    min_impact: str = "High",
) -> list[EconomicEvent]:
    """Return high-impact events whose [-before_minutes, +after_minutes] window contains `now_utc`."""
    ref = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    active: list[EconomicEvent] = []
    for ev in events:
        if not _matches_event(ev, currencies, min_impact):
            continue
        start = ev.time_utc - timedelta(minutes=before_minutes)
        end = ev.time_utc + timedelta(minutes=after_minutes)
        if start <= ref <= end:
            active.append(ev)
    return active


def get_upcoming_high_impact_events(
    events: Sequence[EconomicEvent],
    now_utc: datetime,
    *,
    currencies: Sequence[str] = ("USD",),
    hours_ahead: int = 24,
    min_impact: str = "High",
) -> list[EconomicEvent]:
    """Return matching high-impact events scheduled within the next `hours_ahead` hours."""
    ref = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    horizon = ref + timedelta(hours=hours_ahead)
    return [
        ev
        for ev in events
        if _matches_event(ev, currencies, min_impact) and (ref - timedelta(minutes=15)) <= ev.time_utc <= horizon
    ]
