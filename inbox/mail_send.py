"""Reply to an email: via SMTP of the mailbox it came to.

- To: Reply-To or From of the original email (sender only, no "reply all").
- Subject "Re: …", In-Reply-To and References headers: the reply joins the same thread.
- Copy in Sent: Gmail stores it itself; for the others we check by Message-ID
  and, if it is missing, add it via IMAP APPEND.
- Emails forwarded from Outlook/Exchange (Resent-From, X-MS-Exchange-Inbox-Rules-Loop)
  get a warning: the reply goes from this mailbox's address, not from the Outlook address.

Everything is synchronous; called from asyncio via to_thread.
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
    """Headers of the original email from the mailbox (by UID, else by Message-ID). None if not found."""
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
    """Recipient, subject, thread headers and warnings. Fetches the original headers over IMAP."""
    meta = db.loads(row.get("meta"), {}) or {}
    warnings: list[str] = []
    me = acc.user.lower()
    h = None
    try:
        h = _original_headers(acc, meta)
    except Exception as e:
        warnings.append(f"Could not read the original from the mailbox ({type(e).__name__}): threading by Message-ID from the DB.")
    if h is None and not warnings:
        warnings.append("Original email not found in the mailbox: threading only by Message-ID from the DB.")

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
        # Gleb's name as the sender wrote it (if the email was addressed to this mailbox)
        for nm, ad in _addr_list(h, "To", "Cc"):
            if ad == me and nm:
                from_name = nm
        resent = _addr_list(h, "X-MS-Exchange-Inbox-Rules-Loop", "Resent-From")
        resent = [ad for _, ad in resent if ad != me]
        if resent:
            warnings.append(f"Email forwarded from Outlook ({resent[0]}): the reply will go from {acc.name} ({acc.user}), "
                            f"not from {resent[0]}.")
        else:
            rcpt = [ad for _, ad in _addr_list(h, "To", "Cc")]
            if rcpt and me not in rcpt:
                warnings.append(f"The email was addressed to {', '.join(rcpt[:2])}: the reply will go from {acc.user}.")
    if not to_addr or "@" not in to_addr:
        raise ValueError("sender address of the original email not found")
    if to_addr == me:
        warnings.append("This email is from you: the reply will go to your own address.")
    if any(x in to_addr.split("@")[0] for x in ("noreply", "no-reply", "donotreply", "do-not-reply", "mailer-daemon")):
        warnings.append(f"Address {to_addr} looks like no-reply: most likely nobody will read the reply.")
    if not acc.smtp_host:
        warnings.append(f"SMTP is not set for {acc.name} ({acc.name.upper().replace('-', '_')}_SMTP_HOST): sending will fail.")
    subj = subject.strip() or "(no subject)"
    if not subj.lower().startswith(("re:", "re[", "ответ:")):  # matches Russian and English reply prefixes
        subj = "Re: " + subj
    if msgid and msgid not in refs.split():
        refs = (refs + " " + msgid).strip()
    return ReplyPlan(to_name=to_name, to_addr=to_addr, subject=subj, in_reply_to=msgid, references=refs,
                     from_name=from_name, from_addr=acc.user, warnings=warnings)


def preview_lines(acc: Account, p: ReplyPlan) -> list[str]:
    to = f"{p.to_name} <{p.to_addr}>" if p.to_name else p.to_addr
    lines = [f"To: {to}", f"From mailbox: {acc.name} ({p.from_addr})", f"Subject: {p.subject}"]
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
    """Copy to Sent if the server did not store it itself."""
    if acc.is_gmail:
        return "Gmail stored the copy in Sent"
    with _imap(acc) as c:
        folder = acc.sent_folder or c.find_special_folder(SENT_FOLDER)
        if not folder:
            return "Sent folder not found, copy not saved"
        c.select_folder(folder, readonly=True)
        for _ in range(3):
            if c.search(["HEADER", "Message-ID", m["Message-ID"]]):
                return f"copy already in \"{folder}\""
            time.sleep(2)
        c.append(folder, m.as_bytes(policy=policy.SMTP), flags=[b"\\Seen"])
        return f"copy added to \"{folder}\""


def send(acc: Account, row: dict, text: str) -> str:
    """Sends the reply. An exception means the email was NOT sent. Returns what was done."""
    if not acc.smtp_host:
        raise RuntimeError(f"SMTP server is not set for {acc.name}")
    p = plan(acc, row)
    m = build(acc, p, text)
    _smtp_send(acc, m)
    log.info("Reply sent from %s to %s (subject: %s)", acc.name, p.to_addr, p.subject)
    note = f"email sent to {p.to_addr}"
    try:
        note += "; " + _ensure_sent_copy(acc, m)
    except Exception as e:  # the email is already sent: this is not a sending error
        log.warning("Copy to Sent was not saved: %s", e)
        note += f"; copy to Sent was not saved ({type(e).__name__})"
    if p.warnings:
        note += "; " + " ".join(p.warnings)
    return note
