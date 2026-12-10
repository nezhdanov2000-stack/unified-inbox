"""Панель бота: одно сообщение вместо стопки уведомлений (HTML-разметка Telegram).

Виды (всё в одном сообщении, переходы — правкой):
- «главная»: сколько ждёт ответа в каждом источнике (Telegram, WhatsApp, LINE,
  каждый почтовый ящик), кнопки ящиков, «🔴 Всё важное», «🗂 По темам»;
- «список» ящика или темы: текстом, по группам важности (кто, сколько ждёт, тема),
  под ним кнопки-номера сеткой, как цифровая клавиатура, чтобы открыть сообщение; «☑️ Выбрать» превращает
  номера в чекбоксы «☐ / ☑», и выбранное можно разом прочитать или (письма) убрать
  в корзину — корзина после экрана подтверждения;
- «карточка»: от кого, когда, суть, текст, черновик; ✍️ ответить, 📝 черновиком,
  👁 прочитано, ⬅️ назад;
- ввод ответа и предпросмотр «Отправить / Переписать / Не отправлять»;
- встречи: в карточке «Вариант N», «Согласиться», «Свой ответ», «Пропустить»; вариант
  становится черновиком ответа (дальше обычный предпросмотр), для WhatsApp и LINE —
  текст для копирования; «📅 Поставить в календарь» → экран подтверждения → событие;
- «💸 Напоминание об оплате» (строка payment_reminder от Daily Tracker): черновик,
  «Отправить» (→ обычный предпросмотр) / «Изменить» / «Не надо»;
- в карточке ученика один раз на чат: «👩‍🎓 Это ученик …?» → Да / Нет / Выбрать (лист «Контакты»).

Звук: новое входящее или повтор важного — старая панель удаляется и присылается новая
(для важности 1–2 без звука). Нажатия кнопок и текст от Глеба — только правка панели.
"""
import asyncio
import html
import json
import logging
import re
from datetime import datetime
from urllib.parse import quote

from . import actions, db, exchange, gcal, mail_trash, outbox, pending
from . import meeting as mtg
from .pipeline import lesson_str
from .sheets import with_retry

log = logging.getLogger("notifier.panel")

PAGE = 8
MAX_LEN = 4000
OPEN_STATES = ("pending", "active", "digest")
FILTERS = [("imp", "🔴 Всё важное"), ("pupils", "👩‍🎓 Ученики"), ("study", "🎓 Учёба"),
           ("work", "💼 Работа"), ("personal", "🏠 Личное"), ("other", "📦 Прочее")]
FILTER_CAT = {"pupils": "ученики", "study": "учёба", "work": "работа", "personal": "личное", "other": "прочее"}
GROUPS = [("🔴", "Важные"), ("🟡", "Средние"), ("⚪", "Неважные")]  # 4–5, 3, 1–2
SRC_ICON = {"telegram": "✈️", "whatsapp": "🟢", "line": "💚"}
SRC_NAME = {"telegram": "Telegram", "whatsapp": "WhatsApp", "line": "LINE", "mailru": "Mail.ru", "icloud": "iCloud"}
SRC_ORDER = {"telegram": 0, "whatsapp": 1, "line": 2}
IMP_LABEL = ("🔴 <b>Важное</b>", "🟡 <b>Среднее</b>", "⚪ <b>Неважное</b>")
GROUP_WORDS = (("важное", "важных", "важных"), ("среднее", "средних", "средних"),
               ("неважное", "неважных", "неважных"))
CLOSED = ("отвечено", "увидено", TRASHED := "в корзине")
REFRESH_EVERY = 10 * 60  # «сколько ждёт» устаревает — тихо обновлять

e = html.escape


def plural(n: int, one: str, few: str, many: str) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def src_icon(source: str) -> str:
    return SRC_ICON.get(source, "✉️")


def src_name(source: str) -> str:
    """gmail-main → «Gmail main», mailru → «Mail.ru»."""
    if source in SRC_NAME:
        return SRC_NAME[source]
    if source.startswith("gmail-"):
        return "Gmail " + source[6:]
    return source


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


def counts_line(items) -> str:
    cnt = [0, 0, 0]
    for i in items:
        cnt[group_of(i.imp)] += 1
    return " · ".join(f"{icon} {n} {plural(n, *GROUP_WORDS[g])}"
                      for g, (icon, n) in enumerate(zip(("🔴", "🟡", "⚪"), cnt)) if n)


# Цвет кнопок (Bot API 9.4): у цветной кнопки сплошная заливка, она читается на любых обоях.
RED, BLUE, GREEN = "danger", "primary", "success"


def grid(btns: list, per_row: int = 4) -> list[list]:
    """Ровная сетка, как цифровая клавиатура: строки поровну (8 → 4+4, 7 → 4+3, 5 → 3+2)."""
    if not btns:
        return []
    rows = -(-len(btns) // per_row)
    size = -(-len(btns) // rows)
    return [btns[i:i + size] for i in range(0, len(btns), size)]


def _btn(text, data, style=None):
    b = {"text": text, "callback_data": data}
    if style:
        b["style"] = style
    return b


MEETING_KIND = {"lesson": "занятие", "interview": "собеседование", "personal": "встреча", "other": "встреча"}
MEETING_ICON = {"свободно": "🟢", "конфликт": "🔴", "неясно": "⚪"}


def meeting_block(data: dict) -> str:
    """Блок «📅 Встреча» в карточке: что предлагают, что занято, варианты, пояс."""
    m, a = data.get("meeting") or {}, data.get("analysis") or {}
    st = a.get("status") or "неясно"
    lines = [f"📅 <b>Встреча</b> · {MEETING_KIND.get(m.get('kind'), 'встреча')} · {MEETING_ICON.get(st, '')} {st}",
             f"Предлагают: {e(mtg.proposed_str(m))}"]
    if a.get("conflict_text"):
        lines.append(f"Занято: {e(a['conflict_text'])}")
    if a.get("tz_assumed"):
        lines.append(f"Пояс: {e(a['tz_assumed'])} (уверенность: {e(a.get('tz_confidence') or '?')})")
    if a.get("options"):
        lines.append("Варианты (Бангкок): " + "; ".join(e(mtg.option_str(o)) for o in a["options"]))
    if a.get("note"):
        lines.append(f"<i>{e(a['note'])}</i>")
    return "\n".join(lines)


class Item:
    def __init__(self, n, msgs: list[dict]):
        self.nid = n["id"]
        self.imp = n["importance"]
        self.state = n["state"]
        self.msgs = msgs
        self.last = msgs[-1]
        self.src = self.last["source"]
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
        self.meeting = next((d for m in reversed(msgs) if (d := db.loads(m.get("meeting"), None))), None)

    @property
    def short(self) -> str:
        """Имя для маленькой кнопки: «Аня», «Kosin», «K PLUS»."""
        name = self.name.split(" (")[0]
        if len(name) > 12:
            name = name.split()[0]
        return name if len(name) <= 12 else name[:11] + "…"


class Panel:
    def __init__(self, bot):
        self.bot = bot
        self.conn = bot.conn
        self.replies = bot.replies
        self.lock = asyncio.Lock()
        st = db.loads(db.kv_get(self.conn, "panel"), {}) or {}
        self.st = {"msg_id": None, "view": "home", "scope": None, "page": 0, "item": None, "oid": None,
                   "flash": [], "retry": None, "can_send": False, "rendered_at": 0, **st}
        if self.st["view"] == "list" and not self.st.get("scope"):
            self.st["view"] = "home"  # состояние от прошлой версии панели

    def save(self) -> None:
        db.kv_set(self.conn, "panel", json.dumps(self.st, ensure_ascii=False))

    def flash(self, line: str) -> None:
        self.st["flash"] = (self.st.get("flash") or [])[-3:] + [line]

    def go_home(self) -> None:
        self.st.update(view="home", scope=None, page=0, item=None, sel=None)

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
            if not msgs or all(m["status"] in CLOSED for m in msgs):
                continue
            out.append(Item(n, msgs))
        out.sort(key=lambda it: (group_of(it.imp), -it.imp, it.first_ts))
        return out

    @staticmethod
    def in_scope(items: list[Item], scope: str | None) -> list[Item]:
        if not scope:
            return items
        kind, _, val = scope.partition(":")
        if kind == "src":
            return [i for i in items if i.src == val]
        if val == "imp":
            return [i for i in items if i.imp >= 4]
        if val == "other":
            return [i for i in items if i.category in (None, "прочее")]
        return [i for i in items if i.category == FILTER_CAT.get(val)]

    def scope_title(self, scope: str) -> str:
        kind, _, val = scope.partition(":")
        if kind == "src":
            return f"{src_icon(val)} <b>{e(src_name(val))}</b>"
        return f"<b>{e(dict(FILTERS).get(val, val))}</b>"

    def alerts(self):
        return self.conn.execute("SELECT * FROM alerts WHERE dismissed=0 ORDER BY id").fetchall()

    def sources(self, items: list[Item]) -> list[tuple[str, list[Item]]]:
        by: dict[str, list[Item]] = {}
        for i in items:
            by.setdefault(i.src, []).append(i)
        return sorted(by.items(), key=lambda kv: (SRC_ORDER.get(kv[0], 3),
                                                  -sum(1 for i in kv[1] if i.imp >= 4), kv[0]))

    # ---------- отрисовка ----------
    def render(self) -> tuple[str, dict]:
        items = self.items()
        view = self.st["view"]
        if view in ("detail", "trash") and not any(i.nid == self.st["item"] for i in items):
            view = self.st["view"] = "list" if self.st.get("scope") else "home"
        if view in ("list", "mtrash") and (not self.st.get("scope") or not self.in_scope(items, self.st["scope"])):
            self.go_home()
            view = "home"
        if view in ("reply", "preview"):
            o = self.replies.row(self.st.get("oid"))
            if not o or o["status"] != "draft":
                view = self.st["view"] = "list" if self.st.get("scope") else "home"
        top = [f"⚠️ <b>{e(a['text'].lstrip('⚠️ '))}</b>" for a in self.alerts()]
        top += [e(f) for f in (self.st.get("flash") or [])]
        if view == "detail":
            text, kb = self._detail(next(i for i in items if i.nid == self.st["item"]))
        elif view == "reply":
            text, kb = self._reply_prompt()
        elif view == "preview":
            text, kb = self._preview()
        elif view == "cal":
            text, kb = self._cal()
        elif view == "copy":
            text, kb = self._copy()
        elif view == "pay":
            text, kb = self._pay()
        elif view == "payedit":
            text, kb = self._pay_edit()
        elif view == "role":
            text, kb = self._role()
        elif view == "pick":
            text, kb = self._pick()
        elif view == "mtrash":
            text, kb = self._multi_trash_confirm(items)
        elif view == "trash":
            text, kb = self._trash_confirm(next(i for i in items if i.nid == self.st["item"]))
        elif view == "topics":
            text, kb = self._topics(items)
        elif view == "list":
            text, kb = self._list(items)
        else:
            text, kb = self._home(items)
        if self.alerts():
            kb.append([_btn("✓ Понял, убрать предупреждение", "p:x", RED)])
        full = ("\n".join(top) + "\n\n" if top else "") + text
        if len(full) > MAX_LEN:  # не должно случаться: тексты режутся заранее
            full = e(re.sub(r"<[^>]+>", "", html.unescape(full))[:MAX_LEN - 1]) + "…"
        return full, {"inline_keyboard": kb}

    def _waiting_line(self) -> str:
        n = self.conn.execute("SELECT COUNT(*) FROM messages WHERE eval_status='не оценено'").fetchone()[0]
        return f"\n⏳ <i>Ещё оцениваются: {n}</i>" if n else ""

    def _calendar_section(self) -> tuple[list[str], list]:
        """Согласованные встречи, которые ещё не в календаре."""
        lines, kb = [], []
        for p in pending.actionable(self.conn):
            who = short_name(p["who"])
            if p["action"] == "cancel":
                orig = p.get("original") or {}
                lines.append(f"🗑 {e(who)}: отмена урока {e(orig.get('date') or '')}. Убрать из календаря?")
                kb.append([_btn(f"🗑 Убрать урок: {who}", f"p:mc:{p['id']}", RED)])
                continue
            slot = pending.slot_str(p["slot"]) if p.get("slot") else "?"
            if p["agreed_by"] == "them":
                lines.append(f"📅 {e(who)}: подтвердил {e(slot)}. Поставить в календарь?")
            else:
                lines.append(f"📅 {e(who)}: вы согласились на {e(slot)}. Поставить в календарь?")
            kb.append([_btn(f"📅 Поставить в календарь: {who}", f"p:mc:{p['id']}", GREEN)])
        return lines, kb

    def _pay_section(self) -> tuple[list[str], list]:
        lines, kb = [], []
        for r in exchange.reminders(self.conn):
            who = exchange.student_name(r["student_id"]) or r["who"] or r["id"]
            lines.append(f"💸 {e(who)}: напомнить об оплате — {e(words(r['summary'] or '', 12))}"
                         + ("" if r["draft"] is not None else " <i>(черновик готовится)</i>"))
            kb.append([_btn(f"💸 Напоминание: {short_name(who)}", f"p:pv:{r['id']}", BLUE)])
        return lines, kb

    def _home(self, items: list[Item]) -> tuple[str, list]:
        cal_lines, cal_kb = self._calendar_section()
        pay_lines, pay_kb = self._pay_section()
        if pay_lines:
            cal_lines, cal_kb = cal_lines + pay_lines, cal_kb + pay_kb
        if not items:
            text = "📥 <b>Входящие</b>\n\nВсё разобрано ✨ Новое появится здесь." + self._waiting_line()
            if cal_lines:
                text += "\n\n" + "\n".join(cal_lines)
            return text, cal_kb + [[_btn("🔄 Обновить", "p:u")]]
        lines = [f"📥 <b>Ждут ответа: {len(items)}</b>", counts_line(items), ""]
        if cal_lines:
            lines = cal_lines + [""] + lines
        kb, row = list(cal_kb), []
        for src, its in self.sources(items):
            imp = sum(1 for i in its if i.imp >= 4)
            mark = f"  🔴 {imp}" if imp else ""
            lines.append(f"{src_icon(src)} <b>{e(src_name(src))}</b> — {len(its)}{mark}")
            row.append(_btn(f"{src_icon(src)} {src_name(src)} · {len(its)}", f"p:s:{src}", RED if imp else BLUE))
            if len(row) == 2:
                kb.append(row)
                row = []
        if row:
            kb.append(row)
        lines.append("\nВыберите, что открыть 👇" + self._waiting_line())
        imp = sum(1 for i in items if i.imp >= 4)
        extra = []
        if imp:
            extra.append(_btn(f"🔴 Всё важное · {imp}", "p:f:imp", RED))
        extra.append(_btn("🗂 По темам", "p:t", BLUE))
        kb.append(extra)
        low = sum(1 for i in items if i.imp <= 2)
        if low:
            kb.append([_btn(f"⚪ Прочитать всё неважное ({low})", "p:ra", GREEN)])
        kb.append([_btn("🔄 Обновить", "p:u")])
        return "\n".join(lines), kb

    def _topics(self, items: list[Item]) -> tuple[str, list]:
        kb = []
        for k, title in FILTERS[1:]:
            n = len(self.in_scope(items, f"f:{k}"))
            kb.append([_btn(f"{title} · {n}", f"p:f:{k}" if n else "p:noop", BLUE if n else None)])
        kb.append([_btn("⬅️ На главную", "p:h")])
        return "🗂 <b>По темам</b>\n\nТемы определяет Claude при оценке сообщения.", kb

    def _list(self, items: list[Item]) -> tuple[str, list]:
        scope = self.st["scope"]
        shown = self.in_scope(items, scope)
        pages = max(1, (len(shown) + PAGE - 1) // PAGE)
        page = self.st["page"] = min(max(0, self.st["page"]), pages - 1)
        lines = [f"{self.scope_title(scope)} · ждут {len(shown)}"]
        if scope.startswith("src:") and (acc := self.replies.mail.get(scope[4:])):
            lines.append(f"<i>{e(acc.user)}</i>")
        kb = []
        sel = self._selection(shown)
        retry = self.st.get("retry")
        if retry and (o := self.replies.row(retry)) and o["status"] == "error":
            kb.append([_btn("🔁 Отправить неудавшийся ответ ещё раз", f"p:or:{retry}", RED)])
        cross = not scope.startswith("src:")
        cur_group, nums = None, []
        for num, it in enumerate(shown[page * PAGE:(page + 1) * PAGE], start=page * PAGE + 1):
            g = group_of(it.imp)
            if g != cur_group:
                icon, title = GROUPS[g]
                lines.append(f"\n{icon} <b>{title}</b>")
                cur_group = g
            src = f"{src_icon(it.src)} " if cross else ""
            cal = "📅 " if it.meeting else ""
            lines.append(f"<b>{num}. {src}{e(it.name)}</b> · <i>{age(it.first_ts)}</i>\n      {cal}{e(it.topic)}")
            if sel is None:
                nums.append(_btn(str(num), f"p:i:{it.nid}", RED if it.imp >= 4 else BLUE))
            else:
                on = it.nid in sel
                nums.append(_btn(f"{'☑' if on else '☐'} {num}", f"p:sx:{it.nid}", GREEN if on else None))
        if sel is None:
            lines.append("\nНажмите номер, чтобы открыть 👇")
        else:
            lines.append(f"\n☑️ <b>Выбор:</b> отметьте номера 👇 Выбрано: {len(sel)}")
        if pages > 1:
            lines[-1] += f"  <i>(стр. {page + 1} из {pages})</i>"
        kb += grid(nums)
        nav = []
        if page > 0:
            nav.append(_btn("◀️ Назад", f"p:pg:{page - 1}"))
        if page < pages - 1:
            nav.append(_btn("Дальше ▶️", f"p:pg:{page + 1}"))
        if nav:
            kb.append(nav)
        if sel is not None:
            page_ids = [it.nid for it in shown[page * PAGE:(page + 1) * PAGE]]
            all_on = bool(page_ids) and all(n in sel for n in page_ids)
            kb.append([_btn("☐ Снять на странице" if all_on else "☑ Все на странице", "p:sa"),
                       _btn("✖️ Отмена", "p:sc")])
            if sel:
                row = [_btn(f"👁 Прочитать ({len(sel)})", "p:sr", GREEN)]
                n_trash = len(self._trashable(shown, sel))
                if n_trash:
                    row.append(_btn(f"🗑 В корзину ({n_trash})", "p:st", RED))
                kb.append(row)
            return "\n".join(lines), kb
        # прочитать или убрать несколько — через «Выбрать»; «всё неважное» осталось только на главной
        kb.append([_btn("☑️ Выбрать", "p:sm", BLUE)])
        kb.append([_btn("⬅️ На главную", "p:h"), _btn("🔄 Обновить", "p:u")])
        return "\n".join(lines), kb

    # ---------- выбор нескольких ----------
    def _selection(self, shown: list[Item]) -> list[int] | None:
        """Выбранные строки (None — режим выбора выключен). Пропавшие из списка выкидываются."""
        sel = self.st.get("sel")
        if sel is None:
            return None
        ids = {i.nid for i in shown}
        sel = self.st["sel"] = [n for n in sel if n in ids]
        return sel

    def _trashable(self, shown: list[Item], sel: list[int]) -> list[Item]:
        return [i for i in shown if i.nid in sel and self.replies.can_trash(i.last)]

    def _multi_trash_confirm(self, items: list[Item]) -> tuple[str, list]:
        shown = self.in_scope(items, self.st.get("scope"))
        its = self._trashable(shown, self._selection(shown) or [])
        if not its:
            self.st["view"] = "list"
            return self._list(items)
        n = sum(len([m for m in i.msgs if m["status"] not in CLOSED]) for i in its)
        lines = [f"🗑 <b>Переместить в корзину: {n} {plural(n, 'письмо', 'письма', 'писем')}?</b>", ""]
        for i in its[:15]:
            subj = (db.loads(i.last.get("meta"), {}) or {}).get("subject") or "(без темы)"
            lines.append(f"✉️ {e(src_name(i.src))} · <b>{e(i.name)}</b> — {e(words(subj, 8))}")
        if len(its) > 15:
            lines.append(f"…и ещё {len(its) - 15}")
        skipped = len(self.st.get("sel") or []) - len(its)
        if skipped:
            lines.append(f"\n<i>Сообщения из мессенджеров ({skipped}) в корзину не идут: их можно только прочитать.</i>")
        lines += ["", "<i>Навсегда ничего не удаляется: письма можно вернуть из «Корзины» ящика "
                      "(Gmail хранит её 30 дней).</i>"]
        return "\n".join(lines), [[_btn(f"🗑 Да, в корзину ({n})", "p:sty", RED)],
                                   [_btn("⬅️ Назад к выбору", "p:sb")]]

    async def _trash_selected(self) -> str:
        shown = self.in_scope(self.items(), self.st.get("scope"))
        its = self._trashable(shown, self._selection(shown) or [])
        ok, errs = 0, []
        for it in its:
            self.st["flash"] = []
            res = await self._trash(it.nid)
            if res == "Перемещено в корзину":
                ok += 1
            else:
                errs.append(f"❌ {it.name}: " + ("; ".join(self.st.get("flash") or []) or res))
        self.st["flash"] = ([f"🗑 В корзине: {ok} из {len(its)}"] + errs)[-4:]
        self.st.update(view="list", sel=None)
        return "Готово" if not errs else "Не всё получилось"

    def _detail(self, it: Item) -> tuple[str, list]:
        last = it.last
        meta = db.loads(last.get("meta"), {}) or {}
        when = datetime.fromtimestamp(last["ts"])
        day = "сегодня" if when.date() == datetime.now().date() else when.strftime("%d.%m")
        cat = f" · <i>{e(it.category)}</i>" if it.category and it.category != "прочее" else ""
        lines = [f"{IMP_LABEL[group_of(it.imp)]} · {src_icon(it.src)} {e(src_name(it.src))}{cat}", "",
                 f"👤 <b>{e(last['sender'])}</b>",
                 f"🕐 {day} в {when:%H:%M} · ждёт {age(it.first_ts)}"]
        if meta.get("subject"):
            lines.append(f"📨 <b>Тема письма:</b> {e(meta['subject'])}")
        first_text = (it.msgs[0]["text"] or "").strip()
        if last.get("summary") and last["summary"].strip() not in first_text:
            lines += ["", f"💡 <i>{e(last['summary'])}</i>"]
        if it.meeting:
            lines += ["", meeting_block(it.meeting)]
        elif last.get("lesson"):
            lines.append(f"📅 <b>Занятие:</b> {e(lesson_str(last['lesson']))}")
        body = []
        for m in it.msgs:
            t = (m["text"] or "").strip()
            if m.get("media_text"):
                t = (t + "\n" if t else "") + m["media_text"]
            if meta.get("subject") and t.startswith(f"Тема: {meta['subject']}"):
                t = t[len(f"Тема: {meta['subject']}"):].strip()
            body.append(t if len(it.msgs) == 1 else f"[{datetime.fromtimestamp(m['ts']):%H:%M}] {t}")
        draft = (last.get("draft") or "").strip()
        draft_part = f"\n\n📝 <b>Черновик ответа:</b>\n<blockquote>{e(draft[:1200])}</blockquote>" if draft else ""
        head = "\n".join(lines)
        room = MAX_LEN - 300 - len(head) - len(draft_part)
        text = "\n".join(body).strip() or "(без текста)"
        if len(e(text)) > room:
            text = text[:max(200, room * 2 // 3)] + "\n…(дальше обрезано)"
        quote = "blockquote expandable" if len(text) > 600 else "blockquote"
        full = f"{head}\n\n💬 <b>Сообщение:</b>\n<{quote}>{e(text)}</blockquote>{draft_part}"
        q_line, q_kb = self._contact_question(it)
        if q_line:
            lines += ["", q_line]
            head = "\n".join(lines)
            room = MAX_LEN - 300 - len(head) - len(draft_part)
            full = f"{head}\n\n💬 <b>Сообщение:</b>\n<{quote}>{e(text)}</blockquote>{draft_part}"
        kb = self._calendar_rows_for(it) + q_kb
        mb = self._meeting_buttons(it)
        if mb is not None:
            kb += mb
        elif self.replies.replyable(it.nid):
            row = [_btn("✍️ Ответить", f"p:a:{it.nid}", GREEN)]
            if draft:
                row.append(_btn("📝 Ответить черновиком", f"p:d:{it.nid}", BLUE))
            kb.append(row)
        row = [_btn("👁 Прочитано, убрать", f"p:r:{it.nid}", BLUE)]
        if self.replies.can_trash(it.last):
            row.append(_btn("🗑 В корзину", f"p:del:{it.nid}", RED))
        kb.append(row)
        kb.append([_btn("⬅️ К списку" if self.st.get("scope") else "⬅️ На главную", "p:b")])
        return full, kb

    # ---------- встречи ----------
    def _pending_of(self, it: Item) -> list[dict]:
        ids = [m["id"] for m in it.msgs]
        q = ",".join("?" * len(ids))
        return [pending.get(self.conn, r["id"]) for r in self.conn.execute(
            f"SELECT id FROM pending_meetings WHERE message_id IN ({q}) AND status!=? ORDER BY id", (*ids, pending.DROPPED))]

    def _calendar_rows_for(self, it: Item) -> list:
        rows = []
        for p in self._pending_of(it):
            if p["status"] == pending.AGREED:
                label = "🗑 Убрать урок из календаря" if p["action"] == "cancel" else "📅 Поставить в календарь"
                rows.append([_btn(label, f"p:mc:{p['id']}", RED if p["action"] == "cancel" else GREEN)])
            elif p["status"] == pending.SCHEDULED:
                rows.append([_btn("📅 Уже в календаре", "p:noop")])
        return rows

    def _meeting_buttons(self, it: Item) -> list | None:
        """Кнопки встречи в карточке. None — встречи нет, пропущена или уже обработана."""
        d = it.meeting
        if not d or d.get("skipped") or self._pending_of(it):
            return None
        m, a = d.get("meeting") or {}, d.get("analysis") or {}
        nid = it.nid
        rows = []
        if m.get("action") == "cancel":
            if m.get("kind") == "lesson":
                rows.append([_btn("🗑 Убрать урок из календаря", f"p:mx:{nid}", RED)])
        else:
            opts = [_btn(f"Вариант {i} · {mtg.option_str(o).split('–')[0]}", f"p:mo:{nid}.{i}", BLUE)
                    for i, o in enumerate(a.get("options") or [], 1)]
            rows += [opts[i:i + 2] for i in range(0, len(opts), 2)]
            if a.get("verdict") == "free" and a.get("accept_reply_text"):
                rows.append([_btn("✅ Согласиться", f"p:ma:{nid}", GREEN)])
        last = []
        if self.replies.replyable(nid):
            last.append(_btn("✍️ Свой ответ", f"p:a:{nid}", BLUE))
        last.append(_btn("⏭ Пропустить", f"p:mk:{nid}"))
        rows.append(last)
        return rows

    @staticmethod
    def wa_link(target, text: str) -> str | None:
        """https://wa.me/<номер>?text=… — номер из jid (…@s.whatsapp.net) или из «(+7…)» в имени."""
        meta = db.loads(target["meta"], {}) or {}
        jid = meta.get("jid") or ""
        num = jid.split("@")[0] if jid.endswith("@s.whatsapp.net") else ""
        if not num.isdigit():
            m = re.search(r"\(\+?(\d{7,15})\)", target["sender"] or "")
            num = m.group(1) if m else ""
        return f"https://wa.me/{num}?text={quote(text)}" if num else None

    async def _meeting_reply(self, nid: int, choice: int) -> str:
        """choice 0 — «Согласиться», N — «Вариант N». Черновик ответа или текст для копирования."""
        it = next((i for i in self.items() if i.nid == nid), None)
        if it is None or not it.meeting:
            return "Уже не актуально"
        m, a = it.meeting.get("meeting") or {}, it.meeting.get("analysis") or {}
        target = self.replies.target_of_notif(nid)
        if target is None:
            return "Сообщение не найдено"
        opts = [{"start": o["start"], "end": o["end"]} for o in a.get("options") or []]
        if choice == 0:
            text, slot = a.get("accept_reply_text"), pending.proposed_slot(m, a)
            if not text or not slot:
                return "Нет точного времени для согласия"
            slots, status = [slot], pending.AGREED
        else:
            if not 1 <= choice <= len(opts):
                return "Варианта уже нет"
            text = a["options"][choice - 1].get("reply_text") or ""
            slots = [opts[choice - 1]] + [o for i, o in enumerate(opts, 1) if i != choice]
            status = pending.PROPOSED
        plan_ = {"nid": nid, "status": status, "slots": slots}
        if target["source"] in outbox.NO_SEND_SOURCES:
            pid = self._create_pending(target, it, plan_)
            link = self.wa_link(target, text) if target["source"] == "whatsapp" else None
            actions.record("reply_copy", source=target["source"], target=target["id"], to=target["sender"],
                           text=text, pending_id=pid)
            self.st.update(view="copy", item=nid, copy={"text": text, "link": link, "source": target["source"],
                                                        "pid": pid, "who": short_name(target["sender"])})
            return ""
        why = self.replies.block(target)
        if why:
            return f"Нельзя ответить: {why}"
        self.replies.cancel_if_empty(self.st.get("oid"))
        oid = self.replies.new_draft(target)
        self.replies.set_text(oid, text)
        db.kv_set(self.conn, f"meet_oid:{oid}", json.dumps(plan_))
        self.st["item"] = nid
        await self._to_preview(oid)
        return ""

    def _create_pending(self, target, it: Item, plan_: dict, outbox_id: int | None = None) -> int:
        msg = dict(target)
        return pending.create(self.conn, msg=msg, meeting=it.meeting.get("meeting") or {},
                              analysis=it.meeting.get("analysis") or {}, slots=plan_["slots"],
                              status=plan_["status"], agreed_by="me" if plan_["status"] == pending.AGREED else None,
                              outbox_id=outbox_id)

    def _after_confirm(self, oid: int) -> bool:
        """«Отправить» нажато: если это ответ на встречу — записать ожидающую встречу."""
        raw = db.kv_get(self.conn, f"meet_oid:{oid}")
        if not raw:
            return False
        db.kv_set(self.conn, f"meet_oid:{oid}", "")
        plan_ = json.loads(raw)
        it = next((i for i in self.items() if i.nid == plan_["nid"]), None)
        o = self.replies.row(oid)
        target = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone() if o else None
        if it is None or target is None or not it.meeting:
            return False
        self._create_pending(target, it, plan_, outbox_id=oid)
        if plan_["status"] == pending.AGREED:
            self.flash("📅 Согласие отправляется. Можно поставить в календарь 👇")
            return True
        return False

    async def _calendar_view(self, pid: int) -> str:
        p = pending.get(self.conn, pid)
        if not p or p["status"] not in (pending.AGREED,):
            return "Уже не актуально"
        try:
            pl = await asyncio.to_thread(pending.plan, p)
        except Exception as ex:
            pl = {"error": f"{type(ex).__name__}: {str(ex)[:200]}"}
        self.st.update(view="cal", cal={"pid": pid, "plan": pl, "who": short_name(p["who"])})
        return ""

    def _cal(self) -> tuple[str, list]:
        c = self.st.get("cal") or {}
        pl, pid = c.get("plan") or {}, c.get("pid")
        back = [_btn("⬅️ Назад", "p:b"), _btn("✖️ Не ставить", f"p:mcn:{pid}")]
        if pl.get("error"):
            return f"📅 <b>Календарь</b>\n\n❌ {e(pl['error'])}", [back]
        op = pl.get("op")
        lines = ["📅 <b>" + {"create": "Создать событие", "move": "Перенести урок",
                               "delete": "Удалить урок из календаря"}[op] + "</b>", "",
                 f"Название: <b>{e(pl['title'])}</b>"]
        if op == "move":
            lines.append(f"Было: {e(pl['from'])}")
            lines.append(f"Станет: {e(pending.slot_str(pl))} (Бангкок)")
        elif op == "delete":
            lines.append(f"Когда: {e(pl['from'])} (Бангкок)")
        else:
            lines.append(f"Когда: {e(pending.slot_str(pl))} (Бангкок)")
            lines.append("Цвет: зелёный, как у уроков" if pl.get("lesson")
                         else "Цвет: не зелёный · напоминание за 30 минут · без гостей")
        lines.append("Календарь: основной")
        if pl.get("conflicts"):
            lines += ["", "⚠️ <b>Время занято:</b> " + e("; ".join(pl["conflicts"])),
                      "Ставить не буду: сначала договоритесь о другом времени."]
            return "\n".join(lines), [back]
        lines += ["", "Ничего не меняется, пока вы не нажмёте кнопку ниже."]
        label = {"create": "✅ Создать", "move": "✅ Перенести", "delete": "🗑 Да, удалить"}[op]
        return "\n".join(lines), [[_btn(label, f"p:mcy:{pid}", RED if op == "delete" else GREEN)], back]

    def _copy(self) -> tuple[str, list]:
        c = self.st.get("copy") or {}
        where = src_name(c.get("source") or "")
        lines = [f"📋 <b>Ответ для {e(c.get('who') or '')} ({e(where)})</b>",
                 f"Отсюда в {e(where)} ничего не отправляется: скопируйте текст (нажмите на него) и отправьте сами.",
                 "", f"<pre>{e(c.get('text') or '')}</pre>"]
        if c.get("link"):
            lines += ["", f'<a href="{e(c["link"])}">🟢 Открыть чат WhatsApp с этим текстом</a>']
        kb = []
        if c.get("ex"):
            kb.append([_btn("✅ Отправил сам", f"p:pd:{c['ex']}", GREEN), _btn("🚫 Не надо", f"p:pn:{c['ex']}", RED)])
        p = pending.get(self.conn, c["pid"]) if c.get("pid") else None
        if p and p["status"] == pending.AGREED:
            kb.append([_btn("📅 Поставить в календарь", f"p:mc:{p['id']}", GREEN)])
        kb.append([_btn("⬅️ Назад", "p:b")])
        return "\n".join(lines), kb

    # ---------- напоминание об оплате (Daily Tracker) ----------
    def _pay(self) -> tuple[str, list]:
        r = exchange.get(self.conn, self.st.get("ex") or "")
        back = [_btn("⬅️ На главную", "p:h")]
        if not r or r["status"] != exchange.TAKEN:
            return "💸 Уже не актуально.", [back]
        name = exchange.student_name(r["student_id"]) or r["who"] or "?"
        target = exchange.reminder_chat(self.conn, r["student_id"])
        lines = [f"💸 <b>Напоминание об оплате: {e(name)}</b>",
                 f"От учёта (Daily Tracker): {e(r['summary'] or '')}"]
        if target is not None:
            lines.append(f"Куда: {e(target['sender'])} · {e(src_name(target['source']))}")
        else:
            lines.append("⚠️ Чат с учеником не найден в «Контактах» — текст можно только скопировать.")
        if r.get("result"):
            lines.append(f"<i>{e(r['result'])}</i>")
        if r["draft"] is None:
            lines += ["", "⏳ Черновик готовится, панель обновится сама."]
            return "\n".join(lines), [[_btn("🚫 Не надо", f"p:pn:{r['id']}", RED)], back]
        lines += ["", "📝 <b>Черновик:</b>", f"<blockquote>{e(r['draft'][:1500])}</blockquote>"]
        return "\n".join(lines), [[_btn("✅ Отправить", f"p:ps:{r['id']}", GREEN),
                                    _btn("✏️ Изменить", f"p:pe:{r['id']}", BLUE),
                                    _btn("🚫 Не надо", f"p:pn:{r['id']}", RED)], back]

    def _pay_edit(self) -> tuple[str, list]:
        r = exchange.get(self.conn, self.st.get("ex") or "")
        lines = ["✏️ <b>Напоминание об оплате</b>"]
        if r and r["draft"]:
            lines.append(f"Сейчас:\n<blockquote>{e(r['draft'][:1500])}</blockquote>")
        lines += ["", "Напишите новый текст <b>обычным сообщением</b> сюда. Ничего не уйдёт без «Отправить»."]
        return "\n".join(lines), [[_btn("⬅️ Назад", f"p:pv:{self.st.get('ex')}")]]

    async def _pay_send(self, ex_id: str) -> str:
        r = exchange.get(self.conn, ex_id)
        if not r or r["status"] != exchange.TAKEN or not r["draft"]:
            return "Уже не актуально"
        target = exchange.reminder_chat(self.conn, r["student_id"])
        if target is None or target["source"] in outbox.NO_SEND_SOURCES or self.replies.block(target):
            link = self.wa_link(target, r["draft"]) if target is not None and target["source"] == "whatsapp" else None
            actions.record("reply_copy", source=target["source"] if target is not None else None,
                           to=target["sender"] if target is not None else None, text=r["draft"], exchange_id=ex_id)
            self.st.update(view="copy", item=None, copy={
                "text": r["draft"], "link": link, "source": target["source"] if target is not None else "",
                "pid": None, "ex": ex_id,
                "who": short_name(target["sender"]) if target is not None else (r["who"] or "")})
            return ""
        self.replies.cancel_if_empty(self.st.get("oid"))
        oid = self.replies.new_draft(target)
        self.replies.set_text(oid, r["draft"])
        self.conn.execute("UPDATE exchange SET outbox_id=? WHERE id=?", (oid, ex_id))
        self.st["item"] = None
        await self._to_preview(oid)
        return ""

    # ---------- «Это ученик?» (лист «Контакты») ----------
    def _students(self) -> list[dict]:
        try:
            return gcal.students()
        except Exception:
            return []

    def _contact_question(self, it: Item) -> tuple[str, list]:
        last = it.last
        if not last.get("chat_key") or last.get("kind") not in (None, "личное", "письмо"):
            return "", []
        c = exchange.contact(self.conn, last["chat_key"])
        if c:
            if c["student_id"]:
                name = exchange.student_name(c["student_id"]) or c["student_id"]
                return f"👩‍🎓 {e(c['role'].capitalize())}: {e(name)} ({e(c['student_id'])})", []
            return "", []
        m, a = (it.meeting or {}).get("meeting") or {}, (it.meeting or {}).get("analysis") or {}
        if it.category != "ученики" and m.get("kind") != "lesson":
            return "", []
        guess = exchange.guess_student(last.get("sender") or "", a.get("student_id"), m.get("student"),
                                       self._students())
        nid = it.nid
        if guess:
            return (f"👩‍🎓 Это ученик <b>{e(guess['name'])}</b> ({e(guess['id'])})?",
                    [[_btn("✅ Да", f"p:cy:{nid}", GREEN), _btn("❌ Нет", f"p:cn:{nid}", RED),
                      _btn("📋 Выбрать", f"p:cp:{nid}", BLUE)]])
        return ("👩‍🎓 Это ученик или родитель? Выберите, чтобы бот запомнил этот чат.",
                [[_btn("📋 Выбрать", f"p:cp:{nid}", BLUE), _btn("❌ Не ученик", f"p:cn:{nid}", RED)]])

    def _save_contact(self, nid: int, student_id: str | None, role: str) -> str:
        it = next((i for i in self.items() if i.nid == nid), None)
        if it is None:
            return "Уже не актуально"
        exchange.save_contact(self.conn, chat_key=it.last["chat_key"], source=it.src,
                              name=short_name(it.last.get("sender") or ""), student_id=student_id, role=role)
        name = exchange.student_name(student_id) if student_id else None
        self.flash(f"👩‍🎓 Запомнил: {it.name} — {role}" + (f" ({name})" if name else ""))
        self.st.update(view="detail", item=nid, pick=None)
        return "Запомнил"

    def _pick(self) -> tuple[str, list]:
        nid = (self.st.get("pick") or {}).get("nid")
        sts = self._students()
        if not sts:
            return "📋 Таблица Students не читается, попробуйте позже.", [[_btn("⬅️ Назад", f"p:i:{nid}")]]
        btns = [_btn(f"{s['name']} · {s['id']}"[:40], f"p:cs:{nid}.{i}") for i, s in enumerate(sts)]
        kb = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        kb.append([_btn("❌ Не ученик", f"p:cn:{nid}", RED), _btn("⬅️ Назад", f"p:i:{nid}")])
        return "📋 <b>Чей это чат?</b> Выберите ученика:", kb

    def _role(self) -> tuple[str, list]:
        pk = self.st.get("pick") or {}
        name = exchange.student_name(pk.get("sid")) or pk.get("sid")
        nid = pk.get("nid")
        return (f"👩‍🎓 <b>{e(name)}</b>: кто пишет?",
                [[_btn("Ученик", f"p:cr:{nid}.u", GREEN), _btn("Родитель", f"p:cr:{nid}.p", BLUE)],
                 [_btn("⬅️ Назад", f"p:cp:{nid}")]])

    def _trash_confirm(self, it: Item) -> tuple[str, list]:
        mails = [m for m in it.msgs if m["status"] not in CLOSED]
        n = len(mails)
        lines = [f"🗑 <b>Переместить {'письмо' if n == 1 else f'{n} {plural(n, "письмо", "письма", "писем")}'} в корзину?</b>",
                 "", f"👤 {e(it.last['sender'])}", f"✉️ Ящик: {e(src_name(it.src))}"]
        for m in mails[:5]:
            subj = (db.loads(m.get("meta"), {}) or {}).get("subject") or "(без темы)"
            lines.append(f"📨 {e(subj)}")
        lines += ["", "<i>Навсегда ничего не удаляется: письмо можно вернуть из «Корзины» ящика "
                      "(Gmail хранит её 30 дней).</i>"]
        return "\n".join(lines), [[_btn("🗑 Да, в корзину", f"p:delok:{it.nid}", RED)],
                                  [_btn("⬅️ Отмена", f"p:i:{it.nid}")]]

    def _reply_prompt(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        t = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        where = "в Telegram" if o["source"] == "telegram" else f"письмом с ящика {src_name(o['source'])}"
        lines = [f"✍️ <b>Отвечаем: {e(short_name(t['sender']) if t else o['target_id'])}</b>", f"<i>{e(where)}</i>"]
        if t and (t["topic"] or t["summary"]):
            lines.append(f"На сообщение: {e(t['topic'] or t['summary'])}")
        if o["text"]:
            lines.append(f"\nСейчас написано:\n<blockquote>{e(o['text'][:1500])}</blockquote>")
        lines += ["", "Напишите ответ <b>обычным сообщением</b> прямо сюда, в этот чат.",
                  "Перед отправкой я покажу, как он будет выглядеть. Без вашего «Отправить» ничего не уйдёт."]
        return "\n".join(lines), [[_btn("📝 Взять черновик", f"p:od:{o['id']}", BLUE)],
                                  [_btn("⬅️ Не отвечать", f"p:oc:{o['id']}")]]

    def _preview(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        head, _, body = (o["preview"] or "").partition("───────────\n")
        head_lines = [l for l in head.strip().splitlines() if not l.startswith("👁 Предпросмотр")]
        text = "👀 <b>Так уйдёт ответ, проверьте:</b>\n\n" + "\n".join(e(l) for l in head_lines) \
            + f"\n\n<blockquote>{e(body)}</blockquote>"
        kb = []
        if self.st.get("can_send"):
            kb.append([_btn("✅ Отправить", f"p:os:{o['id']}", GREEN)])
        kb.append([_btn("✏️ Переписать", f"p:oe:{o['id']}", BLUE), _btn("✖️ Не отправлять", f"p:oc:{o['id']}", RED)])
        return text, kb

    # ---------- Bot API ----------
    async def show(self) -> None:
        """Правка панели на месте (без звука). Если править нечего — новая панель без звука."""
        text, kb = self.render()
        mid = self.st.get("msg_id")
        if mid:
            try:
                await self.bot.call("editMessageText", chat_id=self.bot.owner, message_id=mid, text=text,
                                    reply_markup=kb, parse_mode="HTML", disable_web_page_preview=True)
                self.st["rendered_at"] = db.now()
                self.save()
                return
            except RuntimeError as err:
                if "not modified" in str(err):
                    self.st["rendered_at"] = db.now()
                    self.save()
                    return
                log.warning("Панель не отредактировалась (%s), присылаю заново", err)
        await self._post(text, kb, sound=False)

    async def repost(self, sound: bool) -> None:
        """Удалить старую панель и прислать новую: так приходит уведомление."""
        text, kb = self.render()
        await self._post(text, kb, sound=sound)

    async def _post(self, text: str, kb: dict, sound: bool) -> None:
        old = self.st.get("msg_id")
        res = await self.bot.call("sendMessage", chat_id=self.bot.owner, text=text, reply_markup=kb,
                                  parse_mode="HTML", disable_web_page_preview=True, disable_notification=not sound)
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
        parts = data.split(":", 2)
        act = parts[1] if len(parts) > 1 else ""
        sarg = parts[2] if len(parts) > 2 else ""
        arg = int(sarg) if sarg.lstrip("-").isdigit() else None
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
                st["view"] = "list" if st.get("scope") else "home"
            elif act == "ra":  # кнопка на главной; со старых панелей может прийти и из списка
                ids = [i.nid for i in self.items() if i.imp <= 2] if st["view"] != "list" else \
                    [i.nid for i in self.in_scope(self.items(), st.get("scope")) if i.imp <= 2]
                n = await self.bot.ack(ids)
                self.flash(f"⚪ Неважное помечено прочитанным: {n}")
            elif act == "h":
                self.go_home()
            elif act == "s" and sarg:
                st.update(view="list", scope=f"src:{sarg}", page=0, sel=None)
            elif act == "f" and sarg in dict(FILTERS):
                st.update(view="list", scope=f"f:{sarg}", page=0, sel=None)
            elif act == "del" and arg:
                st.update(view="trash", item=arg)
            elif act == "delok" and arg:
                toast = await self._trash(arg)
            elif act == "t":
                st["view"] = "topics"
            elif act == "i" and arg:
                st.update(view="detail", item=arg)
            elif act == "mo" and sarg:
                nid, _, i = sarg.partition(".")
                if nid.isdigit() and i.isdigit():
                    toast = await self._meeting_reply(int(nid), int(i))
            elif act == "ma" and arg:
                toast = await self._meeting_reply(arg, 0)
            elif act == "mk" and arg:
                it = next((i for i in self.items() if i.nid == arg), None)
                if it and it.meeting:
                    ids = [m["id"] for m in it.msgs if m.get("meeting")]
                    for mid in ids:
                        r = self.conn.execute("SELECT meeting FROM messages WHERE id=?", (mid,)).fetchone()
                        d = db.loads(r["meeting"], None) if r else None
                        if d:
                            d["skipped"] = True
                            self.conn.execute("UPDATE messages SET meeting=? WHERE id=?",
                                              (json.dumps(d, ensure_ascii=False), mid))
                    toast = "Встреча пропущена"
            elif act == "mx" and arg:
                it = next((i for i in self.items() if i.nid == arg), None)
                target = self.replies.target_of_notif(arg)
                if it and it.meeting and target is not None:
                    pid = self._create_pending(target, it, {"nid": arg, "status": pending.AGREED, "slots": []})
                    toast = await self._calendar_view(pid)
            elif act == "mc" and arg:
                toast = await self._calendar_view(arg)
            elif act == "mcy" and arg:
                # своя SQLite-сессия в потоке: соединение панели нельзя отдавать в другой поток
                ok, line = await asyncio.to_thread(lambda: pending.execute(db.connect(), arg))
                self.flash(line)
                toast = "Готово" if ok else "Не получилось"
                st.update(view="detail" if st.get("item") else "home", cal=None)
            elif act == "mcn" and arg:
                pending.drop(self.conn, arg, "Глеб: не ставить")
                self.flash("✖️ В календарь не ставлю")
                st.update(view="detail" if st.get("item") else "home", cal=None)
            elif act == "pv" and sarg:
                st.update(view="pay", ex=sarg)
            elif act == "ps" and sarg:
                toast = await self._pay_send(sarg)
            elif act == "pe" and sarg:
                st.update(view="payedit", ex=sarg)
            elif act in ("pn", "pd") and sarg:
                r = exchange.get(self.conn, sarg)
                if r and r["status"] == exchange.TAKEN:
                    if act == "pn":
                        exchange.set_status(self.conn, sarg, exchange.REJECTED, "Глеб: не надо")
                        self.flash(f"🚫 Напоминание не отправляю: {r['who'] or sarg}")
                    else:
                        exchange.set_status(self.conn, sarg, exchange.DONE, "отправлено вручную (копия текста)")
                        self.flash(f"💸 Отмечено как отправленное: {r['who'] or sarg}")
                self.go_home()
                st.update(ex=None, copy=None)
            elif act == "cy" and arg:
                it = next((i for i in self.items() if i.nid == arg), None)
                m = (it.meeting or {}) if it else {}
                guess = exchange.guess_student(it.last.get("sender") or "", (m.get("analysis") or {}).get("student_id"),
                                               (m.get("meeting") or {}).get("student"), self._students()) if it else None
                toast = self._save_contact(arg, guess["id"], "ученик") if guess else "Не понял, кто это"
            elif act == "cn" and arg:
                toast = self._save_contact(arg, None, "другое")
            elif act == "cp" and arg:
                st.update(view="pick", pick={"nid": arg})
            elif act == "cs" and sarg:
                nid, _, i = sarg.partition(".")
                sts = self._students()
                if nid.isdigit() and i.isdigit() and int(i) < len(sts):
                    st.update(view="role", pick={"nid": int(nid), "sid": sts[int(i)]["id"]})
            elif act == "cr" and sarg:
                nid, _, r = sarg.partition(".")
                pk = st.get("pick") or {}
                if nid.isdigit() and pk.get("sid") and pk.get("nid") == int(nid):
                    toast = self._save_contact(int(nid), pk["sid"], "ученик" if r == "u" else "родитель")
            elif act == "b" and st["view"] in ("cal", "copy"):
                st.update(view="detail" if st.get("item") else "home", cal=None, copy=None)
            elif act == "b":
                if st["view"] == "detail" and st.get("scope"):
                    st["view"] = "list"
                else:
                    self.go_home()
            elif act == "pg" and arg is not None:
                st.update(page=arg, view="list")
            elif act == "sm":
                st.update(view="list", sel=[])
            elif act == "sc":
                st.update(view="list", sel=None)
            elif act == "sx" and arg:
                sel = st.get("sel")
                if sel is not None:
                    st["sel"] = [n for n in sel if n != arg] if arg in sel else sel + [arg]
                st["view"] = "list"
            elif act == "sa":
                shown = self.in_scope(self.items(), st.get("scope"))
                page_ids = [i.nid for i in shown[st["page"] * PAGE:(st["page"] + 1) * PAGE]]
                sel = st.get("sel") or []
                if page_ids and all(n in sel for n in page_ids):
                    st["sel"] = [n for n in sel if n not in page_ids]
                else:
                    st["sel"] = sel + [n for n in page_ids if n not in sel]
                st["view"] = "list"
            elif act == "sr":
                sel = list(st.get("sel") or [])
                n = await self.bot.ack(sel)
                self.flash(f"👁 Прочитано: {n}")
                toast = f"Прочитано: {n}"
                st.update(view="list", sel=None)
            elif act == "st":
                if st.get("sel"):
                    st["view"] = "mtrash"
            elif act == "sty":
                toast = await self._trash_selected()
            elif act == "sb":
                st["view"] = "list"
            elif act == "u":
                pass
            elif act == "x":
                self.conn.execute("UPDATE alerts SET dismissed=1 WHERE dismissed=0")
            elif act in ("a", "d") and arg:
                toast = await self._start_reply(arg, use_draft=(act == "d"))
            elif act == "od" and arg:
                toast = await self._use_draft(arg)
            elif act == "os" and arg:
                if self.replies.confirm(arg):
                    agreed = self._after_confirm(arg)
                    o = self.replies.row(arg)
                    self.flash(f"⏳ Отправляю ответ: {short_name(self.replies.who(o['target_id']))}…")
                    # согласие: на главной сразу «📅 Поставить в календарь»
                    st.update(view="home" if agreed or not st.get("scope") else "list", oid=None)
                    toast = "Отправляю"
                else:
                    toast = "Уже отправлено или отменено"
                    st["view"] = "list" if st.get("scope") else "home"
            elif act == "oe" and arg:
                o = self.replies.row(arg)
                if o and o["status"] == "draft":
                    st.update(view="reply", oid=arg)
            elif act == "oc" and arg:
                if self.replies.cancel(arg):
                    self.flash("✖️ Ответ не отправлен")
                st.update(view="detail" if st.get("item") else "home", oid=None)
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

    async def _trash(self, nid: int) -> str:
        """Письма строки → «Корзина» их ящика; статус «в корзине» в базе и таблице."""
        it = next((i for i in self.items() if i.nid == nid), None)
        back = "list" if self.st.get("scope") else "home"
        if it is None or not self.replies.can_trash(it.last):
            self.st["view"] = back
            return "Уже не актуально"
        acc = self.replies.mail[it.src]
        moved, err = [], None
        for m in it.msgs:
            if m["status"] in CLOSED:
                continue
            try:
                folder = await asyncio.to_thread(mail_trash.move_to_trash, acc, m)
                moved.append(m["id"])
            except Exception as ex:
                err = f"{type(ex).__name__}: {str(ex)[:200]}"
                log.error("В корзину не переместилось %s: %s", m["id"], err)
                break
        if moved:
            q = ",".join("?" * len(moved))
            with db.tx(self.conn):
                self.conn.execute(f"UPDATE messages SET status=? WHERE id IN ({q})", (TRASHED, *moved))
                if len(moved) == len([m for m in it.msgs if m["status"] not in CLOSED]):
                    self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE id=?", (nid,))
            asyncio.create_task(self._sheet_status(moved, TRASHED))
            self.flash(f"🗑 В корзине ({folder}): {it.name}" + (f", писем: {len(moved)}" if len(moved) > 1 else ""))
        if err:
            self.flash(f"❌ Не переместилось: {err}")
        self.st["view"] = back if not err else "detail"
        return "Перемещено в корзину" if moved and not err else "Не получилось"

    async def _sheet_status(self, ids: list[str], status: str) -> None:
        if await self.bot.ensure_sheets():
            try:
                await asyncio.to_thread(with_retry, self.bot.sheets.set_status, ids, status)
            except Exception as ex:
                log.error("Статус «%s» не записался в таблицу: %s", status, ex)

    async def _start_reply(self, nid: int, use_draft: bool) -> str:
        target = self.replies.target_of_notif(nid)
        why = self.replies.block(target)
        if why:
            return f"Нельзя ответить: {why}"
        self.replies.cancel_if_empty(self.st.get("oid"))
        oid = self.replies.new_draft(target)
        self.st.update(view="reply", oid=oid, item=nid)
        if use_draft:
            return await self._use_draft(oid)
        return ""

    async def _use_draft(self, oid: int) -> str:
        o = self.replies.row(oid)
        if not o or o["status"] != "draft":
            self.st["view"] = "list" if self.st.get("scope") else "home"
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
            r = exchange.get(self.conn, self.st.get("ex") or "") if self.st["view"] == "payedit" else None
            if r and r["status"] == exchange.TAKEN:
                self.conn.execute("UPDATE exchange SET draft=? WHERE id=?", (text, r["id"]))
                actions.record("reminder_edited", exchange_id=r["id"], text=text)
                self.st["view"] = "pay"
            elif o and o["status"] == "draft":
                self.replies.set_text(o["id"], text)
                await self._to_preview(o["id"])
            else:
                self.flash("💡 Чтобы ответить, откройте сообщение и нажмите «✍️ Ответить».")
            await self.show()
