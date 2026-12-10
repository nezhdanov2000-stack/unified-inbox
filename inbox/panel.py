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
SRC_NAME = {"telegram": "Telegram", "whatsapp": "WhatsApp", "line": "LINE"}
IMP_DOT = ("🔴", "🟡", "⚪")
IMP_LABEL = ("🔴 Важное", "🟡 Среднее", "⚪ Неважное")
GROUP_WORDS = (("важное", "важных", "важных"), ("среднее", "средних", "средних"),
               ("неважное", "неважных", "неважных"))


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many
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

    def button(self) -> str:
        """Подпись кнопки в списке: цвет важности, источник, кто, давно ли, о чём."""
        name = self.name.split(" (")[0]
        if len(name) > 14:
            name = name.split()[0]
        name = name if len(name) <= 16 else name[:15] + "…"
        return f"{IMP_DOT[group_of(self.imp)]}{src_icon(self.last['source'])} {name} · {age(self.first_ts)} · {self.topic}"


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
        return self.filtered_by(items, self.st["filter"])

    @staticmethod
    def filtered_by(items: list[Item], f: str) -> list[Item]:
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
            h = "📥 Всё разобрано ✨"
        else:
            parts = [f"{icon} {n} {plural(n, *GROUP_WORDS[g])}" for g, (icon, n) in
                     enumerate(zip(("🔴", "🟡", "⚪"), cnt)) if n]
            h = "📥 Ждут: " + " · ".join(parts)
        waiting = self.conn.execute(
            "SELECT COUNT(*) FROM messages WHERE eval_status='не оценено'").fetchone()[0]
        if waiting:
            h += f"\n⏳ Ещё оцениваются: {waiting}"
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
        if view == "detail":
            text, kb = self._detail(next(i for i in items if i.nid == self.st["item"]))
        elif view == "reply":
            text, kb = self._reply_prompt()
        elif view == "preview":
            text, kb = self._preview()
        elif view == "filters":
            text, kb = self._filters(items)
        else:
            text, kb = self._list(items)
        if view == "list":  # в карточке и ответе итог только мешает
            text = self.header(items) + ("\n\n" + text if text else "")
        if self.alerts():
            kb.append([_btn("✓ Понял, убрать предупреждение", "p:x")])
        full = ("\n".join(top) + "\n\n" if top else "") + text
        if len(full) > MAX_LEN:
            full = full[:MAX_LEN - 1] + "…"
        return full, {"inline_keyboard": kb}

    def _list(self, items: list[Item]) -> tuple[str, list]:
        shown = self.filtered(items)
        pages = max(1, (len(shown) + PAGE - 1) // PAGE)
        page = self.st["page"] = min(max(0, self.st["page"]), pages - 1)
        f = self.st["filter"]
        lines = []
        kb = []
        retry = self.st.get("retry")
        if retry and (o := self.replies.row(retry)) and o["status"] == "error":
            kb.append([_btn("🔁 Отправить неудавшийся ответ ещё раз", f"p:or:{retry}")])
        if f != "all":
            lines.append(f"Показаны: {dict(FILTERS)[f]} ({len(shown)})")
        if shown:
            lines.append("Нажмите на сообщение, чтобы открыть его и ответить.")
        elif items:
            lines.append("В этом разделе пусто.")
        for it in shown[page * PAGE:(page + 1) * PAGE]:
            kb.append([_btn(it.button(), f"p:i:{it.nid}")])
        if pages > 1:
            lines.append(f"Страница {page + 1} из {pages}")
            kb.append([_btn("◀️ Назад" if page > 0 else " ", f"p:pg:{page - 1}" if page > 0 else "p:noop"),
                       _btn("Дальше ▶️" if page < pages - 1 else " ",
                            f"p:pg:{page + 1}" if page < pages - 1 else "p:noop")])
        bottom = [_btn(f"🔽 Показать: {dict(FILTERS)[f]}", "p:fm"), _btn("🔄 Обновить", "p:u")]
        kb.append(bottom)
        if any(i.imp <= 2 for i in shown):
            kb.append([_btn("⚪ Неважное — пометить прочитанным", "p:ra")])
        return "\n".join(lines), kb

    def _filters(self, items: list[Item]) -> tuple[str, list]:
        kb = []
        for k, title in FILTERS:
            n = len(self.filtered_by(items, k))
            mark = "✓ " if k == self.st["filter"] else ""
            kb.append([_btn(f"{mark}{title} ({n})", f"p:f:{k}")])
        kb.append([_btn("⬅️ К списку", "p:b")])
        return "Что показывать?", kb

    def _detail(self, it: Item) -> tuple[str, list]:
        last = it.last
        meta = db.loads(last.get("meta"), {}) or {}
        when = datetime.fromtimestamp(last["ts"])
        day = "сегодня" if when.date() == datetime.now().date() else when.strftime("%d.%m")
        src = SRC_NAME.get(last["source"], f"почта · {last['source']}")
        lines = [f"{IMP_LABEL[group_of(it.imp)]} · {src_icon(last['source'])} {src}"
                 + (f" · {it.category}" if it.category and it.category != "прочее" else ""),
                 f"От: {last['sender']}",
                 f"Пришло: {day} в {when:%H:%M} ({age(it.first_ts)} назад)"]
        if meta.get("subject"):
            lines.append(f"Тема письма: {meta['subject']}")
        first_text = (it.msgs[0]["text"] or "").strip()
        if last.get("summary") and last["summary"].strip() not in first_text:
            lines += ["", f"💡 {last['summary']}"]
        if last.get("lesson"):
            lines.append(f"📅 Занятие: {lesson_str(last['lesson'])}")
        body = []
        for m in it.msgs:
            t = (m["text"] or "").strip()
            if m.get("media_text"):
                t = (t + "\n" if t else "") + m["media_text"]
            if meta.get("subject") and t.startswith(f"Тема: {meta['subject']}"):
                t = t[len(f"Тема: {meta['subject']}"):].strip()
            body.append(t if len(it.msgs) == 1 else f"[{datetime.fromtimestamp(m['ts']):%H:%M}] {t}")
        draft = last.get("draft")
        tail = [f"\n📝 Черновик ответа:\n{draft}"] if draft else []
        room = MAX_LEN - 500 - sum(len(x) + 1 for x in lines + tail)
        text = "\n".join(body).strip()
        if len(text) > room:
            text = text[:max(200, room)] + "\n…(дальше обрезано)"
        lines += ["", "💬 Сообщение:", text or "(без текста)"] + tail
        kb = []
        if self.replies.replyable(it.nid):
            row = [_btn("✍️ Ответить", f"p:a:{it.nid}")]
            if draft:
                row.append(_btn("📝 Ответить черновиком", f"p:d:{it.nid}"))
            kb.append(row)
        kb.append([_btn("👁 Прочитано, убрать из списка", f"p:r:{it.nid}")])
        kb.append([_btn("⬅️ К списку", "p:b")])
        return "\n".join(lines), kb

    def _reply_prompt(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        t = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        where = "в Telegram" if o["source"] == "telegram" else f"письмом с ящика {o['source']}"
        lines = [f"✍️ Отвечаем: {short_name(t['sender']) if t else o['target_id']} ({where})"]
        if t and (t["topic"] or t["summary"]):
            lines.append(f"На сообщение: {t['topic'] or t['summary']}")
        if o["text"]:
            lines.append(f"\nСейчас написано:\n{o['text'][:1500]}")
        lines += ["", "Напишите ответ обычным сообщением прямо сюда, в этот чат.",
                  "Перед отправкой я покажу, как он будет выглядеть — без вашего «Отправить» ничего не уйдёт."]
        return "\n".join(lines), [[_btn("📝 Взять черновик", f"p:od:{o['id']}")],
                                  [_btn("⬅️ Не отвечать", f"p:oc:{o['id']}")]]

    def _preview(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        kb = []
        if self.st.get("can_send"):
            kb.append([_btn("✅ Отправить", f"p:os:{o['id']}")])
        kb.append([_btn("✏️ Переписать", f"p:oe:{o['id']}"), _btn("✖️ Не отправлять", f"p:oc:{o['id']}")])
        return (o["preview"] or "").replace("👁 Предпросмотр ответа", "👀 Так уйдёт ответ — проверьте:", 1), kb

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
                it = next((i for i in self.items() if i.nid == arg), None)
                n = await self.bot.ack([arg])
                toast = "Убрано из списка" if n else "Уже прочитано"
                if n and it:
                    self.flash(f"👁 Прочитано: {it.name}")
                st["view"] = "list"
            elif act == "ra":
                ids = [i.nid for i in self.items() if i.imp <= 2]
                n = await self.bot.ack(ids)
                self.flash(f"⚪ Неважное помечено прочитанным: {n}")
            elif act == "i" and arg:
                st.update(view="detail", item=arg)
            elif act == "b":
                st["view"] = "list"
            elif act == "fm":
                st["view"] = "filters"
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
                    self.flash(f"⏳ Отправляю ответ: {short_name(self.replies.who(o['target_id']))}…")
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
                    self.flash("✖️ Ответ не отправлен")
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
                self.flash("💡 Чтобы ответить, откройте сообщение в списке и нажмите «✍️ Ответить».")
            await self.show()
