"""Stage 2 CLI: generate Weekly, Daily & 1H BID charts from 17:00 NY resampled HOUR history."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from market_bot.calendar_client import EconomicEvent, fetch_economic_calendar
from market_bot.candles import (
    resample_daily_from_hourly,
    resample_weekly_from_hourly,
)
from market_bot.capital_client import CapitalDemoClient, CapitalDemoError
from market_bot.charting import render_timeframe_chart
from market_bot.config import (
    DISPLAY_LOCATIONS,
    AppConfig,
    AssetConfig,
    format_missing_secrets_help,
    load_app_config,
    load_secrets,
    with_display_location,
)
from market_bot.formatting import format_price, format_stage2_caption
from market_bot.history_cache import (
    HourlyHistoryResult,
    fetch_hourly_history_cached,
    fetch_weekly_history_cached,
)
from market_bot.levels import analyze_timeframe
from market_bot.telegram_client import TelegramClient, TelegramClientError


def _configure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Market Alert Bot — Stage 2 Weekly, Daily & 1H BID Charts (Capital.com DEMO -> Telegram)"
    )
    parser.add_argument(
        "--asset",
        default=None,
        help="Optional asset key or epic (e.g. gold, GOLD, US100). Defaults to all 4 assets.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch/sync BID candles, render PNG charts into output/stage2/, and print captions without sending to Telegram.",
    )
    parser.add_argument(
        "--compare-boundaries",
        action="store_true",
        help="Compare old (00:00 UTC DAY/WEEK API) vs new (17:00 America/New_York resampled from HOUR) PDH/PDL/WH/WL and print history depth.",
    )
    parser.add_argument(
        "--location",
        type=str.lower,
        choices=sorted(DISPLAY_LOCATIONS),
        default=None,
        help="Override display location for charts and messages (riyadh | cairo).",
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
    matched = tuple(
        a for a in assets if a.key.lower() == needle or a.epic.lower() == needle
    )
    if not matched:
        available = ", ".join(f"{a.key}/{a.epic}" for a in assets)
        raise ValueError(f"Asset {selector!r} not found in config.yaml. Available: {available}")
    return matched


def _resolve_dir(project_root: Path, configured: str) -> Path:
    path = Path(configured)
    if not path.is_absolute():
        path = project_root / path
    return path


def _extract_summary_levels(daily_candles: list, weekly_candles: list) -> dict[str, float | None]:
    return {
        "PDH": daily_candles[-2].high if len(daily_candles) >= 2 else None,
        "PDL": daily_candles[-2].low if len(daily_candles) >= 2 else None,
        "WH": weekly_candles[-1].high if weekly_candles else None,
        "WL": weekly_candles[-1].low if weekly_candles else None,
        "W.Open": weekly_candles[-1].open if weekly_candles else None,
    }


def _print_boundary_comparison(rows: list[dict]) -> None:
    print("\n=== Old (00:00 UTC API) vs New (17:00 America/New_York from cached HOUR) ===")
    for row in rows:
        asset: AssetConfig = row["asset"]
        hist: HourlyHistoryResult = row["history"]
        old_lv: dict[str, float | None] = row["old"]
        new_lv: dict[str, float | None] = row["new"]
        earliest = hist.earliest_utc.strftime("%Y-%m-%d %H:%M UTC") if hist.earliest_utc else "N/A"
        latest = hist.latest_utc.strftime("%Y-%m-%d %H:%M UTC") if hist.latest_utc else "N/A"

        print(f"\n{asset.icon} {asset.epic} ({asset.arabic_name})")
        print(
            f"   History: {hist.total_bars} HOUR bars ({earliest} -> {latest}) | "
            f"cached_in={hist.cached_bars_loaded}, pages_fetched={hist.pages_fetched} | "
            f"resampled: {row['daily_count']}D / {row['weekly_count']}W"
        )
        print(f"   {'Level':<8} {'Old (00:00 UTC)':>16} {'New (17:00 NY)':>16} {'Diff':>12}")
        for code in ("PDH", "PDL", "WH", "WL", "W.Open"):
            o_val = old_lv.get(code)
            n_val = new_lv.get(code)
            o_str = format_price(o_val, asset.decimals)
            n_str = format_price(n_val, asset.decimals)
            if o_val is not None and n_val is not None:
                diff = n_val - o_val
                d_str = f"{diff:+,.{asset.decimals}f}" if abs(diff) > 1e-9 else "same"
            else:
                d_str = "-"
            print(f"   {code:<8} {o_str:>16} {n_str:>16} {d_str:>12}")


def run_stage2(
    project_root: Path,
    *,
    asset_selector: str | None = None,
    dry_run: bool = False,
    compare_boundaries: bool = False,
    location_override: str | None = None,
    config_rel: str = "config.yaml",
    env_rel: str = ".env",
) -> int:
    _configure_utf8_console()

    config_path = Path(config_rel)
    if not config_path.is_absolute():
        config_path = project_root / config_path

    env_path = Path(env_rel)
    if not env_path.is_absolute():
        env_path = project_root / env_path

    try:
        app_cfg: AppConfig = with_display_location(load_app_config(config_path), location_override)
        selected_assets = _filter_assets(app_cfg.assets, asset_selector)
    except Exception as exc:
        print(f"❌ خطأ في الإعدادات: {exc}", file=sys.stderr)
        return 1

    require_tg = not (dry_run or compare_boundaries)
    try:
        secrets = load_secrets(env_path, require_telegram=require_tg)
    except ValueError as exc:
        msg = str(exc)
        if ":" in msg:
            missing_part = msg.split(":", 1)[1].strip()
            print(format_missing_secrets_help(missing_part), file=sys.stderr)
        else:
            print(f"❌ {msg}", file=sys.stderr)
        return 1

    output_dir = _resolve_dir(project_root, app_cfg.stage2.output_dir)
    cache_dir = _resolve_dir(project_root, app_cfg.stage2.cache_dir)
    if not compare_boundaries:
        output_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.now(timezone.utc)
    rendered_bundles: list[tuple[AssetConfig, Path, Path, Path, str, HourlyHistoryResult, int, int]] = []
    comparison_rows: list[dict] = []

    high_impact_events: list[EconomicEvent] = []
    if not compare_boundaries:
        all_cal, _ = fetch_economic_calendar(
            app_cfg.stage3.calendar_url,
            cache_dir / "economic_calendar.json",
            cache_minutes=app_cfg.stage3.calendar_cache_minutes,
            now_utc=now_utc,
        )
        allowed_ccy = {c.upper() for c in app_cfg.stage3.calendar_currencies}
        impact_rank = {"low": 1, "medium": 2, "high": 3}
        min_rank = impact_rank.get(app_cfg.stage3.chart_news_min_impact.lower(), 2)
        high_impact_events = [
            ev
            for ev in all_cal
            if impact_rank.get(ev.impact.lower(), 0) >= min_rank
            and (not allowed_ccy or ev.country in allowed_ccy)
        ]

    try:
        with CapitalDemoClient(app_cfg.capital, secrets) as cap_client:
            tokens = cap_client.create_session()
            try:
                snapshots = (
                    {}
                    if compare_boundaries
                    else cap_client.get_markets_by_epics(tokens, [a.epic for a in selected_assets])
                )

                for asset in selected_assets:
                    hist = fetch_hourly_history_cached(
                        cap_client,
                        tokens,
                        asset.epic,
                        cache_dir=cache_dir,
                        target_weeks=app_cfg.stage2.hourly_history_weeks,
                        max_pages=app_cfg.stage2.hourly_max_pages,
                        page_delay_sec=app_cfg.stage2.hourly_page_delay_sec,
                        price_source=app_cfg.price_source,
                        now_utc=now_utc,
                    )
                    hourly_candles = hist.candles
                    daily_candles = resample_daily_from_hourly(
                        hourly_candles,
                        tz_name=app_cfg.trading_day.timezone,
                        rollover_hhmm=app_cfg.trading_day.rollover_time,
                        drop_incomplete_first=True,
                    )
                    weekly_candles = resample_weekly_from_hourly(
                        hourly_candles,
                        tz_name=app_cfg.trading_day.timezone,
                        rollover_hhmm=app_cfg.trading_day.rollover_time,
                        drop_incomplete_first=True,
                    )

                    if compare_boundaries:
                        old_daily = cap_client.get_prices(
                            tokens,
                            asset.epic,
                            "DAY",
                            max_points=5,
                            price_source=app_cfg.price_source,
                        )
                        old_weekly = cap_client.get_prices(
                            tokens,
                            asset.epic,
                            "WEEK",
                            max_points=5,
                            price_source=app_cfg.price_source,
                            allow_empty_on_error=True,
                        )
                        comparison_rows.append(
                            {
                                "asset": asset,
                                "history": hist,
                                "daily_count": len(daily_candles),
                                "weekly_count": len(weekly_candles),
                                "old": _extract_summary_levels(old_daily, old_weekly),
                                "new": _extract_summary_levels(daily_candles, weekly_candles),
                            }
                        )
                        continue

                    if not daily_candles or not weekly_candles or not hourly_candles:
                        raise CapitalDemoError(
                            f"لم ترجع شموع كافية للأداة {asset.epic} "
                            f"(HOUR={len(hourly_candles)}, DAY={len(daily_candles)}, WEEK={len(weekly_candles)})."
                        )

                    snap = snapshots.get(asset.epic) or {}
                    live_bid_raw = snap.get("bid")
                    live_bid = (
                        float(live_bid_raw)
                        if live_bid_raw is not None
                        else hourly_candles[-1].close
                    )

                    weekly_hist = fetch_weekly_history_cached(
                        cap_client,
                        tokens,
                        asset.epic,
                        cache_dir=cache_dir,
                        max_pages=app_cfg.stage2.weekly_max_pages,
                        page_delay_sec=app_cfg.stage2.hourly_page_delay_sec,
                        price_source=app_cfg.price_source,
                    )
                    h1_candles = hourly_candles[-app_cfg.stage2.h1_fetch_max :]

                    weekly_analysis = analyze_timeframe(
                        timeframe="Weekly",
                        full_candles=weekly_candles,
                        visible_count=app_cfg.stage2.weekly_visible_candles,
                        daily_candles=daily_candles,
                        h1_candles=h1_candles,
                        weekly_candles=weekly_candles,
                        sessions_cfg=app_cfg.sessions,
                        stage2_cfg=app_cfg.stage2,
                        live_bid=live_bid,
                        market_snapshot=snap,
                        ath_weekly_candles=weekly_hist.candles,
                        ath_history_complete=weekly_hist.reached_start,
                    )
                    daily_analysis = analyze_timeframe(
                        timeframe="Daily",
                        full_candles=daily_candles,
                        visible_count=app_cfg.stage2.daily_visible_candles,
                        daily_candles=daily_candles,
                        h1_candles=h1_candles,
                        weekly_candles=weekly_candles,
                        sessions_cfg=app_cfg.sessions,
                        stage2_cfg=app_cfg.stage2,
                        live_bid=live_bid,
                        market_snapshot=snap,
                        ath_weekly_candles=weekly_hist.candles,
                        ath_history_complete=weekly_hist.reached_start,
                        htf_fvgs=weekly_analysis.all_unfilled_fvgs,
                    )
                    h1_analysis = analyze_timeframe(
                        timeframe="1H",
                        full_candles=h1_candles,
                        visible_count=app_cfg.stage2.h1_visible_candles,
                        daily_candles=daily_candles,
                        h1_candles=h1_candles,
                        weekly_candles=weekly_candles,
                        sessions_cfg=app_cfg.sessions,
                        stage2_cfg=app_cfg.stage2,
                        live_bid=live_bid,
                        market_snapshot=snap,
                        ath_weekly_candles=weekly_hist.candles,
                        ath_history_complete=weekly_hist.reached_start,
                        htf_fvgs=[*daily_analysis.all_unfilled_fvgs, *weekly_analysis.all_unfilled_fvgs],
                    )

                    weekly_path = output_dir / f"{asset.epic}_weekly.png"
                    daily_path = output_dir / f"{asset.epic}_daily.png"
                    h1_path = output_dir / f"{asset.epic}_1h.png"

                    render_timeframe_chart(
                        asset=asset,
                        analysis=weekly_analysis,
                        output_path=weekly_path,
                        tz_name=app_cfg.display_location.timezone,
                        display_location=app_cfg.display_location,
                        stage2_cfg=app_cfg.stage2,
                        now_utc=now_utc,
                    )
                    render_timeframe_chart(
                        asset=asset,
                        analysis=daily_analysis,
                        output_path=daily_path,
                        tz_name=app_cfg.display_location.timezone,
                        display_location=app_cfg.display_location,
                        stage2_cfg=app_cfg.stage2,
                        now_utc=now_utc,
                    )
                    render_timeframe_chart(
                        asset=asset,
                        analysis=h1_analysis,
                        output_path=h1_path,
                        tz_name=app_cfg.display_location.timezone,
                        display_location=app_cfg.display_location,
                        stage2_cfg=app_cfg.stage2,
                        now_utc=now_utc,
                        calendar_events=high_impact_events,
                        news_before_minutes=app_cfg.stage3.do_not_enter.news_before_minutes,
                        news_after_minutes=app_cfg.stage3.do_not_enter.news_after_minutes,
                    )

                    caption = format_stage2_caption(
                        asset=asset,
                        current_bid=live_bid,
                        daily_analysis=daily_analysis,
                        h1_analysis=h1_analysis,
                        weekly_analysis=weekly_analysis,
                        tz_name=app_cfg.display_location.timezone,
                        display_location=app_cfg.display_location,
                        now_utc=now_utc,
                    )
                    rendered_bundles.append(
                        (
                            asset,
                            weekly_path,
                            daily_path,
                            h1_path,
                            caption,
                            hist,
                            len(daily_candles),
                            len(weekly_candles),
                        )
                    )
            finally:
                cap_client.close_session(tokens)
    except CapitalDemoError as exc:
        print(f"❌ خطأ في الاتصال بـ Capital.com DEMO:\n{exc}", file=sys.stderr)
        return 1

    if compare_boundaries:
        _print_boundary_comparison(comparison_rows)
        return 0

    if dry_run:
        print("\n=== معاينة المرحلة 2 (Dry Run — 17:00 NY من الكاش المحلي بدون إرسال لتليجرام) ===\n")
        for asset, weekly_path, daily_path, h1_path, caption, hist, d_cnt, w_cnt in rendered_bundles:
            earliest_s = hist.earliest_utc.strftime("%Y-%m-%d") if hist.earliest_utc else "N/A"
            latest_s = hist.latest_utc.strftime("%Y-%m-%d %H:%M") if hist.latest_utc else "N/A"
            print(
                f"{asset.icon} {asset.arabic_name} ({asset.epic}) | "
                f"HOUR={hist.total_bars} ({earliest_s}..{latest_s} UTC) | "
                f"pages_fetched={hist.pages_fetched} | Daily={d_cnt} | Weekly={w_cnt} (oldest partial candle dropped)"
            )
            print(f"   • Weekly PNG: {weekly_path}")
            print(f"   • Daily PNG : {daily_path}")
            print(f"   • 1H PNG    : {h1_path}")
            print(caption)
            print("-" * 60)
        return 0

    try:
        with TelegramClient(
            bot_token=secrets.telegram_bot_token,
            chat_id=secrets.telegram_chat_id,
            timeout_sec=max(20.0, app_cfg.capital.request_timeout_sec),
        ) as tg_client:
            for asset, weekly_path, daily_path, h1_path, caption, *_ in rendered_bundles:
                tg_client.send_media_group(
                    [weekly_path, daily_path, h1_path],
                    caption=caption,
                    parse_mode="HTML",
                )
                print(f"✅ تم إرسال ألبوم {asset.icon} {asset.arabic_name} ({asset.epic}) إلى تليجرام.")
    except TelegramClientError as exc:
        print(f"❌ فشل إرسال الألبوم إلى تليجرام:\n{exc}", file=sys.stderr)
        return 1

    print("✅ اكتمل تشغيل المرحلة 2 بنجاح (بيئة DEMO فقط — أسعار BID).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_root = Path(__file__).resolve().parents[2]
    return run_stage2(
        project_root,
        asset_selector=args.asset,
        dry_run=args.dry_run,
        compare_boundaries=args.compare_boundaries,
        location_override=args.location,
        config_rel=args.config,
        env_rel=args.env,
    )


if __name__ == "__main__":
    raise SystemExit(main())

