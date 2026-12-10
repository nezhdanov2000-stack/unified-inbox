"""Сборщик WhatsApp: Baileys (Node.js, wa/bridge.mjs) как связанное устройство.

Только чтение: мост ничего не отправляет, не ставит «прочитано» и «печатает»,
не включает «в сети». Только личные чаты: группы, каналы, статусы и рассылки
отбрасываются ещё в мосте.

Мост запускается дочерним процессом и пишет события JSON-строками в stdout.
Дальше тот же конвейер, что у Telegram: строка во «Входящие» (источник
«whatsapp») → медиа (голос через Whisper, фото Claude как изображение,
видео: звук + кадры) → debounce → claude -p → уведомление в бот.

Если устройство отвязано, WhatsApp запретил доступ, сессию перехватили или
связь не вернулась за WA_MAX_RECONNECTS попыток, мост останавливается, сюда
приходит событие «stopped», бот шлёт Глебу сообщение, а служба выходит с кодом 2
(systemd её не перезапускает). Повторный запуск только руками.

Вход: node wa/bridge.mjs --login (QR в терминале), см. README.
Запуск: .venv/bin/python -m inbox.wa_collector
"""
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path

import httpx

from . import config, db, media
from .pipeline import Incoming, Pipeline

log = logging.getLogger("whatsapp")

SOURCE = "whatsapp"
BRIDGE = config.ROOT / "wa" / "bridge.mjs"
MEDIA_WAIT = 300          # сколько ждать скачивания медиа от моста
CHAT_LOG_DAYS = 30        # сколько хранить ленту для контекста
STOP_REASONS = {
    "fatal": "WhatsApp отключил устройство",
    "network": "WhatsApp: нет связи",
    "qr_requested": "WhatsApp требует повторного входа",
    "not_logged_in": "WhatsApp не подключён",
    "already_running": "WhatsApp: мост уже запущен",
    "crash": "WhatsApp: мост упал",
}


async def alert(text: str) -> None:
    """Сообщение Глебу в бот напрямую (служебное, без кнопки «Прочитал»)."""
    conn = db.connect()
    owner = config.OWNER_CHAT_ID or int(db.kv_get(conn, "tg_owner_id", 0) or 0)
    if not config.BOT_TOKEN or not owner:
        log.error("Не могу уведомить: нет BOT_TOKEN или OWNER_CHAT_ID")
        return
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.post(url, json={"chat_id": owner, "text": text, "disable_web_page_preview": True})
            if not r.json().get("ok"):
                log.error("Бот не принял уведомление: HTTP %s", r.status_code)
    except Exception as e:  # токен в URL — не логируем исключение целиком
        log.error("Не удалось отправить уведомление в бот: %s", type(e).__name__)


class WhatsAppCollector:
    def __init__(self):
        self.pipe = Pipeline({SOURCE}, context_fn=self.context_for)
        self.conn = self.pipe.conn
        self.proc: asyncio.subprocess.Process | None = None
        self.media_waiters: dict[str, asyncio.Future] = {}
        self.tasks: set[asyncio.Task] = set()
        self.stopped: dict | None = None
        self.shutting_down = False

    # ---------- контекст ----------
    def log_line(self, chat_key: str, ts: int, who: str, text: str) -> None:
        self.conn.execute("INSERT INTO chat_log(chat_key, ts, who, text) VALUES(?,?,?,?)",
                          (chat_key, ts, who, (text or "")[:1000]))

    async def context_for(self, chat_key: str, rows: list[dict]) -> list[str]:
        from datetime import datetime
        prev = self.conn.execute(
            "SELECT ts, who, text FROM chat_log WHERE chat_key=? AND ts<? ORDER BY ts DESC LIMIT 8",
            (chat_key, rows[0]["ts"])).fetchall()
        return [f"- [{datetime.fromtimestamp(r['ts']):%d.%m %H:%M}] "
                f"{'Глеб' if r['who'] == 'me' else 'Собеседник'}: {(r['text'] or '')[:400]}"
                for r in reversed(prev)]

    # ---------- события моста ----------
    def spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def on_event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "message":
            if ev.get("download"):
                # регистрируем ожидание до запуска задачи: событие media может прийти сразу
                self.media_waiters[ev["id"]] = asyncio.get_running_loop().create_future()
            self.spawn(self.on_message(ev))
        elif t == "media":
            fut = self.media_waiters.pop(ev.get("id"), None)
            if fut and not fut.done():
                fut.set_result(ev)
        elif t == "outgoing":
            chat_key = f"wa:{ev['jid']}"
            self.log_line(chat_key, int(ev["ts"]), "me", ev.get("text") or "")
            self.spawn(self.pipe.mark_chat_answered(chat_key, int(ev["ts"])))
        elif t == "ready":
            log.info("WhatsApp подключён (%s), жду сообщений", ev.get("me"))
            db.kv_set(self.conn, "wa_me", ev.get("me") or "")
        elif t == "stopped":
            self.stopped = ev
            log.warning("Мост остановился: %s — %s", ev.get("reason"), ev.get("text"))

    async def on_message(self, ev: dict) -> None:
        key = ev["id"]
        try:
            if self.pipe.exists(key):
                self.media_waiters.pop(key, None)
                return
            jid, ts = ev["jid"], int(ev["ts"])
            chat_key = f"wa:{jid}"
            kind, desc = ev.get("media_kind"), ev.get("media_desc")
            placeholder = desc
            if ev.get("download"):
                placeholder = (desc + " " if desc else "") + f"[{kind}, обрабатывается]"
            with db.tx(self.conn):
                if ts > int(db.kv_get(self.conn, "wa_last_ts", 0)):
                    db.kv_set(self.conn, "wa_last_ts", ts)
                self.log_line(chat_key, ts, "them", " ".join(x for x in (ev.get("text"), desc or (f"[{kind}]" if kind else None)) if x))

            if ev.get("download"):
                self.pipe.begin_processing(chat_key)  # оценка подождёт скачивание и расшифровку
            try:
                await self.pipe.ingest(Incoming(
                    id=key, source=SOURCE, chat_key=chat_key, msg_id=0, sender=ev.get("sender") or jid,
                    text=ev.get("text") or "", ts=ts, kind="личное", media_kind=kind, media_text=placeholder,
                    meta={"jid": jid, "wa_id": ev.get("wa_id")},
                ))
                if ev.get("download"):
                    await self.finish_media(key, kind, desc)
            finally:
                if ev.get("download"):
                    self.pipe.end_processing(chat_key)
                    self.pipe.schedule(chat_key)
        except Exception:
            log.exception("Ошибка обработки сообщения %s", key)

    async def finish_media(self, key: str, kind: str, desc: str | None) -> None:
        fut = self.media_waiters.get(key)
        try:
            res = await asyncio.wait_for(fut, MEDIA_WAIT) if fut else {"error": "нет ответа от моста"}
        except asyncio.TimeoutError:
            res = {"error": "скачивание не закончилось вовремя"}
        finally:
            self.media_waiters.pop(key, None)
        if res.get("error"):
            log.warning("Медиа %s: %s", key, res["error"])
            await self.pipe.update_media(key, None, (desc or f"[{kind}]") + f" ({res['error']})", [])
            return
        rel = res["path"]
        path = Path(rel) if Path(rel).is_absolute() else config.ROOT / rel
        out = await media.postprocess(kind, path)
        await self.pipe.update_media(key, rel, out.get("media_text", desc), out.get("frames", []))

    async def trim_loop(self) -> None:
        while True:
            self.conn.execute("DELETE FROM chat_log WHERE ts < ?", (db.now() - CHAT_LOG_DAYS * 86400,))
            await asyncio.sleep(86400)

    # ---------- процесс моста ----------
    async def run(self) -> int:
        if not BRIDGE.exists() or not (BRIDGE.parent / "node_modules" / "baileys").exists():
            log.error("Мост не установлен: cd wa && npm ci")
            return 2
        since = int(db.kv_get(self.conn, "wa_last_ts", 0) or 0)
        if not since:
            since = db.now()
            db.kv_set(self.conn, "wa_last_ts", since)
            log.info("Первый запуск: старые сообщения пропускаю, отсчёт с %d", since)

        await self.pipe._sheets()
        env = dict(os.environ,
                   DATA_DIR=str(config.DATA_DIR), WA_SESSION_DIR=str(config.WA_SESSION_DIR),
                   MAX_DOWNLOAD_MB=str(config.MAX_DOWNLOAD_MB), WA_MAX_RECONNECTS=str(config.WA_MAX_RECONNECTS))
        self.proc = await asyncio.create_subprocess_exec(
            config.NODE_BIN, str(BRIDGE), "--since", str(since),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None,
            cwd=str(config.ROOT), env=env, limit=4 * 1024 * 1024,
        )
        log.info("Мост WhatsApp запущен (pid %s)", self.proc.pid)
        retry = asyncio.create_task(self.pipe.retry_loop())
        trim = asyncio.create_task(self.trim_loop())
        self.pipe.resume()

        assert self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                break
            try:
                ev = json.loads(line)
            except ValueError:
                log.info("мост: %s", line.decode(errors="replace").rstrip()[:300])
                continue
            try:
                self.on_event(ev)
            except Exception:
                log.exception("Ошибка обработки события %s", ev.get("type"))

        rc = await self.proc.wait()
        # дать уже принятым сообщениям дописаться в таблицу
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=60)
        retry.cancel()
        trim.cancel()
        if self.shutting_down:
            return 0
        return await self.report_stop(rc)

    async def report_stop(self, rc: int) -> int:
        ev = self.stopped or {"reason": "crash", "text": f"процесс моста завершился с кодом {rc}"}
        reason = ev.get("reason") or "crash"
        title = STOP_REASONS.get(reason, "WhatsApp: сборщик остановлен")
        lines = [f"⚠️ {title}", ev.get("text") or "", "",
                 "Сборщик inbox-whatsapp остановлен и сам переподключаться не будет."]
        if reason in ("fatal", "qr_requested", "not_logged_in"):
            lines += ["Проверьте телефон (Настройки → Связанные устройства, нет ли предупреждений).",
                      "Чтобы подключить заново: systemctl --user stop inbox-whatsapp; "
                      "node wa/bridge.mjs --login; systemctl --user start inbox-whatsapp"]
        elif reason == "network":
            lines += ["Когда интернет вернётся: systemctl --user start inbox-whatsapp"]
        else:
            lines += ["Логи: journalctl --user -u inbox-whatsapp -n 100"]
        log.error("%s: %s (код моста %s)", title, ev.get("text"), rc)
        if reason != "already_running":
            await alert("\n".join(lines))
        db.kv_set(self.conn, "wa_stopped", json.dumps({"reason": reason, "text": ev.get("text"), "at": db.now()},
                                                       ensure_ascii=False))
        return 2 if reason != "crash" else 1

    def shutdown(self) -> None:
        self.shutting_down = True
        if self.proc and self.proc.returncode is None:
            self.proc.terminate()


def main():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    c = WhatsAppCollector()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, c.shutdown)
    sys.exit(loop.run_until_complete(c.run()))


if __name__ == "__main__":
    main()
