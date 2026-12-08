"""Tests for the pre-Stage-3 tuning: ATH history, trading-date labels, partial first candle, caption safety."""

from __future__ import annotations

import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from market_bot.candles import Candle, resample_daily_from_hourly, resample_weekly_from_hourly
from market_bot.capital_client import CapitalDemoClient, SessionTokens
from market_bot.charting import candle_axis_label
from market_bot.config import CapitalConfig, Secrets, SessionsConfig, Stage2Config
from market_bot.formatting import truncate_html_caption
from market_bot.history_cache import fetch_weekly_history_cached, load_cache_meta
from market_bot.levels import compute_market_levels


def _hourly(start: datetime, hours: int) -> list[Candle]:
    return [
        Candle(
            time_utc=start + timedelta(hours=i),
            open=100.0 + i * 0.1,
            high=101.0 + i * 0.1,
            low=99.0 + i * 0.1,
            close=100.5 + i * 0.1,
            volume=10.0,
        )
        for i in range(hours)
    ]


def test_partial_oldest_candle_dropped_only_when_requested() -> None:
    # History starts Wed 10:00 UTC -> the first trading day and first trading week are partial.
    mid_week = _hourly(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc), 24 * 7)
    daily_all = resample_daily_from_hourly(mid_week)
    daily_cut = resample_daily_from_hourly(mid_week, drop_incomplete_first=True)
    assert len(daily_cut) == len(daily_all) - 1
    assert daily_cut[0].label_date == date(2026, 12, 3)

    weekly_all = resample_weekly_from_hourly(mid_week)
    weekly_cut = resample_weekly_from_hourly(mid_week, drop_incomplete_first=True)
    assert len(weekly_cut) == len(weekly_all) - 1
    assert weekly_cut[0].label_date == date(2026, 12, 7)

    # History that starts exactly at the Sunday 17:00 NY open (22:00 UTC in winter) keeps everything.
    from_open = _hourly(datetime(2026, 11, 29, 22, 0, tzinfo=timezone.utc), 24 * 10)
    assert len(resample_daily_from_hourly(from_open, drop_incomplete_first=True)) == len(
        resample_daily_from_hourly(from_open)
    )
    kept_weekly = resample_weekly_from_hourly(from_open, drop_incomplete_first=True)
    assert kept_weekly[0].label_date == date(2026, 11, 30)

    # A market that re-opens one hour late after the break (GOLD, 23:00 UTC) is still complete.
    late_open = _hourly(datetime(2026, 11, 29, 23, 0, tzinfo=timezone.utc), 24 * 10)
    assert resample_weekly_from_hourly(late_open, drop_incomplete_first=True)[0].label_date == date(2026, 11, 30)


def test_axis_label_uses_trading_date_in_us_dst_only_week() -> None:
    cairo = ZoneInfo("Africa/Cairo")
    riyadh = ZoneInfo("Asia/Riyadh")

    # Mar 2026: US already EDT (17:00 NY = 21:00 UTC) while Cairo is still EET (UTC+2).
    # Trading day "Thu 19 Mar" opens Wed 18 Mar 21:00 UTC = 23:00 in Cairo (still the 18th!).
    bars = _hourly(datetime(2026, 3, 18, 21, 0, tzinfo=timezone.utc), 24)
    daily = resample_daily_from_hourly(bars)
    assert daily[0].label_date == date(2026, 3, 19)
    assert daily[0].time_utc.astimezone(cairo).strftime("%Y-%m-%d") == "2026-03-18"  # the old, wrong label
    assert candle_axis_label(daily[0], "Daily", cairo) == "2026-03-19"
    assert candle_axis_label(daily[0], "Daily", riyadh) == "2026-03-19"

    # Weekly candle opens Sunday 15 Mar 21:00 UTC and must be labelled with Monday 16 Mar.
    week_bars = _hourly(datetime(2026, 3, 15, 21, 0, tzinfo=timezone.utc), 24 * 5)
    weekly = resample_weekly_from_hourly(week_bars)
    assert candle_axis_label(weekly[0], "Weekly", cairo) == "2026-03-16"
    assert candle_axis_label(weekly[0], "Weekly", riyadh) == "2026-03-16"

    # 1H labels still follow the display timezone (and its own DST).
    assert candle_axis_label(week_bars[0], "1H", cairo) == "03-15 23:00"
    assert candle_axis_label(week_bars[0], "1H", riyadh) == "03-16 00:00"


def test_html_caption_truncation_never_breaks_tags() -> None:
    line = "<b>الذهب</b> <code>" + "1234.56 | " * 12 + "</code>"
    caption = "\n".join(["<b>HEADER</b>"] + [line] * 10 + ["<i>FOOTER</i>"])
    assert len(caption) > 1020

    result = truncate_html_caption(caption, 1020)
    assert len(result) <= 1020
    assert result.startswith("<b>HEADER</b>") and result.endswith("<i>FOOTER</i>")
    for tag in ("b", "code", "i"):
        assert result.count(f"<{tag}>") == result.count(f"</{tag}>")

    # One giant line cannot be shortened by dropping lines -> falls back to safe plain text.
    giant = "<b>" + "x&amp;" * 600 + "</b>"
    fallback = truncate_html_caption(giant, 1020)
    assert len(fallback) <= 1020
    assert "<" not in fallback and ">" not in fallback
    assert not fallback.rstrip("…").endswith("&") and not fallback.rstrip("…").endswith("&am")

    short = "<b>ok</b>"
    assert truncate_html_caption(short, 1020) == short


def _weekly_rows(first_week: datetime, count: int) -> list[dict[str, Any]]:
    rows = []
    for i in range(count):
        dt = first_week + timedelta(weeks=i)
        base = 100.0 + i * 0.01
        rows.append(
            {
                "snapshotTimeUTC": dt.strftime("%Y-%m-%dT%H:%M:%S"),
                "openPrice": {"bid": base, "ask": base + 1},
                "highPrice": {"bid": base + 2, "ask": base + 3},
                "lowPrice": {"bid": base - 1, "ask": base},
                "closePrice": {"bid": base + 1, "ask": base + 2},
                "lastTradedVolume": 1,
            }
        )
    return rows


def _client(handler: Any) -> tuple[CapitalDemoClient, SessionTokens]:
    cfg = CapitalConfig(
        rest_base_url="https://demo-api-capital.backend-capital.com",
        ws_url_fallback="wss://api-streaming-capital.backend-capital.com/connect",
        request_timeout_sec=5.0,
        ws_collect_sec=1.0,
    )
    client = CapitalDemoClient(
        cfg,
        Secrets("k", "u", "p", "t", "c"),
        http_client=httpx.Client(base_url=cfg.rest_base_url, transport=httpx.MockTransport(handler)),
    )
    return client, SessionTokens("cst", "sec", "wss://api-streaming-capital.backend-capital.com/")


def test_weekly_history_paginates_to_real_start_then_uses_cache(tmp_path: Path) -> None:
    older_start = datetime(1990, 1, 1, tzinfo=timezone.utc)  # 400 weeks
    newer_start = older_start + timedelta(weeks=400)  # 1000 weeks (a full page)
    calls: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        to_param = request.url.params.get("to")
        calls.append(to_param)
        if to_param is None:
            return httpx.Response(200, json={"prices": _weekly_rows(newer_start, 1000)})
        return httpx.Response(200, json={"prices": _weekly_rows(older_start, 400)})  # short page = real start

    client, tokens = _client(handler)
    first = fetch_weekly_history_cached(
        client, tokens, "GOLD", cache_dir=tmp_path, max_pages=5, page_delay_sec=0.0
    )
    assert first.pages_fetched == 2
    assert first.total_bars == 1400
    assert first.reached_start is True
    assert load_cache_meta(first.cache_path) == {"reached_start": True}
    assert first.earliest_utc == older_start

    calls.clear()
    second = fetch_weekly_history_cached(
        client, tokens, "GOLD", cache_dir=tmp_path, max_pages=5, page_delay_sec=0.0
    )
    assert calls == [None]  # cache already complete -> only the latest page is refreshed
    assert second.pages_fetched == 1
    assert second.total_bars == 1400
    assert second.reached_start is True

    # If the broker keeps returning full pages and we hit max_pages, history is NOT proven complete.
    def endless(request: httpx.Request) -> httpx.Response:
        to_param = request.url.params.get("to")
        start = newer_start if to_param is None else datetime.fromisoformat(to_param) - timedelta(weeks=1000)
        return httpx.Response(200, json={"prices": _weekly_rows(start.replace(tzinfo=timezone.utc), 1000)})

    client2, tokens2 = _client(endless)
    capped = fetch_weekly_history_cached(
        client2, tokens2, "OIL_CRUDE", cache_dir=tmp_path, max_pages=3, page_delay_sec=0.0
    )
    assert capped.pages_fetched == 3
    assert capped.reached_start is False


def test_ath_only_when_full_history_is_proven() -> None:
    day = datetime(2026, 12, 8, tzinfo=timezone.utc)
    hourly = _hourly(day - timedelta(hours=60), 60)
    daily = resample_daily_from_hourly(hourly)
    weekly = [
        Candle(datetime(1988, 7, 25, tzinfo=timezone.utc), 300, 5000.0, 290, 310, 1.0),
        Candle(datetime(2026, 12, 7, tzinfo=timezone.utc), 3800, 3820, 3750, 3790, 1.0),
    ]
    kwargs: dict[str, Any] = dict(
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=resample_weekly_from_hourly(hourly),
        timeframe_candles=hourly,
        timeframe_atr=5.0,
        current_bid=3790.0,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        timeframe="1H",
        ath_weekly_candles=weekly,
    )

    levels_ok, supported, note = compute_market_levels(ath_history_complete=True, **kwargs)
    assert supported is True and "1988" in note
    assert any(lv.code == "ATH" and lv.price == 5000.0 for lv in levels_ok)

    levels_no, supported_no, note_no = compute_market_levels(ath_history_complete=False, **kwargs)
    assert supported_no is False and "not fully loaded" in note_no
    assert not any(lv.code == "ATH" for lv in levels_no)


def test_htf_fvg_selection_and_chart_rendering(tmp_path: Path) -> None:
    from market_bot.charting import render_timeframe_chart
    from market_bot.config import AssetConfig
    from market_bot.levels import FVGZone, analyze_timeframe, select_nearby_htf_fvgs

    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    h1_candles = _hourly(base, 80)  # prices ~100..108
    daily_candles = resample_daily_from_hourly(h1_candles)
    weekly_candles = resample_weekly_from_hourly(h1_candles)

    near_daily_fvg = FVGZone("bearish", 104.0, 106.0, base, 1, "Daily", partially_filled=True)
    far_weekly_fvg = FVGZone("bullish", 40.0, 45.0, base, 0, "Weekly")  # far below visible range -> excluded

    selected = select_nearby_htf_fvgs([near_daily_fvg, far_weekly_fvg], h1_candles, current_bid=103.0)
    assert selected == [near_daily_fvg]

    analysis = analyze_timeframe(
        timeframe="1H",
        full_candles=h1_candles,
        visible_count=80,
        daily_candles=daily_candles,
        h1_candles=h1_candles,
        weekly_candles=weekly_candles,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=103.0,
        htf_fvgs=[near_daily_fvg, far_weekly_fvg],
    )
    assert analysis.htf_fvgs == [near_daily_fvg]

    out_png = tmp_path / "GOLD_1h_htf.png"
    render_timeframe_chart(
        asset=AssetConfig("gold", "الذهب", "🥇", "GOLD", 2, ("Gold",)),
        analysis=analysis,
        output_path=out_png,
    )
    assert out_png.exists() and out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")


def test_stage2_caption_concise_and_shows_ath_value() -> None:
    from market_bot.config import DISPLAY_LOCATIONS, AssetConfig
    from market_bot.formatting import format_stage2_caption
    from market_bot.levels import analyze_timeframe

    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    hourly = _hourly(base, 80)
    daily = resample_daily_from_hourly(hourly)
    weekly = resample_weekly_from_hourly(hourly)
    ath_weekly = [
        Candle(datetime(1988, 7, 25, tzinfo=timezone.utc), 300, 5597.89, 290, 310, 1.0),
        Candle(datetime(2026, 12, 7, tzinfo=timezone.utc), 3770, 3822, 3747, 3775, 1.0),
    ]
    w_analysis = analyze_timeframe(
        timeframe="Weekly",
        full_candles=weekly,
        visible_count=60,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=3775.0,
        ath_weekly_candles=ath_weekly,
        ath_history_complete=True,
    )
    d_analysis = analyze_timeframe(
        timeframe="Daily",
        full_candles=daily,
        visible_count=80,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=3775.0,
        ath_weekly_candles=ath_weekly,
        ath_history_complete=True,
    )
    h1_analysis = analyze_timeframe(
        timeframe="1H",
        full_candles=hourly,
        visible_count=80,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=3775.0,
        ath_weekly_candles=ath_weekly,
        ath_history_complete=True,
    )
    caption = format_stage2_caption(
        asset=AssetConfig("gold", "الذهب", "🥇", "GOLD", 2, ("Gold",)),
        current_bid=3775.0,
        daily_analysis=d_analysis,
        h1_analysis=h1_analysis,
        weekly_analysis=w_analysis,
        tz_name="Africa/Cairo",
        display_location=DISPLAY_LOCATIONS["cairo"],
        now_utc=datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc),
    )
    assert "5,597.89" in caption
    assert "بتوقيت القاهرة" in caption
    assert "\u200f" in caption
    assert len(caption) < 500
