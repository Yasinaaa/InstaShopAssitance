"""Instagram API with Instagram Login: разбор вебхуков, отправка сообщений, публикации магазина."""

from __future__ import annotations

import hashlib
import hmac
import logging
import time
from dataclasses import dataclass, field

import httpx

from .catalog import extract_links, link_key
from .config import Settings

log = logging.getLogger(__name__)

GRAPH_INSTAGRAM = "https://graph.instagram.com"  # Instagram login: токен IGAA…
GRAPH_FACEBOOK = "https://graph.facebook.com"  # Unified login и Facebook login: токен EAA…
MAX_TEXT = 1000  # лимит длины одного сообщения в Instagram


# ---------- Входящие события ----------


@dataclass
class SharedMedia:
    kind: str  # post | reel | story_reply | story_mention
    media_id: str = ""
    url: str = ""
    title: str = ""


@dataclass
class IncomingMessage:
    mid: str
    customer_id: str  # IGSID клиента
    business_id: str = ""  # ID аккаунта магазина (entry.id в вебхуке)
    text: str = ""
    images: list[str] = field(default_factory=list)
    audio: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    shared: list[SharedMedia] = field(default_factory=list)
    links: list[str] = field(default_factory=list)
    is_echo: bool = False
    timestamp: int = 0

    @property
    def is_empty(self) -> bool:
        return not (self.text or self.images or self.audio or self.videos or self.shared)


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    if not app_secret:
        log.warning("IG_APP_SECRET не задан — подпись вебхука не проверяется")
        return True
    if not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.removeprefix("sha256="))


def parse_webhook(payload: dict) -> list[IncomingMessage]:
    """Достаёт из вебхука сообщения клиентов и эхо (сообщения, отправленные от имени магазина)."""
    result: list[IncomingMessage] = []
    if payload.get("object") != "instagram":
        return result
    for entry in payload.get("entry", []):
        business_id = str(entry.get("id", ""))
        for event in entry.get("messaging", []):
            msg = event.get("message")
            if not msg or msg.get("is_deleted") or msg.get("is_unsupported"):
                continue
            is_echo = bool(msg.get("is_echo"))
            sender = str(event.get("sender", {}).get("id", ""))
            recipient = str(event.get("recipient", {}).get("id", ""))
            if not is_echo and sender == business_id:
                is_echo = True
            customer = recipient if is_echo else sender
            item = IncomingMessage(
                mid=msg.get("mid", ""),
                customer_id=customer,
                business_id=business_id,
                text=(msg.get("text") or "").strip(),
                is_echo=is_echo,
                timestamp=int(event.get("timestamp") or 0),
            )
            item.links = extract_links(item.text)
            _parse_attachments(msg, item)
            story = (msg.get("reply_to") or {}).get("story")
            if story:
                item.shared.append(
                    SharedMedia("story_reply", media_id=str(story.get("id", "")), url=story.get("url", ""))
                )
            result.append(item)
    return result


def _parse_attachments(msg: dict, item: IncomingMessage) -> None:
    seen_media: set[str] = set()
    for att in msg.get("attachments") or []:
        kind = att.get("type")
        payload = att.get("payload") or {}
        url = payload.get("url", "")
        if kind == "image":
            item.images.append(url)
        elif kind == "audio":
            item.audio.append(url)
        elif kind == "video":
            item.videos.append(url)
        elif kind in ("ig_post", "share", "ig_reel", "reel"):
            media_id = str(payload.get("ig_post_media_id") or payload.get("reel_video_id") or payload.get("id") or "")
            dedupe_key = media_id or url
            if dedupe_key in seen_media:  # в переходный период Meta присылает share и ig_post вместе
                continue
            seen_media.add(dedupe_key)
            item.shared.append(
                SharedMedia(
                    "reel" if "reel" in kind else "post",
                    media_id=media_id,
                    url=url,
                    title=payload.get("title", "") or "",
                )
            )
        elif kind == "story_mention":
            item.shared.append(SharedMedia("story_mention", url=url))


# ---------- Публикации магазина ----------


@dataclass
class MediaInfo:
    media_id: str
    key: str  # post:SHORTCODE или story:ID
    image_url: str
    caption: str = ""


class InstagramClient:
    def __init__(self, settings: Settings, http: httpx.AsyncClient):
        self.settings = settings
        self.http = http
        self.account_id = settings.ig_user_id
        self._media: dict[str, MediaInfo] = {}
        self._media_by_key: dict[str, MediaInfo] = {}
        self._media_loaded: float | None = None
        self._stories_loaded: float | None = None

    @property
    def host(self) -> str:
        if self.settings.graph_host:
            host = self.settings.graph_host.rstrip("/")
            return host if host.startswith("http") else f"https://{host}"
        return GRAPH_FACEBOOK if self.settings.ig_access_token.startswith("EAA") else GRAPH_INSTAGRAM

    @property
    def unified(self) -> bool:
        return "graph.facebook.com" in self.host

    @property
    def base(self) -> str:
        return f"{self.host}/{self.settings.graph_api_version}"

    @property
    def account(self) -> str:
        """Путь аккаунта магазина. С токеном системного пользователя /me — это не аккаунт, нужен ID."""
        return self.account_id or "me"

    def _auth(self) -> dict:
        return {"Authorization": f"Bearer {self.settings.ig_access_token}"}

    def learn_account_id(self, business_id: str) -> None:
        """ID аккаунта магазина приходит в каждом вебхуке — запоминаем, если не знали."""
        if business_id and not self.account_id:
            self.account_id = business_id
            log.info("ID аккаунта Instagram: %s (из вебхука)", business_id)

    async def prepare(self) -> None:
        """При запуске: узнать ID аккаунта (для Unified login) и подписать его на вебхуки сообщений."""
        if not self.unified:
            return
        if self.account_id and not await self.check_account(self.account_id):
            log.warning(
                "IG_USER_ID=%s не похож на аккаунт Instagram (нет доступа или неверный ID) — ищу ID сам",
                self.account_id,
            )
            self.account_id = ""
        if not self.account_id:
            self.account_id = await self._discover_account_id()
        if self.account_id:
            log.info("ID аккаунта Instagram: %s", self.account_id)
            await self.subscribe_webhooks()
        else:
            log.warning(
                "Не удалось узнать ID аккаунта Instagram. Запусти локально python -m scripts.check_instagram "
                "или напиши магазину сообщение — ID придёт в вебхуке."
            )

    async def check_account(self, account_id: str) -> dict | None:
        """Возвращает {id, username}, если по токену доступен такой аккаунт Instagram."""
        try:
            r = await self.http.get(
                f"{self.base}/{account_id}", headers=self._auth(), params={"fields": "id,username"}
            )
        except httpx.HTTPError:
            return None
        data = r.json() if r.status_code == 200 else {}
        return data if data.get("username") else None

    async def token_account_ids(self) -> list[str]:
        """ID аккаунтов Instagram, на которые выдан токен (из debug_token → granular_scopes)."""
        try:
            r = await self.http.get(
                f"{self.base}/debug_token",
                headers=self._auth(),
                params={"input_token": self.settings.ig_access_token},
            )
        except httpx.HTTPError:
            return []
        if r.status_code != 200:
            return []
        ids: list[str] = []
        for scope in r.json().get("data", {}).get("granular_scopes", []):
            if scope.get("scope", "").startswith("instagram"):
                for target in scope.get("target_ids", []):
                    if str(target) not in ids:
                        ids.append(str(target))
        return ids

    async def _discover_account_id(self) -> str:
        for candidate in await self.token_account_ids():
            if account := await self.check_account(candidate):
                log.info("Найден аккаунт Instagram @%s", account["username"])
                return candidate
        attempts = [
            ("me/assigned_instagram_accounts", {"fields": "id,username"}),
            ("me/instagram_accounts", {"fields": "id,username"}),
            ("me/accounts", {"fields": "instagram_business_account{id,username}"}),
        ]
        for path, params in attempts:
            try:
                r = await self.http.get(f"{self.base}/{path}", headers=self._auth(), params=params)
            except httpx.HTTPError:
                continue
            if r.status_code != 200:
                continue
            for item in r.json().get("data", []):
                account = item.get("instagram_business_account") or item
                if account.get("id"):
                    if account.get("username"):
                        log.info("Найден аккаунт Instagram @%s", account["username"])
                    return str(account["id"])
        return ""

    async def subscribe_webhooks(self) -> bool:
        """В Unified login подписка на вебхуки делается для каждого аккаунта отдельно."""
        try:
            r = await self.http.post(
                f"{self.base}/{self.account_id}/subscribed_apps",
                headers=self._auth(),
                params={"subscribed_fields": "messages"},
            )
        except httpx.HTTPError as e:
            log.warning("Подписка на вебхуки не удалась: %s", e)
            return False
        if r.status_code == 200 and r.json().get("success"):
            log.info("Аккаунт Instagram подписан на вебхуки сообщений")
            return True
        log.warning("Подписка на вебхуки: %s %s", r.status_code, r.text[:300])
        return False

    # --- отправка ---

    async def send_text(self, recipient_id: str, text: str) -> list[str]:
        """Отправляет текст (с разбивкой длинных сообщений). Возвращает mid отправленных сообщений."""
        mids = []
        for chunk in split_text(text):
            r = await self.http.post(
                f"{self.base}/{self.account}/messages",
                headers=self._auth(),
                json={"recipient": {"id": recipient_id}, "message": {"text": chunk}},
            )
            if r.status_code != 200:
                log.error("Ошибка отправки в Instagram: %s %s", r.status_code, r.text[:300])
                r.raise_for_status()
            mid = r.json().get("message_id")
            if mid:
                mids.append(mid)
        return mids

    async def sender_action(self, recipient_id: str, action: str) -> None:
        """typing_on / mark_seen — необязательные, ошибки игнорируем."""
        try:
            await self.http.post(
                f"{self.base}/{self.account}/messages",
                headers=self._auth(),
                json={"recipient": {"id": recipient_id}, "sender_action": action},
            )
        except httpx.HTTPError:
            pass

    async def get_profile(self, igsid: str) -> dict:
        try:
            r = await self.http.get(f"{self.base}/{igsid}", headers=self._auth(), params={"fields": "name,username"})
            return r.json() if r.status_code == 200 else {}
        except httpx.HTTPError:
            return {}

    async def download(self, url: str, max_bytes: int = 10_000_000) -> tuple[bytes, str] | None:
        try:
            r = await self.http.get(url, follow_redirects=True, timeout=30)
            if r.status_code != 200 or len(r.content) > max_bytes:
                return None
            return r.content, r.headers.get("content-type", "").split(";")[0]
        except httpx.HTTPError:
            log.warning("Не удалось скачать вложение")
            return None

    # --- публикации и сториз магазина (для сопоставления с каталогом) ---

    async def media_by_id(self, media_id: str) -> MediaInfo | None:
        await self._refresh_media()
        if media_id not in self._media:
            await self._refresh_stories(force=True)
        return self._media.get(media_id)

    async def media_by_key(self, key: str) -> MediaInfo | None:
        await self._refresh_media()
        if key.startswith("story:") and key not in self._media_by_key:
            await self._refresh_stories()
        return self._media_by_key.get(key)

    async def _refresh_media(self, force: bool = False) -> None:
        if not force and self._media_loaded is not None and time.monotonic() - self._media_loaded < 600:
            return
        self._media_loaded = time.monotonic()
        url = f"{self.base}/{self.account}/media"
        params = {"fields": "id,permalink,media_type,media_url,thumbnail_url,caption", "limit": 50}
        for _ in range(4):  # до 200 последних публикаций
            try:
                r = await self.http.get(url, headers=self._auth(), params=params)
                if r.status_code != 200:
                    log.warning("Не удалось получить публикации: %s", r.text[:200])
                    return
            except httpx.HTTPError:
                return
            data = r.json()
            for item in data.get("data", []):
                self._remember(item)
            url = data.get("paging", {}).get("next")
            params = None
            if not url:
                break

    async def _refresh_stories(self, force: bool = False) -> None:
        if not force and self._stories_loaded is not None and time.monotonic() - self._stories_loaded < 120:
            return
        self._stories_loaded = time.monotonic()
        try:
            r = await self.http.get(
                f"{self.base}/{self.account}/stories",
                headers=self._auth(),
                params={"fields": "id,permalink,media_type,media_url,thumbnail_url"},
            )
            if r.status_code == 200:
                for item in r.json().get("data", []):
                    self._remember(item)
        except httpx.HTTPError:
            pass

    def _remember(self, item: dict) -> None:
        key = link_key(item.get("permalink", ""))
        if not key:
            return
        image = item.get("thumbnail_url") if item.get("media_type") == "VIDEO" else item.get("media_url")
        info = MediaInfo(str(item["id"]), key, image or "", item.get("caption") or "")
        self._media[info.media_id] = info
        self._media_by_key[key] = info


def split_text(text: str, limit: int = MAX_TEXT) -> list[str]:
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks, current = [], ""
    for paragraph in text.split("\n"):
        candidate = f"{current}\n{paragraph}" if current else paragraph
        if len(candidate) <= limit:
            current = candidate
            continue
        if current:
            chunks.append(current)
        while len(paragraph) > limit:
            cut = paragraph.rfind(" ", 0, limit)
            cut = cut if cut > 0 else limit
            chunks.append(paragraph[:cut])
            paragraph = paragraph[cut:].lstrip()
        current = paragraph
    if current:
        chunks.append(current)
    return chunks
