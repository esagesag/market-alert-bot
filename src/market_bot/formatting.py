"""Arabic Telegram message formatting and display timezone helpers."""

from __future__ import annotations

import html
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Sequence
from zoneinfo import ZoneInfo

from market_bot.config import DISPLAY_LOCATIONS, DisplayLocation

if TYPE_CHECKING:
    from market_bot.calendar_client import EconomicEvent
    from market_bot.capital_client import AssetQuote
    from market_bot.config import AssetConfig
    from market_bot.filters import DoNotEnterResult
    from market_bot.levels import TimeframeAnalysis
    from market_bot.news_client import NewsItem
    from market_bot.signals import SignalAlert


def parse_utc_timestamp(value: str | int | float | None) -> datetime | None:
    """Parse Capital.com UTC timestamp (ISO string or epoch milliseconds) into aware UTC datetime."""
    if value is None:
        return None

    if isinstance(value, (int, float)):
        # Capital.com WebSocket `timestamp` is UTC epoch milliseconds.
        seconds = float(value) / 1000.0 if value > 1e11 else float(value)
        return datetime.fromtimestamp(seconds, tz=timezone.utc)

    text = str(value).strip()
    if not text:
        return None

    if text.isdigit():
        num = int(text)
        seconds = num / 1000.0 if num > 1e11 else float(num)
        return datetime.fromtimestamp(seconds, tz=timezone.utc)

    if text.endswith("Z"):
        text = text[:-1] + "+00:00"

    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def resolve_location_labels(
    tz_name: str = "Asia/Riyadh",
    display_location: DisplayLocation | None = None,
) -> DisplayLocation:
    """Resolve display location metadata from explicit DisplayLocation or IANA timezone name."""
    if display_location is not None:
        return display_location
    for loc in DISPLAY_LOCATIONS.values():
        if loc.timezone == tz_name:
            return loc
    return DisplayLocation(key="custom", timezone=tz_name, label_ar=tz_name, label_en=tz_name)


def format_display_time(dt_utc: datetime | None, tz_name: str = "Asia/Riyadh") -> str:
    """Convert an aware UTC datetime into formatted local display time via ZoneInfo."""
    if dt_utc is None:
        return "غير متاح"
    aware_utc = dt_utc if dt_utc.tzinfo is not None else dt_utc.replace(tzinfo=timezone.utc)
    local_dt = aware_utc.astimezone(ZoneInfo(tz_name))
    return local_dt.strftime("%Y-%m-%d %H:%M:%S")


def format_riyadh_time(dt_utc: datetime | None, tz_name: str = "Asia/Riyadh") -> str:
    """Backwards-compatible alias for `format_display_time`."""
    return format_display_time(dt_utc, tz_name=tz_name)


def format_price(value: float | None, decimals: int = 2) -> str:
    """Format a price with thousands separators and fixed decimals."""
    if value is None:
        return "—"
    return f"{value:,.{decimals}f}"


def format_stage1_message(
    quotes: Sequence["AssetQuote"],
    tz_name: str = "Asia/Riyadh",
    now_utc: datetime | None = None,
    display_location: DisplayLocation | None = None,
) -> str:
    """Build a short Arabic HTML-safe Telegram message with icons for Stage 1."""
    loc = resolve_location_labels(tz_name, display_location)
    current_utc = now_utc or datetime.now(timezone.utc)
    lines: list[str] = [
        "📡 <b>اختبار اتصال Market Alert Bot (DEMO)</b>",
        f"🕒 وقت التقرير ({html.escape(loc.phrase_ar)}): <code>{html.escape(format_display_time(current_utc, loc.timezone))}</code>",
        "",
    ]

    for q in quotes:
        name = html.escape(q.asset.arabic_name)
        icon = html.escape(q.asset.icon)
        epic = html.escape(q.epic)
        bid_str = format_price(q.bid, q.asset.decimals)
        offer_str = format_price(q.offer, q.asset.decimals)
        ts_str = format_display_time(q.timestamp_utc, loc.timezone)

        if q.source == "WS":
            status_badge = "🟢 مباشر (WebSocket)"
        elif q.market_status.upper() != "TRADEABLE":
            status_badge = f"🟡 آخر سعر (REST - {html.escape(q.market_status)})"
        else:
            status_badge = "🟡 آخر سعر (REST)"

        lines.append(f"{icon} <b>{name}</b> (<code>{epic}</code>)")
        lines.append(f"   • الشراء/البيع: <code>{bid_str}</code> / <code>{offer_str}</code>")
        lines.append(f"   • الحالة: {status_badge}")
        lines.append(f"   • التوقيت ({html.escape(loc.phrase_ar)}): <code>{html.escape(ts_str)}</code>")
        lines.append("")

    lines.append("🔒 <i>تنبيهات فقط — بيئة DEMO (بدون تداول)</i>")
    return "\n".join(lines)


def truncate_html_caption(caption: str, limit: int = 1020) -> str:
    """Shorten a Telegram HTML caption without ever leaving a tag or entity half-cut."""
    if len(caption) <= limit:
        return caption
    lines = caption.split("\n")
    # Every line is self-contained HTML; drop whole lines from the end, keeping header and footer.
    while len("\n".join(lines)) > limit and len(lines) > 2:
        del lines[-2]
    result = "\n".join(lines)
    if len(result) <= limit:
        return result
    # Last resort: plain text (tags removed, entities kept intact) so Telegram can always parse it.
    plain = re.sub(r"<[^>]+>", "", caption)
    cut = plain[: limit - 1]
    amp = cut.rfind("&")
    if amp != -1 and ";" not in cut[amp:]:
        cut = cut[:amp]
    return cut + "…"


def format_stage2_caption(
    *,
    asset: "AssetConfig",
    current_bid: float,
    daily_analysis: "TimeframeAnalysis",
    h1_analysis: "TimeframeAnalysis",
    weekly_analysis: "TimeframeAnalysis | None" = None,
    tz_name: str = "Asia/Riyadh",
    now_utc: datetime | None = None,
    display_location: DisplayLocation | None = None,
) -> str:
    """Build a concise, RTL-clean Arabic HTML caption (< 1020 chars) where charts stay #1."""
    loc = resolve_location_labels(tz_name, display_location)
    current_utc = now_utc or datetime.now(timezone.utc)
    local_str = format_display_time(current_utc, loc.timezone)
    bid_str = format_price(current_bid, asset.decimals)

    ath_price: float | None = None
    for src in (weekly_analysis, h1_analysis):
        if src is not None:
            for lv in src.all_levels:
                if lv.code == "ATH":
                    ath_price = lv.price
                    break
        if ath_price is not None:
            break

    if h1_analysis.ath_supported and ath_price is not None:
        ath_line = f"\u200f🏔️ ATH: <code>{format_price(ath_price, asset.decimals)}</code>"
    elif h1_analysis.ath_supported:
        ath_line = "\u200f🏔️ ATH: محسوب"
    else:
        ath_line = f"\u200f🏔️ ATH: غير متاح ({html.escape(h1_analysis.ath_note)})"

    fvg_parts = []
    if weekly_analysis is not None:
        fvg_parts.append(f"W=<b>{len(weekly_analysis.all_unfilled_fvgs)}</b>")
    fvg_parts.append(f"D=<b>{len(daily_analysis.all_unfilled_fvgs)}</b>")
    fvg_parts.append(f"1H=<b>{len(h1_analysis.all_unfilled_fvgs)}</b>")
    htf_in_view = f" | على 1H: <b>{len(h1_analysis.htf_fvgs)}</b> HTF" if h1_analysis.htf_fvgs else ""

    tf_label = "Weekly / Daily / 1H" if weekly_analysis is not None else "Daily / 1H"
    lines = [
        f"\u200f{html.escape(asset.icon)} <b>{html.escape(asset.arabic_name)}</b> (<code>{html.escape(asset.epic)}</code>) — {tf_label} (BID)",
        f"\u200f💵 BID: <code>{bid_str}</code> | 🕒 <code>{html.escape(local_str)}</code> ({html.escape(loc.phrase_ar)})",
        f"\u200f🟩 FVGs متبقية: {' | '.join(fvg_parts)}{htf_in_view}",
        ath_line,
        "\u200f🔒 <i>تنبيهات فقط — DEMO</i>",
    ]
    caption = "\n".join(lines)
    return truncate_html_caption(caption, 1020)


def format_stage3_report(
    *,
    asset_results: Sequence[tuple["AssetConfig", "DoNotEnterResult"]],
    upcoming_events: Sequence["EconomicEvent"],
    headlines: Sequence["NewsItem"],
    tz_name: str = "Asia/Riyadh",
    now_utc: datetime | None = None,
    display_location: DisplayLocation | None = None,
) -> str:
    """Build a short, RTL-safe Arabic Telegram summary for Stage 3 (calendar, news, Do Not Enter)."""
    loc = resolve_location_labels(tz_name, display_location)
    current_utc = now_utc or datetime.now(timezone.utc)
    local_str = format_display_time(current_utc, loc.timezone)

    lines: list[str] = [
        "\u200f🛡️ <b>تقرير فلتر عدم الدخول والأخبار (DEMO)</b>",
        f"\u200f🕒 <code>{html.escape(local_str)}</code> ({html.escape(loc.phrase_ar)})",
        "",
    ]

    for asset, res in asset_results:
        status_txt = "🟢 مسموح" if res.allowed else "🔴 ممنوع الدخول"
        er_s = f"{res.efficiency_ratio_1h:.2f}" if res.efficiency_ratio_1h is not None else "—"
        vol_s = f"{res.tick_volume_ratio * 100:.0f}%" if res.tick_volume_ratio is not None else "—"
        adr_s = f"{res.adr_used_pct:.0f}%" if res.adr_used_pct is not None else "—"
        sp_s = (
            f"{(res.spread / res.normal_spread):.1f}x"
            if (res.spread is not None and res.normal_spread and res.normal_spread > 1e-9)
            else "—"
        )
        lines.append(
            f"\u200f{html.escape(asset.icon)} <b>{html.escape(asset.arabic_name)}</b> (<code>{html.escape(asset.epic)}</code>): {status_txt}"
        )
        lines.append(f"\u200f   • ER: <code>{er_s}</code> | Vol: <code>{vol_s}</code> | ADR: <code>{adr_s}</code> | Spread: <code>{sp_s}</code>")
        if res.blocking_checks:
            reasons = "؛ ".join(html.escape(c.blocked_reason_ar or c.detail) for c in res.blocking_checks)
            lines.append(f"\u200f   • السبب: {reasons}")

    lines.append("")
    if upcoming_events:
        lines.append("\u200f📅 <b>أخبار عالية التأثير (خلال 24 ساعة):</b>")
        for ev in upcoming_events[:5]:
            ev_local = format_display_time(ev.time_utc, loc.timezone)
            lines.append(
                f"\u200f   • <code>{html.escape(ev_local[5:16])}</code> [{html.escape(ev.country)}] {html.escape(ev.title)}"
            )
    else:
        lines.append("\u200f📅 <b>التقويم الاقتصادي:</b> لا توجد أخبار عالية التأثير خلال 24 ساعة.")

    if headlines:
        lines.append("")
        lines.append("\u200f📰 <b>أحدث العناوين:</b>")
        for item in headlines[:4]:
            title_short = item.title if len(item.title) <= 85 else item.title[:82] + "…"
            lines.append(
                f"\u200f   • [{html.escape(item.source)}] {html.escape(title_short)}"
            )

    lines.append("")
    lines.append("\u200f🔒 <i>تنبيهات فقط — DEMO (CFD tick volume، ليس حجم سوق حقيقي)</i>")
    return truncate_html_caption("\n".join(lines), 4000)


def format_stage4_alert_caption(
    *,
    asset: "AssetConfig",
    signal: "SignalAlert",
    tz_name: str = "Asia/Riyadh",
    now_utc: datetime | None = None,
    display_location: DisplayLocation | None = None,
) -> str:
    """Build a short, RTL-clean Arabic HTML caption (< 1020 chars) for a 4-chart Stage 4 alert."""
    loc = resolve_location_labels(tz_name, display_location)
    current_utc = now_utc or signal.time_utc
    local_str = format_display_time(current_utc, loc.timezone)

    type_ar = {
        "BREAKOUT": "اختراق (Breakout)",
        "CONTINUATION": "استمرار (Continuation)",
        "REVERSAL": "انعكاس (Reversal)",
    }.get(signal.signal_type, signal.signal_type)
    dir_icon = "🟢 صعود" if signal.direction == "bullish" else "🔴 هبوط"
    path_ar = "نظيف" if signal.path_quality.is_clean else "مزدحم"

    entry_s = format_price(signal.entry_price, asset.decimals)
    sl_s = format_price(signal.stop_loss, asset.decimals)
    tp_s = format_price(signal.target_price, asset.decimals)
    comp_s = "، ".join(signal.confluence.components) if signal.confluence.components else "—"

    ctx_parts = [f"{signal.context.zone_position}" + (f" ({signal.context.zone_pct:.0f}%)" if signal.context.zone_pct is not None else "")]
    ctx_parts.append(signal.context.killzone)
    if signal.context.adr_used_pct is not None:
        ctx_parts.append(f"ADR {signal.context.adr_used_pct:.0f}%")
    if signal.context.smt_note:
        ctx_parts.append(signal.context.smt_note)
    if signal.context.m1_rejection_note:
        ctx_parts.append(signal.context.m1_rejection_note)

    tv_url = asset.tradingview_url
    lines = [
        f"\u200f{html.escape(asset.icon)} <b>{html.escape(asset.arabic_name)}</b> (<code>{html.escape(asset.epic)}</code>) — {dir_icon} | {html.escape(type_ar)}",
        f"\u200f⭐ التوافق: <b>{signal.confluence.score}/10</b> <i>(تصنيف أولوية وليس نسبة نجاح)</i>",
        f"\u200f   • {html.escape(comp_s)}",
        f"\u200f⚡ جودة الحركة: <b>{signal.move_quality.score}/5</b> | 🛣️ المسار: <b>{path_ar} ({signal.path_quality.first_obstacle_r:.1f}R)</b>",
        f"\u200f🎯 دخول: <code>{entry_s}</code> | وقف: <code>{sl_s}</code> | هدف: <code>{tp_s}</code>",
        f"\u200f🧭 سياق: {html.escape(' · '.join(ctx_parts))}",
        f'\u200f🔗 <a href="{html.escape(tv_url, quote=True)}">فتح {html.escape(asset.epic)} على TradingView (5m)</a>',
        f"\u200f🕒 <code>{html.escape(local_str)}</code> ({html.escape(loc.phrase_ar)}) | 🔒 <i>تنبيهات فقط — DEMO</i>",
    ]
    return truncate_html_caption("\n".join(lines), 1020)
