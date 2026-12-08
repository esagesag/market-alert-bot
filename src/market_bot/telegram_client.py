"""Telegram Bot API client for sending Stage 1 alert messages."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

import httpx

from market_bot.formatting import truncate_html_caption


class TelegramClientError(RuntimeError):
    """Sanitized Telegram error that never leaks the bot token."""


class TelegramClient:
    """Minimal Telegram Bot API client."""

    def __init__(
        self,
        bot_token: str,
        chat_id: str,
        timeout_sec: float = 15.0,
        http_client: httpx.Client | None = None,
    ) -> None:
        self._bot_token = bot_token.strip()
        self._chat_id = chat_id.strip()
        self._timeout_sec = timeout_sec
        self._owns_http = http_client is None
        self._http = http_client or httpx.Client(timeout=timeout_sec)

    def __repr__(self) -> str:
        return "TelegramClient(bot_token='***', chat_id='***')"

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def __enter__(self) -> "TelegramClient":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _sanitize(self, text: str) -> str:
        if self._bot_token:
            return text.replace(self._bot_token, "***")
        return text

    def send_message(self, text: str, parse_mode: str = "HTML") -> dict[str, Any]:
        """Send a single message to the configured Telegram chat."""
        url = f"https://api.telegram.org/bot{self._bot_token}/sendMessage"
        payload = {
            "chat_id": self._chat_id,
            "text": text,
            "parse_mode": parse_mode,
            "disable_web_page_preview": True,
        }
        try:
            response = self._http.post(url, json=payload)
        except httpx.HTTPError as exc:
            raise TelegramClientError(
                f"Failed to reach Telegram API: {self._sanitize(str(exc))}"
            ) from None

        if response.status_code != 200:
            body_preview = self._sanitize(response.text[:300])
            hint = ""
            if response.status_code in (400, 403):
                hint = (
                    " (تأكد إنك فتحت البوت في تليجرام وضغطت /start الأول، "
                    "وإن TELEGRAM_CHAT_ID صحيح)"
                )
            raise TelegramClientError(
                f"Telegram API error (HTTP {response.status_code}): {body_preview}{hint}"
            )

        data = response.json()
        if not data.get("ok"):
            raise TelegramClientError(
                f"Telegram API returned ok=false: {self._sanitize(str(data))}"
            )
        return data

    def send_media_group(
        self,
        image_paths: Sequence[Path],
        caption: str,
        parse_mode: str = "HTML",
    ) -> dict[str, Any]:
        """Send 2..10 images as one Telegram album (`sendMediaGroup`)."""
        paths = [Path(p) for p in image_paths]
        if not (2 <= len(paths) <= 10):
            raise ValueError("Telegram sendMediaGroup requires between 2 and 10 images.")

        safe_caption = truncate_html_caption(caption, 1024)
        media_payload: list[dict[str, Any]] = []
        files: dict[str, tuple[str, bytes, str]] = {}

        for idx, img_path in enumerate(paths):
            if not img_path.exists():
                raise FileNotFoundError(f"Chart image not found: {img_path}")
            attach_key = f"photo_{idx}"
            item: dict[str, Any] = {
                "type": "photo",
                "media": f"attach://{attach_key}",
            }
            if idx == 0 and safe_caption:
                item["caption"] = safe_caption
                item["parse_mode"] = parse_mode
            media_payload.append(item)
            files[attach_key] = (img_path.name, img_path.read_bytes(), "image/png")

        url = f"https://api.telegram.org/bot{self._bot_token}/sendMediaGroup"
        try:
            response = self._http.post(
                url,
                data={
                    "chat_id": self._chat_id,
                    "media": json.dumps(media_payload, ensure_ascii=False),
                },
                files=files,
            )
        except httpx.HTTPError as exc:
            raise TelegramClientError(
                f"Failed to send Telegram album: {self._sanitize(str(exc))}"
            ) from None

        if response.status_code != 200:
            body_preview = self._sanitize(response.text[:300])
            hint = ""
            if response.status_code in (400, 403):
                hint = (
                    " (تأكد إنك فتحت البوت في تليجرام وضغطت /start الأول، "
                    "وإن TELEGRAM_CHAT_ID صحيح)"
                )
            raise TelegramClientError(
                f"Telegram sendMediaGroup error (HTTP {response.status_code}): {body_preview}{hint}"
            )

        data = response.json()
        if not data.get("ok"):
            raise TelegramClientError(
                f"Telegram sendMediaGroup returned ok=false: {self._sanitize(str(data))}"
            )
        return data

    def send_photo(
        self,
        image_path: Path,
        caption: str = "",
        parse_mode: str = "HTML",
    ) -> dict[str, Any]:
        """Send a single PNG chart photo with an optional HTML caption."""
        path = Path(image_path)
        if not path.exists():
            raise FileNotFoundError(f"Chart image not found: {path}")

        safe_caption = truncate_html_caption(caption, 1024) if caption else ""
        form_data: dict[str, str] = {"chat_id": self._chat_id}
        if safe_caption:
            form_data["caption"] = safe_caption
            form_data["parse_mode"] = parse_mode

        url = f"https://api.telegram.org/bot{self._bot_token}/sendPhoto"
        try:
            response = self._http.post(
                url,
                data=form_data,
                files={"photo": (path.name, path.read_bytes(), "image/png")},
            )
        except httpx.HTTPError as exc:
            raise TelegramClientError(
                f"Failed to send Telegram photo: {self._sanitize(str(exc))}"
            ) from None

        if response.status_code != 200:
            body_preview = self._sanitize(response.text[:300])
            hint = ""
            if response.status_code in (400, 403):
                hint = (
                    " (تأكد إنك فتحت البوت في تليجرام وضغطت /start الأول، "
                    "وإن TELEGRAM_CHAT_ID صحيح)"
                )
            raise TelegramClientError(
                f"Telegram sendPhoto error (HTTP {response.status_code}): {body_preview}{hint}"
            )

        data = response.json()
        if not data.get("ok"):
            raise TelegramClientError(
                f"Telegram sendPhoto returned ok=false: {self._sanitize(str(data))}"
            )
        return data
