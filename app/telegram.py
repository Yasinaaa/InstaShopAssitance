"""Уведомления старшему менеджеру в Telegram."""

from __future__ import annotations

import hashlib
import html
import logging
import re

import httpx

from .config import Settings

log = logging.getLogger(__name__)


class TelegramNotifier:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http

    @property
    def enabled(self) -> bool:
        return bool(self.settings.telegram_bot_token and self.settings.telegram_chat_id)

    def _url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/{method}"

    async def call(self, method: str, payload: dict) -> dict:
        if not self.settings.telegram_bot_token:
            log.info("Telegram не настроен, %s: %s", method, payload.get("text", ""))
            return {}
        try:
            r = await self.http.post(self._url(method), json=payload)
            data = r.json()
            if not data.get("ok"):
                log.error("Telegram %s: %s", method, data)
            return data
        except httpx.HTTPError:
            log.exception("Telegram %s не отправлено", method)
            return {}

    async def send(self, text: str, resume_igsid: str | None = None, chat_id: str | None = None) -> None:
        if not (chat_id or self.enabled):
            log.info("Telegram не настроен: %s", text)
            return
        payload = {
            "chat_id": chat_id or self.settings.telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        if resume_igsid:
            payload["reply_markup"] = {
                "inline_keyboard": [[{"text": "🤖 Вернуть Алфию в диалог", "callback_data": f"resume:{resume_igsid}"}]]
            }
        await self.call("sendMessage", payload)

    async def setup_webhook(self) -> None:
        if not (self.settings.telegram_bot_token and self.settings.public_url):
            return
        payload = {
            "url": f"{self.settings.public_url}/webhook/telegram",
            "allowed_updates": ["message", "callback_query"],
        }
        if secret := webhook_secret(self.settings.telegram_webhook_secret):
            payload["secret_token"] = secret
        await self.call("setWebhook", payload)


def webhook_secret(value: str) -> str:
    """Telegram разрешает в секрете только A-Z, a-z, 0-9, _ и - (до 256 символов).

    Если в значении есть другие символы (Render может сгенерировать + / =),
    используем его SHA-256 — так же и при проверке входящих запросов.
    """
    if not value or re.fullmatch(r"[A-Za-z0-9_-]{1,256}", value):
        return value
    return hashlib.sha256(value.encode()).hexdigest()


def esc(text: str) -> str:
    return html.escape(text or "", quote=False)
