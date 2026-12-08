"""Stage 4: Closed-5m signal detection (Breakout, Continuation, Reversal),
Move Quality, Path Quality, Confluence Score, and Extra Context (BID prices only).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Sequence
from zoneinfo import ZoneInfo

from market_bot.candles import Candle
from market_bot.config import Stage4Config
from market_bot.levels import FVGZone, PriceLevel, detect_unfilled_fvgs

KEY_LEVEL_CODES: frozenset[str] = frozenset(
    {"PDH", "PDL", "WH", "WL", "CDH", "CDL", "W.Open", "NY 00:00", "ATH", "EQH", "EQL"}
)
SESSION_LEVEL_CODES: frozenset[str] = frozenset({"Asia H", "Asia L", "London H", "London L"})


@dataclass(frozen=True)
class MoveQuality:
    """5-point quality score of the directional impulse/move (alert from 4/5)."""

    score: int
    avg_body_ratio: float
    has_fvg: bool
    direction_ratio: float
    avg_overlap: float
    efficiency_ratio: float
    checks: tuple[str, ...]


@dataclass(frozen=True)
class PathQuality:
    """Obstacle and room-to-target analysis between entry and target."""

    is_clean: bool
    consolidations: int
    large_wicks: int
    first_obstacle_r: float
    target_price: float
    obstacle_note: str = ""

    @property
    def label(self) -> str:
        return "clean" if self.is_clean else "crowded"


@dataclass(frozen=True)
class ConfluenceBreakdown:
    """Ranking score out of 10 (send from 5). Ranking only, NOT a win probability."""

    score: int
    components: tuple[str, ...]


@dataclass(frozen=True)
class ExtraContext:
    """Supplementary market context attached to a 5m signal."""

    zone_position: str  # "Premium", "Discount", "Equilibrium"
    zone_pct: float | None
    killzone: str
    adr_used_pct: float | None
    smt_note: str | None = None
    m1_rejection_note: str | None = None


@dataclass(frozen=True)
class SignalAlert:
    """Complete Stage 4 closed-5m signal payload."""

    epic: str
    signal_type: str  # "BREAKOUT", "CONTINUATION", "REVERSAL"
    direction: str  # "bullish" or "bearish"
    time_utc: datetime
    entry_price: float
    stop_loss: float
    target_price: float
    atr: float
    move_quality: MoveQuality
    path_quality: PathQuality
    confluence: ConfluenceBreakdown
    context: ExtraContext
    consolidation_box: tuple[int, int, float, float] | None = None  # (start_idx, end_idx, low, high)
    sweep_point: tuple[int, float] | None = None  # (candle_idx, sweep_price)
    mss_level: float | None = None
    trigger_fvg: FVGZone | None = None


def compute_m5_atr(candles: Sequence[Candle], period: int = 14) -> float:
    """Average candle range (high - low) over the last `period` closed 5m candles."""
    if not candles:
        return 0.0
    window = candles[-period:] if len(candles) >= period else candles
    ranges = [max(c.high - c.low, 0.0) for c in window]
    return sum(ranges) / len(ranges) if ranges else 0.0


def _candle_body(c: Candle) -> float:
    return abs(c.close - c.open)


def _candle_range(c: Candle) -> float:
    return max(c.high - c.low, 0.0)


def _is_direction_candle(c: Candle, direction: str) -> bool:
    return c.close > c.open if direction == "bullish" else c.close < c.open


def _is_rejection_candle(
    c: Candle,
    direction: str,
    min_wick_ratio: float = 0.50,
    close_third: float = 0.6667,
) -> bool:
    """True when candle shows a strong rejection wick >= 50% and closes in the favourable third."""
    rng = _candle_range(c)
    if rng <= 1e-12:
        return False
    if direction == "bullish":
        lower_wick = min(c.open, c.close) - c.low
        wick_ratio = lower_wick / rng
        close_pos = (c.close - c.low) / rng
        return wick_ratio >= min_wick_ratio and close_pos >= close_third
    upper_wick = c.high - max(c.open, c.close)
    wick_ratio = upper_wick / rng
    close_pos = (c.high - c.close) / rng
    return wick_ratio >= min_wick_ratio and close_pos >= close_third


def evaluate_move_quality(
    candles: Sequence[Candle],
    direction: str,
    atr: float,
    cfg: Stage4Config,
) -> MoveQuality:
    """Score a directional move out of 5 using the 5 Stage 4 criteria."""
    if not candles:
        return MoveQuality(0, 0.0, False, 0.0, 1.0, 0.0, ())

    window = list(candles[-cfg.move_quality_window :])
    n = len(window)

    # 1. Average body >= 60% of candle range
    body_ratios = [_candle_body(c) / _candle_range(c) for c in window if _candle_range(c) > 1e-12]
    avg_body_ratio = sum(body_ratios) / len(body_ratios) if body_ratios else 0.0

    # 2. At least 1 directional FVG in the window
    min_gap = max(atr * 0.15, 0.0)
    has_fvg = False
    for i in range(1, n - 1):
        prev_c = window[i - 1]
        next_c = window[i + 1]
        if direction == "bullish" and next_c.low > prev_c.high and (next_c.low - prev_c.high) >= min_gap:
            has_fvg = True
            break
        if direction == "bearish" and prev_c.low > next_c.high and (prev_c.low - next_c.high) >= min_gap:
            has_fvg = True
            break

    # 3. >= 70% of candles in the move direction
    in_dir = sum(1 for c in window if _is_direction_candle(c, direction))
    direction_ratio = in_dir / n if n > 0 else 0.0

    # 4. Little overlap between consecutive candles
    overlaps: list[float] = []
    for i in range(1, n):
        a, b = window[i - 1], window[i]
        ov = max(0.0, min(a.high, b.high) - max(a.low, b.low))
        denom = min(_candle_range(a), _candle_range(b))
        overlaps.append(ov / denom if denom > 1e-12 else 0.0)
    avg_overlap = sum(overlaps) / len(overlaps) if overlaps else 0.0

    # 5. Efficiency Ratio >= 0.60
    net_move = (window[-1].close - window[0].open) if direction == "bullish" else (window[0].open - window[-1].close)
    net_move = max(0.0, net_move)
    path_steps = abs(window[0].close - window[0].open) + sum(
        abs(window[i].close - window[i - 1].close) for i in range(1, n)
    )
    er = (net_move / path_steps) if path_steps > 1e-12 else 0.0

    score = 0
    passed: list[str] = []
    if avg_body_ratio >= cfg.move_quality_body_ratio:
        score += 1
        passed.append(f"body {avg_body_ratio * 100:.0f}%")
    if has_fvg:
        score += 1
        passed.append("FVG")
    if direction_ratio >= cfg.move_quality_direction_ratio:
        score += 1
        passed.append(f"dir {direction_ratio * 100:.0f}%")
    if avg_overlap <= cfg.move_quality_max_overlap:
        score += 1
        passed.append(f"overlap {avg_overlap * 100:.0f}%")
    if er >= cfg.move_quality_min_er:
        score += 1
        passed.append(f"ER {er:.2f}")

    return MoveQuality(
        score=score,
        avg_body_ratio=avg_body_ratio,
        has_fvg=has_fvg,
        direction_ratio=direction_ratio,
        avg_overlap=avg_overlap,
        efficiency_ratio=er,
        checks=tuple(passed),
    )


def evaluate_path_quality(
    candles: Sequence[Candle],
    entry: float,
    stop_loss: float,
    direction: str,
    opposing_zones: Sequence[tuple[float, str]],
    cfg: Stage4Config,
) -> PathQuality:
    """Measure obstacles between entry and target; < 1.5R = crowded, >= 1.5R = clean."""
    risk = abs(entry - stop_loss)
    if risk <= 1e-12:
        return PathQuality(False, 0, 0, 0.0, entry, "zero risk")

    sign = 1.0 if direction == "bullish" else -1.0
    target = entry + sign * cfg.path_default_target_r * risk
    lo_path = min(entry, target)
    hi_path = max(entry, target)

    def _dist_r(price: float) -> float:
        return (price - entry) / risk if direction == "bullish" else (entry - price) / risk

    # Exclude the last few trigger candles when scanning prior structure for path obstacles
    hist = list(candles[:-4]) if len(candles) > 10 else []

    consolidations = 0
    large_wicks = 0
    first_obs_r = cfg.path_default_target_r
    obs_note = "clear"

    # 1. Opposing HTF zones / key levels inside (entry, target)
    for zone_price, label in opposing_zones:
        d_r = _dist_r(zone_price)
        if 0.05 < d_r < first_obs_r:
            first_obs_r = d_r
            obs_note = label

    # 2. Consolidations (6+ overlapping candles) whose band sits in (entry, target)
    min_bars = max(cfg.path_consolidation_bars, 3)
    i = 0
    while i <= len(hist) - min_bars:
        run_end = i + 1
        while run_end < len(hist):
            prev_c = hist[run_end - 1]
            cur_c = hist[run_end]
            overlap = min(prev_c.high, cur_c.high) - max(prev_c.low, cur_c.low)
            if overlap > 0.0:
                run_end += 1
            else:
                break
        run_len = run_end - i
        if run_len >= min_bars:
            cluster = hist[i:run_end]
            c_low = min(c.low for c in cluster)
            c_high = max(c.high for c in cluster)
            # Check if this consolidation sits inside the path corridor
            if c_high > lo_path and c_low < hi_path:
                consolidations += 1
                near_edge = c_low if direction == "bullish" else c_high
                d_r = _dist_r(near_edge)
                if 0.05 < d_r < first_obs_r:
                    first_obs_r = d_r
                    obs_note = f"consol({run_len}b)"
            i = run_end
        else:
            i += 1

    # 3. Large opposing wicks (>= 50% of range) inside the path corridor
    for c in hist:
        rng = _candle_range(c)
        if rng <= 1e-12:
            continue
        if direction == "bullish":
            upper_wick = c.high - max(c.open, c.close)
            if (upper_wick / rng) >= cfg.path_large_wick_ratio and lo_path < c.high < hi_path:
                large_wicks += 1
                d_r = _dist_r(max(c.open, c.close))
                if 0.05 < d_r < first_obs_r:
                    first_obs_r = d_r
                    obs_note = "large wick"
        else:
            lower_wick = min(c.open, c.close) - c.low
            if (lower_wick / rng) >= cfg.path_large_wick_ratio and lo_path < c.low < hi_path:
                large_wicks += 1
                d_r = _dist_r(min(c.open, c.close))
                if 0.05 < d_r < first_obs_r:
                    first_obs_r = d_r
                    obs_note = "large wick"

    is_clean = first_obs_r >= cfg.path_clean_min_r
    return PathQuality(
        is_clean=is_clean,
        consolidations=consolidations,
        large_wicks=large_wicks,
        first_obstacle_r=round(first_obs_r, 2),
        target_price=target,
        obstacle_note=obs_note,
    )


def _range_near_fvg(lo: float, hi: float, fvgs: Sequence[FVGZone], tol: float) -> bool:
    for z in fvgs:
        if (z.low - tol) <= hi and (z.high + tol) >= lo:
            return True
    return False


def _range_near_level(
    lo: float,
    hi: float,
    levels: Sequence[PriceLevel],
    codes: frozenset[str],
    tol: float,
) -> PriceLevel | None:
    for lv in levels:
        lv_codes = set(lv.code.split("/"))
        if lv_codes & codes and (lo - tol) <= lv.price <= (hi + tol):
            return lv
    return None


def evaluate_confluence(
    *,
    entry: float,
    atr: float,
    weekly_fvgs: Sequence[FVGZone],
    daily_fvgs: Sequence[FVGZone],
    h1_fvgs: Sequence[FVGZone],
    m15_fvgs: Sequence[FVGZone],
    all_levels: Sequence[PriceLevel],
    path_quality: PathQuality,
    cfg: Stage4Config,
    zone_low: float | None = None,
    zone_high: float | None = None,
) -> ConfluenceBreakdown:
    """Compute the 10-point Confluence Score (ranking only, NOT win probability)."""
    tol = max(atr * cfg.confluence_zone_tolerance_atr, 1e-6)
    lo = min(entry, zone_low) if zone_low is not None else entry
    hi = max(entry, zone_high) if zone_high is not None else entry
    score = 0
    parts: list[str] = []

    if _range_near_fvg(lo, hi, weekly_fvgs, tol) or _range_near_fvg(lo, hi, daily_fvgs, tol):
        score += 3
        parts.append("W/D FVG +3")

    if _range_near_fvg(lo, hi, h1_fvgs, tol):
        score += 2
        parts.append("1H FVG +2")

    key_lv = _range_near_level(lo, hi, all_levels, KEY_LEVEL_CODES, tol)
    if key_lv is not None:
        score += 2
        parts.append(f"{key_lv.code} +2")

    sess_lv = _range_near_level(lo, hi, all_levels, SESSION_LEVEL_CODES, tol)
    if sess_lv is not None:
        score += 1
        parts.append(f"{sess_lv.code} +1")

    if _range_near_fvg(lo, hi, m15_fvgs, tol):
        score += 1
        parts.append("15m FVG +1")

    if path_quality.is_clean:
        score += 1
        parts.append("Clean Path +1")

    return ConfluenceBreakdown(score=min(score, 10), components=tuple(parts))


def compute_premium_discount(
    entry: float,
    h1_candles: Sequence[Candle],
    daily_candles: Sequence[Candle],
) -> tuple[str, float | None]:
    """Classify entry into Premium (>55%), Discount (<45%), or Equilibrium relative to dealing range."""
    ref_candles = h1_candles[-48:] if len(h1_candles) >= 12 else daily_candles[-5:]
    if not ref_candles:
        return "Equilibrium", None
    hi = max(c.high for c in ref_candles)
    lo = min(c.low for c in ref_candles)
    span = hi - lo
    if span <= 1e-12:
        return "Equilibrium", 50.0
    pct = max(0.0, min(100.0, ((entry - lo) / span) * 100.0))
    if pct >= 55.0:
        return "Premium", round(pct, 1)
    if pct <= 45.0:
        return "Discount", round(pct, 1)
    return "Equilibrium", round(pct, 1)


def detect_killzone(dt_utc: datetime) -> str:
    """DST-aware ICT Killzone classification in America/New_York."""
    aware = dt_utc if dt_utc.tzinfo is not None else dt_utc.replace(tzinfo=timezone.utc)
    ny_t = aware.astimezone(ZoneInfo("America/New_York")).time()
    if time(20, 0) <= ny_t or ny_t < time(0, 0):
        return "Asia KZ"
    if time(2, 0) <= ny_t < time(5, 0):
        return "London KZ"
    if time(7, 0) <= ny_t < time(10, 0):
        return "NY AM KZ"
    if time(13, 30) <= ny_t < time(16, 0):
        return "NY PM KZ"
    return "Off-KZ"


def detect_smt_divergence(
    us100_candles: Sequence[Candle],
    us500_candles: Sequence[Candle],
    lookback: int = 24,
) -> str | None:
    """Detect Bullish or Bearish SMT divergence between US100 and US500 closed 5m candles."""
    if len(us100_candles) < 8 or len(us500_candles) < 8:
        return None

    # Align by timestamp
    map_500 = {c.time_utc: c for c in us500_candles[-lookback * 2 :]}
    aligned: list[tuple[Candle, Candle]] = []
    for c100 in us100_candles[-lookback:]:
        c500 = map_500.get(c100.time_utc)
        if c500 is not None:
            aligned.append((c100, c500))

    if len(aligned) < 8:
        return None

    mid = len(aligned) // 2
    first_half = aligned[:mid]
    second_half = aligned[mid:]

    hi100_1 = max(a.high for a, _ in first_half)
    hi100_2 = max(a.high for a, _ in second_half)
    hi500_1 = max(b.high for _, b in first_half)
    hi500_2 = max(b.high for _, b in second_half)

    lo100_1 = min(a.low for a, _ in first_half)
    lo100_2 = min(a.low for a, _ in second_half)
    lo500_1 = min(b.low for _, b in first_half)
    lo500_2 = min(b.low for _, b in second_half)

    # Bearish SMT: one makes Higher High while the other makes Lower High
    if (hi100_2 > hi100_1 and hi500_2 < hi500_1) or (hi100_2 < hi100_1 and hi500_2 > hi500_1):
        return "Bearish SMT (US100/US500)"

    # Bullish SMT: one makes Lower Low while the other makes Higher Low
    if (lo100_2 < lo100_1 and lo500_2 > lo500_1) or (lo100_2 > lo100_1 and lo500_2 < lo500_1):
        return "Bullish SMT (US100/US500)"

    return None


def check_m1_rejection_note(
    m1_closed_candles: Sequence[Candle],
    direction: str,
    min_wick_ratio: float = 0.50,
) -> str | None:
    """Extra 1m rejection confirmation note ONLY (never triggers a signal alone)."""
    if not m1_closed_candles:
        return None
    recent = m1_closed_candles[-3:]
    for c in reversed(recent):
        if _is_rejection_candle(c, direction, min_wick_ratio=min_wick_ratio):
            return "1m rejection confirmed"
    return None


def _collect_opposing_zones(
    direction: str,
    entry: float,
    weekly_fvgs: Sequence[FVGZone],
    daily_fvgs: Sequence[FVGZone],
    h1_fvgs: Sequence[FVGZone],
    all_levels: Sequence[PriceLevel],
) -> list[tuple[float, str]]:
    opp_dir = "bearish" if direction == "bullish" else "bullish"
    zones: list[tuple[float, str]] = []
    for tf_tag, fvgs in (("W-FVG", weekly_fvgs), ("D-FVG", daily_fvgs), ("1H-FVG", h1_fvgs)):
        for z in fvgs:
            if z.direction == opp_dir:
                edge = z.low if direction == "bullish" else z.high
                zones.append((edge, tf_tag))
    for lv in all_levels:
        if (direction == "bullish" and lv.price > entry) or (direction == "bearish" and lv.price < entry):
            zones.append((lv.price, lv.code))
    return zones


def detect_breakout_signal(
    *,
    epic: str,
    closed_m5: Sequence[Candle],
    atr: float,
    cfg: Stage4Config,
) -> tuple[str, float, float, tuple[int, int, float, float], FVGZone, Sequence[Candle]] | None:
    """Signal A (Breakout): 12+ candle consolidation, close outside, impulse body >= 1.5*ATR & >= 60%, FVG >= 0.3*ATR."""
    min_bars = cfg.breakout_consolidation_bars
    if len(closed_m5) < min_bars + 3 or atr <= 1e-12:
        return None

    c_prev = closed_m5[-3]
    c_imp = closed_m5[-2]
    c_conf = closed_m5[-1]

    imp_rng = _candle_range(c_imp)
    imp_body = _candle_body(c_imp)
    if imp_rng <= 1e-12:
        return None
    if imp_body < cfg.breakout_impulse_body_atr * atr:
        return None
    if (imp_body / imp_rng) < cfg.breakout_impulse_body_ratio:
        return None

    direction = "bullish" if c_imp.close > c_imp.open else "bearish"

    # Check 3-candle FVG created by the impulse (c_prev, c_imp, c_conf)
    if direction == "bullish":
        gap = c_conf.low - c_prev.high
        if gap < cfg.breakout_fvg_min_atr * atr:
            return None
        fvg = FVGZone("bullish", c_prev.high, c_conf.low, c_imp.time_utc, len(closed_m5) - 2, "5m")
    else:
        gap = c_prev.low - c_conf.high
        if gap < cfg.breakout_fvg_min_atr * atr:
            return None
        fvg = FVGZone("bearish", c_conf.high, c_prev.low, c_imp.time_utc, len(closed_m5) - 2, "5m")

    # Consolidation window immediately preceding the impulse candle
    box_start = len(closed_m5) - 2 - min_bars
    box_end = len(closed_m5) - 3
    box_candles = closed_m5[box_start : box_end + 1]
    box_high = max(c.high for c in box_candles)
    box_low = min(c.low for c in box_candles)
    if (box_high - box_low) > cfg.breakout_consolidation_max_atr * atr:
        return None

    # Close outside the consolidation box
    if direction == "bullish":
        if not (c_imp.close > box_high and c_conf.close > box_high):
            return None
        entry = c_conf.close
        stop_loss = min(c_imp.low, box_low) - 0.15 * atr
    else:
        if not (c_imp.close < box_low and c_conf.close < box_low):
            return None
        entry = c_conf.close
        stop_loss = max(c_imp.high, box_high) + 0.15 * atr

    move_slice = closed_m5[-3:]
    return direction, entry, stop_loss, (box_start, box_end, box_low, box_high), fvg, move_slice


def detect_continuation_signal(
    *,
    epic: str,
    closed_m5: Sequence[Candle],
    atr: float,
    cfg: Stage4Config,
) -> tuple[str, float, float, FVGZone, Sequence[Candle]] | None:
    """Signal B (Continuation): pullback into unfilled 5m FVG / 50% midpoint, no close beyond, rejection candle."""
    if len(closed_m5) < 8 or atr <= 1e-12:
        return None

    # Detect unfilled 5m FVGs strictly prior to the last closed candle
    prior = closed_m5[:-1]
    last_c = closed_m5[-1]
    fvgs = detect_unfilled_fvgs(
        prior,
        timeframe="5m",
        atr=atr,
        min_size_atr=0.20,
        fill_mode="full",
        current_bid=None,
    )
    if not fvgs:
        return None

    # Prefer the most recent matching unfilled FVG
    for z in reversed(fvgs):
        if z.direction == "bullish":
            touched_fvg = last_c.low <= z.high and last_c.high >= z.low
            no_close_beyond = last_c.close >= z.low
            if touched_fvg and no_close_beyond and _is_rejection_candle(
                last_c,
                "bullish",
                min_wick_ratio=cfg.continuation_rejection_wick_ratio,
                close_third=cfg.continuation_close_third,
            ):
                entry = last_c.close
                stop_loss = min(last_c.low, z.low) - 0.15 * atr
                # Evaluate Move Quality on the impulse that formed the FVG
                start_i = max(0, z.candle_index - 2)
                end_i = min(len(prior), z.candle_index + 3)
                return "bullish", entry, stop_loss, z, prior[start_i:end_i]
        else:
            touched_fvg = last_c.high >= z.low and last_c.low <= z.high
            no_close_beyond = last_c.close <= z.high
            if touched_fvg and no_close_beyond and _is_rejection_candle(
                last_c,
                "bearish",
                min_wick_ratio=cfg.continuation_rejection_wick_ratio,
                close_third=cfg.continuation_close_third,
            ):
                entry = last_c.close
                stop_loss = max(last_c.high, z.high) + 0.15 * atr
                start_i = max(0, z.candle_index - 2)
                end_i = min(len(prior), z.candle_index + 3)
                return "bearish", entry, stop_loss, z, prior[start_i:end_i]

    return None


def detect_reversal_signal(
    *,
    epic: str,
    closed_m5: Sequence[Candle],
    atr: float,
    weekly_fvgs: Sequence[FVGZone],
    daily_fvgs: Sequence[FVGZone],
    h1_fvgs: Sequence[FVGZone],
    all_levels: Sequence[PriceLevel],
    cfg: Stage4Config,
) -> tuple[str, float, float, tuple[int, float], float, FVGZone, Sequence[Candle]] | None:
    """Signal C (Reversal): fast clean move into strong HTF zone -> liquidity sweep -> MSS with opposing FVG."""
    if len(closed_m5) < 16 or atr <= 1e-12:
        return None

    c_prev = closed_m5[-3]
    c_imp = closed_m5[-2]
    c_conf = closed_m5[-1]

    min_fvg = max(atr * 0.20, 0.0)
    tol = max(atr * cfg.reversal_zone_proximity_atr, 1e-6)

    htf_fvgs = list(weekly_fvgs) + list(daily_fvgs) + list(h1_fvgs)

    def _in_strong_htf_zone(price: float) -> bool:
        if _range_near_fvg(price, price, htf_fvgs, tol):
            return True
        if _range_near_level(price, price, all_levels, KEY_LEVEL_CODES, tol) is not None:
            return True
        return False

    # Check Bearish Reversal (fast bullish move into HTF zone -> sweep high -> bearish MSS + bearish FVG)
    if c_prev.low > c_conf.high and (c_prev.low - c_conf.high) >= min_fvg:
        recent_slice = closed_m5[-8:-2]
        if recent_slice:
            sweep_rel_idx = max(range(len(recent_slice)), key=lambda idx: recent_slice[idx].high)
            sweep_idx = len(closed_m5) - 8 + sweep_rel_idx
            sweep_high = closed_m5[sweep_idx].high
            prior_ref = closed_m5[max(0, sweep_idx - 12) : sweep_idx]
            if prior_ref and sweep_high > max(c.high for c in prior_ref) and _in_strong_htf_zone(sweep_high):
                # Fast clean bullish move leading into the sweep (best window of 4..move_quality_window bars)
                best_approach = closed_m5[max(0, sweep_idx - cfg.move_quality_window + 1) : sweep_idx + 1]
                approach_mq = evaluate_move_quality(best_approach, "bullish", atr, cfg)
                for win_len in range(4, cfg.move_quality_window + 1):
                    cand_slice = closed_m5[max(0, sweep_idx - win_len + 1) : sweep_idx + 1]
                    if len(cand_slice) >= 4:
                        cand_mq = evaluate_move_quality(cand_slice, "bullish", atr, cfg)
                        if cand_mq.score > approach_mq.score:
                            approach_mq = cand_mq
                            best_approach = cand_slice
                # MSS: close below the internal low at/immediately around the sweep
                mss_window = closed_m5[max(0, sweep_idx - 1) : len(closed_m5) - 2]
                mss_level = min(c.low for c in mss_window) if mss_window else c_prev.low
                if approach_mq.score >= cfg.move_quality_min_score and (
                    c_imp.close < mss_level or c_conf.close < mss_level
                ):
                    fvg = FVGZone("bearish", c_conf.high, c_prev.low, c_imp.time_utc, len(closed_m5) - 2, "5m")
                    entry = c_conf.close
                    stop_loss = sweep_high + 0.15 * atr
                    return "bearish", entry, stop_loss, (sweep_idx, sweep_high), mss_level, fvg, best_approach

    # Check Bullish Reversal (fast bearish move into HTF zone -> sweep low -> bullish MSS + bullish FVG)
    if c_conf.low > c_prev.high and (c_conf.low - c_prev.high) >= min_fvg:
        recent_slice = closed_m5[-8:-2]
        if recent_slice:
            sweep_rel_idx = min(range(len(recent_slice)), key=lambda idx: recent_slice[idx].low)
            sweep_idx = len(closed_m5) - 8 + sweep_rel_idx
            sweep_low = closed_m5[sweep_idx].low
            prior_ref = closed_m5[max(0, sweep_idx - 12) : sweep_idx]
            if prior_ref and sweep_low < min(c.low for c in prior_ref) and _in_strong_htf_zone(sweep_low):
                best_approach = closed_m5[max(0, sweep_idx - cfg.move_quality_window + 1) : sweep_idx + 1]
                approach_mq = evaluate_move_quality(best_approach, "bearish", atr, cfg)
                for win_len in range(4, cfg.move_quality_window + 1):
                    cand_slice = closed_m5[max(0, sweep_idx - win_len + 1) : sweep_idx + 1]
                    if len(cand_slice) >= 4:
                        cand_mq = evaluate_move_quality(cand_slice, "bearish", atr, cfg)
                        if cand_mq.score > approach_mq.score:
                            approach_mq = cand_mq
                            best_approach = cand_slice
                mss_window = closed_m5[max(0, sweep_idx - 1) : len(closed_m5) - 2]
                mss_level = max(c.high for c in mss_window) if mss_window else c_prev.high
                if approach_mq.score >= cfg.move_quality_min_score and (
                    c_imp.close > mss_level or c_conf.close > mss_level
                ):
                    fvg = FVGZone("bullish", c_prev.high, c_conf.low, c_imp.time_utc, len(closed_m5) - 2, "5m")
                    entry = c_conf.close
                    stop_loss = sweep_low - 0.15 * atr
                    return "bullish", entry, stop_loss, (sweep_idx, sweep_low), mss_level, fvg, best_approach

    return None


def detect_latest_signal(
    *,
    epic: str,
    closed_m5: Sequence[Candle],
    h1_candles: Sequence[Candle],
    daily_candles: Sequence[Candle],
    weekly_fvgs: Sequence[FVGZone],
    daily_fvgs: Sequence[FVGZone],
    h1_fvgs: Sequence[FVGZone],
    m15_fvgs: Sequence[FVGZone],
    all_levels: Sequence[PriceLevel],
    cfg: Stage4Config,
    adr_used_pct: float | None = None,
    us500_closed_m5: Sequence[Candle] | None = None,
    m1_closed: Sequence[Candle] | None = None,
    enforce_thresholds: bool = True,
) -> SignalAlert | None:
    """Evaluate all 3 Stage 4 signals on closed 5m candles and return the best qualifying SignalAlert."""
    if len(closed_m5) < 12:
        return None

    atr = compute_m5_atr(closed_m5, period=cfg.atr_period)
    if atr <= 1e-12:
        return None

    last_time = closed_m5[-1].time_utc
    candidates: list[SignalAlert] = []

    def _build_alert(
        signal_type: str,
        direction: str,
        entry: float,
        stop_loss: float,
        move_slice: Sequence[Candle],
        move_dir: str,
        consolidation_box: tuple[int, int, float, float] | None = None,
        sweep_point: tuple[int, float] | None = None,
        mss_level: float | None = None,
        trigger_fvg: FVGZone | None = None,
    ) -> SignalAlert | None:
        mq = evaluate_move_quality(move_slice, move_dir, atr, cfg)
        if enforce_thresholds and mq.score < cfg.move_quality_min_score:
            return None

        opp_zones = _collect_opposing_zones(direction, entry, weekly_fvgs, daily_fvgs, h1_fvgs, all_levels)
        pq = evaluate_path_quality(closed_m5, entry, stop_loss, direction, opp_zones, cfg)
        zone_lo = min(entry, stop_loss)
        zone_hi = max(entry, stop_loss)
        if trigger_fvg is not None:
            zone_lo = min(zone_lo, trigger_fvg.low)
            zone_hi = max(zone_hi, trigger_fvg.high)
        if sweep_point is not None:
            zone_lo = min(zone_lo, sweep_point[1])
            zone_hi = max(zone_hi, sweep_point[1])
        conf = evaluate_confluence(
            entry=entry,
            atr=atr,
            weekly_fvgs=weekly_fvgs,
            daily_fvgs=daily_fvgs,
            h1_fvgs=h1_fvgs,
            m15_fvgs=m15_fvgs,
            all_levels=all_levels,
            path_quality=pq,
            cfg=cfg,
            zone_low=zone_lo,
            zone_high=zone_hi,
        )
        if enforce_thresholds and conf.score < cfg.confluence_min_score:
            return None

        zone_pos, zone_pct = compute_premium_discount(entry, h1_candles, daily_candles)
        kz = detect_killzone(last_time)
        smt_note = None
        if epic.upper() == cfg.smt_target_epic.upper() and us500_closed_m5:
            smt_note = detect_smt_divergence(closed_m5, us500_closed_m5)
        m1_note = check_m1_rejection_note(m1_closed, direction) if m1_closed else None

        ctx = ExtraContext(
            zone_position=zone_pos,
            zone_pct=zone_pct,
            killzone=kz,
            adr_used_pct=adr_used_pct,
            smt_note=smt_note,
            m1_rejection_note=m1_note,
        )
        return SignalAlert(
            epic=epic,
            signal_type=signal_type,
            direction=direction,
            time_utc=last_time,
            entry_price=entry,
            stop_loss=stop_loss,
            target_price=pq.target_price,
            atr=atr,
            move_quality=mq,
            path_quality=pq,
            confluence=conf,
            context=ctx,
            consolidation_box=consolidation_box,
            sweep_point=sweep_point,
            mss_level=mss_level,
            trigger_fvg=trigger_fvg,
        )

    # Signal A: Breakout
    brk = detect_breakout_signal(epic=epic, closed_m5=closed_m5, atr=atr, cfg=cfg)
    if brk is not None:
        direction, entry, sl, box, fvg, m_slice = brk
        alert = _build_alert(
            "BREAKOUT",
            direction,
            entry,
            sl,
            m_slice,
            direction,
            consolidation_box=box,
            trigger_fvg=fvg,
        )
        if alert is not None:
            candidates.append(alert)

    # Signal B: Continuation
    cont = detect_continuation_signal(epic=epic, closed_m5=closed_m5, atr=atr, cfg=cfg)
    if cont is not None:
        direction, entry, sl, fvg, m_slice = cont
        alert = _build_alert(
            "CONTINUATION",
            direction,
            entry,
            sl,
            m_slice,
            direction,
            trigger_fvg=fvg,
        )
        if alert is not None:
            candidates.append(alert)

    # Signal C: Reversal
    rev = detect_reversal_signal(
        epic=epic,
        closed_m5=closed_m5,
        atr=atr,
        weekly_fvgs=weekly_fvgs,
        daily_fvgs=daily_fvgs,
        h1_fvgs=h1_fvgs,
        all_levels=all_levels,
        cfg=cfg,
    )
    if rev is not None:
        direction, entry, sl, sweep_pt, mss_lv, fvg, approach = rev
        approach_dir = "bullish" if direction == "bearish" else "bearish"
        alert = _build_alert(
            "REVERSAL",
            direction,
            entry,
            sl,
            approach,
            approach_dir,
            sweep_point=sweep_pt,
            mss_level=mss_lv,
            trigger_fvg=fvg,
        )
        if alert is not None:
            candidates.append(alert)

    if not candidates:
        return None

    # Return highest confluence score (tie-break by move quality score)
    candidates.sort(key=lambda a: (a.confluence.score, a.move_quality.score), reverse=True)
    return candidates[0]
