"""WhatsApp collector: Baileys (Node.js, wa/bridge.mjs) as a linked device.

Read-only: the bridge sends nothing, sets no "read" or "typing",
never goes "online". Personal chats only: groups, channels, statuses and broadcasts
are dropped already in the bridge.

The bridge runs as a child process and writes events as JSON lines to stdout.
Then the same pipeline as Telegram: a row in "Inbox" (source
"whatsapp") -> media (voice via Whisper, photos to Claude as images,
video: audio + frames) -> debounce -> claude -p -> notification in the bot.

If the device was unlinked, WhatsApp denied access, the session was taken over, or
the connection did not come back after WA_MAX_RECONNECTS attempts, the bridge stops,
a "stopped" event arrives here, the bot messages Gleb, and the service exits with code 2
(systemd does not restart it). Restart only by hand.

Login: node wa/bridge.mjs --login (QR in the terminal), see README.
Run: .venv/bin/python -m inbox.wa_collector
"""
import asyncio
import json
import logging
import os
import signal
import sys
from pathlib import Path

from . import config, db, media
from .alerts import alert
from .pipeline import Incoming, Pipeline

log = logging.getLogger("whatsapp")

SOURCE = "whatsapp"
BRIDGE = config.ROOT / "wa" / "bridge.mjs"
MEDIA_WAIT = 300          # how long to wait for the bridge to download media
CHAT_LOG_DAYS = 30        # how long to keep the chat log for context
STOP_REASONS = {
    "fatal": "WhatsApp disconnected the device",
    "network": "WhatsApp: no connection",
    "qr_requested": "WhatsApp needs a new login",
    "not_logged_in": "WhatsApp is not connected",
    "already_running": "WhatsApp: bridge already running",
    "crash": "WhatsApp: bridge crashed",
}


class WhatsAppCollector:
    def __init__(self):
        self.pipe = Pipeline({SOURCE}, context_fn=self.context_for)
        self.conn = self.pipe.conn
        self.proc: asyncio.subprocess.Process | None = None
        self.media_waiters: dict[str, asyncio.Future] = {}
        self.tasks: set[asyncio.Task] = set()
        self.stopped: dict | None = None
        self.shutting_down = False

    # ---------- context ----------
    def log_line(self, chat_key: str, ts: int, who: str, text: str) -> None:
        self.conn.execute("INSERT INTO chat_log(chat_key, ts, who, text) VALUES(?,?,?,?)",
                          (chat_key, ts, who, (text or "")[:1000]))

    async def context_for(self, chat_key: str, rows: list[dict]) -> list[str]:
        from datetime import datetime
        prev = self.conn.execute(
            "SELECT ts, who, text FROM chat_log WHERE chat_key=? AND ts<? ORDER BY ts DESC LIMIT 8",
            (chat_key, rows[0]["ts"])).fetchall()
        return [f"- [{datetime.fromtimestamp(r['ts']):%d.%m %H:%M}] "
                f"{'Gleb' if r['who'] == 'me' else 'Other person'}: {(r['text'] or '')[:400]}"
                for r in reversed(prev)]

    # ---------- bridge events ----------
    def spawn(self, coro) -> None:
        t = asyncio.create_task(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def on_event(self, ev: dict) -> None:
        t = ev.get("type")
        if t == "message":
            if ev.get("download"):
                # register the waiter before starting the task: the media event may arrive right away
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
            log.info("WhatsApp connected (%s), waiting for messages", ev.get("me"))
            db.kv_set(self.conn, "wa_me", ev.get("me") or "")
        elif t == "stopped":
            self.stopped = ev
            log.warning("Bridge stopped: %s — %s", ev.get("reason"), ev.get("text"))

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
                placeholder = (desc + " " if desc else "") + f"[{kind}, processing]"
            with db.tx(self.conn):
                if ts > int(db.kv_get(self.conn, "wa_last_ts", 0)):
                    db.kv_set(self.conn, "wa_last_ts", ts)
                self.log_line(chat_key, ts, "them", " ".join(x for x in (ev.get("text"), desc or (f"[{kind}]" if kind else None)) if x))

            if ev.get("download"):
                self.pipe.begin_processing(chat_key)  # evaluation waits for the download and transcription
            try:
                await self.pipe.ingest(Incoming(
                    id=key, source=SOURCE, chat_key=chat_key, msg_id=0, sender=ev.get("sender") or jid,
                    text=ev.get("text") or "", ts=ts, kind="personal", media_kind=kind, media_text=placeholder,
                    meta={"jid": jid, "wa_id": ev.get("wa_id")},
                ))
                if ev.get("download"):
                    await self.finish_media(key, kind, desc)
            finally:
                if ev.get("download"):
                    self.pipe.end_processing(chat_key)
                    self.pipe.schedule(chat_key)
        except Exception:
            log.exception("Error processing message %s", key)

    async def finish_media(self, key: str, kind: str, desc: str | None) -> None:
        fut = self.media_waiters.get(key)
        try:
            res = await asyncio.wait_for(fut, MEDIA_WAIT) if fut else {"error": "no answer from the bridge"}
        except asyncio.TimeoutError:
            res = {"error": "download did not finish in time"}
        finally:
            self.media_waiters.pop(key, None)
        if res.get("error"):
            log.warning("Media %s: %s", key, res["error"])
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

    # ---------- bridge process ----------
    async def run(self) -> int:
        if not BRIDGE.exists() or not (BRIDGE.parent / "node_modules" / "baileys").exists():
            log.error("Bridge is not installed: cd wa && npm ci")
            return 2
        since = int(db.kv_get(self.conn, "wa_last_ts", 0) or 0)
        if not since:
            since = db.now()
            db.kv_set(self.conn, "wa_last_ts", since)
            log.info("First run: skipping old messages, starting from %d", since)

        await self.pipe._sheets()
        env = dict(os.environ,
                   DATA_DIR=str(config.DATA_DIR), WA_SESSION_DIR=str(config.WA_SESSION_DIR),
                   MAX_DOWNLOAD_MB=str(config.MAX_DOWNLOAD_MB), WA_MAX_RECONNECTS=str(config.WA_MAX_RECONNECTS))
        self.proc = await asyncio.create_subprocess_exec(
            config.NODE_BIN, str(BRIDGE), "--since", str(since),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=None,
            cwd=str(config.ROOT), env=env, limit=4 * 1024 * 1024,
        )
        log.info("WhatsApp bridge started (pid %s)", self.proc.pid)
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
                log.info("bridge: %s", line.decode(errors="replace").rstrip()[:300])
                continue
            try:
                self.on_event(ev)
            except Exception:
                log.exception("Error processing event %s", ev.get("type"))

        rc = await self.proc.wait()
        # let already received messages finish writing to the sheet
        if self.tasks:
            await asyncio.wait(self.tasks, timeout=60)
        retry.cancel()
        trim.cancel()
        if self.shutting_down:
            return 0
        return await self.report_stop(rc)

    async def report_stop(self, rc: int) -> int:
        ev = self.stopped or {"reason": "crash", "text": f"bridge process exited with code {rc}"}
        reason = ev.get("reason") or "crash"
        title = STOP_REASONS.get(reason, "WhatsApp: collector stopped")
        lines = [f"⚠️ {title}", ev.get("text") or "", "",
                 "The inbox-whatsapp collector is stopped and will not reconnect by itself."]
        if reason in ("fatal", "qr_requested", "not_logged_in"):
            lines += ["Check the phone (Settings → Linked devices, look for warnings).",
                      "To connect again: systemctl --user stop inbox-whatsapp; "
                      "node wa/bridge.mjs --login; systemctl --user start inbox-whatsapp"]
        elif reason == "network":
            lines += ["When the internet is back: systemctl --user start inbox-whatsapp"]
        else:
            lines += ["Logs: journalctl --user -u inbox-whatsapp -n 100"]
        log.error("%s: %s (bridge code %s)", title, ev.get("text"), rc)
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
