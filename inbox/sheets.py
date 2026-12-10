"""Работа с Google Таблицей через сервисный аккаунт (gspread)."""
import logging
import threading
import time

import gspread
from google.oauth2.service_account import Credentials

from . import config

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

INBOX = "Входящие"
OUTBOX = "Исходящие"
EXCHANGE = "Обмен"
CONTACTS = "Контакты"

# Первые 8 колонок — из CLAUDE.md, дальше служебные для оценки.
SCHEMA: dict[str, list[str]] = {
    INBOX: [
        "id", "источник", "чат/отправитель", "текст (кратко)", "время",
        "важность", "статус", "причина оценки",
        "описание", "медиа", "просьба о занятии", "черновик", "оценка", "тип",
        "встреча", "варианты", "анализ встречи",
    ],
    OUTBOX: [
        "id", "создано", "команда", "источник", "чат", "текст", "статус", "результат",
    ],
    # мост с Daily Tracker (exchange.py); строки не трогает ночная чистка
    EXCHANGE: ["id", "создано", "от", "тип", "Student ID", "кто", "суть", "дата урока",
               "исходное сообщение", "статус", "результат", "обработано"],
    CONTACTS: ["источник", "чат/адрес", "имя", "Student ID", "роль"],
}

# Ключи в коде -> заголовки колонок листа «Входящие»
INBOX_FIELDS = {
    "id": "id",
    "source": "источник",
    "sender": "чат/отправитель",
    "text": "текст (кратко)",
    "time": "время",
    "importance": "важность",
    "status": "статус",
    "reason": "причина оценки",
    "summary": "описание",
    "media": "медиа",
    "lesson": "просьба о занятии",
    "draft": "черновик",
    "eval": "оценка",
    "kind": "тип",
    "meeting": "встреча",              # нет / свободно / конфликт / неясно
    "meeting_options": "варианты",     # JSON: [{start, end, reply_text}], время по Бангкоку
    "meeting_analysis": "анализ встречи",
}

TEXT_LIMIT = 500  # «текст (кратко)»; полный текст лежит в локальной БД


def _col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class Sheets:
    """Потокобезопасная обёртка. Все вызовы синхронные — из asyncio через to_thread."""

    def __init__(self):
        if not config.SPREADSHEET_ID:
            raise RuntimeError("SPREADSHEET_ID не задан в .env")
        if not config.GOOGLE_SA_FILE.exists():
            raise RuntimeError(f"Нет файла ключа сервисного аккаунта: {config.GOOGLE_SA_FILE}")
        creds = Credentials.from_service_account_file(str(config.GOOGLE_SA_FILE), scopes=SCOPES)
        self.gc = gspread.authorize(creds)
        self.sh = self.gc.open_by_key(config.SPREADSHEET_ID)
        self._lock = threading.Lock()
        self._ws: dict[str, gspread.Worksheet] = {}
        self._headers: dict[str, list[str]] = {}

    @property
    def service_email(self) -> str:
        return self.gc.http_client.auth.service_account_email

    def ws(self, name: str) -> gspread.Worksheet:
        if name not in self._ws:
            self._ws[name] = self.sh.worksheet(name)
        return self._ws[name]

    def headers(self, name: str) -> list[str]:
        if name not in self._headers:
            self._headers[name] = self.ws(name).row_values(1)
        return self._headers[name]

    # ---------- настройка листов ----------
    def ensure_schema(self) -> list[str]:
        """Создаёт недостающие листы и колонки. Существующие данные не трогает."""
        report = []
        with self._lock:
            existing = {w.title: w for w in self.sh.worksheets()}
            for name, cols in SCHEMA.items():
                if name not in existing:
                    w = self.sh.add_worksheet(title=name, rows=1000, cols=max(len(cols), 10))
                    w.update(range_name="A1", values=[cols])
                    w.freeze(rows=1)
                    w.format("1:1", {"textFormat": {"bold": True}})
                    report.append(f"«{name}»: лист создан, {len(cols)} колонок")
                    continue
                w = existing[name]
                header = w.row_values(1)
                missing = [c for c in cols if c not in header]
                if header and missing and len(w.get_all_values()) <= 1:
                    # данных нет: старую шапку заменяем целиком, порядок колонок как в SCHEMA
                    if w.col_count < len(cols):
                        w.add_cols(len(cols) - w.col_count)
                    w.batch_clear(["1:1"])
                    w.update(range_name="A1", values=[cols])
                    w.freeze(rows=1)
                    w.format("1:1", {"textFormat": {"bold": True}})
                    report.append(f"«{name}»: шапка заменена ({', '.join(header)} → {len(cols)} колонок)")
                elif not header:
                    w.update(range_name="A1", values=[cols])
                    w.freeze(rows=1)
                    report.append(f"«{name}»: заголовки записаны")
                elif missing:
                    start = len(header) + 1
                    if w.col_count < len(header) + len(missing):
                        w.add_cols(len(header) + len(missing) - w.col_count)
                    w.update(range_name=f"{_col_letter(start)}1", values=[missing])
                    report.append(f"«{name}»: добавлены колонки {', '.join(missing)}")
                else:
                    report.append(f"«{name}»: в порядке")
            self._headers.clear()
            self._ws.clear()
        return report

    # ---------- «Входящие» ----------
    def _find_row(self, msg_id: str) -> int | None:
        cell = self.ws(INBOX).find(msg_id, in_column=1, case_sensitive=True)
        return cell.row if cell else None

    def upsert_inbox(self, fields: dict) -> None:
        """Добавляет строку или обновляет только переданные поля существующей.

        Поле «статус» при обновлении не перезаписывается, если его не передали явно:
        его меняет бот (увидено) и сам Глеб.
        """
        with self._lock:
            hdr = self.headers(INBOX)
            row = self._find_row(fields["id"])
            values = {INBOX_FIELDS[k]: _cell(v) for k, v in fields.items() if k in INBOX_FIELDS}
            if row is None:
                line = [values.get(h, "") for h in hdr]
                self.ws(INBOX).append_row(line, value_input_option="RAW", table_range="A1")
                return
            updates = [
                {"range": f"{_col_letter(hdr.index(h) + 1)}{row}", "values": [[v]]}
                for h, v in values.items() if h in hdr and h != "id"
            ]
            if updates:
                self.ws(INBOX).batch_update(updates, value_input_option="RAW")

    def set_status(self, msg_ids: list[str], status: str) -> None:
        with self._lock:
            hdr = self.headers(INBOX)
            col = _col_letter(hdr.index(INBOX_FIELDS["status"]) + 1)
            updates = []
            for mid in msg_ids:
                row = self._find_row(mid)
                if row:
                    updates.append({"range": f"{col}{row}", "values": [[status]]})
            if updates:
                self.ws(INBOX).batch_update(updates, value_input_option="RAW")

    def inbox_value(self, msg_id: str, field: str) -> str:
        """Значение одной колонки строки «Входящих» (например, черновик, который Глеб поправил в таблице)."""
        with self._lock:
            hdr = self.headers(INBOX)
            row = self._find_row(msg_id)
            if row is None or INBOX_FIELDS[field] not in hdr:
                return ""
            return self.ws(INBOX).cell(row, hdr.index(INBOX_FIELDS[field]) + 1).value or ""

    # ---------- «Исходящие» ----------
    def outbox_rows(self) -> list[tuple[int, dict]]:
        """(номер строки, {заголовок: значение}) для всех строк листа «Исходящие»."""
        with self._lock:
            values = self.ws(OUTBOX).get_all_values()
        if not values:
            return []
        hdr = values[0]
        self._headers[OUTBOX] = hdr
        return [(i, dict(zip(hdr, r + [""] * (len(hdr) - len(r)))))
                for i, r in enumerate(values[1:], start=2)]

    def update_outbox(self, row: int, values: dict, expect_id: str | None = None) -> bool:
        """Записывает колонки строки «Исходящих». Если expect_id задан и строка сдвинулась — ищет по id."""
        with self._lock:
            hdr = self.headers(OUTBOX)
            ws = self.ws(OUTBOX)
            if expect_id:
                if (ws.cell(row, 1).value or "") != expect_id:
                    cell = ws.find(expect_id, in_column=1, case_sensitive=True)
                    if not cell:
                        return False
                    row = cell.row
            updates = [{"range": f"{_col_letter(hdr.index(h) + 1)}{row}", "values": [[_cell(v)]]}
                       for h, v in values.items() if h in hdr]
            if updates:
                ws.batch_update(updates, value_input_option="RAW")
            return True


    # ---------- «Обмен», «Контакты»: строки по заголовкам ----------
    def rows(self, name: str) -> list[tuple[int, dict]]:
        """(номер строки, {заголовок: значение}) для всех строк листа."""
        with self._lock:
            values = self.ws(name).get_all_values()
        if not values:
            return []
        hdr = values[0]
        self._headers[name] = hdr
        return [(i, dict(zip(hdr, r + [""] * (len(hdr) - len(r)))))
                for i, r in enumerate(values[1:], start=2) if any(x.strip() for x in r)]

    def append(self, name: str, values: dict) -> None:
        with self._lock:
            hdr = self.headers(name)
            self.ws(name).append_row([_cell(values.get(h)) for h in hdr], value_input_option="RAW",
                                     table_range="A1")

    def update_by_key(self, name: str, key: str, values: dict, key_col: int = 1) -> bool:
        """Правит колонки строки, найденной по значению в колонке key_col (по умолчанию id)."""
        with self._lock:
            hdr = self.headers(name)
            cell = self.ws(name).find(key, in_column=key_col, case_sensitive=True)
            if not cell:
                return False
            updates = [{"range": f"{_col_letter(hdr.index(h) + 1)}{cell.row}", "values": [[_cell(v)]]}
                       for h, v in values.items() if h in hdr]
            if updates:
                self.ws(name).batch_update(updates, value_input_option="RAW")
            return True

    def delete_by_key(self, name: str, key: str, key_col: int = 1) -> bool:
        with self._lock:
            ws = self.ws(name)
            cell = ws.find(key, in_column=key_col, case_sensitive=True)
            if not cell:
                return False
            ws.delete_rows(cell.row)
            return True


def _cell(v) -> str | int:
    if v is None:
        return ""
    if isinstance(v, int):
        return v
    s = str(v)
    # не даём тексту из сообщений стать формулой
    if s[:1] in ("=", "+", "-", "@"):
        s = "'" + s
    return s[:45000]


def with_retry(fn, *args, attempts=4, **kwargs):
    delay = 2
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # сеть, квоты 429/5xx
            if i == attempts - 1:
                raise
            log.warning("Google Sheets: %s, повтор через %ss", type(e).__name__, delay)
            time.sleep(delay)
            delay *= 2
