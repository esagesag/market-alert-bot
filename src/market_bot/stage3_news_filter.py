"""Stage 3 CLI: Economic calendar, free RSS news, and 6-rule 'Do Not Enter' filter."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from market_bot.calendar_client import fetch_economic_calendar, get_upcoming_high_impact_events
from market_bot.candles import resample_daily_from_hourly, resample_weekly_from_hourly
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
from market_bot.filters import DoNotEnterResult, evaluate_do_not_enter
from market_bot.formatting import format_stage3_report
from market_bot.history_cache import fetch_hourly_history_cached, fetch_weekly_history_cached
from market_bot.levels import analyze_timeframe
from market_bot.news_client import NewsItem, fetch_market_news, select_news_for_epic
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
        description="Market Alert Bot — Stage 3 Calendar, News & 'Do Not Enter' Filter (DEMO)"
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
        help="Run calendar, news, and filter evaluation on DEMO and print report without sending Telegram.",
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


def _resolve_dir(project_root: Path, configured: str) -> Path:
    path = Path(configured)
    return path if path.is_absolute() else (project_root / path)


def run_stage3(
    project_root: Path,
    *,
    asset_selector: str | None = None,
    dry_run: bool = False,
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

    try:
        secrets = load_secrets(env_path, require_telegram=not dry_run)
    except ValueError as exc:
        msg = str(exc)
        if ":" in msg:
            missing_part = msg.split(":", 1)[1].strip()
            print(format_missing_secrets_help(missing_part), file=sys.stderr)
        else:
            print(f"❌ {msg}", file=sys.stderr)
        return 1

    cache_dir = _resolve_dir(project_root, app_cfg.stage2.cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    chart_out_dir = project_root / "output" / "stage3"
    chart_out_dir.mkdir(parents=True, exist_ok=True)
    now_utc = datetime.now(timezone.utc)

    # 1. Fetch cached free economic calendar & RSS news
    calendar_events, _ = fetch_economic_calendar(
        app_cfg.stage3.calendar_url,
        cache_dir / "economic_calendar.json",
        cache_minutes=app_cfg.stage3.calendar_cache_minutes,
        now_utc=now_utc,
    )
    allowed_ccy = {c.upper() for c in app_cfg.stage3.calendar_currencies}
    impact_rank = {"low": 1, "medium": 2, "high": 3}
    chart_min_rank = impact_rank.get(app_cfg.stage3.chart_news_min_impact.lower(), 2)
    high_impact_events = [
        ev
        for ev in calendar_events
        if impact_rank.get(ev.impact.lower(), 0) >= chart_min_rank
        and (not allowed_ccy or ev.country in allowed_ccy)
    ]
    upcoming_events = get_upcoming_high_impact_events(
        calendar_events,
        now_utc,
        currencies=app_cfg.stage3.calendar_currencies,
        hours_ahead=24,
        min_impact=app_cfg.stage3.calendar_min_impact,
    )
    all_news = fetch_market_news(
        app_cfg.stage3.news_feeds,
        cache_dir / "market_news.json",
        cache_minutes=app_cfg.stage3.news_cache_minutes,
        now_utc=now_utc,
    )

    selected_epics = [a.epic for a in selected_assets]
    relevant_headlines: list[NewsItem] = []
    seen_titles: set[str] = set()
    for epic in selected_epics:
        for item in select_news_for_epic(all_news, epic, limit=app_cfg.stage3.news_max_items_per_asset):
            if item.title not in seen_titles:
                seen_titles.add(item.title)
                relevant_headlines.append(item)
    if not relevant_headlines:
        relevant_headlines = all_news[:4]

    # 2. Evaluate all 6 Do Not Enter rules & render annotated 1H charts per asset
    asset_results: list[tuple[AssetConfig, DoNotEnterResult]] = []
    chart_paths: list[Path] = []
    try:
        with CapitalDemoClient(app_cfg.capital, secrets) as cap_client:
            tokens = cap_client.create_session()
            try:
                snapshots = cap_client.get_markets_by_epics(tokens, selected_epics)
                for asset in selected_assets:
                    snap = snapshots.get(asset.epic) or {}
                    live_bid = float(snap["bid"]) if snap.get("bid") is not None else None
                    live_offer = float(snap["offer"]) if snap.get("offer") is not None else None
                    live_spread = (
                        (live_offer - live_bid)
                        if (live_bid is not None and live_offer is not None and live_offer >= live_bid)
                        else None
                    )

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
                    weekly_hist = fetch_weekly_history_cached(
                        cap_client,
                        tokens,
                        asset.epic,
                        cache_dir=cache_dir,
                        max_pages=app_cfg.stage2.weekly_max_pages,
                        page_delay_sec=app_cfg.stage2.hourly_page_delay_sec,
                        price_source=app_cfg.price_source,
                    )
                    m5_candles = cap_client.get_prices(
                        tokens,
                        asset.epic,
                        "MINUTE_5",
                        max_points=20,
                        price_source=app_cfg.price_source,
                        allow_empty_on_error=True,
                    )
                    normal_spread = cap_client.get_normal_spread(
                        tokens,
                        asset.epic,
                        lookback_bars=app_cfg.stage3.do_not_enter.normal_spread_lookback_bars,
                    )

                    result = evaluate_do_not_enter(
                        epic=asset.epic,
                        now_utc=now_utc,
                        calendar_events=calendar_events,
                        calendar_currencies=app_cfg.stage3.calendar_currencies,
                        calendar_min_impact=app_cfg.stage3.calendar_min_impact,
                        m5_candles=m5_candles,
                        hourly_candles=hist.candles,
                        daily_candles=daily_candles,
                        live_spread=live_spread,
                        normal_spread=normal_spread,
                        cfg=app_cfg.stage3.do_not_enter,
                        market_snapshot=snap,
                        live_bid=live_bid,
                    )
                    asset_results.append((asset, result))

                    if hist.candles and daily_candles and weekly_candles:
                        h1_slice = hist.candles[-app_cfg.stage2.h1_fetch_max :]
                        effective_bid = live_bid if live_bid is not None else hist.candles[-1].close
                        w_an = analyze_timeframe(
                            timeframe="Weekly",
                            full_candles=weekly_candles,
                            visible_count=app_cfg.stage2.weekly_visible_candles,
                            daily_candles=daily_candles,
                            h1_candles=h1_slice,
                            weekly_candles=weekly_candles,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=effective_bid,
                            market_snapshot=snap,
                            ath_weekly_candles=weekly_hist.candles,
                            ath_history_complete=weekly_hist.reached_start,
                        )
                        d_an = analyze_timeframe(
                            timeframe="Daily",
                            full_candles=daily_candles,
                            visible_count=app_cfg.stage2.daily_visible_candles,
                            daily_candles=daily_candles,
                            h1_candles=h1_slice,
                            weekly_candles=weekly_candles,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=effective_bid,
                            market_snapshot=snap,
                            ath_weekly_candles=weekly_hist.candles,
                            ath_history_complete=weekly_hist.reached_start,
                        )
                        h1_an = analyze_timeframe(
                            timeframe="1H",
                            full_candles=h1_slice,
                            visible_count=app_cfg.stage2.h1_visible_candles,
                            daily_candles=daily_candles,
                            h1_candles=h1_slice,
                            weekly_candles=weekly_candles,
                            sessions_cfg=app_cfg.sessions,
                            stage2_cfg=app_cfg.stage2,
                            live_bid=effective_bid,
                            market_snapshot=snap,
                            ath_weekly_candles=weekly_hist.candles,
                            ath_history_complete=weekly_hist.reached_start,
                            htf_fvgs=[*d_an.all_unfilled_fvgs, *w_an.all_unfilled_fvgs],
                        )
                        out_png = chart_out_dir / f"{asset.epic}_1h_news.png"
                        render_timeframe_chart(
                            asset=asset,
                            analysis=h1_an,
                            output_path=out_png,
                            tz_name=app_cfg.display_location.timezone,
                            display_location=app_cfg.display_location,
                            stage2_cfg=app_cfg.stage2,
                            now_utc=now_utc,
                            calendar_events=high_impact_events,
                            news_before_minutes=app_cfg.stage3.do_not_enter.news_before_minutes,
                            news_after_minutes=app_cfg.stage3.do_not_enter.news_after_minutes,
                            filter_result=result,
                        )
                        chart_paths.append(out_png)
            finally:
                cap_client.close_session(tokens)
    except CapitalDemoError as exc:
        print(f"❌ خطأ في الاتصال بـ Capital.com DEMO:\n{exc}", file=sys.stderr)
        return 1

    report_html = format_stage3_report(
        asset_results=asset_results,
        upcoming_events=upcoming_events,
        headlines=relevant_headlines,
        tz_name=app_cfg.display_location.timezone,
        now_utc=now_utc,
        display_location=app_cfg.display_location,
    )

    if dry_run:
        print("\n=== معاينة المرحلة 3 (Dry Run — لم يتم الإرسال لتليجرام) ===\n")
        for p in chart_paths:
            print(f"🖼️ Chart PNG: {p}")
        print()
        print(report_html)
        return 0

    try:
        with TelegramClient(
            bot_token=secrets.telegram_bot_token,
            chat_id=secrets.telegram_chat_id,
            timeout_sec=max(20.0, app_cfg.capital.request_timeout_sec),
        ) as tg_client:
            if len(chart_paths) >= 2:
                tg_client.send_media_group(chart_paths[:10], caption=report_html, parse_mode="HTML")
            elif len(chart_paths) == 1:
                tg_client.send_photo(chart_paths[0], caption=report_html, parse_mode="HTML")
            else:
                tg_client.send_message(report_html, parse_mode="HTML")
    except TelegramClientError as exc:
        print(f"❌ فشل إرسال تقرير المرحلة 3 إلى تليجرام:\n{exc}", file=sys.stderr)
        return 1

    print("✅ تم إرسال شارتات وتقرير المرحلة 3 (الأخبار والفلتر) إلى تليجرام بنجاح.")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_root = Path(__file__).resolve().parents[2]
    return run_stage3(
        project_root,
        asset_selector=args.asset,
        dry_run=args.dry_run,
        location_override=args.location,
        config_rel=args.config,
        env_rel=args.env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
