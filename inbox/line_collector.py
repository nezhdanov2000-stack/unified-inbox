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

Режимы:
  --setup   обычный Chrome с профилем secrets/line-profile: поставить расширение
            LINE из Chrome Web Store и войти по QR. Без Playwright и автоматизации.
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
import subprocess
import sys
from datetime import datetime

from . import config, db
from .alerts import alert
from .pipeline import Incoming, Pipeline

log = logging.getLogger("line")

SOURCE = "line"
STORE_URL = f"https://chromewebstore.google.com/detail/line/{config.LINE_EXTENSION_ID}"
LOGIN_CONFIRM_SECONDS = 30      # экран входа должен продержаться, прежде чем считать, что разлогинило
NO_LIST_LIMIT = 5 * 60          # ни списка, ни экрана входа столько времени — тоже стоп
CHAT_LOG_DAYS = 30

# Chrome-флаги Playwright, которые убираем: расширения должны работать, обновляться,
# а браузер не должен выдавать автоматизацию. Хранилище паролей задаём сами (как в --setup).
IGNORE_DEFAULT_ARGS = [
    "--disable-extensions",
    "--disable-component-extensions-with-background-pages",
    "--enable-automation",
    "--disable-background-networking",
    "--disable-component-update",
    "--disable-sync",
    "--password-store=basic",
]
# basic: ключ шифрования cookie не в связке ключей GNOME. Связка после перезагрузки
# может быть заперта, и служба тогда не смогла бы прочитать сессию.
CHROME_ARGS = ["--password-store=basic", "--no-first-run", "--no-default-browser-check"]


def _sel(name: str, default: str) -> str:
    return os.getenv(f"LINE_SEL_{name}", "").strip() or default


# Селекторы DOM расширения. Классы — CSS-модули вида chatlistItem-module__title__AbC12,
# поэтому ищем по подстроке. Если LINE поменяет разметку: --probe и переопределить в .env.
SELECTORS = {
    "item": _sel("ITEM", '[class*="chatlistItem"]:not([class*="chatlistItem"] [class*="chatlistItem"])'),
    "name": _sel("NAME", '[class*="title"], [class*="name"]'),
    "preview": _sel("PREVIEW", '[class*="text"], [class*="message"], [class*="desc"]'),
    "time": _sel("TIME", '[class*="date"], [class*="time"]'),
    "badge": _sel("BADGE", '[class*="badge"], [class*="unread"]'),
    "group": _sel("GROUP", ""),   # отметка группы внутри элемента списка, если есть
    "list": _sel("LIST", '[class*="chatlist"]'),
    "login": _sel("LOGIN", 'input[type="password"], [class*="login"], [class*="qrcode"], [class*="qrCode"]'),
    # открыт чат (есть поле ввода сообщения) — значит, кто-то открыл его руками
    "room": _sel("ROOM", '[class*="chatroom"] textarea, [class*="chatroom"] [contenteditable="true"]'),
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
    chrome = chrome_bin()
    if not chrome:
        print("Google Chrome не установлен. См. README, раздел LINE.")
        return 2
    if profile_in_use():
        print("Профиль занят (работает служба?). Сначала: systemctl --user stop inbox-line")
        return 3
    config.LINE_PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(config.LINE_PROFILE_DIR, 0o700)
    url = f"chrome-extension://{config.LINE_EXTENSION_ID}/{config.LINE_PAGE}" if extension_installed() else STORE_URL
    print("Открываю Chrome. Поставьте расширение LINE («Установить»), откройте его (значок пазла → LINE),\n"
          "войдите по QR-коду с iPhone и подтвердите на телефоне. Потом просто закройте окно Chrome.")
    subprocess.run([chrome, f"--user-data-dir={config.LINE_PROFILE_DIR}", *CHROME_ARGS, "--new-window", url])
    if extension_installed():
        print("Расширение LINE в профиле есть. Проверить: python -m inbox.line_collector --probe\n"
              "Запустить службу: systemctl --user start inbox-line")
        return 0
    print(f"Расширение {config.LINE_EXTENSION_ID} в профиле не найдено.")
    for ext_id, name in installed_extensions():
        print(f"  установлено: {ext_id}  {name}")
    print("Если LINE стоит под другим ID — впишите его в .env: LINE_EXTENSION_ID=...")
    return 1


# ---------------------------------------------------------------- браузер
async def open_page(pw):
    ctx = await pw.chromium.launch_persistent_context(
        str(config.LINE_PROFILE_DIR), channel="chrome", headless=False,
        ignore_default_args=IGNORE_DEFAULT_ARGS, args=CHROME_ARGS,
        no_viewport=True,  # окно обычного размера, как у человека
    )
    url = f"chrome-extension://{config.LINE_EXTENSION_ID}/{config.LINE_PAGE}"
    page = ctx.pages[0] if ctx.pages else await ctx.new_page()
    # остальные вкладки восстановленной сессии не трогаем, только используем первую
    await page.goto(url, wait_until="domcontentloaded")
    return ctx, page


async def probe() -> int:
    from playwright.async_api import async_playwright
    if not chrome_bin():
        print("Google Chrome не установлен. См. README, раздел LINE.")
        return 2
    if profile_in_use():
        print("Профиль занят (работает служба?). Сначала: systemctl --user stop inbox-line")
        return 3
    async with async_playwright() as pw:
        ctx, page = await open_page(pw)
        await page.wait_for_timeout(12000)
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
        await ctx.close()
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
        if profile_in_use():
            log.error("Профиль Chrome занят (открыт --setup или другой экземпляр)")
            return 2
        self.conn.execute("DELETE FROM chat_log WHERE chat_key LIKE 'line:%' AND ts < ?",
                          (db.now() - CHAT_LOG_DAYS * 86400,))
        await self.pipe._sheets()
        async with async_playwright() as pw:
            ctx, page = await open_page(pw)
            log.info("Chrome открыт: %s", page.url)
            ctx.on("close", lambda *_: self.stop("closed", "окно Chrome с LINE закрыто"))
            page.on("close", lambda *_: self.stop("closed", "вкладка LINE закрыта"))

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

            await page.wait_for_timeout(5000)
            obs = asyncio.create_task(observe())
            log.info("Сборщик LINE запущен, личные чаты + группы: %s", ", ".join(config.LINE_GROUPS) or "нет")
            await self.done.wait()
            obs.cancel()
            retry.cancel()
            reason, text = self.stop_reason or ("shutdown", "")
            if reason != "shutdown":
                await self.report(reason, text)
            try:
                await ctx.close()
            except Exception:
                pass
        return {"shutdown": 0, "closed": 1}.get(reason, 2)

    async def report(self, reason: str, text: str) -> None:
        log.error("LINE: %s", text)
        lines = [f"⚠️ LINE: {text}", "", "Сборщик inbox-line остановлен и сам не перезапустится."]
        if reason == "logout":
            lines += ["Войти заново: systemctl --user stop inbox-line; "
                      "python -m inbox.line_collector --setup (войти по QR, закрыть окно); "
                      "systemctl --user start inbox-line"]
        elif reason == "no_list":
            lines += ["Проверьте окно Chrome. Сверить разметку: python -m inbox.line_collector --probe"]
        else:
            lines = [f"⚠️ LINE: {text}. systemd перезапустит сборщик (не больше 3 раз за час)."]
        await alert("\n".join(lines))
        db.kv_set(self.conn, "line_stopped", json.dumps({"reason": reason, "text": text, "at": db.now()},
                                                         ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(description="Сборщик LINE (только список чатов, только чтение)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--setup", action="store_true", help="поставить расширение и войти (обычный Chrome)")
    g.add_argument("--probe", action="store_true", help="показать, что видно на странице расширения")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    if args.setup:
        sys.exit(setup())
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
