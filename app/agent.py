"""Агент «Алфия»: собирает контекст, вызывает модель ИИ и выполняет инструменты."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Awaitable, Callable
from zoneinfo import ZoneInfo

from .catalog import Catalog
from .config import PROMPTS_DIR, Settings
from .llm import ProviderClient, function_calls, response_text
from .handoff import REASONS, HandoffManager

log = logging.getLogger(__name__)

MAX_TOOL_STEPS = 4
TATAR_LETTERS = set("әөүҗңһӘӨҮҖҢҺ")

HANDOFF_TOOL = {
    "name": "handoff_to_manager",
    "description": (
        "Передать диалог старшему менеджеру (живому человеку) и уведомить его в Telegram. "
        "Вызывай, когда клиент готов купить, хочет обмен/возврат, спрашивает о доставке, "
        "хочет примерить, жалуется или нужен человек."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "reason": {"type": "string", "enum": list(REASONS)},
            "summary": {"type": "string", "description": "Кратко по-русски для менеджера: что хочет клиент"},
            "articles": {"type": "array", "items": {"type": "string"}, "description": "Артикулы товаров из каталога"},
            "details": {"type": "string", "description": "Размер, цвет и другие известные детали"},
        },
        "required": ["reason", "summary"],
    },
}

FALLBACK = {
    "ru": {
        "handoff": "Передала твой вопрос старшему менеджеру — он скоро ответит здесь, в Директе 🙏",
        "error": "Ой, у меня сейчас небольшая заминка. Передала твоё сообщение старшему менеджеру — он скоро ответит здесь, в Директе 🙏",
    },
    "tt": {
        "handoff": "Соравыңны өлкән менеджерга тапшырдым — ул тиздән монда, Директта җавап бирер 🙏",
        "error": "Гафу ит, хәзер җавап бирә алмыйм. Хатыңны өлкән менеджерга тапшырдым — ул тиздән монда җавап бирер 🙏",
    },
}


def detect_lang(text: str) -> str:
    return "tt" if any(ch in TATAR_LETTERS for ch in text) else "ru"


@dataclass
class AgentResult:
    text: str
    handed_off: bool = False
    tool_calls: list[dict] = field(default_factory=list)


ProfileGetter = Callable[[], Awaitable[dict]]


class Agent:
    def __init__(self, settings: Settings, llm: ProviderClient, handoff: HandoffManager):
        self.settings = settings
        self.llm = llm
        self.handoff = handoff
        self._template = (PROMPTS_DIR / "system_prompt.md").read_text(encoding="utf-8")

    def system_prompt(self, catalog: Catalog) -> str:
        now = datetime.now(ZoneInfo(self.settings.timezone)).strftime("%d.%m.%Y %H:%M")
        return (
            self._template.replace("{{STORE_NAME}}", self.settings.store_name)
            .replace("{{STORE_DESCRIPTION}}", self.settings.store_description)
            .replace("{{NOW}}", now)
            .replace("{{CATALOG}}", catalog.to_prompt())
        )

    async def run(
        self,
        customer_id: str,
        history: list[dict],
        user_text: str,
        catalog: Catalog,
        get_profile: ProfileGetter,
        last_message: str = "",
    ) -> AgentResult:
        contents = list(history) + [{"role": "user", "parts": [{"text": user_text}]}]
        system = self.system_prompt(catalog)
        result = AgentResult(text="")

        for _ in range(MAX_TOOL_STEPS):
            content = await self.llm.generate(contents, system=system, tools=[HANDOFF_TOOL])
            calls = function_calls(content)
            if not calls:
                result.text = response_text(content)
                break
            # ответ модели добавляем целиком — в нём thoughtSignature, без которой Gemini 3 вернёт 400
            contents.append(content)
            responses = []
            for call in calls:
                output = await self._execute(call, customer_id, catalog, get_profile, last_message, result)
                response = {"name": call.get("name", ""), "response": output}
                if call.get("id"):
                    response["id"] = call["id"]
                responses.append({"functionResponse": response})
            contents.append({"role": "user", "parts": responses})

        if not result.text:
            lang = detect_lang(last_message or user_text)
            result.text = FALLBACK[lang]["handoff" if result.handed_off else "error"]
        return result

    async def _execute(self, call, customer_id, catalog, get_profile, last_message, result) -> dict:
        name = call.get("name")
        args = call.get("args") or {}
        result.tool_calls.append({"name": name, "args": args})
        if name != "handoff_to_manager":
            return {"error": f"Неизвестный инструмент {name}"}
        if result.handed_off:
            return {"status": "already_handed_off"}
        articles = args.get("articles") or []
        if isinstance(articles, str):
            articles = [articles]
        await self.handoff.handoff(
            customer_id,
            await get_profile(),
            str(args.get("reason", "other")),
            str(args.get("summary", "")),
            [str(a) for a in articles],
            str(args.get("details", "")),
            last_message,
            catalog,
        )
        result.handed_off = True
        return {"status": "ok", "note": "Старший менеджер уведомлён. Коротко сообщи клиенту, что он скоро ответит."}
