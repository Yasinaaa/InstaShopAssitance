"""HTTP-сервер: вебхуки Instagram и Telegram."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, Request, Response
from fastapi.responses import HTMLResponse, PlainTextResponse

from .agent import Agent
from .bot import Bot
from .config import ROOT_DIR, Settings, settings as default_settings
from .gemini import GeminiClient
from .llm import LLMRouter, ProviderClient
from .openai_compat import OpenAICompatClient
from .handoff import REASONS, HandoffManager
from .instagram import InstagramClient, parse_webhook, verify_signature
from .matcher import ProductMatcher
from .sheets import CatalogStore, SheetsClient
from .telegram import TelegramNotifier, esc, webhook_secret

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
# httpx пишет в лог полные адреса запросов, а у Telegram токен бота — часть адреса. Не логируем их.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)
log = logging.getLogger("alfiya")


def build_bot(settings: Settings, http: httpx.AsyncClient) -> tuple[Bot, TelegramNotifier]:
    sheets = None
    if settings.sheet_id and settings.google_service_account:
        sheets = SheetsClient(settings.sheet_id, settings.google_service_account, http)
    instagram = InstagramClient(settings, http) if settings.ig_access_token else None
    llm = build_llm(settings, http)
    telegram = TelegramNotifier(settings, http)
    handoff = HandoffManager(settings, telegram, sheets)
    bot = Bot(
        settings,
        Agent(settings, llm, handoff),
        ProductMatcher(settings, llm, instagram),
        CatalogStore(settings, sheets),
        handoff,
        instagram,
    )
    return bot, telegram


def build_llm(settings: Settings, http: httpx.AsyncClient) -> LLMRouter:
    """Провайдеры ИИ в порядке LLM_ORDER; провайдеры без ключа пропускаются."""
    available: dict[str, ProviderClient] = {}
    if settings.openai_api_key:
        available["openai"] = OpenAICompatClient(settings, http)
    if settings.gemini_api_key:
        available["gemini"] = GeminiClient(settings, http)
    order = [name.strip().lower() for name in settings.llm_order.split(",") if name.strip()]
    clients = [available[name] for name in order if name in available]
    clients += [client for name, client in available.items() if name not in order]
    return LLMRouter(clients)


def create_app(settings: Settings = default_settings) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        async with httpx.AsyncClient(timeout=30) as http:
            bot, telegram = build_bot(settings, http)
            app.state.bot, app.state.telegram = bot, telegram
            await bot.handoff.restore()
            await telegram.setup_webhook()
            if bot.instagram:
                await bot.instagram.prepare()
            cleaner = asyncio.create_task(_cleanup_loop(bot))
            log.info("Алфия запущена")
            yield
            cleaner.cancel()

    app = FastAPI(title="Alfiya — Instagram assistant", lifespan=lifespan)

    @app.get("/")
    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    # ---------- Instagram ----------

    @app.get("/webhook/instagram")
    async def verify(request: Request):
        q = request.query_params
        if q.get("hub.mode") == "subscribe" and q.get("hub.verify_token") == settings.ig_verify_token:
            return PlainTextResponse(q.get("hub.challenge", ""))
        return Response(status_code=403)

    @app.post("/webhook/instagram")
    async def instagram_webhook(request: Request):
        body = await request.body()
        if not verify_signature(settings.ig_app_secret, body, request.headers.get("x-hub-signature-256")):
            log.warning("Неверная подпись вебхука Instagram")
            return Response(status_code=401)
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            return Response(status_code=400)
        for msg in parse_webhook(payload):
            await request.app.state.bot.on_message(msg)
        # Meta ждёт быстрый ответ 200, сама обработка идёт в фоне
        return PlainTextResponse("EVENT_RECEIVED")

    # ---------- Telegram (кнопка «Вернуть Алфию» и команды) ----------

    @app.post("/webhook/telegram")
    async def telegram_webhook(request: Request):
        secret = webhook_secret(settings.telegram_webhook_secret)
        if secret and (
            request.headers.get("x-telegram-bot-api-secret-token") != secret
        ):
            return Response(status_code=401)
        update = await request.json()
        await handle_telegram(update, request.app.state.bot, request.app.state.telegram, settings)
        return {"ok": True}

    @app.get("/privacy", response_class=HTMLResponse)
    async def privacy():
        page = (ROOT_DIR / "docs" / "privacy.html").read_text(encoding="utf-8")
        return page.replace("{{STORE_NAME}}", esc(settings.store_name))

    return app


async def handle_telegram(update: dict, bot: Bot, telegram: TelegramNotifier, settings: Settings) -> None:
    owner = str(settings.telegram_chat_id)

    if callback := update.get("callback_query"):
        chat_id = str(callback.get("message", {}).get("chat", {}).get("id", ""))
        data = callback.get("data", "")
        text = "Нет доступа"
        if chat_id == owner and data.startswith("resume:"):
            igsid = data.split(":", 1)[1]
            await bot.handoff.resume(igsid)
            text = "Алфия снова отвечает в этом диалоге"
            await telegram.call(
                "editMessageReplyMarkup",
                {
                    "chat_id": chat_id,
                    "message_id": callback["message"]["message_id"],
                    "reply_markup": {"inline_keyboard": [[{"text": "✅ Алфия вернулась", "callback_data": "noop"}]]},
                },
            )
        elif data == "noop":
            text = "Уже сделано"
        await telegram.call("answerCallbackQuery", {"callback_query_id": callback["id"], "text": text})
        return

    message = update.get("message") or {}
    chat_id = str(message.get("chat", {}).get("id", ""))
    command = (message.get("text") or "").split("@")[0].strip()
    if not chat_id or not command.startswith("/"):
        return
    if command == "/start":
        await telegram.send(
            f"Привет! Я присылаю уведомления от Алфии.\nID этого чата: <code>{esc(chat_id)}</code>\n"
            "Укажи его в переменной TELEGRAM_CHAT_ID.",
            chat_id=chat_id,
        )
    elif command == "/status" and chat_id == owner:
        active = bot.handoff.active()
        if not active:
            await telegram.send("Сейчас все диалоги ведёт Алфия.")
            return
        await telegram.send(f"Диалогов у старшего менеджера: {len(active)}")
        for igsid, pause in active.items():
            conv = bot.conversations.get(igsid)
            name = (conv.profile or {}).get("username", "") if conv else ""
            label = f"@{esc(name)}" if name else f"клиент {esc(igsid)}"
            reason = REASONS.get(pause.reason, pause.reason)
            await telegram.send(
                f"{label} — {esc(reason)}, Алфия молчит до {bot.handoff.until_text(pause)}", resume_igsid=igsid
            )


async def _cleanup_loop(bot: Bot) -> None:
    while True:
        await asyncio.sleep(3600)
        bot.cleanup()


app = create_app()
