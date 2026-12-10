"""Панель бота: одно сообщение со списком неотвеченного вместо стопки уведомлений.

Вид «список»: итог («🔴 2 важных · 🟡 5 · ⚪ 8»), строки по группам важности
(иконка источника, имя, тема в 4–6 слов, сколько ждёт), под ними кнопки по номеру строки:
👁 прочитал, ✍️ ответить, 📝 черновик, 🔎 подробнее. Внизу фильтры, страницы,
«🔄 Обновить», «✅ Прочитал всё неважное».
Остальные виды в том же сообщении: «подробнее», ввод ответа, предпросмотр.

Звук: новое входящее или повтор важного — старая панель удаляется и присылается новая
(для важности 1–2 без звука). Нажатия кнопок и текст от Глеба — только правка панели.
"""
import asyncio
import json
import logging
import re
from datetime import datetime

from . import db
from .evaluator import CATEGORIES  # noqa: F401  — для справки: учёба / работа / ученики / личное / прочее
from .pipeline import lesson_str

log = logging.getLogger("notifier.panel")

PAGE = 8
MAX_LEN = 4000
OPEN_STATES = ("pending", "active", "digest")
FILTERS = [("all", "Все"), ("imp", "Важные"), ("study", "Учёба"), ("work", "Работа"), ("pupils", "Ученики")]
FILTER_CAT = {"study": "учёба", "work": "работа", "pupils": "ученики"}
GROUPS = [("🔴", "Важные"), ("🟡", "Средние"), ("⚪", "Неважные")]  # 4–5, 3, 1–2
SRC_ICON = {"telegram": "✈️", "whatsapp": "🟢", "line": "💚"}
REFRESH_EVERY = 10 * 60  # «сколько ждёт» устаревает — тихо обновлять


def src_icon(source: str) -> str:
    return SRC_ICON.get(source, "✉️")


def group_of(imp: int) -> int:
    return 0 if imp >= 4 else 1 if imp == 3 else 2


def short_name(sender: str) -> str:
    s = re.sub(r"\s*<[^>]*>\s*", " ", sender or "").strip()
    s = re.sub(r"\s*\(@[^)]*\)", "", s).strip().strip('"') or (sender or "?").strip("<>")
    return s if len(s) <= 22 else s[:21] + "…"


def words(s: str, n: int = 6) -> str:
    w = (s or "").split()
    return " ".join(w[:n]) + ("…" if len(w) > n else "")


def age(ts: int) -> str:
    d = max(0, db.now() - ts)
    if d < 3600:
        return f"{max(1, d // 60)} мин"
    if d < 48 * 3600:
        return f"{d // 3600} ч"
    return f"{d // 86400} дн"


def _btn(text, data):
    return {"text": text, "callback_data": data}


class Item:
    def __init__(self, n, msgs: list[dict]):
        self.nid = n["id"]
        self.imp = n["importance"]
        self.state = n["state"]
        self.msgs = msgs
        self.last = msgs[-1]
        self.first_ts = msgs[0]["ts"]
        last = self.last
        cat = last.get("category")
        if not cat and last.get("lesson"):
            cat = "ученики"
        self.category = cat
        topic = last.get("topic")
        if not topic:
            subj = (db.loads(last.get("meta"), {}) or {}).get("subject")
            topic = words(subj or last.get("summary") or last.get("text") or "", 6)
        self.topic = topic
        self.name = short_name(last.get("sender") or "?")

    def line(self, num: int) -> str:
        return f"{num}. {src_icon(self.last['source'])} {self.name} — {self.topic} · {age(self.first_ts)}"


class Panel:
    def __init__(self, bot):
        self.bot = bot
        self.conn = bot.conn
        self.replies = bot.replies
        self.lock = asyncio.Lock()
        st = db.loads(db.kv_get(self.conn, "panel"), {}) or {}
        self.st = {"msg_id": None, "view": "list", "filter": "all", "page": 0, "item": None, "oid": None,
                   "flash": [], "retry": None, "can_send": False, "rendered_at": 0, **st}

    def save(self) -> None:
        db.kv_set(self.conn, "panel", json.dumps(self.st, ensure_ascii=False))

    def flash(self, line: str) -> None:
        self.st["flash"] = (self.st.get("flash") or [])[-3:] + [line]

    # ---------- данные ----------
    def items(self) -> list[Item]:
        out = []
        for n in self.conn.execute(
                f"SELECT * FROM notifications WHERE importance>0 AND state IN ({','.join('?' * len(OPEN_STATES))})",
                OPEN_STATES).fetchall():
            ids = db.loads(n["message_ids"], [])
            if not ids:
                continue
            msgs = [dict(r) for r in self.conn.execute(
                f"SELECT * FROM messages WHERE id IN ({','.join('?' * len(ids))}) ORDER BY ts, msg_id", ids)]
            if not msgs or all(m["status"] in ("отвечено", "увидено") for m in msgs):
                continue
            out.append(Item(n, msgs))
        out.sort(key=lambda it: (group_of(it.imp), -it.imp, it.first_ts))
        return out

    def filtered(self, items: list[Item]) -> list[Item]:
        f = self.st["filter"]
        if f == "imp":
            return [i for i in items if i.imp >= 4]
        if f in FILTER_CAT:
            return [i for i in items if i.category == FILTER_CAT[f]]
        return items

    def alerts(self):
        return self.conn.execute("SELECT * FROM alerts WHERE dismissed=0 ORDER BY id").fetchall()

    def header(self, items: list[Item]) -> str:
        cnt = [0, 0, 0]
        for i in items:
            cnt[group_of(i.imp)] += 1
        if not items:
            h = "✨ Всё разобрано"
        else:
            h = f"🔴 {cnt[0]} важных · 🟡 {cnt[1]} · ⚪ {cnt[2]}"
        waiting = self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE eval_status='не оценено'").fetchone()[0]
        if waiting:
            h += f" · ⏳ {waiting} на оценке"
        return h

    # ---------- отрисовка ----------
    def render(self) -> tuple[str, dict]:
        items = self.items()
        view = self.st["view"]
        if view == "detail" and not any(i.nid == self.st["item"] for i in items):
            view = self.st["view"] = "list"
        if view in ("reply", "preview"):
            o = self.replies.row(self.st.get("oid"))
            if not o or o["status"] != "draft":
                view = self.st["view"] = "list"
        top = [f"⚠️ {a['text'].lstrip('⚠️ ')}" for a in self.alerts()] + list(self.st.get("flash") or [])
        head = top + [self.header(items)]
        if view == "detail":
            text, kb = self._detail(next(i for i in items if i.nid == self.st["item"]))
        elif view == "reply":
            text, kb = self._reply_prompt()
        elif view == "preview":
            text, kb = self._preview()
        else:
            text, kb = self._list(items)
        if self.alerts():
            kb.append([_btn("✓ Понял (предупреждения)", "p:x")])
        full = "\n".join(head) + "\n\n" + text
        if len(full) > MAX_LEN:
            full = full[:MAX_LEN - 1] + "…"
        return full, {"inline_keyboard": kb}

    def _list(self, items: list[Item]) -> tuple[str, dict]:
        shown = self.filtered(items)
        pages = max(1, (len(shown) + PAGE - 1) // PAGE)
        page = self.st["page"] = min(max(0, self.st["page"]), pages - 1)
        lines = []
        f = self.st["filter"]
        if f != "all":
            lines.append(f"Фильтр: {dict(FILTERS)[f]} ({len(shown)})")
        kb = []
        retry = self.st.get("retry")
        if retry and self.replies.row(retry) and self.replies.row(retry)["status"] == "error":
            kb.append([_btn("🔁 Ещё раз отправить", f"p:or:{retry}")])
        if not shown:
            lines.append("Здесь пусто." if items else "Новых непрочитанных нет.")
        cur_group = None
        for num, it in enumerate(shown[page * PAGE:(page + 1) * PAGE], start=page * PAGE + 1):
            g = group_of(it.imp)
            if g != cur_group:
                icon, title = GROUPS[g]
                lines.append(f"\n{icon} {title}")
                cur_group = g
            lines.append(it.line(num))
            row = [_btn(f"👁 {num}", f"p:r:{it.nid}")]
            if self.replies.replyable(it.nid):
                row += [_btn(f"✍️ {num}", f"p:a:{it.nid}"), _btn(f"📝 {num}", f"p:d:{it.nid}")]
            row.append(_btn(f"🔎 {num}", f"p:i:{it.nid}"))
            kb.append(row)
        if pages > 1:
            lines.append(f"\nСтр. {page + 1}/{pages}")
            kb.append([_btn("◀️", f"p:pg:{page - 1}" if page > 0 else "p:noop"),
                       _btn(f"{page + 1}/{pages}", "p:noop"),
                       _btn("▶️", f"p:pg:{page + 1}" if page < pages - 1 else "p:noop")])
        fb = [_btn(("• " if k == f else "") + title, f"p:f:{k}") for k, title in FILTERS]
        kb += [fb[:2], fb[2:]]
        kb.append([_btn("🔄 Обновить", "p:u"), _btn("✅ Прочитал всё неважное", "p:ra")])
        return "\n".join(lines).strip("\n"), kb

    def _detail(self, it: Item) -> tuple[str, list]:
        last = it.last
        meta = db.loads(last.get("meta"), {}) or {}
        when = datetime.fromtimestamp(last["ts"]).strftime("%d.%m %H:%M")
        lines = [f"🔎 {src_icon(last['source'])} {last['sender']} · {last['source']}",
                 f"{when} · ждёт {age(it.first_ts)} · важность {it.imp}" + (f" · {it.category}" if it.category else ""),
                 f"Тема: {it.topic}"]
        if meta.get("subject"):
            lines.append(f"Письмо: {meta['subject']}")
        if last.get("summary"):
            lines.append(last["summary"])
        if last.get("reason"):
            lines.append(f"Почему: {last['reason']}")
        if last.get("lesson"):
            lines.append(f"📅 Занятие: {lesson_str(last['lesson'])}")
        body = []
        for m in it.msgs:
            t = (m["text"] or "").strip()
            if m.get("media_text"):
                t = (t + "\n" if t else "") + m["media_text"]
            body.append(f"[{datetime.fromtimestamp(m['ts']):%H:%M}] {t}")
        draft = last.get("draft")
        tail = [f"\n✍️ Черновик:\n{draft}"] if draft else []
        room = MAX_LEN - 400 - sum(len(x) + 1 for x in lines + tail)
        text = "\n".join(body)
        if len(text) > room:
            text = text[:max(200, room)] + "\n…(обрезано)"
        lines += ["───────────", text] + tail
        row = [_btn("👁 Прочитал", f"p:r:{it.nid}")]
        if self.replies.replyable(it.nid):
            row += [_btn("✍️ Ответить", f"p:a:{it.nid}"), _btn("📝 Черновик", f"p:d:{it.nid}")]
        return "\n".join(lines), [row, [_btn("⬅️ Назад", "p:b")]]

    def _reply_prompt(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        t = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        where = "Telegram" if o["source"] == "telegram" else f"почта {o['source']}"
        lines = [f"✍️ Ответ: {t['sender'] if t else o['target_id']} · {where}"]
        if t and (t["topic"] or t["summary"]):
            lines.append(f"На: {t['topic'] or t['summary']}")
        if o["text"]:
            lines.append(f"\nСейчас:\n{o['text'][:1500]}")
        lines.append("\nНапишите текст ответа сообщением в этот чат или возьмите черновик. "
                     "Сначала будет предпросмотр, без «Отправить» ничего не уйдёт.")
        return "\n".join(lines), [[_btn("📝 Черновик", f"p:od:{o['id']}"), _btn("✖️ Отмена", f"p:oc:{o['id']}")]]

    def _preview(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        kb = []
        if self.st.get("can_send"):
            kb.append([_btn("✅ Отправить", f"p:os:{o['id']}")])
        kb.append([_btn("✏️ Изменить", f"p:oe:{o['id']}"), _btn("✖️ Отмена", f"p:oc:{o['id']}")])
        return o["preview"] or "", kb

    # ---------- Bot API ----------
    async def show(self) -> None:
        """Правка панели на месте (без звука). Если править нечего — новая панель без звука."""
        text, kb = self.render()
        mid = self.st.get("msg_id")
        if mid:
            try:
                await self.bot.call("editMessageText", chat_id=self.bot.owner, message_id=mid, text=text,
                                    reply_markup=kb, disable_web_page_preview=True)
                self.st["rendered_at"] = db.now()
                self.save()
                return
            except RuntimeError as e:
                if "not modified" in str(e):
                    self.st["rendered_at"] = db.now()
                    self.save()
                    return
                log.warning("Панель не отредактировалась (%s), присылаю заново", e)
        await self._post(text, kb, sound=False)

    async def repost(self, sound: bool) -> None:
        """Удалить старую панель и прислать новую: так приходит уведомление."""
        text, kb = self.render()
        await self._post(text, kb, sound=sound)

    async def _post(self, text: str, kb: dict, sound: bool) -> None:
        old = self.st.get("msg_id")
        res = await self.bot.call("sendMessage", chat_id=self.bot.owner, text=text, reply_markup=kb,
                                  disable_web_page_preview=True, disable_notification=not sound)
        self.st["msg_id"] = res["message_id"]
        self.st["rendered_at"] = db.now()
        self.save()
        if old and old != res["message_id"]:
            await self.drop_message(old)

    async def drop_message(self, mid: int) -> None:
        """Удалить сообщение; старше 48 ч Telegram удалить не даёт — тогда убрать текст и кнопки."""
        try:
            await self.bot.call("deleteMessage", chat_id=self.bot.owner, message_id=mid)
        except RuntimeError:
            try:
                await self.bot.call("editMessageText", chat_id=self.bot.owner, message_id=mid,
                                    text="⤵️ Панель обновлена, она ниже.", reply_markup={"inline_keyboard": []})
            except RuntimeError:
                pass

    async def maybe_refresh(self) -> None:
        if self.st.get("msg_id") and db.now() - (self.st.get("rendered_at") or 0) >= REFRESH_EVERY:
            await self.show()

    # ---------- нажатия ----------
    async def on_callback(self, data: str, cq: dict) -> None:
        parts = data.split(":")
        act = parts[1] if len(parts) > 1 else ""
        arg = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else None
        toast = ""
        async with self.lock:
            if act == "noop":
                await self._answer(cq)
                return
            self.st["flash"] = []
            st = self.st
            if act == "r" and arg:
                n = await self.bot.ack([arg])
                toast = "Прочитано" if n else "Уже прочитано"
                if st["view"] == "detail":
                    st["view"] = "list"
            elif act == "ra":
                ids = [i.nid for i in self.items() if i.imp <= 2]
                n = await self.bot.ack(ids)
                self.flash(f"✅ Прочитано неважных: {n}")
            elif act == "i" and arg:
                st.update(view="detail", item=arg)
            elif act == "b":
                st["view"] = "list"
            elif act == "f" and len(parts) > 2 and parts[2] in dict(FILTERS):
                st.update(filter=parts[2], page=0, view="list")
            elif act == "pg" and arg is not None:
                st.update(page=arg, view="list")
            elif act == "u":
                st["view"] = "list" if st["view"] not in ("reply", "preview") else st["view"]
            elif act == "x":
                self.conn.execute("UPDATE alerts SET dismissed=1 WHERE dismissed=0")
            elif act in ("a", "d") and arg:
                toast = await self._start_reply(arg, use_draft=(act == "d"))
            elif act == "od" and arg:
                toast = await self._use_draft(arg)
            elif act == "os" and arg:
                if self.replies.confirm(arg):
                    o = self.replies.row(arg)
                    self.flash(f"⏳ Ответ → {self.replies.who(o['target_id'])}: в очереди на отправку")
                    st.update(view="list", oid=None)
                    toast = "Отправляю"
                else:
                    toast = "Уже отправлено или отменено"
                    st["view"] = "list"
            elif act == "oe" and arg:
                o = self.replies.row(arg)
                if o and o["status"] == "draft":
                    st.update(view="reply", oid=arg)
            elif act == "oc" and arg:
                if self.replies.cancel(arg):
                    self.flash("✖️ Ответ отменён, ничего не отправлено")
                st.update(view="list", oid=None)
            elif act == "or" and arg:
                if self.replies.retry(arg):
                    st["retry"] = None
                    await self._to_preview(arg)
            await self._answer(cq, toast)
            if cq.get("message", {}).get("message_id") not in (None, st.get("msg_id")):
                await self.drop_message(cq["message"]["message_id"])  # кнопка со старой панели
            await self.show()

    async def _answer(self, cq, text=""):
        try:
            await self.bot.call("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        except RuntimeError:
            pass

    async def _start_reply(self, nid: int, use_draft: bool) -> str:
        target = self.replies.target_of_notif(nid)
        why = self.replies.block(target)
        if why:
            return f"Нельзя ответить: {why}"
        self.replies.cancel_if_empty(self.st.get("oid"))
        oid = self.replies.new_draft(target)
        self.st.update(view="reply", oid=oid)
        if use_draft:
            return await self._use_draft(oid)
        return ""

    async def _use_draft(self, oid: int) -> str:
        o = self.replies.row(oid)
        if not o or o["status"] != "draft":
            self.st["view"] = "list"
            return "Уже не актуально"
        draft = await self.replies.take_draft(oid)
        if not draft:
            self.st.update(view="reply", oid=oid)
            return "Черновика нет: напишите текст сообщением"
        self.replies.set_text(oid, draft)
        await self._to_preview(oid)
        return ""

    async def _to_preview(self, oid: int) -> None:
        _, can_send = await self.replies.build_preview(oid)
        self.st.update(view="preview", oid=oid, can_send=can_send)

    # ---------- текст от Глеба ----------
    async def on_text(self, text: str) -> None:
        async with self.lock:
            self.st["flash"] = []
            o = self.replies.row(self.st.get("oid")) if self.st["view"] == "reply" else None
            if o and o["status"] == "draft":
                self.replies.set_text(o["id"], text)
                await self._to_preview(o["id"])
            else:
                self.flash("Чтобы ответить, нажмите ✍️ у нужной строки, потом пишите текст.")
            await self.show()
