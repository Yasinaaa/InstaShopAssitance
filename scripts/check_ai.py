"""Проверка ключей ИИ: какие модели сейчас отвечают (Groq и Gemini).

    python -m scripts.check_ai

Берёт ключи и модели из .env. Это только проверка — не чат с Алфией.
"""

import asyncio
import logging
import time

import httpx

from app.config import settings
from app.llm import LLMError, text_part
from app.main import build_llm


async def main() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not settings.openai_api_key:
        print("⚠️  OPENAI_API_KEY (ключ Groq) не найден в .env — Groq пропущен.\n")
    async with httpx.AsyncClient() as http:
        try:
            router = build_llm(settings, http)
        except ValueError as e:
            raise SystemExit(str(e))
        print("Порядок провайдеров (LLM_ORDER):", " → ".join(c.name for c in router.clients), "\n")
        for client in router.clients:
            print(client.name)
            for model in client.models():
                started = time.monotonic()
                try:
                    await client._call(model, [{"role": "user", "parts": [text_part("Скажи одно слово: привет")]}], None, None, False)
                    print(f"   ✅ {model} — отвечает ({time.monotonic() - started:.1f} с)")
                except LLMError as e:
                    print(f"   ❌ {model} — {e}")
                except Exception as e:  # Retryable и сетевые ошибки
                    print(f"   ❌ {model} — {e}")
            print()
        print("Бот пробует модели сверху вниз и отвечает первой, которая сработала.")


if __name__ == "__main__":
    asyncio.run(main())
