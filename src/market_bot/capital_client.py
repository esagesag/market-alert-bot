"""Read-only / alerts-only Capital.com DEMO REST + WebSocket client."""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable

import httpx
import websockets

from market_bot.candles import Candle, parse_capital_prices
from market_bot.config import AssetConfig, CapitalConfig, Secrets, validate_demo_url
from market_bot.formatting import parse_utc_timestamp

_VALID_RESOLUTIONS = {
    "MINUTE",
    "MINUTE_5",
    "MINUTE_15",
    "MINUTE_30",
    "HOUR",
    "HOUR_4",
    "DAY",
    "WEEK",
}

_ALLOWED_EXACT_ENDPOINTS = {
    ("POST", "/api/v1/session"),
    ("DELETE", "/api/v1/session"),
    ("GET", "/api/v1/ping"),
    ("GET", "/api/v1/markets"),
}
_ALLOWED_GET_PREFIXES = (
    "/api/v1/markets/",
    "/api/v1/prices/",
)


@dataclass(frozen=True)
class SessionTokens:
    """Capital.com session tokens with masked representation."""

    cst: str
    security_token: str
    streaming_host: str

    def __repr__(self) -> str:
        return f"SessionTokens(cst='***', security_token='***', streaming_host={self.streaming_host!r})"


@dataclass(frozen=True)
class AssetQuote:
    """Normalized market quote for a single asset."""

    asset: AssetConfig
    epic: str
    instrument_name: str
    bid: float | None
    offer: float | None
    timestamp_utc: datetime | None
    source: str  # "WS" or "REST"
    market_status: str

    @property
    def mid(self) -> float | None:
        if self.bid is not None and self.offer is not None:
            return (self.bid + self.offer) / 2.0
        return self.bid if self.bid is not None else self.offer


class CapitalDemoError(RuntimeError):
    """Sanitized Capital.com client error that never exposes credentials or tokens."""


def _normalize_market_entry(item: dict[str, Any]) -> dict[str, Any] | None:
    """Normalize both Capital.com marketDetails (epics) and markets (searchTerm) entries."""
    instrument = item.get("instrument")
    if isinstance(instrument, dict):
        snapshot = item.get("snapshot") if isinstance(item.get("snapshot"), dict) else {}
        epic = str(instrument.get("epic") or "").strip()
        if not epic:
            return None
        return {
            "epic": epic,
            "instrumentName": str(instrument.get("name") or instrument.get("symbol") or ""),
            "symbol": str(instrument.get("symbol") or ""),
            "marketStatus": str(snapshot.get("marketStatus") or ""),
            "bid": snapshot.get("bid"),
            "offer": snapshot.get("offer"),
            "high": snapshot.get("high"),
            "low": snapshot.get("low"),
            "updateTimeUTC": snapshot.get("updateTimeUTC") or snapshot.get("updateTime"),
            "updateTime": snapshot.get("updateTime"),
            "streamingPricesAvailable": instrument.get("streamingPricesAvailable"),
            "decimalPlacesFactor": snapshot.get("decimalPlacesFactor"),
        }

    epic = str(item.get("epic") or "").strip()
    if not epic:
        return None
    return {
        "epic": epic,
        "instrumentName": str(item.get("instrumentName") or item.get("symbol") or ""),
        "symbol": str(item.get("symbol") or ""),
        "marketStatus": str(item.get("marketStatus") or ""),
        "bid": item.get("bid"),
        "offer": item.get("offer"),
        "high": item.get("high"),
        "low": item.get("low"),
        "updateTimeUTC": item.get("updateTimeUTC") or item.get("updateTime"),
        "updateTime": item.get("updateTime"),
        "streamingPricesAvailable": item.get("streamingPricesAvailable"),
    }


def _sanitize_error_text(text: str, secrets: Secrets | None = None, tokens: SessionTokens | None = None) -> str:
    cleaned = text
    if secrets is not None:
        for secret_val in (
            secrets.capital_api_key,
            secrets.capital_identifier,
            secrets.capital_password,
        ):
            if secret_val:
                cleaned = cleaned.replace(secret_val, "***")
    if tokens is not None:
        for token_val in (tokens.cst, tokens.security_token):
            if token_val:
                cleaned = cleaned.replace(token_val, "***")
    return cleaned


class CapitalDemoClient:
    """Alerts-only client for Capital.com DEMO REST and WebSocket APIs."""

    def __init__(
        self,
        capital_cfg: CapitalConfig,
        secrets: Secrets,
        http_client: httpx.Client | None = None,
        ws_connect: Callable[..., Any] | None = None,
    ) -> None:
        self._base_url = validate_demo_url(capital_cfg.rest_base_url)
        self._cfg = capital_cfg
        self._secrets = secrets
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(
            base_url=self._base_url,
            timeout=capital_cfg.request_timeout_sec,
        )
        self._ws_connect = ws_connect or websockets.connect

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "CapitalDemoClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    @staticmethod
    def assert_allowed_endpoint(method: str, path: str) -> None:
        """Enforce alerts-only invariant: block all trading and account-write endpoints."""
        normalized_method = method.upper().strip()
        normalized_path = path.split("?", 1)[0].strip()

        if (normalized_method, normalized_path) in _ALLOWED_EXACT_ENDPOINTS:
            return
        if normalized_method == "GET" and any(
            normalized_path.startswith(prefix) for prefix in _ALLOWED_GET_PREFIXES
        ):
            return

        raise PermissionError(
            f"Blocked: alerts-only bot cannot call endpoint {normalized_method} {normalized_path}."
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        headers: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        tokens: SessionTokens | None = None,
    ) -> httpx.Response:
        self.assert_allowed_endpoint(method, path)
        try:
            response = self._http.request(
                method=method,
                url=path,
                headers=headers,
                params=params,
                json=json_body,
            )
            return response
        except httpx.HTTPError as exc:
            safe_msg = _sanitize_error_text(str(exc), self._secrets, tokens)
            raise CapitalDemoError(f"Capital.com HTTP request failed ({method} {path}): {safe_msg}") from None

    def create_session(self) -> SessionTokens:
        """Authenticate against Capital.com DEMO POST /api/v1/session."""
        response = self._request(
            "POST",
            "/api/v1/session",
            headers={
                "X-CAP-API-KEY": self._secrets.capital_api_key,
                "Content-Type": "application/json",
            },
            json_body={
                "identifier": self._secrets.capital_identifier,
                "password": self._secrets.capital_password,
                "encryptedPassword": False,
            },
        )
        if response.status_code != 200:
            err_detail = _sanitize_error_text(response.text[:300], self._secrets)
            raise CapitalDemoError(
                f"Capital.com DEMO session login failed (HTTP {response.status_code}): {err_detail}"
            )

        cst = response.headers.get("CST") or response.headers.get("cst")
        sec_token = response.headers.get("X-SECURITY-TOKEN") or response.headers.get("x-security-token")
        if not cst or not sec_token:
            raise CapitalDemoError("Capital.com session response did not include CST / X-SECURITY-TOKEN headers.")

        body = response.json()
        streaming_host = str(body.get("streamingHost") or "").strip()
        if not streaming_host:
            streaming_host = self._cfg.ws_url_fallback.removesuffix("/connect")

        return SessionTokens(
            cst=cst,
            security_token=sec_token,
            streaming_host=streaming_host,
        )

    def close_session(self, tokens: SessionTokens) -> None:
        """Best-effort session cleanup via DELETE /api/v1/session."""
        try:
            self._request(
                "DELETE",
                "/api/v1/session",
                headers={
                    "CST": tokens.cst,
                    "X-SECURITY-TOKEN": tokens.security_token,
                },
                tokens=tokens,
            )
        except Exception:
            # Cleanup failure must never mask primary result or leak tokens.
            return

    def get_markets_by_epics(self, tokens: SessionTokens, epics: list[str]) -> dict[str, dict[str, Any]]:
        """Fetch market snapshots via GET /api/v1/markets?epics=..."""
        response = self._request(
            "GET",
            "/api/v1/markets",
            headers={
                "CST": tokens.cst,
                "X-SECURITY-TOKEN": tokens.security_token,
            },
            params={"epics": ",".join(epics)},
            tokens=tokens,
        )
        if response.status_code != 200:
            err_detail = _sanitize_error_text(response.text[:300], self._secrets, tokens)
            raise CapitalDemoError(
                f"Capital.com GET /api/v1/markets failed (HTTP {response.status_code}): {err_detail}"
            )

        payload = response.json()
        raw_items = payload.get("marketDetails") or payload.get("markets") or []
        normalized: dict[str, dict[str, Any]] = {}
        for item in raw_items:
            if isinstance(item, dict):
                entry = _normalize_market_entry(item)
                if entry is not None:
                    normalized[entry["epic"]] = entry
        return normalized

    def search_markets(self, tokens: SessionTokens, search_term: str) -> list[dict[str, Any]]:
        """Search instruments via GET /api/v1/markets?searchTerm=..."""
        response = self._request(
            "GET",
            "/api/v1/markets",
            headers={
                "CST": tokens.cst,
                "X-SECURITY-TOKEN": tokens.security_token,
            },
            params={"searchTerm": search_term},
            tokens=tokens,
        )
        if response.status_code != 200:
            return []
        return list(response.json().get("markets") or [])

    def get_prices(
        self,
        tokens: SessionTokens,
        epic: str,
        resolution: str,
        max_points: int = 100,
        from_utc: str | None = None,
        to_utc: str | None = None,
        price_source: str = "bid",
        allow_empty_on_error: bool = False,
    ) -> list[Candle]:
        """Fetch historical OHLC candles from GET /api/v1/prices/{epic}."""
        res = resolution.strip().upper()
        if res not in _VALID_RESOLUTIONS:
            raise ValueError(f"Unsupported Capital.com price resolution: {resolution!r}")
        if not (1 <= max_points <= 1000):
            raise ValueError("Capital.com `max` parameter must be between 1 and 1000.")

        params: dict[str, str] = {
            "resolution": res,
            "max": str(max_points),
        }
        if from_utc:
            params["from"] = from_utc
        if to_utc:
            params["to"] = to_utc

        response = self._request(
            "GET",
            f"/api/v1/prices/{epic}",
            headers={
                "CST": tokens.cst,
                "X-SECURITY-TOKEN": tokens.security_token,
            },
            params=params,
            tokens=tokens,
        )
        if response.status_code != 200:
            if allow_empty_on_error and response.status_code in (400, 404):
                return []
            err_detail = _sanitize_error_text(response.text[:300], self._secrets, tokens)
            raise CapitalDemoError(
                f"Capital.com GET /api/v1/prices/{epic} ({res}) failed "
                f"(HTTP {response.status_code}): {err_detail}"
            )

        prices_raw = response.json().get("prices") or []
        return parse_capital_prices(prices_raw, price_source=price_source)

    def get_normal_spread(
        self,
        tokens: SessionTokens,
        epic: str,
        lookback_bars: int = 48,
    ) -> float | None:
        """Estimate normal spread as the median (ask - bid) across recent HOUR candles."""
        response = self._request(
            "GET",
            f"/api/v1/prices/{epic}",
            headers={
                "CST": tokens.cst,
                "X-SECURITY-TOKEN": tokens.security_token,
            },
            params={"resolution": "HOUR", "max": str(max(2, min(lookback_bars, 1000)))},
            tokens=tokens,
        )
        if response.status_code != 200:
            return None
        spreads: list[float] = []
        for row in response.json().get("prices") or []:
            close_p = row.get("closePrice") if isinstance(row, dict) else None
            if isinstance(close_p, dict) and close_p.get("bid") is not None and close_p.get("ask") is not None:
                diff = float(close_p["ask"]) - float(close_p["bid"])
                if diff >= 0:
                    spreads.append(diff)
        if not spreads:
            return None
        spreads.sort()
        mid = len(spreads) // 2
        if len(spreads) % 2 == 1:
            return spreads[mid]
        return (spreads[mid - 1] + spreads[mid]) / 2.0

    def _build_ws_url(self, tokens: SessionTokens) -> str:
        base = (tokens.streaming_host or "").strip().rstrip("/")
        if not base:
            return self._cfg.ws_url_fallback
        if base.endswith("/connect"):
            return base
        return f"{base}/connect"

    async def fetch_ws_quotes(
        self,
        tokens: SessionTokens,
        epics: list[str],
        collect_sec: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Subscribe to live marketData.subscribe quotes over WebSocket."""
        ws_url = self._build_ws_url(tokens)
        timeout = collect_sec if collect_sec is not None else self._cfg.ws_collect_sec
        quotes: dict[str, dict[str, Any]] = {}
        pending = set(epics)

        try:
            async with self._ws_connect(ws_url, open_timeout=self._cfg.request_timeout_sec) as ws:
                subscribe_msg = {
                    "destination": "marketData.subscribe",
                    "correlationId": "1",
                    "cst": tokens.cst,
                    "securityToken": tokens.security_token,
                    "payload": {"epics": epics},
                }
                await ws.send(json.dumps(subscribe_msg))

                loop = asyncio.get_running_loop()
                deadline = loop.time() + max(1.0, float(timeout))

                while pending:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        raw_msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
                    except asyncio.TimeoutError:
                        break

                    if isinstance(raw_msg, bytes):
                        raw_msg = raw_msg.decode("utf-8", errors="replace")

                    try:
                        data = json.loads(raw_msg)
                    except json.JSONDecodeError:
                        continue

                    if data.get("destination") == "quote" and data.get("status", "OK") == "OK":
                        payload = data.get("payload") or {}
                        epic = str(payload.get("epic") or "")
                        if epic in epics:
                            quotes[epic] = payload
                            pending.discard(epic)

                # Best-effort unsubscribe before closing connection.
                try:
                    unsub_msg = {
                        "destination": "marketData.unsubscribe",
                        "correlationId": "2",
                        "cst": tokens.cst,
                        "securityToken": tokens.security_token,
                        "payload": {"epics": epics},
                    }
                    await ws.send(json.dumps(unsub_msg))
                except Exception:
                    pass
        except Exception:
            # Graceful fallback to REST snapshots if WS fails or closes (e.g., weekend closed markets).
            return quotes

        return quotes

    def verify_epics(self, assets: tuple[AssetConfig, ...]) -> list[dict[str, Any]]:
        """Verify configured epics against the user's Capital.com DEMO account."""
        tokens = self.create_session()
        try:
            epics = [a.epic for a in assets]
            found = self.get_markets_by_epics(tokens, epics)
            results: list[dict[str, Any]] = []

            for asset in assets:
                snap = found.get(asset.epic)
                if snap:
                    results.append(
                        {
                            "asset": asset,
                            "found": True,
                            "epic": asset.epic,
                            "instrument_name": snap.get("instrumentName", ""),
                            "market_status": snap.get("marketStatus", ""),
                            "bid": snap.get("bid"),
                            "offer": snap.get("offer"),
                            "candidates": [],
                        }
                    )
                else:
                    candidates: list[dict[str, Any]] = []
                    seen_epics: set[str] = set()
                    for term in asset.search_terms:
                        for m in self.search_markets(tokens, term):
                            ep = str(m.get("epic") or "")
                            if ep and ep not in seen_epics:
                                seen_epics.add(ep)
                                candidates.append(
                                    {
                                        "epic": ep,
                                        "instrumentName": m.get("instrumentName", ""),
                                        "marketStatus": m.get("marketStatus", ""),
                                    }
                                )
                            if len(candidates) >= 5:
                                break
                        if len(candidates) >= 5:
                            break

                    results.append(
                        {
                            "asset": asset,
                            "found": False,
                            "epic": asset.epic,
                            "instrument_name": "",
                            "market_status": "NOT_FOUND",
                            "bid": None,
                            "offer": None,
                            "candidates": candidates,
                        }
                    )
            return results
        finally:
            self.close_session(tokens)

    def collect_stage1_quotes(self, assets: tuple[AssetConfig, ...]) -> list[AssetQuote]:
        """Collect live WebSocket quotes with REST market snapshot fallback."""
        tokens = self.create_session()
        try:
            epics = [a.epic for a in assets]
            rest_snapshots = self.get_markets_by_epics(tokens, epics)

            missing_details: list[str] = []
            for asset in assets:
                if asset.epic not in rest_snapshots:
                    suggestions: list[str] = []
                    for term in asset.search_terms:
                        for match in self.search_markets(tokens, term)[:3]:
                            ep = match.get("epic")
                            name = match.get("instrumentName")
                            if ep:
                                suggestions.append(f"{ep} ({name})")
                        if suggestions:
                            break
                    hint = f" — جرب: {', '.join(suggestions)}" if suggestions else ""
                    missing_details.append(f"{asset.arabic_name} [{asset.epic}]{hint}")

            if missing_details:
                raise CapitalDemoError(
                    "بعض رموز الأدوات (epics) غير موجودة في حسابك التجريبي:\n"
                    + "\n".join(missing_details)
                    + "\nعدل الرمز في config.yaml أو شغل --verify-epics."
                )

            ws_quotes = asyncio.run(self.fetch_ws_quotes(tokens, epics))

            collected: list[AssetQuote] = []
            for asset in assets:
                rest_item = rest_snapshots[asset.epic]
                ws_item = ws_quotes.get(asset.epic)
                market_status = str(rest_item.get("marketStatus") or "UNKNOWN")
                instrument_name = str(rest_item.get("instrumentName") or asset.arabic_name)

                if ws_item is not None and (ws_item.get("bid") is not None or ws_item.get("ofr") is not None):
                    bid = float(ws_item["bid"]) if ws_item.get("bid") is not None else None
                    offer = float(ws_item["ofr"]) if ws_item.get("ofr") is not None else None
                    ts_utc = parse_utc_timestamp(ws_item.get("timestamp"))
                    if ts_utc is None:
                        ts_utc = parse_utc_timestamp(rest_item.get("updateTimeUTC"))
                    source = "WS"
                else:
                    bid = float(rest_item["bid"]) if rest_item.get("bid") is not None else None
                    offer = float(rest_item["offer"]) if rest_item.get("offer") is not None else None
                    ts_utc = parse_utc_timestamp(rest_item.get("updateTimeUTC"))
                    source = "REST"

                collected.append(
                    AssetQuote(
                        asset=asset,
                        epic=asset.epic,
                        instrument_name=instrument_name,
                        bid=bid,
                        offer=offer,
                        timestamp_utc=ts_utc,
                        source=source,
                        market_status=market_status,
                    )
                )

            return collected
        finally:
            self.close_session(tokens)
