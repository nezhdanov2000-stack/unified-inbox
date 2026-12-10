"""Настройки из .env. Секреты читаются только отсюда и нигде не логируются."""
import logging
import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent

# httpx пишет в INFO полный URL запроса, а в URL Bot API лежит токен бота.
# Глушим здесь: config импортируют все модули, так что ни один процесс его не выдаст.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).setLevel(logging.WARNING)
load_dotenv(ROOT / ".env")


def _get(name: str, default: str | None = None) -> str | None:
    v = os.getenv(name, default)
    return v.strip() if isinstance(v, str) else v


def _path(name: str, default: str) -> Path:
    p = Path(_get(name, default))
    return p if p.is_absolute() else ROOT / p


# Telegram (личный аккаунт, Telethon)
TG_API_ID = int(_get("TG_API_ID", "0") or 0)
TG_API_HASH = _get("TG_API_HASH", "")
TG_SESSION = _path("TG_SESSION", "secrets/telegram")  # Telethon допишет .session

# Telegram-бот для уведомлений
BOT_TOKEN = _get("BOT_TOKEN", "")
OWNER_CHAT_ID = int(_get("OWNER_CHAT_ID", "0") or 0)

# Google
GOOGLE_SA_FILE = _path("GOOGLE_SA_FILE", "secrets/service_account.json")
SPREADSHEET_ID = _get("SPREADSHEET_ID", "")

# Данные
DATA_DIR = _path("DATA_DIR", "data")
MEDIA_DIR = DATA_DIR / "media"
DB_PATH = DATA_DIR / "inbox.sqlite3"

# Оценка
CLAUDE_BIN = _get("CLAUDE_BIN", "claude")
CLAUDE_MODEL = _get("CLAUDE_MODEL", "claude-sonnet-5-5")
CLAUDE_TIMEOUT = int(_get("CLAUDE_TIMEOUT", "180"))
DEBOUNCE_SECONDS = float(_get("DEBOUNCE_SECONDS", "8"))
DEBOUNCE_MAX_WAIT = float(_get("DEBOUNCE_MAX_WAIT", "40"))
RETRY_INTERVAL = int(_get("RETRY_INTERVAL", "300"))

# Ночная чистка: строки «увидено»/«отвечено» старше N дней
KEEP_DAYS = int(_get("KEEP_DAYS", "7"))

# Почта: оценивать ли промо (Gmail «Промоакции/Соцсети») через Claude.
# По умолчанию нет: важность 1, только в дневную сводку.
MAIL_EVALUATE_PROMO = (_get("MAIL_EVALUATE_PROMO", "false") or "").lower() in ("1", "true", "yes", "да")

# WhatsApp (Baileys, мост на Node.js в wa/)
WA_SESSION_DIR = _path("WA_SESSION_DIR", "secrets/whatsapp")
NODE_BIN = _get("NODE_BIN", "node")
WA_MAX_RECONNECTS = int(_get("WA_MAX_RECONNECTS", "6"))

# LINE (расширение Chrome + Playwright, окно видимое, постоянный профиль)
LINE_PROFILE_DIR = _path("LINE_PROFILE_DIR", "secrets/line-profile")
LINE_EXTENSION_ID = _get("LINE_EXTENSION_ID", "ophjlpahpchlmihnnnihgmmeilfjmjjc")
LINE_PAGE = _get("LINE_PAGE", "index.html")
# группы, которые читать (по названию, через запятую); остальные группы игнорируются
LINE_GROUPS = [x.strip() for x in (_get("LINE_GROUPS", "") or "").split(",") if x.strip()]
LINE_CDP_PORT = int(_get("LINE_CDP_PORT", "9333"))  # DevTools Chrome с LINE, только 127.0.0.1
LINE_SCAN_SECONDS = int(_get("LINE_SCAN_SECONDS", "60"))  # страховочный опрос помимо MutationObserver

# Google Календарь и таблица учеников (встречи: gcal.py, meeting.py)
CALENDAR_PRIMARY_ID = _get("CALENDAR_PRIMARY_ID", "")
CALENDAR_BUSY_IDS = [x.strip() for x in (_get("CALENDAR_BUSY_IDS", "") or "").split(",") if x.strip()]
SPREADSHEET_STUDENTS_ID = _get("SPREADSHEET_STUDENTS_ID", "")
MEET_EARLIEST = _get("MEET_EARLIEST", "08:00")
MEET_LATEST = _get("MEET_LATEST", "21:00")
MEET_TZ = "Asia/Bangkok"

# Медиа
WHISPER_MODEL = _get("WHISPER_MODEL", "small")
MAX_DOWNLOAD_MB = float(_get("MAX_DOWNLOAD_MB", "50"))

# Уведомления
URGENT_REPEAT_SECONDS = int(_get("URGENT_REPEAT_SECONDS", "180"))
NORMAL_REMINDER_SECONDS = int(_get("NORMAL_REMINDER_SECONDS", "3600"))
DIGEST_TIME = _get("DIGEST_TIME", "21:00")  # локальное время сервера

# Кого не обрабатывать: служебный 777000 (коды входа) и любые боты
IGNORE_CHAT_IDS = {777000} | {
    int(x) for x in (_get("IGNORE_CHAT_IDS", "") or "").replace(" ", "").split(",") if x
}

for d in (DATA_DIR, MEDIA_DIR, TG_SESSION.parent):
    d.mkdir(parents=True, exist_ok=True)
