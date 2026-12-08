"""Stage 5: 24/7 server runner with closed-5m scheduling, health tracking, rotating secret-safe logs, and graceful shutdown."""

from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import signal
import sys
import threading
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Iterable

from market_bot.config import (
    DISPLAY_LOCATIONS,
    AppConfig,
    Secrets,
    format_missing_secrets_help,
    load_app_config,
    load_secrets,
    with_display_location,
)
from market_bot.formatting import format_display_time
from market_bot.stage4_signals import run_stage4
from market_bot.telegram_client import TelegramClient, TelegramClientError

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")


class SecretRedactingFilter(logging.Filter):
    """Ensure no API keys, passwords, or Telegram tokens are ever written to logs."""

    def __init__(self, secret_values: Iterable[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secret_values if s and len(s) >= 4)

    def redact(self, text: str) -> str:
        out = _BOT_TOKEN_RE.sub("bot***REDACTED***", text)
        for sec in self._secrets:
            if sec in out:
                out = out.replace(sec, "***REDACTED***")
        return out

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg)
        record.msg = self.redact(msg)
        record.args = None
        return True


class HealthTracker:
    """Writes atomic JSON health status to disk for server/Docker healthchecks."""

    def __init__(self, path: Path) -> None:
        self._path = path

    def write(
        self,
        *,
        status: str,
        started_utc: datetime,
        last_cycle_utc: datetime | None,
        next_cycle_utc: datetime | None,
        cycles_completed: int,
        consecutive_errors: int,
        last_error: str | None = None,
    ) -> None:
        payload = {
            "status": status,
            "environment": "demo",
            "alerts_only": True,
            "started_utc": started_utc.isoformat(),
            "last_cycle_utc": last_cycle_utc.isoformat() if last_cycle_utc else None,
            "next_cycle_utc": next_cycle_utc.isoformat() if next_cycle_utc else None,
            "cycles_completed": cycles_completed,
            "consecutive_errors": consecutive_errors,
            "last_error": last_error,
        }
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)


def seconds_until_next_5m_close(now_utc: datetime, buffer_seconds: int = 8) -> float:
    """Compute exact seconds until the next closed 5m boundary (:00, :05, ..., :55) + buffer_seconds."""
    aware = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=timezone.utc)
    floored_min = (aware.minute // 5) * 5
    current_slot = aware.replace(minute=floored_min, second=0, microsecond=0)
    target = current_slot + timedelta(seconds=buffer_seconds)
    if aware >= target:
        target = current_slot + timedelta(minutes=5, seconds=buffer_seconds)
    return max(0.0, (target - aware).total_seconds())


def _resolve_path(project_root: Path, configured: str) -> Path:
    p = Path(configured)
    return p if p.is_absolute() else (project_root / p)


def _setup_logger(
    log_dir: Path,
    max_bytes: int,
    backup_count: int,
    secrets: Secrets | None,
) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("market_bot.stage5")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    secret_vals: list[str] = []
    if secrets is not None:
        secret_vals.extend(
            [
                secrets.capital_api_key,
                secrets.capital_password,
                secrets.telegram_bot_token,
            ]
        )
    redact_filter = SecretRedactingFilter(secret_vals)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    file_handler = RotatingFileHandler(
        log_dir / "market_bot.log",
        maxBytes=max_bytes,
        backupCount=backup_count,
        encoding="utf-8",
    )
    file_handler.setFormatter(fmt)
    file_handler.addFilter(redact_filter)

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(fmt)
    console_handler.addFilter(redact_filter)

    logger.addHandler(file_handler)
    logger.addHandler(console_handler)
    return logger


def _send_telegram_notice(
    secrets: Secrets,
    app_cfg: AppConfig,
    message_html: str,
    logger: logging.Logger,
) -> None:
    try:
        with TelegramClient(
            bot_token=secrets.telegram_bot_token,
            chat_id=secrets.telegram_chat_id,
            timeout_sec=max(20.0, app_cfg.capital.request_timeout_sec),
        ) as tg:
            tg.send_message(message_html, parse_mode="HTML")
    except TelegramClientError as exc:
        logger.warning("Failed to send Telegram status notice: %s", exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Market Alert Bot — Stage 5 24/7 Server Runner (DEMO / Alerts Only)"
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run exactly one 5m scan cycle and exit (useful for cron / Task Scheduler / verification).",
    )
    parser.add_argument(
        "--no-wait",
        action="store_true",
        help="Run the first scan cycle immediately instead of waiting for the next 5m close boundary.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run scans and log health without sending any Telegram messages.",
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


def run_bot_24x7(
    project_root: Path,
    *,
    once: bool = False,
    no_wait: bool = False,
    dry_run: bool = False,
    asset_selector: str | None = None,
    location_override: str | None = None,
    config_rel: str = "config.yaml",
    env_rel: str = ".env",
) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    config_path = _resolve_path(project_root, config_rel)
    env_path = _resolve_path(project_root, env_rel)

    try:
        app_cfg: AppConfig = with_display_location(load_app_config(config_path), location_override)
    except Exception as exc:
        print(f"❌ خطأ في الإعدادات: {exc}", file=sys.stderr)
        return 1

    try:
        secrets = load_secrets(env_path, require_telegram=not dry_run)
    except ValueError as exc:
        msg = str(exc)
        if ":" in msg:
            print(format_missing_secrets_help(msg.split(":", 1)[1].strip()), file=sys.stderr)
        else:
            print(f"❌ {msg}", file=sys.stderr)
        return 1

    cfg5 = app_cfg.stage5
    logger = _setup_logger(
        _resolve_path(project_root, cfg5.log_dir),
        cfg5.log_max_bytes,
        cfg5.log_backup_count,
        secrets,
    )
    health = HealthTracker(_resolve_path(project_root, cfg5.health_file))

    shutdown_event = threading.Event()

    def _handle_signal(signum: int, _frame: object) -> None:
        logger.info("Received signal %s — shutting down gracefully...", signum)
        shutdown_event.set()

    for sig_name in ("SIGINT", "SIGTERM"):
        sig_obj = getattr(signal, sig_name, None)
        if sig_obj is not None:
            try:
                signal.signal(sig_obj, _handle_signal)
            except (ValueError, OSError):
                pass

    started_utc = datetime.now(timezone.utc)
    last_cycle_utc: datetime | None = None
    last_heartbeat_utc = started_utc
    cycles_completed = 0
    consecutive_errors = 0
    error_notified = False

    loc = app_cfg.display_location
    logger.info(
        "Market Alert Bot 24/7 started (DEMO | Alerts Only | display=%s | poll_buffer=%ss | dry_run=%s)",
        loc.timezone,
        cfg5.poll_buffer_seconds,
        dry_run,
    )

    if not dry_run and not once and cfg5.send_startup_message:
        ts_str = format_display_time(started_utc, loc.timezone)
        epics_str = ", ".join(a.epic for a in app_cfg.assets)
        startup_html = (
            "\u200f🚀 <b>بدأ التشغيل المستمر 24/7 — Market Alert Bot (DEMO)</b>\n"
            f"\u200f📊 الأصول: <code>{html.escape(epics_str)}</code>\n"
            f"\u200f🕒 وقت البدء ({html.escape(loc.phrase_ar)}): <code>{html.escape(ts_str)}</code>\n"
            "\u200f⚙️ الفحص: بعد كل إغلاق شمعة 5m مغلقة | 🔒 <i>تنبيهات فقط</i>"
        )
        _send_telegram_notice(secrets, app_cfg, startup_html, logger)

    first_iteration = True
    while not shutdown_event.is_set():
        now_utc = datetime.now(timezone.utc)
        if not (first_iteration and (no_wait or once)):
            wait_sec = seconds_until_next_5m_close(now_utc, buffer_seconds=cfg5.poll_buffer_seconds)
            next_run_utc = now_utc + timedelta(seconds=wait_sec)
            health.write(
                status="waiting",
                started_utc=started_utc,
                last_cycle_utc=last_cycle_utc,
                next_cycle_utc=next_run_utc,
                cycles_completed=cycles_completed,
                consecutive_errors=consecutive_errors,
            )
            logger.info(
                "Waiting %.1fs until next closed-5m scan at %s (%s)",
                wait_sec,
                format_display_time(next_run_utc, loc.timezone),
                loc.label_en,
            )
            if shutdown_event.wait(timeout=wait_sec):
                break
        first_iteration = False

        cycle_start = datetime.now(timezone.utc)
        health.write(
            status="running",
            started_utc=started_utc,
            last_cycle_utc=last_cycle_utc,
            next_cycle_utc=None,
            cycles_completed=cycles_completed,
            consecutive_errors=consecutive_errors,
        )
        try:
            rc = run_stage4(
                project_root,
                asset_selector=asset_selector,
                dry_run=dry_run,
                backtest=False,
                ignore_cooldown=False,
                location_override=location_override,
                config_rel=config_rel,
                env_rel=env_rel,
            )
            if rc != 0:
                raise RuntimeError(f"Stage 4 scan returned exit code {rc}")

            cycles_completed += 1
            last_cycle_utc = datetime.now(timezone.utc)
            if consecutive_errors > 0:
                logger.info("Recovered after %d consecutive error(s).", consecutive_errors)
            consecutive_errors = 0
            error_notified = False

            # Periodic heartbeat notice
            if (
                not dry_run
                and not once
                and cfg5.heartbeat_interval_hours > 0
                and (last_cycle_utc - last_heartbeat_utc) >= timedelta(hours=cfg5.heartbeat_interval_hours)
            ):
                hb_ts = format_display_time(last_cycle_utc, loc.timezone)
                hb_html = (
                    "\u200f💚 <b>حالة البوت 24/7: يعمل بشكل طبيعي (DEMO)</b>\n"
                    f"\u200f🔄 عدد الدورات المكتملة: <code>{cycles_completed}</code>\n"
                    f"\u200f🕒 التوقيت ({html.escape(loc.phrase_ar)}): <code>{html.escape(hb_ts)}</code>"
                )
                _send_telegram_notice(secrets, app_cfg, hb_html, logger)
                last_heartbeat_utc = last_cycle_utc

            health.write(
                status="ok",
                started_utc=started_utc,
                last_cycle_utc=last_cycle_utc,
                next_cycle_utc=None,
                cycles_completed=cycles_completed,
                consecutive_errors=0,
            )
        except Exception as exc:
            consecutive_errors += 1
            err_text = str(exc)
            logger.error("Cycle error (#%d): %s", consecutive_errors, err_text)
            health.write(
                status="error",
                started_utc=started_utc,
                last_cycle_utc=last_cycle_utc,
                next_cycle_utc=None,
                cycles_completed=cycles_completed,
                consecutive_errors=consecutive_errors,
                last_error=err_text[:300],
            )
            if not dry_run and not error_notified and consecutive_errors >= cfg5.max_consecutive_errors:
                err_html = (
                    "\u200f⚠️ <b>تنبيه صيانة — Market Alert Bot (DEMO)</b>\n"
                    f"\u200f• فشلت <code>{consecutive_errors}</code> دورات متتالية.\n"
                    "\u200f• البوت سيستمر في المحاولة تلقائياً عند عودة الاتصال."
                )
                _send_telegram_notice(secrets, app_cfg, err_html, logger)
                error_notified = True

            if once:
                return 1
            if shutdown_event.wait(timeout=cfg5.error_backoff_seconds):
                break

        if once:
            break

    health.write(
        status="stopped",
        started_utc=started_utc,
        last_cycle_utc=last_cycle_utc,
        next_cycle_utc=None,
        cycles_completed=cycles_completed,
        consecutive_errors=consecutive_errors,
    )
    logger.info("Market Alert Bot stopped cleanly (cycles=%d).", cycles_completed)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_root = Path(__file__).resolve().parents[2]
    return run_bot_24x7(
        project_root,
        once=args.once,
        no_wait=args.no_wait,
        dry_run=args.dry_run,
        asset_selector=args.asset,
        location_override=args.location,
        config_rel=args.config,
        env_rel=args.env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
