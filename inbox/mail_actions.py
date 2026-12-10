"""Email actions over IMAP: trash, read, move, archive.

Synchronous functions (from asyncio via to_thread). Nothing is deleted for good:
emails are only moved (MOVE, or without it COPY + \\Deleted + UID EXPUNGE
of exactly these emails). If the server supports neither MOVE nor UIDPLUS, the action is refused,
so that other flagged emails are not wiped by a general EXPUNGE.
"""
import logging
import shlex
import time
from dataclasses import dataclass, field
from email.header import decode_header, make_header

from imapclient import IMAPClient
from imapclient.exceptions import IMAPClientAbortError, IMAPClientError, ProtocolError
from imapclient.imapclient import ALL, ARCHIVE, SEEN, TRASH

from .mail_accounts import Account
from .mail_send import TIMEOUT

log = logging.getLogger("mail.actions")

TRASH_CMD, READ_CMD, MOVE_CMD, ARCHIVE_CMD = "trash", "read", "move", "archive"
CHUNK = 500  # for SEARCH and flags
MOVE_BATCH = 50  # Gmail refuses big MOVE/COPY commands with "System Error (Failure)"
MOVE_PAUSE = 0.5  # seconds between move batches
ARCHIVE_NAMES = ("Archive", "Архив", "Archives")  # matches Russian and English folder names on the server


@dataclass
class Found:
    folder: str
    uidvalidity: int
    uids: list[int]
    samples: list[str] = field(default_factory=list)  # "from — subject" of the latest emails


def connect(acc: Account) -> IMAPClient:
    c = IMAPClient(acc.host, port=acc.port, ssl=True, timeout=TIMEOUT)
    c.login(acc.user, acc.password)
    return c


def _dec(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        v = v.decode("utf-8", "replace")
    try:
        return str(make_header(decode_header(v)))
    except Exception:
        return v


def _samples(c: IMAPClient, uids: list[int], n: int = 5) -> list[str]:
    out = []
    pick = sorted(uids)[-n:][::-1]
    if not pick:
        return out
    for uid, d in sorted(c.fetch(pick, ["ENVELOPE"]).items(), reverse=True):
        env = d.get(b"ENVELOPE")
        if env is None:
            continue
        frm = ""
        if env.from_:
            a = env.from_[0]
            frm = _dec(a.name) or f"{_dec(a.mailbox)}@{_dec(a.host)}"
        out.append(f"{frm} — {_dec(env.subject) or '(no subject)'}")
    return out


def search(acc: Account, query: str, folder: str | None = None) -> Found:
    """IMAP SEARCH (read-only: the folder is opened readonly)."""
    query = " ".join(query.split())  # no line breaks
    folder = folder or acc.folder
    with connect(acc) as c:
        info = c.select_folder(folder, readonly=True)
        try:
            query.encode("ascii")
            uids = c.search(query)  # as is: parentheses, OR, X-GM-RAW work
        except UnicodeEncodeError:
            # non-ASCII (e.g. Cyrillic): split into words so imapclient sends them as UTF-8 literals
            uids = c.search(shlex.split(query), charset="UTF-8")
        uids = sorted(int(u) for u in uids)
        return Found(folder, int(info[b"UIDVALIDITY"]), uids, _samples(c, uids))


def find_message_id(acc: Account, message_id: str, folder: str | None = None) -> Found:
    folder = folder or acc.folder
    with connect(acc) as c:
        info = c.select_folder(folder, readonly=True)
        uids = sorted(int(u) for u in c.search(["HEADER", "Message-ID", message_id]))
        return Found(folder, int(info[b"UIDVALIDITY"]), uids, _samples(c, uids))


def _dest(c: IMAPClient, action: str, arg: str, src: str) -> str:
    if action == TRASH_CMD:
        d = c.find_special_folder(TRASH)
        if not d:
            raise RuntimeError("Trash folder not found in the mailbox")
        return d
    if action == ARCHIVE_CMD:
        # Gmail: archive is "All Mail" (the email just leaves INBOX)
        d = c.find_special_folder(ARCHIVE) or c.find_special_folder(ALL)
        if not d:
            names = {name.lower(): name for _, _, name in c.list_folders()}
            d = next((names[n.lower()] for n in ARCHIVE_NAMES if n.lower() in names), None)
        if not d:
            raise RuntimeError("no archive folder in the mailbox; use \"move\" with a folder name")
        return d
    if action == MOVE_CMD:
        want = (arg or "").strip()
        if not want:
            raise RuntimeError("no folder given (\"text\" column)")
        folders = [name for _, _, name in c.list_folders()]
        if want not in folders:
            low = [f for f in folders if f.lower() == want.lower()]
            if len(low) != 1:
                raise RuntimeError(f"folder \"{want}\" does not exist in the mailbox (new folders are not created)")
            want = low[0]
        return want
    raise ValueError(action)


class PartialMove(RuntimeError):
    """Some emails were moved, then the server refused the rest or the connection broke."""

    def __init__(self, moved: list[int], failed: list[int], dest: str, error: str):
        self.moved, self.failed, self.dest, self.error = moved, failed, dest, error
        super().__init__(f"moved {len(moved)}, not moved {len(failed)}: {error}")


def _move_cmd(c: IMAPClient, uids: list[int], dest: str) -> None:
    if c.has_capability("MOVE"):
        c.move(uids, dest)
        return
    if not c.has_capability("UIDPLUS"):
        raise RuntimeError("server supports neither MOVE nor UIDPLUS: cannot move safely")
    c.copy(uids, dest)  # on exception the emails stay in place
    c.delete_messages(uids)
    c.uid_expunge(uids)  # only these emails


def _move(c: IMAPClient, uids: list[int], dest: str, batch: int = MOVE_BATCH,
          pause: float = MOVE_PAUSE) -> list[int]:
    """Moves in batches of `batch`. A batch the server refuses is split in half and retried,
    down to single emails. A batch that fails completely stops the run. A broken connection
    stops it at once. → moved uids; raises PartialMove if anything was not moved."""
    moved: list[int] = []
    failed: list[int] = []
    errors: list[str] = []

    def one(part: list[int]) -> None:
        try:
            _move_cmd(c, part, dest)
            moved.extend(part)
        except (IMAPClientAbortError, ProtocolError, OSError):
            raise  # connection is gone: no retries on it
        except IMAPClientError as e:
            errors.append(str(e))
            if len(part) == 1:
                failed.extend(part)
                return
            log.warning("move of %d emails refused (%s): splitting", len(part), e)
            mid = len(part) // 2
            one(part[:mid])
            one(part[mid:])

    if not c.has_capability("MOVE") and not c.has_capability("UIDPLUS"):
        raise RuntimeError("server supports neither MOVE nor UIDPLUS: cannot move safely")
    for i in range(0, len(uids), batch):
        part = uids[i:i + batch]
        if i and pause:
            time.sleep(pause)
        before = len(moved)
        try:
            one(part)
        except Exception as e:
            rest = [u for u in uids if u not in set(moved)]
            if not moved:
                raise
            raise PartialMove(moved, rest, dest, f"{type(e).__name__}: {e}") from e
        if len(moved) == before:  # the whole batch was refused, even one by one: stop
            rest = [u for u in uids if u not in set(moved)]
            if not moved:
                raise RuntimeError(f"move failed: {errors[-1] if errors else 'refused'}")
            raise PartialMove(moved, rest, dest, errors[-1] if errors else "refused")
    if failed:
        raise PartialMove(moved, failed, dest, errors[-1] if errors else "refused")
    return moved


def apply(acc: Account, action: str, folder: str, uidvalidity: int, uids: list[int], arg: str = "") -> tuple[list[int], str]:
    """Runs the action on emails still in the folder. → (processed uids, destination)."""
    with connect(acc) as c:
        dest = "" if action == READ_CMD else _dest(c, action, arg, folder)
        if dest and dest == folder:
            raise RuntimeError(f"the emails are already in \"{dest}\"")
        info = c.select_folder(folder)
        if int(info[b"UIDVALIDITY"]) != int(uidvalidity):
            raise RuntimeError("the mailbox folder was recreated (UIDVALIDITY changed): find the emails again")
        present: list[int] = []
        for i in range(0, len(uids), CHUNK):
            part = uids[i:i + CHUNK]
            present += c.search(["UID", ",".join(map(str, part))])
        present = sorted(set(int(u) for u in present) & set(uids))
        if not present:
            return [], dest
        if action == READ_CMD:
            for i in range(0, len(present), CHUNK):
                c.add_flags(present[i:i + CHUNK], [SEEN])
        else:
            try:
                _move(c, present, dest)
            except PartialMove as e:
                log.warning("%s: %s moved %d of %d emails from \"%s\" → \"%s\": %s", acc.name, action,
                            len(e.moved), len(present), folder, dest, e.error)
                raise
    log.info("%s: %s %d emails from \"%s\"%s", acc.name, action, len(present), folder, f" → \"{dest}\"" if dest else "")
    return present, dest
