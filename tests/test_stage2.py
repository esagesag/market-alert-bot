"""Offline unit tests for Stage 2 (BID candles, DST levels, unfilled FVGs, PNG charts, albums)."""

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

from market_bot.candles import (
    Candle,
    parse_capital_prices,
    resample_daily_from_hourly,
    resample_weekly_from_hourly,
    trading_date_for_timestamp,
)
from market_bot.capital_client import CapitalDemoClient, SessionTokens
from market_bot.charting import render_timeframe_chart
from market_bot.config import AssetConfig, CapitalConfig, Secrets, SessionsConfig, Stage2Config
from market_bot.history_cache import fetch_hourly_history_cached, load_cached_candles
from market_bot.levels import (
    FVGZone,
    PriceLevel,
    analyze_timeframe,
    compute_market_levels,
    compute_ny_midnight_open,
    compute_session_high_low,
    detect_equal_levels,
    detect_unfilled_fvgs,
    select_nearest_fvgs,
    select_nearest_levels,
)
from market_bot.stage2_charts import run_stage2
from market_bot.telegram_client import TelegramClient, TelegramClientError


def _dummy_asset() -> AssetConfig:
    return AssetConfig("gold", "الذهب", "🥇", "GOLD", 2, ("Gold",))


def _make_candle(
    dt: datetime,
    o: float,
    h: float,
    l: float,
    c: float,
    vol: float = 100.0,
) -> Candle:
    return Candle(time_utc=dt, open=o, high=h, low=l, close=c, volume=vol)


def test_parse_capital_prices_uses_strictly_bid() -> None:
    rows = [
        {
            "snapshotTime": "2026-12-08T15:00:00",
            "snapshotTimeUTC": "2026-12-08T12:00:00",
            "openPrice": {"bid": 100.0, "ask": 102.0},
            "highPrice": {"bid": 105.0, "ask": 107.0},
            "lowPrice": {"bid": 99.0, "ask": 101.0},
            "closePrice": {"bid": 104.0, "ask": 106.0},
            "lastTradedVolume": 250,
        },
        {
            "snapshotTime": "2026-12-08T14:00:00",
            "snapshotTimeUTC": "2026-12-08T11:00:00",
            "openPrice": {"bid": 98.0, "ask": 100.0},
            "highPrice": {"bid": 101.0, "ask": 103.0},
            "lowPrice": {"bid": 97.5, "ask": 99.5},
            "closePrice": {"bid": 100.0, "ask": 102.0},
            "lastTradedVolume": 180,
        },
    ]

    candles = parse_capital_prices(rows, price_source="bid")
    assert len(candles) == 2
    # Sorted chronologically ascending
    assert candles[0].time_utc == datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)
    assert candles[0].open == 98.0
    assert candles[0].high == 101.0
    assert candles[0].low == 97.5
    assert candles[0].close == 100.0
    assert candles[1].open == 100.0
    assert candles[1].close == 104.0


def test_unfilled_fvg_detection_and_nearest_three_filter() -> None:
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    # Construct candles with:
    # - 1 filled bullish FVG (candles 1..3, filled later at idx 5)
    # - 4 unfilled bullish FVGs below price (to verify nearest 3 filter)
    # - 4 unfilled bearish FVGs above price (to verify nearest 3 filter)
    candles: list[Candle] = [
        _make_candle(base + timedelta(hours=0), 100, 102, 99, 101),
        _make_candle(base + timedelta(hours=1), 101, 103, 100, 102),
        _make_candle(base + timedelta(hours=2), 102, 110, 102, 109),  # big bull
        _make_candle(base + timedelta(hours=3), 109, 111, 107, 110),  # bull FVG [103..107]
        _make_candle(base + timedelta(hours=4), 110, 112, 108, 111),
        _make_candle(base + timedelta(hours=5), 111, 111, 102, 109),  # wick down to 102 -> FILLS [103..107]!
    ]

    fvgs = detect_unfilled_fvgs(candles, "1H", atr=1.0, min_size_atr=0.1, fill_mode="full")
    # The filled FVG [103..107] must be excluded
    assert not any(abs(z.low - 103.0) < 1e-6 and abs(z.high - 107.0) < 1e-6 for z in fvgs)

    # Now verify nearest 3 above and 3 below selection
    from market_bot.levels import FVGZone

    synthetic_fvgs = [
        FVGZone("bullish", 90, 92, base, 1, "1H"),
        FVGZone("bullish", 94, 96, base, 2, "1H"),
        FVGZone("bullish", 98, 100, base, 3, "1H"),
        FVGZone("bullish", 102, 104, base, 4, "1H"),
        FVGZone("bearish", 108, 110, base, 5, "1H"),
        FVGZone("bearish", 112, 114, base, 6, "1H"),
        FVGZone("bearish", 116, 118, base, 7, "1H"),
        FVGZone("bearish", 120, 122, base, 8, "1H"),
    ]
    nearest = select_nearest_fvgs(synthetic_fvgs, current_bid=106.0, n_each_side=3)
    below_highs = sorted(z.high for z in nearest if z.high < 106.0)
    above_lows = sorted(z.low for z in nearest if z.low > 106.0)
    assert below_highs == [96, 100, 104]
    assert above_lows == [108, 112, 116]


def test_levels_dst_sessions_equal_levels_and_ath_guard() -> None:
    # Summer DST date (2026-07-15):
    # - London BST = UTC+1, so 08:00-16:30 London == 07:00-15:30 UTC
    # - New York EDT = UTC-4, so 00:00 NY == 04:00 UTC
    # - Asia/Tokyo JST = UTC+9, so 09:00-18:00 Tokyo == 00:00-09:00 UTC
    day = datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc)
    h1_candles = [
        _make_candle(day + timedelta(hours=h), 2000 + h, 2005 + h, 1995 + h, 2001 + h)
        for h in range(20)
    ]
    # Boost candle at 04:00 UTC (00:00 NY EDT) open to a distinct sentinel 2111.50
    h1_candles[4] = _make_candle(day + timedelta(hours=4), 2111.50, 2115.0, 2000.0, 2010.0)
    # Boost London-only candle (10:00 UTC = 11:00 BST, after Tokyo 18:00 JST close) high to 2222.0
    h1_candles[10] = _make_candle(day + timedelta(hours=10), 2010.0, 2222.0, 2008.0, 2012.0)

    ny_open = compute_ny_midnight_open(h1_candles, "America/New_York", "00:00")
    assert ny_open == 2111.50

    london_hl = compute_session_high_low(h1_candles, "Europe/London", "08:00", "16:30")
    assert london_hl is not None
    assert london_hl[0] == 2222.0

    asia_hl = compute_session_high_low(h1_candles, "Asia/Tokyo", "09:00", "18:00")
    assert asia_hl is not None
    assert asia_hl[0] == 2115.0

    # Equal highs around 2050.0 (strictly above current_bid=2041.0 and unswept)
    eq_candles = [
        _make_candle(day + timedelta(hours=i), 2040, 2042, 2038, 2041) for i in range(15)
    ]
    eq_candles[3] = _make_candle(day + timedelta(hours=3), 2045, 2050.0, 2044, 2046)
    eq_candles[9] = _make_candle(day + timedelta(hours=9), 2045, 2050.2, 2044, 2046)
    eq_levels = detect_equal_levels(
        eq_candles,
        atr=5.0,
        current_bid=2041.0,
        lookback=15,
        swing_window=2,
        tolerance_atr=0.15,
    )
    assert any(lv.code == "EQH" and abs(lv.price - 2050.2) < 0.01 for lv in eq_levels)

    # ATH guard: short history (< 3 years) -> ATH omitted
    daily_candles = [
        _make_candle(datetime(2026, 7, 14, tzinfo=timezone.utc), 2000, 2020, 1990, 2010),
        _make_candle(datetime(2026, 7, 15, tzinfo=timezone.utc), 2010, 2030, 2005, 2025),
    ]
    short_weekly = [
        _make_candle(datetime(2025, 1, 5, tzinfo=timezone.utc), 1900, 2100, 1880, 2050),
        _make_candle(datetime(2026, 7, 12, tzinfo=timezone.utc), 2000, 2030, 1990, 2025),
    ]
    levels_short, ath_ok_short, _ = compute_market_levels(
        daily_candles=daily_candles,
        h1_candles=h1_candles,
        weekly_candles=short_weekly,
        timeframe_candles=h1_candles,
        timeframe_atr=15.0,
        current_bid=2025.0,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        timeframe="1H",
    )
    assert ath_ok_short is False
    assert not any(lv.code == "ATH" for lv in levels_short)

    # ATH guard: 5 years of uncapped history -> ATH included on 1H & Weekly
    long_weekly = [
        _make_candle(datetime(2021, 1, 3, tzinfo=timezone.utc), 1700, 2499.0, 1690, 1800),
        _make_candle(datetime(2026, 7, 12, tzinfo=timezone.utc), 2000, 2030, 1990, 2025),
    ]
    levels_long, ath_ok_long, _ = compute_market_levels(
        daily_candles=daily_candles,
        h1_candles=h1_candles,
        weekly_candles=long_weekly,
        timeframe_candles=h1_candles,
        timeframe_atr=15.0,
        current_bid=2025.0,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        timeframe="1H",
    )
    assert ath_ok_long is True
    assert any(lv.code == "ATH" and lv.price == 2499.0 for lv in levels_long)


def test_chart_renderer_generates_valid_png(tmp_path: Path) -> None:
    asset = _dummy_asset()
    start = datetime(2026, 10, 1, 0, 0, tzinfo=timezone.utc)
    daily_candles = [
        _make_candle(
            start + timedelta(days=i),
            2600 + i * 2.0,
            2615 + i * 2.0,
            2595 + i * 2.0,
            2610 + i * 2.0,
        )
        for i in range(40)
    ]
    h1_candles = [
        _make_candle(
            start + timedelta(days=35, hours=i),
            2660 + (i % 6),
            2668 + (i % 6),
            2657 + (i % 6),
            2664 + (i % 6),
        )
        for i in range(48)
    ]
    weekly_candles = [
        _make_candle(start - timedelta(weeks=250 - i), 1800 + i * 3, 1820 + i * 3, 1790 + i * 3, 1810 + i * 3)
        for i in range(250)
    ]
    analysis = analyze_timeframe(
        timeframe="Daily",
        full_candles=daily_candles,
        visible_count=40,
        daily_candles=daily_candles,
        h1_candles=h1_candles,
        weekly_candles=weekly_candles,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
    )
    out_file = tmp_path / "GOLD_daily.png"
    result = render_timeframe_chart(
        asset=asset,
        analysis=analysis,
        output_path=out_file,
        tz_name="Asia/Riyadh",
    )
    assert result.exists()
    data = result.read_bytes()
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    assert len(data) > 10_000


def test_telegram_send_media_group_and_token_masking(tmp_path: Path) -> None:
    img1 = tmp_path / "c1.png"
    img2 = tmp_path / "c2.png"
    img1.write_bytes(b"\x89PNG\r\n\x1a\nfake1")
    img2.write_bytes(b"\x89PNG\r\n\x1a\nfake2")

    captured: list[httpx.Request] = []

    def ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append(request)
        return httpx.Response(200, json={"ok": True, "result": [{"message_id": 1}, {"message_id": 2}]})

    tg = TelegramClient(
        "9999:SECRET_MEDIA_TOKEN",
        "12345",
        http_client=httpx.Client(transport=httpx.MockTransport(ok_handler)),
    )
    res = tg.send_media_group([img1, img2], caption="<b>اختبار</b>", parse_mode="HTML")
    assert res["ok"] is True
    assert len(captured) == 1
    assert captured[0].url.path == "/bot9999:SECRET_MEDIA_TOKEN/sendMediaGroup"

    def err_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "Error posting to https://api.telegram.org/bot9999:SECRET_MEDIA_TOKEN/sendMediaGroup",
            request=request,
        )

    tg_fail = TelegramClient(
        "9999:SECRET_MEDIA_TOKEN",
        "12345",
        http_client=httpx.Client(transport=httpx.MockTransport(err_handler)),
    )
    with pytest.raises(TelegramClientError) as exc_info:
        tg_fail.send_media_group([img1, img2], caption="test")
    assert "SECRET_MEDIA_TOKEN" not in str(exc_info.value)


def test_stage2_end_to_end_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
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

    def _build_price_rows(count: int, step_hours: int, base_price: float) -> list[dict[str, Any]]:
        start = datetime(2026, 11, 1, 0, 0, tzinfo=timezone.utc)
        rows = []
        for i in range(count):
            dt = start + timedelta(hours=i * step_hours)
            bid_o = base_price + i * 0.5
            bid_c = bid_o + (1.2 if i % 3 != 0 else -0.4)
            bid_h = max(bid_o, bid_c) + 0.8
            bid_l = min(bid_o, bid_c) - 0.6
            rows.append(
                {
                    "snapshotTimeUTC": dt.strftime("%Y-%m-%dT%H:%M:%S"),
                    "openPrice": {"bid": bid_o, "ask": bid_o + 0.5},
                    "highPrice": {"bid": bid_h, "ask": bid_h + 0.5},
                    "lowPrice": {"bid": bid_l, "ask": bid_l + 0.5},
                    "closePrice": {"bid": bid_c, "ask": bid_c + 0.5},
                    "lastTradedVolume": 120 + i,
                }
            )
        return rows

    price_calls: list[tuple[str, str]] = []
    tg_album_payloads: list[dict[str, Any]] = []

    def cap_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/session":
            return httpx.Response(
                200,
                headers={"CST": "MOCK_CST", "X-SECURITY-TOKEN": "MOCK_SEC"},
                json={"streamingHost": "wss://api-streaming-capital.backend-capital.com/"},
            )
        if request.method == "GET" and request.url.path == "/api/v1/markets":
            assert request.url.params.get("epics") == "GOLD"
            return httpx.Response(
                200,
                json={
                    "marketDetails": [
                        {
                            "instrument": {"epic": "GOLD", "name": "Gold", "symbol": "Gold"},
                            "snapshot": {
                                "marketStatus": "TRADEABLE",
                                "bid": 2652.5,
                                "offer": 2653.0,
                                "high": 2665.0,
                                "low": 2610.0,
                            },
                        }
                    ]
                },
            )
        if request.method == "GET" and request.url.path.startswith("/api/v1/prices/"):
            epic = request.url.path.rsplit("/", 1)[-1]
            res = request.url.params.get("resolution", "")
            to_param = request.url.params.get("to")
            price_calls.append((epic, res))
            if res == "HOUR":
                if to_param:
                    return httpx.Response(200, json={"prices": []})
                return httpx.Response(200, json={"prices": _build_price_rows(240, 1, 2600.0)})
            if res == "WEEK":
                return httpx.Response(200, json={"prices": _build_price_rows(30, 168, 2500.0)})
        if request.method == "DELETE" and request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"status": "OK"})
        return httpx.Response(404)

    def tg_handler(request: httpx.Request) -> httpx.Response:
        tg_album_payloads.append({"path": request.url.path, "body_len": len(request.content)})
        return httpx.Response(
            200,
            json={"ok": True, "result": [{"message_id": 10}, {"message_id": 11}, {"message_id": 12}]},
        )

    orig_cap_init = CapitalDemoClient.__init__
    orig_tg_init = TelegramClient.__init__

    def patched_cap_init(self: CapitalDemoClient, capital_cfg: CapitalConfig, secrets: Secrets, **kwargs: Any) -> None:
        mock_http = httpx.Client(
            base_url=capital_cfg.rest_base_url,
            transport=httpx.MockTransport(cap_handler),
        )
        orig_cap_init(self, capital_cfg, secrets, http_client=mock_http)

    def patched_tg_init(self: TelegramClient, bot_token: str, chat_id: str, **kwargs: Any) -> None:
        mock_http = httpx.Client(transport=httpx.MockTransport(tg_handler))
        orig_tg_init(self, bot_token, chat_id, http_client=mock_http)

    monkeypatch.setattr(CapitalDemoClient, "__init__", patched_cap_init)
    monkeypatch.setattr(TelegramClient, "__init__", patched_tg_init)

    exit_code = run_stage2(tmp_path, asset_selector="GOLD", dry_run=False)
    assert exit_code == 0
    assert ("GOLD", "HOUR") in price_calls
    assert ("GOLD", "DAY") not in price_calls  # Daily is resampled from HOUR, not 00:00 UTC DAY API
    assert ("GOLD", "WEEK") in price_calls     # Used only for multi-year ATH eligibility
    assert len(tg_album_payloads) == 1
    assert tg_album_payloads[0]["path"] == "/bot111:TEST_TG_TOKEN/sendMediaGroup"
    assert (tmp_path / "data" / "cache" / "GOLD_HOUR_bid.json.gz").exists()
    assert (tmp_path / "output" / "stage2" / "GOLD_weekly.png").exists()
    assert (tmp_path / "output" / "stage2" / "GOLD_daily.png").exists()
    assert (tmp_path / "output" / "stage2" / "GOLD_1h.png").exists()


def test_swept_equal_highs_and_lows_are_removed() -> None:
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    # Build 26 hourly candles around 100.0
    candles = [_make_candle(base + timedelta(hours=i), 100.0, 101.0, 99.0, 100.0) for i in range(26)]

    # 1. Swept EQH at 110.0 (formed at idx 3 & 7, swept at idx 11 with high=111.5)
    candles[3] = _make_candle(base + timedelta(hours=3), 105.0, 110.0, 104.0, 106.0)
    candles[7] = _make_candle(base + timedelta(hours=7), 105.0, 110.1, 104.0, 106.0)
    candles[11] = _make_candle(base + timedelta(hours=11), 106.0, 111.5, 105.0, 107.0)

    # 2. Unswept EQH at 115.0 (formed at idx 14 & 19, nothing >= 115.1 after)
    candles[14] = _make_candle(base + timedelta(hours=14), 108.0, 115.0, 107.0, 109.0)
    candles[19] = _make_candle(base + timedelta(hours=19), 108.0, 115.1, 107.0, 109.0)

    # 3. Swept EQL at 92.0 (formed at idx 4 & 8, swept at idx 12 with low=90.5)
    candles[4] = _make_candle(base + timedelta(hours=4), 95.0, 96.0, 92.0, 94.0)
    candles[8] = _make_candle(base + timedelta(hours=8), 95.0, 96.0, 91.9, 94.0)
    candles[12] = _make_candle(base + timedelta(hours=12), 94.0, 95.0, 90.5, 93.0)

    # 4. Unswept EQL at 88.0 (formed at idx 16 & 21, nothing <= 87.9 after)
    candles[16] = _make_candle(base + timedelta(hours=16), 92.0, 93.0, 88.0, 91.0)
    candles[21] = _make_candle(base + timedelta(hours=21), 92.0, 93.0, 87.9, 91.0)

    # With current_bid = 100.0: only unswept EQH (~115.1) above and unswept EQL (~87.9) below remain
    levels_mid = detect_equal_levels(candles, atr=2.0, current_bid=100.0, lookback=30, swing_window=2, tolerance_atr=0.2)
    eqh_prices = [lv.price for lv in levels_mid if lv.code == "EQH"]
    eql_prices = [lv.price for lv in levels_mid if lv.code == "EQL"]
    assert len(eqh_prices) == 1 and abs(eqh_prices[0] - 115.1) < 1e-6
    assert len(eql_prices) == 1 and abs(eql_prices[0] - 87.9) < 1e-6

    # If current_bid moves above 115.1 (e.g. 116.0), EQH at 115.1 is below price -> excluded!
    levels_high_bid = detect_equal_levels(candles, atr=2.0, current_bid=116.0, lookback=30, swing_window=2, tolerance_atr=0.2)
    assert not any(lv.code == "EQH" for lv in levels_high_bid)

    # If current_bid drops below 87.9 (e.g. 86.0), EQL at 87.9 is above price -> excluded!
    levels_low_bid = detect_equal_levels(candles, atr=2.0, current_bid=86.0, lookback=30, swing_window=2, tolerance_atr=0.2)
    assert not any(lv.code == "EQL" for lv in levels_low_bid)


def test_mandatory_levels_pdh_pdl_wh_wl_never_dropped_and_merged() -> None:
    # 5 closer levels above & below price (n_each_side=3) would drop distant PDH/PDL/WH/WL without mandatory rule
    levels = [
        PriceLevel("PDH", "Previous Day High", 150.0, "day"),
        PriceLevel("WH", "Week High", 150.0, "week"),  # coincides with PDH -> PDH/WH
        PriceLevel("PDL", "Previous Day Low", 50.0, "day"),
        PriceLevel("WL", "Week Low", 50.0, "week"),    # coincides with PDL -> PDL/WL
        PriceLevel("Asia H", "Asia High", 105.0, "session"),
        PriceLevel("London H", "London High", 108.0, "session"),
        PriceLevel("CDH", "Current Day High", 112.0, "day"),
        PriceLevel("EQH", "EQH", 120.0, "equal"),
        PriceLevel("Asia L", "Asia Low", 95.0, "session"),
        PriceLevel("London L", "London Low", 92.0, "session"),
        PriceLevel("CDL", "Current Day Low", 88.0, "day"),
        PriceLevel("EQL", "EQL", 80.0, "equal"),
    ]

    selected = select_nearest_levels(levels, current_bid=100.0, n_each_side=3, merge_tol=0.05)
    codes = {lv.code for lv in selected}
    assert "PDH/WH" in codes
    assert "PDL/WL" in codes
    # Nearest 3 above (105, 108, 112) and nearest 3 below (95, 92, 88) are kept; distant EQH(120)/EQL(80) dropped
    assert "Asia H" in codes and "CDH" in codes and "EQH" not in codes
    assert "Asia L" in codes and "CDL" in codes and "EQL" not in codes

    # Daily timeframe must ONLY contain PDH, PDL, WH, WL, W.Open (no session levels, CDH/CDL, EQH/EQL)
    base = datetime(2026, 7, 15, 0, 0, tzinfo=timezone.utc)
    daily_candles = [
        _make_candle(datetime(2026, 7, 14, tzinfo=timezone.utc), 2000, 2020, 1990, 2010),
        _make_candle(datetime(2026, 7, 15, tzinfo=timezone.utc), 2010, 2030, 2005, 2025),
    ]
    h1_candles = [
        _make_candle(base + timedelta(hours=h), 2010 + h, 2015 + h, 2005 + h, 2012 + h)
        for h in range(20)
    ]
    weekly_candles = [
        _make_candle(datetime(2026, 7, 13, tzinfo=timezone.utc), 1995, 2050, 1980, 2025),
    ]
    daily_levels, _, _ = compute_market_levels(
        daily_candles=daily_candles,
        h1_candles=h1_candles,
        weekly_candles=weekly_candles,
        timeframe_candles=daily_candles,
        timeframe_atr=15.0,
        current_bid=2025.0,
        sessions_cfg=SessionsConfig(),
        stage2_cfg=Stage2Config(),
        timeframe="Daily",
    )
    daily_codes = {lv.code for lv in daily_levels}
    assert daily_codes == {"PDH", "PDL", "WH", "WL", "W.Open"}


def test_partially_filled_fvg_highlights_only_remaining_part() -> None:
    base = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)

    # Bullish FVG [100, 110] formed by candles 0..2, partially filled down to 104 by candle 3 -> remaining [100, 104]
    bull_candles = [
        _make_candle(base + timedelta(hours=0), 96, 100, 95, 99),
        _make_candle(base + timedelta(hours=1), 99, 112, 99, 111),
        _make_candle(base + timedelta(hours=2), 111, 114, 110, 113),
        _make_candle(base + timedelta(hours=3), 113, 113, 104, 108),  # dips into [100, 110] to 104
        _make_candle(base + timedelta(hours=4), 108, 110, 106, 109),  # latest candle
    ]
    bull_fvgs = detect_unfilled_fvgs(
        bull_candles, "1H", atr=1.0, min_size_atr=0.1, fill_mode="full", current_bid=109.0
    )
    assert len(bull_fvgs) == 1
    z_bull = bull_fvgs[0]
    assert z_bull.direction == "bullish"
    assert z_bull.partially_filled is True
    assert z_bull.original_low == 100.0
    assert z_bull.original_high == 110.0
    assert z_bull.low == 100.0
    assert z_bull.high == 104.0

    # If live BID drops all the way to 100.0 (or below), bullish FVG is completely filled & removed
    assert (
        detect_unfilled_fvgs(
            bull_candles, "1H", atr=1.0, min_size_atr=0.1, fill_mode="full", current_bid=100.0
        )
        == []
    )

    # Bearish FVG [100, 110] formed by candles 0..2, partially wicked up to 106 -> remaining [106, 110]
    bear_candles = [
        _make_candle(base + timedelta(hours=0), 114, 115, 110, 111),
        _make_candle(base + timedelta(hours=1), 111, 111, 98, 99),
        _make_candle(base + timedelta(hours=2), 99, 100, 96, 97),
        _make_candle(base + timedelta(hours=3), 97, 106, 97, 102),  # wicks up into [100, 110] to 106
        _make_candle(base + timedelta(hours=4), 102, 103, 99, 100),  # latest candle
    ]
    bear_fvgs = detect_unfilled_fvgs(
        bear_candles, "1H", atr=1.0, min_size_atr=0.1, fill_mode="full", current_bid=100.0
    )
    assert len(bear_fvgs) == 1
    z_bear = bear_fvgs[0]
    assert z_bear.direction == "bearish"
    assert z_bear.partially_filled is True
    assert z_bear.original_low == 100.0
    assert z_bear.original_high == 110.0
    assert z_bear.low == 106.0
    assert z_bear.high == 110.0

    # If price fills to 110.0, bearish FVG disappears
    assert (
        detect_unfilled_fvgs(
            bear_candles, "1H", atr=1.0, min_size_atr=0.1, fill_mode="full", current_bid=110.0
        )
        == []
    )


def test_resample_ny_rollover_boundary_winter_and_gold_case() -> None:
    # Winter (EST = UTC-5): 17:00 NY == 22:00 UTC.
    # 21:00 UTC (16:00 NY) belongs to 2026-12-07; 22:00 UTC (17:00 NY) & 23:00 UTC (18:00 NY) belong to 2026-12-08!
    c_21 = _make_candle(datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc), 3770.0, 3780.0, 3768.0, 3778.0)
    c_23 = _make_candle(datetime(2026, 12, 7, 23, 0, tzinfo=timezone.utc), 3778.81, 3795.14, 3777.0, 3777.60)
    c_02 = _make_candle(datetime(2026, 12, 8, 2, 0, tzinfo=timezone.utc), 3784.65, 3792.96, 3761.21, 3780.04)

    assert trading_date_for_timestamp(c_21.time_utc).isoformat() == "2026-12-07"
    assert trading_date_for_timestamp(c_23.time_utc).isoformat() == "2026-12-08"
    assert trading_date_for_timestamp(c_02.time_utc).isoformat() == "2026-12-08"

    daily = resample_daily_from_hourly([c_21, c_23, c_02])
    assert len(daily) == 2
    assert daily[0].high == 3780.0  # 2026-12-07 did NOT absorb the 23:00 UTC 3795.14 spike
    assert daily[1].open == 3778.81
    assert daily[1].high == 3795.14  # 2026-12-08 trading day captures 3795.14
    assert daily[1].low == 3761.21
    assert daily[1].close == 3780.04


def test_resample_weekend_traditional_and_btcusd() -> None:
    # Traditional (GOLD/OIL/US100): Fri 16:00 NY (21:00 UTC) ends Week 1; Sun 18:00 NY (23:00 UTC) opens Week 2
    trad_hourly = [
        _make_candle(datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc), 2600, 2610, 2595, 2605),  # Fri 16:00 NY -> Fri
        _make_candle(datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc), 2606, 2620, 2604, 2615),  # Sun 18:00 NY -> Mon
    ]
    trad_daily = resample_daily_from_hourly(trad_hourly)
    trad_weekly = resample_weekly_from_hourly(trad_hourly)
    assert len(trad_daily) == 2
    assert len(trad_weekly) == 2
    assert trad_weekly[0].high == 2610
    assert trad_weekly[1].open == 2606
    assert trad_weekly[1].high == 2620

    # BTCUSD continuous 7-day trading (winter EST = UTC-5, rollover at 22:00 UTC = 17:00 NY):
    # - Fri 16:00 NY (Dec 4 21:00 UTC) -> trading date Fri Dec 4 (Week 1)
    # - Fri 18:00 NY (Dec 4 23:00 UTC) -> trading date Sat Dec 5 (Week 1)
    # - Sat 18:00 NY (Dec 5 23:00 UTC) -> trading date Sun Dec 6 (Week 1, PDH=47245 if Sun!)
    # - Sun 17:00 NY (Dec 6 22:00 UTC) -> trading date Mon Dec 7 (OPENS Week 2!)
    btc_hourly = [
        _make_candle(datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc), 45000, 45200, 44900, 45100),
        _make_candle(datetime(2026, 12, 4, 23, 0, tzinfo=timezone.utc), 45100, 45600, 45000, 45500),
        _make_candle(datetime(2026, 12, 5, 23, 0, tzinfo=timezone.utc), 45500, 47245, 42864, 46363),
        _make_candle(datetime(2026, 12, 6, 22, 0, tzinfo=timezone.utc), 46363, 48000, 46200, 47500),
    ]
    btc_daily = resample_daily_from_hourly(btc_hourly)
    btc_weekly = resample_weekly_from_hourly(btc_hourly)
    assert len(btc_daily) == 4  # Fri, Sat, Sun, Mon
    assert btc_daily[1].high == 45600  # Saturday
    assert btc_daily[2].high == 47245  # Sunday (Week 1)
    assert btc_daily[3].open == 46363  # Monday (Week 2)

    assert len(btc_weekly) == 2
    assert btc_weekly[0].high == 47245  # Week 1 includes Saturday & Sunday
    assert btc_weekly[0].low == 42864
    assert btc_weekly[1].open == 46363  # Week 2 opens Sun 17:00 NY
    assert btc_weekly[1].high == 48000


def test_resample_dst_spring_forward_and_fall_back() -> None:
    # 1. US Spring Forward: Sunday 2026-03-08 (EST UTC-5 -> EDT UTC-4 at 02:00 local)
    # By 17:00 NY on 2026-03-08, NY is EDT (UTC-4), so rollover is 21:00 UTC (NOT 22:00 UTC)!
    spring_20_utc = _make_candle(datetime(2026, 3, 8, 20, 0, tzinfo=timezone.utc), 100, 105, 99, 102)  # 16:00 EDT -> Sun (Week 1)
    spring_21_utc = _make_candle(datetime(2026, 3, 8, 21, 0, tzinfo=timezone.utc), 102, 110, 101, 108)  # 17:00 EDT -> Mon (Week 2)
    assert trading_date_for_timestamp(spring_20_utc.time_utc).isoformat() == "2026-03-08"
    assert trading_date_for_timestamp(spring_21_utc.time_utc).isoformat() == "2026-03-09"
    spring_weekly = resample_weekly_from_hourly([spring_20_utc, spring_21_utc])
    assert len(spring_weekly) == 2

    # 2. US Fall Back: Sunday 2026-11-01 (EDT UTC-4 -> EST UTC-5 at 02:00 local)
    # By 17:00 NY on 2026-11-01, NY is EST (UTC-5), so rollover moves back to 22:00 UTC!
    fall_21_utc = _make_candle(datetime(2026, 11, 1, 21, 0, tzinfo=timezone.utc), 200, 205, 198, 203)  # 16:00 EST -> Sun (Week 1)
    fall_22_utc = _make_candle(datetime(2026, 11, 1, 22, 0, tzinfo=timezone.utc), 203, 212, 202, 210)  # 17:00 EST -> Mon (Week 2)
    assert trading_date_for_timestamp(fall_21_utc.time_utc).isoformat() == "2026-11-01"
    assert trading_date_for_timestamp(fall_22_utc.time_utc).isoformat() == "2026-11-02"
    fall_weekly = resample_weekly_from_hourly([fall_21_utc, fall_22_utc])
    assert len(fall_weekly) == 2


def test_hourly_cache_backfill_and_incremental_refresh(tmp_path: Path) -> None:
    cache_dir = tmp_path / "cache"
    now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    def _rows(start_dt: datetime, count: int, close_bump: float = 0.0) -> list[dict[str, Any]]:
        out = []
        for i in range(count):
            dt = start_dt + timedelta(hours=i)
            out.append(
                {
                    "snapshotTimeUTC": dt.strftime("%Y-%m-%dT%H:%M:%S"),
                    "openPrice": {"bid": 100.0 + i, "ask": 101.0 + i},
                    "highPrice": {"bid": 102.0 + i, "ask": 103.0 + i},
                    "lowPrice": {"bid": 99.0 + i, "ask": 100.0 + i},
                    "closePrice": {"bid": 101.0 + i + close_bump, "ask": 102.0 + i},
                    "lastTradedVolume": 50,
                }
            )
        return out

    # Run 1: empty cache -> latest page (last 48h) + 1 backfill page (previous 48h) + stop
    run1_calls: list[str | None] = []
    phase = {"step": 1}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/v1/prices/GOLD":
            to_p = request.url.params.get("to")
            if phase["step"] == 1:
                run1_calls.append(to_p)
                if to_p is None:
                    return httpx.Response(200, json={"prices": _rows(now - timedelta(hours=47), 48)})
                if to_p.startswith("2026-12-06"):
                    return httpx.Response(200, json={"prices": _rows(now - timedelta(hours=95), 48)})
                return httpx.Response(200, json={"prices": []})
            else:
                run2_calls.append(to_p)
                # Incremental top-up returns only recent bars overlapping last cached bar + 1 new hour
                return httpx.Response(
                    200,
                    json={"prices": _rows(now - timedelta(hours=3), 5, close_bump=0.5)},
                )
        return httpx.Response(404)

    cap_cfg = CapitalConfig(
        rest_base_url="https://demo-api-capital.backend-capital.com",
        ws_url_fallback="wss://api-streaming-capital.backend-capital.com/connect",
        request_timeout_sec=5.0,
        ws_collect_sec=1.0,
    )
    secrets = Secrets("k", "u", "p", "t", "c")
    tokens = SessionTokens("cst", "sec", "wss://api-streaming-capital.backend-capital.com/")
    client = CapitalDemoClient(
        cap_cfg,
        secrets,
        http_client=httpx.Client(
            base_url=cap_cfg.rest_base_url,
            transport=httpx.MockTransport(handler),
        ),
    )

    res1 = fetch_hourly_history_cached(
        client,
        tokens,
        "GOLD",
        cache_dir=cache_dir,
        target_weeks=2,
        max_pages=5,
        page_delay_sec=0.0,
        now_utc=now,
    )
    assert res1.total_bars == 96
    assert res1.pages_fetched == 3
    assert res1.reached_broker_start is True
    assert res1.cache_path.exists()
    assert len(load_cached_candles(res1.cache_path)) == 96

    # Run 2: cache already reaches broker start / covers history -> ONLY 1 forward page fetched!
    phase["step"] = 2
    run2_calls: list[str | None] = []
    res2 = fetch_hourly_history_cached(
        client,
        tokens,
        "GOLD",
        cache_dir=cache_dir,
        target_weeks=0,
        max_pages=5,
        page_delay_sec=0.0,
        now_utc=now + timedelta(hours=1),
    )
    assert run2_calls == [None]
    assert res2.pages_fetched == 1
    assert res2.cached_bars_loaded == 96
    assert res2.total_bars == 97
    assert res2.latest_utc == now + timedelta(hours=1)
