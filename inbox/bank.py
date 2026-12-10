"""Банковские уведомления: распознаются кодом, без вызова Claude.

- Сбер: СМС, которые Глеб пересылает себе письмом с темой «SBER» со своего же ящика.
  Свои адреса берутся из MAIL_ACCOUNTS (логины ящиков), в коде их нет.
- KBank: уведомления K PLUS (KPLUS@kasikornbank.com) — «Result of Funds Transfer» и т. п.

Такие письма получают тип «банк», важность 1 и статус «увидено»: уведомления нет,
в панель и вечернюю сводку они не попадают, ночная чистка удаляет строку как обычно.
Ярлыки, флаги и папки в ящике не трогаются: письма потом забирает Daily Tracker.
"""
import re

KIND = "банк"
KBANK_SENDERS = {"kplus@kasikornbank.com"}
_SBER_SUBJECT = re.compile(r"^\s*(?:(?:fwd?|fw|пересл)\s*:\s*)*sber\b", re.I)


def detect(from_addr: str, subject: str, own_addrs: set[str]) -> str | None:
    """'sber' / 'kbank' / None."""
    addr = (from_addr or "").strip().lower()
    if addr in KBANK_SENDERS:
        return "kbank"
    if addr in own_addrs and _SBER_SUBJECT.match(subject or ""):
        return "sber"
    return None


def preset(bank: str, subject: str) -> dict:
    name = {"sber": "Сбер", "kbank": "KBank"}[bank]
    return {"importance": 1, "summary": f"{name}: {subject}"[:300],
            "reason": f"банковское уведомление ({name}), без оценки Claude",
            "status": "увидено", "notify": False}
