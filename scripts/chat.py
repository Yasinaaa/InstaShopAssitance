"""Локальный чат с Алфией в терминале — без Instagram и без хостинга.

Нужен ключ ИИ (OPENAI_API_KEY для Groq и/или GEMINI_API_KEY) и каталог (CATALOG_CSV_PATH или Google-таблица).

    python -m scripts.chat
    python -m scripts.chat --csv sheet_template/catalog_example.csv

Команды в чате:
    /img путь/к/скриншоту.jpg  — прислать картинку (нужна REFERENCE_IMAGES_DIR с фото <артикул>.jpg)
    /resume                    — вернуть Алфию после передачи менеджеру
    /reset                     — начать диалог заново
    /prompt                    — показать системный промпт
    /quit                      — выход
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from pathlib import Path

import httpx

from app.config import settings
from app.instagram import IncomingMessage
from app.main import build_bot

CUSTOMER = "local-test-customer"


async def main() -> None:
    parser = argparse.ArgumentParser(description="Локальный чат с Алфией")
    parser.add_argument("--csv", help="CSV с каталогом вместо Google-таблицы")
    parser.add_argument("--images", help="Папка с эталонными фото <артикул>.jpg")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args()
    if args.csv:
        settings.catalog_csv_path = args.csv
    if args.images:
        settings.reference_images_dir = args.images
    settings.debounce_seconds = 0
    settings.ig_access_token = ""  # Instagram в локальном чате не используется
    logging.getLogger().setLevel(logging.INFO if args.debug else logging.WARNING)
    logging.getLogger("app.llm").setLevel(logging.INFO if args.debug else logging.ERROR)
    logging.getLogger("httpx").setLevel(logging.INFO if args.debug else logging.WARNING)
    for name in ("app.bot", "app.sheets"):
        logging.getLogger(name).setLevel(logging.INFO if args.debug else logging.CRITICAL)

    if not (settings.gemini_api_key or settings.openai_api_key):
        raise SystemExit("Укажи в .env OPENAI_API_KEY (Groq) или GEMINI_API_KEY")

    async with httpx.AsyncClient(timeout=60) as http:
        bot, _ = build_bot(settings, http)
        try:
            catalog = await bot.catalog.get()
        except Exception as error:  # noqa: BLE001
            raise SystemExit(f"\n❌ {error}") from None
        print(f"Каталог: {len(catalog.products)} товаров. ИИ: {' → '.join(bot.agent.llm.models())}")
        print("Пиши как покупательница. /quit — выход.\n")

        while True:
            try:
                line = (await asyncio.to_thread(input, "Ты: ")).strip()
            except (EOFError, KeyboardInterrupt):
                break
            if not line:
                continue
            if line == "/quit":
                break
            if line == "/reset":
                bot.conversations.pop(CUSTOMER, None)
                await bot.handoff.resume(CUSTOMER)
                print("— диалог сброшен —\n")
                continue
            if line == "/resume":
                await bot.handoff.resume(CUSTOMER)
                print("— Алфия снова в диалоге —\n")
                continue
            if line == "/prompt":
                print(bot.agent.system_prompt(catalog), "\n")
                continue

            if bot.handoff.is_paused(CUSTOMER):
                print("(диалог у старшего менеджера — Алфия молчит; /resume чтобы вернуть)\n")
                continue

            msg = IncomingMessage(mid="", customer_id=CUSTOMER, text=line)
            if line.startswith("/img "):
                path = Path(line[5:].strip().strip("'\""))
                if not path.exists():
                    print("Файл не найден\n")
                    continue
                res = await bot.matcher.match_image(path.read_bytes(), catalog, "скриншот")
                msg.text = "\n".join(f"[Система: {n}]" for n in res.notes)
                print(f"  (распознавание: {'; '.join(res.notes)})")

            conv = bot._conv(CUSTOMER)
            conv.pending.append(msg)
            bot.last_error = None
            reply = await bot.process(CUSTOMER)
            print(f"Алфия: {reply}\n")
            if bot.last_error:
                print(f"  ❌ Причина ошибки: {bot.last_error}\n")
            if bot.handoff.is_paused(CUSTOMER):
                print("  (диалог передан старшему менеджеру — смотри уведомление в Telegram или лог выше)\n")


if __name__ == "__main__":
    asyncio.run(main())
