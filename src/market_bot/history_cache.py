"""Local gzip JSON cache and paginated Capital.com HOUR candle fetcher."""

from __future__ import annotations

import gzip
import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Sequence

from market_bot.candles import Candle
from market_bot.capital_client import CapitalDemoClient, SessionTokens
from market_bot.formatting import parse_utc_timestamp


@dataclass(frozen=True)
class HourlyHistoryResult:
    """Summary of cached + fetched HOUR BID candle history for one instrument."""

    candles: list[Candle]
    earliest_utc: datetime | None
    latest_utc: datetime | None
    total_bars: int
    cached_bars_loaded: int
    pages_fetched: int
    reached_broker_start: bool
    cache_path: Path


def load_cached_candles(cache_path: Path) -> list[Candle]:
    """Load sorted Candle objects from a gzip-compressed JSON cache file."""
    if not cache_path.exists():
        return []
    try:
        with gzip.open(cache_path, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return []

    rows = payload.get("candles") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        return []

    by_time: dict[datetime, Candle] = {}
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        dt_utc = parse_utc_timestamp(row[0])
        if dt_utc is None:
            continue
        by_time[dt_utc] = Candle(
            time_utc=dt_utc,
            open=float(row[1]),
            high=float(row[2]),
            low=float(row[3]),
            close=float(row[4]),
            volume=float(row[5]),
        )
    return [by_time[k] for k in sorted(by_time)]


def load_cache_meta(cache_path: Path) -> dict:
    """Load the optional metadata block stored next to cached candles."""
    if not cache_path.exists():
        return {}
    try:
        with gzip.open(cache_path, "rt", encoding="utf-8") as fh:
            payload = json.load(fh)
    except Exception:
        return {}
    meta = payload.get("meta") if isinstance(payload, dict) else None
    return meta if isinstance(meta, dict) else {}


def save_cached_candles(
    cache_path: Path,
    candles: Sequence[Candle],
    meta: dict | None = None,
) -> None:
    """Atomically write sorted Candle objects to a gzip-compressed JSON cache file."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(candles, key=lambda c: c.time_utc)
    payload = {
        "version": 1,
        "meta": meta or {},
        "candles": [
            [
                c.time_utc.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S"),
                c.open,
                c.high,
                c.low,
                c.close,
                c.volume,
            ]
            for c in ordered
        ],
    }
    tmp_path = cache_path.with_name(f".{cache_path.name}.{os.getpid()}.tmp")
    with gzip.open(tmp_path, "wt", encoding="utf-8") as fh:
        json.dump(payload, fh, separators=(",", ":"))
    os.replace(tmp_path, cache_path)


def fetch_hourly_history_cached(
    client: CapitalDemoClient,
    tokens: SessionTokens,
    epic: str,
    *,
    cache_dir: Path,
    target_weeks: int = 90,
    max_pages: int = 20,
    page_delay_sec: float = 0.12,
    price_source: str = "bid",
    now_utc: datetime | None = None,
) -> HourlyHistoryResult:
    """Fetch paginated HOUR candles, caching locally so subsequent runs only top up recent bars."""
    cache_path = cache_dir / f"{epic}_HOUR_{price_source.strip().lower()}.json.gz"
    cached = load_cached_candles(cache_path)
    cached_count = len(cached)
    by_time: dict[datetime, Candle] = {c.time_utc: c for c in cached}

    pages_fetched = 0
    reached_broker_start = False

    # 1. Forward top-up: fetch latest page (and bridge any gap if cache is >50 days stale)
    prev_max = max(by_time) if by_time else None
    overlap_cutoff = (prev_max - timedelta(hours=2)) if prev_max is not None else None
    forward_to: str | None = None

    while pages_fetched < max_pages:
        batch = client.get_prices(
            tokens,
            epic,
            "HOUR",
            max_points=1000,
            to_utc=forward_to,
            price_source=price_source,
            allow_empty_on_error=pages_fetched > 0,
        )
        pages_fetched += 1
        if not batch:
            if forward_to is not None:
                reached_broker_start = True
            break

        for c in batch:
            by_time[c.time_utc] = c

        batch_min = batch[0].time_utc
        if overlap_cutoff is None or batch_min <= overlap_cutoff:
            break

        # Cache was stale by more than 1000 hourly bars; step backwards to bridge gap
        next_to = (batch_min - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        if next_to == forward_to:
            break
        forward_to = next_to
        if page_delay_sec > 0:
            time.sleep(page_delay_sec)

    # 2. Backward backfill: only if earliest cached bar is newer than target_weeks ago
    ref_now = now_utc or (max(by_time) if by_time else datetime.now(timezone.utc))
    target_start_utc = ref_now - timedelta(weeks=target_weeks)

    while by_time and pages_fetched < max_pages:
        current_min = min(by_time)
        if current_min <= target_start_utc:
            break

        if page_delay_sec > 0:
            time.sleep(page_delay_sec)

        to_param = (current_min - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S")
        batch = client.get_prices(
            tokens,
            epic,
            "HOUR",
            max_points=1000,
            to_utc=to_param,
            price_source=price_source,
            allow_empty_on_error=True,
        )
        pages_fetched += 1
        if not batch:
            reached_broker_start = True
            break

        added_older = False
        for c in batch:
            if c.time_utc < current_min:
                added_older = True
            by_time[c.time_utc] = c

        if not added_older or min(by_time) >= current_min:
            reached_broker_start = True
            break

    ordered = [by_time[k] for k in sorted(by_time)]
    if ordered:
        save_cached_candles(cache_path, ordered)

    return HourlyHistoryResult(
        candles=ordered,
        earliest_utc=ordered[0].time_utc if ordered else None,
        latest_utc=ordered[-1].time_utc if ordered else None,
        total_bars=len(ordered),
        cached_bars_loaded=cached_count,
        pages_fetched=pages_fetched,
        reached_broker_start=reached_broker_start,
        cache_path=cache_path,
    )


@dataclass(frozen=True)
class WeeklyHistoryResult:
    """Full paginated WEEK BID history (used only to decide and compute the all-time high)."""

    candles: list[Candle]
    earliest_utc: datetime | None
    latest_utc: datetime | None
    total_bars: int
    pages_fetched: int
    reached_start: bool
    cache_path: Path


def fetch_weekly_history_cached(
    client: CapitalDemoClient,
    tokens: SessionTokens,
    epic: str,
    *,
    cache_dir: Path,
    max_pages: int = 10,
    page_delay_sec: float = 0.12,
    price_source: str = "bid",
) -> WeeklyHistoryResult:
    """Paginate WEEK candles back to the broker's real start, caching so later runs fetch one page.

    `reached_start` is True only when a page came back shorter than the page size (or empty),
    which proves the full history was loaded and an all-time high can be trusted.
    """
    page_size = 1000
    cache_path = cache_dir / f"{epic}_WEEK_{price_source.strip().lower()}.json.gz"
    cached = load_cached_candles(cache_path)
    complete = bool(cached) and bool(load_cache_meta(cache_path).get("reached_start"))
    by_time: dict[datetime, Candle] = {c.time_utc: c for c in cached}

    pages_fetched = 0

    # Always refresh the most recent page (updates the in-progress week).
    latest_batch = client.get_prices(
        tokens, epic, "WEEK", max_points=page_size, price_source=price_source
    )
    pages_fetched += 1
    for c in latest_batch:
        by_time[c.time_utc] = c
    if len(latest_batch) < page_size:
        complete = True  # the whole history fit in one page

    # Walk backwards until the broker's real start is proven.
    while by_time and not complete and pages_fetched < max_pages:
        if page_delay_sec > 0:
            time.sleep(page_delay_sec)
        current_min = min(by_time)
        older = client.get_prices(
            tokens,
            epic,
            "WEEK",
            max_points=page_size,
            to_utc=(current_min - timedelta(seconds=1)).strftime("%Y-%m-%dT%H:%M:%S"),
            price_source=price_source,
            allow_empty_on_error=True,
        )
        pages_fetched += 1
        new_older = [c for c in older if c.time_utc < current_min]
        for c in older:
            by_time[c.time_utc] = c
        if not new_older or len(older) < page_size:
            complete = True

    ordered = [by_time[k] for k in sorted(by_time)]
    if ordered:
        save_cached_candles(cache_path, ordered, meta={"reached_start": complete})

    return WeeklyHistoryResult(
        candles=ordered,
        earliest_utc=ordered[0].time_utc if ordered else None,
        latest_utc=ordered[-1].time_utc if ordered else None,
        total_bars=len(ordered),
        pages_fetched=pages_fetched,
        reached_start=complete,
        cache_path=cache_path,
    )
