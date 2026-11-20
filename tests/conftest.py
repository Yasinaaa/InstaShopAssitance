import asyncio
import dataclasses
from pathlib import Path

import httpx
import pytest

from app.config import Settings
from app.main import build_bot

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def settings() -> Settings:
    s = Settings()
    return dataclasses.replace(
        s,
        store_name="Тест",
        catalog_csv_path=str(ROOT / "sheet_template" / "catalog_example.csv"),
        sheet_id="",
        google_service_account=None,
        ig_access_token="IG_TOKEN",
        ig_app_secret="secret",
        ig_verify_token="verify",
        gemini_api_key="GEMINI_KEY",
        gemini_model="gemini-3.8-flash",
        gemini_fallback_model="",
        openai_api_key="",
        llm_order="openai,gemini",
        telegram_bot_token="TG_TOKEN",
        telegram_chat_id="111",
        telegram_webhook_secret="tgsecret",
        public_url="",
        debounce_seconds=0,
        reference_images_dir="",
    )


@pytest.fixture
def run():
    def _run(coro):
        return asyncio.run(coro)

    return _run


async def make_bot(settings):
    http = httpx.AsyncClient()
    bot, telegram = build_bot(settings, http)
    return bot, telegram, http
