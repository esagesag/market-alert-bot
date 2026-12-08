"""Tests for display_location (riyadh | cairo), Cairo DST, and US/Egypt DST mismatch weeks."""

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

from market_bot import stage1_connection_test, stage2_charts
from market_bot.candles import (
    Candle,
    resample_daily_from_hourly,
    resample_weekly_from_hourly,
    trading_date_for_timestamp,
)
from market_bot.capital_client import AssetQuote, CapitalDemoClient
from market_bot.charting import render_timeframe_chart
from market_bot.config import (
    DISPLAY_LOCATIONS,
    AssetConfig,
    CapitalConfig,
    Secrets,
    SessionsConfig,
    Stage2Config,
    load_app_config,
    with_display_location,
)
from market_bot.formatting import (
    format_display_time,
    format_stage1_message,
    format_stage2_caption,
)
from market_bot.levels import analyze_timeframe, compute_ny_midnight_open, compute_session_high_low
from market_bot.telegram_client import TelegramClient


def _sample_asset() -> AssetConfig:
    return AssetConfig("gold", "الذهب", "🥇", "GOLD", 2, ("Gold",))


def _make_candle(dt: datetime, o: float, h: float, l: float, c: float) -> Candle:
    return Candle(time_utc=dt, open=o, high=h, low=l, close=c, volume=100.0)


def test_config_display_location_and_override(tmp_path: Path) -> None:
    cfg_default = load_app_config(PROJECT_ROOT / "config.yaml")
    assert cfg_default.display_location == DISPLAY_LOCATIONS["riyadh"]
    assert cfg_default.timezone == "Asia/Riyadh"
    assert cfg_default.display_location.phrase_ar == "بتوقيت الرياض"

    cairo_yaml = tmp_path / "cairo.yaml"
    cairo_yaml.write_text(
        """
environment: "demo"
display_location: "cairo"
capital:
  rest_base_url: "https://demo-api-capital.backend-capital.com"
assets:
  - key: "gold"
    arabic_name: "الذهب"
    icon: "🥇"
    epic: "GOLD"
""",
        encoding="utf-8",
    )
    cfg_cairo = load_app_config(cairo_yaml)
    assert cfg_cairo.display_location == DISPLAY_LOCATIONS["cairo"]
    assert cfg_cairo.timezone == "Africa/Cairo"
    assert cfg_cairo.display_location.phrase_ar == "بتوقيت القاهرة"

    bad_yaml = tmp_path / "bad.yaml"
    bad_yaml.write_text(
        """
environment: "demo"
display_location: "london"
capital:
  rest_base_url: "https://demo-api-capital.backend-capital.com"
assets:
  - key: "gold"
    arabic_name: "الذهب"
    icon: "🥇"
    epic: "GOLD"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Invalid display_location"):
        load_app_config(bad_yaml)

    # Override changes ONLY display_location/timezone while leaving market timezones intact
    overridden = with_display_location(cfg_default, "cairo")
    assert overridden.display_location.timezone == "Africa/Cairo"
    assert overridden.timezone == "Africa/Cairo"
    assert overridden.trading_day.timezone == "America/New_York"
    assert overridden.sessions.asia.timezone == "Asia/Tokyo"
    assert overridden.sessions.london.timezone == "Europe/London"
    assert overridden.sessions.ny_midnight.timezone == "America/New_York"


def test_cairo_summer_and_winter_dst_display() -> None:
    asset = _sample_asset()
    winter_utc = datetime(2026, 1, 15, 12, 0, 0, tzinfo=timezone.utc)
    summer_utc = datetime(2026, 7, 15, 12, 0, 0, tzinfo=timezone.utc)

    # Winter: Cairo is EET (UTC+2 -> 14:00), Riyadh stays UTC+3 (15:00)
    assert format_display_time(winter_utc, "Africa/Cairo") == "2026-01-15 14:00:00"
    assert format_display_time(winter_utc, "Asia/Riyadh") == "2026-01-15 15:00:00"

    # Summer: Cairo is EEST (UTC+3 -> 15:00), Riyadh stays UTC+3 (15:00)
    assert format_display_time(summer_utc, "Africa/Cairo") == "2026-07-15 15:00:00"
    assert format_display_time(summer_utc, "Asia/Riyadh") == "2026-07-15 15:00:00"

    quote_winter = [AssetQuote(asset, "GOLD", "Gold", 2650.0, 2650.5, winter_utc, "WS", "TRADEABLE")]
    msg_cairo_w = format_stage1_message(
        quote_winter,
        tz_name="Africa/Cairo",
        now_utc=winter_utc,
        display_location=DISPLAY_LOCATIONS["cairo"],
    )
    assert "بتوقيت القاهرة" in msg_cairo_w
    assert "2026-01-15 14:00:00" in msg_cairo_w
    assert "بتوقيت الرياض" not in msg_cairo_w

    quote_summer = [AssetQuote(asset, "GOLD", "Gold", 2650.0, 2650.5, summer_utc, "WS", "TRADEABLE")]
    msg_cairo_s = format_stage1_message(
        quote_summer,
        tz_name="Africa/Cairo",
        now_utc=summer_utc,
        display_location=DISPLAY_LOCATIONS["cairo"],
    )
    assert "بتوقيت القاهرة" in msg_cairo_s
    assert "2026-07-15 15:00:00" in msg_cairo_s

    # Stage 2 caption also includes active location label
    base = datetime(2026, 7, 10, 0, 0, tzinfo=timezone.utc)
    hourly = [_make_candle(base + timedelta(hours=i), 2600 + i, 2605 + i, 2598 + i, 2602 + i) for i in range(140)]
    daily = resample_daily_from_hourly(hourly)
    weekly = resample_weekly_from_hourly(hourly)
    h1_analysis = analyze_timeframe(
        timeframe="1H",
        full_candles=hourly,
        visible_count=96,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
    )
    daily_analysis = analyze_timeframe(
        timeframe="Daily",
        full_candles=daily,
        visible_count=80,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
    )
    caption_cairo = format_stage2_caption(
        asset=asset,
        current_bid=2740.0,
        daily_analysis=daily_analysis,
        h1_analysis=h1_analysis,
        tz_name="Africa/Cairo",
        now_utc=winter_utc,
        display_location=DISPLAY_LOCATIONS["cairo"],
    )
    assert "بتوقيت القاهرة" in caption_cairo
    assert "2026-01-15 14:00:00" in caption_cairo


def test_us_and_egypt_dst_mismatch_week() -> None:
    """Verify week where US is in EDT (UTC-4) while Egypt is still in EET (UTC+2): March 16-20, 2026, plus Oct 30, 2026."""
    # In March 16-20, 2026:
    # - US sprang forward on Mar 8 -> EDT (UTC-4). NY midnight = 04:00 UTC; 17:00 NY rollover = 21:00 UTC.
    # - Egypt is still in EET (UTC+2) until late April (6h gap to NY, not 7h).
    #   So 21:00 UTC is 23:00 Cairo (same calendar date!) and 00:00 Riyadh (next calendar date!).
    t_mar_rollover = datetime(2026, 3, 18, 21, 0, tzinfo=timezone.utc)
    assert format_display_time(t_mar_rollover, "Africa/Cairo") == "2026-03-18 23:00:00"
    assert format_display_time(t_mar_rollover, "Asia/Riyadh") == "2026-03-19 00:00:00"
    assert trading_date_for_timestamp(t_mar_rollover, "America/New_York", "17:00").isoformat() == "2026-03-19"

    # NY midnight open on Mar 18 is 04:00 UTC -> 06:00 Cairo (EET), 07:00 Riyadh
    t_mar_ny_open = datetime(2026, 3, 18, 4, 0, tzinfo=timezone.utc)
    assert format_display_time(t_mar_ny_open, "Africa/Cairo") == "2026-03-18 06:00:00"
    assert format_display_time(t_mar_ny_open, "Asia/Riyadh") == "2026-03-18 07:00:00"

    # Also check autumn mismatch week (Oct 30, 2026: Egypt already EET UTC+2, US still EDT UTC-4 until Nov 1)
    t_oct_rollover = datetime(2026, 10, 30, 21, 0, tzinfo=timezone.utc)
    assert format_display_time(t_oct_rollover, "Africa/Cairo") == "2026-10-30 23:00:00"
    assert format_display_time(t_oct_rollover, "Asia/Riyadh") == "2026-10-31 00:00:00"
    assert trading_date_for_timestamp(t_oct_rollover, "America/New_York", "17:00").isoformat() == "2026-10-31"

    # Market calculations across March 15-20 mismatch week must remain IDENTICAL under both display locations
    start = datetime(2026, 3, 15, 21, 0, tzinfo=timezone.utc)  # Sun 17:00 EDT (Week open)
    hourly = [
        _make_candle(
            start + timedelta(hours=i),
            2900.0 + i * 0.5,
            2904.0 + i * 0.5,
            2898.0 + i * 0.5,
            2901.0 + i * 0.5,
        )
        for i in range(96)
    ]
    daily = resample_daily_from_hourly(hourly, "America/New_York", "17:00")
    weekly = resample_weekly_from_hourly(hourly, "America/New_York", "17:00")

    # NY midnight open on 2026-03-19 (04:00 UTC) is untouched by display_location
    ny_open = compute_ny_midnight_open(hourly, "America/New_York", "00:00")
    london_hl = compute_session_high_low(hourly, "Europe/London", "08:00", "16:30")
    assert ny_open is not None and london_hl is not None

    cfg_riyadh = with_display_location(load_app_config(PROJECT_ROOT / "config.yaml"), "riyadh")
    cfg_cairo = with_display_location(load_app_config(PROJECT_ROOT / "config.yaml"), "cairo")

    analysis_r = analyze_timeframe(
        timeframe="1H",
        full_candles=hourly,
        visible_count=96,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=cfg_riyadh.sessions,
        stage2_cfg=cfg_riyadh.stage2,
        live_bid=2948.5,
    )
    analysis_c = analyze_timeframe(
        timeframe="1H",
        full_candles=hourly,
        visible_count=96,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=cfg_cairo.sessions,
        stage2_cfg=cfg_cairo.stage2,
        live_bid=2948.5,
    )
    assert analysis_r.all_levels == analysis_c.all_levels
    assert analysis_r.visible_levels == analysis_c.visible_levels
    assert analysis_r.all_unfilled_fvgs == analysis_c.all_unfilled_fvgs


def test_cli_location_override_stage1_and_stage2(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    s1_args = stage1_connection_test.build_parser().parse_args(["--location", "CAIRO"])
    assert s1_args.location == "cairo"

    s2_args = stage2_charts.build_parser().parse_args(["--location", "Cairo"])
    assert s2_args.location == "cairo"

    # End-to-end Stage 1 run with location_override="cairo" on config.yaml (default riyadh)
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

    tg_sent: list[dict[str, Any]] = []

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
                            "instrument": {"epic": ep, "name": ep, "symbol": ep},
                            "snapshot": {
                                "marketStatus": "TRADEABLE",
                                "bid": 100.0,
                                "offer": 101.0,
                                "updateTime": "2026-12-08T10:45:00.000",
                            },
                        }
                        for ep in ("GOLD", "OIL_CRUDE", "US100", "BTCUSD")
                    ]
                },
            )
        if request.method == "DELETE" and request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"status": "OK"})
        return httpx.Response(404)

    class _EmptyWS:
        async def __aenter__(self) -> "_EmptyWS":
            return self

        async def __aexit__(self, *args: Any) -> None:
            return None

        async def send(self, msg: str) -> None:
            return None

        async def recv(self) -> str:
            raise TimeoutError()

    def tg_handler(request: httpx.Request) -> httpx.Response:
        tg_sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 1}})

    orig_cap_init = CapitalDemoClient.__init__
    orig_tg_init = TelegramClient.__init__

    def patched_cap_init(self: CapitalDemoClient, capital_cfg: CapitalConfig, secrets: Secrets, **kwargs: Any) -> None:
        mock_http = httpx.Client(
            base_url=capital_cfg.rest_base_url,
            transport=httpx.MockTransport(cap_handler),
        )
        orig_cap_init(self, capital_cfg, secrets, http_client=mock_http, ws_connect=lambda *a, **kw: _EmptyWS())

    def patched_tg_init(self: TelegramClient, bot_token: str, chat_id: str, **kwargs: Any) -> None:
        mock_http = httpx.Client(transport=httpx.MockTransport(tg_handler))
        orig_tg_init(self, bot_token, chat_id, http_client=mock_http)

    monkeypatch.setattr(CapitalDemoClient, "__init__", patched_cap_init)
    monkeypatch.setattr(TelegramClient, "__init__", patched_tg_init)

    code = stage1_connection_test.run_stage1(tmp_path, location_override="cairo")
    assert code == 0
    assert len(tg_sent) == 1
    body = tg_sent[0]["text"]
    assert "بتوقيت القاهرة" in body
    assert "2026-12-08 12:45:00" in body  # 10:45 UTC -> 12:45 EET (Cairo winter), NOT 13:45 Riyadh

    # Verify chart renders cleanly with Cairo display_location
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    hourly = [_make_candle(base + timedelta(hours=i), 2600 + i, 2605 + i, 2598 + i, 2602 + i) for i in range(60)]
    daily = resample_daily_from_hourly(hourly)
    weekly = resample_weekly_from_hourly(hourly)
    h1_analysis = analyze_timeframe(
        timeframe="1H",
        full_candles=hourly,
        visible_count=48,
        daily_candles=daily,
        h1_candles=hourly,
        weekly_candles=weekly,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
    )
    out_png = tmp_path / "GOLD_1h_cairo.png"
    render_timeframe_chart(
        asset=_sample_asset(),
        analysis=h1_analysis,
        output_path=out_png,
        tz_name="Africa/Cairo",
        display_location=DISPLAY_LOCATIONS["cairo"],
        now_utc=datetime(2026, 12, 8, 10, 45, tzinfo=timezone.utc),
    )
    assert out_png.exists() and out_png.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
