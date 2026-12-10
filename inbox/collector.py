"""Telegram collector (Telethon, personal account).

Personal chats only: groups, channels, bots and the service account 777000 are ignored.
A message is written to "Inbox" right away, media is downloaded to data/media/,
voice and video are transcribed, then the shared pipeline (pipeline.py) runs:
debounce → claude -p → notification.

It sends nothing on its own. The exception is replies Gleb confirmed in the bot
or in the "Outbox" sheet (outbox queue, see outbox.py): this process sends them
to the same personal chat, because only it has the Telethon session.
Run: .venv/bin/python -m inbox.collector
"""
import asyncio
import logging
import signal
import sys

from telethon import TelegramClient, events
from telethon.tl.types import User

from . import config, db, media, outbox
from .pipeline import Incoming, Pipeline

log = logging.getLogger("collector")

SOURCE = "telegram"


def msg_key(chat_id: int, msg_id: int) -> str:
    return f"tg:{chat_id}:{msg_id}"


def sender_name(u) -> str:
    if u is None:
        return "?"
    name = " ".join(x for x in (getattr(u, "first_name", None), getattr(u, "last_name", None)) if x)
    if getattr(u, "username", None):
        name = f"{name} (@{u.username})" if name else f"@{u.username}"
    return name or str(getattr(u, "id", "?"))


class Collector:
    def __init__(self):
        self.client = TelegramClient(str(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
        self.pipe = Pipeline({SOURCE}, context_fn=self.context_for)
        self.conn = self.pipe.conn

    async def on_message(self, msg) -> bool:
        """True if the message is new and was taken for processing."""
        if not msg.is_private or msg.out:
            return False
        chat_id = msg.chat_id
        if chat_id in config.IGNORE_CHAT_IDS:
            return False
        sender = await msg.get_sender()
        if not isinstance(sender, User) or sender.bot or sender.is_self:
            return False
        key = msg_key(chat_id, msg.id)
        if self.pipe.exists(key):
            return False

        kind, desc = media.classify(msg)
        placeholder = desc
        if kind in ("voice", "video", "video_note", "photo", "image", "document") and not desc:
            placeholder = f"[{kind}, processing]"
        chat_key = f"tg:{chat_id}"
        with db.tx(self.conn):
            last = int(db.kv_get(self.conn, "tg_last_msg_id", 0))
            if msg.id > last:
                db.kv_set(self.conn, "tg_last_msg_id", msg.id)

        if kind:
            self.pipe.begin_processing(chat_key)  # evaluation waits for the transcript
        try:
            await self.pipe.ingest(Incoming(
                id=key, source=SOURCE, chat_key=chat_key, chat_id=chat_id, msg_id=msg.id,
                sender=sender_name(sender), text=msg.message or "", ts=int(msg.date.timestamp()),
                kind="personal", media_kind=kind, media_text=placeholder,
            ))
            if kind:
                res = await media.process(self.client, msg)
                await self.pipe.update_media(key, res["media_path"], res["media_text"], res["frames"])
        finally:
            if kind:
                self.pipe.end_processing(chat_key)
                self.pipe.schedule(chat_key)
        return True

    async def context_for(self, chat_key: str, rows: list[dict]) -> list[str]:
        chat_id = rows[0]["chat_id"]
        msgs = await self.client.get_messages(chat_id, limit=8, max_id=rows[0]["msg_id"])
        lines = []
        for m in reversed(msgs):
            who = "Gleb" if m.out else "Other person"
            body = (m.message or "").strip() or f"[{media.classify(m)[0] or 'attachment'}]"
            lines.append(f"- [{m.date.astimezone():%d.%m %H:%M}] {who}: {body[:400]}")
        return lines

    async def catch_up(self) -> None:
        """Messages that came while the service was off. Anything older than the saved ID is left alone."""
        last = int(db.kv_get(self.conn, "tg_last_msg_id", 0))
        dialogs = await self.client.get_dialogs(limit=100)
        users = [d for d in dialogs if d.is_user]
        top = max((d.message.id for d in users if d.message), default=0)
        if not last:
            db.kv_set(self.conn, "tg_last_msg_id", top)
            log.info("First run: skipping old messages, starting from ID %s", top)
            return
        n = 0
        for d in users:
            if not d.message or d.message.id <= last:
                continue
            async for m in self.client.iter_messages(d.entity, min_id=last, reverse=True):
                if not m.out and await self.on_message(m):
                    n += 1
        log.info("Catching up on missed messages: %d", n)

    async def on_outgoing(self, msg) -> None:
        """Gleb wrote in a personal chat (from any device): earlier incoming messages become "answered"."""
        if not msg.is_private or msg.chat_id in config.IGNORE_CHAT_IDS:
            return
        await self.pipe.mark_chat_answered(f"tg:{msg.chat_id}", int(msg.date.timestamp()))

    async def catch_up_answers(self) -> None:
        """Replies sent while the service was off."""
        chats = [r[0] for r in self.conn.execute(
            "SELECT DISTINCT chat_id FROM messages WHERE source=? AND status NOT IN ('answered')", (SOURCE,))]
        n = 0
        for chat_id in chats:
            try:
                last = await self.client.get_messages(chat_id, limit=1, from_user="me")
            except Exception as e:
                log.warning("Could not check replies in chat %s: %s", chat_id, e)
                continue
            if last:
                n += len(await self.pipe.mark_chat_answered(f"tg:{chat_id}", int(last[0].date.timestamp())))
        if n:
            log.info("Catching up on replies: marked \"answered\" %d", n)

    async def send_reply(self, o: dict, target: dict) -> str:
        """Confirmed reply to the same personal chat (only where the message came from)."""
        text = o["text"]
        if len(text) > outbox.TG_MAX:
            raise ValueError(f"text is longer than {outbox.TG_MAX} characters")
        chat_id = target["chat_id"]
        try:
            entity = await self.client.get_input_entity(chat_id)
        except ValueError:
            await self.client.get_dialogs(limit=200)  # load the chat access_hash into the session cache
            entity = await self.client.get_input_entity(chat_id)
        try:  # like a human: read first
            await self.client.send_read_acknowledge(entity, max_id=target["msg_id"])
        except Exception as e:
            log.warning("Could not mark as read before replying: %s", e)
        m = await self.client.send_message(entity, text, link_preview=False)
        return f"sent to Telegram ({target['sender']}), message {m.id}"

    async def run(self) -> None:
        await self.client.connect()
        if not await self.client.is_user_authorized():
            log.error("Telegram session is not authorized. Run: .venv/bin/python -m inbox.tg_login")
            sys.exit(2)
        me = await self.client.get_me()
        db.kv_set(self.conn, "tg_owner_id", me.id)
        log.info("Telegram: logged in as id=%s", me.id)
        await self.pipe._sheets()

        @self.client.on(events.NewMessage(incoming=True))
        async def handler(event):
            try:
                await self.on_message(event.message)
            except Exception:
                log.exception("Message processing error")

        @self.client.on(events.NewMessage(outgoing=True))
        async def out_handler(event):
            try:
                await self.on_outgoing(event.message)
            except Exception:
                log.exception("Outgoing message processing error")

        await self.catch_up()
        await self.catch_up_answers()
        asyncio.create_task(self.pipe.retry_loop())
        asyncio.create_task(outbox.Worker(self.pipe, {SOURCE}, self.send_reply).run())
        self.pipe.resume()
        log.info("Collector started, waiting for messages")
        await self.client.run_until_disconnected()


def setup_logging():
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    logging.getLogger("telethon").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main():
    setup_logging()
    if not config.TG_API_ID or not config.TG_API_HASH:
        log.error("TG_API_ID / TG_API_HASH are not set in .env")
        sys.exit(2)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    c = Collector()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, lambda: asyncio.ensure_future(c.client.disconnect()))
    loop.run_until_complete(c.run())


if __name__ == "__main__":
    main()
