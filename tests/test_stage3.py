"""Offline unit tests for Stage 3: calendar, RSS news, and 6-rule Do Not Enter filter."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from market_bot.calendar_client import (
    EconomicEvent,
    fetch_economic_calendar,
    find_active_news_blackout,
    parse_forex_factory_events,
)
from market_bot.candles import Candle
from market_bot.capital_client import CapitalDemoClient
from market_bot.config import CapitalConfig, DoNotEnterConfig, NewsFeedConfig, Secrets
from market_bot.filters import (
    compute_adr_used_pct,
    compute_efficiency_ratio,
    compute_same_hour_tick_volume_ratio,
    evaluate_do_not_enter,
    is_in_quiet_window,
)
from market_bot.news_client import fetch_market_news, parse_rss_xml, select_news_for_epic
from market_bot.stage3_news_filter import run_stage3
from market_bot.telegram_client import TelegramClient


def _c(dt: datetime, o: float, h: float, l: float, c: float, v: float = 100.0) -> Candle:
    return Candle(time_utc=dt, open=o, high=h, low=l, close=c, volume=v)


def test_forex_factory_calendar_parse_and_blackout_window(tmp_path: Path) -> None:
    raw = [
        {
            "title": "US CPI m/m",
            "country": "USD",
            "date": "2026-12-08T08:30:00-05:00",  # 13:30 UTC
            "impact": "High",
            "forecast": "0.3%",
            "previous": "0.2%",
        },
        {
            "title": "Minor Speech",
            "country": "USD",
            "date": "2026-12-08T09:00:00-05:00",
            "impact": "Low",
        },
        {
            "title": "ECB Press Conference",
            "country": "EUR",
            "date": "2026-12-08T08:30:00-05:00",
            "impact": "High",
        },
    ]
    events = parse_forex_factory_events(raw)
    assert len(events) == 3
    cpi_utc = datetime(2026, 12, 8, 13, 30, tzinfo=timezone.utc)
    assert events[0].time_utc == cpi_utc

    # Inside [-30m, +15m] -> blocked
    assert len(find_active_news_blackout(events, cpi_utc - timedelta(minutes=30), currencies=("USD",))) == 1
    assert len(find_active_news_blackout(events, cpi_utc, currencies=("USD",))) == 1
    assert len(find_active_news_blackout(events, cpi_utc + timedelta(minutes=15), currencies=("USD",))) == 1

    # Outside [-30m, +15m] -> allowed
    assert find_active_news_blackout(events, cpi_utc - timedelta(minutes=31), currencies=("USD",)) == []
    assert find_active_news_blackout(events, cpi_utc + timedelta(minutes=16), currencies=("USD",)) == []

    # Cache test: first call fetches, second call uses cache
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        return httpx.Response(200, json=raw)

    cache_file = tmp_path / "cal.json"
    client = httpx.Client(transport=httpx.MockTransport(handler))
    ev1, from_cache1 = fetch_economic_calendar(
        "https://example.test/cal.json", cache_file, cache_minutes=45, now_utc=cpi_utc, http_client=client
    )
    ev2, from_cache2 = fetch_economic_calendar(
        "https://example.test/cal.json",
        cache_file,
        cache_minutes=45,
        now_utc=cpi_utc + timedelta(minutes=10),
        http_client=client,
    )
    assert calls["n"] == 1
    assert from_cache1 is False and from_cache2 is True
    assert len(ev1) == len(ev2) == 3


def test_rss_news_parsing_and_asset_matching(tmp_path: Path) -> None:
    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel>
      <item>
        <title>Gold rallies as Fed signals rate pause</title>
        <link>https://example.test/1</link>
        <pubDate>Tue, 08 Dec 2026 15:00:00 GMT</pubDate>
      </item>
      <item>
        <title>Bitcoin ETF inflows surge above $500M</title>
        <link>https://example.test/2</link>
        <pubDate>Tue, 08 Dec 2026 14:30:00 GMT</pubDate>
      </item>
    </channel></rss>
    """
    items = parse_rss_xml(rss_xml, "FXStreet", ("GOLD", "OIL_CRUDE", "US100", "BTCUSD"))
    assert len(items) == 2
    assert "GOLD" in items[0].matched_epics
    assert "BTCUSD" in items[1].matched_epics
    assert len(select_news_for_epic(items, "BTCUSD", limit=2)) == 1

    feeds = (NewsFeedConfig("FXStreet", "https://example.test/rss", ("GOLD", "BTCUSD")),)
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, content=rss_xml)))
    fetched = fetch_market_news(
        feeds,
        tmp_path / "news.json",
        cache_minutes=5,
        now_utc=datetime(2026, 12, 8, 16, 0, tzinfo=timezone.utc),
        http_client=client,
    )
    assert len(fetched) == 2


def test_do_not_enter_all_six_rules() -> None:
    cfg = DoNotEnterConfig()
    # Clean baseline (15:00 UTC = 18:00 Riyadh, outside 00:30-03:00 Riyadh)
    now_clean = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)

    # Clean trending 5m candles (ER = 1.0)
    m5_trend = [_c(now_clean - timedelta(minutes=5 * (14 - i)), 100 + i, 101 + i, 99.5 + i, 100.8 + i) for i in range(14)]
    # Choppy 5m candles (alternating +1 / -1 -> ER ~ 0.0)
    m5_chop = [
        _c(now_clean - timedelta(minutes=5 * (14 - i)), 100, 102, 98, 101 if i % 2 == 0 else 100)
        for i in range(14)
    ]
    assert (compute_efficiency_ratio(m5_trend, 12) or 0) > 0.9
    assert (compute_efficiency_ratio(m5_chop, 12) or 1) < 0.3

    # Hourly candles with average volume = 200 at hour 14 UTC, latest closed bar = 220 (clean) vs 80 (blocked)
    h1_clean = [
        _c(datetime(2026, 12, 1 + d, 14, 0, tzinfo=timezone.utc), 100, 102, 99, 101, v=200.0)
        for d in range(6)
    ] + [
        _c(datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc), 100, 102, 99, 101, v=220.0),
        _c(datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc), 101, 102, 100, 101.5, v=50.0),
    ]
    h1_low_vol = h1_clean[:-2] + [
        _c(datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc), 100, 102, 99, 101, v=80.0),  # 40% < 60%
        _c(datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc), 101, 102, 100, 101.5, v=50.0),
    ]
    assert (compute_same_hour_tick_volume_ratio(h1_clean)[0] or 0) > 1.0
    assert (compute_same_hour_tick_volume_ratio(h1_low_vol)[0] or 1) < 0.6

    # Daily candles: ADR(14) = 20.0; today range = 10.0 (50% clean) vs 19.0 (95% blocked)
    daily_clean = [
        _c(datetime(2026, 11, 20, 22, 0, tzinfo=timezone.utc) + timedelta(days=i), 100, 120, 100, 110)
        for i in range(15)
    ] + [_c(datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc), 105, 115, 105, 110)]
    daily_exhausted = daily_clean[:-1] + [
        _c(datetime(2026, 12, 7, 22, 0, tzinfo=timezone.utc), 100, 119, 100, 118)  # 95% ADR
    ]
    assert (compute_adr_used_pct(daily_clean)[0] or 100) == pytest.approx(50.0)
    assert (compute_adr_used_pct(daily_exhausted)[0] or 0) == pytest.approx(95.0)

    # Quiet window: 22:00 UTC = 01:00 Riyadh -> inside 00:30-03:00 Riyadh
    assert is_in_quiet_window(datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc))[0] is True
    assert is_in_quiet_window(now_clean)[0] is False

    # 0) All rules pass -> allowed=True
    res_ok = evaluate_do_not_enter(
        epic="GOLD",
        now_utc=now_clean,
        calendar_events=[],
        calendar_currencies=("USD",),
        calendar_min_impact="High",
        m5_candles=m5_trend,
        hourly_candles=h1_clean,
        daily_candles=daily_clean,
        live_spread=0.50,
        normal_spread=0.40,
        cfg=cfg,
    )
    assert res_ok.allowed is True
    assert res_ok.blocking_checks == []

    # 1) High-impact news blocks
    ev = EconomicEvent("NFP", "USD", "High", now_clean + timedelta(minutes=10))
    res_news = evaluate_do_not_enter(
        epic="GOLD", now_utc=now_clean, calendar_events=[ev], calendar_currencies=("USD",),
        calendar_min_impact="High", m5_candles=m5_trend, hourly_candles=h1_clean,
        daily_candles=daily_clean, live_spread=0.5, normal_spread=0.4, cfg=cfg,
    )
    assert not res_news.allowed and [c.rule_id for c in res_news.blocking_checks] == ["high_impact_news"]

    # 2) Low ER blocks
    res_er = evaluate_do_not_enter(
        epic="GOLD", now_utc=now_clean, calendar_events=[], calendar_currencies=("USD",),
        calendar_min_impact="High", m5_candles=m5_chop, hourly_candles=h1_clean,
        daily_candles=daily_clean, live_spread=0.5, normal_spread=0.4, cfg=cfg,
    )
    assert not res_er.allowed and [c.rule_id for c in res_er.blocking_checks] == ["efficiency_ratio_1h"]

    # 3) Low tick volume blocks
    res_vol = evaluate_do_not_enter(
        epic="GOLD", now_utc=now_clean, calendar_events=[], calendar_currencies=("USD",),
        calendar_min_impact="High", m5_candles=m5_trend, hourly_candles=h1_low_vol,
        daily_candles=daily_clean, live_spread=0.5, normal_spread=0.4, cfg=cfg,
    )
    assert not res_vol.allowed and [c.rule_id for c in res_vol.blocking_checks] == ["tick_volume_same_hour"]

    # 4) Quiet Riyadh window blocks (22:00 UTC = 01:00 Riyadh)
    res_quiet = evaluate_do_not_enter(
        epic="GOLD", now_utc=datetime(2026, 12, 8, 22, 0, tzinfo=timezone.utc),
        calendar_events=[], calendar_currencies=("USD",), calendar_min_impact="High",
        m5_candles=m5_trend, hourly_candles=h1_clean, daily_candles=daily_clean,
        live_spread=0.5, normal_spread=0.4, cfg=cfg,
    )
    assert not res_quiet.allowed and [c.rule_id for c in res_quiet.blocking_checks] == ["riyadh_quiet_window"]

    # 5) ADR >= 90% blocks
    res_adr = evaluate_do_not_enter(
        epic="GOLD", now_utc=now_clean, calendar_events=[], calendar_currencies=("USD",),
        calendar_min_impact="High", m5_candles=m5_trend, hourly_candles=h1_clean,
        daily_candles=daily_exhausted, live_spread=0.5, normal_spread=0.4, cfg=cfg,
    )
    assert not res_adr.allowed and [c.rule_id for c in res_adr.blocking_checks] == ["adr_used"]

    # 6) Spread > 2x normal blocks
    res_sp = evaluate_do_not_enter(
        epic="GOLD", now_utc=now_clean, calendar_events=[], calendar_currencies=("USD",),
        calendar_min_impact="High", m5_candles=m5_trend, hourly_candles=h1_clean,
        daily_candles=daily_clean, live_spread=1.05, normal_spread=0.40, cfg=cfg,
    )
    assert not res_sp.allowed and [c.rule_id for c in res_sp.blocking_checks] == ["spread_spike"]


def test_stage3_end_to_end_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config.yaml").write_text(
        (PROJECT_ROOT / "config.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text(
        "\n".join(
            [
                "CAPITAL_API_KEY=TEST_KEY",
                "CAPITAL_IDENTIFIER=demo@example.com",
                "CAPITAL_PASSWORD=TEST_PASS",
                "TELEGRAM_BOT_TOKEN=111:TEST_TG_TOKEN",
                "TELEGRAM_CHAT_ID=555666",
            ]
        ),
        encoding="utf-8",
    )

    def _rows(count: int, step_min: int) -> list[dict[str, Any]]:
        start = datetime(2026, 11, 20, 0, 0, tzinfo=timezone.utc)
        return [
            {
                "snapshotTimeUTC": (start + timedelta(minutes=i * step_min)).strftime("%Y-%m-%dT%H:%M:%S"),
                "openPrice": {"bid": 3700.0 + i * 0.2, "ask": 3700.5 + i * 0.2},
                "highPrice": {"bid": 3702.0 + i * 0.2, "ask": 3702.5 + i * 0.2},
                "lowPrice": {"bid": 3699.0 + i * 0.2, "ask": 3699.5 + i * 0.2},
                "closePrice": {"bid": 3701.0 + i * 0.2, "ask": 3701.5 + i * 0.2},
                "lastTradedVolume": 200,
            }
            for i in range(count)
        ]

    def cap_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/session":
            return httpx.Response(
                200,
                headers={"CST": "MOCK_CST", "X-SECURITY-TOKEN": "MOCK_SEC"},
                json={"streamingHost": "wss://api-streaming-capital.backend-capital.com/"},
            )
        if request.method == "GET" and request.url.path == "/api/v1/markets":
            return httpx.Response(
                200,
                json={
                    "marketDetails": [
                        {
                            "instrument": {"epic": "GOLD", "name": "Gold", "symbol": "Gold"},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 3770.0, "offer": 3770.5, "high": 3785.0, "low": 3760.0},
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path == "/api/v1/prices/GOLD":
            res = request.url.params.get("resolution")
            if request.url.params.get("to"):
                return httpx.Response(200, json={"prices": []})
            if res == "MINUTE_5":
                return httpx.Response(200, json={"prices": _rows(20, 5)})
            return httpx.Response(200, json={"prices": _rows(120, 60)})
        if request.method == "DELETE" and request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"status": "OK"})
        return httpx.Response(404)

    tg_sent: list[dict[str, Any]] = []

    def tg_handler(request: httpx.Request) -> httpx.Response:
        tg_sent.append({"path": request.url.path, "body": request.content.decode("utf-8", errors="ignore")})
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 77}})

    orig_cap_init = CapitalDemoClient.__init__
    orig_tg_init = TelegramClient.__init__

    def patched_cap_init(self: CapitalDemoClient, capital_cfg: CapitalConfig, secrets: Secrets, **kwargs: Any) -> None:
        mock_http = httpx.Client(base_url=capital_cfg.rest_base_url, transport=httpx.MockTransport(cap_handler))
        orig_cap_init(self, capital_cfg, secrets, http_client=mock_http)

    def patched_tg_init(self: TelegramClient, bot_token: str, chat_id: str, **kwargs: Any) -> None:
        mock_http = httpx.Client(transport=httpx.MockTransport(tg_handler))
        orig_tg_init(self, bot_token, chat_id, http_client=mock_http)

    monkeypatch.setattr(CapitalDemoClient, "__init__", patched_cap_init)
    monkeypatch.setattr(TelegramClient, "__init__", patched_tg_init)
    monkeypatch.setattr(
        "market_bot.stage3_news_filter.fetch_economic_calendar",
        lambda *a, **kw: ([EconomicEvent("US CPI", "USD", "High", datetime.now(timezone.utc) + timedelta(hours=2))], False),
    )
    monkeypatch.setattr(
        "market_bot.stage3_news_filter.fetch_market_news",
        lambda *a, **kw: [],
    )

    code = run_stage3(tmp_path, asset_selector="GOLD", dry_run=False, location_override="cairo")
    assert code == 0
    assert len(tg_sent) == 1
    assert tg_sent[0]["path"] == "/bot111:TEST_TG_TOKEN/sendPhoto"
    body = tg_sent[0]["body"]
    assert "بتوقيت القاهرة" in body
    assert "GOLD" in body
    assert "US CPI" in body
    assert (tmp_path / "output" / "stage3" / "GOLD_1h_news.png").exists()


def test_chart_renders_past_and_upcoming_news_shading_and_filter_badge(tmp_path: Path) -> None:
    from market_bot.candles import resample_daily_from_hourly, resample_weekly_from_hourly
    from market_bot.charting import abbreviate_event_title, render_timeframe_chart
    from market_bot.config import AssetConfig, SessionsConfig, Stage2Config
    from market_bot.levels import analyze_timeframe

    assert abbreviate_event_title("Core CPI m/m") == "CPI"
    assert abbreviate_event_title("Non-Farm Employment Change") == "NFP"
    assert abbreviate_event_title("FOMC Press Conference") == "FOMC"

    base = datetime(2026, 12, 6, 0, 0, tzinfo=timezone.utc)
    hourly = [_c(base + timedelta(hours=i), 3750 + i * 0.4, 3754 + i * 0.4, 3748 + i * 0.4, 3752 + i * 0.4) for i in range(60)]
    daily = resample_daily_from_hourly(hourly)
    weekly = resample_weekly_from_hourly(hourly)
    now_utc = hourly[-1].time_utc + timedelta(minutes=20)

    # One past high-impact event inside candles, one upcoming within 3 hours (on future pad), one far ahead
    events = [
        EconomicEvent("Core CPI m/m", "USD", "High", hourly[30].time_utc + timedelta(minutes=30)),
        EconomicEvent("FOMC Statement", "USD", "High", now_utc + timedelta(hours=3)),
        EconomicEvent("Non-Farm Employment Change", "USD", "High", now_utc + timedelta(hours=30)),
    ]
    filter_res = evaluate_do_not_enter(
        epic="GOLD",
        now_utc=now_utc,
        calendar_events=events,
        calendar_currencies=("USD",),
        calendar_min_impact="High",
        m5_candles=[_c(now_utc - timedelta(minutes=5 * (14 - i)), 3770, 3772, 3769, 3771 if i % 2 == 0 else 3770) for i in range(14)],
        hourly_candles=hourly,
        daily_candles=daily,
        live_spread=0.5,
        normal_spread=0.4,
        cfg=DoNotEnterConfig(),
    )
    analysis = analyze_timeframe(
        timeframe="1H",
        full_candles=hourly,
        visible_count=60,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        live_bid=3775.0,
    )
    out_png = tmp_path / "GOLD_1h_annotated.png"
    render_timeframe_chart(
        asset=AssetConfig("gold", "الذهب", "🥇", "GOLD", 2, ("Gold",)),
        analysis=analysis,
        output_path=out_png,
        now_utc=now_utc,
        calendar_events=events,
        filter_result=filter_res,
    )
    assert out_png.exists() and out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
