"""Передача диалога старшему менеджеру.

Когда диалог передан, Алфия молчит в нём HANDOFF_PAUSE_HOURS часов (или пока менеджер
не нажмёт «Вернуть Алфию» в Telegram). Если менеджер сам ответил клиенту из Instagram,
Алфия тоже замолкает на HUMAN_REPLY_PAUSE_HOURS — чтобы не перебивать живой разговор.
Журнал передач пишется во вкладку «Передачи» Google-таблицы.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from .catalog import Catalog
from .config import Settings
from .sheets import SheetsClient
from .telegram import TelegramNotifier, esc

log = logging.getLogger(__name__)

REASONS = {
    "purchase": "🛍 Покупка",
    "exchange_return": "🔁 Обмен / возврат",
    "delivery": "🚚 Доставка",
    "fitting": "👗 Примерка",
    "other": "💬 Нужен человек",
}
HEADER = ["Дата", "ID клиента", "Ник", "Причина", "Кратко", "Товары", "Статус", "Пауза до"]
STATUS_WAITING = "Ждёт менеджера"
STATUS_RESUMED = "Алфия вернулась"
DATE_FMT = "%Y-%m-%d %H:%M"


@dataclass
class Pause:
    until: float  # unix time
    row: int | None = None
    reason: str = ""


class HandoffManager:
    def __init__(self, settings: Settings, telegram: TelegramNotifier, sheets: SheetsClient | None):
        self.settings = settings
        self.telegram = telegram
        self.sheets = sheets
        self.tz = ZoneInfo(settings.timezone)
        self._pauses: dict[str, Pause] = {}
        self._header_ready = False

    # ---------- состояние ----------

    def is_paused(self, igsid: str) -> bool:
        pause = self._pauses.get(igsid)
        if pause and pause.until > time.time():
            return True
        self._pauses.pop(igsid, None)
        return False

    def active(self) -> dict[str, Pause]:
        now = time.time()
        return {k: v for k, v in self._pauses.items() if v.until > now}

    def pause_for_human_reply(self, igsid: str) -> None:
        until = time.time() + self.settings.human_reply_pause_hours * 3600
        current = self._pauses.get(igsid)
        if current and current.until >= until:
            return
        self._pauses[igsid] = Pause(until, row=current.row if current else None, reason="ответ менеджера")
        log.info("Менеджер ответил сам — Алфия молчит в диалоге %s", igsid)

    async def resume(self, igsid: str) -> bool:
        pause = self._pauses.pop(igsid, None)
        if pause and pause.row and self.sheets:
            try:
                await self.sheets.update_cell(self.settings.handoff_sheet_name, f"G{pause.row}", STATUS_RESUMED)
            except Exception:
                log.exception("Не удалось обновить статус передачи в таблице")
        return pause is not None

    # ---------- передача ----------

    async def handoff(
        self,
        igsid: str,
        profile: dict,
        reason: str,
        summary: str,
        articles: list[str],
        details: str,
        last_message: str,
        catalog: Catalog | None,
    ) -> None:
        reason = reason if reason in REASONS else "other"
        until = time.time() + self.settings.handoff_pause_hours * 3600
        username = profile.get("username", "")
        name = profile.get("name", "")

        products = []
        for article in articles:
            product = catalog.get(article) if catalog else None
            products.append(f"{product.article} «{product.name}»" if product else article)

        row = None
        if self.sheets:
            try:
                await self._ensure_header()
                row = await self.sheets.append_row(
                    self.settings.handoff_sheet_name,
                    [
                        self._fmt(time.time()),
                        f"'{igsid}",  # апостроф — чтобы таблица не превратила ID в число
                        f"@{username}" if username else name,
                        REASONS[reason],
                        summary,
                        ", ".join(products),
                        STATUS_WAITING,
                        self._fmt(until),
                    ],
                )
            except Exception:
                log.exception("Не удалось записать передачу в таблицу")
        self._pauses[igsid] = Pause(until, row=row, reason=reason)

        who = f"@{esc(username)}" if username else "клиент"
        if name:
            who += f" ({esc(name)})"
        lines = [f"<b>{REASONS[reason]}</b> — {who}", "", f"<i>{esc(summary)}</i>"]
        if products:
            lines.append(f"Товары: {esc(', '.join(products))}")
        if details:
            lines.append(f"Детали: {esc(details)}")
        if last_message:
            lines.append(f"Последнее сообщение: «{esc(last_message[:300])}»")
        if username:
            lines.append(f"Профиль: https://instagram.com/{esc(username)}")
        lines += [
            "",
            f"Ответь клиенту в Директе Instagram. Алфия молчит в этом диалоге "
            f"{self.settings.handoff_pause_hours:g} ч или пока ты не вернёшь её кнопкой.",
        ]
        await self.telegram.send("\n".join(lines), resume_igsid=igsid)

    async def notify_failure(self, igsid: str, profile: dict, text: str) -> None:
        """Модель недоступна — просим человека ответить."""
        await self.handoff(
            igsid,
            profile,
            "other",
            "Алфия не смогла ответить (ИИ недоступен или лимит исчерпан). Ответь клиенту вручную.",
            [],
            "",
            text,
            None,
        )

    # ---------- журнал в таблице ----------

    async def _ensure_header(self) -> None:
        if self._header_ready:
            return
        await self.sheets.ensure_sheet(self.settings.handoff_sheet_name)
        values = await self.sheets.get_values(self.settings.handoff_sheet_name, "A1:H1")
        self._header_ready = True
        if not values:
            await self.sheets.append_row(self.settings.handoff_sheet_name, HEADER)

    async def restore(self) -> None:
        """После перезапуска сервера восстанавливаем активные паузы из таблицы."""
        if not self.sheets:
            return
        try:
            rows = await self.sheets.get_values(self.settings.handoff_sheet_name, "A:H")
        except Exception:
            log.warning("Вкладка «%s» недоступна — паузы не восстановлены", self.settings.handoff_sheet_name)
            return
        now = time.time()
        for index, row in enumerate(rows[1:], start=2):
            if len(row) < 8 or row[6] != STATUS_WAITING:
                continue
            until = self._parse(row[7])
            igsid = row[1].lstrip("'")
            if until and until > now and igsid:
                self._pauses[igsid] = Pause(until, row=index, reason=row[3])
        log.info("Восстановлено активных передач: %d", len(self.active()))

    def _fmt(self, ts: float) -> str:
        return datetime.fromtimestamp(ts, self.tz).strftime(DATE_FMT)

    def _parse(self, value: str) -> float | None:
        try:
            return datetime.strptime(value.strip(), DATE_FMT).replace(tzinfo=self.tz).timestamp()
        except ValueError:
            return None

    def until_text(self, pause: Pause) -> str:
        return datetime.fromtimestamp(pause.until, self.tz).strftime("%d.%m %H:%M")

