"""Лист «Обмен» — мост с проектом Daily Tracker (DT), и лист «Контакты».

Строки «Обмена» в обе стороны сначала живут в локальной таблице `exchange` (SQLite),
в Google Таблицу их пишет только inbox-notifier (flush): так строки из разных служб
не путаются, а номер NN в id выдаёт SQLite.

От нас (UI), статус new — дальше их берёт DT:
- lesson_added / lesson_moved / lesson_cancelled — после действия с календарём (pending.execute);
- payment_claimed — оценщик увидел «я оплатил» (поле payment_claim).
От DT: payment_reminder (в «сути» сумма долга и число уроков). Notifier раз в 15 минут
берёт строки со статусом new → taken; Sonnet пишет черновик напоминания на языке ученика;
в панели «Отправить / Изменить / Не надо». Отправлено → done, «Не надо» → rejected.

«Контакты»: чей это чат (ученик / родитель / другое), один вопрос в панели на чат.
"""
import logging
import re
from datetime import datetime

from . import actions, db, gcal
from .sheets import CONTACTS, EXCHANGE

log = logging.getLogger("exchange")

UI, DT = "UI", "DT"
NEW, TAKEN, DONE, REJECTED = "new", "taken", "done", "rejected"
LESSON_TYPES = {"create": "lesson_added", "move": "lesson_moved", "delete": "lesson_cancelled"}
PAYMENT_CLAIMED, PAYMENT_REMINDER = "payment_claimed", "payment_reminder"
DT_TYPES = {PAYMENT_REMINDER}
ROLES = ("ученик", "родитель", "другое")
TS_FMT = "%Y-%m-%d %H:%M"

# колонка листа -> поле таблицы exchange
COLS = {"id": "id", "создано": "created_at", "от": "origin", "тип": "type", "Student ID": "student_id",
        "кто": "who", "суть": "summary", "дата урока": "lesson_date", "исходное сообщение": "source_msg",
        "статус": "status", "результат": "result", "обработано": "processed_at"}
CONTACT_COLS = {"источник": "source", "чат/адрес": "chat_key", "имя": "name", "Student ID": "student_id",
                "роль": "role"}


def _ts(v) -> str:
    return datetime.fromtimestamp(v).strftime(TS_FMT) if v else ""


def get(conn, ex_id: str) -> dict | None:
    r = conn.execute("SELECT * FROM exchange WHERE id=?", (ex_id,)).fetchone()
    return dict(r) if r else None


# ---------- строки от нас ----------
def next_id(conn, prefix: str = "U", day: datetime | None = None) -> str:
    """U-YYYYMMDD-NN; счётчик дня в SQLite общий для всех служб."""
    d = (day or datetime.now()).strftime("%Y%m%d")
    with db.tx(conn):
        k = f"exchange_seq:{prefix}-{d}"
        n = int(db.kv_get(conn, k, 0) or 0) + 1
        db.kv_set(conn, k, n)
    return f"{prefix}-{d}-{n:02d}"


def add_ui(conn, type_: str, *, student_id=None, who=None, summary=None, lesson_date=None,
           source_msg=None) -> str:
    ex_id = next_id(conn)
    conn.execute(
        """INSERT INTO exchange(id, created_at, origin, type, student_id, who, summary, lesson_date, source_msg,
           status, synced) VALUES(?,?,?,?,?,?,?,?,?,?,0)""",
        (ex_id, db.now(), UI, type_, student_id, who, (summary or "")[:500], lesson_date, source_msg, NEW))
    actions.record("exchange_add", id=ex_id, type=type_, student_id=student_id, who=who, summary=summary,
                   lesson_date=lesson_date, source_msg=source_msg)
    log.info("Обмен: %s %s %s", ex_id, type_, summary)
    return ex_id


def lesson_event(conn, op: str, p: dict, pl: dict) -> str | None:
    """После записи урока в календарь (pending.execute): lesson_added / moved / cancelled."""
    if not pl.get("lesson") or op not in LESSON_TYPES:
        return None
    if op == "delete":
        when = pl.get("from") or ""
        day = (p.get("original") or {}).get("date")
        summary = f"{pl['title']}: отмена урока {when} (Бангкок)"
    else:
        s = datetime.fromisoformat(pl["start"]).astimezone(gcal.TZ)
        day = s.strftime("%Y-%m-%d")
        slot = f"{gcal.fmt(s)}–{datetime.fromisoformat(pl['end']).astimezone(gcal.TZ):%H:%M}"
        summary = (f"{pl['title']}: {pl.get('from')} → {slot} (Бангкок)" if op == "move"
                   else f"{pl['title']}: урок {slot} (Бангкок)")
    return add_ui(conn, LESSON_TYPES[op], student_id=p.get("student_id"), who=p.get("who"), summary=summary,
                  lesson_date=day, source_msg=p.get("message_id"))


def payment_claimed(conn, msg: dict, claim: dict, summary: str = "") -> str | None:
    """Ученик пишет, что оплатил. Один раз на сообщение."""
    if not claim or not claim.get("detected"):
        return None
    if conn.execute("SELECT 1 FROM exchange WHERE type=? AND source_msg=?", (PAYMENT_CLAIMED, msg["id"])).fetchone():
        return None
    c = contact(conn, msg["chat_key"])
    amount = claim.get("amount")
    money = " ".join(x for x in (_num(amount), claim.get("currency") or "") if x) or "сумма не названа"
    text = f"Сообщает об оплате: {money}" + (f". {summary}" if summary else "")
    return add_ui(conn, PAYMENT_CLAIMED, student_id=c["student_id"] if c else None,
                  who=msg.get("sender"), summary=text, source_msg=msg["id"])


def _num(v) -> str:
    if v is None:
        return ""
    return str(int(v)) if isinstance(v, (int, float)) and float(v).is_integer() else str(v)


# ---------- строки от DT ----------
def take_dt(conn, sheet_rows: list[tuple[int, dict]]) -> list[str]:
    """Строки от DT со статусом new → taken (локально; в лист уйдёт при flush). -> новые id."""
    taken = []
    for _, r in sheet_rows:
        ex_id = (r.get("id") or "").strip()
        if (r.get("от") or "").strip().upper() != DT or (r.get("статус") or "").strip().lower() != NEW:
            continue
        if not ex_id or (r.get("тип") or "").strip() not in DT_TYPES or get(conn, ex_id):
            continue
        conn.execute(
            """INSERT INTO exchange(id, created_at, origin, type, student_id, who, summary, lesson_date, source_msg,
               status, synced) VALUES(?,?,?,?,?,?,?,?,?,?,0)""",
            (ex_id, db.now(), DT, r["тип"].strip(), (r.get("Student ID") or "").strip() or None,
             r.get("кто") or None, r.get("суть") or "", r.get("дата урока") or None,
             r.get("исходное сообщение") or None, TAKEN))
        actions.record("exchange_taken", id=ex_id, type=r["тип"], student_id=r.get("Student ID"),
                       summary=r.get("суть"))
        taken.append(ex_id)
    return taken


def set_status(conn, ex_id: str, status: str, result: str | None = None) -> None:
    conn.execute("UPDATE exchange SET status=?, result=?, processed_at=?, synced=0 WHERE id=?",
                 (status, (result or "")[:500], db.now(), ex_id))
    actions.record("exchange_" + status, id=ex_id, result=result)


def reminders(conn) -> list[dict]:
    """Напоминания об оплате, которые ждут решения Глеба (для панели)."""
    return [dict(r) for r in conn.execute(
        "SELECT * FROM exchange WHERE origin=? AND type=? AND status=? ORDER BY created_at",
        (DT, PAYMENT_REMINDER, TAKEN))]


def follow_outbox(conn) -> list[str]:
    """Судьба отправленных напоминаний: sent → done, cancelled → снова ждёт решения. -> строки для панели."""
    lines = []
    for r in conn.execute("SELECT e.id, e.who, o.status, o.result FROM exchange e JOIN outbox o ON o.id=e.outbox_id "
                          "WHERE e.origin=? AND e.status=?", (DT, TAKEN)).fetchall():
        if r["status"] == "sent":
            set_status(conn, r["id"], DONE, r["result"] or "отправлено")
            lines.append(f"💸 Напоминание об оплате отправлено: {r['who'] or r['id']}")
        elif r["status"] == "cancelled":
            conn.execute("UPDATE exchange SET outbox_id=NULL WHERE id=?", (r["id"],))
        elif r["status"] == "error":
            conn.execute("UPDATE exchange SET outbox_id=NULL, result=? WHERE id=?",
                         (f"ошибка отправки: {(r['result'] or '')[:300]}", r["id"]))
            lines.append(f"❌ Напоминание не ушло: {r['who'] or r['id']}")
    return lines


def student_name(student_id: str | None) -> str | None:
    if not student_id:
        return None
    try:
        return next((s["name"] for s in gcal.students() if s["id"] == student_id), None)
    except Exception:
        return None


def reminder_chat(conn, student_id: str | None):
    """Последний личный чат с этим учеником (по «Контактам»): строка messages или None."""
    if not student_id:
        return None
    keys = [r["chat_key"] for r in conn.execute(
        "SELECT chat_key FROM contacts WHERE student_id=? AND role IN ('ученик','родитель')", (student_id,))]
    if not keys:
        return None
    q = ",".join("?" * len(keys))
    return conn.execute(f"SELECT * FROM messages WHERE chat_key IN ({q}) ORDER BY ts DESC LIMIT 1", keys).fetchone()


REMINDER_SCHEMA = {
    "type": "object",
    "properties": {"language": {"type": "string"}, "text": {"type": "string"}},
    "required": ["language", "text"],
}
REMINDER_PROMPT = """Ты помогаешь репетитору Глебу написать ученику (или его родителю) короткое вежливое
напоминание об оплате уроков. Пиши на том языке, на котором с ним идёт переписка (по примерам ниже);
если примеров нет — по-русски. Тон тёплый, без давления и без извинений; назови сумму и число уроков
ровно как в данных, ничего не придумывай (ни реквизитов, ни сроков). 2–4 предложения, без подписи.
Верни language (название языка) и text (готовый текст сообщения)."""


async def make_draft(conn, ex: dict) -> str:
    """Черновик напоминания (Sonnet). Сохраняет в exchange.draft и chat_key."""
    from .evaluator import run_claude
    target = reminder_chat(conn, ex.get("student_id"))
    name = student_name(ex.get("student_id")) or ex.get("who") or "ученик"
    lines = [f"Ученик: {name}", f"Данные от учёта (сумма долга, число уроков): {ex.get('summary') or ''}"]
    if target is not None:
        lines.append(f"Чат: {target['sender']}")
        rows = conn.execute("SELECT text FROM messages WHERE chat_key=? AND text!='' ORDER BY ts DESC LIMIT 6",
                            (target["chat_key"],)).fetchall()
        if rows:
            lines.append("Последние сообщения этого человека (для языка):")
            lines += [f"- {(r['text'] or '')[:300]}" for r in reversed(rows)]
    res = await run_claude(REMINDER_PROMPT, REMINDER_SCHEMA, [{"type": "text", "text": "\n".join(lines)}])
    text = (res.get("text") if isinstance(res, dict) else str(res or "")).strip()
    conn.execute("UPDATE exchange SET draft=?, chat_key=? WHERE id=?",
                 (text, target["chat_key"] if target is not None else None, ex["id"]))
    return text


# ---------- контакты ----------
def contact(conn, chat_key: str) -> dict | None:
    r = conn.execute("SELECT * FROM contacts WHERE chat_key=?", (chat_key,)).fetchone()
    return dict(r) if r else None


def save_contact(conn, *, chat_key: str, source: str, name: str, student_id: str | None, role: str) -> None:
    assert role in ROLES
    conn.execute(
        """INSERT INTO contacts(chat_key, source, address, name, student_id, role, created_at, synced)
           VALUES(?,?,?,?,?,?,?,0)
           ON CONFLICT(chat_key) DO UPDATE SET name=excluded.name, student_id=excluded.student_id,
           role=excluded.role, synced=0""",
        (chat_key, source, chat_key, name, student_id, role, db.now()))
    actions.record("contact_saved", chat=chat_key, source=source, name=name, student_id=student_id, role=role)


def _norm(s: str) -> str:
    return re.sub(r"[^\w\s]", " ", (s or "").replace("️", "")).casefold().split()


def guess_student(sender: str, hint_id: str | None = None, hint_name: str | None = None,
                  students: list[dict] | None = None) -> dict | None:
    """Кто из Students этот собеседник: по student_id из анализа встречи, имени из оценки или имени отправителя.
    Неоднозначно (два ученика с одним именем) — None."""
    st = students if students is not None else gcal.students()
    if hint_id:
        s = next((s for s in st if s["id"] == hint_id), None)
        if s:
            return s
    for src in (hint_name, sender):
        words = set(_norm(src or ""))
        if not words:
            continue
        hits = [s for s in st if (n := _norm(s["name"])) and n[0] in words]
        if len(hits) == 1:
            return hits[0]
    return None


# ---------- запись в лист (только notifier) ----------
def sheet_values(r: dict) -> dict:
    out = {h: r.get(f) for h, f in COLS.items()}
    out["создано"] = _ts(r["created_at"])
    out["обработано"] = _ts(r.get("processed_at"))
    return out


def flush(conn, sheets) -> int:
    """Несохранённые изменения → листы «Обмен» и «Контакты». Синхронно (из to_thread)."""
    n = 0
    for r in conn.execute("SELECT * FROM exchange WHERE synced=0 ORDER BY created_at").fetchall():
        r = dict(r)
        vals = sheet_values(r)
        if r["origin"] == DT:  # строку DT не переписываем целиком: только статус, результат, время
            vals = {k: vals[k] for k in ("статус", "результат", "обработано")}
            if not sheets.update_by_key(EXCHANGE, r["id"], vals):
                log.warning("Строка DT %s пропала из листа", r["id"])
        elif not sheets.update_by_key(EXCHANGE, r["id"], vals):
            sheets.append(EXCHANGE, vals)
        conn.execute("UPDATE exchange SET synced=1 WHERE id=?", (r["id"],))
        n += 1
    for c in conn.execute("SELECT * FROM contacts WHERE synced=0").fetchall():
        vals = {h: c[f] for h, f in CONTACT_COLS.items()}
        if not sheets.update_by_key(CONTACTS, c["chat_key"], vals, key_col=2):
            sheets.append(CONTACTS, vals)
        conn.execute("UPDATE contacts SET synced=1 WHERE chat_key=?", (c["chat_key"],))
        n += 1
    return n


def dt_rows(sheets) -> list[tuple[int, dict]]:
    return sheets.rows(EXCHANGE)
