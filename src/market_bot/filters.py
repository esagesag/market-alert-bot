"""Six-rule 'Do Not Enter' market filter engine (Stage 3)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timezone
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from market_bot.calendar_client import EconomicEvent, find_active_news_blackout
from market_bot.candles import Candle
from market_bot.config import DoNotEnterConfig


@dataclass(frozen=True)
class FilterCheck:
    """Result of a single 'Do Not Enter' check."""

    rule_id: str
    passed: bool
    label_ar: str
    detail: str
    blocked_reason_ar: str = ""


@dataclass(frozen=True)
class DoNotEnterResult:
    """Aggregated 'Do Not Enter' decision and metrics for one instrument."""

    epic: str
    allowed: bool
    checks: list[FilterCheck]
    efficiency_ratio_1h: float | None = None
    tick_volume_ratio: float | None = None
    adr_used_pct: float | None = None
    spread: float | None = None
    normal_spread: float | None = None

    @property
    def blocking_checks(self) -> list[FilterCheck]:
        return [c for c in self.checks if not c.passed]


def _parse_hhmm(hhmm: str) -> time:
    parts = hhmm.strip().split(":")
    return time(hour=int(parts[0]), minute=int(parts[1]))


def compute_efficiency_ratio(candles: Sequence[Candle], count: int = 12) -> float | None:
    """Compute Kaufman Efficiency Ratio over the last `count` closed candles.

    ER = |close[-1] - close[0]| / sum(|close[i] - close[i-1]|).
    """
    closed = list(candles[:-1]) if len(candles) > count else list(candles)
    if len(closed) < 2:
        return None
    window = closed[-count:]
    if len(window) < 2:
        return None
    net_move = abs(window[-1].close - window[0].close)
    total_path = sum(abs(window[i].close - window[i - 1].close) for i in range(1, len(window)))
    if total_path <= 1e-12:
        return 0.0
    return net_move / total_path


def compute_same_hour_tick_volume_ratio(
    hourly_candles: Sequence[Candle],
    lookback_days: int = 20,
) -> tuple[float | None, float | None, float | None]:
    """Compare latest closed HOUR CFD tick volume against average for the same UTC hour.

    Returns `(ratio, current_vol, avg_vol)`.
    """
    if len(hourly_candles) < 3:
        return None, None, None
    # Use the latest closed hourly candle (second-to-last if last is in progress)
    ref_bar = hourly_candles[-2]
    target_hour = ref_bar.time_utc.hour
    prior_same_hour = [
        c.volume
        for c in hourly_candles[:-2]
        if c.time_utc.hour == target_hour and c.volume > 0
    ][-lookback_days:]
    if not prior_same_hour:
        return None, ref_bar.volume, None
    avg_vol = sum(prior_same_hour) / len(prior_same_hour)
    if avg_vol <= 1e-9:
        return None, ref_bar.volume, avg_vol
    return ref_bar.volume / avg_vol, ref_bar.volume, avg_vol


def compute_adr_used_pct(
    daily_candles: Sequence[Candle],
    *,
    adr_period: int = 14,
    market_snapshot: dict[str, Any] | None = None,
    live_bid: float | None = None,
) -> tuple[float | None, float | None, float | None]:
    """Compute percentage of Average Daily Range already consumed today.

    Returns `(adr_used_pct, today_range, adr)`.
    """
    if len(daily_candles) < 3:
        return None, None, None
    completed = daily_candles[:-1][-adr_period:]
    ranges = [max(0.0, c.high - c.low) for c in completed]
    if not ranges:
        return None, None, None
    adr = sum(ranges) / len(ranges)
    if adr <= 1e-9:
        return None, None, adr

    cur = daily_candles[-1]
    hi_vals = [cur.high]
    lo_vals = [cur.low]
    if live_bid is not None:
        hi_vals.append(live_bid)
        lo_vals.append(live_bid)
    if market_snapshot:
        if market_snapshot.get("high") is not None:
            hi_vals.append(float(market_snapshot["high"]))
        if market_snapshot.get("low") is not None:
            lo_vals.append(float(market_snapshot["low"]))

    today_range = max(hi_vals) - min(lo_vals)
    return (today_range / adr) * 100.0, today_range, adr


def is_in_quiet_window(
    now_utc: datetime,
    tz_name: str = "Asia/Riyadh",
    start_hhmm: str = "00:30",
    end_hhmm: str = "03:00",
) -> tuple[bool, str]:
    """Check whether `now_utc` falls inside the configured quiet window (00:30–03:00 Riyadh)."""
    aware = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    local_dt = aware.astimezone(ZoneInfo(tz_name))
    local_t = local_dt.time()
    start_t = _parse_hhmm(start_hhmm)
    end_t = _parse_hhmm(end_hhmm)
    if start_t <= end_t:
        in_window = start_t <= local_t < end_t
    else:
        in_window = local_t >= start_t or local_t < end_t
    return in_window, local_dt.strftime("%H:%M")


def evaluate_do_not_enter(
    *,
    epic: str,
    now_utc: datetime,
    calendar_events: Sequence[EconomicEvent],
    calendar_currencies: Sequence[str],
    calendar_min_impact: str,
    m5_candles: Sequence[Candle],
    hourly_candles: Sequence[Candle],
    daily_candles: Sequence[Candle],
    live_spread: float | None,
    normal_spread: float | None,
    cfg: DoNotEnterConfig,
    market_snapshot: dict[str, Any] | None = None,
    live_bid: float | None = None,
) -> DoNotEnterResult:
    """Evaluate all 6 spec 'Do Not Enter' rules for one asset."""
    checks: list[FilterCheck] = []

    # 1. High-impact economic news blackout (-30m .. +15m)
    active_news = find_active_news_blackout(
        calendar_events,
        now_utc,
        currencies=calendar_currencies,
        before_minutes=cfg.news_before_minutes,
        after_minutes=cfg.news_after_minutes,
        min_impact=calendar_min_impact,
    )
    if active_news:
        ev = active_news[0]
        mins = int(round((ev.time_utc - now_utc).total_seconds() / 60.0))
        when = f"بعد {mins}د" if mins >= 0 else f"منذ {-mins}د"
        checks.append(
            FilterCheck(
                rule_id="high_impact_news",
                passed=False,
                label_ar="أخبار عالية التأثير",
                detail=f"{ev.country} {ev.title} ({when})",
                blocked_reason_ar=f"خبر عالي التأثير: {ev.country} {ev.title} ({when})",
            )
        )
    else:
        checks.append(
            FilterCheck(
                rule_id="high_impact_news",
                passed=True,
                label_ar="أخبار عالية التأثير",
                detail="لا يوجد خبر مؤثر حالياً",
            )
        )

    # 2. Efficiency ratio < 0.30 over last hour (12 closed 5m candles)
    er = compute_efficiency_ratio(m5_candles, count=12)
    if er is not None and er < cfg.min_efficiency_ratio_1h:
        checks.append(
            FilterCheck(
                rule_id="efficiency_ratio_1h",
                passed=False,
                label_ar="كفاءة الحركة (1H)",
                detail=f"ER={er:.2f} < {cfg.min_efficiency_ratio_1h:.2f}",
                blocked_reason_ar=f"حركة عرضية/متداخلة (ER={er:.2f} < {cfg.min_efficiency_ratio_1h:.2f})",
            )
        )
    else:
        checks.append(
            FilterCheck(
                rule_id="efficiency_ratio_1h",
                passed=True,
                label_ar="كفاءة الحركة (1H)",
                detail=f"ER={er:.2f}" if er is not None else "غير متاح",
            )
        )

    # 3. CFD tick volume < 60% of average for the same hour
    vol_ratio, cur_vol, avg_vol = compute_same_hour_tick_volume_ratio(
        hourly_candles, lookback_days=cfg.tick_volume_lookback_days
    )
    if vol_ratio is not None and vol_ratio < cfg.min_tick_volume_ratio:
        pct = vol_ratio * 100.0
        checks.append(
            FilterCheck(
                rule_id="tick_volume_same_hour",
                passed=False,
                label_ar="حجم التكات (CFD)",
                detail=f"{pct:.0f}% < {cfg.min_tick_volume_ratio * 100:.0f}%",
                blocked_reason_ar=f"نشاط تكات ضعيف ({pct:.0f}% من متوسط نفس الساعة)",
            )
        )
    else:
        checks.append(
            FilterCheck(
                rule_id="tick_volume_same_hour",
                passed=True,
                label_ar="حجم التكات (CFD)",
                detail=f"{vol_ratio * 100:.0f}%" if vol_ratio is not None else "غير متاح",
            )
        )

    # 4. Quiet window: 00:30 to 03:00 Riyadh time (fixed on Asia/Riyadh)
    in_quiet, riyadh_hhmm = is_in_quiet_window(
        now_utc,
        tz_name=cfg.quiet_window_timezone,
        start_hhmm=cfg.quiet_window_start,
        end_hhmm=cfg.quiet_window_end,
    )
    if in_quiet:
        checks.append(
            FilterCheck(
                rule_id="riyadh_quiet_window",
                passed=False,
                label_ar="الوقت الهادئ (الرياض)",
                detail=f"{riyadh_hhmm} داخل {cfg.quiet_window_start}–{cfg.quiet_window_end}",
                blocked_reason_ar=f"وقت هادئ ({riyadh_hhmm} الرياض داخل {cfg.quiet_window_start}–{cfg.quiet_window_end})",
            )
        )
    else:
        checks.append(
            FilterCheck(
                rule_id="riyadh_quiet_window",
                passed=True,
                label_ar="الوقت الهادئ (الرياض)",
                detail=f"{riyadh_hhmm} الرياض (خارج الحظر)",
            )
        )

    # 5. >= 90% of Average Daily Range already used
    adr_pct, _, _ = compute_adr_used_pct(
        daily_candles,
        adr_period=cfg.adr_period,
        market_snapshot=market_snapshot,
        live_bid=live_bid,
    )
    if adr_pct is not None and adr_pct >= cfg.max_adr_used_pct:
        checks.append(
            FilterCheck(
                rule_id="adr_used",
                passed=False,
                label_ar="استهلاك المدى اليومي (ADR)",
                detail=f"{adr_pct:.0f}% >= {cfg.max_adr_used_pct:.0f}%",
                blocked_reason_ar=f"تم استهلاك {adr_pct:.0f}% من المدى اليومي (ADR)",
            )
        )
    else:
        checks.append(
            FilterCheck(
                rule_id="adr_used",
                passed=True,
                label_ar="استهلاك المدى اليومي (ADR)",
                detail=f"{adr_pct:.0f}%" if adr_pct is not None else "غير متاح",
            )
        )

    # 6. Spread > 2x normal spread
    if (
        live_spread is not None
        and normal_spread is not None
        and normal_spread > 1e-9
        and live_spread > (cfg.max_spread_multiplier * normal_spread)
    ):
        mult = live_spread / normal_spread
        checks.append(
            FilterCheck(
                rule_id="spread_spike",
                passed=False,
                label_ar="السبريد",
                detail=f"{mult:.1f}x > {cfg.max_spread_multiplier:.1f}x",
                blocked_reason_ar=f"سبريد مرتفع ({mult:.1f}x من الطبيعي)",
            )
        )
    else:
        mult_str = (
            f"{(live_spread / normal_spread):.1f}x"
            if (live_spread is not None and normal_spread and normal_spread > 1e-9)
            else "غير متاح"
        )
        checks.append(
            FilterCheck(
                rule_id="spread_spike",
                passed=True,
                label_ar="السبريد",
                detail=mult_str,
            )
        )

    allowed = all(c.passed for c in checks)
    return DoNotEnterResult(
        epic=epic,
        allowed=allowed,
        checks=checks,
        efficiency_ratio_1h=er,
        tick_volume_ratio=vol_ratio,
        adr_used_pct=adr_pct,
        spread=live_spread,
        normal_spread=normal_spread,
    )
