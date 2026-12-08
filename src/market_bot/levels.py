"""Key levels, DST-aware session highs/lows, unswept liquidity, and partial/unfilled FVG detection (BID)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from market_bot.candles import Candle, compute_atr
from market_bot.config import SessionsConfig, Stage2Config

MANDATORY_LEVEL_CODES: frozenset[str] = frozenset({"PDH", "PDL", "WH", "WL"})

_CODE_PRIORITY: dict[str, int] = {
    "PDH": 0,
    "PDL": 1,
    "WH": 2,
    "WL": 3,
    "W.Open": 4,
    "CDH": 5,
    "CDL": 6,
    "ATH": 7,
    "NY 00:00": 8,
    "London H": 9,
    "London L": 10,
    "Asia H": 11,
    "Asia L": 12,
    "EQH": 13,
    "EQL": 14,
}


@dataclass(frozen=True)
class PriceLevel:
    """Horizontal reference level calculated from BID prices."""

    code: str
    label: str
    price: float
    category: str  # "day", "week", "ath", "session", "open", "equal"
    note: str = ""


@dataclass(frozen=True)
class FVGZone:
    """Unfilled or partially filled Fair Value Gap zone derived from BID candles."""

    direction: str  # "bullish" or "bearish"
    low: float
    high: float
    start_time_utc: datetime
    candle_index: int
    timeframe: str
    original_low: float | None = None
    original_high: float | None = None
    partially_filled: bool = False


@dataclass(frozen=True)
class TimeframeAnalysis:
    """Complete Stage 2 analysis payload for rendering one timeframe chart."""

    timeframe: str
    candles: list[Candle]
    current_bid: float
    atr: float
    all_levels: list[PriceLevel]
    visible_levels: list[PriceLevel]
    all_unfilled_fvgs: list[FVGZone]
    visible_fvgs: list[FVGZone]
    ath_supported: bool
    ath_note: str
    htf_fvgs: list[FVGZone] = field(default_factory=list)


def _parse_hhmm(hhmm: str) -> time:
    parts = hhmm.strip().split(":")
    return time(hour=int(parts[0]), minute=int(parts[1]))


def compute_session_high_low(
    h1_candles: Sequence[Candle],
    tz_name: str,
    start_hhmm: str,
    end_hhmm: str,
) -> tuple[float, float] | None:
    """Return (high, low) for the most recent session day using DST-aware local time."""
    if not h1_candles:
        return None
    tz = ZoneInfo(tz_name)
    start_t = _parse_hhmm(start_hhmm)
    end_t = _parse_hhmm(end_hhmm)

    by_local_date: dict[object, list[Candle]] = {}
    for candle in h1_candles:
        local_dt = candle.time_utc.astimezone(tz)
        local_t = local_dt.time()
        if start_t <= end_t:
            in_session = start_t <= local_t < end_t
        else:
            in_session = local_t >= start_t or local_t < end_t
        if in_session:
            by_local_date.setdefault(local_dt.date(), []).append(candle)

    if not by_local_date:
        return None

    latest_date = max(by_local_date)
    session_candles = by_local_date[latest_date]
    return (
        max(c.high for c in session_candles),
        min(c.low for c in session_candles),
    )


def compute_ny_midnight_open(
    h1_candles: Sequence[Candle],
    tz_name: str = "America/New_York",
    target_hhmm: str = "00:00",
) -> float | None:
    """Return the BID open of the most recent 00:00 New York candle (DST-aware)."""
    if not h1_candles:
        return None
    ny_tz = ZoneInfo(tz_name)
    target_t = _parse_hhmm(target_hhmm)

    by_ny_date: dict[object, list[tuple[datetime, Candle]]] = {}
    for candle in h1_candles:
        local_dt = candle.time_utc.astimezone(ny_tz)
        if local_dt.time() >= target_t:
            by_ny_date.setdefault(local_dt.date(), []).append((local_dt, candle))

    if not by_ny_date:
        return None

    latest_date = max(by_ny_date)
    day_candles = sorted(by_ny_date[latest_date], key=lambda item: item[0])
    return day_candles[0][1].open


def detect_equal_levels(
    candles: Sequence[Candle],
    atr: float,
    current_bid: float,
    *,
    lookback: int = 60,
    swing_window: int = 2,
    tolerance_atr: float = 0.15,
) -> list[PriceLevel]:
    """Detect unswept Equal Highs (strictly above BID) and Equal Lows (strictly below BID)."""
    closed_count = len(candles) - 1 if len(candles) > 1 else len(candles)
    if closed_count < (swing_window * 2 + 1):
        return []

    start_idx = max(0, closed_count - lookback)
    tol = max(atr * tolerance_atr, 1e-9)

    swing_highs: list[tuple[int, float]] = []
    swing_lows: list[tuple[int, float]] = []

    for full_idx in range(start_idx + swing_window, closed_count - swing_window):
        neighborhood = candles[full_idx - swing_window : full_idx + swing_window + 1]
        hi = candles[full_idx].high
        lo = candles[full_idx].low
        if hi >= max(c.high for c in neighborhood):
            swing_highs.append((full_idx, hi))
        if lo <= min(c.low for c in neighborhood):
            swing_lows.append((full_idx, lo))

    levels: list[PriceLevel] = []

    def _cluster_unswept(
        swings: list[tuple[int, float]],
        *,
        is_high: bool,
    ) -> None:
        if len(swings) < 2:
            return
        clusters: list[list[tuple[int, float]]] = []
        for idx, val in sorted(swings, key=lambda item: item[1]):
            placed = False
            for cl in clusters:
                anchor = sum(p for _, p in cl) / len(cl)
                if abs(val - anchor) <= tol:
                    cl.append((idx, val))
                    placed = True
                    break
            if not placed:
                clusters.append([(idx, val)])

        valid_candidates: list[PriceLevel] = []
        for cl in clusters:
            if len(cl) < 2:
                continue
            first_idx = min(idx for idx, _ in cl)
            last_idx = max(idx for idx, _ in cl)
            if is_high:
                level_price = max(p for _, p in cl)
                if level_price <= current_bid:
                    continue
                swept_between = any(c.high > level_price for c in candles[first_idx + 1 :])
                swept_after = any(c.high >= level_price for c in candles[last_idx + 1 :])
                if swept_between or swept_after:
                    continue
                valid_candidates.append(
                    PriceLevel(code="EQH", label="EQH", price=level_price, category="equal")
                )
            else:
                level_price = min(p for _, p in cl)
                if level_price >= current_bid:
                    continue
                swept_between = any(c.low < level_price for c in candles[first_idx + 1 :])
                swept_after = any(c.low <= level_price for c in candles[last_idx + 1 :])
                if swept_between or swept_after:
                    continue
                valid_candidates.append(
                    PriceLevel(code="EQL", label="EQL", price=level_price, category="equal")
                )

        valid_candidates.sort(key=lambda lv: abs(lv.price - current_bid))
        levels.extend(valid_candidates[:2])

    _cluster_unswept(swing_highs, is_high=True)
    _cluster_unswept(swing_lows, is_high=False)
    return levels


def compute_market_levels(
    *,
    daily_candles: Sequence[Candle],
    h1_candles: Sequence[Candle],
    weekly_candles: Sequence[Candle],
    timeframe_candles: Sequence[Candle],
    timeframe_atr: float,
    current_bid: float,
    sessions_cfg: SessionsConfig,
    stage2_cfg: Stage2Config,
    timeframe: str = "1H",
    market_snapshot: dict[str, Any] | None = None,
    ath_weekly_candles: Sequence[Candle] | None = None,
    ath_history_complete: bool | None = None,
) -> tuple[list[PriceLevel], bool, str]:
    """Compute timeframe-appropriate market levels strictly from BID prices."""
    tf = timeframe.strip().lower()
    levels: list[PriceLevel] = []

    # Weekly levels (shown on Weekly, Daily, and 1H)
    if weekly_candles:
        cur_week = weekly_candles[-1]
        levels.append(PriceLevel("WH", "Week High", cur_week.high, "week"))
        levels.append(PriceLevel("WL", "Week Low", cur_week.low, "week"))
        levels.append(PriceLevel("W.Open", "Weekly Open", cur_week.open, "open"))
    elif daily_candles:
        latest_iso_week = daily_candles[-1].time_utc.isocalendar()[:2]
        week_days = [
            c for c in daily_candles if c.time_utc.isocalendar()[:2] == latest_iso_week
        ]
        if week_days:
            levels.append(PriceLevel("WH", "Week High", max(c.high for c in week_days), "week"))
            levels.append(PriceLevel("WL", "Week Low", min(c.low for c in week_days), "week"))
            levels.append(PriceLevel("W.Open", "Weekly Open", week_days[0].open, "open"))

    # Previous Day High / Low (shown on Daily, 1H, and 5m)
    if tf in {"daily", "1h", "5m"} and len(daily_candles) >= 2:
        prev_day = daily_candles[-2]
        levels.append(PriceLevel("PDH", "Previous Day High", prev_day.high, "day"))
        levels.append(PriceLevel("PDL", "Previous Day Low", prev_day.low, "day"))

    # All-Time High check (computed for metadata across all timeframes, plotted on Weekly & 1H)
    ath_source = weekly_candles if ath_weekly_candles is None else ath_weekly_candles
    ath_supported = False
    ath_note = "no weekly history"
    ath_price: float | None = None
    if len(ath_source) >= 2:
        span_days = (ath_source[-1].time_utc - ath_source[0].time_utc).days
        span_years = span_days / 365.25
        if ath_history_complete is None:
            # Legacy rule: a result that hit the fetch cap cannot prove it is the full history.
            history_proven = len(ath_source) < stage2_cfg.weekly_fetch_max
            not_proven_note = f"capped at {len(ath_source)}w ({span_years:.1f}y)"
        else:
            # Paginated rule: complete only when the broker's real start was reached.
            history_proven = ath_history_complete
            not_proven_note = f"history not fully loaded ({len(ath_source)}w)"
        if not history_proven:
            ath_note = not_proven_note
        elif span_years < stage2_cfg.ath_min_years:
            ath_note = f"short history ({span_years:.1f}y < {stage2_cfg.ath_min_years:.1f}y)"
        else:
            ath_supported = True
            ath_price = max(c.high for c in ath_source)
            ath_note = f"since {ath_source[0].time_utc.year} ({span_years:.1f}y)"

    if tf == "daily":
        # Daily chart: ONLY PDH, PDL, WH, WL, and weekly open
        return levels, ath_supported, ath_note

    if ath_supported and ath_price is not None:
        levels.append(PriceLevel("ATH", "All-Time High", ath_price, "ath", note=ath_note))

    if tf == "weekly":
        levels.extend(
            detect_equal_levels(
                timeframe_candles,
                timeframe_atr,
                current_bid,
                lookback=stage2_cfg.equal_level_lookback,
                swing_window=stage2_cfg.equal_level_swing_window,
                tolerance_atr=stage2_cfg.equal_level_tolerance_atr,
            )
        )
        return levels, ath_supported, ath_note

    # 1H chart: CDH/CDL (merged with live snapshot high/low to match Capital.com trading-day rollover)
    hi_candidates: list[float] = [current_bid]
    lo_candidates: list[float] = [current_bid]
    if daily_candles:
        hi_candidates.append(daily_candles[-1].high)
        lo_candidates.append(daily_candles[-1].low)
    if market_snapshot:
        if market_snapshot.get("high") is not None:
            hi_candidates.append(float(market_snapshot["high"]))
        if market_snapshot.get("low") is not None:
            lo_candidates.append(float(market_snapshot["low"]))
    if hi_candidates:
        levels.append(PriceLevel("CDH", "Current Day High", max(hi_candidates), "day"))
    if lo_candidates:
        levels.append(PriceLevel("CDL", "Current Day Low", min(lo_candidates), "day"))

    # Session highs/lows & NY midnight open (1H only, DST-aware ZoneInfo)
    asia_hl = compute_session_high_low(
        h1_candles,
        sessions_cfg.asia.timezone,
        sessions_cfg.asia.start,
        sessions_cfg.asia.end,
    )
    if asia_hl is not None:
        levels.append(PriceLevel("Asia H", "Asia High", asia_hl[0], "session"))
        levels.append(PriceLevel("Asia L", "Asia Low", asia_hl[1], "session"))

    london_hl = compute_session_high_low(
        h1_candles,
        sessions_cfg.london.timezone,
        sessions_cfg.london.start,
        sessions_cfg.london.end,
    )
    if london_hl is not None:
        levels.append(PriceLevel("London H", "London High", london_hl[0], "session"))
        levels.append(PriceLevel("London L", "London Low", london_hl[1], "session"))

    ny_open = compute_ny_midnight_open(
        h1_candles,
        sessions_cfg.ny_midnight.timezone,
        sessions_cfg.ny_midnight.start,
    )
    if ny_open is not None:
        levels.append(PriceLevel("NY 00:00", "NY Midnight Open", ny_open, "open"))

    levels.extend(
        detect_equal_levels(
            timeframe_candles,
            timeframe_atr,
            current_bid,
            lookback=stage2_cfg.equal_level_lookback,
            swing_window=stage2_cfg.equal_level_swing_window,
            tolerance_atr=stage2_cfg.equal_level_tolerance_atr,
        )
    )
    return levels, ath_supported, ath_note


def detect_unfilled_fvgs(
    candles: Sequence[Candle],
    timeframe: str,
    atr: float,
    *,
    min_size_atr: float = 0.15,
    fill_mode: str = "full",
    current_bid: float | None = None,
) -> list[FVGZone]:
    """Detect unfilled and partially filled 3-candle FVGs, highlighting only the remaining portion."""
    if len(candles) < 4:
        return []

    min_gap = max(atr * min_size_atr, 0.0)
    last_closed_idx = len(candles) - 2
    zones: list[FVGZone] = []

    for i in range(1, last_closed_idx):
        prev_c = candles[i - 1]
        next_c = candles[i + 1]

        # Bullish FVG: original gap [prev_c.high, next_c.low]
        if next_c.low > prev_c.high and (next_c.low - prev_c.high) >= min_gap:
            orig_low = prev_c.high
            orig_high = next_c.low
            rem_low = orig_low
            rem_high = orig_high
            partially_filled = False
            fully_filled = False

            for j in range(i + 2, len(candles)):
                c_low = candles[j].low
                if fill_mode == "touch":
                    if c_low <= orig_high:
                        fully_filled = True
                        break
                else:
                    if c_low <= rem_low:
                        fully_filled = True
                        break
                    if c_low < rem_high:
                        rem_high = c_low
                        partially_filled = True

            if not fully_filled and current_bid is not None and fill_mode == "full":
                if current_bid <= rem_low:
                    fully_filled = True
                elif current_bid < rem_high:
                    rem_high = current_bid
                    partially_filled = True

            if not fully_filled and (rem_high - rem_low) > 1e-9:
                zones.append(
                    FVGZone(
                        direction="bullish",
                        low=rem_low,
                        high=rem_high,
                        start_time_utc=candles[i].time_utc,
                        candle_index=i,
                        timeframe=timeframe,
                        original_low=orig_low,
                        original_high=orig_high,
                        partially_filled=partially_filled,
                    )
                )

        # Bearish FVG: original gap [next_c.high, prev_c.low]
        if prev_c.low > next_c.high and (prev_c.low - next_c.high) >= min_gap:
            orig_low = next_c.high
            orig_high = prev_c.low
            rem_low = orig_low
            rem_high = orig_high
            partially_filled = False
            fully_filled = False

            for j in range(i + 2, len(candles)):
                c_high = candles[j].high
                if fill_mode == "touch":
                    if c_high >= orig_low:
                        fully_filled = True
                        break
                else:
                    if c_high >= rem_high:
                        fully_filled = True
                        break
                    if c_high > rem_low:
                        rem_low = c_high
                        partially_filled = True

            if not fully_filled and current_bid is not None and fill_mode == "full":
                if current_bid >= rem_high:
                    fully_filled = True
                elif current_bid > rem_low:
                    rem_low = current_bid
                    partially_filled = True

            if not fully_filled and (rem_high - rem_low) > 1e-9:
                zones.append(
                    FVGZone(
                        direction="bearish",
                        low=rem_low,
                        high=rem_high,
                        start_time_utc=candles[i].time_utc,
                        candle_index=i,
                        timeframe=timeframe,
                        original_low=orig_low,
                        original_high=orig_high,
                        partially_filled=partially_filled,
                    )
                )

    return zones


def select_nearest_fvgs(
    fvgs: Sequence[FVGZone],
    current_bid: float,
    n_each_side: int = 3,
) -> list[FVGZone]:
    """Return unfilled FVGs containing price plus nearest N above and N below price."""
    containing = [z for z in fvgs if z.low <= current_bid <= z.high]
    above = sorted(
        (z for z in fvgs if z.low > current_bid),
        key=lambda z: z.low - current_bid,
    )[:n_each_side]
    below = sorted(
        (z for z in fvgs if z.high < current_bid),
        key=lambda z: current_bid - z.high,
    )[:n_each_side]
    return [*containing, *above, *below]


def select_nearby_htf_fvgs(
    htf_fvgs: Sequence[FVGZone],
    visible_candles: Sequence[Candle],
    current_bid: float,
    n_each_side: int = 2,
    margin_ratio: float = 0.35,
) -> list[FVGZone]:
    """Select higher-timeframe FVGs near/overlapping the visible candle range without squashing scale."""
    if not htf_fvgs or not visible_candles:
        return []
    c_low = min(c.low for c in visible_candles)
    c_high = max(c.high for c in visible_candles)
    c_span = max(c_high - c_low, abs(current_bid) * 0.002, 1e-6)
    lo_bound = c_low - margin_ratio * c_span
    hi_bound = c_high + margin_ratio * c_span

    nearby = [z for z in htf_fvgs if z.high >= lo_bound and z.low <= hi_bound]
    if not nearby:
        return []
    return select_nearest_fvgs(nearby, current_bid=current_bid, n_each_side=n_each_side)


def select_nearest_levels(
    levels: Sequence[PriceLevel],
    current_bid: float,
    n_each_side: int = 3,
    merge_tol: float = 0.0,
    mandatory_codes: frozenset[str] | set[str] = MANDATORY_LEVEL_CODES,
) -> list[PriceLevel]:
    """Merge coinciding levels and keep nearest N above/below PLUS all mandatory levels."""
    if not levels:
        return []

    sorted_levels = sorted(
        levels,
        key=lambda lv: (lv.price, _CODE_PRIORITY.get(lv.code, 99)),
    )
    merged_clusters: list[list[PriceLevel]] = []
    for lv in sorted_levels:
        if merged_clusters and abs(lv.price - merged_clusters[-1][0].price) <= merge_tol:
            merged_clusters[-1].append(lv)
        else:
            merged_clusters.append([lv])

    merged: list[PriceLevel] = []
    for cluster in merged_clusters:
        ordered = sorted(cluster, key=lambda lv: _CODE_PRIORITY.get(lv.code, 99))
        seen_codes: list[str] = []
        seen_labels: list[str] = []
        for item in ordered:
            for c in item.code.split("/"):
                if c not in seen_codes:
                    seen_codes.append(c)
            if item.label not in seen_labels:
                seen_labels.append(item.label)
        primary = ordered[0]
        merged.append(
            PriceLevel(
                code="/".join(seen_codes),
                label=" / ".join(seen_labels),
                price=primary.price,
                category=primary.category,
                note=next((x.note for x in ordered if x.note), ""),
            )
        )

    def _is_mandatory(lv: PriceLevel) -> bool:
        return any(code in mandatory_codes for code in lv.code.split("/"))

    at_price = [lv for lv in merged if abs(lv.price - current_bid) <= merge_tol]
    above = sorted(
        (lv for lv in merged if lv.price > current_bid + merge_tol),
        key=lambda lv: lv.price - current_bid,
    )[:n_each_side]
    below = sorted(
        (lv for lv in merged if lv.price < current_bid - merge_tol),
        key=lambda lv: current_bid - lv.price,
    )[:n_each_side]
    mandatory = [lv for lv in merged if _is_mandatory(lv)]

    chosen: dict[tuple[str, float], PriceLevel] = {}
    for lv in [*at_price, *above, *below, *mandatory]:
        chosen[(lv.code, lv.price)] = lv

    return sorted(chosen.values(), key=lambda lv: lv.price, reverse=True)


def analyze_timeframe(
    *,
    timeframe: str,
    full_candles: Sequence[Candle],
    visible_count: int,
    daily_candles: Sequence[Candle],
    h1_candles: Sequence[Candle],
    weekly_candles: Sequence[Candle],
    sessions_cfg: SessionsConfig,
    stage2_cfg: Stage2Config,
    live_bid: float | None = None,
    market_snapshot: dict[str, Any] | None = None,
    ath_weekly_candles: Sequence[Candle] | None = None,
    ath_history_complete: bool | None = None,
    htf_fvgs: Sequence[FVGZone] | None = None,
) -> TimeframeAnalysis:
    """Compute BID levels, unfilled/partial FVGs, and visible chart slices for a timeframe."""
    if not full_candles:
        raise ValueError(f"Cannot analyze empty candle sequence for timeframe {timeframe}.")

    atr = compute_atr(
        full_candles[:-1] if len(full_candles) > 2 else full_candles,
        stage2_cfg.atr_period,
    )
    current_bid = float(live_bid) if live_bid is not None else full_candles[-1].close

    all_levels, ath_supported, ath_note = compute_market_levels(
        daily_candles=daily_candles,
        h1_candles=h1_candles,
        weekly_candles=weekly_candles,
        timeframe_candles=full_candles,
        timeframe_atr=atr,
        current_bid=current_bid,
        sessions_cfg=sessions_cfg,
        stage2_cfg=stage2_cfg,
        timeframe=timeframe,
        market_snapshot=market_snapshot,
        ath_weekly_candles=ath_weekly_candles,
        ath_history_complete=ath_history_complete,
    )

    visible_candles = list(full_candles[-visible_count:])
    offset = len(full_candles) - len(visible_candles)

    all_fvgs = detect_unfilled_fvgs(
        full_candles,
        timeframe=timeframe,
        atr=atr,
        min_size_atr=stage2_cfg.fvg_min_size_atr,
        fill_mode=stage2_cfg.fvg_fill_mode,
        current_bid=current_bid,
    )
    nearest_fvgs = select_nearest_fvgs(
        all_fvgs,
        current_bid=current_bid,
        n_each_side=stage2_cfg.nearest_zones_each_side,
    )
    visible_fvgs = [
        FVGZone(
            direction=z.direction,
            low=z.low,
            high=z.high,
            start_time_utc=z.start_time_utc,
            candle_index=max(0, z.candle_index - offset),
            timeframe=z.timeframe,
            original_low=z.original_low,
            original_high=z.original_high,
            partially_filled=z.partially_filled,
        )
        for z in nearest_fvgs
    ]

    tf = timeframe.strip().lower()
    if tf == "daily":
        mandatory_codes: frozenset[str] = frozenset({"PDH", "PDL", "WH", "WL", "W.Open"})
    elif tf == "weekly":
        mandatory_codes = frozenset({"WH", "WL", "W.Open"})
    else:
        mandatory_codes = MANDATORY_LEVEL_CODES

    merge_tol = max(atr * 0.02, 1e-6)
    visible_levels = select_nearest_levels(
        all_levels,
        current_bid=current_bid,
        n_each_side=stage2_cfg.nearest_zones_each_side,
        merge_tol=merge_tol,
        mandatory_codes=mandatory_codes,
    )

    selected_htf_fvgs = (
        select_nearby_htf_fvgs(htf_fvgs, visible_candles, current_bid)
        if htf_fvgs
        else []
    )

    return TimeframeAnalysis(
        timeframe=timeframe,
        candles=visible_candles,
        current_bid=current_bid,
        atr=atr,
        all_levels=all_levels,
        visible_levels=visible_levels,
        all_unfilled_fvgs=all_fvgs,
        visible_fvgs=visible_fvgs,
        ath_supported=ath_supported,
        ath_note=ath_note,
        htf_fvgs=selected_htf_fvgs,
    )
