"""Stage 1 CLI entrypoint: verify Capital.com DEMO live prices and send one Telegram message."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from market_bot.capital_client import CapitalDemoClient, CapitalDemoError
from market_bot.config import (
    DISPLAY_LOCATIONS,
    AppConfig,
    format_missing_secrets_help,
    load_app_config,
    load_secrets,
    with_display_location,
)
from market_bot.formatting import format_stage1_message
from market_bot.telegram_client import TelegramClient, TelegramClientError


def _configure_utf8_console() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Market Alert Bot — Stage 1 Connection Test (Capital.com DEMO -> Telegram)"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch live prices from Capital.com DEMO and print the message without sending to Telegram.",
    )
    parser.add_argument(
        "--verify-epics",
        action="store_true",
        help="Verify the configured instrument epics against your Capital.com DEMO account.",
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


def _print_epics_report(results: list[dict]) -> None:
    print("\n=== فحص رموز الأدوات (Epics) على Capital.com DEMO ===")
    for item in results:
        asset = item["asset"]
        if item["found"]:
            print(
                f"✅ {asset.icon} {asset.arabic_name} | epic={item['epic']} | "
                f"الاسم={item['instrument_name']} | الحالة={item['market_status']} | "
                f"bid={item['bid']} | offer={item['offer']}"
            )
        else:
            print(f"❌ {asset.icon} {asset.arabic_name} | epic={item['epic']} غير موجود")
            if item["candidates"]:
                print("   بدائل مقترحة في حسابك:")
                for cand in item["candidates"]:
                    print(
                        f"     - {cand['epic']} ({cand['instrumentName']}) [{cand['marketStatus']}]"
                    )


def run_stage1(
    project_root: Path,
    *,
    dry_run: bool = False,
    verify_epics: bool = False,
    location_override: str | None = None,
    config_rel: str = "config.yaml",
    env_rel: str = ".env",
) -> int:
    _configure_utf8_console()

    config_path = Path(config_rel)
    if not config_path.is_absolute():
        config_path = project_root / config_path

    env_path = Path(env_rel)
    if not env_path.is_absolute():
        env_path = project_root / env_path

    try:
        app_cfg: AppConfig = with_display_location(load_app_config(config_path), location_override)
    except Exception as exc:
        print(f"❌ خطأ في ملف الإعدادات config.yaml: {exc}", file=sys.stderr)
        return 1

    require_telegram = not (dry_run or verify_epics)
    try:
        secrets = load_secrets(env_path, require_telegram=require_telegram)
    except ValueError as exc:
        msg = str(exc)
        if ":" in msg:
            missing_part = msg.split(":", 1)[1].strip()
            print(format_missing_secrets_help(missing_part), file=sys.stderr)
        else:
            print(f"❌ {msg}", file=sys.stderr)
        return 1

    try:
        with CapitalDemoClient(app_cfg.capital, secrets) as cap_client:
            if verify_epics:
                results = cap_client.verify_epics(app_cfg.assets)
                _print_epics_report(results)
                return 0 if all(r["found"] for r in results) else 2

            quotes = cap_client.collect_stage1_quotes(app_cfg.assets)
    except CapitalDemoError as exc:
        print(f"❌ خطأ في الاتصال بـ Capital.com DEMO:\n{exc}", file=sys.stderr)
        return 1

    message_html = format_stage1_message(
        quotes,
        tz_name=app_cfg.display_location.timezone,
        display_location=app_cfg.display_location,
    )

    if dry_run:
        print("\n=== معاينة رسالة المرحلة 1 (Dry Run - لم يتم الإرسال لتليجرام) ===\n")
        print(message_html)
        return 0

    try:
        with TelegramClient(
            bot_token=secrets.telegram_bot_token,
            chat_id=secrets.telegram_chat_id,
            timeout_sec=app_cfg.capital.request_timeout_sec,
        ) as tg_client:
            tg_client.send_message(message_html, parse_mode="HTML")
    except TelegramClientError as exc:
        print(f"❌ فشل إرسال رسالة تليجرام:\n{exc}", file=sys.stderr)
        return 1

    print("✅ تم اختبار الاتصال بنجاح وإرسال رسالة الأسعار الحية إلى تليجرام (بيئة DEMO فقط).")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    project_root = Path(__file__).resolve().parents[2]
    return run_stage1(
        project_root,
        dry_run=args.dry_run,
        verify_epics=args.verify_epics,
        location_override=args.location,
        config_rel=args.config,
        env_rel=args.env,
    )


if __name__ == "__main__":
    raise SystemExit(main())
