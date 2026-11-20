"""Проверка ключа Gemini: какие модели доступны и какие сейчас отвечают.

    python -m scripts.check_gemini
    python -m scripts.check_gemini gemini-3.6-flash   # проверить конкретные модели

Берёт GEMINI_API_KEY, GEMINI_MODEL и GEMINI_FALLBACK_MODEL из .env и дополнительно
проверяет несколько популярных моделей. Это только проверка — не чат с Алфией.
"""

import sys
import time

import httpx

from app.config import settings

BASE = "https://generativelanguage.googleapis.com/v1beta"
EXTRA_MODELS = ["gemini-3.7-flash", "gemini-3.5-flash", "gemini-flash-latest", "gemini-2.5-flash"]
TIMEOUT = 30

HINTS = {
    503: "модель перегружена — попробуй позже или другую модель",
    429: "исчерпан лимит — подожди минуту (или до завтра, если дневной)",
    404: "такой модели нет — выбери из списка выше",
    400: "проверь название модели и регион",
    403: "ключ не подходит или API не включён",
}


def check(model: str, headers: dict) -> None:
    started = time.monotonic()
    try:
        r = httpx.post(
            f"{BASE}/models/{model}:generateContent",
            headers=headers,
            json={"contents": [{"role": "user", "parts": [{"text": "Скажи одно слово: привет"}]}]},
            timeout=TIMEOUT,
        )
    except httpx.TimeoutException:
        print(f"   ⏳ {model} — не ответила за {TIMEOUT} с (перегружена)")
        return
    except httpx.HTTPError as e:
        print(f"   ❌ {model} — ошибка сети: {e}")
        return

    seconds = time.monotonic() - started
    if r.status_code == 200:
        print(f"   ✅ {model} — отвечает ({seconds:.1f} с)")
        return
    try:
        error = r.json().get("error", {})
        message = f"{error.get('status', '')} {error.get('message', '')}".strip()
    except ValueError:
        message = r.text
    print(f"   ❌ {model} — {r.status_code}: {message[:200]}")
    if hint := HINTS.get(r.status_code):
        print(f"      → {hint}")


def main() -> None:
    key = settings.gemini_api_key
    if not key:
        raise SystemExit("GEMINI_API_KEY не задан в .env")
    headers = {"x-goog-api-key": key}

    try:
        r = httpx.get(f"{BASE}/models", headers=headers, params={"pageSize": 200}, timeout=TIMEOUT)
    except httpx.HTTPError as e:
        raise SystemExit(f"Нет связи с Gemini: {e}")
    if r.status_code != 200:
        raise SystemExit(f"Ключ не работает: {r.status_code} {r.text[:300]}")
    available = [
        m["name"].removeprefix("models/")
        for m in r.json().get("models", [])
        if "generateContent" in m.get("supportedGenerationMethods", [])
    ]
    print("Ключ работает. Моделей с генерацией текста:", len(available))

    if sys.argv[1:]:
        to_test = sys.argv[1:]
    else:
        configured = [settings.gemini_model] + settings.gemini_fallback_model.split(",")
        to_test = []
        for name in configured + EXTRA_MODELS:
            name = name.strip()
            if name and name not in to_test and name in available:
                to_test.append(name)

    print(f"\nПробный запрос (до {TIMEOUT} с на модель, всего до {TIMEOUT * len(to_test) // 60 + 1} мин):")
    for model in to_test:
        check(model, headers)

    print(
        "\nВпиши в .env самую быструю модель с ✅ в GEMINI_MODEL, а ещё 1–2 рабочие — "
        "в GEMINI_FALLBACK_MODEL через запятую."
    )


if __name__ == "__main__":
    main()
