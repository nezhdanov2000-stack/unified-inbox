"""Moves an email to the mailbox Trash (only after Gleb confirms it in the bot panel).

Nothing is deleted for good: the email is moved to the folder with the \\Trash attribute
(Gmail: "[Gmail]/Trash" or its localized name, Mail.ru: its Trash folder, iCloud: "Deleted Messages"),
where it can be restored from. Synchronous; called from asyncio via to_thread.
"""
import logging

from imapclient import IMAPClient
from imapclient.imapclient import TRASH

from . import db
from .mail_accounts import Account
from .mail_send import TIMEOUT

log = logging.getLogger("mail.trash")


def move_to_trash(acc: Account, row: dict) -> str:
    """Moves the email. An exception means it stayed in place. Returns where it was moved."""
    meta = db.loads(row.get("meta"), {}) or {}
    with IMAPClient(acc.host, port=acc.port, ssl=True, timeout=TIMEOUT) as c:
        c.login(acc.user, acc.password)
        trash = c.find_special_folder(TRASH)
        if not trash:
            raise RuntimeError("Trash folder not found in the mailbox")
        folder = meta.get("folder") or acc.folder
        info = c.select_folder(folder)  # read-write: the email leaves this folder
        uid = None
        if meta.get("uid") and str(info[b"UIDVALIDITY"]) == str(meta.get("uidvalidity")):
            if c.search(["UID", str(meta["uid"])]):
                uid = int(meta["uid"])
        if uid is None and meta.get("message_id"):
            found = c.search(["HEADER", "Message-ID", meta["message_id"]])
            uid = found[-1] if found else None
        if uid is None:
            raise RuntimeError(f"email not found in \"{folder}\" (already moved or deleted?)")
        if c.has_capability("MOVE"):
            c.move([uid], trash)
        else:  # copy to trash + flag; expunge only this email, leave other \Deleted ones alone
            c.copy([uid], trash)
            c.delete_messages([uid])
            if c.has_capability("UIDPLUS"):
                c.uid_expunge([uid])
    log.info("Email %s moved to \"%s\" (%s)", row["id"], trash, acc.name)
    return trash
