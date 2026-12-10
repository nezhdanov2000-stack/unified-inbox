"""Письмо в «Корзину» ящика (только по подтверждению Глеба в панели бота).

Навсегда ничего не удаляется: письмо перемещается в папку с атрибутом \\Trash
(Gmail: «[Gmail]/Корзина», Mail.ru: «Корзина», iCloud: «Deleted Messages»),
откуда его можно вернуть. Синхронное, из asyncio через to_thread.
"""
import logging

from imapclient import IMAPClient
from imapclient.imapclient import TRASH

from . import db
from .mail_accounts import Account
from .mail_send import TIMEOUT

log = logging.getLogger("mail.trash")


def move_to_trash(acc: Account, row: dict) -> str:
    """Перемещает письмо. Исключение — письмо осталось на месте. Строка — куда переместили."""
    meta = db.loads(row.get("meta"), {}) or {}
    with IMAPClient(acc.host, port=acc.port, ssl=True, timeout=TIMEOUT) as c:
        c.login(acc.user, acc.password)
        trash = c.find_special_folder(TRASH)
        if not trash:
            raise RuntimeError("в ящике не найдена папка «Корзина»")
        folder = meta.get("folder") or acc.folder
        info = c.select_folder(folder)  # на запись: письмо уходит из этой папки
        uid = None
        if meta.get("uid") and str(info[b"UIDVALIDITY"]) == str(meta.get("uidvalidity")):
            if c.search(["UID", str(meta["uid"])]):
                uid = int(meta["uid"])
        if uid is None and meta.get("message_id"):
            found = c.search(["HEADER", "Message-ID", meta["message_id"]])
            uid = found[-1] if found else None
        if uid is None:
            raise RuntimeError(f"письмо не найдено в «{folder}» (уже перемещено или удалено?)")
        if c.has_capability("MOVE"):
            c.move([uid], trash)
        else:  # копия в корзину + пометка; expunge только этого письма, чужие \Deleted не трогаем
            c.copy([uid], trash)
            c.delete_messages([uid])
            if c.has_capability("UIDPLUS"):
                c.uid_expunge([uid])
    log.info("Письмо %s перемещено в «%s» (%s)", row["id"], trash, acc.name)
    return trash
