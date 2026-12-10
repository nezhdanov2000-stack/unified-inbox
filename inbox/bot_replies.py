"""Ответы из бота и из листа «Исходящие» (часть бота уведомлений).

Бот:
  «✍️ Ответить» под уведомлением (или реплай на уведомление) → Глеб пишет текст
  или берёт черновик из таблицы → предпросмотр «Отправить / Изменить / Отмена» →
  только после «Отправить» ответ попадает в очередь outbox. Итог (отправлено / ошибка)
  бот дописывает в тот же предпросмотр.

Лист «Исходящие»:
  строки с командой «ответ» (или пустой) и статусом «подтверждено» → очередь.
  Колонка «чат»: id строки «Входящих», ключ чата (tg:123, gmail-main:адрес), id чата
  Telegram или адрес почты. Статус дальше: отправляется → выполнено / ошибка.

Сами отправляют сборщики (outbox.Worker). Бот ничего не шлёт третьим лицам.
"""
import asyncio
import logging

from . import db, mail_send, outbox
from .mail_accounts import load_accounts
from .sheets import with_retry

log = logging.getLogger("notifier.replies")

SHEET_POLL = 60
SHEET_DONE, SHEET_ERROR, SHEET_QUEUED = "выполнено", "ошибка", "отправляется"
SHEET_REPLY_CMDS = {"", "ответ", "ответить", "reply"}
AWAIT_KEY = "reply_await"   # id записи outbox, для которой бот ждёт текст


def _kb(*rows):
    return {"inline_keyboard": [list(r) for r in rows]}


def _btn(text, data):
    return {"text": text, "callback_data": data}


class Replies:
    def __init__(self, bot):
        self.bot = bot
        self.conn = bot.conn
        accounts, _ = load_accounts()
        self.mail = {a.name: a for a in accounts}
        self.next_sheet = 0.0

    # ---------- что можно ответить ----------
    def target_of_notif(self, notif_id: int):
        n = self.conn.execute("SELECT message_ids, importance FROM notifications WHERE id=?", (notif_id,)).fetchone()
        if not n or not n["importance"]:
            return None
        ids = db.loads(n["message_ids"], [])
        if not ids:
            return None
        return self.conn.execute("SELECT * FROM messages WHERE id=?", (ids[-1],)).fetchone()

    def block(self, row) -> str | None:
        if row is None:
            return "сообщение не найдено"
        if row["kind"] in outbox.NO_REPLY_KINDS:
            return f"на «{row['kind']}» не отвечаем"
        return outbox.reply_block(row, set(self.mail))

    def reply_button(self, notif_id: int) -> dict | None:
        if self.block(self.target_of_notif(notif_id)) is None:
            return _btn("✍️ Ответить", f"reply:{notif_id}")
        return None

    # ---------- кнопки ----------
    async def on_callback(self, data: str, cq: dict) -> bool:
        kind, _, arg = data.partition(":")
        handlers = {"reply": self.start, "rdraft": self.use_draft, "rsend": self.confirm,
                    "redit": self.edit, "rcancel": self.cancel, "rretry": self.retry}
        if kind not in handlers or not arg.isdigit():
            return False
        await handlers[kind](int(arg), cq)
        return True

    async def _answer(self, cq, text=""):
        try:
            await self.bot.call("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        except RuntimeError:
            pass

    async def _set_markup(self, mid, markup=None):
        if not mid:
            return
        try:
            await self.bot.call("editMessageReplyMarkup", chat_id=self.bot.owner, message_id=mid,
                                reply_markup=markup or {"inline_keyboard": []})
        except RuntimeError:
            pass

    async def _edit_text(self, mid, text, markup=None) -> bool:
        try:
            await self.bot.call("editMessageText", chat_id=self.bot.owner, message_id=mid,
                                text=text[:self.bot.MAX_LEN], disable_web_page_preview=True,
                                reply_markup=markup or {"inline_keyboard": []})
            return True
        except RuntimeError as e:
            log.warning("Не отредактировалось сообщение %s: %s", mid, e)
            return False

    def _row(self, oid):
        r = self.conn.execute("SELECT * FROM outbox WHERE id=?", (oid,)).fetchone()
        return dict(r) if r else None

    def _drop_await(self, oid=None):
        cur = db.kv_get(self.conn, AWAIT_KEY)
        if cur and (oid is None or str(oid) == cur):
            self.conn.execute("DELETE FROM kv WHERE k=?", (AWAIT_KEY,))

    async def start(self, notif_id: int, cq: dict | None) -> None:
        target = self.target_of_notif(notif_id)
        why = self.block(target)
        if why:
            if cq:
                await self._answer(cq, f"Нельзя ответить: {why}")
            return
        await self._abandon_waiting()
        oid = outbox.create(self.conn, origin="bot", target_id=target["id"], source=target["source"],
                            text="", status=outbox.DRAFT)
        db.kv_set(self.conn, AWAIT_KEY, oid)
        if cq:
            await self._answer(cq)
        where = "Telegram" if target["source"] == "telegram" else f"почта {target['source']}"
        text = (f"✍️ Ответ: {target['sender']} · {where}\n\n"
                "Напишите текст ответа следующим сообщением или возьмите черновик из таблицы. "
                "Сначала пришлю предпросмотр, без кнопки «Отправить» ничего не уйдёт.")
        mid = await self.bot.send(text, None, markup=_kb(
            [_btn("📝 Черновик из таблицы", f"rdraft:{oid}")], [_btn("✖️ Отмена", f"rcancel:{oid}")]))
        self.conn.execute("UPDATE outbox SET bot_msg_id=? WHERE id=?", (mid, oid))

    async def _abandon_waiting(self):
        """Новый ответ начат, а старый так и остался без текста — отменить старый."""
        cur = db.kv_get(self.conn, AWAIT_KEY)
        if not cur:
            return
        o = self._row(int(cur))
        self._drop_await()
        if o and o["status"] == outbox.DRAFT and not o["text"]:
            outbox.set_status(self.conn, o["id"], outbox.CANCELLED)
            await self._set_markup(o["bot_msg_id"])

    async def use_draft(self, oid: int, cq: dict) -> None:
        o = self._row(oid)
        if not o or o["status"] != outbox.DRAFT:
            await self._answer(cq, "Уже не актуально")
            return
        draft = ""
        if self.bot.sheets is not None or await self.bot.ensure_sheets():
            try:
                draft = await asyncio.to_thread(with_retry, self.bot.sheets.inbox_value, o["target_id"], "draft")
            except Exception as e:
                log.warning("Черновик из таблицы не прочитался: %s", e)
        if not draft.strip():
            r = self.conn.execute("SELECT draft FROM messages WHERE id=?", (o["target_id"],)).fetchone()
            draft = (r["draft"] if r else "") or ""
        if not draft.strip():
            await self._answer(cq, "Черновика нет: напишите текст сообщением")
            return
        await self._answer(cq)
        self.conn.execute("UPDATE outbox SET text=?, updated_at=? WHERE id=?", (draft.strip(), db.now(), oid))
        await self.preview(oid)

    async def confirm(self, oid: int, cq: dict) -> None:
        o = self._row(oid)
        if not o or not (o["text"] or "").strip() or not o["preview"]:
            await self._answer(cq, "Нечего отправлять")
            return
        if not outbox.set_status(self.conn, oid, outbox.CONFIRMED, only_from=(outbox.DRAFT,)):
            await self._answer(cq, "Уже отправлено или отменено")
            return
        self._drop_await(oid)
        await self._answer(cq, "Отправляю")
        await self._edit_text(o["bot_msg_id"], o["preview"] + "\n\n⏳ В очереди на отправку…")
        log.info("Ответ %s подтверждён (%s)", oid, o["source"])

    async def edit(self, oid: int, cq: dict) -> None:
        o = self._row(oid)
        if not o or o["status"] != outbox.DRAFT:
            await self._answer(cq, "Уже не актуально")
            return
        await self._abandon_waiting()
        db.kv_set(self.conn, AWAIT_KEY, oid)
        await self._answer(cq)
        await self._edit_text(o["bot_msg_id"], (o["preview"] or "") + "\n\n✏️ Изменяется…")
        mid = await self.bot.send("Пришлите новый текст ответа одним сообщением.", None,
                                  markup=_kb([_btn("✖️ Отмена", f"rcancel:{oid}")]))
        self.conn.execute("UPDATE outbox SET bot_msg_id=?, preview=NULL WHERE id=?", (mid, oid))

    async def cancel(self, oid: int, cq: dict) -> None:
        o = self._row(oid)
        if not o or not outbox.set_status(self.conn, oid, outbox.CANCELLED, only_from=(outbox.DRAFT,)):
            await self._answer(cq, "Уже отправлено или отменено")
            return
        self._drop_await(oid)
        await self._answer(cq, "Отменено")
        await self._edit_text(o["bot_msg_id"], (o["preview"] or "✍️ Ответ") + "\n\n✖️ Отменено, ничего не отправлено.")

    async def retry(self, oid: int, cq: dict) -> None:
        """После ошибки — снова предпросмотр; отправка опять только по кнопке."""
        o = self._row(oid)
        if not o or o["status"] != outbox.ERROR or o["origin"] != "bot":
            await self._answer(cq, "Уже не актуально")
            return
        outbox.set_status(self.conn, oid, outbox.DRAFT, only_from=(outbox.ERROR,))
        self.conn.execute("UPDATE outbox SET notified=1 WHERE id=?", (oid,))
        await self._answer(cq)
        await self._set_markup(o["bot_msg_id"])
        await self.preview(oid)

    # ---------- текст от Глеба ----------
    async def on_text(self, text: str, msg: dict) -> bool:
        """True, если текст — это ответ (ожидаемый или реплай на уведомление)."""
        reply_to = (msg.get("reply_to_message") or {}).get("message_id")
        if reply_to:
            notif_id = self._notif_by_bot_msg(reply_to)
            if notif_id:
                await self._abandon_waiting()
                target = self.target_of_notif(notif_id)
                why = self.block(target)
                if why:
                    await self.bot.send(f"На это уведомление ответить нельзя: {why}.", None)
                    return True
                oid = outbox.create(self.conn, origin="bot", target_id=target["id"], source=target["source"],
                                    text=text, status=outbox.DRAFT)
                await self.preview(oid)
                return True
        cur = db.kv_get(self.conn, AWAIT_KEY)
        if not cur:
            return False
        o = self._row(int(cur))
        if not o or o["status"] != outbox.DRAFT:
            self._drop_await()
            return False
        self._drop_await()
        self.conn.execute("UPDATE outbox SET text=?, updated_at=? WHERE id=?", (text, db.now(), o["id"]))
        await self._set_markup(o["bot_msg_id"])
        await self.preview(o["id"])
        return True

    def _notif_by_bot_msg(self, mid: int) -> int | None:
        for n in self.conn.execute("SELECT id, bot_msg_ids FROM notifications WHERE bot_msg_ids LIKE ?",
                                   (f"%{mid}%",)).fetchall():
            if mid in db.loads(n["bot_msg_ids"], []):
                return n["id"]
        return None

    # ---------- предпросмотр ----------
    async def preview(self, oid: int) -> None:
        o = self._row(oid)
        target = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        text = o["text"] or ""
        can_send = bool(text.strip()) and target is not None
        if target is None:
            head = ["⚠️ Исходное сообщение уже удалено из базы, отправить нельзя."]
        elif o["source"] == "telegram":
            head = [f"Кому: {target['sender']} · Telegram (личный чат)"]
            if len(text) > outbox.TG_MAX:
                head.append(f"⚠️ Текст длиннее {outbox.TG_MAX} символов: Telegram не примет, сократите.")
                can_send = False
        else:
            acc = self.mail[o["source"]]
            try:
                plan = await asyncio.to_thread(mail_send.plan, acc, dict(target))
                head = mail_send.preview_lines(acc, plan)
                if not acc.smtp_host:
                    can_send = False
            except Exception as e:
                head = [f"⚠️ Не получилось подготовить письмо: {type(e).__name__}: {str(e)[:200]}"]
                can_send = False
        body = text
        budget = self.bot.MAX_LEN - 300 - sum(len(h) + 1 for h in head)
        if len(body) > budget:
            body = body[:budget] + "\n…(показано начало, уйдёт полностью)"
        preview = "\n".join(["👁 Предпросмотр ответа", *head, "───────────", body])
        rows = []
        if can_send:
            rows.append([_btn("✅ Отправить", f"rsend:{oid}")])
        rows.append([_btn("✏️ Изменить", f"redit:{oid}"), _btn("✖️ Отмена", f"rcancel:{oid}")])
        mid = await self.bot.send(preview, None, markup=_kb(*rows))
        self.conn.execute("UPDATE outbox SET preview=?, bot_msg_id=?, updated_at=? WHERE id=?",
                          (preview, mid, db.now(), oid))

    # ---------- итоги ----------
    async def sync(self) -> None:
        """Итог отправки: дописать в предпросмотр (бот) или в строку листа «Исходящие»."""
        for o in self.conn.execute(
                "SELECT * FROM outbox WHERE status IN (?,?) AND notified=0 ORDER BY id",
                (outbox.SENT, outbox.ERROR)).fetchall():
            o = dict(o)
            ok = o["status"] == outbox.SENT
            if o["origin"] == "bot":
                line = f"✅ Отправлено: {o['result']}" if ok else f"❌ Не отправлено: {o['result']}"
                markup = None if ok else _kb([_btn("🔁 Ещё раз", f"rretry:{o['id']}")])
                if not await self._edit_text(o["bot_msg_id"], (o["preview"] or "") + "\n\n" + line, markup):
                    await self.bot.send(line, None, markup=markup)
            else:
                if not await self.bot.ensure_sheets():
                    return
                try:
                    await asyncio.to_thread(with_retry, self.bot.sheets.update_outbox, 2,
                                            {"статус": SHEET_DONE if ok else SHEET_ERROR,
                                             "результат": o["result"] or ""}, o["sheet_id"])
                except Exception as e:
                    log.error("Итог не записался в «Исходящие»: %s", e)
                    return
                target = self.conn.execute("SELECT sender FROM messages WHERE id=?", (o["target_id"],)).fetchone()
                who = target["sender"] if target else o["target_id"]
                await self.bot.send(f"📤 Лист «Исходящие», ответ для {who}:\n"
                                    f"{'✅ отправлено' if ok else '❌ ошибка'} — {o['result']}", None)
            self.conn.execute("UPDATE outbox SET notified=1 WHERE id=?", (o["id"],))

    # ---------- лист «Исходящие» ----------
    async def poll_sheet(self) -> None:
        loop = asyncio.get_running_loop()
        if loop.time() < self.next_sheet:
            return
        self.next_sheet = loop.time() + SHEET_POLL
        if not await self.bot.ensure_sheets():
            return
        sh = self.bot.sheets
        try:
            rows = await asyncio.to_thread(with_retry, sh.outbox_rows)
        except Exception as e:
            log.error("Лист «Исходящие» не прочитался: %s", e)
            return
        for rownum, r in rows:
            if (r.get("статус") or "").strip().lower() != "подтверждено":
                continue
            if (r.get("команда") or "").strip().lower() not in SHEET_REPLY_CMDS:
                continue  # «в корзину», «отписаться» — следующие этапы
            try:
                await self._sheet_row(sh, rownum, r)
            except Exception as e:
                log.error("Строка %d «Исходящих» не обработана: %s", rownum, e)

    async def _sheet_row(self, sh, rownum: int, r: dict) -> None:
        sid = (r.get("id") or "").strip()
        if not sid:
            sid = f"out-{db.now()}-{rownum}"
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum, {"id": sid})
        prev = self.conn.execute("SELECT status, result FROM outbox WHERE sheet_id=?", (sid,)).fetchone()
        if prev:  # уже в очереди: только поправить статус в листе (защита от повторной отправки)
            st = {outbox.SENT: SHEET_DONE, outbox.ERROR: SHEET_ERROR}.get(prev["status"], SHEET_QUEUED)
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                    {"статус": st, "результат": prev["result"] or ""}, sid)
            return
        text = (r.get("текст") or "").strip()
        source = (r.get("источник") or "").strip().lower()
        target = outbox.resolve_target(self.conn, r.get("чат") or "", source)
        err = None
        if not text:
            err = "пустой текст"
        elif target is None:
            err = "чат не найден среди входящих (пишем только в существующие чаты)"
        elif source and source != target["source"]:
            err = f"источник «{source}» не совпадает с источником чата «{target['source']}»"
        else:
            err = outbox.reply_block(target, set(self.mail))
            if not err and target["source"] == "telegram" and len(text) > outbox.TG_MAX:
                err = f"текст длиннее {outbox.TG_MAX} символов"
        if err:
            log.warning("«Исходящие» %s: %s", sid, err)
            await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                    {"статус": SHEET_ERROR, "результат": err}, sid)
            await self.bot.send(f"📤 Лист «Исходящие», строка {sid}: не отправлено — {err}", None)
            return
        outbox.create(self.conn, origin="sheet", sheet_id=sid, target_id=target["id"],
                      source=target["source"], text=text, status=outbox.CONFIRMED)
        log.info("«Исходящие» %s → очередь (%s, %s)", sid, target["source"], target["sender"])
        await asyncio.to_thread(with_retry, sh.update_outbox, rownum,
                                {"статус": SHEET_QUEUED, "результат": f"в очереди: {target['sender']}"}, sid)
