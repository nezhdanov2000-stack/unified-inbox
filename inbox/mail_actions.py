"""Действия с письмами по IMAP: в корзину, прочитано, переместить, в архив.

Синхронные функции (из asyncio — через to_thread). Навсегда ничего не удаляется:
письма только перемещаются (MOVE, а без него — COPY + \\Deleted + UID EXPUNGE
именно этих писем). Если сервер не умеет ни MOVE, ни UIDPLUS, действие отказывается,
чтобы не стирать чужие помеченные письма общим EXPUNGE.
"""
import logging
import shlex
from dataclasses import dataclass, field
from email.header import decode_header, make_header

from imapclient import IMAPClient
from imapclient.imapclient import ALL, ARCHIVE, SEEN, TRASH

from .mail_accounts import Account
from .mail_send import TIMEOUT

log = logging.getLogger("mail.actions")

TRASH_CMD, READ_CMD, MOVE_CMD, ARCHIVE_CMD = "trash", "read", "move", "archive"
CHUNK = 500
ARCHIVE_NAMES = ("Archive", "Архив", "Archives")


@dataclass
class Found:
    folder: str
    uidvalidity: int
    uids: list[int]
    samples: list[str] = field(default_factory=list)  # «от — тема» последних писем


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
        out.append(f"{frm} — {_dec(env.subject) or '(без темы)'}")
    return out


def search(acc: Account, query: str, folder: str | None = None) -> Found:
    """IMAP SEARCH (только чтение: папка открывается readonly)."""
    query = " ".join(query.split())  # без переводов строк
    folder = folder or acc.folder
    with connect(acc) as c:
        info = c.select_folder(folder, readonly=True)
        try:
            query.encode("ascii")
            uids = c.search(query)  # как есть: работают скобки, OR, X-GM-RAW
        except UnicodeEncodeError:
            # кириллица: по словам, чтобы imapclient отправил её литералами в UTF-8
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
            raise RuntimeError("в ящике не найдена папка «Корзина»")
        return d
    if action == ARCHIVE_CMD:
        # Gmail: архив — «Вся почта» (письмо просто уходит из «Входящих»)
        d = c.find_special_folder(ARCHIVE) or c.find_special_folder(ALL)
        if not d:
            names = {name.lower(): name for _, _, name in c.list_folders()}
            d = next((names[n.lower()] for n in ARCHIVE_NAMES if n.lower() in names), None)
        if not d:
            raise RuntimeError("в ящике нет папки архива — используйте «переместить» с именем папки")
        return d
    if action == MOVE_CMD:
        want = (arg or "").strip()
        if not want:
            raise RuntimeError("не указана папка (колонка «текст»)")
        folders = [name for _, _, name in c.list_folders()]
        if want not in folders:
            low = [f for f in folders if f.lower() == want.lower()]
            if len(low) != 1:
                raise RuntimeError(f"папки «{want}» нет в ящике (новые папки не создаю)")
            want = low[0]
        return want
    raise ValueError(action)


def _move(c: IMAPClient, uids: list[int], dest: str) -> None:
    if c.has_capability("MOVE"):
        for i in range(0, len(uids), CHUNK):
            c.move(uids[i:i + CHUNK], dest)
        return
    if not c.has_capability("UIDPLUS"):
        raise RuntimeError("сервер не умеет MOVE и UIDPLUS: безопасно переместить нельзя")
    for i in range(0, len(uids), CHUNK):
        part = uids[i:i + CHUNK]
        c.copy(part, dest)  # исключение — письма остаются на месте
        c.delete_messages(part)
        c.uid_expunge(part)  # только эти письма


def apply(acc: Account, action: str, folder: str, uidvalidity: int, uids: list[int], arg: str = "") -> tuple[list[int], str]:
    """Выполняет действие над письмами, которые ещё лежат в папке. → (обработанные uid, куда/что)."""
    with connect(acc) as c:
        dest = "" if action == READ_CMD else _dest(c, action, arg, folder)
        if dest and dest == folder:
            raise RuntimeError(f"письма уже в «{dest}»")
        info = c.select_folder(folder)
        if int(info[b"UIDVALIDITY"]) != int(uidvalidity):
            raise RuntimeError("папка ящика пересоздана (UIDVALIDITY сменился): найдите письма заново")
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
            _move(c, present, dest)
    log.info("%s: %s %d писем из «%s»%s", acc.name, action, len(present), folder, f" → «{dest}»" if dest else "")
    return present, dest
