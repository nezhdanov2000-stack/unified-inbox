"""Bot panel: one message instead of a pile of notifications (Telegram HTML markup).

Views (all in one message, switching by editing it):
- "home": how many items wait for a reply in each source (Telegram, WhatsApp, LINE,
  each mailbox), mailbox buttons, "🔴 All important", "🗂 By topic";
- "list" of a mailbox or topic: as text, by importance group (who, how long waiting, topic),
  below it number buttons in a grid like a keypad to open a message; "☑️ Select" turns
  the numbers into checkboxes "☐ / ☑", and the selection can be read at once or (emails) moved
  to the trash; the trash goes through a confirmation screen;
- "card": from whom, when, summary, text, draft; ✍️ reply, 📝 with draft,
  👁 read, ⬅️ back;
- reply input and preview "Send / Rewrite / Don't send";
- meetings: in the card "Option N", "Accept", "Own reply", "Skip"; an option
  becomes a reply draft (then the usual preview), for WhatsApp and LINE it is
  text to copy; "📅 Add to calendar" → confirmation screen → event;
- "💸 Payment reminder" (a payment_reminder row from Daily Tracker): draft,
  "Send" (→ the usual preview) / "Edit" / "Not needed";
- in a student's card, once per chat: "👩‍🎓 Is this student …?" → Yes / No / Choose ("Contacts" sheet).

Sound: a new incoming message or a repeat of an important one deletes the old panel and sends a new one
(silent for importance 1–2). Button presses and text from Gleb only edit the panel.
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
FILTERS = [("imp", "🔴 All important"), ("pupils", "👩‍🎓 Students"), ("study", "🎓 Study"),
           ("work", "💼 Work"), ("personal", "🏠 Personal"), ("other", "📦 Other")]
FILTER_CAT = {"pupils": "students", "study": "study", "work": "work", "personal": "personal", "other": "other"}
GROUPS = [("🔴", "Important"), ("🟡", "Medium"), ("⚪", "Unimportant")]  # 4–5, 3, 1–2
SRC_ICON = {"telegram": "✈️", "whatsapp": "🟢", "line": "💚"}
SRC_NAME = {"telegram": "Telegram", "whatsapp": "WhatsApp", "line": "LINE", "mailru": "Mail.ru", "icloud": "iCloud"}
SRC_ORDER = {"telegram": 0, "whatsapp": 1, "line": 2}
IMP_LABEL = ("🔴 <b>Important</b>", "🟡 <b>Medium</b>", "⚪ <b>Unimportant</b>")
GROUP_WORDS = ("important", "medium", "unimportant")
CLOSED = ("answered", "seen", TRASHED := "trashed")
REFRESH_EVERY = 10 * 60  # "how long waiting" gets stale: refresh quietly

e = html.escape


def plural(n: int, one: str, many: str | None = None) -> str:
    """English plural: plural(1, "email") → "email", plural(2, "email") → "emails"."""
    return one if n == 1 else (many or one + "s")


def src_icon(source: str) -> str:
    return SRC_ICON.get(source, "✉️")


def src_name(source: str) -> str:
    """gmail-main → "Gmail main", mailru → "Mail.ru"."""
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
        return f"{max(1, d // 60)} min"
    if d < 48 * 3600:
        return f"{d // 3600} h"
    return f"{d // 86400} d"


def counts_line(items) -> str:
    cnt = [0, 0, 0]
    for i in items:
        cnt[group_of(i.imp)] += 1
    return " · ".join(f"{icon} {n} {GROUP_WORDS[g]}"
                      for g, (icon, n) in enumerate(zip(("🔴", "🟡", "⚪"), cnt)) if n)


# Button colors (Bot API 9.4): a colored button has a solid fill and is readable on any wallpaper.
RED, BLUE, GREEN = "danger", "primary", "success"


def grid(btns: list, per_row: int = 4) -> list[list]:
    """Even grid like a keypad: rows of equal size (8 → 4+4, 7 → 4+3, 5 → 3+2)."""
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


MEETING_KIND = {"lesson": "lesson", "interview": "interview", "personal": "meeting", "other": "meeting"}
MEETING_ICON = {"free": "🟢", "conflict": "🔴", "unclear": "⚪"}


def meeting_block(data: dict) -> str:
    """The "📅 Meeting" block in the card: what is proposed, what is busy, options, time zone."""
    m, a = data.get("meeting") or {}, data.get("analysis") or {}
    st = a.get("status") or "unclear"
    lines = [f"📅 <b>Meeting</b> · {MEETING_KIND.get(m.get('kind'), 'meeting')} · {MEETING_ICON.get(st, '')} {st}",
             f"Proposed: {e(mtg.proposed_str(m))}"]
    if a.get("conflict_text"):
        lines.append(f"Busy: {e(a['conflict_text'])}")
    if a.get("tz_assumed"):
        lines.append(f"Time zone: {e(a['tz_assumed'])} (confidence: {e(a.get('tz_confidence') or '?')})")
    if a.get("options"):
        lines.append("Options (Bangkok): " + "; ".join(e(mtg.option_str(o)) for o in a["options"]))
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
            cat = "students"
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
        """Name for a small button: "Anna", "Kosin", "K PLUS"."""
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
            self.st["view"] = "home"  # state from an older panel version

    def save(self) -> None:
        db.kv_set(self.conn, "panel", json.dumps(self.st, ensure_ascii=False))

    def flash(self, line: str) -> None:
        self.st["flash"] = (self.st.get("flash") or [])[-3:] + [line]

    def go_home(self) -> None:
        self.st.update(view="home", scope=None, page=0, item=None, sel=None)

    # ---------- data ----------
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
            return [i for i in items if i.category in (None, "other")]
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

    # ---------- rendering ----------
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
            kb.append([_btn("✓ Got it, remove the warning", "p:x", RED)])
        full = ("\n".join(top) + "\n\n" if top else "") + text
        if len(full) > MAX_LEN:  # should not happen: texts are cut in advance
            full = e(re.sub(r"<[^>]+>", "", html.unescape(full))[:MAX_LEN - 1]) + "…"
        return full, {"inline_keyboard": kb}

    def _waiting_line(self) -> str:
        n = self.conn.execute("SELECT COUNT(*) FROM messages WHERE eval_status='pending'").fetchone()[0]
        return f"\n⏳ <i>Still being evaluated: {n}</i>" if n else ""

    def _calendar_section(self) -> tuple[list[str], list]:
        """Agreed meetings that are not in the calendar yet."""
        lines, kb = [], []
        for p in pending.actionable(self.conn):
            who = short_name(p["who"])
            if p["action"] == "cancel":
                orig = p.get("original") or {}
                lines.append(f"🗑 {e(who)}: lesson cancelled {e(orig.get('date') or '')}. Remove from calendar?")
                kb.append([_btn(f"🗑 Remove lesson: {who}", f"p:mc:{p['id']}", RED)])
                continue
            slot = pending.slot_str(p["slot"]) if p.get("slot") else "?"
            if p["agreed_by"] == "them":
                lines.append(f"📅 {e(who)}: confirmed {e(slot)}. Add to calendar?")
            else:
                lines.append(f"📅 {e(who)}: you agreed to {e(slot)}. Add to calendar?")
            kb.append([_btn(f"📅 Add to calendar: {who}", f"p:mc:{p['id']}", GREEN)])
        return lines, kb

    def _pay_section(self) -> tuple[list[str], list]:
        lines, kb = [], []
        for r in exchange.reminders(self.conn):
            who = exchange.student_name(r["student_id"]) or r["who"] or r["id"]
            lines.append(f"💸 {e(who)}: payment reminder — {e(words(r['summary'] or '', 12))}"
                         + ("" if r["draft"] is not None else " <i>(draft is being prepared)</i>"))
            kb.append([_btn(f"💸 Reminder: {short_name(who)}", f"p:pv:{r['id']}", BLUE)])
        return lines, kb

    def _home(self, items: list[Item]) -> tuple[str, list]:
        cal_lines, cal_kb = self._calendar_section()
        pay_lines, pay_kb = self._pay_section()
        if pay_lines:
            cal_lines, cal_kb = cal_lines + pay_lines, cal_kb + pay_kb
        if not items:
            text = "📥 <b>Inbox</b>\n\nEverything is sorted ✨ New messages will show up here." + self._waiting_line()
            if cal_lines:
                text += "\n\n" + "\n".join(cal_lines)
            return text, cal_kb + [[_btn("🔄 Refresh", "p:u")]]
        lines = [f"📥 <b>Waiting for reply: {len(items)}</b>", counts_line(items), ""]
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
        lines.append("\nChoose what to open 👇" + self._waiting_line())
        imp = sum(1 for i in items if i.imp >= 4)
        extra = []
        if imp:
            extra.append(_btn(f"🔴 All important · {imp}", "p:f:imp", RED))
        extra.append(_btn("🗂 By topic", "p:t", BLUE))
        kb.append(extra)
        low = sum(1 for i in items if i.imp <= 2)
        if low:
            kb.append([_btn(f"⚪ Read all unimportant ({low})", "p:ra", GREEN)])
        kb.append([_btn("🔄 Refresh", "p:u")])
        return "\n".join(lines), kb

    def _topics(self, items: list[Item]) -> tuple[str, list]:
        kb = []
        for k, title in FILTERS[1:]:
            n = len(self.in_scope(items, f"f:{k}"))
            kb.append([_btn(f"{title} · {n}", f"p:f:{k}" if n else "p:noop", BLUE if n else None)])
        kb.append([_btn("⬅️ Home", "p:h")])
        return "🗂 <b>By topic</b>\n\nClaude picks the topic when it evaluates a message.", kb

    def _list(self, items: list[Item]) -> tuple[str, list]:
        scope = self.st["scope"]
        shown = self.in_scope(items, scope)
        pages = max(1, (len(shown) + PAGE - 1) // PAGE)
        page = self.st["page"] = min(max(0, self.st["page"]), pages - 1)
        lines = [f"{self.scope_title(scope)} · waiting {len(shown)}"]
        if scope.startswith("src:") and (acc := self.replies.mail.get(scope[4:])):
            lines.append(f"<i>{e(acc.user)}</i>")
        kb = []
        sel = self._selection(shown)
        retry = self.st.get("retry")
        if retry and (o := self.replies.row(retry)) and o["status"] == "error":
            kb.append([_btn("🔁 Send the failed reply again", f"p:or:{retry}", RED)])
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
            lines.append("\nTap a number to open 👇")
        else:
            lines.append(f"\n☑️ <b>Select:</b> tap numbers 👇 Selected: {len(sel)}")
        if pages > 1:
            lines[-1] += f"  <i>(page {page + 1} of {pages})</i>"
        kb += grid(nums)
        nav = []
        if page > 0:
            nav.append(_btn("◀️ Back", f"p:pg:{page - 1}"))
        if page < pages - 1:
            nav.append(_btn("Next ▶️", f"p:pg:{page + 1}"))
        if nav:
            kb.append(nav)
        if sel is not None:
            page_ids = [it.nid for it in shown[page * PAGE:(page + 1) * PAGE]]
            all_on = bool(page_ids) and all(n in sel for n in page_ids)
            kb.append([_btn("☐ Clear page" if all_on else "☑ All on page", "p:sa"),
                       _btn("✖️ Cancel", "p:sc")])
            if sel:
                row = [_btn(f"👁 Read ({len(sel)})", "p:sr", GREEN)]
                n_trash = len(self._trashable(shown, sel))
                if n_trash:
                    row.append(_btn(f"🗑 To trash ({n_trash})", "p:st", RED))
                kb.append(row)
            return "\n".join(lines), kb
        # read or remove several via "Select"; "all unimportant" is only on the home view
        kb.append([_btn("☑️ Select", "p:sm", BLUE)])
        kb.append([_btn("⬅️ Home", "p:h"), _btn("🔄 Refresh", "p:u")])
        return "\n".join(lines), kb

    # ---------- multi-select ----------
    def _selection(self, shown: list[Item]) -> list[int] | None:
        """Selected rows (None: select mode is off). Rows gone from the list are dropped."""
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
        lines = [f"🗑 <b>Move to trash: {n} {plural(n, 'email')}?</b>", ""]
        for i in its[:15]:
            subj = (db.loads(i.last.get("meta"), {}) or {}).get("subject") or "(no subject)"
            lines.append(f"✉️ {e(src_name(i.src))} · <b>{e(i.name)}</b> — {e(words(subj, 8))}")
        if len(its) > 15:
            lines.append(f"…and {len(its) - 15} more")
        skipped = len(self.st.get("sel") or []) - len(its)
        if skipped:
            lines.append(f"\n<i>Messenger messages ({skipped}) can't go to the trash: they can only be marked read.</i>")
        lines += ["", "<i>Nothing is deleted forever: the emails can be restored from the mailbox Trash "
                      "(Gmail keeps it for 30 days).</i>"]
        return "\n".join(lines), [[_btn(f"🗑 Yes, move to trash ({n})", "p:sty", RED)],
                                   [_btn("⬅️ Back to selection", "p:sb")]]

    async def _trash_selected(self) -> str:
        shown = self.in_scope(self.items(), self.st.get("scope"))
        its = self._trashable(shown, self._selection(shown) or [])
        ok, errs = 0, []
        for it in its:
            self.st["flash"] = []
            res = await self._trash(it.nid)
            if res == "Moved to trash":
                ok += 1
            else:
                errs.append(f"❌ {it.name}: " + ("; ".join(self.st.get("flash") or []) or res))
        self.st["flash"] = ([f"🗑 In trash: {ok} of {len(its)}"] + errs)[-4:]
        self.st.update(view="list", sel=None)
        return "Done" if not errs else "Not everything worked"

    def _detail(self, it: Item) -> tuple[str, list]:
        last = it.last
        meta = db.loads(last.get("meta"), {}) or {}
        when = datetime.fromtimestamp(last["ts"])
        day = "today" if when.date() == datetime.now().date() else when.strftime("%d.%m")
        cat = f" · <i>{e(it.category)}</i>" if it.category and it.category != "other" else ""
        lines = [f"{IMP_LABEL[group_of(it.imp)]} · {src_icon(it.src)} {e(src_name(it.src))}{cat}", "",
                 f"👤 <b>{e(last['sender'])}</b>",
                 f"🕐 {day} at {when:%H:%M} · waiting {age(it.first_ts)}"]
        if meta.get("subject"):
            lines.append(f"📨 <b>Subject:</b> {e(meta['subject'])}")
        first_text = (it.msgs[0]["text"] or "").strip()
        if last.get("summary") and last["summary"].strip() not in first_text:
            lines += ["", f"💡 <i>{e(last['summary'])}</i>"]
        if it.meeting:
            lines += ["", meeting_block(it.meeting)]
        elif last.get("lesson"):
            lines.append(f"📅 <b>Lesson:</b> {e(lesson_str(last['lesson']))}")
        body = []
        for m in it.msgs:
            t = (m["text"] or "").strip()
            if m.get("media_text"):
                t = (t + "\n" if t else "") + m["media_text"]
            # the collector puts "Subject: …" first; older stored rows still have the Russian prefix
            for pre in (f"Subject: {meta.get('subject')}", f"Тема: {meta.get('subject')}"):  # matches old stored text
                if meta.get("subject") and t.startswith(pre):
                    t = t[len(pre):].strip()
                    break
            body.append(t if len(it.msgs) == 1 else f"[{datetime.fromtimestamp(m['ts']):%H:%M}] {t}")
        draft = (last.get("draft") or "").strip()
        draft_part = f"\n\n📝 <b>Draft reply:</b>\n<blockquote>{e(draft[:1200])}</blockquote>" if draft else ""
        head = "\n".join(lines)
        room = MAX_LEN - 300 - len(head) - len(draft_part)
        text = "\n".join(body).strip() or "(no text)"
        if len(e(text)) > room:
            text = text[:max(200, room * 2 // 3)] + "\n…(cut off here)"
        quote = "blockquote expandable" if len(text) > 600 else "blockquote"
        full = f"{head}\n\n💬 <b>Message:</b>\n<{quote}>{e(text)}</blockquote>{draft_part}"
        q_line, q_kb = self._contact_question(it)
        if q_line:
            lines += ["", q_line]
            head = "\n".join(lines)
            room = MAX_LEN - 300 - len(head) - len(draft_part)
            full = f"{head}\n\n💬 <b>Message:</b>\n<{quote}>{e(text)}</blockquote>{draft_part}"
        kb = self._calendar_rows_for(it) + q_kb
        mb = self._meeting_buttons(it)
        if mb is not None:
            kb += mb
        elif self.replies.replyable(it.nid):
            row = [_btn("✍️ Reply", f"p:a:{it.nid}", GREEN)]
            if draft:
                row.append(_btn("📝 Reply with draft", f"p:d:{it.nid}", BLUE))
            kb.append(row)
        row = [_btn("👁 Read, remove", f"p:r:{it.nid}", BLUE)]
        if self.replies.can_trash(it.last):
            row.append(_btn("🗑 To trash", f"p:del:{it.nid}", RED))
        kb.append(row)
        kb.append([_btn("⬅️ To list" if self.st.get("scope") else "⬅️ Home", "p:b")])
        return full, kb

    # ---------- meetings ----------
    def _pending_of(self, it: Item) -> list[dict]:
        ids = [m["id"] for m in it.msgs]
        q = ",".join("?" * len(ids))
        return [pending.get(self.conn, r["id"]) for r in self.conn.execute(
            f"SELECT id FROM pending_meetings WHERE message_id IN ({q}) AND status!=? ORDER BY id", (*ids, pending.DROPPED))]

    def _calendar_rows_for(self, it: Item) -> list:
        rows = []
        for p in self._pending_of(it):
            if p["status"] == pending.AGREED:
                label = "🗑 Remove lesson from calendar" if p["action"] == "cancel" else "📅 Add to calendar"
                rows.append([_btn(label, f"p:mc:{p['id']}", RED if p["action"] == "cancel" else GREEN)])
            elif p["status"] == pending.SCHEDULED:
                rows.append([_btn("📅 Already in calendar", "p:noop")])
        return rows

    def _meeting_buttons(self, it: Item) -> list | None:
        """Meeting buttons in the card. None: no meeting, skipped or already handled."""
        d = it.meeting
        if not d or d.get("skipped") or self._pending_of(it):
            return None
        m, a = d.get("meeting") or {}, d.get("analysis") or {}
        nid = it.nid
        rows = []
        if m.get("action") == "cancel":
            if m.get("kind") == "lesson":
                rows.append([_btn("🗑 Remove lesson from calendar", f"p:mx:{nid}", RED)])
        else:
            opts = [_btn(f"Option {i} · {mtg.option_str(o).split('–')[0]}", f"p:mo:{nid}.{i}", BLUE)
                    for i, o in enumerate(a.get("options") or [], 1)]
            rows += [opts[i:i + 2] for i in range(0, len(opts), 2)]
            if a.get("verdict") == "free" and a.get("accept_reply_text"):
                rows.append([_btn("✅ Accept", f"p:ma:{nid}", GREEN)])
        last = []
        if self.replies.replyable(nid):
            last.append(_btn("✍️ Own reply", f"p:a:{nid}", BLUE))
        last.append(_btn("⏭ Skip", f"p:mk:{nid}"))
        rows.append(last)
        return rows

    @staticmethod
    def wa_link(target, text: str) -> str | None:
        """https://wa.me/<number>?text=…: the number from the jid (…@s.whatsapp.net) or from "(+7…)" in the name."""
        meta = db.loads(target["meta"], {}) or {}
        jid = meta.get("jid") or ""
        num = jid.split("@")[0] if jid.endswith("@s.whatsapp.net") else ""
        if not num.isdigit():
            m = re.search(r"\(\+?(\d{7,15})\)", target["sender"] or "")
            num = m.group(1) if m else ""
        return f"https://wa.me/{num}?text={quote(text)}" if num else None

    async def _meeting_reply(self, nid: int, choice: int) -> str:
        """choice 0: "Accept", N: "Option N". A reply draft or text to copy."""
        it = next((i for i in self.items() if i.nid == nid), None)
        if it is None or not it.meeting:
            return "No longer relevant"
        m, a = it.meeting.get("meeting") or {}, it.meeting.get("analysis") or {}
        target = self.replies.target_of_notif(nid)
        if target is None:
            return "Message not found"
        opts = [{"start": o["start"], "end": o["end"]} for o in a.get("options") or []]
        if choice == 0:
            text, slot = a.get("accept_reply_text"), pending.proposed_slot(m, a)
            if not text or not slot:
                return "No exact time to accept"
            slots, status = [slot], pending.AGREED
        else:
            if not 1 <= choice <= len(opts):
                return "This option is gone"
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
            return f"Can't reply: {why}"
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
        """"Send" pressed: if this is a meeting reply, record a pending meeting."""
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
            self.flash("📅 Acceptance is being sent. You can add it to the calendar 👇")
            return True
        return False

    async def _calendar_view(self, pid: int) -> str:
        p = pending.get(self.conn, pid)
        if not p or p["status"] not in (pending.AGREED,):
            return "No longer relevant"
        try:
            pl = await asyncio.to_thread(pending.plan, pending.fill_student(self.conn, p))
        except Exception as ex:
            pl = {"error": f"{type(ex).__name__}: {str(ex)[:200]}"}
        self.st.update(view="cal", cal={"pid": pid, "plan": pl, "who": short_name(p["who"])})
        return ""

    def _cal(self) -> tuple[str, list]:
        c = self.st.get("cal") or {}
        pl, pid = c.get("plan") or {}, c.get("pid")
        dont = {"move": "✖️ Don't move", "delete": "✖️ Don't remove"}.get(pl.get("op"), "✖️ Don't add")
        back = [_btn("⬅️ Back", "p:b"), _btn(dont, f"p:mcn:{pid}")]
        if pl.get("error"):
            return f"📅 <b>Calendar</b>\n\n❌ {e(pl['error'])}", [back]
        op = pl.get("op")
        lines = ["📅 <b>" + {"create": "Create event", "move": "Move lesson",
                               "delete": "Delete lesson from calendar"}[op] + "</b>", "",
                 f"Title: <b>{e(pl['title'])}</b>"]
        if op == "move":
            lines.append(f"Was: {e(pl['from'])}")
            lines.append(f"Will be: {e(pending.slot_str(pl))} (Bangkok)")
        elif op == "delete":
            lines.append(f"When: {e(pl['from'])} (Bangkok)")
        else:
            lines.append(f"When: {e(pending.slot_str(pl))} (Bangkok)")
            lines.append("Color: green, like lessons" if pl.get("lesson")
                         else "Color: not green · reminder 30 minutes before · no guests")
        lines.append("Calendar: primary")
        if pl.get("conflicts"):
            lines += ["", "⚠️ <b>Time is busy:</b> " + e("; ".join(pl["conflicts"])),
                      "I won't add it: agree on another time first."]
            return "\n".join(lines), [back]
        lines += ["", "Nothing changes until you press the button below."]
        label = {"create": "✅ Create", "move": "✅ Move", "delete": "🗑 Yes, delete"}[op]
        return "\n".join(lines), [[_btn(label, f"p:mcy:{pid}", RED if op == "delete" else GREEN)], back]

    def _copy(self) -> tuple[str, list]:
        c = self.st.get("copy") or {}
        where = src_name(c.get("source") or "")
        lines = [f"📋 <b>Reply for {e(c.get('who') or '')} ({e(where)})</b>",
                 f"Nothing is sent to {e(where)} from here: copy the text (tap it) and send it yourself.",
                 "", f"<pre>{e(c.get('text') or '')}</pre>"]
        if c.get("link"):
            lines += ["", f'<a href="{e(c["link"])}">🟢 Open WhatsApp chat with this text</a>']
        kb = []
        if c.get("ex"):
            kb.append([_btn("✅ Sent it myself", f"p:pd:{c['ex']}", GREEN), _btn("🚫 Not needed", f"p:pn:{c['ex']}", RED)])
        p = pending.get(self.conn, c["pid"]) if c.get("pid") else None
        if p and p["status"] == pending.AGREED:
            kb.append([_btn("📅 Add to calendar", f"p:mc:{p['id']}", GREEN)])
        kb.append([_btn("⬅️ Back", "p:b")])
        return "\n".join(lines), kb

    # ---------- payment reminder (Daily Tracker) ----------
    def _pay(self) -> tuple[str, list]:
        r = exchange.get(self.conn, self.st.get("ex") or "")
        back = [_btn("⬅️ Home", "p:h")]
        if not r or r["status"] != exchange.TAKEN:
            return "💸 No longer relevant.", [back]
        name = exchange.student_name(r["student_id"]) or r["who"] or "?"
        target = exchange.reminder_chat(self.conn, r["student_id"])
        lines = [f"💸 <b>Reminder: {e(name)}</b>",
                 f"From the tracker (Daily Tracker): {e(r['summary'] or '')}"]
        if target is not None:
            lines.append(f"To: {e(target['sender'])} · {e(src_name(target['source']))}")
        else:
            lines.append("⚠️ The student's chat is not in \"Contacts\": the text can only be copied.")
        if r.get("result"):
            lines.append(f"<i>{e(r['result'])}</i>")
        if r["draft"] is None:
            lines += ["", "⏳ The draft is being prepared, the panel will update itself."]
            return "\n".join(lines), [[_btn("🚫 Not needed", f"p:pn:{r['id']}", RED)], back]
        lines += ["", "📝 <b>Draft:</b>", f"<blockquote>{e(r['draft'][:1500])}</blockquote>"]
        return "\n".join(lines), [[_btn("✅ Send", f"p:ps:{r['id']}", GREEN),
                                    _btn("✏️ Edit", f"p:pe:{r['id']}", BLUE),
                                    _btn("🚫 Not needed", f"p:pn:{r['id']}", RED)], back]

    def _pay_edit(self) -> tuple[str, list]:
        r = exchange.get(self.conn, self.st.get("ex") or "")
        lines = ["✏️ <b>Payment reminder</b>"]
        if r and r["draft"]:
            lines.append(f"Now:\n<blockquote>{e(r['draft'][:1500])}</blockquote>")
        lines += ["", "Write the new text here <b>as a normal message</b>. Nothing is sent without \"Send\"."]
        return "\n".join(lines), [[_btn("⬅️ Back", f"p:pv:{self.st.get('ex')}")]]

    async def _pay_send(self, ex_id: str) -> str:
        r = exchange.get(self.conn, ex_id)
        if not r or r["status"] != exchange.TAKEN or not r["draft"]:
            return "No longer relevant"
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

    # ---------- "Is this a student?" ("Contacts" sheet) ----------
    def _students(self) -> list[dict]:
        try:
            return gcal.students()
        except Exception:
            return []

    def _contact_question(self, it: Item) -> tuple[str, list]:
        last = it.last
        if not last.get("chat_key") or last.get("kind") not in (None, "personal", "email"):
            return "", []
        c = exchange.contact(self.conn, last["chat_key"])
        if c:
            if c["student_id"]:
                name = exchange.student_name(c["student_id"]) or c["student_id"]
                return f"👩‍🎓 {e(c['role'].capitalize())}: {e(name)} ({e(c['student_id'])})", []
            return "", []
        m, a = (it.meeting or {}).get("meeting") or {}, (it.meeting or {}).get("analysis") or {}
        if it.category != "students" and m.get("kind") != "lesson":
            return "", []
        guess = exchange.guess_student(last.get("sender") or "", a.get("student_id"), m.get("student"),
                                       self._students())
        nid = it.nid
        if guess:
            return (f"👩‍🎓 Is this student <b>{e(guess['name'])}</b> ({e(guess['id'])})?",
                    [[_btn("✅ Yes", f"p:cy:{nid}", GREEN), _btn("❌ No", f"p:cn:{nid}", RED),
                      _btn("📋 Choose", f"p:cp:{nid}", BLUE)]])
        return ("👩‍🎓 Is this a student or a parent? Choose so the bot remembers this chat.",
                [[_btn("📋 Choose", f"p:cp:{nid}", BLUE), _btn("❌ Not a student", f"p:cn:{nid}", RED)]])

    def _save_contact(self, nid: int, student_id: str | None, role: str) -> str:
        it = next((i for i in self.items() if i.nid == nid), None)
        if it is None:
            return "No longer relevant"
        exchange.save_contact(self.conn, chat_key=it.last["chat_key"], source=it.src,
                              name=short_name(it.last.get("sender") or ""), student_id=student_id, role=role)
        name = exchange.student_name(student_id) if student_id else None
        self.flash(f"👩‍🎓 Saved: {it.name} — {role}" + (f" ({name})" if name else ""))
        self.st.update(view="detail", item=nid, pick=None)
        return "Saved"

    def _pick(self) -> tuple[str, list]:
        nid = (self.st.get("pick") or {}).get("nid")
        sts = self._students()
        if not sts:
            return "📋 Can't read the Students sheet, try again later.", [[_btn("⬅️ Back", f"p:i:{nid}")]]
        btns = [_btn(f"{s['name']} · {s['id']}"[:40], f"p:cs:{nid}.{i}") for i, s in enumerate(sts)]
        kb = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        kb.append([_btn("❌ Not a student", f"p:cn:{nid}", RED), _btn("⬅️ Back", f"p:i:{nid}")])
        return "📋 <b>Whose chat is this?</b> Choose the student:", kb

    def _role(self) -> tuple[str, list]:
        pk = self.st.get("pick") or {}
        name = exchange.student_name(pk.get("sid")) or pk.get("sid")
        nid = pk.get("nid")
        return (f"👩‍🎓 <b>{e(name)}</b>: who is writing?",
                [[_btn("Student", f"p:cr:{nid}.u", GREEN), _btn("Parent", f"p:cr:{nid}.p", BLUE)],
                 [_btn("⬅️ Back", f"p:cp:{nid}")]])

    def _trash_confirm(self, it: Item) -> tuple[str, list]:
        mails = [m for m in it.msgs if m["status"] not in CLOSED]
        n = len(mails)
        lines = [f"🗑 <b>Move {'the email' if n == 1 else f'{n} {plural(n, "email")}'} to trash?</b>",
                 "", f"👤 {e(it.last['sender'])}", f"✉️ Mailbox: {e(src_name(it.src))}"]
        for m in mails[:5]:
            subj = (db.loads(m.get("meta"), {}) or {}).get("subject") or "(no subject)"
            lines.append(f"📨 {e(subj)}")
        lines += ["", "<i>Nothing is deleted forever: the email can be restored from the mailbox Trash "
                      "(Gmail keeps it for 30 days).</i>"]
        return "\n".join(lines), [[_btn("🗑 Yes, move to trash", f"p:delok:{it.nid}", RED)],
                                  [_btn("⬅️ Cancel", f"p:i:{it.nid}")]]

    def _reply_prompt(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        t = self.conn.execute("SELECT * FROM messages WHERE id=?", (o["target_id"],)).fetchone()
        where = "in Telegram" if o["source"] == "telegram" else f"by email from {src_name(o['source'])}"
        lines = [f"✍️ <b>Replying to: {e(short_name(t['sender']) if t else o['target_id'])}</b>", f"<i>{e(where)}</i>"]
        if t and (t["topic"] or t["summary"]):
            lines.append(f"To the message: {e(t['topic'] or t['summary'])}")
        if o["text"]:
            lines.append(f"\nCurrent text:\n<blockquote>{e(o['text'][:1500])}</blockquote>")
        lines += ["", "Write the reply <b>as a normal message</b> right here, in this chat.",
                  "Before sending I'll show how it will look. Nothing is sent without your \"Send\"."]
        return "\n".join(lines), [[_btn("📝 Use draft", f"p:od:{o['id']}", BLUE)],
                                  [_btn("⬅️ Don't reply", f"p:oc:{o['id']}")]]

    def _preview(self) -> tuple[str, list]:
        o = self.replies.row(self.st["oid"])
        head, _, body = (o["preview"] or "").partition("───────────\n")
        head_lines = [l for l in head.strip().splitlines() if not l.startswith("👁 Reply preview")]
        text = "👀 <b>This is how the reply will go, please check:</b>\n\n" + "\n".join(e(l) for l in head_lines) \
            + f"\n\n<blockquote>{e(body)}</blockquote>"
        kb = []
        if self.st.get("can_send"):
            kb.append([_btn("✅ Send", f"p:os:{o['id']}", GREEN)])
        kb.append([_btn("✏️ Rewrite", f"p:oe:{o['id']}", BLUE), _btn("✖️ Don't send", f"p:oc:{o['id']}", RED)])
        return text, kb

    # ---------- Bot API ----------
    async def show(self) -> None:
        """Edit the panel in place (silent). If there is nothing to edit, send a new silent panel."""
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
                log.warning("Panel edit failed (%s), sending a new one", err)
        await self._post(text, kb, sound=False)

    async def repost(self, sound: bool) -> None:
        """Delete the old panel and send a new one: this is how a notification arrives."""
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
        """Delete a message; Telegram won't delete ones older than 48 h, so then remove the text and buttons."""
        try:
            await self.bot.call("deleteMessage", chat_id=self.bot.owner, message_id=mid)
        except RuntimeError:
            try:
                await self.bot.call("editMessageText", chat_id=self.bot.owner, message_id=mid,
                                    text="⤵️ The panel was updated, it is below.", reply_markup={"inline_keyboard": []})
            except RuntimeError:
                pass

    async def maybe_refresh(self) -> None:
        if self.st.get("msg_id") and db.now() - (self.st.get("rendered_at") or 0) >= REFRESH_EVERY:
            await self.show()

    # ---------- button presses ----------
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
                toast = "Removed from the list" if n else "Already read"
                if n and it:
                    self.flash(f"👁 Read: {it.name}")
                st["view"] = "list" if st.get("scope") else "home"
            elif act == "ra":  # button on the home view; old panels may send it from the list too
                ids = [i.nid for i in self.items() if i.imp <= 2] if st["view"] != "list" else \
                    [i.nid for i in self.in_scope(self.items(), st.get("scope")) if i.imp <= 2]
                n = await self.bot.ack(ids)
                self.flash(f"⚪ Unimportant marked as read: {n}")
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
                    toast = "Meeting skipped"
            elif act == "mx" and arg:
                it = next((i for i in self.items() if i.nid == arg), None)
                target = self.replies.target_of_notif(arg)
                if it and it.meeting and target is not None:
                    pid = self._create_pending(target, it, {"nid": arg, "status": pending.AGREED, "slots": []})
                    toast = await self._calendar_view(pid)
            elif act == "mc" and arg:
                toast = await self._calendar_view(arg)
            elif act == "mcy" and arg:
                # own SQLite session in the thread: the panel's connection must not be passed to another thread
                ok, line = await asyncio.to_thread(lambda: pending.execute(db.connect(), arg))
                self.flash(line)
                toast = "Done" if ok else "Failed"
                st.update(view="detail" if st.get("item") else "home", cal=None)
            elif act == "mcn" and arg:
                pending.drop(self.conn, arg, "Gleb: don't add")
                self.flash("✖️ Not adding to calendar")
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
                        exchange.set_status(self.conn, sarg, exchange.REJECTED, "Gleb: not needed")
                        self.flash(f"🚫 Not sending the reminder: {r['who'] or sarg}")
                    else:
                        exchange.set_status(self.conn, sarg, exchange.DONE, "sent manually (copied text)")
                        self.flash(f"💸 Marked as sent: {r['who'] or sarg}")
                self.go_home()
                st.update(ex=None, copy=None)
            elif act == "cy" and arg:
                it = next((i for i in self.items() if i.nid == arg), None)
                m = (it.meeting or {}) if it else {}
                guess = exchange.guess_student(it.last.get("sender") or "", (m.get("analysis") or {}).get("student_id"),
                                               (m.get("meeting") or {}).get("student"), self._students()) if it else None
                toast = self._save_contact(arg, guess["id"], "student") if guess else "Couldn't tell who this is"
            elif act == "cn" and arg:
                toast = self._save_contact(arg, None, "other")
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
                    toast = self._save_contact(int(nid), pk["sid"], "student" if r == "u" else "parent")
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
                self.flash(f"👁 Read: {n}")
                toast = f"Read: {n}"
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
                    self.flash(f"⏳ Sending reply: {short_name(self.replies.who(o['target_id']))}…")
                    # acceptance: the home view shows "📅 Add to calendar" right away
                    st.update(view="home" if agreed or not st.get("scope") else "list", oid=None)
                    toast = "Sending"
                else:
                    toast = "Already sent or cancelled"
                    st["view"] = "list" if st.get("scope") else "home"
            elif act == "oe" and arg:
                o = self.replies.row(arg)
                if o and o["status"] == "draft":
                    st.update(view="reply", oid=arg)
            elif act == "oc" and arg:
                if self.replies.cancel(arg):
                    self.flash("✖️ Reply not sent")
                st.update(view="detail" if st.get("item") else "home", oid=None)
            elif act == "or" and arg:
                if self.replies.retry(arg):
                    st["retry"] = None
                    await self._to_preview(arg)
            await self._answer(cq, toast)
            if cq.get("message", {}).get("message_id") not in (None, st.get("msg_id")):
                await self.drop_message(cq["message"]["message_id"])  # button from an old panel
            await self.show()

    async def _answer(self, cq, text=""):
        try:
            await self.bot.call("answerCallbackQuery", callback_query_id=cq["id"], text=text)
        except RuntimeError:
            pass

    async def _trash(self, nid: int) -> str:
        """The row's emails → their mailbox Trash; status "trashed" in the DB and the sheet."""
        it = next((i for i in self.items() if i.nid == nid), None)
        back = "list" if self.st.get("scope") else "home"
        if it is None or not self.replies.can_trash(it.last):
            self.st["view"] = back
            return "No longer relevant"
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
                log.error("Not moved to trash %s: %s", m["id"], err)
                break
        if moved:
            q = ",".join("?" * len(moved))
            with db.tx(self.conn):
                self.conn.execute(f"UPDATE messages SET status=? WHERE id IN ({q})", (TRASHED, *moved))
                if len(moved) == len([m for m in it.msgs if m["status"] not in CLOSED]):
                    self.conn.execute("UPDATE notifications SET state='done', next_at=NULL WHERE id=?", (nid,))
            asyncio.create_task(self._sheet_status(moved, TRASHED))
            self.flash(f"🗑 In trash ({folder}): {it.name}" + (f", emails: {len(moved)}" if len(moved) > 1 else ""))
        if err:
            self.flash(f"❌ Not moved: {err}")
        self.st["view"] = back if not err else "detail"
        return "Moved to trash" if moved and not err else "Failed"

    async def _sheet_status(self, ids: list[str], status: str) -> None:
        if await self.bot.ensure_sheets():
            try:
                await asyncio.to_thread(with_retry, self.bot.sheets.set_status, ids, status)
            except Exception as ex:
                log.error("Status \"%s\" was not written to the sheet: %s", status, ex)

    async def _start_reply(self, nid: int, use_draft: bool) -> str:
        target = self.replies.target_of_notif(nid)
        why = self.replies.block(target)
        if why:
            return f"Can't reply: {why}"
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
            return "No longer relevant"
        draft = await self.replies.take_draft(oid)
        if not draft:
            self.st.update(view="reply", oid=oid)
            return "No draft: write the text as a message"
        self.replies.set_text(oid, draft)
        await self._to_preview(oid)
        return ""

    async def _to_preview(self, oid: int) -> None:
        _, can_send = await self.replies.build_preview(oid)
        self.st.update(view="preview", oid=oid, can_send=can_send)

    # ---------- text from Gleb ----------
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
                self.flash("💡 To reply, open a message and tap \"✍️ Reply\".")
            await self.show()
