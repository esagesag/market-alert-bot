"""BID-price candle parsing and ATR helpers."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from market_bot.formatting import parse_utc_timestamp


@dataclass(frozen=True)
class Candle:
    """OHLCV candle derived strictly from the configured price source (default: BID)."""

    time_utc: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0
    # Market-date label for resampled Daily/Weekly candles (trading date / Monday of trading week).
    # Display timezone never shifts this label, so Cairo and Riyadh show the same trading day.
    label_date: date | None = None


def _extract_side_price(quote_obj: dict[str, Any] | None, price_source: str) -> float | None:
    if not isinstance(quote_obj, dict):
        return None
    if price_source == "bid":
        val = quote_obj.get("bid")
        return float(val) if val is not None else None
    if price_source == "ask":
        val = quote_obj.get("ask")
        return float(val) if val is not None else None
    if price_source == "mid":
        bid_val = quote_obj.get("bid")
        ask_val = quote_obj.get("ask")
        if bid_val is not None and ask_val is not None:
            return (float(bid_val) + float(ask_val)) / 2.0
        fallback = bid_val if bid_val is not None else ask_val
        return float(fallback) if fallback is not None else None
    raise ValueError(f"Unsupported price_source: {price_source!r}")


def parse_capital_prices(
    prices_raw: Sequence[dict[str, Any]],
    price_source: str = "bid",
) -> list[Candle]:
    """Parse Capital.com `/api/v1/prices/{epic}` response rows into sorted BID Candles."""
    source = price_source.strip().lower()
    if source not in {"bid", "ask", "mid"}:
        raise ValueError(f"Unsupported price_source: {price_source!r}")

    by_time: dict[datetime, Candle] = {}
    for row in prices_raw:
        if not isinstance(row, dict):
            continue
        dt_utc = parse_utc_timestamp(row.get("snapshotTimeUTC") or row.get("snapshotTime"))
        if dt_utc is None:
            continue

        o = _extract_side_price(row.get("openPrice"), source)
        h = _extract_side_price(row.get("highPrice"), source)
        l = _extract_side_price(row.get("lowPrice"), source)
        c = _extract_side_price(row.get("closePrice"), source)
        if o is None or h is None or l is None or c is None:
            continue

        vol_raw = row.get("lastTradedVolume")
        volume = float(vol_raw) if vol_raw is not None else 0.0
        by_time[dt_utc] = Candle(
            time_utc=dt_utc,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=volume,
        )

    return [by_time[k] for k in sorted(by_time)]


def compute_atr(candles: Sequence[Candle], period: int = 14) -> float:
    """Compute simple average True Range across up to `period` most recent closed candles."""
    if len(candles) < 2 or period <= 0:
        return 0.0

    trs: list[float] = []
    for idx in range(1, len(candles)):
        cur = candles[idx]
        prev_close = candles[idx - 1].close
        tr = max(
            cur.high - cur.low,
            abs(cur.high - prev_close),
            abs(cur.low - prev_close),
        )
        trs.append(tr)

    recent = trs[-period:]
    if not recent:
        return 0.0
    return sum(recent) / len(recent)


def _parse_rollover_hhmm(rollover_hhmm: str) -> tuple[int, int]:
    parts = rollover_hhmm.strip().split(":")
    return int(parts[0]), int(parts[1])


def trading_date_for_timestamp(
    dt_utc: datetime,
    tz_name: str = "America/New_York",
    rollover_hhmm: str = "17:00",
) -> date:
    """Map a UTC candle timestamp to its DST-aware trading date (rolls at 17:00 NY)."""
    aware_utc = dt_utc if dt_utc.tzinfo is not None else dt_utc.replace(tzinfo=timezone.utc)
    local_dt = aware_utc.astimezone(ZoneInfo(tz_name))
    roll_h, roll_m = _parse_rollover_hhmm(rollover_hhmm)
    if (local_dt.hour, local_dt.minute) >= (roll_h, roll_m):
        return local_dt.date() + timedelta(days=1)
    return local_dt.date()


def trading_week_start_for_date(trading_date: date) -> date:
    """Return the Monday date of the trading week containing `trading_date`."""
    return trading_date - timedelta(days=trading_date.weekday())


def _aggregate_candle_group(group: Sequence[Candle], label_date: date | None = None) -> Candle:
    return Candle(
        time_utc=group[0].time_utc,
        open=group[0].open,
        high=max(c.high for c in group),
        low=min(c.low for c in group),
        close=group[-1].close,
        volume=sum(c.volume for c in group),
        label_date=label_date,
    )


# A bucket whose first hourly bar starts later than this after its expected start is partial.
# 3h covers normal market re-open lag after the rollover break (e.g. GOLD re-opens 1h late).
_BUCKET_START_TOLERANCE = timedelta(hours=3)


def _expected_bucket_start_utc(trading_date: date, tz_name: str, rollover_hhmm: str) -> datetime:
    """UTC instant when `trading_date` begins: previous calendar day at the rollover time (DST-aware)."""
    roll_h, roll_m = _parse_rollover_hhmm(rollover_hhmm)
    prev = trading_date - timedelta(days=1)
    local_start = datetime(prev.year, prev.month, prev.day, roll_h, roll_m, tzinfo=ZoneInfo(tz_name))
    return local_start.astimezone(timezone.utc)


def _first_bucket_is_partial(
    first_key: date,
    first_bar: Candle,
    tz_name: str,
    rollover_hhmm: str,
) -> bool:
    expected = _expected_bucket_start_utc(first_key, tz_name, rollover_hhmm)
    return first_bar.time_utc > expected + _BUCKET_START_TOLERANCE


def resample_daily_from_hourly(
    hourly_candles: Sequence[Candle],
    tz_name: str = "America/New_York",
    rollover_hhmm: str = "17:00",
    drop_incomplete_first: bool = False,
) -> list[Candle]:
    """Build Daily BID candles from sorted hourly candles using a 17:00 NY trading-day rollover."""
    if not hourly_candles:
        return []
    ordered = sorted(hourly_candles, key=lambda c: c.time_utc)
    buckets: dict[date, list[Candle]] = {}
    for c in ordered:
        t_date = trading_date_for_timestamp(c.time_utc, tz_name=tz_name, rollover_hhmm=rollover_hhmm)
        buckets.setdefault(t_date, []).append(c)

    keys = sorted(buckets)
    if drop_incomplete_first and len(keys) > 1:
        if _first_bucket_is_partial(keys[0], buckets[keys[0]][0], tz_name, rollover_hhmm):
            keys = keys[1:]
    return [_aggregate_candle_group(buckets[k], label_date=k) for k in keys]


def resample_weekly_from_hourly(
    hourly_candles: Sequence[Candle],
    tz_name: str = "America/New_York",
    rollover_hhmm: str = "17:00",
    drop_incomplete_first: bool = False,
) -> list[Candle]:
    """Build Weekly BID candles from sorted hourly candles (week opens Sun 17:00 NY)."""
    if not hourly_candles:
        return []
    ordered = sorted(hourly_candles, key=lambda c: c.time_utc)
    buckets: dict[date, list[Candle]] = {}
    for c in ordered:
        t_date = trading_date_for_timestamp(c.time_utc, tz_name=tz_name, rollover_hhmm=rollover_hhmm)
        w_start = trading_week_start_for_date(t_date)
        buckets.setdefault(w_start, []).append(c)

    keys = sorted(buckets)
    if drop_incomplete_first and len(keys) > 1:
        if _first_bucket_is_partial(keys[0], buckets[keys[0]][0], tz_name, rollover_hhmm):
            keys = keys[1:]
    return [_aggregate_candle_group(buckets[k], label_date=k) for k in keys]


def resample_monthly_from_weekly(
    weekly_candles: Sequence[Candle],
    *,
    drop_incomplete_first: bool = True,
) -> list[Candle]:
    """Resample full weekly BID candles into calendar-month OHLCV candles for Monthly FVG detection."""
    if not weekly_candles:
        return []
    buckets: dict[tuple[int, int], list[Candle]] = {}
    for c in weekly_candles:
        d = c.label_date or c.time_utc.date()
        key = (d.year, d.month)
        buckets.setdefault(key, []).append(c)
    keys = sorted(buckets)
    if drop_incomplete_first and len(keys) > 2:
        keys = keys[1:]
    result: list[Candle] = []
    for yr, mo in keys:
        grp = buckets[(yr, mo)]
        result.append(_aggregate_candle_group(grp, label_date=date(yr, mo, 1)))
    return result
