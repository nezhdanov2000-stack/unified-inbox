"""Google Sheet access through the service account (gspread)."""
import logging
import threading
import time

import gspread
from google.oauth2.service_account import Credentials

from . import config

log = logging.getLogger(__name__)

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

INBOX = "Inbox"
OUTBOX = "Outbox"
EXCHANGE = "Exchange"
CONTACTS = "Contacts"

# The first 8 columns come from CLAUDE.md, the rest are service columns for the evaluation.
SCHEMA: dict[str, list[str]] = {
    INBOX: [
        "id", "source", "chat/sender", "text (short)", "time",
        "importance", "status", "reason",
        "summary", "media", "lesson request", "draft", "evaluation", "kind",
        "meeting", "options", "meeting analysis",
    ],
    OUTBOX: [
        "id", "created", "command", "source", "chat", "text", "status", "result",
    ],
    # bridge with Daily Tracker (exchange.py); the nightly cleanup does not touch its rows
    EXCHANGE: ["id", "created", "from", "type", "Student ID", "who", "summary", "lesson date",
               "source message", "status", "result", "processed"],
    CONTACTS: ["source", "chat/address", "name", "Student ID", "role"],
}

# Keys in code -> column headers of the "Inbox" sheet
INBOX_FIELDS = {
    "id": "id",
    "source": "source",
    "sender": "chat/sender",
    "text": "text (short)",
    "time": "time",
    "importance": "importance",
    "status": "status",
    "reason": "reason",
    "summary": "summary",
    "media": "media",
    "lesson": "lesson request",
    "draft": "draft",
    "eval": "evaluation",
    "kind": "kind",
    "meeting": "meeting",              # none / free / conflict / unclear
    "meeting_options": "options",      # JSON: [{start, end, reply_text}], Bangkok time
    "meeting_analysis": "meeting analysis",
}

TEXT_LIMIT = 500  # "text (short)"; the full text is in the local DB

# Russian words Gleb may still type in the "Outbox" sheet -> the English values the code expects.
# Also used by migrate_english for the one-time migration.
OUTBOX_STATUS = {"подтверждено": "confirmed", "подтвердить": "confirmed", "подтверждаю": "confirmed",
                 "ждёт подтверждения": "awaiting confirmation",
                 "выполняется": "running", "выполнено": "done", "ошибка": "error", "отправляется": "sending",
                 "ожидает": "waiting"}
OUTBOX_CMD = {"ответ": "reply", "ответить": "reply", "в корзину": "trash", "корзина": "trash", "удалить": "trash",
              "прочитано": "read", "прочитать": "read", "прочитал": "read", "переместить": "move",
              "в папку": "move", "в архив": "archive", "архив": "archive", "архивировать": "archive"}


def _word(v: str) -> str:
    return " ".join((v or "").replace("ё", "е").replace("Ё", "Е").split()).lower()


_STATUS_N = {_word(k): v for k, v in OUTBOX_STATUS.items()}
_CMD_N = {_word(k): v for k, v in OUTBOX_CMD.items()}


def outbox_status(v: str) -> str:
    """English status of an "Outbox" row: "Подтверждено" -> "confirmed", "Confirmed" -> "confirmed"."""
    w = _word(v)
    return _STATUS_N.get(w, w)


def outbox_command(v: str) -> str:
    """English command of an "Outbox" row: "в корзину" -> "trash", "Trash" -> "trash"."""
    w = _word(v)
    return _CMD_N.get(w, w)


def _col_letter(n: int) -> str:
    s = ""
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


class Sheets:
    """Thread-safe wrapper. All calls are synchronous; call them from asyncio via to_thread."""

    def __init__(self):
        if not config.SPREADSHEET_ID:
            raise RuntimeError("SPREADSHEET_ID is not set in .env")
        if not config.GOOGLE_SA_FILE.exists():
            raise RuntimeError(f"Service account key file not found: {config.GOOGLE_SA_FILE}")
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

    # ---------- sheet setup ----------
    def ensure_schema(self) -> list[str]:
        """Creates missing sheets and columns. Leaves existing data alone."""
        report = []
        with self._lock:
            existing = {w.title: w for w in self.sh.worksheets()}
            for name, cols in SCHEMA.items():
                if name not in existing:
                    w = self.sh.add_worksheet(title=name, rows=1000, cols=max(len(cols), 10))
                    w.update(range_name="A1", values=[cols])
                    w.freeze(rows=1)
                    w.format("1:1", {"textFormat": {"bold": True}})
                    report.append(f"\"{name}\": sheet created, {len(cols)} columns")
                    continue
                w = existing[name]
                header = w.row_values(1)
                missing = [c for c in cols if c not in header]
                if header and missing and len(w.get_all_values()) <= 1:
                    # no data: replace the old header entirely, column order as in SCHEMA
                    if w.col_count < len(cols):
                        w.add_cols(len(cols) - w.col_count)
                    w.batch_clear(["1:1"])
                    w.update(range_name="A1", values=[cols])
                    w.freeze(rows=1)
                    w.format("1:1", {"textFormat": {"bold": True}})
                    report.append(f"\"{name}\": header replaced ({', '.join(header)} → {len(cols)} columns)")
                elif not header:
                    w.update(range_name="A1", values=[cols])
                    w.freeze(rows=1)
                    report.append(f"\"{name}\": headers written")
                elif missing:
                    start = len(header) + 1
                    if w.col_count < len(header) + len(missing):
                        w.add_cols(len(header) + len(missing) - w.col_count)
                    w.update(range_name=f"{_col_letter(start)}1", values=[missing])
                    report.append(f"\"{name}\": added columns {', '.join(missing)}")
                else:
                    report.append(f"\"{name}\": OK")
            self._headers.clear()
            self._ws.clear()
        return report

    # ---------- "Inbox" ----------
    def _find_row(self, msg_id: str) -> int | None:
        cell = self.ws(INBOX).find(msg_id, in_column=1, case_sensitive=True)
        return cell.row if cell else None

    def upsert_inbox(self, fields: dict) -> None:
        """Appends a row or updates only the given fields of an existing one.

        The "status" field is not overwritten on update unless it is passed explicitly:
        the bot (seen) and Gleb himself change it.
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
        """Value of one column of an "Inbox" row (for example, a draft Gleb edited in the sheet)."""
        with self._lock:
            hdr = self.headers(INBOX)
            row = self._find_row(msg_id)
            if row is None or INBOX_FIELDS[field] not in hdr:
                return ""
            return self.ws(INBOX).cell(row, hdr.index(INBOX_FIELDS[field]) + 1).value or ""

    # ---------- "Outbox" ----------
    def outbox_rows(self) -> list[tuple[int, dict]]:
        """(row number, {header: value}) for all rows of the "Outbox" sheet.

        "command" and "status" come back normalized to the English values (outbox_command,
        outbox_status), so Russian words typed in the sheet work too.
        """
        with self._lock:
            values = self.ws(OUTBOX).get_all_values()
        if not values:
            return []
        hdr = values[0]
        self._headers[OUTBOX] = hdr
        out = []
        for i, r in enumerate(values[1:], start=2):
            d = dict(zip(hdr, r + [""] * (len(hdr) - len(r))))
            if "command" in d:
                d["command"] = outbox_command(d["command"])
            if "status" in d:
                d["status"] = outbox_status(d["status"])
            out.append((i, d))
        return out

    def update_outbox(self, row: int, values: dict, expect_id: str | None = None) -> bool:
        """Writes columns of an "Outbox" row. If expect_id is set and the row moved, finds it by id."""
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


    # ---------- "Exchange", "Contacts": rows by headers ----------
    def rows(self, name: str) -> list[tuple[int, dict]]:
        """(row number, {header: value}) for all rows of the sheet."""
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
        """Updates columns of the row found by value in column key_col (id by default)."""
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
    # don't let message text become a formula
    if s[:1] in ("=", "+", "-", "@"):
        s = "'" + s
    return s[:45000]


def with_retry(fn, *args, attempts=4, **kwargs):
    delay = 2
    for i in range(attempts):
        try:
            return fn(*args, **kwargs)
        except Exception as e:  # network, 429/5xx quotas
            if i == attempts - 1:
                raise
            log.warning("Google Sheets: %s, retrying in %ss", type(e).__name__, delay)
            time.sleep(delay)
            delay *= 2
