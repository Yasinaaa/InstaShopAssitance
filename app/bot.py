"""Оркестрация: дубликаты, эхо, пауза после передачи, склейка нескольких сообщений подряд."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field

from .agent import Agent, FALLBACK, detect_lang
from .handoff import HandoffManager
from .instagram import IncomingMessage, InstagramClient, split_text
from .config import Settings
from .matcher import ProductMatcher
from .sheets import CatalogStore

log = logging.getLogger(__name__)


class TTLSet:
    """Множество с ограниченным размером — для защиты от повторной доставки вебхуков."""

    def __init__(self, maxlen: int = 5000):
        self._items: OrderedDict[str, float] = OrderedDict()
        self.maxlen = maxlen

    def add(self, key: str) -> bool:
        """True, если ключ новый."""
        if not key or key in self._items:
            return False
        self._items[key] = time.time()
        while len(self._items) > self.maxlen:
            self._items.popitem(last=False)
        return True

    def __contains__(self, key: str) -> bool:
        return key in self._items


@dataclass
class Conversation:
    history: deque = field(default_factory=deque)
    pending: list[IncomingMessage] = field(default_factory=list)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task | None = None
    recent_bot_texts: deque = field(default_factory=lambda: deque(maxlen=10))
    profile: dict | None = None
    updated: float = field(default_factory=time.time)


class Bot:
    def __init__(
        self,
        settings: Settings,
        agent: Agent,
        matcher: ProductMatcher,
        catalog: CatalogStore,
        handoff: HandoffManager,
        instagram: InstagramClient | None,
    ):
        self.settings = settings
        self.agent = agent
        self.matcher = matcher
        self.catalog = catalog
        self.handoff = handoff
        self.instagram = instagram
        self.conversations: dict[str, Conversation] = {}
        self.seen = TTLSet()
        self.sent_mids = TTLSet()
        self.last_error: str | None = None

    def _conv(self, igsid: str) -> Conversation:
        conv = self.conversations.get(igsid)
        if conv is None:
            conv = self.conversations[igsid] = Conversation()
        conv.updated = time.time()
        return conv

    # ---------- входящие события ----------

    async def on_message(self, msg: IncomingMessage) -> None:
        if msg.mid and not self.seen.add(msg.mid):
            return  # Meta повторно прислала то же событие
        if self.instagram:
            self.instagram.learn_account_id(msg.business_id)
        if msg.is_echo:
            self._on_echo(msg)
            return
        if msg.is_empty or not msg.customer_id:
            return
        if self.handoff.is_paused(msg.customer_id):
            log.info("Диалог %s у менеджера — Алфия молчит", msg.customer_id)
            return
        conv = self._conv(msg.customer_id)
        conv.pending.append(msg)
        if conv.task is None or conv.task.done():
            conv.task = asyncio.create_task(self._process_later(msg.customer_id))

    def _on_echo(self, msg: IncomingMessage) -> None:
        """Эхо — сообщение, отправленное от имени магазина. Если его отправила не Алфия — это человек."""
        if msg.mid in self.sent_mids:
            return
        conv = self.conversations.get(msg.customer_id)
        if conv and msg.text and msg.text.strip() in conv.recent_bot_texts:
            return
        self.handoff.pause_for_human_reply(msg.customer_id)

    async def _process_later(self, igsid: str) -> None:
        # ждём несколько секунд: клиенты часто пишут несколькими сообщениями подряд
        await asyncio.sleep(self.settings.debounce_seconds)
        try:
            await self.process(igsid)
        except Exception:
            log.exception("Ошибка обработки диалога %s", igsid)

    # ---------- обработка ----------

    async def process(self, igsid: str) -> str | None:
        conv = self._conv(igsid)
        async with conv.lock:
            batch, conv.pending = conv.pending, []
            if not batch or self.handoff.is_paused(igsid):
                return None
            if self.instagram:
                await self.instagram.sender_action(igsid, "mark_seen")
                await self.instagram.sender_action(igsid, "typing_on")

            client_text = "\n".join(m.text for m in batch if m.text)
            try:
                catalog = await self.catalog.get()
                parts = []
                for m in batch:
                    resolution = await self.matcher.resolve(m, catalog)
                    if m.text:
                        parts.append(m.text)
                    if resolution.transcript and not client_text:
                        client_text = resolution.transcript
                    parts += [f"[Система: {note}]" for note in resolution.notes]
                user_text = "\n".join(parts)
                if not user_text.strip():
                    return None

                async def get_profile() -> dict:
                    if conv.profile is None:
                        conv.profile = await self.instagram.get_profile(igsid) if self.instagram else {}
                    return conv.profile

                result = await self.agent.run(
                    igsid, list(conv.history), user_text, catalog, get_profile, last_message=client_text
                )
                reply = result.text
            except Exception as error:  # noqa: BLE001 — клиент не должен остаться без ответа
                log.exception("Алфия не смогла ответить: %s", error)
                self.last_error = f"{type(error).__name__}: {error}"
                profile = conv.profile or (await self.instagram.get_profile(igsid) if self.instagram else {})
                await self.handoff.notify_failure(igsid, profile, client_text)
                reply = FALLBACK[detect_lang(client_text)]["error"]
                user_text = client_text

            conv.history.append({"role": "user", "parts": [{"text": user_text}]})
            conv.history.append({"role": "model", "parts": [{"text": reply}]})
            while len(conv.history) > self.settings.history_max_turns * 2:
                conv.history.popleft()

            await self._send(igsid, reply, conv)
            return reply

    async def _send(self, igsid: str, text: str, conv: Conversation) -> None:
        conv.recent_bot_texts.extend(chunk.strip() for chunk in split_text(text))
        if not self.instagram:
            return
        try:
            for mid in await self.instagram.send_text(igsid, text):
                self.sent_mids.add(mid)
        except Exception:
            log.exception("Не удалось отправить ответ клиенту %s", igsid)

    def cleanup(self, max_age_hours: float = 72) -> None:
        limit = time.time() - max_age_hours * 3600
        for igsid in [k for k, c in self.conversations.items() if c.updated < limit and not c.pending]:
            del self.conversations[igsid]
