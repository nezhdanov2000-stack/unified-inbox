"""LINE collector: the official LINE extension in a real Google Chrome.

Read-only, and only the chat LIST: name, preview of the last message, time,
unread counter. Chats are never opened, nothing is clicked or typed,
so senders do not get "read" receipts. Nothing is sent.

All personal chats are processed; groups only if listed in LINE_GROUPS (by name).
New message = the unread counter went up, or the preview changed while the
counter is non-zero. Only the last message of a chat is visible: if several
arrived, the row gets the last one plus a "+N" note. If the preview changed
and unread is 0, Gleb replied from his phone: that chat's inbox rows -> "answered".

Changes are caught by a MutationObserver on the extension page (+ a safety poll
every LINE_SCAN_SECONDS). Then the shared pipeline: "Inbox" (source "line") ->
debounce -> claude -p -> notification.

If LINE shows the login screen (logged out), the service stops, sends a
message to the bot and exits with code 2 (systemd does not restart it).

Chrome runs separately (service inbox-line-chrome, --chrome mode): LINE for Chrome
loses the login when the browser closes, so the browser runs all the time, and the
collector only connects to it over CDP (127.0.0.1:LINE_CDP_PORT) and can restart freely.

Modes:
  --chrome  for the inbox-line-chrome service: regular Chrome with the secrets/line-profile profile.
  --setup   open that window (start the service): install the extension and log in with QR.
  --probe   open the extension page and show what the collector sees
            (structure and counts; names and texts are cut). For checking selectors.
  (no flags) the inbox-line service.
"""
import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
from datetime import datetime

from . import config, db
from .alerts import alert
from .pipeline import Incoming, Pipeline

log = logging.getLogger("line")

SOURCE = "line"
STORE_URL = f"https://chromewebstore.google.com/detail/line/{config.LINE_EXTENSION_ID}"
# the login screen must stay this long, so a page reload is not taken for a logout
LOGIN_CONFIRM_SECONDS = 60
NO_LIST_LIMIT = 5 * 60          # no list and no login screen for this long — stop too
CHAT_LOG_DAYS = 30

CHATS_ROUTE = os.getenv("LINE_CHATS_ROUTE", "").strip() or "#/chats"
# basic: the cookie encryption key is not in the GNOME keyring. After a reboot the keyring
# may be locked, and then the service could not read the session.
CHROME_ARGS = ["--password-store=basic", "--no-first-run", "--no-default-browser-check"]


def _sel(name: str, default: str) -> str:
    return os.getenv(f"LINE_SEL_{name}", "").strip() or default


# Extension DOM selectors (checked against LINE for Chrome, December 2026). Classes are CSS modules
# like chatlistItem-module__title_box__aDNJD: the hash at the end changes between versions,
# so we match a substring without it. If the markup changes, use --probe and LINE_SEL_* in .env.
#   div.chatlist_item
#     div.info
#       strong.title_box > span.text (name), span.member_count "(41)" — groups only
#       time.date
#       div.description > p.text (preview)
#       span.message_count "1" — unread
SELECTORS = {
    "item": _sel("ITEM", '[class*="chatlistItem-module__chatlist_item"]'),
    "name": _sel("NAME", '[class*="chatlistItem-module__title_box"] [class*="chatlistItem-module__text"]'),
    "preview": _sel("PREVIEW", '[class*="chatlistItem-module__description"]'),
    "time": _sel("TIME", '[class*="chatlistItem-module__date"]'),
    "badge": _sel("BADGE", '[class*="chatlistItem-module__message_count"]'),
    "group": _sel("GROUP", '[class*="chatlistItem-module__member_count"]'),
    "list": _sel("LIST", '[class*="chatlist-module__chatlist"]'),
    "login": _sel("LOGIN", '[class*="loginPage-module"], [class*="loginQr-module"], [class*="loginForm-module"]'),
    # a chat is open: the right panel has an input field (an empty panel is chatroom start_chat_box without it)
    "room": _sel("ROOM", '[class*="chatroom-module"] textarea, [class*="chatroom-module"] [contenteditable="true"]'),
}

EXTRACT_JS = r"""
(sel) => {
  const one = (root, s) => { if (!s) return null; try { return root.querySelector(s) } catch { return null } };
  const all = s => { try { return [...document.querySelectorAll(s)] } catch { return [] } };
  // the deepest matching element: the "title" class substring also matches the wrapper
  // "title_box" (name + time), but we need the title itself
  const leaf = (root, s) => {
    if (!s) return null;
    try { return [...root.querySelectorAll(s)].find(e => !e.querySelector(s)) || null } catch { return null }
  };
  const txt = (root, s) => ((leaf(root, s)?.innerText) || '').trim();
  const items = all(sel.item).map(el => {
    const badge = txt(el, sel.badge);
    const num = parseInt(badge.replace(/\D/g, ''), 10);
    return {
      name: txt(el, sel.name), preview: txt(el, sel.preview), time: txt(el, sel.time),
      unread: Number.isFinite(num) ? num : (badge ? 1 : 0),
      group: sel.group ? !!one(el, sel.group) : null,
      selected: /(^|[_-])(selected|active)/i.test(el.className || '') || el.getAttribute('aria-selected') === 'true',
    };
  });
  return {
    items,
    list: !!one(document, sel.list),
    login: !!one(document, sel.login) && items.length === 0,
    room: !!one(document, sel.room),
    title: document.title,
  };
}
"""

OBSERVER_JS = r"""
() => {
  if (window.__inboxObserver) return;
  let t = null;
  window.__inboxObserver = new MutationObserver(() => {
    clearTimeout(t);
    t = setTimeout(() => window.__inboxChanged && window.__inboxChanged(), 1500);
  });
  window.__inboxObserver.observe(document.body, { subtree: true, childList: true, characterData: true });
}
"""

GROUP_COUNT = re.compile(r"\s*\((\d+)\)\s*$")   # "Family (5)": groups show the member count in the list


def split_group(name: str) -> tuple[str, bool]:
    m = GROUP_COUNT.search(name)
    return (name[:m.start()].strip(), True) if m else (name.strip(), False)


def short(s: str, n: int = 2) -> str:
    """For --probe: do not show other people's names and texts in full."""
    s = (s or "").replace("\n", " ")
    return f"\"{s[:n]}…\" ({len(s)} chars)" if s else "—"


def chrome_bin() -> str | None:
    for b in ("google-chrome", "google-chrome-stable", "/opt/google/chrome/chrome"):
        p = shutil.which(b) or (b if os.path.exists(b) else None)
        if p:
            return p
    return None


def profile_in_use() -> bool:
    lock = config.LINE_PROFILE_DIR / "SingletonLock"
    if not os.path.islink(lock):
        return False
    try:
        pid = int(os.readlink(lock).rsplit("-", 1)[1])
        os.kill(pid, 0)
        return True
    except (ValueError, IndexError, ProcessLookupError, PermissionError):
        return False


def installed_extensions() -> list[tuple[str, str]]:
    """(id, name) of all extensions in the profile — to find LINE if its ID is different."""
    out = []
    for prof in ("Default", "Profile 1"):
        base = config.LINE_PROFILE_DIR / prof / "Extensions"
        for mf in base.glob("*/*/manifest.json") if base.exists() else []:
            try:
                m = json.loads(mf.read_text(encoding="utf-8-sig"))
            except (OSError, ValueError):
                continue
            name = m.get("name", "")
            if name.startswith("__MSG_"):
                key = name[6:-2]
                for loc in ("en", "ja", "ru"):
                    try:
                        msgs = json.loads((mf.parent / "_locales" / loc / "messages.json").read_text("utf-8-sig"))
                        name = next(v["message"] for k, v in msgs.items() if k.lower() == key.lower())
                        break
                    except (OSError, ValueError, StopIteration, KeyError):
                        pass
            out.append((mf.parent.parent.name, name))
    return out


def extension_installed() -> bool:
    return any((config.LINE_PROFILE_DIR / p / "Extensions" / config.LINE_EXTENSION_ID).exists()
               for p in ("Default", "Profile 1"))


# ---------------------------------------------------------------- setup
def setup() -> int:
    """Open the Chrome window with LINE (inbox-line-chrome service) to install the extension and log in."""
    if not chrome_bin():
        print("Google Chrome is not installed. See README, LINE section.")
        return 2
    r = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "inbox-line-chrome"])
    if r.returncode != 0:
        subprocess.run(["systemctl", "--user", "start", "inbox-line-chrome"], check=False)
    if extension_installed():
        print("Chrome window with LINE is open (inbox-line-chrome service).\n"
              "If it shows the login screen, scan the QR code with the iPhone. Do not close the window: "
              "closing Chrome = logging out of LINE.\n"
              "Then: systemctl --user start inbox-line")
    else:
        print("Chrome window is open on the LINE page in the Chrome Web Store: click \"Add to Chrome\", then open "
              "the extension (puzzle icon → LINE) and log in with QR. Do not close the window.")
        ids = installed_extensions()
        if ids:
            print("Already installed:", ", ".join(f"{i} {n}" for i, n in ids))
    return 0


# ---------------------------------------------------------------- browser
def chrome_command(url: str) -> list[str]:
    return [chrome_bin(), f"--user-data-dir={config.LINE_PROFILE_DIR}", *CHROME_ARGS,
            f"--remote-debugging-port={config.LINE_CDP_PORT}", "--remote-debugging-address=127.0.0.1",
            "--new-window", url]


def run_chrome() -> int:
    """--chrome mode (inbox-line-chrome service): regular Chrome with the LINE profile, runs all the time.

    LINE for Chrome loses the login when the browser closes, so Chrome lives separately
    from the collector: the collector can be restarted, the LINE session stays.
    """
    if not chrome_bin():
        print("Google Chrome is not installed")
        return 2
    if profile_in_use():
        print("The LINE profile is already open in another Chrome")
        return 2
    config.LINE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(config.LINE_PROFILE_DIR, 0o700)
    url = f"chrome-extension://{config.LINE_EXTENSION_ID}/{config.LINE_PAGE}" if extension_installed() else STORE_URL
    cmd = chrome_command(url)
    os.execv(cmd[0], cmd)  # Chrome becomes the main process of the service


class Browser:
    """Playwright connection over CDP to the Chrome from inbox-line-chrome (127.0.0.1:LINE_CDP_PORT).

    Why not launch_persistent_context(channel="chrome"): Chrome started by Playwright
    has navigator.webdriver = true, and LINE would not log in there. More importantly, the LINE
    login lives only while Chrome is open, so the collector never starts or closes Chrome.
    """

    def __init__(self):
        self.browser = None
        self.page = None

    async def connect(self, pw, wait: float = 60):
        url = f"chrome-extension://{config.LINE_EXTENSION_ID}/{config.LINE_PAGE}"
        loop = asyncio.get_running_loop()
        end, last = loop.time() + wait, None
        while True:
            try:
                self.browser = await pw.chromium.connect_over_cdp(f"http://127.0.0.1:{config.LINE_CDP_PORT}")
                break
            except Exception as e:
                last = e
                if loop.time() > end:
                    raise RuntimeError("Chrome with LINE is not running (systemctl --user start inbox-line-chrome)") from last
                await asyncio.sleep(2)
        ctx = self.browser.contexts[0]
        self.page = next((p for p in ctx.pages if p.url.startswith(url)), None)
        if self.page is None:
            # no LINE tab — open one (same Chrome session, the login is kept)
            self.page = await ctx.new_page()
            await self.page.goto(url, wait_until="domcontentloaded")
        return self.page

    async def close(self):
        try:
            if self.browser:
                await self.browser.close()  # for CDP this only disconnects, Chrome keeps running
        except Exception:
            pass


async def wait_logged_in(page, timeout: float) -> str:
    """Wait until LINE logs in by itself (the login screen turns into the app). -> 'ok' / 'login' / 'nolist'."""
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    state = "nolist"
    while loop.time() < end:
        try:
            snap = await page.evaluate(EXTRACT_JS, SELECTORS)
            route = page.url.partition("#")[2]
            if snap["login"]:
                state = "login"
            elif route not in ("", "/") or snap["list"] or snap["items"]:
                return "ok"
        except Exception:
            pass
        await asyncio.sleep(2)
    return state


async def show_chat_list(page) -> None:
    """Switch the app tab to the chat list (like clicking "Chats"). No chat is opened."""
    if page.url.partition("#")[2] != CHATS_ROUTE.lstrip("#"):
        await page.evaluate("r => { location.hash = r }", CHATS_ROUTE)
        await page.wait_for_timeout(3000)


async def probe() -> int:
    from playwright.async_api import async_playwright
    if not chrome_bin():
        print("Google Chrome is not installed. See README, LINE section.")
        return 2
    async with async_playwright() as pw:
        br = Browser()
        try:
            page = await br.connect(pw, wait=10)
        except RuntimeError as e:
            print(e)
            return 2
        state = await wait_logged_in(page, 10)
        print(f"Login: {state}, route: {page.url.partition('#')[2] or '—'}")
        nav = await page.evaluate(r"""() => [...document.querySelectorAll('[class*="gnb"] a, [class*="gnb"] button')]
            .map(e => [String(e.className).split(/\s+/)[0], e.getAttribute('href'), e.getAttribute('aria-label') || e.getAttribute('title')])""")
        print("Navigation:", nav)
        if state == "ok":
            await show_chat_list(page)
            await page.wait_for_timeout(4000)
        elif state == "login":
            print("LINE is not logged in: scan the QR code in the Chrome window (inbox-line-chrome service).")
        snap = await page.evaluate(EXTRACT_JS, SELECTORS)
        classes = await page.evaluate(r"""() => {
            const c = new Map();
            for (const el of document.querySelectorAll('[class]'))
              for (const k of String(el.className).split(/\s+/))
                if (/chat|list|item|title|name|text|message|badge|unread|date|time|login|qr|room|group|member/i.test(k))
                  c.set(k, (c.get(k) || 0) + 1);
            return [...c.entries()].sort((a, b) => b[1] - a[1]).slice(0, 60);
        }""")
        print(f"Page: {page.url}  title: {snap['title']!r}")
        print(f"Chat list: {'yes' if snap['list'] else 'no'}; login screen: {'yes' if snap['login'] else 'no'}; "
              f"chat open: {'YES' if snap['room'] else 'no'}")
        print(f"List items: {len(snap['items'])}")
        for it in snap["items"][:15]:
            name, is_group = split_group(it["name"])
            print(f"  name {short(name)}{' [group]' if is_group or it['group'] else ''}  preview {short(it['preview'])}  "
                  f"time {it['time'] or '—'}  unread {it['unread']}{'  [selected]' if it['selected'] else ''}")
        print("Classes on the page (for setting LINE_SEL_*):")
        for k, n in classes:
            print(f"  {n:4d}  {k}")
        await br.close()
    return 0


# ---------------------------------------------------------------- service
class LineCollector:
    def __init__(self):
        self.pipe = Pipeline({SOURCE}, context_fn=self.context_for)
        self.conn = self.pipe.conn
        self.state: dict[str, dict] = db.loads(db.kv_get(self.conn, "line_state"), None)
        self.groups = {g.casefold() for g in config.LINE_GROUPS}
        self.scan_lock = asyncio.Lock()
        self.login_since: float | None = None
        self.nolist_since: float | None = None
        self.stop_reason: tuple[str, str] | None = None
        self.done = asyncio.Event()
        self.room_warned = False

    async def context_for(self, chat_key: str, rows: list[dict]) -> list[str]:
        prev = self.conn.execute(
            "SELECT ts, who, text FROM chat_log WHERE chat_key=? AND ts<? ORDER BY ts DESC LIMIT 8",
            (chat_key, rows[0]["ts"])).fetchall()
        return [f"- [{datetime.fromtimestamp(r['ts']):%d.%m %H:%M}] "
                f"{'Gleb' if r['who'] == 'me' else 'Other person'}: {(r['text'] or '')[:400]}" for r in reversed(prev)]

    def wanted(self, name: str, is_group: bool) -> bool:
        return not is_group or name.casefold() in self.groups

    async def scan(self, page) -> None:
        async with self.scan_lock:
            try:
                snap = await page.evaluate(EXTRACT_JS, SELECTORS)
            except Exception as e:
                log.warning("Cannot read the page: %s", str(e)[:200])
                return
            if not snap["items"] and not snap["login"] and page.url.partition("#")[2] not in ("", "/"):
                await show_chat_list(page)  # another app tab is open (not a chat)
                snap = await page.evaluate(EXTRACT_JS, SELECTORS)
            await self.check_state(snap)
            if self.done.is_set() or not snap["items"]:
                return
            if snap["room"] or any(i["selected"] for i in snap["items"]):
                if not self.room_warned:
                    self.room_warned = True
                    log.warning("A chat is open in the LINE window — its messages get marked as read")
                    await alert("⚠️ LINE: a chat is open in the collector window. While it is open, its messages "
                                "show as read to the sender. Close the chat in the Chrome window "
                                "(the collector never clicks anything itself).")
            else:
                self.room_warned = False
            await self.diff(snap["items"])

    async def check_state(self, snap: dict) -> None:
        loop = asyncio.get_running_loop()
        now = loop.time()
        if snap["items"] or snap["list"]:
            self.login_since = self.nolist_since = None
            return
        if snap["login"]:
            self.login_since = self.login_since or now
            if now - self.login_since >= LOGIN_CONFIRM_SECONDS:
                self.stop("logout", "LINE logged out: the extension shows the login screen")
            return
        self.nolist_since = self.nolist_since or now
        if now - self.nolist_since >= NO_LIST_LIMIT:
            self.stop("no_list", f"chat list not visible for {NO_LIST_LIMIT // 60} min (LINE markup changed "
                                 "or the page did not load)")

    def stop(self, reason: str, text: str) -> None:
        if not self.done.is_set():
            self.stop_reason = (reason, text)
            self.done.set()

    async def diff(self, items: list[dict]) -> None:
        first_run = self.state is None
        state = dict(self.state or {})
        now = db.now()
        for it in items:
            raw = it["name"]
            if not raw:
                continue
            name, counted = split_group(raw)
            is_group = counted or bool(it["group"])
            cur = {"p": it["preview"], "t": it["time"], "u": it["unread"]}
            prev = state.get(raw)
            state[raw] = cur
            if first_run or prev is None or not self.wanted(name, is_group):
                continue  # first run / new chat in the list with no history — just remember it
            # ignore time: the label changes by itself ("12:30" -> "Yesterday")
            changed = cur["p"] != prev["p"]
            chat_key = f"line:{name}"
            if cur["u"] > prev["u"] or (cur["u"] > 0 and changed):
                await self.new_message(name, is_group, chat_key, cur, max(cur["u"] - prev["u"], 1), now)
            elif changed and cur["u"] == 0:
                # preview changed, no unread: the last message is Gleb's (he replied from his phone)
                self.conn.execute("INSERT INTO chat_log(chat_key, ts, who, text) VALUES(?,?,?,?)",
                                  (chat_key, now, "me", cur["p"][:1000]))
                await self.pipe.mark_chat_answered(chat_key, now)
        if first_run:
            log.info("First run: remembered %d chats, skipping old messages", len(state))
        self.state = state
        db.kv_set(self.conn, "line_state", json.dumps(state, ensure_ascii=False))

    async def new_message(self, name: str, is_group: bool, chat_key: str, cur: dict, added: int, now: int) -> None:
        h = hashlib.sha1(f"{name}|{cur['p']}|{cur['u']}".encode()).hexdigest()[:12]
        key = f"line:{hashlib.sha1(name.encode()).hexdigest()[:10]}:{h}"
        if self.pipe.exists(key):
            return
        note = f"[{added - 1} more unread before this — the LINE list shows only the last one]" if added > 1 else None
        self.conn.execute("INSERT INTO chat_log(chat_key, ts, who, text) VALUES(?,?,?,?)",
                          (chat_key, now, "them", cur["p"][:1000]))
        await self.pipe.ingest(Incoming(
            id=key, source=SOURCE, chat_key=chat_key, sender=name, text=cur["p"], ts=now,
            kind="group" if is_group else "personal", media_text=note,
            meta={"chat": name, "group": is_group, "unread": cur["u"], "time_label": cur["t"]},
        ))

    async def run(self) -> int:
        from playwright.async_api import async_playwright
        if not chrome_bin():
            log.error("Google Chrome is not installed")
            return 2
        if not extension_installed():
            log.error("No LINE extension in the profile. Run: python -m inbox.line_collector --setup")
            await alert("⚠️ LINE: collector not started — no extension in the profile. "
                        "Run: python -m inbox.line_collector --setup")
            return 2
        self.conn.execute("DELETE FROM chat_log WHERE chat_key LIKE 'line:%' AND ts < ?",
                          (db.now() - CHAT_LOG_DAYS * 86400,))
        await self.pipe._sheets()
        async with async_playwright() as pw:
            br = Browser()
            try:
                page = await br.connect(pw)
            except RuntimeError as e:
                self.stop("no_chrome", str(e))
                await self.report(*self.stop_reason)
                return 2
            log.info("Connected to Chrome with LINE")
            br.browser.on("disconnected", lambda *_: self.stop(
                "chrome_gone", "Chrome with LINE closed or crashed — LINE login lost"))
            page.on("close", lambda *_: self.stop("closed", "the LINE tab was closed"))
            state = await wait_logged_in(page, 60)
            if state != "ok":
                self.stop("logout" if state == "login" else "no_list",
                          "LINE logged out: the extension shows the login screen" if state == "login"
                          else "the LINE app did not load")
            else:
                log.info("LINE is logged in, opening the chat list")
                await show_chat_list(page)

            pending = asyncio.Event()
            await page.expose_function("__inboxChanged", lambda: pending.set())
            retry = asyncio.create_task(self.pipe.retry_loop())
            self.pipe.resume()

            async def observe():
                while not self.done.is_set():
                    try:
                        await page.evaluate(OBSERVER_JS)  # again after LINE reloads the page itself
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(pending.wait(), config.LINE_SCAN_SECONDS)
                    except asyncio.TimeoutError:
                        pass
                    pending.clear()
                    await self.scan(page)

            obs = asyncio.create_task(observe())
            log.info("LINE collector started, personal chats + groups: %s", ", ".join(config.LINE_GROUPS) or "none")
            await self.done.wait()
            obs.cancel()
            retry.cancel()
            await asyncio.gather(obs, retry, return_exceptions=True)  # wait until the tasks release the page
            reason, text = self.stop_reason or ("shutdown", "")
            if reason != "shutdown":
                await self.report(reason, text)
            await br.close()
        return {"shutdown": 0, "closed": 1}.get(reason, 2)

    async def report(self, reason: str, text: str) -> None:
        log.error("LINE: %s", text)
        lines = [f"⚠️ LINE: {text}", "", "The inbox-line collector is stopped and will not restart by itself."]
        if reason in ("logout", "chrome_gone", "no_chrome"):
            lines += ["To log in again: .venv/bin/python -m inbox.line_collector --setup "
                      "(opens the Chrome window with LINE), scan the QR code with the iPhone, do NOT close the window; "
                      "then systemctl --user start inbox-line"]
        elif reason == "no_list":
            lines += ["Check the Chrome window. To check the markup: python -m inbox.line_collector --probe"]
        else:
            lines = [f"⚠️ LINE: {text}. systemd will restart the collector (at most 5 times per hour)."]
        await alert("\n".join(lines))
        db.kv_set(self.conn, "line_stopped", json.dumps({"reason": reason, "text": text, "at": db.now()},
                                                         ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description="LINE collector (chat list only, read-only)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--setup", action="store_true", help="open the Chrome window with LINE: install the extension, log in")
    g.add_argument("--chrome", action="store_true", help="for the inbox-line-chrome service: start Chrome with LINE")
    g.add_argument("--probe", action="store_true", help="show what is visible on the extension page")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    if args.setup:
        sys.exit(setup())
    if args.chrome:
        sys.exit(run_chrome())
    if args.probe:
        sys.exit(asyncio.run(probe()))
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    c = LineCollector()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: c.stop("shutdown", ""))
    sys.exit(loop.run_until_complete(c.run()))


if __name__ == "__main__":
    main()
