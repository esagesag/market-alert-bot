"""Headless matplotlib BID candlestick chart renderer with levels and unfilled/partial FVGs."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Sequence
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.patches import Rectangle

from market_bot.candles import Candle
from market_bot.config import AssetConfig, DisplayLocation, Stage2Config
from market_bot.formatting import format_price, resolve_location_labels
from market_bot.levels import MANDATORY_LEVEL_CODES, PriceLevel, TimeframeAnalysis

if TYPE_CHECKING:
    from market_bot.calendar_client import EconomicEvent
    from market_bot.filters import DoNotEnterResult
    from market_bot.signals import SignalAlert

# OLED Obsidian Precision palette (no purple/indigo gradients)
_FIG_BG = "#0B0E11"
_AX_BG = "#11161D"
_GRID_COLOR = "#1E2633"
_SPINE_COLOR = "#263041"
_TEXT_PRIMARY = "#F1F5F9"
_TEXT_MUTED = "#94A3B8"

_BULL_BODY = "#22C55E"
_BULL_WICK = "#16A34A"
_BEAR_BODY = "#EF4444"
_BEAR_WICK = "#DC2626"

_FVG_BULL_FILL = "#10B981"
_FVG_BULL_EDGE = "#34D399"
_FVG_BEAR_FILL = "#F59E0B"
_FVG_BEAR_EDGE = "#FBBF24"

_HTF_FVG_BULL_FILL = "#06B6D4"
_HTF_FVG_BULL_EDGE = "#22D3EE"
_HTF_FVG_BEAR_FILL = "#F97316"
_HTF_FVG_BEAR_EDGE = "#FB923C"

_NEWS_BAND_FILL = "#F43F5E"
_NEWS_BAND_EDGE = "#FB7185"
_NEWS_UPCOMING_FILL = "#EAB308"
_NEWS_UPCOMING_EDGE = "#FACC15"

_EVENT_ABBREV_RULES: tuple[tuple[str, str], ...] = (
    ("non-farm", "NFP"),
    ("nfp", "NFP"),
    ("core pce", "PCE"),
    ("pce", "PCE"),
    ("core cpi", "CPI"),
    ("cpi", "CPI"),
    ("consumer price", "CPI"),
    ("ppi", "PPI"),
    ("fomc", "FOMC"),
    ("federal funds", "FOMC"),
    ("powell", "POWELL"),
    ("fed ", "FED"),
    ("gdp", "GDP"),
    ("retail sales", "RETAIL"),
    ("unemployment", "JOBS"),
    ("jobless", "JOBS"),
    ("jolts", "JOLTS"),
    ("ism", "ISM"),
    ("pmi", "PMI"),
    ("ecb", "ECB"),
    ("boe", "BOE"),
    ("boj", "BOJ"),
    ("treasury", "TREASURY"),
    ("bessent", "TREASURY"),
    ("crude oil", "OIL INV"),
)


def abbreviate_event_title(title: str) -> str:
    """Return an ultra-short chart badge tag for an economic calendar event."""
    low = title.strip().lower()
    for needle, short in _EVENT_ABBREV_RULES:
        if needle in low:
            return short
    words = [w for w in title.strip().split() if w.isalpha() or w.isalnum()]
    if not words:
        return "NEWS"
    tag = " ".join(words[:2])
    return tag[:10].upper()

_LAST_PRICE_COLOR = "#38BDF8"

_LEVEL_COLORS = {
    "day": "#38BDF8",
    "week": "#F59E0B",
    "ath": "#F43F5E",
    "session": "#14B8A6",
    "open": "#E2E8F0",
    "equal": "#FB923C",
}


def _deoverlap_y_positions(
    entries: list[tuple[float, str]],
    y_min: float,
    y_max: float,
    min_gap_ratio: float = 0.048,
) -> list[float]:
    """Spread right-margin tag Y positions minimally so labels never collide."""
    if not entries:
        return []
    span = max(y_max - y_min, 1e-9)
    min_gap = span * min_gap_ratio
    lo = y_min + span * 0.025
    hi = y_max - span * 0.025

    indexed = sorted(enumerate(entries), key=lambda item: item[1][0])
    placed = [0.0] * len(entries)

    prev_y = -float("inf")
    ordered_ys: list[float] = []
    for _, (target_y, _) in indexed:
        y = max(target_y, prev_y + min_gap)
        ordered_ys.append(y)
        prev_y = y

    if ordered_ys and ordered_ys[-1] > hi:
        overflow = ordered_ys[-1] - hi
        ordered_ys = [y - overflow for y in ordered_ys]
        for idx in range(len(ordered_ys) - 2, -1, -1):
            if ordered_ys[idx] > ordered_ys[idx + 1] - min_gap:
                ordered_ys[idx] = ordered_ys[idx + 1] - min_gap

    if ordered_ys and ordered_ys[0] < lo:
        underflow = lo - ordered_ys[0]
        ordered_ys = [min(hi, y + underflow) for y in ordered_ys]

    for pos_idx, (orig_idx, _) in enumerate(indexed):
        placed[orig_idx] = ordered_ys[pos_idx]
    return placed


def candle_axis_label(candle: Candle, timeframe: str, tz: ZoneInfo) -> str:
    """X-axis label: Daily/Weekly use the market trading date; 1H uses display-timezone time."""
    tf = timeframe.strip().lower()
    if tf in {"daily", "weekly"}:
        if candle.label_date is not None:
            return candle.label_date.strftime("%Y-%m-%d")
        return candle.time_utc.astimezone(tz).strftime("%Y-%m-%d")
    return candle.time_utc.astimezone(tz).strftime("%m-%d %H:%M")


def _is_mandatory_level(lv: PriceLevel) -> bool:
    return any(code in MANDATORY_LEVEL_CODES for code in lv.code.split("/"))


def render_timeframe_chart(
    *,
    asset: AssetConfig,
    analysis: TimeframeAnalysis,
    output_path: Path,
    tz_name: str = "Asia/Riyadh",
    display_location: DisplayLocation | None = None,
    stage2_cfg: Stage2Config | None = None,
    now_utc: datetime | None = None,
    calendar_events: Sequence["EconomicEvent"] | None = None,
    news_before_minutes: int = 30,
    news_after_minutes: int = 15,
    filter_result: "DoNotEnterResult | None" = None,
    signal: "SignalAlert | None" = None,
    signal_index_offset: int = 0,
) -> Path:
    """Render a BID candlestick chart PNG with unfilled/partial FVGs and non-overlapping levels."""
    cfg = stage2_cfg or Stage2Config()
    loc = resolve_location_labels(tz_name, display_location)
    candles = analysis.candles
    if not candles:
        raise ValueError("Cannot render chart with zero candles.")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    n = len(candles)
    right_pad = 10
    x_max = n - 1 + right_pad

    fig_w = cfg.chart_width_px / cfg.chart_dpi
    fig_h = cfg.chart_height_px / cfg.chart_dpi

    fig, ax = plt.subplots(figsize=(fig_w, fig_h), dpi=cfg.chart_dpi, facecolor=_FIG_BG)
    ax.set_facecolor(_AX_BG)
    fig.subplots_adjust(left=0.055, right=0.77, top=0.885, bottom=0.12)

    # Determine Y scale from candles + nearby FVGs + ALL mandatory levels (PDH/PDL/WH/WL)
    c_low = min(c.low for c in candles)
    c_high = max(c.high for c in candles)
    c_span = max(c_high - c_low, max(abs(analysis.current_bid) * 0.002, 1e-6))

    y_low_ref = min(c_low, analysis.current_bid)
    y_high_ref = max(c_high, analysis.current_bid)
    near_bound_margin = c_span * 1.5

    for z in analysis.visible_fvgs:
        if z.low >= c_low - near_bound_margin and z.high <= c_high + near_bound_margin:
            y_low_ref = min(y_low_ref, z.low)
            y_high_ref = max(y_high_ref, z.high)

    tf_lower_early = analysis.timeframe.strip().lower()
    offscale_levels: list[PriceLevel] = []
    plottable_levels: list[PriceLevel] = []
    for lv in analysis.visible_levels:
        force_mandatory = _is_mandatory_level(lv) and tf_lower_early != "5m"
        if force_mandatory or (c_low - near_bound_margin) <= lv.price <= (c_high + near_bound_margin):
            plottable_levels.append(lv)
            y_low_ref = min(y_low_ref, lv.price)
            y_high_ref = max(y_high_ref, lv.price)
        else:
            offscale_levels.append(lv)

    if signal is not None and tf_lower_early == "5m":
        y_low_ref = min(y_low_ref, signal.entry_price, signal.stop_loss, signal.target_price)
        y_high_ref = max(y_high_ref, signal.entry_price, signal.stop_loss, signal.target_price)

    pad_y = max((y_high_ref - y_low_ref) * 0.09, c_span * 0.08)
    y_min = y_low_ref - pad_y
    y_max = y_high_ref + pad_y

    ax.set_xlim(-0.8, x_max)
    ax.set_ylim(y_min, y_max)

    # Hairline grid and clean obsidian spines
    ax.grid(True, color=_GRID_COLOR, linestyle="-", linewidth=0.6, alpha=0.75, zorder=0)
    for spine_name in ("top", "left"):
        ax.spines[spine_name].set_visible(False)
    for spine_name in ("bottom", "right"):
        ax.spines[spine_name].set_color(_SPINE_COLOR)
        ax.spines[spine_name].set_linewidth(0.8)

    ax.yaxis.tick_right()
    ax.tick_params(axis="y", colors=_TEXT_MUTED, labelsize=8.3, length=3)
    ax.tick_params(axis="x", colors=_TEXT_MUTED, labelsize=8.0, length=3)

    # 0. Draw nearby higher-timeframe (Daily/Weekly) unfilled FVGs as distinct full-width bands
    htf_label_ys: list[float] = []
    min_htf_gap = (y_max - y_min) * 0.042
    for z in sorted(analysis.htf_fvgs, key=lambda item: (item.low + item.high) / 2.0):
        is_bull = z.direction == "bullish"
        fill_col = _HTF_FVG_BULL_FILL if is_bull else _HTF_FVG_BEAR_FILL
        edge_col = _HTF_FVG_BULL_EDGE if is_bull else _HTF_FVG_BEAR_EDGE
        tf_low = z.timeframe.lower()
        if "month" in tf_low:
            tf_prefix = "M"
        elif "week" in tf_low:
            tf_prefix = "W"
        else:
            tf_prefix = "D"
        star = "*" if z.partially_filled else ""
        tag = f"{tf_prefix}-{'B' if is_bull else 'S'}-FVG{star}"

        x_start = -0.6
        box_w = (n - 1 + 2.2) - x_start
        draw_lo = max(z.low, y_min)
        draw_hi = min(z.high, y_max)
        if draw_hi <= draw_lo:
            continue
        rect = Rectangle(
            (x_start, draw_lo),
            box_w,
            max(draw_hi - draw_lo, (y_max - y_min) * 0.002),
            facecolor=fill_col,
            edgecolor="none",
            alpha=0.10,
            zorder=0.7,
        )
        ax.add_patch(rect)
        if y_min <= z.low <= y_max:
            ax.plot([x_start, x_start + box_w], [z.low, z.low], color=edge_col, linestyle=":", linewidth=0.9, alpha=0.65, zorder=0.8)
        if y_min <= z.high <= y_max:
            ax.plot([x_start, x_start + box_w], [z.high, z.high], color=edge_col, linestyle=":", linewidth=0.9, alpha=0.65, zorder=0.8)

        mid_y = (draw_lo + draw_hi) / 2.0
        for prev_y in htf_label_ys:
            if abs(mid_y - prev_y) < min_htf_gap:
                mid_y = prev_y + min_htf_gap
        if y_min <= mid_y <= y_max:
            htf_label_ys.append(mid_y)
            ax.text(
                0.15,
                mid_y,
                tag,
                color=edge_col,
                fontsize=6.9,
                fontweight="bold",
                va="center",
                ha="left",
                bbox=dict(boxstyle="round,pad=0.14", facecolor=_FIG_BG, edgecolor=edge_col, linewidth=0.55, alpha=0.86),
                zorder=4,
            )

    # 1. Draw remaining unfilled/partially-filled FVG boxes (nearest 3 above + 3 below)
    for z in analysis.visible_fvgs:
        is_bull = z.direction == "bullish"
        fill_col = _FVG_BULL_FILL if is_bull else _FVG_BEAR_FILL
        edge_col = _FVG_BULL_EDGE if is_bull else _FVG_BEAR_EDGE
        tag = ("B-FVG*" if z.partially_filled else "B-FVG") if is_bull else ("S-FVG*" if z.partially_filled else "S-FVG")

        x_start = max(-0.4, float(z.candle_index) - 0.35)
        box_w = (n - 1 + 2.2) - x_start
        rect = Rectangle(
            (x_start, z.low),
            box_w,
            max(z.high - z.low, (y_max - y_min) * 0.002),
            facecolor=fill_col,
            edgecolor=edge_col,
            linewidth=0.8,
            alpha=0.18,
            zorder=1,
        )
        ax.add_patch(rect)
        ax.plot([x_start, x_start + box_w], [z.low, z.low], color=edge_col, linewidth=0.7, alpha=0.55, zorder=1)
        ax.plot([x_start, x_start + box_w], [z.high, z.high], color=edge_col, linewidth=0.7, alpha=0.55, zorder=1)
        mid_y = (z.low + z.high) / 2.0
        if y_min <= mid_y <= y_max:
            ax.text(
                n - 1 + 2.5,
                mid_y,
                tag,
                color=edge_col,
                fontsize=7.0,
                fontweight="bold",
                va="center",
                ha="left",
                bbox=dict(boxstyle="round,pad=0.14", facecolor=_FIG_BG, edgecolor="none", alpha=0.84),
                zorder=4,
            )

    # 2. Draw BID candlesticks
    body_width = 0.62
    min_body = (y_max - y_min) * 0.0018
    for idx, c in enumerate(candles):
        is_up = c.close >= c.open
        body_col = _BULL_BODY if is_up else _BEAR_BODY
        wick_col = _BULL_WICK if is_up else _BEAR_WICK

        ax.plot([idx, idx], [c.low, c.high], color=wick_col, linewidth=1.0, zorder=2)

        body_lo = min(c.open, c.close)
        body_hi = max(c.open, c.close)
        height = max(body_hi - body_lo, min_body)
        rect = Rectangle(
            (idx - body_width / 2.0, body_lo),
            body_width,
            height,
            facecolor=body_col,
            edgecolor=body_col,
            linewidth=0.6,
            zorder=3,
        )
        ax.add_patch(rect)

    # 3. Draw key levels + current BID line with de-overlapped right-side pills past Y-axis ticks
    tag_entries: list[tuple[float, str]] = [(analysis.current_bid, "__BID__")]
    for lv in plottable_levels:
        tag_entries.append((lv.price, lv.code))

    placed_ys = _deoverlap_y_positions(tag_entries, y_min, y_max)
    y_pill_transform = ax.get_yaxis_transform()
    shift_threshold = (y_max - y_min) * 0.008

    # Current BID dotted reference line + pill
    bid_label_y = placed_ys[0]
    ax.axhline(
        analysis.current_bid,
        color=_LAST_PRICE_COLOR,
        linestyle=":",
        linewidth=1.1,
        alpha=0.9,
        zorder=4,
    )
    if abs(bid_label_y - analysis.current_bid) > shift_threshold:
        ax.plot(
            [1.0, 1.072],
            [analysis.current_bid, bid_label_y],
            transform=y_pill_transform,
            color=_LAST_PRICE_COLOR,
            linewidth=0.6,
            alpha=0.55,
            clip_on=False,
            zorder=5,
        )
    ax.text(
        1.078,
        bid_label_y,
        f"BID {format_price(analysis.current_bid, asset.decimals)}",
        transform=y_pill_transform,
        color="#04131E",
        fontsize=7.6,
        fontweight="bold",
        va="center",
        ha="left",
        bbox=dict(boxstyle="round,pad=0.22", facecolor=_LAST_PRICE_COLOR, edgecolor="none"),
        clip_on=False,
        zorder=6,
    )

    for lv_idx, lv in enumerate(plottable_levels, start=1):
        col = _LEVEL_COLORS.get(lv.category, "#CBD5E1")
        ax.axhline(
            lv.price,
            color=col,
            linestyle="--",
            linewidth=0.85,
            alpha=0.72,
            zorder=2,
        )
        label_y = placed_ys[lv_idx]
        if abs(label_y - lv.price) > shift_threshold:
            ax.plot(
                [1.0, 1.072],
                [lv.price, label_y],
                transform=y_pill_transform,
                color=col,
                linewidth=0.6,
                alpha=0.45,
                clip_on=False,
                zorder=4,
            )
        ax.text(
            1.078,
            label_y,
            f"{lv.code} {format_price(lv.price, asset.decimals)}",
            transform=y_pill_transform,
            color=col,
            fontsize=7.1,
            fontweight="bold",
            va="center",
            ha="left",
            bbox=dict(
                boxstyle="round,pad=0.18",
                facecolor=_FIG_BG,
                edgecolor=col,
                linewidth=0.65,
                alpha=0.92,
            ),
            clip_on=False,
            zorder=5,
        )

    # 4. Local display X-axis timestamps (ZoneInfo, DST-aware)
    tz = ZoneInfo(loc.timezone)
    tf_lower = analysis.timeframe.strip().lower()

    # 3b. Draw high-impact news vertical shading (-30m .. +15m) & bottom badges on intraday charts (1H / 5m)
    if calendar_events and tf_lower in {"1h", "5m"}:
        bar_minutes = 60.0 if tf_lower == "1h" else 5.0
        ref_now = now_utc or datetime.now(timezone.utc)
        first_t = candles[0].time_utc
        last_t = candles[-1].time_utc

        # Group events within 1 bar width so simultaneous releases (e.g. CPI + Core CPI) merge cleanly
        plotted_events: list[tuple[float, bool, list["EconomicEvent"]]] = []
        next_far_event: "EconomicEvent | None" = None

        for ev in sorted(calendar_events, key=lambda e: e.time_utc):
            if ev.time_utc < first_t:
                continue
            is_future = ev.time_utc > ref_now
            if ev.time_utc <= last_t:
                # Locate candle index at or immediately before event time
                idx = 0
                for ci, c in enumerate(candles):
                    if c.time_utc <= ev.time_utc:
                        idx = ci
                    else:
                        break
                frac = max(0.0, min(1.0, (ev.time_utc - candles[idx].time_utc).total_seconds() / (bar_minutes * 60.0)))
                x_ev = idx + frac
            else:
                bars_ahead = (ev.time_utc - last_t).total_seconds() / (bar_minutes * 60.0)
                if bars_ahead <= (right_pad - 0.8):
                    x_ev = (n - 1) + bars_ahead
                else:
                    if is_future and next_far_event is None:
                        next_far_event = ev
                    continue

            if plotted_events and abs(x_ev - plotted_events[-1][0]) < 0.8:
                plotted_events[-1][2].append(ev)
            else:
                plotted_events.append((x_ev, is_future, [ev]))

        before_bars = news_before_minutes / bar_minutes
        after_bars = news_after_minutes / bar_minutes
        dot_y = y_min + (y_max - y_min) * 0.028
        txt_y = y_min + (y_max - y_min) * 0.055

        for x_ev, is_future, group in plotted_events:
            is_high = any(e.impact.lower() == "high" for e in group)
            if is_future:
                fill_c = _NEWS_UPCOMING_FILL
                edge_c = _NEWS_UPCOMING_EDGE
                span_alpha = 0.16 if is_high else 0.10
            else:
                fill_c = _NEWS_BAND_FILL if is_high else _HTF_FVG_BEAR_FILL
                edge_c = _NEWS_BAND_EDGE if is_high else _HTF_FVG_BEAR_EDGE
                span_alpha = 0.18 if is_high else 0.12
            x0 = max(-0.7, x_ev - before_bars)
            x1 = min(x_max - 0.1, x_ev + after_bars)
            ax.axvspan(x0, max(x1, x0 + 0.18), facecolor=fill_c, alpha=span_alpha, zorder=0.6)
            ax.scatter([x_ev], [dot_y], s=26, facecolor=_FIG_BG, edgecolor=edge_c, linewidths=1.3, zorder=6)

            primary = group[0]
            abbr = abbreviate_event_title(primary.title)
            extra = f"+{len(group) - 1}" if len(group) > 1 else ""
            if is_future:
                hhmm = primary.time_utc.astimezone(tz).strftime("%H:%M")
                label_txt = f"{abbr}{extra} {hhmm}"
            else:
                label_txt = f"{abbr}{extra}"

            ax.text(
                x_ev,
                txt_y,
                label_txt,
                color=edge_c,
                fontsize=6.5,
                fontweight="bold",
                va="bottom",
                ha="center",
                alpha=0.9,
                zorder=6,
            )

        if next_far_event is not None:
            abbr = abbreviate_event_title(next_far_event.title)
            when_str = next_far_event.time_utc.astimezone(tz).strftime("%m-%d %H:%M")
            ax.text(
                0.012,
                0.028,
                f"Next: {next_far_event.country} {abbr} {when_str}",
                transform=ax.transAxes,
                color=_NEWS_UPCOMING_EDGE,
                fontsize=6.9,
                fontweight="bold",
                va="bottom",
                ha="left",
                bbox=dict(
                    boxstyle="round,pad=0.18",
                    facecolor=_FIG_BG,
                    edgecolor=_NEWS_UPCOMING_EDGE,
                    linewidth=0.65,
                    alpha=0.88,
                ),
                zorder=6,
            )

    # 3c. Stage 4 Signal Overlays & Top-Right Badge on 5m charts
    if signal is not None and tf_lower == "5m":
        is_bull = signal.direction == "bullish"
        sig_col = _BULL_BODY if is_bull else _BEAR_BODY
        path_fill = "#10B981" if signal.path_quality.is_clean else "#F59E0B"

        # Consolidation box (Signal A: Breakout)
        if signal.consolidation_box is not None:
            b_start, b_end, b_lo, b_hi = signal.consolidation_box
            x0 = max(-0.4, b_start - signal_index_offset - 0.35)
            x1 = min(n - 1 + 0.35, b_end - signal_index_offset + 0.35)
            if x1 > x0:
                ax.add_patch(
                    Rectangle(
                        (x0, b_lo),
                        x1 - x0,
                        max(b_hi - b_lo, (y_max - y_min) * 0.002),
                        facecolor="#64748B",
                        edgecolor="#94A3B8",
                        linestyle="--",
                        linewidth=0.9,
                        alpha=0.14,
                        zorder=1.8,
                    )
                )
                ax.text(
                    x0 + 0.3,
                    b_hi,
                    "CONSOL",
                    color="#CBD5E1",
                    fontsize=6.8,
                    fontweight="bold",
                    va="bottom",
                    ha="left",
                    zorder=5,
                )

        # Liquidity sweep marker & MSS line (Signal C: Reversal)
        if signal.sweep_point is not None:
            sw_idx, sw_price = signal.sweep_point
            sw_x = sw_idx - signal_index_offset
            if 0 <= sw_x < n:
                marker = "v" if not is_bull else "^"
                ax.scatter([sw_x], [sw_price], color="#FACC15", s=46, marker=marker, zorder=6)
                ax.text(
                    sw_x - 0.6,
                    sw_price,
                    "SWEEP",
                    color="#FACC15",
                    fontsize=7.0,
                    fontweight="bold",
                    va="bottom" if not is_bull else "top",
                    ha="right",
                    zorder=6,
                )

        if signal.mss_level is not None:
            mss_x0 = max(0, n - 18)
            ax.plot(
                [mss_x0, n - 1 + 1.5],
                [signal.mss_level, signal.mss_level],
                color="#38BDF8",
                linestyle="--",
                linewidth=1.0,
                alpha=0.9,
                zorder=5,
            )
            ax.text(
                mss_x0,
                signal.mss_level,
                "MSS ",
                color="#38BDF8",
                fontsize=7.0,
                fontweight="bold",
                va="center",
                ha="right",
                zorder=6,
            )

        # Entry -> Target path shading + Entry / SL / TP reference lines
        x_sig0 = max(0, n - 5)
        x_sig1 = n - 1 + right_pad - 0.5
        path_lo = min(signal.entry_price, signal.target_price)
        path_hi = max(signal.entry_price, signal.target_price)
        ax.add_patch(
            Rectangle(
                (x_sig0, path_lo),
                x_sig1 - x_sig0,
                max(path_hi - path_lo, (y_max - y_min) * 0.002),
                facecolor=path_fill,
                edgecolor="none",
                alpha=0.10,
                zorder=1.6,
            )
        )
        for lvl_price, lvl_col, lvl_tag in (
            (signal.entry_price, "#38BDF8", f"ENTRY {format_price(signal.entry_price, asset.decimals)}"),
            (signal.stop_loss, "#F43F5E", f"SL {format_price(signal.stop_loss, asset.decimals)}"),
            (signal.target_price, "#22C55E", f"TP {format_price(signal.target_price, asset.decimals)}"),
        ):
            ax.plot(
                [x_sig0, x_sig1],
                [lvl_price, lvl_price],
                color=lvl_col,
                linestyle="-" if lvl_tag.startswith("ENTRY") else ":",
                linewidth=1.05,
                alpha=0.92,
                zorder=5.2,
            )
            ax.text(
                x_sig0 + 0.25,
                lvl_price,
                lvl_tag,
                color=lvl_col,
                fontsize=6.9,
                fontweight="bold",
                va="bottom",
                ha="left",
                bbox=dict(boxstyle="round,pad=0.14", facecolor=_FIG_BG, edgecolor="none", alpha=0.80),
                zorder=6,
            )

        dir_tag = "LONG" if is_bull else "SHORT"
        path_tag = f"{'Clean' if signal.path_quality.is_clean else 'Crowded'} {signal.path_quality.first_obstacle_r:.1f}R"
        sig_badge = (
            f"{signal.signal_type} {dir_tag}  |  Score {signal.confluence.score}/10  |  "
            f"Move {signal.move_quality.score}/5  |  {path_tag}"
        )
        ax.text(
            0.012,
            0.972,
            sig_badge,
            transform=ax.transAxes,
            color=sig_col,
            fontsize=8.4,
            fontweight="bold",
            va="top",
            ha="left",
            bbox=dict(
                boxstyle="round,pad=0.30",
                facecolor=_FIG_BG,
                edgecolor=sig_col,
                linewidth=1.0,
                alpha=0.94,
            ),
            zorder=7,
        )
    # 3d. Compact Filter Status Badge (OK / NO ENTRY) directly on the chart
    elif filter_result is not None and tf_lower in {"1h", "5m"}:
        if filter_result.allowed:
            badge_col = "#22C55E"
            parts = []
            if filter_result.efficiency_ratio_1h is not None:
                parts.append(f"ER {filter_result.efficiency_ratio_1h:.2f}")
            if filter_result.adr_used_pct is not None:
                parts.append(f"ADR {filter_result.adr_used_pct:.0f}%")
            badge_txt = "ENTRY OK" + (f"  |  {' · '.join(parts)}" if parts else "")
        else:
            badge_col = _NEWS_BAND_EDGE
            short_codes = {
                "high_impact_news": "NEWS",
                "efficiency_ratio_1h": f"ER {filter_result.efficiency_ratio_1h:.2f}" if filter_result.efficiency_ratio_1h is not None else "LOW ER",
                "tick_volume_same_hour": f"VOL {filter_result.tick_volume_ratio * 100:.0f}%" if filter_result.tick_volume_ratio is not None else "LOW VOL",
                "riyadh_quiet_window": "QUIET HRS",
                "adr_used": f"ADR {filter_result.adr_used_pct:.0f}%" if filter_result.adr_used_pct is not None else "ADR>=90%",
                "spread_spike": "SPREAD>2x",
            }
            reasons = " · ".join(short_codes.get(c.rule_id, c.rule_id) for c in filter_result.blocking_checks)
            badge_txt = f"NO ENTRY  |  {reasons}"

        fig.text(
            0.985,
            0.952,
            badge_txt,
            color=badge_col,
            fontsize=8.2,
            fontweight="bold",
            va="top",
            ha="right",
            bbox=dict(
                boxstyle="round,pad=0.28",
                facecolor=_FIG_BG,
                edgecolor=badge_col,
                linewidth=0.95,
                alpha=0.95,
            ),
            zorder=7,
        )

    tick_count = min(8, n)
    if tick_count >= 2:
        step = max(1, (n - 1) // (tick_count - 1))
        tick_indices = list(range(0, n, step))
        if (n - 1) not in tick_indices and (n - 1 - tick_indices[-1]) > max(2, step // 2):
            tick_indices.append(n - 1)
    else:
        tick_indices = [0]

    tick_labels = [candle_axis_label(candles[i], analysis.timeframe, tz) for i in tick_indices]
    ax.set_xticks(tick_indices)
    ax.set_xticklabels(tick_labels)
    if tf_lower in {"weekly", "daily"}:
        x_caption = f"Trading date (market rollover)  |  display: {loc.label_en} ({loc.timezone})"
    else:
        x_caption = f"Time ({loc.label_en} — {loc.timezone})"
    ax.set_xlabel(x_caption, color=_TEXT_MUTED, fontsize=7.8, labelpad=6)

    # 5. Header & compact status subtitle
    report_utc = now_utc or datetime.now(timezone.utc)
    local_report_dt = report_utc.astimezone(tz)
    tz_abbr = local_report_dt.tzname() or loc.timezone
    local_str = local_report_dt.strftime("%Y-%m-%d %H:%M:%S")
    if tf_lower == "weekly":
        tf_title = "Weekly"
    elif tf_lower == "daily":
        tf_title = "Daily"
    elif tf_lower == "5m":
        tf_title = "5m"
    else:
        tf_title = "1H"
    last_bid_str = format_price(analysis.current_bid, asset.decimals)

    fig.text(
        0.055,
        0.952,
        f"{asset.epic}  |  {tf_title} (BID)  |  Last BID: {last_bid_str}  |  {loc.label_en} ({tz_abbr}): {local_str}",
        color=_TEXT_PRIMARY,
        fontsize=12.0,
        fontweight="bold",
        ha="left",
        va="top",
    )

    ath_summary = "ATH: active" if analysis.ath_supported else f"ATH: omitted ({analysis.ath_note})"
    offscale_note = ""
    if offscale_levels:
        off_parts = [f"{lv.code}={format_price(lv.price, asset.decimals)}" for lv in offscale_levels[:3]]
        offscale_note = "  |  Far levels: " + ", ".join(off_parts)

    htf_note = f"  |  HTF FVGs: {len(analysis.htf_fvgs)}" if analysis.htf_fvgs else ""
    fig.text(
        0.055,
        0.916,
        (
            f"Unfilled FVGs: {len(analysis.all_unfilled_fvgs)} "
            f"(shown {len(analysis.visible_fvgs)}){htf_note}  |  "
            f"{ath_summary}{offscale_note}  |  Capital.com DEMO (Alerts Only)"
        ),
        color=_TEXT_MUTED,
        fontsize=8.3,
        ha="left",
        va="top",
    )

    fig.savefig(output_path, dpi=cfg.chart_dpi, facecolor=_FIG_BG)
    plt.close(fig)
    return output_path


def render_combined_h1_m5_chart(
    *,
    asset: AssetConfig,
    h1_analysis: TimeframeAnalysis,
    m5_analysis: TimeframeAnalysis,
    output_path: Path,
    tz_name: str = "Asia/Riyadh",
    display_location: DisplayLocation | None = None,
    stage2_cfg: Stage2Config | None = None,
    now_utc: datetime | None = None,
    calendar_events: Sequence["EconomicEvent"] | None = None,
    news_before_minutes: int = 30,
    news_after_minutes: int = 15,
    filter_result: "DoNotEnterResult | None" = None,
    signal: "SignalAlert | None" = None,
    signal_index_offset: int = 0,
) -> Path:
    """Render a single wide side-by-side PNG: 1H (left) + 5m (right) with nearby M/W/D HTF zones overlaid."""
    import tempfile
    import numpy as np
    from matplotlib import image as mpimg

    cfg = stage2_cfg or Stage2Config()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_h1 = Path(tmp_dir) / "panel_1h.png"
        tmp_m5 = Path(tmp_dir) / "panel_5m.png"

        render_timeframe_chart(
            asset=asset,
            analysis=h1_analysis,
            output_path=tmp_h1,
            tz_name=tz_name,
            display_location=display_location,
            stage2_cfg=cfg,
            now_utc=now_utc,
            calendar_events=calendar_events,
            news_before_minutes=news_before_minutes,
            news_after_minutes=news_after_minutes,
            filter_result=filter_result,
        )
        render_timeframe_chart(
            asset=asset,
            analysis=m5_analysis,
            output_path=tmp_m5,
            tz_name=tz_name,
            display_location=display_location,
            stage2_cfg=cfg,
            now_utc=now_utc,
            calendar_events=calendar_events,
            news_before_minutes=news_before_minutes,
            news_after_minutes=news_after_minutes,
            filter_result=filter_result,
            signal=signal,
            signal_index_offset=signal_index_offset,
        )

        img_h1 = mpimg.imread(tmp_h1)
        img_m5 = mpimg.imread(tmp_m5)

    h = min(img_h1.shape[0], img_m5.shape[0])
    img_h1 = img_h1[:h]
    img_m5 = img_m5[:h]
    channels = img_h1.shape[2]

    # 4px crisp hairline divider (#263041) between 1H (left) and 5m (right)
    divider = np.zeros((h, 4, channels), dtype=img_h1.dtype)
    divider[:, :, 0] = 0x26 / 255.0
    divider[:, :, 1] = 0x30 / 255.0
    divider[:, :, 2] = 0x41 / 255.0
    if channels == 4:
        divider[:, :, 3] = 1.0

    combined = np.concatenate([img_h1, divider, img_m5], axis=1)
    mpimg.imsave(output_path, combined)
    return output_path
