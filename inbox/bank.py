"""Bank notifications: detected by code, without calling Claude.

- Sber: text messages that Gleb forwards to himself by email with subject "SBER" from his own mailbox.
  His own addresses come from MAIL_ACCOUNTS (mailbox logins); they are not in the code.
- KBank: K PLUS notifications (KPLUS@kasikornbank.com) — "Result of Funds Transfer" and so on.

Such emails get kind "bank", importance 1 and status "seen": no notification,
they don't show up in the panel or the evening digest; the nightly cleanup deletes the row as usual.
Labels, flags and folders in the mailbox are left alone: Daily Tracker picks the emails up later.
"""
import re

KIND = "bank"
KBANK_SENDERS = {"kplus@kasikornbank.com"}
_SBER_SUBJECT = re.compile(r"^\s*(?:(?:fwd?|fw|пересл)\s*:\s*)*sber\b", re.I)  # matches Russian and English forward prefixes


def detect(from_addr: str, subject: str, own_addrs: set[str]) -> str | None:
    """'sber' / 'kbank' / None."""
    addr = (from_addr or "").strip().lower()
    if addr in KBANK_SENDERS:
        return "kbank"
    if addr in own_addrs and _SBER_SUBJECT.match(subject or ""):
        return "sber"
    return None


def preset(bank: str, subject: str) -> dict:
    name = {"sber": "Sber", "kbank": "KBank"}[bank]
    return {"importance": 1, "summary": f"{name}: {subject}"[:300],
            "reason": f"bank notification ({name}), not evaluated by Claude",
            "status": "seen", "notify": False}
