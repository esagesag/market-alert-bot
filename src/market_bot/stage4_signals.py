"""Stage 4 CLI: 5m signals (Breakout, Continuation, Reversal), Confluence Score, 4-chart Telegram album, and historical backtest."""

from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from market_bot.calendar_client import EconomicEvent, fetch_economic_calendar
from market_bot.candles import (
    Candle,
    compute_atr,
    resample_daily_from_hourly,
    resample_monthly_from_weekly,
    resample_weekly_from_hourly,
)
from market_bot.capital_client import CapitalDemoClient, CapitalDemoError, SessionTokens
from market_bot.charting import render_combined_h1_m5_chart, render_timeframe_chart
from market_bot.config import (
    DISPLAY_LOCATIONS,
    AppConfig,
    AssetConfig,
    format_missing_secrets_help,
    load_app_config,
    load_secrets,
    with_display_location,
)
from market_bot.cooldown import CooldownTracker
from market_bot.filters import evaluate_do_not_enter
from market_bot.formatting import format_display_time, format_price, format_stage4_alert_caption
from market_bot.history_cache import fetch_hourly_history_cached, fetch_weekly_history_cached
from market_bot.levels import analyze_timeframe, detect_unfilled_fvgs
from market_bot.signals import SignalAlert, detect_latest_signal
from market_bot.telegram_client import TelegramClient, TelegramClientError


@dataclass(frozen=True)
class BacktestHit:
    """Single historical signal recorded during zero-lookahead 5m backtesting."""

    bar_index: int
    signal: SignalAlert
    outcome: str  # "TP", "SL", "OPEN"


def _configure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Market Alert Bot — Stage 4 5m Signals, Confluence Score & Historical Backtest (DEMO)"
    )
    parser.add_argument(
        "--asset",
        default=None,
        help="Optional asset key or epic (e.g. gold, GOLD, US100). Defaults to all 4 assets.",
    )
    parser.add_argument(
        "--location",
        type=str.lower,
        choices=sorted(DISPLAY_LOCATIONS),
        default=None,
        help="Override display location for timestamps (riyadh | cairo).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run live DEMO signal scan and render charts locally without sending to Telegram.",
    )
    parser.add_argument(
        "--backtest",
        action="store_true",
        help="Run zero-lookahead historical test on closed 5m BID candles from DEMO and render sample 5m chart.",
    )
    parser.add_argument(
        "--ignore-cooldown",
        action="store_true",
        help="Ignore 15-minute cooldown during manual testing.",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="Path to config.yaml (default: config.yaml).",
    )
    parser.add_argument(
        "--env",
        default=".env",
        help="Path to .env file (default: .env).",
    )
    return parser


def _filter_assets(assets: tuple[AssetConfig, ...], selector: str | None) -> tuple[AssetConfig, ...]:
    if not selector:
        return assets
    needle = selector.strip().lower()
    matched = tuple(a for a in assets if a.key.lower() == needle or a.epic.lower() == needle)
    if not matched:
        available = ", ".join(f"{a.key}/{a.epic}" for a in assets)
        raise ValueError(f"Asset {selector!r} not found in config.yaml. Available: {available}")
    return matched


def _resolve_path(project_root: Path, configured: str) -> Path:
    path = Path(configured)
    return path if path.is_absolute() else (project_root / path)


def _evaluate_forward_outcome(signal: SignalAlert, future_candles: Sequence[Candle]) -> str:
    """Check whether TP or SL was touched first in subsequent closed 5m candles."""
    for c in future_candles:
        if signal.direction == "bullish":
            hit_sl = c.low <= signal.stop_loss
            hit_tp = c.high >= signal.target_price
        else:
            hit_sl = c.high >= signal.stop_loss
            hit_tp = c.low <= signal.target_price
        if hit_sl and hit_tp:
            return "SL"  # Conservative tie-breaker
        if hit_sl:
            return "SL"
        if hit_tp:
            return "TP"
    return "OPEN"


def run_backtest_on_candles(
    *,
    asset: AssetConfig,
    closed_m5: Sequence[Candle],
    h1_candles: Sequence[Candle],
    daily_candles: Sequence[Candle],
    weekly_candles: Sequence[Candle],
    m15_candles: Sequence[Candle],
    app_cfg: AppConfig,
    us500_closed_m5: Sequence[Candle] | None = None,
) -> list[BacktestHit]:
    """Run zero-lookahead bar-by-bar Stage 4 signal detection on historical closed 5m BID candles."""
    cfg4 = app_cfg.stage4
    if len(closed_m5) < 40:
        return []

    hits: list[BacktestHit] = []
    last_sent_by_key: dict[tuple[str, str], datetime] = {}

    # Cache HTF FVGs & levels by their latest closed candle timestamp (zero lookahead, 50x faster)
    cached_h1_key: datetime | None = None
    w_fvgs: list = []
    d_fvgs: list = []
    h1_fvgs: list = []
    h1_levels: list = []
    cached_m15_key: datetime | None = None
    m15_fvgs: list = []

    h1_limit = app_cfg.stage2.h1_fetch_max
    d_limit = app_cfg.stage2.daily_fetch_max
    w_limit = app_cfg.stage2.weekly_fetch_max

    for idx in range(30, len(closed_m5)):
        slice_m5 = closed_m5[: idx + 1]
        bar_time = slice_m5[-1].time_utc

        h1_sub = [c for c in h1_candles if c.time_utc <= bar_time][-h1_limit:]
        d_sub = [c for c in daily_candles if c.time_utc <= bar_time][-d_limit:]
        w_sub = [c for c in weekly_candles if c.time_utc <= bar_time][-w_limit:]
        m15_sub = [c for c in m15_candles if c.time_utc <= bar_time][-app_cfg.stage4.m15_fetch_max :]
        us500_sub = [c for c in us500_closed_m5 if c.time_utc <= bar_time] if us500_closed_m5 else None

        if len(h1_sub) < 6 or len(d_sub) < 2:
            continue

        cur_bid = slice_m5[-1].close
        h1_key = h1_sub[-1].time_utc
        if h1_key != cached_h1_key:
            w_atr = compute_atr(w_sub[:-1] if len(w_sub) > 2 else w_sub, app_cfg.stage2.atr_period)
            d_atr = compute_atr(d_sub[:-1] if len(d_sub) > 2 else d_sub, app_cfg.stage2.atr_period)
            h1_atr = compute_atr(h1_sub[:-1] if len(h1_sub) > 2 else h1_sub, app_cfg.stage2.atr_period)
            w_fvgs = detect_unfilled_fvgs(w_sub, "Weekly", w_atr, min_size_atr=app_cfg.stage2.fvg_min_size_atr)
            d_fvgs = detect_unfilled_fvgs(d_sub, "Daily", d_atr, min_size_atr=app_cfg.stage2.fvg_min_size_atr)
            h1_fvgs = detect_unfilled_fvgs(h1_sub, "1H", h1_atr, min_size_atr=app_cfg.stage2.fvg_min_size_atr)
            h1_analysis = analyze_timeframe(
                timeframe="1H",
                full_candles=h1_sub,
                visible_count=min(len(h1_sub), app_cfg.stage2.h1_visible_candles),
                daily_candles=d_sub,
                h1_candles=h1_sub,
                weekly_candles=w_sub,
                sessions_cfg=app_cfg.sessions,
                stage2_cfg=app_cfg.stage2,
                live_bid=cur_bid,
            )
            h1_levels = h1_analysis.all_levels
            cached_h1_key = h1_key

        m15_key = m15_sub[-1].time_utc if m15_sub else None
        if m15_key != cached_m15_key:
            m15_atr = compute_atr(m15_sub[:-1] if len(m15_sub) > 2 else m15_sub, app_cfg.stage2.atr_period)
            m15_fvgs = detect_unfilled_fvgs(m15_sub, "15m", m15_atr, min_size_atr=0.15)
            cached_m15_key = m15_key

        sig = detect_latest_signal(
            epic=asset.epic,
            closed_m5=slice_m5,
            h1_candles=h1_sub,
            daily_candles=d_sub,
            weekly_fvgs=w_fvgs,
            daily_fvgs=d_fvgs,
            h1_fvgs=h1_fvgs,
            m15_fvgs=m15_fvgs,
            all_levels=h1_levels,
            cfg=cfg4,
            us500_closed_m5=us500_sub,
            enforce_thresholds=True,
        )
        if sig is None:
            continue

        key = (sig.signal_type, sig.direction)
        prev_dt = last_sent_by_key.get(key)
        if prev_dt is not None and (bar_time - prev_dt).total_seconds() < cfg4.cooldown_minutes * 60:
            continue

        last_sent_by_key[key] = bar_time
        outcome = _evaluate_forward_outcome(sig, closed_m5[idx + 1 :])
        hits.append(BacktestHit(bar_index=idx, signal=sig, outcome=outcome))

    return hits


def _fetch_asset_multitimeframe(
    client: CapitalDemoClient,
    tokens: SessionTokens,
    asset: AssetConfig,
    app_cfg: AppConfig,
    cache_dir: Path,
    m5_max: int,
    now_utc: datetime,
) -> tuple[list[Candle], list[Candle], list[Candle], list[Candle], list[Candle], list[Candle], list[Candle], bool]:
    """Fetch cached H1/Weekly + fresh 5m/15m/1m BID candles for one asset."""
    hist = fetch_hourly_history_cached(
        client,
        tokens,
        asset.epic,
        cache_dir=cache_dir,
        target_weeks=app_cfg.stage2.hourly_history_weeks,
        max_pages=app_cfg.stage2.hourly_max_pages,
        page_delay_sec=app_cfg.stage2.hourly_page_delay_sec,
        price_source=app_cfg.price_source,
        now_utc=now_utc,
    )
    weekly_hist = fetch_weekly_history_cached(
        client,
        tokens,
        asset.epic,
        cache_dir=cache_dir,
        max_pages=app_cfg.stage2.weekly_max_pages,
        page_delay_sec=app_cfg.stage2.hourly_page_delay_sec,
        price_source=app_cfg.price_source,
    )
    daily_candles = resample_daily_from_hourly(
        hist.candles,
        tz_name=app_cfg.trading_day.timezone,
        rollover_hhmm=app_cfg.trading_day.rollover_time,
        drop_incomplete_first=True,
    )
    weekly_candles = resample_weekly_from_hourly(
        hist.candles,
        tz_name=app_cfg.trading_day.timezone,
        rollover_hhmm=app_cfg.trading_day.rollover_time,
        drop_incomplete_first=True,
    )

    m5_candles = client.get_prices(
        tokens,
        asset.epic,
        "MINUTE_5",
        max_points=m5_max,
        price_source=app_cfg.price_source,
        allow_empty_on_error=True,
    )
    m15_candles = client.get_prices(
        tokens,
        asset.epic,
        "MINUTE_15",
        max_points=app_cfg.stage4.m15_fetch_max,
        price_source=app_cfg.price_source,
        allow_empty_on_error=True,
    )
    m1_candles = client.get_prices(
        tokens,
        asset.epic,
        "MINUTE",
        max_points=app_cfg.stage4.m1_fetch_max,
        price_source=app_cfg.price_source,
        allow_empty_on_error=True,
    )
    return (
        hist.candles,
        daily_candles,
        weekly_candles,
        weekly_hist.candles,
        m5_candles,
        m15_candles,
        m1_candles,
        weekly_hist.reached_start,
    )


def run_stage4(
    project_root: Path,
    *,
    asset_selector: str | None = None,
    dry_run: bool = False,
    backtest: bool = False,
    ignore_cooldown: bool = False,
    location_override: str | None = None,
    config_rel: str = "config.yaml",
    env_rel: str = ".env",
) -> int:
    _configure_utf8_console()

    config_path = _resolve_path(project_root, config_rel)
    env_path = _resolve_path(project_root, env_rel)

    try:
        app_cfg: AppConfig = with_display_location(load_app_config(config_path), location_override)
        selected_assets = _filter_assets(app_cfg.assets, asset_selector)
    except Exception as exc:
        print(f"❌ خطأ في الإعدادات: {exc}", file=sys.stderr)
        return 1

    need_telegram = not dry_run and not backtest
    try:
        secrets = load_secrets(env_path, require_telegram=need_telegram)
    except ValueError as exc:
        msg = str(exc)
        if ":" in msg:
            missing_part = msg.split(":", 1)[1].strip()
            print(format_missing_secrets_help(missing_part), file=sys.stderr)
        else:
            print(f"❌ {msg}", file=sys.stderr)
        return 1

    cache_dir = _resolve_path(project_root, app_cfg.stage2.cache_dir)
    out_dir = _resolve_path(project_root, app_cfg.stage4.output_dir)
    cooldown_path = _resolve_path(project_root, app_cfg.stage4.cooldown_file)
    cache_dir.mkdir(parents=True, exist_ok=True)
    out_dir.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc)
    tracker = CooldownTracker(cooldown_path)

    calendar_events, _ = fetch_economic_calendar(
        app_cfg.stage3.calendar_url,
        cache_dir / "economic_calendar.json",
        cache_minutes=app_cfg.stage3.calendar_cache_minutes,
        now_utc=now_utc,
    )
    allowed_ccy = {c.upper() for c in app_cfg.stage3.calendar_currencies}
    impact_rank = {"low": 1, "medium": 2, "high": 3}
    chart_min_rank = impact_rank.get(app_cfg.stage3.chart_news_min_impact.lower(), 2)
    chart_events: list[EconomicEvent] = [
        ev
        for ev in calendar_events
        if impact_rank.get(ev.impact.lower(), 0) >= chart_min_rank
        and (not allowed_ccy or ev.country in allowed_ccy)
    ]

    m5_bars_needed = app_cfg.stage4.backtest_m5_bars if backtest else app_cfg.stage4.m5_fetch_max

    try:
        with CapitalDemoClient(app_cfg.capital, secrets) as client:
            tokens = client.create_session()
            try:
                snapshots = client.get_markets_by_epics(tokens, [a.epic for a in selected_assets])

                # Fetch US500 5m candles once if US100 is selected (for SMT divergence)
                us500_closed_m5: list[Candle] | None = None
                if any(a.epic.upper() == app_cfg.stage4.smt_target_epic.upper() for a in selected_assets):
                    try:
                        us500_all = client.get_prices(
                            tokens,
                            app_cfg.stage4.smt_reference_epic,
                            "MINUTE_5",
                            max_points=m5_bars_needed,
                            price_source=app_cfg.price_source,
                            allow_empty_on_error=True,
                        )
                        us500_closed_m5 = us500_all[:-1] if len(us500_all) > 1 else us500_all
                    except Exception as exc:
                        print(f"⚠️ تعذر جلب بيانات US500 لـ SMT: {exc}")

                if backtest:
                    print(
                        f"📊 اختبار تاريخي للمرحلة 4 (Zero-Lookahead | {m5_bars_needed} شمعة 5m مغلقة | BID فقط | DEMO)"
                    )
                    print("-" * 78)
                    total_signals = 0
                    for asset in selected_assets:
                        (
                            h1_c,
                            d_c,
                            w_c,
                            ath_w,
                            m5_c,
                            m15_c,
                            _m1_c,
                            ath_ok,
                        ) = _fetch_asset_multitimeframe(
                            client, tokens, asset, app_cfg, cache_dir, m5_bars_needed, now_utc
                        )
                        closed_m5 = m5_c[:-1] if len(m5_c) > 1 else m5_c
                        hits = run_backtest_on_candles(
                            asset=asset,
                            closed_m5=closed_m5,
                            h1_candles=h1_c,
                            daily_candles=d_c,
                            weekly_candles=w_c,
                            m15_candles=m15_c[:-1] if len(m15_c) > 1 else m15_c,
                            app_cfg=app_cfg,
                            us500_closed_m5=us500_closed_m5,
                        )
                        total_signals += len(hits)
                        brk_n = sum(1 for h in hits if h.signal.signal_type == "BREAKOUT")
                        cont_n = sum(1 for h in hits if h.signal.signal_type == "CONTINUATION")
                        rev_n = sum(1 for h in hits if h.signal.signal_type == "REVERSAL")
                        clean_n = sum(1 for h in hits if h.signal.path_quality.is_clean)
                        tp_n = sum(1 for h in hits if h.outcome == "TP")
                        sl_n = sum(1 for h in hits if h.outcome == "SL")
                        open_n = sum(1 for h in hits if h.outcome == "OPEN")
                        avg_sc = (sum(h.signal.confluence.score for h in hits) / len(hits)) if hits else 0.0
                        print(
                            f"{asset.icon} {asset.epic:<10} | Bars: {len(closed_m5):3d} | Signals: {len(hits):2d} "
                            f"(BRK:{brk_n} CONT:{cont_n} REV:{rev_n}) | AvgScore: {avg_sc:.1f}/10 | "
                            f"Clean: {clean_n}/{len(hits)} | Hist TP/SL/Open: {tp_n}/{sl_n}/{open_n}"
                        )
                        if hits:
                            latest_hit = hits[-1]
                            sig = latest_hit.signal
                            slice_m5 = closed_m5[: latest_hit.bar_index + 1]
                            vis_n = min(len(slice_m5), app_cfg.stage4.m5_visible_candles)
                            offset = len(slice_m5) - vis_n
                            h1_sub = [c for c in h1_c if c.time_utc <= sig.time_utc]
                            d_sub = [c for c in d_c if c.time_utc <= sig.time_utc]
                            w_sub = [c for c in w_c if c.time_utc <= sig.time_utc]
                            w_a = analyze_timeframe(
                                timeframe="Weekly",
                                full_candles=w_sub,
                                visible_count=min(len(w_sub), app_cfg.stage2.weekly_visible_candles),
                                daily_candles=d_sub,
                                h1_candles=h1_sub,
                                weekly_candles=w_sub,
                                sessions_cfg=app_cfg.sessions,
                                stage2_cfg=app_cfg.stage2,
                                live_bid=sig.entry_price,
                                ath_weekly_candles=ath_w,
                                ath_history_complete=ath_ok,
                            )
                            d_a = analyze_timeframe(
                                timeframe="Daily",
                                full_candles=d_sub,
                                visible_count=min(len(d_sub), app_cfg.stage2.daily_visible_candles),
                                daily_candles=d_sub,
                                h1_candles=h1_sub,
                                weekly_candles=w_sub,
                                sessions_cfg=app_cfg.sessions,
                                stage2_cfg=app_cfg.stage2,
                                live_bid=sig.entry_price,
                                ath_weekly_candles=ath_w,
                                ath_history_complete=ath_ok,
                            )
                            m_c = resample_monthly_from_weekly(ath_w, drop_incomplete_first=True)
                            m_sub = [c for c in m_c if c.time_utc <= sig.time_utc]
                            m_atr = compute_atr(m_sub[:-1] if len(m_sub) > 2 else m_sub, app_cfg.stage2.atr_period)
                            m_fvgs = detect_unfilled_fvgs(m_sub, "Monthly", m_atr, min_size_atr=app_cfg.stage2.fvg_min_size_atr)
                            htf_all = m_fvgs + w_a.all_unfilled_fvgs + d_a.all_unfilled_fvgs
                            h1_a = analyze_timeframe(
                                timeframe="1H",
                                full_candles=h1_sub[-app_cfg.stage2.h1_fetch_max :],
                                visible_count=min(len(h1_sub), app_cfg.stage2.h1_visible_candles),
                                daily_candles=d_sub,
                                h1_candles=h1_sub[-app_cfg.stage2.h1_fetch_max :],
                                weekly_candles=w_sub,
                                sessions_cfg=app_cfg.sessions,
                                stage2_cfg=app_cfg.stage2,
                                live_bid=sig.entry_price,
                                ath_weekly_candles=ath_w,
                                ath_history_complete=ath_ok,
                                htf_fvgs=htf_all,
                            )
                            m5_a = analyze_timeframe(
                                timeframe="5m",
                                full_candles=slice_m5,
                                visible_count=vis_n,
                                daily_candles=d_sub,
                                h1_candles=h1_sub[-app_cfg.stage2.h1_fetch_max :],
                                weekly_candles=w_sub,
                                sessions_cfg=app_cfg.sessions,
                                stage2_cfg=app_cfg.stage2,
                                live_bid=sig.entry_price,
                                ath_weekly_candles=ath_w,
                                ath_history_complete=ath_ok,
                                htf_fvgs=htf_all,
                            )
                            sample_png = out_dir / f"{asset.key}_backtest_1h_5m.png"
                            render_combined_h1_m5_chart(
                                asset=asset,
                                h1_analysis=h1_a,
                                m5_analysis=m5_a,
                                output_path=sample_png,
                                tz_name=app_cfg.display_location.timezone,
                                display_location=app_cfg.display_location,
                                stage2_cfg=app_cfg.stage2,
                                now_utc=sig.time_utc,
                                calendar_events=chart_events,
                                news_before_minutes=app_cfg.stage3.do_not_enter.news_before_minutes,
                                news_after_minutes=app_cfg.stage3.do_not_enter.news_after_minutes,
                                signal=sig,
                                signal_index_offset=offset,
                            )
                            ts_local = format_display_time(sig.time_utc, app_cfg.display_location.timezone)
                            print(
                                f"   ↳ أحدث إشارة تاريخية: {sig.signal_type} {sig.direction.upper()} | "
                                f"Score {sig.confluence.score}/10 | Move {sig.move_quality.score}/5 | "
                                f"Path {sig.path_quality.label} ({sig.path_quality.first_obstacle_r:.1f}R) | "
                                f"Time {ts_local} | Chart: {sample_png}"
                            )
                    print("-" * 78)
                    print(
                        f"✅ انتهى الاختبار التاريخي: إجمالي الإشارات المؤهلة = {total_signals} "
                        f"(Confluence هو تصنيف أولوية فقط وليس نسبة نجاح)."
                    )
                    return 0

                # Live / Dry-Run Scan Mode
                tg = (
                    TelegramClient(
                        bot_token=secrets.telegram_bot_token,
                        chat_id=secrets.telegram_chat_id,
                        timeout_sec=max(20.0, app_cfg.capital.request_timeout_sec),
                    )
                    if need_telegram
                    else None
                )
                try:
                    alerts_found = 0
                    for asset in selected_assets:
                        snap = snapshots.get(asset.epic) or {}
                        (
                            h1_c,
                            d_c,
                            w_c,
                            ath_w,
                            m5_c,
                            m15_c,
                            m1_c,
                            ath_ok,
                        ) = _fetch_asset_multitimeframe(
                            client, tokens, asset, app_cfg, cache_dir, m5_bars_needed, now_utc
                        )
                        if not m5_c:
                            print(f"{asset.icon} {asset.epic}: ⚠️ لا توجد شموع 5m متاحة حالياً.")
                            continue

                        live_bid = float(snap["bid"]) if snap.get("bid") is not None else m5_c[-1].close
                        live_offer = float(snap["offer"]) if snap.get("offer") is not None else None
                        spread_now = (
                            (live_offer - live_bid)
                            if (live_offer is not None and live_offer >= live_bid)
                            else None
                        )
                        normal_spread = client.get_normal_spread(
                            tokens,
                            asset.epic,
                            lookback_bars=app_cfg.stage3.do_not_enter.normal_spread_lookback_bars,
                        )

                        dne = evaluate_do_not_enter(
                            epic=asset.epic,
                            now_utc=now_utc,
                            calendar_events=calendar_events,
                            calendar_currencies=app_cfg.stage3.calendar_currencies,
                            calendar_min_impact=app_cfg.stage3.calendar_min_impact,
                            m5_candles=m5_c,
                            hourly_candles=h1_c,
                            daily_candles=d_c,
                            live_spread=spread_now,
                            normal_spread=normal_spread,
                            cfg=app_cfg.stage3.do_not_enter,
                            market_snapshot=snap,
                            live_bid=live_bid,
                        )
                        if not dne.allowed:
                            reasons = "؛ ".join(c.blocked_reason_ar or c.detail for c in dne.blocking_checks)
                            print(f"{asset.icon} {asset.epic}: 🔴 ممنوع الدخول (فلتر المرحلة 3) — {reasons}")
                            continue

                        closed_m5 = m5_c[:-1] if len(m5_c) > 1 else m5_c
                        closed_m15 = m15_c[:-1] if len(m15_c) > 1 else m15_c
                        closed_m1 = m1_c[:-1] if len(m1_c) > 1 else m1_c

                        w_a = analyze_timeframe(
                            timeframe="Weekly",
                            full_candles=w_c,
                            visible_count=app_cfg.stage2.weekly_visible_candles,
                            daily_candles=d_c,
                            h1_candles=h1_c,
                            weekly_candles=w_c,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=live_bid,
                            market_snapshot=snap,
                            ath_weekly_candles=ath_w,
                            ath_history_complete=ath_ok,
                        )
                        d_a = analyze_timeframe(
                            timeframe="Daily",
                            full_candles=d_c,
                            visible_count=app_cfg.stage2.daily_visible_candles,
                            daily_candles=d_c,
                            h1_candles=h1_c,
                            weekly_candles=w_c,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=live_bid,
                            market_snapshot=snap,
                            ath_weekly_candles=ath_w,
                            ath_history_complete=ath_ok,
                        )
                        m_c = resample_monthly_from_weekly(ath_w, drop_incomplete_first=True)
                        m_atr = compute_atr(m_c[:-1] if len(m_c) > 2 else m_c, app_cfg.stage2.atr_period)
                        m_fvgs = detect_unfilled_fvgs(
                            m_c,
                            "Monthly",
                            m_atr,
                            min_size_atr=app_cfg.stage2.fvg_min_size_atr,
                            current_bid=live_bid,
                        )
                        htf_all = m_fvgs + w_a.all_unfilled_fvgs + d_a.all_unfilled_fvgs
                        h1_a = analyze_timeframe(
                            timeframe="1H",
                            full_candles=h1_c[-app_cfg.stage2.h1_fetch_max :],
                            visible_count=app_cfg.stage2.h1_visible_candles,
                            daily_candles=d_c,
                            h1_candles=h1_c[-app_cfg.stage2.h1_fetch_max :],
                            weekly_candles=w_c,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=live_bid,
                            market_snapshot=snap,
                            ath_weekly_candles=ath_w,
                            ath_history_complete=ath_ok,
                            htf_fvgs=htf_all,
                        )
                        m15_atr = compute_atr(closed_m15, app_cfg.stage2.atr_period)
                        m15_fvgs = detect_unfilled_fvgs(closed_m15, "15m", m15_atr, min_size_atr=0.15)

                        sig = detect_latest_signal(
                            epic=asset.epic,
                            closed_m5=closed_m5,
                            h1_candles=h1_c,
                            daily_candles=d_c,
                            weekly_fvgs=w_a.all_unfilled_fvgs,
                            daily_fvgs=d_a.all_unfilled_fvgs,
                            h1_fvgs=h1_a.all_unfilled_fvgs,
                            m15_fvgs=m15_fvgs,
                            all_levels=h1_a.all_levels,
                            cfg=app_cfg.stage4,
                            adr_used_pct=dne.adr_used_pct,
                            us500_closed_m5=us500_closed_m5,
                            m1_closed=closed_m1,
                            enforce_thresholds=True,
                        )
                        if sig is None:
                            print(f"{asset.icon} {asset.epic}: 🟢 مسموح بالدخول — لا توجد إشارة 5m مؤهلة حالياً.")
                            continue

                        if not ignore_cooldown and tracker.is_in_cooldown(
                            asset.epic,
                            sig.signal_type,
                            sig.direction,
                            now_utc,
                            cooldown_minutes=app_cfg.stage4.cooldown_minutes,
                        ):
                            rem = tracker.remaining_seconds(
                                asset.epic,
                                sig.signal_type,
                                sig.direction,
                                now_utc,
                                cooldown_minutes=app_cfg.stage4.cooldown_minutes,
                            )
                            print(
                                f"{asset.icon} {asset.epic}: ⏳ إشارة {sig.signal_type} {sig.direction} متكررة "
                                f"(تنتظر {rem} ثانية cooldown)."
                            )
                            continue

                        alerts_found += 1
                        vis_m5 = min(len(closed_m5), app_cfg.stage4.m5_visible_candles)
                        m5_offset = len(closed_m5) - vis_m5
                        m5_a = analyze_timeframe(
                            timeframe="5m",
                            full_candles=closed_m5,
                            visible_count=vis_m5,
                            daily_candles=d_c,
                            h1_candles=h1_c[-app_cfg.stage2.h1_fetch_max :],
                            weekly_candles=w_c,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=sig.entry_price,
                            market_snapshot=snap,
                            ath_weekly_candles=ath_w,
                            ath_history_complete=ath_ok,
                            htf_fvgs=htf_all,
                        )

                        combined_png = out_dir / f"{asset.key}_1h_5m.png"
                        render_combined_h1_m5_chart(
                            asset=asset,
                            h1_analysis=h1_a,
                            m5_analysis=m5_a,
                            output_path=combined_png,
                            tz_name=app_cfg.display_location.timezone,
                            display_location=app_cfg.display_location,
                            stage2_cfg=app_cfg.stage2,
                            now_utc=now_utc,
                            calendar_events=chart_events,
                            news_before_minutes=app_cfg.stage3.do_not_enter.news_before_minutes,
                            news_after_minutes=app_cfg.stage3.do_not_enter.news_after_minutes,
                            filter_result=dne,
                            signal=sig,
                            signal_index_offset=m5_offset,
                        )

                        caption = format_stage4_alert_caption(
                            asset=asset,
                            signal=sig,
                            tz_name=app_cfg.display_location.timezone,
                            now_utc=now_utc,
                            display_location=app_cfg.display_location,
                        )
                        print(
                            f"🚨 {asset.epic}: {sig.signal_type} {sig.direction.upper()} | "
                            f"Score {sig.confluence.score}/10 | Move {sig.move_quality.score}/5 | "
                            f"Entry {format_price(sig.entry_price, asset.decimals)} | "
                            f"Combined 1H+5m chart saved to {combined_png}"
                        )
                        if tg is not None:
                            tg.send_photo(
                                combined_png,
                                caption=caption,
                                parse_mode="HTML",
                            )
                            tracker.record_alert(asset.epic, sig.signal_type, sig.direction, now_utc)
                            print(f"   ✅ تم إرسال شارت 1H+5m المدمج ({asset.epic}) إلى تليجرام.")
                    if alerts_found == 0:
                        print("ℹ️ لم يتم إرسال أي تنبيه جديد في هذه الدورة.")
                finally:
                    if tg is not None:
                        tg.close()
            finally:
                client.close_session(tokens)
    except (CapitalDemoError, TelegramClientError) as exc:
        print(f"❌ خطأ في الاتصال: {exc}", file=sys.stderr)
        return 1

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_root = Path(__file__).resolve().parents[2]
    return run_stage4(
        project_root,
        asset_selector=args.asset,
        dry_run=args.dry_run,
        backtest=args.backtest,
        ignore_cooldown=args.ignore_cooldown,
        location_override=args.location,
        config_rel=args.config,
        env_rel=args.env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
