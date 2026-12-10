"""Команды почты из листа «Исходящие» (работает в сборщике почты, inbox-mail).

Команды: «в корзину», «прочитано», «переместить» (папка — в колонке «текст»), «в архив».
Берутся только строки со статусом «подтверждено». Колонка «чат»:
- id строки «Входящих» (gmail-main:1:6412) — одно письмо, выполняется сразу;
- Message-ID (<...@...>) — одно письмо во «Входящих» ящика, выполняется сразу;
- IMAP-поиск (FROM duolingo.com BEFORE 01-Jan-2026) — ящик в колонке «источник»
  или префиксом «gmail-main: FROM ...». Сначала только считаем: в «результат» —
  число писем и примеры, статус «ждёт подтверждения». Действие — только после
  повторного «подтверждено», и только над теми письмами, что нашлись при подсчёте.

Навсегда ничего не удаляется (см. mail_actions). Состояние строк — в kv (mailcmd:<id>).
"""
import asyncio
import hashlib
import json
import logging
import re

from . import db, mail_actions as A
from .mail_accounts import Account
from .sheets import with_retry

log = logging.getLogger("mail.commands")

POLL = 60
CONFIRMED, WAITING, RUNNING = "подтверждено", "ждёт подтверждения", "выполняется"
DONE, ERROR = "выполнено", "ошибка"
COMMANDS = {
    "в корзину": A.TRASH_CMD, "корзина": A.TRASH_CMD, "удалить": A.TRASH_CMD,
    "прочитано": A.READ_CMD, "прочитать": A.READ_CMD, "прочитал": A.READ_CMD,
    "переместить": A.MOVE_CMD, "в папку": A.MOVE_CMD,
    "в архив": A.ARCHIVE_CMD, "архив": A.ARCHIVE_CMD, "архивировать": A.ARCHIVE_CMD,
}
VERB = {A.TRASH_CMD: "в корзину", A.READ_CMD: "прочитано", A.MOVE_CMD: "переместить", A.ARCHIVE_CMD: "в архив"}
# статус строки «Входящих» после действия (закрывает её в панели)
ROW_STATUS = {A.TRASH_CMD: "в корзине", A.READ_CMD: "увидено", A.MOVE_CMD: "увидено", A.ARCHIVE_CMD: "увидено"}
CLOSED = ("отвечено", "увидено", "в корзине")


def plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(n) % 100
    if 11 <= n <= 19:
        return many
    return one if n % 10 == 1 else few if 2 <= n % 10 <= 4 else many


def letters(n: int) -> str:
    return f"{n} {plural(n, 'письмо', 'письма', 'писем')}"


class BadRow(Exception):
    pass


class Commands:
    def __init__(self, pipe, accounts: list[Account]):
        self.pipe, self.conn = pipe, pipe.conn
        self.acc = {a.name: a for a in accounts}

    # ---------- разбор строки ----------
    def parse(self, r: dict) -> dict:
        """→ {action, arg, mode: row|msgid|search, account, ...}. BadRow — ошибка в строке."""
        action = COMMANDS[(r.get("команда") or "").strip().lower()]
        arg = (r.get("текст") or "").strip()
        chat = " ".join((r.get("чат") or "").split())
        src = (r.get("источник") or "").strip().lower()
        if not chat:
            raise BadRow("пустая колонка «чат»: нужен id строки, Message-ID или IMAP-поиск")
        if action == A.MOVE_CMD and not arg:
            raise BadRow("для «переместить» укажите папку в колонке «текст»")
        row = self.conn.execute("SELECT * FROM messages WHERE id=?", (chat,)).fetchone()
        if row is not None:
            meta = db.loads(row["meta"], {}) or {}
            if row["source"] not in self.acc or not meta.get("uid"):
                raise BadRow(f"строка {chat} — не письмо ({row['source']}); команды почты только для ящиков")
            if src and src != row["source"]:
                raise BadRow(f"источник «{src}» не совпадает с ящиком строки «{row['source']}»")
            return dict(action=action, arg=arg, mode="row", account=row["source"], row_id=chat,
                        folder=meta.get("folder") or self.acc[row["source"]].folder,
                        uidvalidity=meta.get("uidvalidity"), uid=meta.get("uid"),
                        message_id=meta.get("message_id"))
        m = re.match(r"^([a-z0-9_-]+)\s*:\s*(.+)$", chat, re.I)
        if m and m.group(1).lower() in self.acc:  # «gmail-main: FROM ...»
            if src and src != m.group(1).lower():
                raise BadRow(f"ящик в «чате» ({m.group(1)}) и в «источнике» ({src}) разные")
            src, chat = m.group(1).lower(), m.group(2).strip()
        if src and src not in self.acc:
            raise BadRow(f"ящик «{src}» не найден; есть: {', '.join(sorted(self.acc))}")
        if re.fullmatch(r"<?[^\s<>@]+@[^\s<>@]+>?", chat):
            mid = chat if chat.startswith("<") else f"<{chat.strip('<>')}>"
            return dict(action=action, arg=arg, mode="msgid", account=src or None, message_id=mid)
        if not src:
            raise BadRow("для IMAP-поиска укажите ящик: колонка «источник» или «gmail-main: FROM ...»")
        return dict(action=action, arg=arg, mode="search", account=src, query=chat)

    @staticmethod
    def sig(r: dict) -> str:
        key = [(r.get(k) or "").strip() for k in ("команда", "источник", "чат", "текст")]
        return hashlib.sha1(json.dumps(key, ensure_ascii=False).encode()).hexdigest()[:16]

    def state(self, sid: str) -> dict | None:
        return db.loads(db.kv_get(self.conn, f"mailcmd:{sid}"), None)

    def save(self, sid: str, st: dict) -> None:
        db.kv_set(self.conn, f"mailcmd:{sid}", json.dumps(st, ensure_ascii=False))

    # ---------- цикл ----------
    async def run(self) -> None:
        log.info("Команды почты из «Исходящих»: проверка раз в %d с", POLL)
        await asyncio.sleep(10)
        while True:
            try:
                await self.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Команды почты: ошибка опроса")
            await asyncio.sleep(POLL)

    async def poll(self) -> None:
        sh = await self.pipe._sheets()
        if sh is None:
            return
        rows = await asyncio.to_thread(with_retry, sh.outbox_rows)
        for rownum, r in rows:
            if (r.get("статус") or "").strip().lower() != CONFIRMED:
                continue
            if (r.get("команда") or "").strip().lower() not in COMMANDS:
                continue  # ответы — бот, «отписаться» — отдельно
            try:
                await self.row(sh, rownum, r)
            except Exception as e:
                log.error("«Исходящие», строка %d: %s: %s", rownum, type(e).__name__, e)

    async def write(self, sh, rownum: int, sid: str, status: str, result: str) -> None:
        await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                {"статус": status, "результат": result[:45000]}, sid)

    async def row(self, sh, rownum: int, r: dict) -> None:
        sid = (r.get("id") or "").strip()
        if not sid:
            sid = f"mail-{db.now()}-{rownum}"
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum, {"id": sid})
        sig = self.sig(r)
        st = self.state(sid)
        if st and st.get("sig") == sig and st.get("stage") in ("done", "error", "running"):
            # уже выполнено (статус в листе не записался) — повторно не делаем
            if st["stage"] == "running":
                st.update(stage="error", result="выполнение прервано перезапуском: проверьте ящик и создайте строку заново")
                self.save(sid, st)
            await self.write(sh, rownum, sid, DONE if st["stage"] == "done" else ERROR, st.get("result", ""))
            return
        try:
            cmd = self.parse(r)
        except BadRow as e:
            self.save(sid, {"sig": sig, "stage": "error", "result": str(e)})
            await self.write(sh, rownum, sid, ERROR, str(e))
            return
        if cmd["mode"] == "search":
            if st and st.get("sig") == sig and st.get("stage") == "waiting":
                await self.execute(sh, rownum, sid, sig, cmd, st)  # второе «подтверждено»
            else:
                await self.count(sh, rownum, sid, sig, cmd)
            return
        await self.execute(sh, rownum, sid, sig, cmd, await self.locate(cmd))

    # ---------- поиск / подсчёт ----------
    async def locate(self, cmd: dict) -> dict:
        """Одно письмо (строка «Входящих» или Message-ID) → {account, folder, uidvalidity, uids}."""
        if cmd["mode"] == "row":
            acc = self.acc[cmd["account"]]
            if cmd.get("uidvalidity") and cmd.get("uid"):
                return dict(account=acc.name, folder=cmd["folder"], uidvalidity=int(cmd["uidvalidity"]),
                            uids=[int(cmd["uid"])], what=cmd["row_id"])
        names = [cmd["account"]] if cmd.get("account") else sorted(self.acc)
        hits = []
        for name in names:
            try:
                f = await asyncio.to_thread(A.find_message_id, self.acc[name], cmd["message_id"],
                                            cmd.get("folder"))
            except Exception as e:
                log.warning("%s: поиск Message-ID не удался: %s", name, e)
                continue
            if f.uids:
                hits.append((name, f))
        if not hits:
            return dict(error="письмо с таким Message-ID не найдено во «Входящих» ящиков")
        if len(hits) > 1:
            return dict(error="письмо есть в нескольких ящиках ("
                        + ", ".join(n for n, _ in hits) + "): укажите ящик в колонке «источник»")
        name, f = hits[0]
        return dict(account=name, folder=f.folder, uidvalidity=f.uidvalidity, uids=f.uids,
                    what=(f.samples[0] if f.samples else cmd["message_id"]))

    async def count(self, sh, rownum: int, sid: str, sig: str, cmd: dict) -> None:
        acc = self.acc[cmd["account"]]
        try:
            f = await asyncio.to_thread(A.search, acc, cmd["query"])
        except Exception as e:
            msg = f"поиск не выполнился: {type(e).__name__}: {str(e)[:300]}"
            self.save(sid, {"sig": sig, "stage": "error", "result": msg})
            await self.write(sh, rownum, sid, ERROR, msg)
            return
        if not f.uids:
            msg = f"{acc.name}, «{f.folder}»: ничего не найдено"
            self.save(sid, {"sig": sig, "stage": "done", "result": msg})
            await self.write(sh, rownum, sid, DONE, msg)
            return
        verb = VERB[cmd["action"]] + (f" «{cmd['arg']}»" if cmd["action"] == A.MOVE_CMD else "")
        lines = [f"Найдено {letters(len(f.uids))} в {acc.name}, «{f.folder}». Последние:"]
        lines += [f"• {s}" for s in f.samples]
        lines.append(f"Чтобы выполнить «{verb}» для этих писем, снова поставьте статус «подтверждено».")
        # сначала лист, потом состояние: если лист не записался, повторное «подтверждено» не сработает вслепую
        await self.write(sh, rownum, sid, WAITING, "\n".join(lines))
        self.save(sid, {"sig": sig, "stage": "waiting", "account": acc.name, "folder": f.folder,
                        "uidvalidity": f.uidvalidity, "uids": f.uids, "counted_at": db.now()})
        log.info("«Исходящие» %s: найдено %d (%s), ждёт подтверждения", sid, len(f.uids), acc.name)

    # ---------- выполнение ----------
    async def execute(self, sh, rownum: int, sid: str, sig: str, cmd: dict, loc: dict) -> None:
        if loc.get("error"):
            self.save(sid, {"sig": sig, "stage": "error", "result": loc["error"]})
            await self.write(sh, rownum, sid, ERROR, loc["error"])
            return
        acc = self.acc[loc["account"]]
        self.save(sid, {**loc, "sig": sig, "stage": "running"})
        await self.write(sh, rownum, sid, RUNNING, "")
        try:
            done, dest = await asyncio.to_thread(A.apply, acc, cmd["action"], loc["folder"],
                                                 loc["uidvalidity"], loc["uids"], cmd["arg"])
        except Exception as e:
            msg = f"{type(e).__name__}: {str(e)[:300]}"
            log.error("«Исходящие» %s: %s", sid, msg)
            self.save(sid, {"sig": sig, "stage": "error", "result": msg})
            await self.write(sh, rownum, sid, ERROR, msg)
            return
        n, total = len(done), len(loc["uids"])
        if not done:
            msg = f"{acc.name}: письма уже не в «{loc['folder']}» (перемещены или удалены раньше)"
        elif cmd["action"] == A.READ_CMD:
            msg = f"{acc.name}: отмечено прочитанным {letters(n)}"
        else:
            msg = f"{acc.name}: {letters(n)} → «{dest}»"
        if done and n < total:
            msg += f" (ещё {total - n} уже не было в папке)"
        self.save(sid, {"sig": sig, "stage": "done", "result": msg})
        await self.write(sh, rownum, sid, DONE, msg)
        log.info("«Исходящие» %s: %s", sid, msg)
        await self.close_rows(acc.name, loc["folder"], loc["uidvalidity"], done, ROW_STATUS[cmd["action"]])

    async def close_rows(self, source: str, folder: str, uidvalidity: int, uids: list[int], status: str) -> None:
        """Строки «Входящих» этих писем — новый статус (уходят из панели), уведомления — закрыть."""
        if not uids:
            return
        ids = []
        for r in self.conn.execute(
                "SELECT id, status, meta FROM messages WHERE source=?", (source,)).fetchall():
            m = db.loads(r["meta"], {}) or {}
            if (m.get("uid") in uids and str(m.get("uidvalidity")) == str(uidvalidity)
                    and (m.get("folder") or folder) == folder and r["status"] != status
                    and not (status == "увидено" and r["status"] in CLOSED)):
                ids.append(r["id"])
        if not ids:
            return
        with db.tx(self.conn):
            self.conn.execute(f"UPDATE messages SET status=? WHERE id IN ({','.join('?' * len(ids))})",
                              (status, *ids))
            for n in self.conn.execute(
                    "SELECT id, message_ids FROM notifications WHERE state IN ('pending','active','digest')").fetchall():
                mids = db.loads(n["message_ids"], [])
                if not mids or not set(mids) & set(ids):
                    continue
                q = ",".join("?" * len(mids))
                open_ = self.conn.execute(f"SELECT COUNT(*) FROM messages WHERE id IN ({q}) AND status NOT IN (?,?,?)",
                                          (*mids, *CLOSED)).fetchone()[0]
                if not open_:
                    self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE id=?", (n["id"],))
        sh = await self.pipe._sheets()
        if sh is not None:
            try:
                await asyncio.to_thread(with_retry, sh.set_status, ids, status)
            except Exception as e:
                log.error("Статус «%s» не записался в таблицу: %s", status, e)
