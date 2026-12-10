"""Ответ на письмо: SMTP того ящика, куда оно пришло.

- Кому: Reply-To или From исходного письма (только отправителю, без «ответить всем»).
- Тема «Re: …», заголовки In-Reply-To и References — ответ встаёт в ту же цепочку.
- Копия в «Отправленные»: Gmail кладёт её сам; для остальных проверяем по Message-ID
  и, если её нет, добавляем через IMAP APPEND.
- Письма, пересланные из Outlook/Exchange (Resent-From, X-MS-Exchange-Inbox-Rules-Loop),
  помечаются предупреждением: ответ уйдёт с адреса этого ящика, а не с адреса Outlook.

Всё синхронное, из asyncio вызывается через to_thread.
"""
import email
import logging
import smtplib
import ssl
import time
from dataclasses import dataclass, field
from email import policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, getaddresses, make_msgid

from imapclient import IMAPClient, SocketTimeout
from imapclient.imapclient import SENT as SENT_FOLDER

from . import db
from .mail_accounts import Account

log = logging.getLogger("mail.send")

TIMEOUT = SocketTimeout(connect=10, read=60)
SMTP_TIMEOUT = 60


@dataclass
class ReplyPlan:
    to_name: str
    to_addr: str
    subject: str
    in_reply_to: str
    references: str
    from_name: str
    from_addr: str
    warnings: list[str] = field(default_factory=list)


def _imap(acc: Account) -> IMAPClient:
    c = IMAPClient(acc.host, port=acc.port, ssl=True, timeout=TIMEOUT)
    c.login(acc.user, acc.password)
    return c


def _original_headers(acc: Account, meta: dict):
    """Заголовки исходного письма из ящика (по UID, иначе по Message-ID). None, если не нашли."""
    with _imap(acc) as c:
        info = c.select_folder(meta.get("folder") or acc.folder, readonly=True)
        uid = None
        if meta.get("uid") and str(info[b"UIDVALIDITY"]) == str(meta.get("uidvalidity")):
            uid = int(meta["uid"])
        elif meta.get("message_id"):
            found = c.search(["HEADER", "Message-ID", meta["message_id"]])
            uid = found[-1] if found else None
        if uid is None:
            return None
        data = c.fetch([uid], ["BODY.PEEK[HEADER]"]).get(uid, {})
        raw = data.get(b"BODY[HEADER]")
        return email.message_from_bytes(raw, policy=policy.default) if raw else None


def _addr_list(h, *names) -> list[tuple[str, str]]:
    vals = []
    for n in names:
        try:
            vals += [str(v) for v in (h.get_all(n) or [])]
        except Exception:
            pass
    return [(nm.strip(), ad.strip().lower()) for nm, ad in getaddresses(vals) if ad]


def plan(acc: Account, row: dict) -> ReplyPlan:
    """Кому, тема, заголовки цепочки и предупреждения. Ходит в IMAP за заголовками оригинала."""
    meta = db.loads(row.get("meta"), {}) or {}
    warnings: list[str] = []
    me = acc.user.lower()
    h = None
    try:
        h = _original_headers(acc, meta)
    except Exception as e:
        warnings.append(f"Не удалось прочитать оригинал из ящика ({type(e).__name__}): цепочка по Message-ID из базы.")
    if h is None and not warnings:
        warnings.append("Оригинал письма в ящике не найден: цепочка только по Message-ID из базы.")

    subject = meta.get("subject") or ""
    msgid = meta.get("message_id") or ""
    refs = ""
    to_name, to_addr = "", meta.get("from") or ""
    from_name = ""
    if h is not None:
        subject = str(h.get("Subject") or subject)
        msgid = str(h.get("Message-ID") or msgid).strip()
        refs = " ".join(str(h.get("References") or "").split())
        reply_to = _addr_list(h, "Reply-To") or _addr_list(h, "From")
        if reply_to:
            to_name, to_addr = reply_to[0]
        # имя Глеба так, как его записал отправитель (если письмо было адресовано этому ящику)
        for nm, ad in _addr_list(h, "To", "Cc"):
            if ad == me and nm:
                from_name = nm
        resent = _addr_list(h, "X-MS-Exchange-Inbox-Rules-Loop", "Resent-From")
        resent = [ad for _, ad in resent if ad != me]
        if resent:
            warnings.append(f"Письмо переслано из Outlook ({resent[0]}): ответ уйдёт с {acc.name} ({acc.user}), "
                            f"а не с {resent[0]}.")
        else:
            rcpt = [ad for _, ad in _addr_list(h, "To", "Cc")]
            if rcpt and me not in rcpt:
                warnings.append(f"Письмо было адресовано {', '.join(rcpt[:2])}: ответ уйдёт с {acc.user}.")
    if not to_addr or "@" not in to_addr:
        raise ValueError("не найден адрес отправителя исходного письма")
    if to_addr == me:
        warnings.append("Это письмо от вас самих: ответ уйдёт на ваш же адрес.")
    if any(x in to_addr.split("@")[0] for x in ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon")):
        warnings.append(f"Адрес {to_addr} похож на no-reply: ответ, скорее всего, никто не прочитает.")
    if not acc.smtp_host:
        warnings.append(f"Для {acc.name} не задан SMTP ({acc.name.upper().replace('-', '_')}_SMTP_HOST): отправить не получится.")
    subj = subject.strip() or "(без темы)"
    if not subj.lower().startswith(("re:", "re[", "ответ:")):
        subj = "Re: " + subj
    if msgid and msgid not in refs.split():
        refs = (refs + " " + msgid).strip()
    return ReplyPlan(to_name=to_name, to_addr=to_addr, subject=subj, in_reply_to=msgid, references=refs,
                     from_name=from_name, from_addr=acc.user, warnings=warnings)


def preview_lines(acc: Account, p: ReplyPlan) -> list[str]:
    to = f"{p.to_name} <{p.to_addr}>" if p.to_name else p.to_addr
    lines = [f"Кому: {to}", f"С ящика: {acc.name} ({p.from_addr})", f"Тема: {p.subject}"]
    lines += [f"⚠️ {w}" for w in p.warnings]
    return lines


def build(acc: Account, p: ReplyPlan, text: str) -> EmailMessage:
    m = EmailMessage()
    m["From"] = Address(p.from_name, addr_spec=p.from_addr) if p.from_name else p.from_addr
    m["To"] = Address(p.to_name, addr_spec=p.to_addr) if p.to_name else p.to_addr
    m["Subject"] = p.subject
    m["Date"] = formatdate(localtime=True)
    m["Message-ID"] = make_msgid(domain=p.from_addr.rpartition("@")[2])
    if p.in_reply_to:
        m["In-Reply-To"] = p.in_reply_to
    if p.references:
        m["References"] = p.references
    m.set_content(text.rstrip() + "\n")
    return m


def _smtp_send(acc: Account, m: EmailMessage) -> None:
    ctx = ssl.create_default_context()
    if acc.smtp_port == 465:
        s = smtplib.SMTP_SSL(acc.smtp_host, acc.smtp_port, timeout=SMTP_TIMEOUT, context=ctx)
    else:
        s = smtplib.SMTP(acc.smtp_host, acc.smtp_port, timeout=SMTP_TIMEOUT)
    with s:
        if acc.smtp_port != 465:
            s.starttls(context=ctx)
        s.login(acc.user, acc.password)
        s.send_message(m)


def _ensure_sent_copy(acc: Account, m: EmailMessage) -> str:
    """Копия в «Отправленные», если сервер не положил её сам."""
    if acc.is_gmail:
        return "копию в «Отправленные» положил Gmail"
    with _imap(acc) as c:
        folder = acc.sent_folder or c.find_special_folder(SENT_FOLDER)
        if not folder:
            return "папка «Отправленные» не найдена, копия не сохранена"
        c.select_folder(folder, readonly=True)
        for _ in range(3):
            if c.search(["HEADER", "Message-ID", m["Message-ID"]]):
                return f"копия уже в «{folder}»"
            time.sleep(2)
        c.append(folder, m.as_bytes(policy=policy.SMTP), flags=[b"\\Seen"])
        return f"копия добавлена в «{folder}»"


def send(acc: Account, row: dict, text: str) -> str:
    """Отправляет ответ. Исключение — письмо НЕ ушло. Строка — что сделано."""
    if not acc.smtp_host:
        raise RuntimeError(f"для {acc.name} не задан SMTP-сервер")
    p = plan(acc, row)
    m = build(acc, p, text)
    _smtp_send(acc, m)
    log.info("Ответ ушёл с %s на %s (тема: %s)", acc.name, p.to_addr, p.subject)
    note = f"письмо отправлено на {p.to_addr}"
    try:
        note += "; " + _ensure_sent_copy(acc, m)
    except Exception as e:  # письмо уже ушло — это не ошибка отправки
        log.warning("Копия в «Отправленные» не сохранилась: %s", e)
        note += f"; копия в «Отправленные» не сохранилась ({type(e).__name__})"
    if p.warnings:
        note += "; " + " ".join(p.warnings)
    return note
