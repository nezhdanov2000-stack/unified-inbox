"""Email parsing: sender, subject, body, attachments, kind (email / newsletter / promo)."""
import html
import re
from dataclasses import dataclass, field
from email import policy
from email.message import EmailMessage
from email.parser import BytesParser
from email.utils import getaddresses

from . import ics

BODY_LIMIT = 20000
IMG_MIN, IMG_MAX = 20_000, 4_500_000  # small images are logos and signatures
IMG_EXT = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}


@dataclass
class ParsedMail:
    from_name: str
    from_addr: str
    subject: str
    body: str
    message_id: str
    list_unsubscribe: str
    list_unsubscribe_post: str
    is_bulk: bool
    bulk_reason: str
    attachments: list[str] = field(default_factory=list)
    images: list[tuple[str, bytes]] = field(default_factory=list)  # (type, data)
    invite: dict | None = None  # invite from text/calendar or .ics (ics.py)

    @property
    def sender(self) -> str:
        if self.from_name and self.from_addr:
            return f"{self.from_name} <{self.from_addr}>"
        return self.from_addr or self.from_name or "?"


def _header(msg: EmailMessage, name: str) -> str:
    try:
        v = msg.get(name)
        return str(v).strip() if v is not None else ""
    except Exception:  # broken header encoding
        raw = msg.get_all(name, failobj=[""])
        return str(raw[0]).strip()


_TAG_DROP = re.compile(r"<(script|style|head)[^>]*>.*?</\1>", re.S | re.I)
_BR = re.compile(r"<(br|/p|/div|/tr|/li|/h\d)[^>]*>", re.I)
_TAG = re.compile(r"<[^>]+>")


def html_to_text(s: str) -> str:
    s = _TAG_DROP.sub(" ", s)
    s = _BR.sub("\n", s)
    s = _TAG.sub(" ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v ‌]+", " ", s)
    s = re.sub(r"\n\s*\n+", "\n\n", s)
    return s.strip()


def _part_text(part) -> str:
    try:
        return part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        return payload.decode(part.get_content_charset() or "utf-8", errors="replace")


def _strip_quotes(text: str) -> str:
    """Removes the quoted earlier conversation (lines with > and "... wrote:")."""
    out = []
    for line in text.splitlines():
        if re.match(r"^\s*(On .+ wrote:|.+ (написал|пишет)\(?а?\)?:)\s*$", line):  # matches Russian and English quote headers
            break
        if line.lstrip().startswith(">"):
            continue
        out.append(line)
    return "\n".join(out).strip()


def parse(raw: bytes, collect_images: bool = True) -> ParsedMail:
    msg: EmailMessage = BytesParser(policy=policy.default).parsebytes(raw)

    from_raw = _header(msg, "From")
    pairs = getaddresses([from_raw])
    from_name, from_addr = pairs[0] if pairs else ("", from_raw)

    body = ""
    try:
        part = msg.get_body(preferencelist=("plain", "html"))
    except Exception:
        part = None
    if part is not None:
        body = _part_text(part)
        if part.get_content_subtype() == "html":
            body = html_to_text(body)
    body = _strip_quotes(body)
    if len(body) > BODY_LIMIT:
        body = body[:BODY_LIMIT] + "\n…[truncated]"

    attachments, images = [], []
    invite = None
    try:
        for p in msg.walk():  # an invite can be an attachment or part of multipart/alternative
            if not p.is_multipart() and ics.is_ics_part(p.get_content_type(), p.get_filename()):
                invite = ics.parse_ics(p.get_payload(decode=True) or b"")
                if invite:
                    break
    except Exception:
        invite = None
    try:
        parts = list(msg.iter_attachments())
    except Exception:
        parts = []
    for a in parts:
        ctype = a.get_content_type()
        name = a.get_filename() or ctype
        try:
            data = a.get_payload(decode=True) or b""
        except Exception:
            data = b""
        attachments.append(f"{name} ({len(data) // 1024} KB)")
        if collect_images and ctype in IMG_EXT and IMG_MIN <= len(data) <= IMG_MAX and len(images) < 4:
            images.append((ctype, data))

    lu = _header(msg, "List-Unsubscribe")
    lu_post = _header(msg, "List-Unsubscribe-Post")
    precedence = _header(msg, "Precedence").lower()
    reasons = []
    if lu:
        reasons.append("List-Unsubscribe")
    if _header(msg, "List-Id"):
        reasons.append("List-Id")
    if precedence in ("bulk", "list", "junk"):
        reasons.append(f"Precedence: {precedence}")

    return ParsedMail(
        from_name=from_name.strip(), from_addr=from_addr.strip().lower(),
        subject=_header(msg, "Subject") or "(no subject)", body=body,
        message_id=_header(msg, "Message-ID"),
        list_unsubscribe=lu, list_unsubscribe_post=lu_post,
        is_bulk=bool(reasons), bulk_reason=", ".join(reasons),
        attachments=attachments, images=images, invite=invite,
    )
