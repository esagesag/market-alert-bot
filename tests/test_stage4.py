"""Offline unit tests for Stage 4: 5m signals, Move/Path Quality, Confluence, SMT, cooldown, charts, and backtest."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from market_bot.candles import Candle, resample_monthly_from_weekly
from market_bot.charting import render_combined_h1_m5_chart, render_timeframe_chart
from market_bot.config import AssetConfig, SessionsConfig, Stage2Config, Stage4Config
from market_bot.cooldown import CooldownTracker
from market_bot.formatting import format_stage4_alert_caption
from market_bot.levels import FVGZone, PriceLevel, analyze_timeframe
from market_bot.signals import (
    check_m1_rejection_note,
    compute_m5_atr,
    compute_premium_discount,
    detect_breakout_signal,
    detect_continuation_signal,
    detect_killzone,
    detect_latest_signal,
    detect_reversal_signal,
    detect_smt_divergence,
    evaluate_confluence,
    evaluate_move_quality,
    evaluate_path_quality,
)


def _c(idx: int, o: float, h: float, l: float, c: float, base: datetime | None = None, step_min: int = 5) -> Candle:
    t0 = base or datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    return Candle(
        time_utc=t0 + timedelta(minutes=idx * step_min),
        open=o,
        high=h,
        low=l,
        close=c,
        volume=100,
    )


def test_breakout_signal_and_move_quality():
    cfg = Stage4Config()
    # 14 tight consolidation candles around 100.0..101.0 (ATR ~ 1.0)
    candles: list[Candle] = []
    for i in range(14):
        o = 100.2 if i % 2 == 0 else 100.8
        cl = 100.8 if i % 2 == 0 else 100.2
        candles.append(_c(i, o, 101.0, 100.0, cl))
    # Impulse breakout candle (body = 3.0 >= 1.5*ATR, body/range = 3.0/3.2 = 93.7% >= 60%)
    candles.append(_c(14, 100.8, 103.9, 100.7, 103.8))
    # Confirmation candle leaving bullish FVG [101.0 .. 103.2] (gap = 2.2 >= 0.3*ATR)
    candles.append(_c(15, 103.8, 105.0, 103.2, 104.8))

    atr = compute_m5_atr(candles, period=cfg.atr_period)
    brk = detect_breakout_signal(epic="GOLD", closed_m5=candles, atr=atr, cfg=cfg)
    assert brk is not None
    direction, entry, sl, box, fvg, move_slice = brk
    assert direction == "bullish"
    assert entry == 104.8
    assert sl < box[2]
    assert fvg.direction == "bullish"
    assert (fvg.high - fvg.low) >= cfg.breakout_fvg_min_atr * atr

    mq = evaluate_move_quality(move_slice, "bullish", atr, cfg)
    assert mq.score >= 4


def test_continuation_signal_pullback_into_fvg():
    cfg = Stage4Config()
    candles = [
        _c(0, 100.0, 101.0, 99.5, 100.5),
        _c(1, 100.5, 101.2, 100.0, 101.0),
        _c(2, 101.0, 101.5, 100.5, 101.2),
        # Bullish impulse forming FVG between c[2].high=101.5 and c[4].low=103.5
        _c(3, 101.2, 104.0, 101.1, 103.8),
        _c(4, 103.8, 105.0, 103.5, 104.8),
        _c(5, 104.8, 105.6, 104.4, 105.3),
        _c(6, 105.3, 105.4, 104.0, 104.2),
        # Pullback into FVG [101.5..103.5] with strong bullish rejection wick (>= 50% range, close in upper third)
        _c(7, 103.9, 104.3, 102.0, 104.1),
    ]
    atr = compute_m5_atr(candles, period=cfg.atr_period)
    cont = detect_continuation_signal(epic="GOLD", closed_m5=candles, atr=atr, cfg=cfg)
    assert cont is not None
    direction, entry, sl, fvg, _ = cont
    assert direction == "bullish"
    assert fvg.low == 101.5 and fvg.high == 103.5
    assert entry == 104.1
    assert sl < fvg.low


def test_reversal_signal_sweep_and_mss_at_htf_zone():
    cfg = Stage4Config()
    # Prior consolidation around 100..102, then fast clean bullish run into HTF bearish FVG [110..112],
    # sweep above prior highs at 111.5, then bearish MSS + bearish FVG
    candles: list[Candle] = []
    for i in range(10):
        candles.append(_c(i, 100.5, 101.8, 100.0, 101.2))
    # Fast clean bullish approach (6 strong non-overlapping bullish candles with FVG)
    candles.append(_c(10, 101.2, 103.0, 101.1, 102.9))
    candles.append(_c(11, 102.9, 105.0, 102.8, 104.9))
    candles.append(_c(12, 104.9, 107.2, 104.8, 107.0))
    candles.append(_c(13, 107.0, 109.2, 106.9, 109.0))
    candles.append(_c(14, 109.0, 111.6, 108.9, 111.3))  # Sweep into HTF FVG [110..112]
    # Reversal MSS + opposing bearish FVG: c[-3]=15, c[-2]=16, c[-1]=17
    candles.append(_c(15, 111.3, 111.4, 110.2, 110.4))
    candles.append(_c(16, 110.4, 110.5, 107.0, 107.2))  # Breaks below prior low (MSS)
    candles.append(_c(17, 107.2, 107.8, 105.8, 106.0))  # Leaves bearish FVG [107.8..110.2]

    atr = compute_m5_atr(candles, period=cfg.atr_period)
    htf_fvg = FVGZone("bearish", 110.0, 112.5, candles[0].time_utc, 0, "Daily")
    rev = detect_reversal_signal(
        epic="GOLD",
        closed_m5=candles,
        atr=atr,
        weekly_fvgs=[],
        daily_fvgs=[htf_fvg],
        h1_fvgs=[],
        all_levels=[],
        cfg=cfg,
    )
    assert rev is not None
    direction, entry, sl, sweep_pt, mss_lv, fvg, _ = rev
    assert direction == "bearish"
    assert sweep_pt[1] == 111.6
    assert entry < mss_lv
    assert sl > sweep_pt[1]
    assert fvg.direction == "bearish"


def test_path_quality_clean_vs_crowded():
    cfg = Stage4Config()
    # Clean path: no obstacles between 100 and 105 (risk=2 -> target=105 = 2.5R)
    clean_hist = [_c(i, 95.0, 96.0, 94.5, 95.5) for i in range(15)]
    pq_clean = evaluate_path_quality(clean_hist, entry=100.0, stop_loss=98.0, direction="bullish", opposing_zones=[], cfg=cfg)
    assert pq_clean.is_clean is True
    assert pq_clean.first_obstacle_r >= 1.5

    # Crowded path: opposing key level at 101.5 (0.75R away < 1.5R)
    pq_crowded = evaluate_path_quality(
        clean_hist,
        entry=100.0,
        stop_loss=98.0,
        direction="bullish",
        opposing_zones=[(101.5, "PDH")],
        cfg=cfg,
    )
    assert pq_crowded.is_clean is False
    assert pq_crowded.first_obstacle_r < 1.5


def test_confluence_score_max_10_and_components():
    cfg = Stage4Config()
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    clean_path = evaluate_path_quality([], entry=100.0, stop_loss=98.0, direction="bullish", opposing_zones=[], cfg=cfg)
    conf = evaluate_confluence(
        entry=100.0,
        atr=1.0,
        weekly_fvgs=[FVGZone("bullish", 99.5, 100.5, t0, 1, "Weekly")],
        daily_fvgs=[],
        h1_fvgs=[FVGZone("bullish", 99.6, 100.4, t0, 1, "1H")],
        m15_fvgs=[FVGZone("bullish", 99.8, 100.2, t0, 1, "15m")],
        all_levels=[
            PriceLevel("PDL", "Prev Day Low", 100.2, "day"),
            PriceLevel("London L", "London Low", 99.9, "session"),
        ],
        path_quality=clean_path,
        cfg=cfg,
    )
    assert conf.score == 10
    assert len(conf.components) == 6


def test_extra_context_killzone_smt_m1_and_premium_discount():
    # Killzones (EST winter = UTC-5): 13:00 UTC = 08:00 NY -> NY AM KZ
    assert detect_killzone(datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)) == "NY AM KZ"
    # 08:00 UTC = 03:00 NY -> London KZ
    assert detect_killzone(datetime(2026, 12, 8, 8, 0, tzinfo=timezone.utc)) == "London KZ"

    # Premium / Discount
    h1 = [_c(i, 100.0, 110.0, 90.0, 100.0, step_min=60) for i in range(15)]
    pos_prem, pct_prem = compute_premium_discount(108.0, h1, [])
    assert pos_prem == "Premium" and pct_prem == 90.0
    pos_disc, pct_disc = compute_premium_discount(92.0, h1, [])
    assert pos_disc == "Discount" and pct_disc == 10.0

    # SMT Divergence: US100 makes Higher High while US500 makes Lower High -> Bearish SMT
    us100 = [_c(i, 100.0, 105.0 if i == 2 else (108.0 if i == 8 else 101.0), 99.0, 100.5) for i in range(12)]
    us500 = [_c(i, 50.0, 55.0 if i == 2 else (53.0 if i == 8 else 51.0), 49.0, 50.5) for i in range(12)]
    assert detect_smt_divergence(us100, us500) == "Bearish SMT (US100/US500)"

    # 1m extra rejection note
    m1 = [
        _c(0, 100.0, 100.4, 99.9, 100.2, step_min=1),
        _c(1, 100.2, 100.4, 98.5, 100.3, step_min=1),  # Strong lower wick rejection
    ]
    assert check_m1_rejection_note(m1, "bullish") == "1m rejection confirmed"


def test_cooldown_tracker_persistence(tmp_path: Path):
    state_file = tmp_path / "cooldowns.json"
    t0 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
    tracker = CooldownTracker(state_file)
    assert tracker.is_in_cooldown("GOLD", "BREAKOUT", "bullish", t0, cooldown_minutes=15) is False

    tracker.record_alert("GOLD", "BREAKOUT", "bullish", t0)
    # Reload from disk to verify persistence
    reloaded = CooldownTracker(state_file)
    assert reloaded.is_in_cooldown("GOLD", "BREAKOUT", "bullish", t0 + timedelta(minutes=10), cooldown_minutes=15) is True
    assert reloaded.is_in_cooldown("GOLD", "BREAKOUT", "bullish", t0 + timedelta(minutes=16), cooldown_minutes=15) is False
    assert reloaded.is_in_cooldown("GOLD", "CONTINUATION", "bullish", t0 + timedelta(minutes=5), cooldown_minutes=15) is False


def test_stage4_caption_and_5m_chart_render(tmp_path: Path):
    cfg = Stage4Config()
    asset = AssetConfig(key="gold", epic="GOLD", arabic_name="الذهب", icon="🥇", decimals=2, search_terms=("Gold",))
    candles: list[Candle] = []
    for i in range(14):
        candles.append(_c(i, 100.2 if i % 2 == 0 else 100.8, 101.0, 100.0, 100.8 if i % 2 == 0 else 100.2))
    candles.append(_c(14, 100.8, 103.9, 100.7, 103.8))
    candles.append(_c(15, 103.8, 105.0, 103.2, 104.8))

    d_fvg = FVGZone("bullish", 103.5, 105.5, candles[0].time_utc, 0, "Daily")
    h1_fvg = FVGZone("bullish", 104.0, 105.2, candles[0].time_utc, 0, "1H")
    sig = detect_latest_signal(
        epic="GOLD",
        closed_m5=candles,
        h1_candles=candles,
        daily_candles=candles,
        weekly_fvgs=[],
        daily_fvgs=[d_fvg],
        h1_fvgs=[h1_fvg],
        m15_fvgs=[],
        all_levels=[PriceLevel("PDH", "Prev Day High", 104.7, "day")],
        cfg=cfg,
        adr_used_pct=42.0,
    )
    assert sig is not None
    assert sig.confluence.score >= 5

    caption = format_stage4_alert_caption(asset=asset, signal=sig, tz_name="Asia/Riyadh")
    assert len(caption) <= 1020
    assert "تصنيف أولوية وليس نسبة نجاح" in caption
    assert "GOLD" in caption
    assert "https://www.tradingview.com/chart/?symbol=CAPITALCOM%3AGOLD&amp;interval=5" in caption

    m5_a = analyze_timeframe(
        timeframe="5m",
        full_candles=candles,
        visible_count=len(candles),
        daily_candles=candles,
        h1_candles=candles,
        weekly_candles=candles,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=sig.entry_price,
        htf_fvgs=[d_fvg],
    )
    out_png = tmp_path / "gold_5m.png"
    render_timeframe_chart(
        asset=asset,
        analysis=m5_a,
        output_path=out_png,
        tz_name="Asia/Riyadh",
        signal=sig,
        signal_index_offset=0,
    )
    assert out_png.exists()
    assert out_png.stat().st_size > 10_000

    # Combined side-by-side 1H + 5m chart with Monthly/Weekly/Daily HTF overlay
    m_fvg = FVGZone("bullish", 102.0, 103.5, candles[0].time_utc, 0, "Monthly")
    h1_a = analyze_timeframe(
        timeframe="1H",
        full_candles=candles,
        visible_count=len(candles),
        daily_candles=candles,
        h1_candles=candles,
        weekly_candles=candles,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=sig.entry_price,
        htf_fvgs=[m_fvg, d_fvg],
    )
    combined_png = tmp_path / "gold_combined_1h_5m.png"
    render_combined_h1_m5_chart(
        asset=asset,
        h1_analysis=h1_a,
        m5_analysis=m5_a,
        output_path=combined_png,
        tz_name="Asia/Riyadh",
        signal=sig,
        signal_index_offset=0,
    )
    assert combined_png.exists()
    assert combined_png.stat().st_size > 20_000


def test_resample_monthly_from_weekly():
    t0 = datetime(2026, 1, 5, 0, 0, tzinfo=timezone.utc)
    weekly = [
        _c(0, 100.0, 110.0, 95.0, 105.0, base=t0, step_min=7 * 24 * 60),
        _c(1, 105.0, 115.0, 102.0, 112.0, base=t0, step_min=7 * 24 * 60),
        _c(5, 112.0, 125.0, 110.0, 120.0, base=t0, step_min=7 * 24 * 60),
        _c(9, 120.0, 130.0, 118.0, 128.0, base=t0, step_min=7 * 24 * 60),
    ]
    monthly = resample_monthly_from_weekly(weekly, drop_incomplete_first=True)
    assert len(monthly) == 2
    assert monthly[0].high == 125.0
    assert monthly[1].close == 128.0
