"""Offline unit tests for Stage 1 (no real Capital.com or Telegram calls)."""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from market_bot.capital_client import AssetQuote, CapitalDemoClient, SessionTokens
from market_bot.config import (
    AssetConfig,
    CapitalConfig,
    Secrets,
    load_app_config,
    load_secrets,
)
from market_bot.formatting import format_riyadh_time, format_stage1_message, parse_utc_timestamp
from market_bot.stage1_connection_test import run_stage1
from market_bot.telegram_client import TelegramClient, TelegramClientError


def _dummy_secrets() -> Secrets:
    return Secrets(
        capital_api_key="SUPER_SECRET_API_KEY_123",
        capital_identifier="secret.user@example.com",
        capital_password="SUPER_SECRET_PASSWORD_456",
        telegram_bot_token="999999:SECRET_TELEGRAM_TOKEN_XYZ",
        telegram_chat_id="123456789",
    )


def _dummy_capital_cfg() -> CapitalConfig:
    return CapitalConfig(
        rest_base_url="https://demo-api-capital.backend-capital.com",
        ws_url_fallback="wss://api-streaming-capital.backend-capital.com/connect",
        request_timeout_sec=10.0,
        ws_collect_sec=2.0,
    )


def _four_assets() -> tuple[AssetConfig, ...]:
    return (
        AssetConfig("gold", "الذهب", "🥇", "GOLD", 2, ("Gold",)),
        AssetConfig("oil_wti", "النفط (WTI)", "🛢️", "OIL_CRUDE", 2, ("Crude",)),
        AssetConfig("nasdaq100", "الناسداك 100", "📈", "US100", 2, ("US100",)),
        AssetConfig("bitcoin", "البيتكوين", "₿", "BTCUSD", 2, ("Bitcoin",)),
    )


def test_demo_only_guard_blocks_live_url_and_env(tmp_path: Path) -> None:
    live_url_cfg = tmp_path / "live_url.yaml"
    live_url_cfg.write_text(
        """
environment: "demo"
timezone: "Asia/Riyadh"
capital:
  rest_base_url: "https://api-capital.backend-capital.com"
assets:
  - key: "gold"
    arabic_name: "الذهب"
    icon: "🥇"
    epic: "GOLD"
""",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="non-DEMO"):
        load_app_config(live_url_cfg)

    live_env_cfg = tmp_path / "live_env.yaml"
    live_env_cfg.write_text(
        """
environment: "live"
timezone: "Asia/Riyadh"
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
    with pytest.raises(ValueError, match="non-DEMO"):
        load_app_config(live_env_cfg)

    # Also ensure client constructor directly blocks live URLs.
    bad_cap_cfg = CapitalConfig(
        rest_base_url="https://api-capital.backend-capital.com",
        ws_url_fallback="wss://api-streaming-capital.backend-capital.com/connect",
        request_timeout_sec=5.0,
        ws_collect_sec=2.0,
    )
    with pytest.raises(ValueError, match="non-DEMO"):
        CapitalDemoClient(bad_cap_cfg, _dummy_secrets())


def test_alerts_only_guard_blocks_trading_endpoints() -> None:
    for method, path in [
        ("POST", "/api/v1/positions"),
        ("PUT", "/api/v1/positions/deal-1"),
        ("DELETE", "/api/v1/positions/123"),
        ("POST", "/api/v1/workingorders"),
        ("DELETE", "/api/v1/workingorders/order-1"),
        ("POST", "/api/v1/accounts/topUp"),
    ]:
        with pytest.raises(PermissionError, match="alerts-only"):
            CapitalDemoClient.assert_allowed_endpoint(method, path)

    # Read-only and session endpoints are allowed.
    for method, path in [
        ("POST", "/api/v1/session"),
        ("DELETE", "/api/v1/session"),
        ("GET", "/api/v1/ping"),
        ("GET", "/api/v1/markets"),
        ("GET", "/api/v1/markets/GOLD"),
        ("GET", "/api/v1/prices/GOLD"),
    ]:
        CapitalDemoClient.assert_allowed_endpoint(method, path)


def test_secrets_and_tokens_are_masked(tmp_path: Path) -> None:
    secrets = _dummy_secrets()
    s_repr = repr(secrets)
    assert "SUPER_SECRET_API_KEY_123" not in s_repr
    assert "secret.user@example.com" not in s_repr
    assert "SUPER_SECRET_PASSWORD_456" not in s_repr
    assert "999999:SECRET_TELEGRAM_TOKEN_XYZ" not in s_repr
    assert "123456789" not in s_repr

    tokens = SessionTokens(
        cst="CST_SECRET_VALUE",
        security_token="SEC_TOKEN_SECRET_VALUE",
        streaming_host="wss://api-streaming-capital.backend-capital.com/",
    )
    t_repr = repr(tokens)
    assert "CST_SECRET_VALUE" not in t_repr
    assert "SEC_TOKEN_SECRET_VALUE" not in t_repr

    # Telegram HTTP error must mask bot token.
    def failing_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(
            "Connection failed for https://api.telegram.org/bot999999:SECRET_TELEGRAM_TOKEN_XYZ/sendMessage",
            request=request,
        )

    mock_http = httpx.Client(transport=httpx.MockTransport(failing_handler))
    tg = TelegramClient(secrets.telegram_bot_token, secrets.telegram_chat_id, http_client=mock_http)
    assert "SECRET_TELEGRAM_TOKEN_XYZ" not in repr(tg)
    with pytest.raises(TelegramClientError) as exc_info:
        tg.send_message("hello")
    assert "SECRET_TELEGRAM_TOKEN_XYZ" not in str(exc_info.value)

    # Missing secrets error lists ONLY variable names, never values.
    env_file = tmp_path / ".env"
    env_file.write_text("CAPITAL_API_KEY=ABC123SECRET\n", encoding="utf-8")
    with pytest.raises(ValueError) as env_exc:
        load_secrets(env_file, require_telegram=True)
    msg = str(env_exc.value)
    assert "CAPITAL_IDENTIFIER" in msg
    assert "TELEGRAM_BOT_TOKEN" in msg
    assert "ABC123SECRET" not in msg


def test_riyadh_timezone_conversion() -> None:
    # ISO UTC string without explicit Z (Capital.com updateTimeUTC format)
    dt_iso = parse_utc_timestamp("2026-06-15T12:30:45.123")
    assert dt_iso is not None
    assert dt_iso.tzinfo == timezone.utc
    assert format_riyadh_time(dt_iso, "Asia/Riyadh") == "2026-06-15 15:30:45"

    # UTC epoch milliseconds (2026-12-08 10:00:00 UTC -> 13:00:00 Riyadh)
    epoch_ms = int(datetime(2026, 12, 8, 10, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    dt_ms = parse_utc_timestamp(epoch_ms)
    assert format_riyadh_time(dt_ms, "Asia/Riyadh") == "2026-12-08 13:00:00"


def test_format_stage1_message_contains_all_four_assets_and_icons() -> None:
    assets = _four_assets()
    ts = datetime(2026, 12, 8, 10, 45, 0, tzinfo=timezone.utc)
    quotes = [
        AssetQuote(assets[0], "GOLD", "Gold", 2650.10, 2650.55, ts, "WS", "TRADEABLE"),
        AssetQuote(assets[1], "OIL_CRUDE", "Oil - US Crude", 68.40, 68.44, ts, "REST", "CLOSED"),
        AssetQuote(assets[2], "US100", "US Tech 100", 21450.25, 21451.75, ts, "WS", "TRADEABLE"),
        AssetQuote(assets[3], "BTCUSD", "Bitcoin/USD", 98120.00, 98180.00, ts, "WS", "TRADEABLE"),
    ]

    msg = format_stage1_message(quotes, tz_name="Asia/Riyadh", now_utc=ts)
    for expected in [
        "🥇",
        "الذهب",
        "GOLD",
        "2,650.10",
        "🛢️",
        "النفط (WTI)",
        "<code>OIL_CRUDE</code>",
        "📈",
        "الناسداك 100",
        "US100",
        "₿",
        "البيتكوين",
        "BTCUSD",
        "🟢 مباشر (WebSocket)",
        "🟡 آخر سعر (REST - CLOSED)",
        "2026-12-08 13:45:00",
        "DEMO",
    ]:
        assert expected in msg


def test_stage1_end_to_end_mocked(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Write config.yaml & .env in isolated temp project root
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

    cap_calls: list[tuple[str, str]] = []
    tg_sent: list[dict[str, Any]] = []

    def cap_handler(request: httpx.Request) -> httpx.Response:
        cap_calls.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/api/v1/session":
            return httpx.Response(
                200,
                headers={"CST": "MOCK_CST", "X-SECURITY-TOKEN": "MOCK_SEC"},
                json={"streamingHost": "wss://api-streaming-capital.backend-capital.com/"},
            )
        if request.method == "GET" and request.url.path == "/api/v1/markets":
            assert "epics" in request.url.params
            return httpx.Response(
                200,
                json={
                    "marketDetails": [
                        {
                            "instrument": {
                                "epic": "GOLD",
                                "name": "Gold",
                                "symbol": "Gold",
                                "streamingPricesAvailable": True,
                            },
                            "dealingRules": {},
                            "snapshot": {
                                "marketStatus": "TRADEABLE",
                                "bid": 2650.1,
                                "offer": 2650.5,
                                "updateTime": "2026-12-08T10:40:00.000",
                                "decimalPlacesFactor": 2,
                            },
                        },
                        {
                            "instrument": {
                                "epic": "OIL_CRUDE",
                                "name": "Oil - US Crude",
                                "symbol": "Oil - US Crude",
                                "streamingPricesAvailable": True,
                            },
                            "dealingRules": {},
                            "snapshot": {
                                "marketStatus": "CLOSED",
                                "bid": 68.4,
                                "offer": 68.45,
                                "updateTime": "2026-12-08T10:40:00.000",
                                "decimalPlacesFactor": 2,
                            },
                        },
                        {
                            "instrument": {
                                "epic": "US100",
                                "name": "US Tech 100",
                                "symbol": "US Tech 100",
                                "streamingPricesAvailable": True,
                            },
                            "dealingRules": {},
                            "snapshot": {
                                "marketStatus": "TRADEABLE",
                                "bid": 21400.0,
                                "offer": 21401.5,
                                "updateTime": "2026-12-08T10:40:00.000",
                                "decimalPlacesFactor": 2,
                            },
                        },
                        {
                            "instrument": {
                                "epic": "BTCUSD",
                                "name": "Bitcoin/USD",
                                "symbol": "BTC/USD",
                                "streamingPricesAvailable": True,
                            },
                            "dealingRules": {},
                            "snapshot": {
                                "marketStatus": "TRADEABLE",
                                "bid": 98000.0,
                                "offer": 98050.0,
                                "updateTime": "2026-12-08T10:40:00.000",
                                "decimalPlacesFactor": 2,
                            },
                        },
                    ]
                },
            )
        if request.method == "DELETE" and request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"status": "OK"})
        return httpx.Response(404, json={"errorCode": "unexpected"})

    class FakeWS:
        def __init__(self) -> None:
            self.sent: list[str] = []
            ts_ms = int(datetime(2026, 12, 8, 10, 45, 0, tzinfo=timezone.utc).timestamp() * 1000)
            self._incoming = [
                json.dumps(
                    {
                        "status": "OK",
                        "destination": "marketData.subscribe",
                        "correlationId": "1",
                        "payload": {"subscriptions": {"GOLD": "PROCESSED"}},
                    }
                ),
                json.dumps(
                    {
                        "status": "OK",
                        "destination": "quote",
                        "payload": {"epic": "GOLD", "bid": 2651.25, "ofr": 2651.75, "timestamp": ts_ms},
                    }
                ),
                json.dumps(
                    {
                        "status": "OK",
                        "destination": "quote",
                        "payload": {"epic": "US100", "bid": 21410.0, "ofr": 21411.5, "timestamp": ts_ms},
                    }
                ),
                json.dumps(
                    {
                        "status": "OK",
                        "destination": "quote",
                        "payload": {"epic": "BTCUSD", "bid": 98200.0, "ofr": 98250.0, "timestamp": ts_ms},
                    }
                ),
            ]

        async def __aenter__(self) -> "FakeWS":
            return self

        async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
            return None

        async def send(self, message: str) -> None:
            self.sent.append(message)

        async def recv(self) -> str:
            if self._incoming:
                return self._incoming.pop(0)
            import asyncio

            await asyncio.sleep(5)
            return ""

    def fake_ws_connect(url: str, **kwargs: Any) -> FakeWS:
        assert url == "wss://api-streaming-capital.backend-capital.com/connect"
        return FakeWS()

    def tg_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/bot111:TEST_TG_TOKEN/sendMessage"
        tg_sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"ok": True, "result": {"message_id": 42}})

    orig_cap_init = CapitalDemoClient.__init__
    orig_tg_init = TelegramClient.__init__

    def patched_cap_init(self: CapitalDemoClient, capital_cfg: CapitalConfig, secrets: Secrets, **kwargs: Any) -> None:
        mock_http = httpx.Client(
            base_url=capital_cfg.rest_base_url,
            transport=httpx.MockTransport(cap_handler),
        )
        orig_cap_init(self, capital_cfg, secrets, http_client=mock_http, ws_connect=fake_ws_connect)

    def patched_tg_init(self: TelegramClient, bot_token: str, chat_id: str, **kwargs: Any) -> None:
        mock_http = httpx.Client(transport=httpx.MockTransport(tg_handler))
        orig_tg_init(self, bot_token, chat_id, http_client=mock_http)

    monkeypatch.setattr(CapitalDemoClient, "__init__", patched_cap_init)
    monkeypatch.setattr(TelegramClient, "__init__", patched_tg_init)

    exit_code = run_stage1(tmp_path)
    assert exit_code == 0
    assert ("POST", "/api/v1/session") in cap_calls
    assert ("GET", "/api/v1/markets") in cap_calls
    assert ("DELETE", "/api/v1/session") in cap_calls

    assert len(tg_sent) == 1
    sent_payload = tg_sent[0]
    assert sent_payload["chat_id"] == "555666"
    assert sent_payload["parse_mode"] == "HTML"
    text = sent_payload["text"]
    # Live WS price used for GOLD, REST fallback used for CLOSED OIL_CRUDE
    assert "2,651.25" in text
    assert "68.40" in text
    assert "21,410.00" in text
    assert "98,200.00" in text
    assert "2026-12-08 13:45:00" in text
    assert "2026-12-08 13:40:00" in text


def test_verify_epics_parses_market_details_and_search_fallback() -> None:
    assets = _four_assets()
    search_calls: list[str] = []

    def all_found_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/session":
            return httpx.Response(
                200,
                headers={"CST": "MOCK_CST", "X-SECURITY-TOKEN": "MOCK_SEC"},
                json={"streamingHost": "wss://api-streaming-capital.backend-capital.com/"},
            )
        if request.method == "GET" and request.url.path == "/api/v1/markets":
            if "searchTerm" in request.url.params:
                search_calls.append(request.url.params["searchTerm"])
                return httpx.Response(200, json={"markets": []})
            assert "epics" in request.url.params
            return httpx.Response(
                200,
                json={
                    "marketDetails": [
                        {
                            "instrument": {"epic": "GOLD", "name": "Gold", "symbol": "Gold"},
                            "dealingRules": {},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 2650.1, "offer": 2650.5},
                        },
                        {
                            "instrument": {"epic": "OIL_CRUDE", "name": "Oil - US Crude", "symbol": "Oil - US Crude"},
                            "dealingRules": {},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 68.4, "offer": 68.45},
                        },
                        {
                            "instrument": {"epic": "US100", "name": "US Tech 100", "symbol": "US Tech 100"},
                            "dealingRules": {},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 21400.0, "offer": 21401.5},
                        },
                        {
                            "instrument": {"epic": "BTCUSD", "name": "Bitcoin/USD", "symbol": "BTC/USD"},
                            "dealingRules": {},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 98000.0, "offer": 98050.0},
                        },
                    ]
                },
            )
        if request.method == "DELETE" and request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"status": "OK"})
        return httpx.Response(404)

    with CapitalDemoClient(
        _dummy_capital_cfg(),
        _dummy_secrets(),
        http_client=httpx.Client(
            base_url="https://demo-api-capital.backend-capital.com",
            transport=httpx.MockTransport(all_found_handler),
        ),
    ) as client:
        results = client.verify_epics(assets)

    assert len(results) == 4
    assert search_calls == []
    for item in results:
        assert item["found"] is True
        assert item["market_status"] == "TRADEABLE"
        assert item["instrument_name"]
        assert item["bid"] is not None
        assert item["offer"] is not None

    # Partial miss: one epic missing from marketDetails falls back to searchTerm (flat `markets`)
    def partial_miss_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/api/v1/session":
            return httpx.Response(
                200,
                headers={"CST": "MOCK_CST", "X-SECURITY-TOKEN": "MOCK_SEC"},
                json={"streamingHost": "wss://api-streaming-capital.backend-capital.com/"},
            )
        if request.method == "GET" and request.url.path == "/api/v1/markets":
            if "searchTerm" in request.url.params:
                return httpx.Response(
                    200,
                    json={
                        "markets": [
                            {
                                "epic": "BTCUSD_ALT",
                                "instrumentName": "Bitcoin/USD Alt",
                                "marketStatus": "TRADEABLE",
                            }
                        ]
                    },
                )
            return httpx.Response(
                200,
                json={
                    "marketDetails": [
                        {
                            "instrument": {"epic": "GOLD", "name": "Gold", "symbol": "Gold"},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 2650.1, "offer": 2650.5},
                        },
                        {
                            "instrument": {"epic": "OIL_CRUDE", "name": "Oil - US Crude", "symbol": "Oil - US Crude"},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 68.4, "offer": 68.45},
                        },
                        {
                            "instrument": {"epic": "US100", "name": "US Tech 100", "symbol": "US Tech 100"},
                            "snapshot": {"marketStatus": "TRADEABLE", "bid": 21400.0, "offer": 21401.5},
                        },
                    ]
                },
            )
        if request.method == "DELETE" and request.url.path == "/api/v1/session":
            return httpx.Response(200, json={"status": "OK"})
        return httpx.Response(404)

    with CapitalDemoClient(
        _dummy_capital_cfg(),
        _dummy_secrets(),
        http_client=httpx.Client(
            base_url="https://demo-api-capital.backend-capital.com",
            transport=httpx.MockTransport(partial_miss_handler),
        ),
    ) as client:
        partial_results = client.verify_epics(assets)

    by_epic = {r["epic"]: r for r in partial_results}
    assert by_epic["GOLD"]["found"] is True
    assert by_epic["OIL_CRUDE"]["found"] is True
    assert by_epic["US100"]["found"] is True
    assert by_epic["BTCUSD"]["found"] is False
    assert by_epic["BTCUSD"]["candidates"][0]["epic"] == "BTCUSD_ALT"
