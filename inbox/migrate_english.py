"""One-time migration of stored values and Google Sheet names from Russian to English.

Run once, with the inbox services stopped:
    .venv/bin/python -m inbox.migrate_english --dry-run   # show what would change
    .venv/bin/python -m inbox.migrate_english

What it does:
- SQLite: messages.status / eval_status / kind / category, contacts.role,
  meeting analysis status inside messages.meeting; clears the panel's old flash lines.
- Google Sheet: renames the sheets (Входящие → Inbox, …), rewrites header rows with the
  English column names (same order) and maps the known values in status-like columns.
Running it again is safe: values that are already English are left alone.
"""
import argparse
import json
import logging
import sys

import gspread

from . import db
from .sheets import Sheets, _col_letter, with_retry

log = logging.getLogger("migrate")

STATUS = {"новое": "new", "прочитано": "read", "увидено": "seen", "отвечено": "answered", "в корзине": "trashed"}
EVAL = {"не оценено": "pending", "оценено": "evaluated"}
KIND = {"личное": "personal", "письмо": "email", "рассылка": "newsletter", "промо": "promo", "код": "code",
        "банк": "bank", "группа": "group"}
CATEGORY = {"учёба": "study", "работа": "work", "ученики": "students", "личное": "personal", "прочее": "other"}
ROLE = {"ученик": "student", "родитель": "parent", "другое": "other"}
MEETING = {"свободно": "free", "конфликт": "conflict", "неясно": "unclear", "нет": "none"}
TZ_CONF = {"высокая": "high", "средняя": "medium", "низкая": "low"}
OUTBOX_STATUS = {"подтверждено": "confirmed", "ждёт подтверждения": "awaiting confirmation",
                 "выполняется": "running", "выполнено": "done", "ошибка": "error", "отправляется": "sending",
                 "ожидает": "waiting"}
OUTBOX_CMD = {"ответ": "reply", "ответить": "reply", "в корзину": "trash", "корзина": "trash", "удалить": "trash",
              "прочитано": "read", "прочитать": "read", "прочитал": "read", "переместить": "move",
              "в папку": "move", "в архив": "archive", "архив": "archive", "архивировать": "archive"}

SHEETS = {"Входящие": "Inbox", "Исходящие": "Outbox", "Обмен": "Exchange", "Контакты": "Contacts"}
HEADERS = {
    "Inbox": {"источник": "source", "чат/отправитель": "chat/sender", "текст (кратко)": "text (short)",
              "время": "time", "важность": "importance", "статус": "status", "причина оценки": "reason",
              "описание": "summary", "медиа": "media", "просьба о занятии": "lesson request",
              "черновик": "draft", "оценка": "evaluation", "тип": "kind", "встреча": "meeting",
              "варианты": "options", "анализ встречи": "meeting analysis"},
    "Outbox": {"создано": "created", "команда": "command", "источник": "source", "чат": "chat", "текст": "text",
               "статус": "status", "результат": "result"},
    "Exchange": {"создано": "created", "от": "from", "тип": "type", "кто": "who", "суть": "summary",
                 "дата урока": "lesson date", "исходное сообщение": "source message", "статус": "status",
                 "результат": "result", "обработано": "processed"},
    "Contacts": {"источник": "source", "чат/адрес": "chat/address", "имя": "name", "роль": "role"},
}
# column (English header) -> value map
VALUES = {
    "Inbox": {"status": STATUS, "evaluation": EVAL, "kind": KIND, "meeting": MEETING},
    "Outbox": {"status": OUTBOX_STATUS, "command": OUTBOX_CMD},
    "Contacts": {"role": ROLE},
}


def migrate_db(conn, dry: bool) -> list[str]:
    out = []
    for col, mapping in (("status", STATUS), ("eval_status", EVAL), ("kind", KIND), ("category", CATEGORY)):
        for old, new in mapping.items():
            n = conn.execute(f"SELECT COUNT(*) FROM messages WHERE {col}=?", (old,)).fetchone()[0]
            if n:
                out.append(f"messages.{col}: {old} → {new}: {n}")
                if not dry:
                    conn.execute(f"UPDATE messages SET {col}=? WHERE {col}=?", (new, old))
    for old, new in ROLE.items():
        n = conn.execute("SELECT COUNT(*) FROM contacts WHERE role=?", (old,)).fetchone()[0]
        if n:
            out.append(f"contacts.role: {old} → {new}: {n}")
            if not dry:
                conn.execute("UPDATE contacts SET role=?, synced=0 WHERE role=?", (new, old))
    n = 0
    for r in conn.execute("SELECT id, meeting FROM messages WHERE meeting IS NOT NULL").fetchall():
        d = db.loads(r["meeting"], None)
        an = (d or {}).get("analysis") or {}
        changed = False
        if an.get("status") in MEETING:
            an["status"] = MEETING[an["status"]]
            changed = True
        if an.get("tz_confidence") in TZ_CONF:
            an["tz_confidence"] = TZ_CONF[an["tz_confidence"]]
            changed = True
        if changed:
            n += 1
            if not dry:
                conn.execute("UPDATE messages SET meeting=? WHERE id=?", (json.dumps(d, ensure_ascii=False), r["id"]))
    if n:
        out.append(f"messages.meeting analysis status: {n}")
    panel = db.loads(db.kv_get(conn, "panel"), None)
    if panel and panel.get("flash"):
        out.append("panel: old flash lines cleared")
        if not dry:
            panel["flash"] = []
            db.kv_set(conn, "panel", json.dumps(panel, ensure_ascii=False))
    return out


def migrate_sheets(sheets: Sheets, dry: bool) -> list[str]:
    out = []
    titles = {w.title: w for w in with_retry(sheets.sh.worksheets)}
    for old, new in SHEETS.items():
        if old in titles and new not in titles:
            out.append(f"sheet «{old}» → «{new}»")
            if not dry:
                with_retry(titles[old].update_title, new)
            titles[new] = titles.pop(old)
    for name, hmap in HEADERS.items():
        ws = titles.get(name)
        if ws is None:
            continue
        values = with_retry(ws.get_all_values)
        if not values:
            continue
        hdr = values[0]
        new_hdr = [hmap.get(h, h) for h in hdr]
        if new_hdr != hdr:
            out.append(f"{name}: header {sum(a != b for a, b in zip(hdr, new_hdr))} columns renamed")
            if not dry:
                with_retry(ws.update, range_name="A1", values=[new_hdr])
        updates = []
        for col, vmap in VALUES.get(name, {}).items():
            if col not in new_hdr:
                continue
            c = new_hdr.index(col)
            for i, row in enumerate(values[1:], start=2):
                v = row[c].strip() if c < len(row) else ""
                if v.lower() in vmap:
                    updates.append({"range": f"{_col_letter(c + 1)}{i}", "values": [[vmap[v.lower()]]]})
        if updates:
            out.append(f"{name}: {len(updates)} cells with Russian values → English")
            if not dry:
                for k in range(0, len(updates), 500):
                    with_retry(ws.batch_update, updates[k:k + 500], value_input_option="RAW")
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    conn = db.connect()
    with db.tx(conn):
        lines = migrate_db(conn, args.dry_run)
    try:
        lines += migrate_sheets(Sheets(), args.dry_run)
    except gspread.exceptions.APIError as e:
        log.error("Google Sheet: %s", e)
        return 1
    for l in lines or ["nothing to migrate"]:
        print(("[dry run] " if args.dry_run else "") + l)
    return 0


if __name__ == "__main__":
    sys.exit(main())
