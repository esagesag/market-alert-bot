"""Configuration and secrets loading with strict DEMO-only enforcement."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Iterable
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import yaml
from dotenv import dotenv_values

DEMO_REST_HOST = "demo-api-capital.backend-capital.com"

_PLACEHOLDER_PREFIXES = ("your_", "enter_", "replace_", "<")
_VALID_PRICE_SOURCES = {"bid", "ask", "mid"}


@dataclass(frozen=True)
class DisplayLocation:
    """Display-only timezone location (does not affect market calculations)."""

    key: str
    timezone: str
    label_ar: str
    label_en: str

    @property
    def phrase_ar(self) -> str:
        return f"بتوقيت {self.label_ar}"


DISPLAY_LOCATIONS: dict[str, DisplayLocation] = {
    "riyadh": DisplayLocation(
        key="riyadh",
        timezone="Asia/Riyadh",
        label_ar="الرياض",
        label_en="Riyadh",
    ),
    "cairo": DisplayLocation(
        key="cairo",
        timezone="Africa/Cairo",
        label_ar="القاهرة",
        label_en="Cairo",
    ),
}


def resolve_display_location(location: str) -> DisplayLocation:
    """Resolve a configured or CLI display_location (`riyadh` | `cairo`) using ZoneInfo."""
    key = location.strip().lower()
    if key not in DISPLAY_LOCATIONS:
        allowed = ", ".join(sorted(DISPLAY_LOCATIONS))
        raise ValueError(f"Invalid display_location {location!r}. Allowed values: {allowed}.")
    loc = DISPLAY_LOCATIONS[key]
    ZoneInfo(loc.timezone)
    return loc


@dataclass(frozen=True)
class AssetConfig:
    """Configuration for a single tracked market instrument."""

    key: str
    arabic_name: str
    icon: str
    epic: str
    decimals: int
    search_terms: tuple[str, ...]
    tradingview_symbol: str = ""

    @property
    def tradingview_url(self) -> str:
        from urllib.parse import quote

        sym = self.tradingview_symbol.strip() or f"CAPITALCOM:{self.epic}"
        return f"https://www.tradingview.com/chart/?symbol={quote(sym, safe='')}&interval=5"


@dataclass(frozen=True)
class CapitalConfig:
    """Capital.com DEMO connection settings."""

    rest_base_url: str
    ws_url_fallback: str
    request_timeout_sec: float
    ws_collect_sec: float


@dataclass(frozen=True)
class SessionWindowConfig:
    """Timezone-aware trading session or reference open time."""

    timezone: str
    start: str = "00:00"
    end: str = "00:00"


@dataclass(frozen=True)
class SessionsConfig:
    """Session definitions for Asia, London, and New York midnight open."""

    asia: SessionWindowConfig = field(
        default_factory=lambda: SessionWindowConfig("Asia/Tokyo", "09:00", "18:00")
    )
    london: SessionWindowConfig = field(
        default_factory=lambda: SessionWindowConfig("Europe/London", "08:00", "16:30")
    )
    ny_midnight: SessionWindowConfig = field(
        default_factory=lambda: SessionWindowConfig("America/New_York", "00:00", "00:00")
    )


@dataclass(frozen=True)
class TradingDayConfig:
    """Trading day rollover boundary used to resample Daily and Weekly candles from HOUR."""

    timezone: str = "America/New_York"
    rollover_time: str = "17:00"


@dataclass(frozen=True)
class Stage2Config:
    """Editable parameters for Stage 2 charts, levels, and FVG detection."""

    output_dir: str = "output/stage2"
    cache_dir: str = "data/cache"
    hourly_history_weeks: int = 90
    hourly_max_pages: int = 20
    hourly_page_delay_sec: float = 0.12
    weekly_max_pages: int = 10
    daily_fetch_max: int = 250
    daily_visible_candles: int = 80
    h1_fetch_max: int = 240
    h1_visible_candles: int = 96
    weekly_fetch_max: int = 500
    weekly_visible_candles: int = 60
    ath_min_years: float = 3.0
    atr_period: int = 14
    equal_level_lookback: int = 60
    equal_level_swing_window: int = 2
    equal_level_tolerance_atr: float = 0.15
    fvg_min_size_atr: float = 0.15
    fvg_fill_mode: str = "full"
    nearest_zones_each_side: int = 3
    chart_width_px: int = 1400
    chart_height_px: int = 840
    chart_dpi: int = 140


@dataclass(frozen=True)
class NewsFeedConfig:
    """Single free RSS news feed definition."""

    name: str
    url: str
    assets: tuple[str, ...]


@dataclass(frozen=True)
class DoNotEnterConfig:
    """Editable thresholds for the 6-rule Do Not Enter filter."""

    news_before_minutes: int = 30
    news_after_minutes: int = 15
    min_efficiency_ratio_1h: float = 0.30
    min_tick_volume_ratio: float = 0.60
    tick_volume_lookback_days: int = 20
    quiet_window_timezone: str = "Asia/Riyadh"
    quiet_window_start: str = "00:30"
    quiet_window_end: str = "03:00"
    max_adr_used_pct: float = 90.0
    adr_period: int = 14
    max_spread_multiplier: float = 2.0
    normal_spread_lookback_bars: int = 48


@dataclass(frozen=True)
class Stage3Config:
    """Editable configuration for Stage 3 economic calendar, news, and filters."""

    calendar_url: str = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
    calendar_cache_minutes: int = 45
    calendar_currencies: tuple[str, ...] = ("USD",)
    calendar_min_impact: str = "High"
    chart_news_min_impact: str = "Medium"
    news_cache_minutes: int = 5
    news_max_items_per_asset: int = 2
    news_feeds: tuple[NewsFeedConfig, ...] = (
        NewsFeedConfig("FXStreet", "https://www.fxstreet.com/rss/news", ("GOLD", "US100", "OIL_CRUDE", "BTCUSD")),
        NewsFeedConfig(
            "CNBC Economy",
            "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258",
            ("GOLD", "US100", "OIL_CRUDE"),
        ),
        NewsFeedConfig("OilPrice", "https://oilprice.com/rss/main", ("OIL_CRUDE",)),
        NewsFeedConfig("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", ("BTCUSD",)),
    )
    do_not_enter: DoNotEnterConfig = field(default_factory=DoNotEnterConfig)


@dataclass(frozen=True)
class Stage4Config:
    """Editable parameters for Stage 4 5m signals, quality, path, confluence, SMT, and cooldown."""

    output_dir: str = "output/stage4"
    cooldown_file: str = "data/cache/alert_cooldowns.json"
    cooldown_minutes: int = 15
    m5_fetch_max: int = 240
    m5_visible_candles: int = 96
    m15_fetch_max: int = 120
    m1_fetch_max: int = 30
    backtest_m5_bars: int = 500
    atr_period: int = 14
    breakout_consolidation_bars: int = 12
    breakout_consolidation_max_atr: float = 3.5
    breakout_impulse_body_atr: float = 1.5
    breakout_impulse_body_ratio: float = 0.60
    breakout_fvg_min_atr: float = 0.30
    continuation_rejection_wick_ratio: float = 0.50
    continuation_close_third: float = 0.6667
    reversal_zone_proximity_atr: float = 1.0
    reversal_swing_window: int = 3
    move_quality_window: int = 8
    move_quality_body_ratio: float = 0.60
    move_quality_direction_ratio: float = 0.70
    move_quality_max_overlap: float = 0.35
    move_quality_min_er: float = 0.60
    move_quality_min_score: int = 4
    path_consolidation_bars: int = 6
    path_large_wick_ratio: float = 0.50
    path_clean_min_r: float = 1.5
    path_default_target_r: float = 2.5
    confluence_min_score: int = 5
    confluence_zone_tolerance_atr: float = 1.2
    smt_reference_epic: str = "US500"
    smt_target_epic: str = "US100"


@dataclass(frozen=True)
class Stage5Config:
    """Editable parameters for Stage 5 24/7 server execution, logging, and health monitoring."""

    poll_buffer_seconds: int = 8
    heartbeat_interval_hours: int = 6
    send_startup_message: bool = True
    max_consecutive_errors: int = 5
    error_backoff_seconds: int = 30
    log_dir: str = "logs"
    log_max_bytes: int = 5_242_880
    log_backup_count: int = 5
    health_file: str = "data/cache/bot_health.json"


@dataclass(frozen=True)
class AppConfig:
    """Top-level application configuration loaded from config.yaml."""

    environment: str
    timezone: str
    capital: CapitalConfig
    assets: tuple[AssetConfig, ...]
    price_source: str = "bid"
    display_location: DisplayLocation = field(default_factory=lambda: DISPLAY_LOCATIONS["riyadh"])
    trading_day: TradingDayConfig = field(default_factory=TradingDayConfig)
    sessions: SessionsConfig = field(default_factory=SessionsConfig)
    stage2: Stage2Config = field(default_factory=Stage2Config)
    stage3: Stage3Config = field(default_factory=Stage3Config)
    stage4: Stage4Config = field(default_factory=Stage4Config)
    stage5: Stage5Config = field(default_factory=Stage5Config)


@dataclass(frozen=True)
class Secrets:
    """Runtime credentials loaded from .env. All fields are masked in repr."""

    capital_api_key: str
    capital_identifier: str
    capital_password: str
    telegram_bot_token: str
    telegram_chat_id: str

    def __repr__(self) -> str:
        return (
            "Secrets("
            "capital_api_key='***', "
            "capital_identifier='***', "
            "capital_password='***', "
            "telegram_bot_token='***', "
            "telegram_chat_id='***'"
            ")"
        )


def validate_demo_url(rest_base_url: str) -> str:
    """Ensure the Capital.com REST base URL points strictly to the DEMO host."""
    parsed = urlparse(rest_base_url.strip())
    if parsed.scheme.lower() != "https" or (parsed.hostname or "").lower() != DEMO_REST_HOST:
        raise ValueError(
            f"Blocked non-DEMO Capital.com REST URL. Only https://{DEMO_REST_HOST} is allowed."
        )
    return rest_base_url.strip().rstrip("/")


def _parse_sessions_config(raw_sessions: dict | None) -> SessionsConfig:
    defaults = SessionsConfig()
    if not raw_sessions:
        for win in (defaults.asia, defaults.london, defaults.ny_midnight):
            ZoneInfo(win.timezone)
        return defaults

    asia_raw = raw_sessions.get("asia") or {}
    london_raw = raw_sessions.get("london") or {}
    ny_raw = raw_sessions.get("ny_midnight") or {}

    asia = SessionWindowConfig(
        timezone=str(asia_raw.get("timezone", defaults.asia.timezone)).strip(),
        start=str(asia_raw.get("start", defaults.asia.start)).strip(),
        end=str(asia_raw.get("end", defaults.asia.end)).strip(),
    )
    london = SessionWindowConfig(
        timezone=str(london_raw.get("timezone", defaults.london.timezone)).strip(),
        start=str(london_raw.get("start", defaults.london.start)).strip(),
        end=str(london_raw.get("end", defaults.london.end)).strip(),
    )
    ny_time = str(ny_raw.get("time", defaults.ny_midnight.start)).strip()
    ny_midnight = SessionWindowConfig(
        timezone=str(ny_raw.get("timezone", defaults.ny_midnight.timezone)).strip(),
        start=ny_time,
        end=ny_time,
    )

    for win in (asia, london, ny_midnight):
        ZoneInfo(win.timezone)

    return SessionsConfig(asia=asia, london=london, ny_midnight=ny_midnight)


def _parse_trading_day_config(raw_td: dict | None) -> TradingDayConfig:
    defaults = TradingDayConfig()
    if not raw_td:
        ZoneInfo(defaults.timezone)
        return defaults
    tz_name = str(raw_td.get("timezone", defaults.timezone)).strip()
    ZoneInfo(tz_name)
    rollover_time = str(raw_td.get("rollover_time", defaults.rollover_time)).strip()
    parts = rollover_time.split(":")
    if len(parts) != 2 or not (0 <= int(parts[0]) <= 23 and 0 <= int(parts[1]) <= 59):
        raise ValueError(f"trading_day.rollover_time must be HH:MM (got {rollover_time!r}).")
    return TradingDayConfig(timezone=tz_name, rollover_time=f"{int(parts[0]):02d}:{int(parts[1]):02d}")


def _parse_stage2_config(raw_s2: dict | None) -> Stage2Config:
    defaults = Stage2Config()
    if not raw_s2:
        return defaults
    fill_mode = str(raw_s2.get("fvg_fill_mode", defaults.fvg_fill_mode)).strip().lower()
    if fill_mode not in {"full", "touch"}:
        raise ValueError("stage2.fvg_fill_mode must be 'full' or 'touch'.")
    return Stage2Config(
        output_dir=str(raw_s2.get("output_dir", defaults.output_dir)).strip(),
        cache_dir=str(raw_s2.get("cache_dir", defaults.cache_dir)).strip(),
        hourly_history_weeks=int(raw_s2.get("hourly_history_weeks", defaults.hourly_history_weeks)),
        hourly_max_pages=int(raw_s2.get("hourly_max_pages", defaults.hourly_max_pages)),
        hourly_page_delay_sec=float(raw_s2.get("hourly_page_delay_sec", defaults.hourly_page_delay_sec)),
        weekly_max_pages=int(raw_s2.get("weekly_max_pages", defaults.weekly_max_pages)),
        daily_fetch_max=int(raw_s2.get("daily_fetch_max", defaults.daily_fetch_max)),
        daily_visible_candles=int(raw_s2.get("daily_visible_candles", defaults.daily_visible_candles)),
        h1_fetch_max=int(raw_s2.get("h1_fetch_max", defaults.h1_fetch_max)),
        h1_visible_candles=int(raw_s2.get("h1_visible_candles", defaults.h1_visible_candles)),
        weekly_fetch_max=int(raw_s2.get("weekly_fetch_max", defaults.weekly_fetch_max)),
        weekly_visible_candles=int(raw_s2.get("weekly_visible_candles", defaults.weekly_visible_candles)),
        ath_min_years=float(raw_s2.get("ath_min_years", defaults.ath_min_years)),
        atr_period=int(raw_s2.get("atr_period", defaults.atr_period)),
        equal_level_lookback=int(raw_s2.get("equal_level_lookback", defaults.equal_level_lookback)),
        equal_level_swing_window=int(
            raw_s2.get("equal_level_swing_window", defaults.equal_level_swing_window)
        ),
        equal_level_tolerance_atr=float(
            raw_s2.get("equal_level_tolerance_atr", defaults.equal_level_tolerance_atr)
        ),
        fvg_min_size_atr=float(raw_s2.get("fvg_min_size_atr", defaults.fvg_min_size_atr)),
        fvg_fill_mode=fill_mode,
        nearest_zones_each_side=int(
            raw_s2.get("nearest_zones_each_side", defaults.nearest_zones_each_side)
        ),
        chart_width_px=int(raw_s2.get("chart_width_px", defaults.chart_width_px)),
        chart_height_px=int(raw_s2.get("chart_height_px", defaults.chart_height_px)),
        chart_dpi=int(raw_s2.get("chart_dpi", defaults.chart_dpi)),
    )


def _parse_stage3_config(raw_s3: dict | None) -> Stage3Config:
    defaults = Stage3Config()
    if not raw_s3:
        ZoneInfo(defaults.do_not_enter.quiet_window_timezone)
        return defaults

    dne_raw = raw_s3.get("do_not_enter") or {}
    dne_def = defaults.do_not_enter
    quiet_tz = str(dne_raw.get("quiet_window_timezone", dne_def.quiet_window_timezone)).strip()
    ZoneInfo(quiet_tz)

    dne_cfg = DoNotEnterConfig(
        news_before_minutes=int(dne_raw.get("news_before_minutes", dne_def.news_before_minutes)),
        news_after_minutes=int(dne_raw.get("news_after_minutes", dne_def.news_after_minutes)),
        min_efficiency_ratio_1h=float(dne_raw.get("min_efficiency_ratio_1h", dne_def.min_efficiency_ratio_1h)),
        min_tick_volume_ratio=float(dne_raw.get("min_tick_volume_ratio", dne_def.min_tick_volume_ratio)),
        tick_volume_lookback_days=int(dne_raw.get("tick_volume_lookback_days", dne_def.tick_volume_lookback_days)),
        quiet_window_timezone=quiet_tz,
        quiet_window_start=str(dne_raw.get("quiet_window_start", dne_def.quiet_window_start)).strip(),
        quiet_window_end=str(dne_raw.get("quiet_window_end", dne_def.quiet_window_end)).strip(),
        max_adr_used_pct=float(dne_raw.get("max_adr_used_pct", dne_def.max_adr_used_pct)),
        adr_period=int(dne_raw.get("adr_period", dne_def.adr_period)),
        max_spread_multiplier=float(dne_raw.get("max_spread_multiplier", dne_def.max_spread_multiplier)),
        normal_spread_lookback_bars=int(
            dne_raw.get("normal_spread_lookback_bars", dne_def.normal_spread_lookback_bars)
        ),
    )

    feeds_raw = raw_s3.get("news_feeds")
    if isinstance(feeds_raw, list):
        feeds = tuple(
            NewsFeedConfig(
                name=str(item["name"]).strip(),
                url=str(item["url"]).strip(),
                assets=tuple(str(a).strip().upper() for a in item.get("assets", [])),
            )
            for item in feeds_raw
        )
    else:
        feeds = defaults.news_feeds

    currencies_raw = raw_s3.get("calendar_currencies")
    currencies = (
        tuple(str(c).strip().upper() for c in currencies_raw)
        if isinstance(currencies_raw, list) and currencies_raw
        else defaults.calendar_currencies
    )

    return Stage3Config(
        calendar_url=str(raw_s3.get("calendar_url", defaults.calendar_url)).strip(),
        calendar_cache_minutes=int(raw_s3.get("calendar_cache_minutes", defaults.calendar_cache_minutes)),
        calendar_currencies=currencies,
        calendar_min_impact=str(raw_s3.get("calendar_min_impact", defaults.calendar_min_impact)).strip(),
        chart_news_min_impact=str(raw_s3.get("chart_news_min_impact", defaults.chart_news_min_impact)).strip(),
        news_cache_minutes=int(raw_s3.get("news_cache_minutes", defaults.news_cache_minutes)),
        news_max_items_per_asset=int(raw_s3.get("news_max_items_per_asset", defaults.news_max_items_per_asset)),
        news_feeds=feeds,
        do_not_enter=dne_cfg,
    )


def _parse_stage4_config(raw_s4: dict | None) -> Stage4Config:
    defaults = Stage4Config()
    if not raw_s4:
        return defaults
    return Stage4Config(
        output_dir=str(raw_s4.get("output_dir", defaults.output_dir)).strip(),
        cooldown_file=str(raw_s4.get("cooldown_file", defaults.cooldown_file)).strip(),
        cooldown_minutes=int(raw_s4.get("cooldown_minutes", defaults.cooldown_minutes)),
        m5_fetch_max=int(raw_s4.get("m5_fetch_max", defaults.m5_fetch_max)),
        m5_visible_candles=int(raw_s4.get("m5_visible_candles", defaults.m5_visible_candles)),
        m15_fetch_max=int(raw_s4.get("m15_fetch_max", defaults.m15_fetch_max)),
        m1_fetch_max=int(raw_s4.get("m1_fetch_max", defaults.m1_fetch_max)),
        backtest_m5_bars=int(raw_s4.get("backtest_m5_bars", defaults.backtest_m5_bars)),
        atr_period=int(raw_s4.get("atr_period", defaults.atr_period)),
        breakout_consolidation_bars=int(raw_s4.get("breakout_consolidation_bars", defaults.breakout_consolidation_bars)),
        breakout_consolidation_max_atr=float(
            raw_s4.get("breakout_consolidation_max_atr", defaults.breakout_consolidation_max_atr)
        ),
        breakout_impulse_body_atr=float(raw_s4.get("breakout_impulse_body_atr", defaults.breakout_impulse_body_atr)),
        breakout_impulse_body_ratio=float(
            raw_s4.get("breakout_impulse_body_ratio", defaults.breakout_impulse_body_ratio)
        ),
        breakout_fvg_min_atr=float(raw_s4.get("breakout_fvg_min_atr", defaults.breakout_fvg_min_atr)),
        continuation_rejection_wick_ratio=float(
            raw_s4.get("continuation_rejection_wick_ratio", defaults.continuation_rejection_wick_ratio)
        ),
        continuation_close_third=float(raw_s4.get("continuation_close_third", defaults.continuation_close_third)),
        reversal_zone_proximity_atr=float(
            raw_s4.get("reversal_zone_proximity_atr", defaults.reversal_zone_proximity_atr)
        ),
        reversal_swing_window=int(raw_s4.get("reversal_swing_window", defaults.reversal_swing_window)),
        move_quality_window=int(raw_s4.get("move_quality_window", defaults.move_quality_window)),
        move_quality_body_ratio=float(raw_s4.get("move_quality_body_ratio", defaults.move_quality_body_ratio)),
        move_quality_direction_ratio=float(
            raw_s4.get("move_quality_direction_ratio", defaults.move_quality_direction_ratio)
        ),
        move_quality_max_overlap=float(raw_s4.get("move_quality_max_overlap", defaults.move_quality_max_overlap)),
        move_quality_min_er=float(raw_s4.get("move_quality_min_er", defaults.move_quality_min_er)),
        move_quality_min_score=int(raw_s4.get("move_quality_min_score", defaults.move_quality_min_score)),
        path_consolidation_bars=int(raw_s4.get("path_consolidation_bars", defaults.path_consolidation_bars)),
        path_large_wick_ratio=float(raw_s4.get("path_large_wick_ratio", defaults.path_large_wick_ratio)),
        path_clean_min_r=float(raw_s4.get("path_clean_min_r", defaults.path_clean_min_r)),
        path_default_target_r=float(raw_s4.get("path_default_target_r", defaults.path_default_target_r)),
        confluence_min_score=int(raw_s4.get("confluence_min_score", defaults.confluence_min_score)),
        confluence_zone_tolerance_atr=float(
            raw_s4.get("confluence_zone_tolerance_atr", defaults.confluence_zone_tolerance_atr)
        ),
        smt_reference_epic=str(raw_s4.get("smt_reference_epic", defaults.smt_reference_epic)).strip().upper(),
        smt_target_epic=str(raw_s4.get("smt_target_epic", defaults.smt_target_epic)).strip().upper(),
    )


def _parse_stage5_config(raw_s5: dict | None) -> Stage5Config:
    defaults = Stage5Config()
    if not raw_s5:
        return defaults
    return Stage5Config(
        poll_buffer_seconds=max(1, int(raw_s5.get("poll_buffer_seconds", defaults.poll_buffer_seconds))),
        heartbeat_interval_hours=max(0, int(raw_s5.get("heartbeat_interval_hours", defaults.heartbeat_interval_hours))),
        send_startup_message=bool(raw_s5.get("send_startup_message", defaults.send_startup_message)),
        max_consecutive_errors=max(1, int(raw_s5.get("max_consecutive_errors", defaults.max_consecutive_errors))),
        error_backoff_seconds=max(5, int(raw_s5.get("error_backoff_seconds", defaults.error_backoff_seconds))),
        log_dir=str(raw_s5.get("log_dir", defaults.log_dir)).strip(),
        log_max_bytes=max(1024 * 64, int(raw_s5.get("log_max_bytes", defaults.log_max_bytes))),
        log_backup_count=max(1, int(raw_s5.get("log_backup_count", defaults.log_backup_count))),
        health_file=str(raw_s5.get("health_file", defaults.health_file)).strip(),
    )


def load_app_config(config_path: str | Path) -> AppConfig:
    """Load and validate config.yaml, enforcing DEMO environment and valid timezone."""
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")

    with path.open("r", encoding="utf-8") as fh:
        raw = yaml.safe_load(fh) or {}

    env = str(raw.get("environment", "")).strip()
    if env.lower() != "demo":
        raise ValueError("Blocked non-DEMO environment. config.yaml `environment` must be 'demo'.")

    raw_loc = raw.get("display_location")
    if raw_loc is not None and str(raw_loc).strip():
        display_loc = resolve_display_location(str(raw_loc))
        tz_name = display_loc.timezone
    else:
        tz_name = str(raw.get("timezone", "Asia/Riyadh")).strip()
        ZoneInfo(tz_name)
        if tz_name == "Africa/Cairo":
            display_loc = DISPLAY_LOCATIONS["cairo"]
        elif tz_name == "Asia/Riyadh":
            display_loc = DISPLAY_LOCATIONS["riyadh"]
        else:
            display_loc = DisplayLocation(key="custom", timezone=tz_name, label_ar=tz_name, label_en=tz_name)

    price_source = str(raw.get("price_source", "bid")).strip().lower()
    if price_source not in _VALID_PRICE_SOURCES:
        raise ValueError(f"config.yaml `price_source` must be one of {_VALID_PRICE_SOURCES}.")

    cap_raw = raw.get("capital") or {}
    rest_base_url = validate_demo_url(str(cap_raw.get("rest_base_url", "")))
    ws_url_fallback = str(
        cap_raw.get("ws_url_fallback", "wss://api-streaming-capital.backend-capital.com/connect")
    ).strip()
    if not ws_url_fallback.lower().startswith("wss://"):
        raise ValueError("capital.ws_url_fallback must use wss://")

    capital_cfg = CapitalConfig(
        rest_base_url=rest_base_url,
        ws_url_fallback=ws_url_fallback,
        request_timeout_sec=float(cap_raw.get("request_timeout_sec", 15)),
        ws_collect_sec=float(cap_raw.get("ws_collect_sec", 8)),
    )

    assets_raw = raw.get("assets") or []
    if not assets_raw:
        raise ValueError("config.yaml must define at least one asset under `assets`.")

    assets = tuple(
        AssetConfig(
            key=str(item["key"]),
            arabic_name=str(item["arabic_name"]),
            icon=str(item.get("icon", "")),
            epic=str(item["epic"]).strip(),
            decimals=int(item.get("decimals", 2)),
            search_terms=tuple(str(t) for t in item.get("search_terms", [])),
            tradingview_symbol=str(item.get("tradingview_symbol", "")).strip(),
        )
        for item in assets_raw
    )

    trading_day_cfg = _parse_trading_day_config(raw.get("trading_day"))
    sessions_cfg = _parse_sessions_config(raw.get("sessions"))
    stage2_cfg = _parse_stage2_config(raw.get("stage2"))
    stage3_cfg = _parse_stage3_config(raw.get("stage3"))
    stage4_cfg = _parse_stage4_config(raw.get("stage4"))
    stage5_cfg = _parse_stage5_config(raw.get("stage5"))

    return AppConfig(
        environment="demo",
        timezone=tz_name,
        capital=capital_cfg,
        assets=assets,
        price_source=price_source,
        display_location=display_loc,
        trading_day=trading_day_cfg,
        sessions=sessions_cfg,
        stage2=stage2_cfg,
        stage3=stage3_cfg,
        stage4=stage4_cfg,
        stage5=stage5_cfg,
    )


def with_display_location(app_cfg: AppConfig, location: str | None) -> AppConfig:
    """Return a copy of AppConfig with only the display location overridden."""
    if not location:
        return app_cfg
    loc = resolve_display_location(location)
    return replace(app_cfg, display_location=loc, timezone=loc.timezone)


def _is_missing_or_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    lowered = cleaned.lower()
    return any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def load_secrets(env_path: str | Path, require_telegram: bool = True) -> Secrets:
    """Load secrets from .env without printing or logging secret values."""
    path = Path(env_path)
    values = dotenv_values(path) if path.exists() else {}

    required: list[str] = [
        "CAPITAL_API_KEY",
        "CAPITAL_IDENTIFIER",
        "CAPITAL_PASSWORD",
    ]
    if require_telegram:
        required.extend(["TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"])

    missing: list[str] = [
        key for key in required if _is_missing_or_placeholder(values.get(key))
    ]
    if missing:
        missing_list = ", ".join(missing)
        raise ValueError(
            f"Missing required environment variables in {path.name}: {missing_list}"
        )

    return Secrets(
        capital_api_key=str(values.get("CAPITAL_API_KEY", "")).strip(),
        capital_identifier=str(values.get("CAPITAL_IDENTIFIER", "")).strip(),
        capital_password=str(values.get("CAPITAL_PASSWORD", "")).strip(),
        telegram_bot_token=str(values.get("TELEGRAM_BOT_TOKEN", "") or "").strip(),
        telegram_chat_id=str(values.get("TELEGRAM_CHAT_ID", "") or "").strip(),
    )


def format_missing_secrets_help(missing_keys: Iterable[str] | str) -> str:
    """Return a user-friendly Arabic error message without exposing secret values."""
    keys_str = missing_keys if isinstance(missing_keys, str) else ", ".join(missing_keys)
    return (
        "⚠️ ملف الإعدادات السرية (.env) لسه ناقص البيانات المطلوبة:\n"
        f"المتغيرات الناقصة: {keys_str}\n"
        "افتح ملف `.env` جوه فولدر المشروع واكتب بياناتك بنفسك (وما تبعتش أي مفاتيح في الشات)."
    )
