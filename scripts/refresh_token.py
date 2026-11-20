"""Продлить долгоживущий токен Instagram ещё на 60 дней.

    python -m scripts.refresh_token

Берёт IG_ACCESS_TOKEN из .env и печатает новый токен — вставь его в Environment на Render.
Токен можно продлевать, если ему больше суток и он ещё не истёк.
"""

import httpx

from app.config import settings


def main() -> None:
    if not settings.ig_access_token:
        raise SystemExit("IG_ACCESS_TOKEN не задан")
    if settings.ig_access_token.startswith("EAA"):
        raise SystemExit("Это токен системного пользователя (Unified login) — он бессрочный, продлевать не нужно.")
    r = httpx.get(
        "https://graph.instagram.com/refresh_access_token",
        params={"grant_type": "ig_refresh_token", "access_token": settings.ig_access_token},
        timeout=30,
    )
    data = r.json()
    if "access_token" not in data:
        raise SystemExit(f"Ошибка: {data}")
    days = int(data.get("expires_in", 0)) // 86400
    print(f"Новый токен (действует ~{days} дн.):\n{data['access_token']}")


if __name__ == "__main__":
    main()
