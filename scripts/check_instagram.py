"""Проверка доступа к Instagram по токену: какой аккаунт доступен, его ID, подписка на вебхуки.

    python -m scripts.check_instagram              # только посмотреть
    python -m scripts.check_instagram --subscribe  # и подписать аккаунт на вебхуки сообщений

Берёт IG_ACCESS_TOKEN (и IG_USER_ID, если задан) из .env. Сам токен не печатает.
"""

import asyncio
import logging
import sys

import httpx

from app.config import settings
from app.instagram import InstagramClient


def short(response: httpx.Response) -> str:
    try:
        data = response.json()
    except ValueError:
        return response.text[:200]
    if "error" in data:
        return f"ошибка {response.status_code}: {data['error'].get('message', '')[:200]}"
    return str(data)[:400]


async def main() -> None:
    logging.basicConfig(level=logging.WARNING)
    if not settings.ig_access_token:
        raise SystemExit("IG_ACCESS_TOKEN не задан в .env")

    async with httpx.AsyncClient(timeout=30) as http:
        ig = InstagramClient(settings, http)
        kind = "Unified login (системный пользователь)" if ig.unified else "Instagram login"
        print(f"Токен: {settings.ig_access_token[:4]}… → {kind}, сервер {ig.host}\n")

        r = await http.get(f"{ig.base}/me", headers=ig._auth(), params={"fields": "id,name"})
        print("Кто владелец токена (/me):", short(r))

        ids = await ig.token_account_ids()
        print("ID аккаунтов Instagram в правах токена:", ", ".join(ids) or "не найдены")

        candidates = list(ids)
        if settings.ig_user_id and settings.ig_user_id not in candidates:
            candidates.insert(0, settings.ig_user_id)
        found = ""
        for account_id in candidates:
            account = await ig.check_account(account_id)
            mark = f"✅ @{account['username']}" if account else "❌ не аккаунт Instagram или нет доступа"
            note = " (из IG_USER_ID)" if account_id == settings.ig_user_id else ""
            print(f"   {account_id}{note}: {mark}")
            if account and not found:
                found = account_id

        if not found and ig.unified:
            found = await ig._discover_account_id()
            if found:
                print(f"   Найден другим способом: {found}")

        print()
        if not found:
            print("❌ Аккаунт Instagram по этому токену не найден.")
            print("   Проверь, что при генерации маркера выбран аккаунт магазина и разрешения instagram_*.")
            return

        print(f"👉 Впиши в Render: IG_USER_ID={found}")
        if ig.unified:
            r = await http.get(f"{ig.base}/{found}/subscribed_apps", headers=ig._auth())
            print("Текущая подписка на вебхуки:", short(r))
            if "--subscribe" in sys.argv:
                ig.account_id = found
                ok = await ig.subscribe_webhooks()
                print("Подписка на сообщения:", "✅ готово" if ok else "❌ не удалось (подробности выше)")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except httpx.HTTPError as error:
        raise SystemExit(f"Нет связи с Meta: {error}")
