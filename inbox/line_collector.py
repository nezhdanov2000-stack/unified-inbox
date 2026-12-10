"""Сборщик LINE: официальное расширение LINE в настоящем Google Chrome.

Только чтение и только СПИСОК чатов: имя, превью последнего сообщения, время,
счётчик непрочитанных. Чаты не открываются, ничего не нажимается и не вводится,
поэтому отправители не получают «прочитано». Ничего не отправляется.

Личные чаты обрабатываются все, группы — только из LINE_GROUPS (по названию).
Новое сообщение = вырос счётчик непрочитанных или поменялось превью при
ненулевом счётчике. Видно только последнее сообщение чата: если их пришло
несколько, в строку попадает последнее и пометка «+N». Если превью поменялось,
а непрочитанных 0, значит Глеб ответил с телефона: входящие этого чата → «отвечено».

Изменения ловит MutationObserver на странице расширения (+ страховочный опрос
раз в LINE_SCAN_SECONDS). Дальше общий конвейер: «Входящие» (источник «line») →
debounce → claude -p → уведомление.

Если LINE показывает экран входа (разлогинил), служба останавливается, шлёт
сообщение в бот и выходит с кодом 2 (systemd не перезапускает).

Chrome работает отдельно (служба inbox-line-chrome, режим --chrome): LINE для Chrome
теряет вход при закрытии браузера, поэтому браузер живёт постоянно, а сборщик только
подключается к нему по CDP (127.0.0.1:LINE_CDP_PORT) и может перезапускаться.

Режимы:
  --chrome  для службы inbox-line-chrome: обычный Chrome с профилем secrets/line-profile.
  --setup   открыть это окно (запустить службу): поставить расширение и войти по QR.
  --probe   открыть страницу расширения и показать, что видно сборщику
            (структуру и количество; имена и тексты обрезаны). Для сверки селекторов.
  (без ключей) служба inbox-line.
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
# экран входа должен продержаться столько, чтобы не принять за выход перезагрузку страницы
LOGIN_CONFIRM_SECONDS = 60
NO_LIST_LIMIT = 5 * 60          # ни списка, ни экрана входа столько времени — тоже стоп
CHAT_LOG_DAYS = 30

CHATS_ROUTE = os.getenv("LINE_CHATS_ROUTE", "").strip() or "#/chats"
# basic: ключ шифрования cookie не в связке ключей GNOME. Связка после перезагрузки
# может быть заперта, и служба тогда не смогла бы прочитать сессию.
CHROME_ARGS = ["--password-store=basic", "--no-first-run", "--no-default-browser-check"]


def _sel(name: str, default: str) -> str:
    return os.getenv(f"LINE_SEL_{name}", "").strip() or default


# Селекторы DOM расширения (сверены с LINE для Chrome, декабрь 2026). Классы — CSS-модули
# вида chatlistItem-module__title_box__aDNJD: хэш на конце меняется от версии к версии,
# поэтому ищем по подстроке без него. Поменяется разметка — --probe и LINE_SEL_* в .env.
#   div.chatlist_item
#     div.info
#       strong.title_box > span.text (имя), span.member_count «(41)» — только у групп
#       time.date
#       div.description > p.text (превью)
#       span.message_count «1» — непрочитанные
SELECTORS = {
    "item": _sel("ITEM", '[class*="chatlistItem-module__chatlist_item"]'),
    "name": _sel("NAME", '[class*="chatlistItem-module__title_box"] [class*="chatlistItem-module__text"]'),
    "preview": _sel("PREVIEW", '[class*="chatlistItem-module__description"]'),
    "time": _sel("TIME", '[class*="chatlistItem-module__date"]'),
    "badge": _sel("BADGE", '[class*="chatlistItem-module__message_count"]'),
    "group": _sel("GROUP", '[class*="chatlistItem-module__member_count"]'),
    "list": _sel("LIST", '[class*="chatlist-module__chatlist"]'),
    "login": _sel("LOGIN", '[class*="loginPage-module"], [class*="loginQr-module"], [class*="loginForm-module"]'),
    # открыт чат: в правой панели поле ввода (пустая панель — chatroom start_chat_box без него)
    "room": _sel("ROOM", '[class*="chatroom-module"] textarea, [class*="chatroom-module"] [contenteditable="true"]'),
}

EXTRACT_JS = r"""
(sel) => {
  const one = (root, s) => { if (!s) return null; try { return root.querySelector(s) } catch { return null } };
  const all = s => { try { return [...document.querySelectorAll(s)] } catch { return [] } };
  // самый вложенный подходящий элемент: по подстроке класса «title» подходит и обёртка
  // «title_box» (имя + время), а нужен сам заголовок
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

GROUP_COUNT = re.compile(r"\s*\((\d+)\)\s*$")   # «Семья (5)»: у групп в списке число участников


def split_group(name: str) -> tuple[str, bool]:
    m = GROUP_COUNT.search(name)
    return (name[:m.start()].strip(), True) if m else (name.strip(), False)


def short(s: str, n: int = 2) -> str:
    """Для --probe: не показывать чужие имена и тексты целиком."""
    s = (s or "").replace("\n", " ")
    return f"«{s[:n]}…» ({len(s)} симв.)" if s else "—"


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
    """(id, имя) всех расширений профиля — чтобы найти LINE, если его ID другой."""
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
    """Открыть окно Chrome с LINE (служба inbox-line-chrome) для установки расширения и входа."""
    if not chrome_bin():
        print("Google Chrome не установлен. См. README, раздел LINE.")
        return 2
    r = subprocess.run(["systemctl", "--user", "is-active", "--quiet", "inbox-line-chrome"])
    if r.returncode != 0:
        subprocess.run(["systemctl", "--user", "start", "inbox-line-chrome"], check=False)
    if extension_installed():
        print("Окно Chrome с LINE открыто (служба inbox-line-chrome).\n"
              "Если там экран входа — отсканируйте QR с iPhone. Окно не закрывайте: "
              "закрытие Chrome = выход из LINE.\n"
              "Потом: systemctl --user start inbox-line")
    else:
        print("Окно Chrome открыто на странице LINE в Chrome Web Store: «Установить», затем откройте "
              "расширение (значок пазла → LINE) и войдите по QR. Окно не закрывайте.")
        ids = installed_extensions()
        if ids:
            print("Уже установлены:", ", ".join(f"{i} {n}" for i, n in ids))
    return 0


# ---------------------------------------------------------------- браузер
def chrome_command(url: str) -> list[str]:
    return [chrome_bin(), f"--user-data-dir={config.LINE_PROFILE_DIR}", *CHROME_ARGS,
            f"--remote-debugging-port={config.LINE_CDP_PORT}", "--remote-debugging-address=127.0.0.1",
            "--new-window", url]


def run_chrome() -> int:
    """Режим --chrome (служба inbox-line-chrome): обычный Chrome с профилем LINE, работает постоянно.

    LINE для Chrome теряет вход при закрытии браузера, поэтому Chrome живёт отдельно
    от сборщика: сборщик можно перезапускать, сессия LINE остаётся.
    """
    if not chrome_bin():
        print("Google Chrome не установлен")
        return 2
    if profile_in_use():
        print("Профиль LINE уже открыт другим Chrome")
        return 2
    config.LINE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(config.LINE_PROFILE_DIR, 0o700)
    url = f"chrome-extension://{config.LINE_EXTENSION_ID}/{config.LINE_PAGE}" if extension_installed() else STORE_URL
    cmd = chrome_command(url)
    os.execv(cmd[0], cmd)  # Chrome становится главным процессом службы


class Browser:
    """Подключение Playwright по CDP к Chrome из inbox-line-chrome (127.0.0.1:LINE_CDP_PORT).

    Почему не launch_persistent_context(channel="chrome"): Chrome, запущенный Playwright,
    помечен navigator.webdriver = true, и LINE в нём не входил. А главное, вход LINE
    живёт только пока открыт Chrome, поэтому сборщик Chrome не запускает и не закрывает.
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
                    raise RuntimeError("Chrome с LINE не запущен (systemctl --user start inbox-line-chrome)") from last
                await asyncio.sleep(2)
        ctx = self.browser.contexts[0]
        self.page = next((p for p in ctx.pages if p.url.startswith(url)), None)
        if self.page is None:
            # вкладки LINE нет — открыть (это та же сессия Chrome, вход не теряется)
            self.page = await ctx.new_page()
            await self.page.goto(url, wait_until="domcontentloaded")
        return self.page

    async def close(self):
        try:
            if self.browser:
                await self.browser.close()  # для CDP только отключается, Chrome продолжает работать
        except Exception:
            pass


async def wait_logged_in(page, timeout: float) -> str:
    """Ждёт, пока LINE войдёт сам (экран входа сменится приложением). -> 'ok' / 'login' / 'nolist'."""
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
    """Переключить вкладку приложения на список чатов (как нажать «Чаты»). Ни один чат не открывается."""
    if page.url.partition("#")[2] != CHATS_ROUTE.lstrip("#"):
        await page.evaluate("r => { location.hash = r }", CHATS_ROUTE)
        await page.wait_for_timeout(3000)


async def probe() -> int:
    from playwright.async_api import async_playwright
    if not chrome_bin():
        print("Google Chrome не установлен. См. README, раздел LINE.")
        return 2
    async with async_playwright() as pw:
        br = Browser()
        try:
            page = await br.connect(pw, wait=10)
        except RuntimeError as e:
            print(e)
            return 2
        state = await wait_logged_in(page, 10)
        print(f"Вход: {state}, маршрут: {page.url.partition('#')[2] or '—'}")
        nav = await page.evaluate(r"""() => [...document.querySelectorAll('[class*="gnb"] a, [class*="gnb"] button')]
            .map(e => [String(e.className).split(/\s+/)[0], e.getAttribute('href'), e.getAttribute('aria-label') || e.getAttribute('title')])""")
        print("Навигация:", nav)
        if state == "ok":
            await show_chat_list(page)
            await page.wait_for_timeout(4000)
        elif state == "login":
            print("LINE не вошёл: отсканируйте QR в окне Chrome (служба inbox-line-chrome).")
        snap = await page.evaluate(EXTRACT_JS, SELECTORS)
        classes = await page.evaluate(r"""() => {
            const c = new Map();
            for (const el of document.querySelectorAll('[class]'))
              for (const k of String(el.className).split(/\s+/))
                if (/chat|list|item|title|name|text|message|badge|unread|date|time|login|qr|room|group|member/i.test(k))
                  c.set(k, (c.get(k) || 0) + 1);
            return [...c.entries()].sort((a, b) => b[1] - a[1]).slice(0, 60);
        }""")
        print(f"Страница: {page.url}  заголовок: {snap['title']!r}")
        print(f"Список чатов: {'да' if snap['list'] else 'нет'}; экран входа: {'да' if snap['login'] else 'нет'}; "
              f"открыт чат: {'ДА' if snap['room'] else 'нет'}")
        print(f"Элементов списка: {len(snap['items'])}")
        for it in snap["items"][:15]:
            name, is_group = split_group(it["name"])
            print(f"  имя {short(name)}{' [группа]' if is_group or it['group'] else ''}  превью {short(it['preview'])}  "
                  f"время {it['time'] or '—'}  непрочит. {it['unread']}{'  [выбран]' if it['selected'] else ''}")
        print("Классы на странице (для настройки LINE_SEL_*):")
        for k, n in classes:
            print(f"  {n:4d}  {k}")
        await br.close()
    return 0


# ---------------------------------------------------------------- служба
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
                f"{'Глеб' if r['who'] == 'me' else 'Собеседник'}: {(r['text'] or '')[:400]}" for r in reversed(prev)]

    def wanted(self, name: str, is_group: bool) -> bool:
        return not is_group or name.casefold() in self.groups

    async def scan(self, page) -> None:
        async with self.scan_lock:
            try:
                snap = await page.evaluate(EXTRACT_JS, SELECTORS)
            except Exception as e:
                log.warning("Страница не читается: %s", str(e)[:200])
                return
            if not snap["items"] and not snap["login"] and page.url.partition("#")[2] not in ("", "/"):
                await show_chat_list(page)  # открыта другая вкладка приложения (не чат)
                snap = await page.evaluate(EXTRACT_JS, SELECTORS)
            await self.check_state(snap)
            if self.done.is_set() or not snap["items"]:
                return
            if snap["room"] or any(i["selected"] for i in snap["items"]):
                if not self.room_warned:
                    self.room_warned = True
                    log.warning("В окне LINE открыт чат — его сообщения помечаются прочитанными")
                    await alert("⚠️ LINE: в окне сборщика открыт чат. Пока он открыт, его сообщения "
                                "помечаются прочитанными у отправителя. Закройте чат в окне Chrome "
                                "(сборщик сам ничего не нажимает).")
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
                self.stop("logout", "LINE разлогинил: в расширении экран входа")
            return
        self.nolist_since = self.nolist_since or now
        if now - self.nolist_since >= NO_LIST_LIMIT:
            self.stop("no_list", f"список чатов не виден {NO_LIST_LIMIT // 60} мин (разметка LINE поменялась "
                                 "или страница не загрузилась)")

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
                continue  # первый запуск/новый в списке чат без истории — только запоминаем
            # время не учитываем: метка сама меняется («12:30» → «Вчера»)
            changed = cur["p"] != prev["p"]
            chat_key = f"line:{name}"
            if cur["u"] > prev["u"] or (cur["u"] > 0 and changed):
                await self.new_message(name, is_group, chat_key, cur, max(cur["u"] - prev["u"], 1), now)
            elif changed and cur["u"] == 0:
                # превью сменилось, непрочитанных нет: последнее сообщение — Глеба (ответил с телефона)
                self.conn.execute("INSERT INTO chat_log(chat_key, ts, who, text) VALUES(?,?,?,?)",
                                  (chat_key, now, "me", cur["p"][:1000]))
                await self.pipe.mark_chat_answered(chat_key, now)
        if first_run:
            log.info("Первый запуск: запомнил %d чатов, старые сообщения пропускаю", len(state))
        self.state = state
        db.kv_set(self.conn, "line_state", json.dumps(state, ensure_ascii=False))

    async def new_message(self, name: str, is_group: bool, chat_key: str, cur: dict, added: int, now: int) -> None:
        h = hashlib.sha1(f"{name}|{cur['p']}|{cur['u']}".encode()).hexdigest()[:12]
        key = f"line:{hashlib.sha1(name.encode()).hexdigest()[:10]}:{h}"
        if self.pipe.exists(key):
            return
        note = f"[ещё {added - 1} непрочитанных до этого — в списке LINE видно только последнее]" if added > 1 else None
        self.conn.execute("INSERT INTO chat_log(chat_key, ts, who, text) VALUES(?,?,?,?)",
                          (chat_key, now, "them", cur["p"][:1000]))
        await self.pipe.ingest(Incoming(
            id=key, source=SOURCE, chat_key=chat_key, sender=name, text=cur["p"], ts=now,
            kind="группа" if is_group else "личное", media_text=note,
            meta={"chat": name, "group": is_group, "unread": cur["u"], "time_label": cur["t"]},
        ))

    async def run(self) -> int:
        from playwright.async_api import async_playwright
        if not chrome_bin():
            log.error("Google Chrome не установлен")
            return 2
        if not extension_installed():
            log.error("В профиле нет расширения LINE. Запустите: python -m inbox.line_collector --setup")
            await alert("⚠️ LINE: сборщик не запущен — нет расширения в профиле. "
                        "Нужно: python -m inbox.line_collector --setup")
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
            log.info("Подключился к Chrome с LINE")
            br.browser.on("disconnected", lambda *_: self.stop(
                "chrome_gone", "Chrome с LINE закрылся или упал — вход LINE потерян"))
            page.on("close", lambda *_: self.stop("closed", "вкладку LINE закрыли"))
            state = await wait_logged_in(page, 60)
            if state != "ok":
                self.stop("logout" if state == "login" else "no_list",
                          "LINE разлогинил: в расширении экран входа" if state == "login"
                          else "приложение LINE не загрузилось")
            else:
                log.info("LINE в аккаунте, открываю список чатов")
                await show_chat_list(page)

            pending = asyncio.Event()
            await page.expose_function("__inboxChanged", lambda: pending.set())
            retry = asyncio.create_task(self.pipe.retry_loop())
            self.pipe.resume()

            async def observe():
                while not self.done.is_set():
                    try:
                        await page.evaluate(OBSERVER_JS)  # заново после перезагрузки страницы самим LINE
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(pending.wait(), config.LINE_SCAN_SECONDS)
                    except asyncio.TimeoutError:
                        pass
                    pending.clear()
                    await self.scan(page)

            obs = asyncio.create_task(observe())
            log.info("Сборщик LINE запущен, личные чаты + группы: %s", ", ".join(config.LINE_GROUPS) or "нет")
            await self.done.wait()
            obs.cancel()
            retry.cancel()
            await asyncio.gather(obs, retry, return_exceptions=True)  # дождаться, пока задачи отпустят страницу
            reason, text = self.stop_reason or ("shutdown", "")
            if reason != "shutdown":
                await self.report(reason, text)
            await br.close()
        return {"shutdown": 0, "closed": 1}.get(reason, 2)

    async def report(self, reason: str, text: str) -> None:
        log.error("LINE: %s", text)
        lines = [f"⚠️ LINE: {text}", "", "Сборщик inbox-line остановлен и сам не перезапустится."]
        if reason in ("logout", "chrome_gone", "no_chrome"):
            lines += ["Войти заново: .venv/bin/python -m inbox.line_collector --setup "
                      "(откроет окно Chrome с LINE), отсканировать QR с iPhone, окно НЕ закрывать; "
                      "затем systemctl --user start inbox-line"]
        elif reason == "no_list":
            lines += ["Проверьте окно Chrome. Сверить разметку: python -m inbox.line_collector --probe"]
        else:
            lines = [f"⚠️ LINE: {text}. systemd перезапустит сборщик (не больше 5 раз за час)."]
        await alert("\n".join(lines))
        db.kv_set(self.conn, "line_stopped", json.dumps({"reason": reason, "text": text, "at": db.now()},
                                                         ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description="Сборщик LINE (только список чатов, только чтение)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--setup", action="store_true", help="открыть окно Chrome с LINE: установить расширение, войти")
    g.add_argument("--chrome", action="store_true", help="для службы inbox-line-chrome: запустить Chrome с LINE")
    g.add_argument("--probe", action="store_true", help="показать, что видно на странице расширения")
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
