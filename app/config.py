"""Настройки бота. Все значения берутся из переменных окружения (см. .env.example)."""

from __future__ import annotations

import base64
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
PROMPTS_DIR = ROOT_DIR / "prompts"


def _load_dotenv(path: Path) -> None:
    """Минимальная загрузка .env для локального запуска (без внешних зависимостей).

    Если переменная записана в файле несколько раз, действует последняя непустая строка.
    Переменные, уже заданные в окружении (например, на Render), не перезаписываются.
    """
    if not path.exists():
        return
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line.startswith("export "):
            line = line[7:].strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if value or key not in values:
            values[key] = value
    for key, value in values.items():
        os.environ.setdefault(key, value)


_load_dotenv(ROOT_DIR / ".env")


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def _env_int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError:
        return default


def _env_float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError:
        return default


def _service_account_path() -> Path | None:
    """Путь к файлу ключа: абсолютный или относительно папки проекта."""
    value = _env("GOOGLE_SERVICE_ACCOUNT_FILE")
    if not value:
        return None
    path = Path(value).expanduser()
    return path if path.is_absolute() else ROOT_DIR / path


def _service_account_info() -> dict | None:
    """Ключ сервисного аккаунта Google: JSON целиком, в base64 или файлом."""
    raw = _env("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not raw:
        path = _service_account_path()
        if path and path.is_file():
            raw = path.read_text(encoding="utf-8")
    if not raw:
        return None
    if not raw.lstrip().startswith("{"):
        raw = base64.b64decode(raw).decode("utf-8")
    return json.loads(raw)


def sheets_setup_problem(s: "Settings") -> str | None:
    """Понятное описание, чего не хватает для работы с Google-таблицей."""
    problems = []
    if not s.sheet_id:
        problems.append("в .env не заполнен SHEET_ID")
    if not s.google_service_account:
        path = _service_account_path()
        if _env("GOOGLE_SERVICE_ACCOUNT_JSON"):
            problems.append("GOOGLE_SERVICE_ACCOUNT_JSON заполнен, но не читается")
        elif path is None:
            problems.append("в .env нет строки GOOGLE_SERVICE_ACCOUNT_FILE=service-account.json")
        elif not path.is_file():
            problems.append(f"файл ключа не найден: {path}")
    return "; ".join(problems) or None


@dataclass
class Settings:
    # Магазин
    store_name: str = field(default_factory=lambda: _env("STORE_NAME", "наш магазин"))
    store_description: str = field(
        default_factory=lambda: _env(
            "STORE_DESCRIPTION", "женская одежда с элементами национальной айдентики"
        )
    )
    timezone: str = field(default_factory=lambda: _env("TIMEZONE", "Europe/Moscow"))

    # Instagram (Instagram API with Instagram Login)
    ig_access_token: str = field(default_factory=lambda: _env("IG_ACCESS_TOKEN"))
    ig_app_secret: str = field(default_factory=lambda: _env("IG_APP_SECRET"))
    ig_verify_token: str = field(default_factory=lambda: _env("IG_VERIFY_TOKEN"))
    graph_api_version: str = field(default_factory=lambda: _env("GRAPH_API_VERSION", "v25.0"))
    # ID профессионального аккаунта Instagram (нужен для Unified login; бот попробует узнать его сам)
    ig_user_id: str = field(default_factory=lambda: _env("IG_USER_ID"))
    # graph.facebook.com (Unified login, токен EAA…) или graph.instagram.com (Instagram login, токен IG…);
    # пусто — определить по токену
    graph_host: str = field(default_factory=lambda: _env("GRAPH_HOST"))

    # Gemini
    gemini_api_key: str = field(default_factory=lambda: _env("GEMINI_API_KEY"))
    gemini_model: str = field(default_factory=lambda: _env("GEMINI_MODEL", "gemini-3.5-flash-lite"))
    gemini_fallback_model: str = field(
        default_factory=lambda: _env("GEMINI_FALLBACK_MODEL", "gemini-3.6-flash,gemini-3.5-flash")
    )
    gemini_thinking_level: str = field(default_factory=lambda: _env("GEMINI_THINKING_LEVEL", "low"))

    # OpenAI-совместимый API (по умолчанию — бесплатный Groq)
    openai_base_url: str = field(
        default_factory=lambda: _env("OPENAI_BASE_URL", "https://api.groq.com/openai/v1")
    )
    openai_api_key: str = field(default_factory=lambda: _env("OPENAI_API_KEY"))
    openai_model: str = field(default_factory=lambda: _env("OPENAI_MODEL", "qwen/qwen3.8-27b"))
    openai_fallback_model: str = field(
        default_factory=lambda: _env("OPENAI_FALLBACK_MODEL", "openai/gpt-oss-120b")
    )
    openai_transcribe_model: str = field(
        default_factory=lambda: _env("OPENAI_TRANSCRIBE_MODEL", "whisper-large-v3-turbo")
    )
    # порядок провайдеров: кто первый, тот и отвечает; следующий — запасной
    llm_order: str = field(default_factory=lambda: _env("LLM_ORDER", "openai,gemini"))

    # Google Sheets
    sheet_id: str = field(default_factory=lambda: _env("SHEET_ID"))
    catalog_sheet_name: str = field(default_factory=lambda: _env("CATALOG_SHEET_NAME", "Каталог"))
    handoff_sheet_name: str = field(default_factory=lambda: _env("HANDOFF_SHEET_NAME", "Передачи"))
    catalog_csv_path: str = field(default_factory=lambda: _env("CATALOG_CSV_PATH"))
    google_service_account: dict | None = field(default_factory=_service_account_info)
    catalog_cache_seconds: int = field(default_factory=lambda: _env_int("CATALOG_CACHE_SECONDS", 60))

    # Telegram
    telegram_bot_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN"))
    telegram_chat_id: str = field(default_factory=lambda: _env("TELEGRAM_CHAT_ID"))
    telegram_webhook_secret: str = field(default_factory=lambda: _env("TELEGRAM_WEBHOOK_SECRET"))

    # Поведение
    public_url: str = field(default_factory=lambda: _env("PUBLIC_URL").rstrip("/"))
    handoff_pause_hours: float = field(default_factory=lambda: _env_float("HANDOFF_PAUSE_HOURS", 24))
    human_reply_pause_hours: float = field(
        default_factory=lambda: _env_float("HUMAN_REPLY_PAUSE_HOURS", 12)
    )
    debounce_seconds: float = field(default_factory=lambda: _env_float("DEBOUNCE_SECONDS", 3))
    history_max_turns: int = field(default_factory=lambda: _env_int("HISTORY_MAX_TURNS", 20))
    visual_max_candidates: int = field(default_factory=lambda: _env_int("VISUAL_MAX_CANDIDATES", 16))
    reference_images_dir: str = field(default_factory=lambda: _env("REFERENCE_IMAGES_DIR"))


settings = Settings()
