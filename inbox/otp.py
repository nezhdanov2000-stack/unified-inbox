"""One-time codes in emails: detect such an email and hide the code.

The code never reaches the sheet, the DB, Claude or the bot: it is masked right
after the email is parsed. The email itself stays in the mailbox.
"""
import re

MASK = "[code hidden]"

# email about a code: explicit phrases in subject or body.
# The Russian alternatives match Russian email text; English ones match English text.
_STRONG = re.compile(
    r"(код\w*\s+(подтвержд|безопасност|доступ|для\s+вход|входа|авторизац|верификац|проверк)"
    r"|одноразов\w*\s+(код|парол)|проверочн\w*\s+код|код\s+из\s+(смс|sms|письма)"
    r"|verification\s+code|security\s+code|confirmation\s+code|login\s+code|sign[- ]?in\s+code"
    r"|one[- ]time\s+(pass\w*|code|pin)|\botp\b|passcode|auth\w*\s+code|access\s+code"
    r"|two[- ]factor|2fa|двухфактор|двухэтапн"
    r"|(your|ваш)\s+(\w+\s+)?code\s+(is|:)|code\s+to\s+(sign|log|verify|confirm)|use\s+(this\s+|the\s+)?code\b"
    r"|подтвердите\s+(вход|адрес|почту|e-?mail)|confirm\s+your\s+(email|sign|login|account))",
    re.I)
# weak signs: "code"/"PIN" in the subject (Russian and English words)
_WEAK_SUBJECT = re.compile(r"\b(код|code|pin|пин)\b", re.I)  # matches Russian and English subjects

# code candidates: 4–8 digits (may be grouped with space/hyphen), with a prefix like G-,
# or 6–8 uppercase letters and digits with at least two digits
_CODE = re.compile(
    r"(?<![\w/@.#:=%-])"
    r"(?:[A-Z]{1,3}-)?(?:\d{4,8}|\d{3}[ -]\d{3}|\d{2}[ -]\d{2}[ -]\d{2}|\d{4}[ -]\d{4})"
    r"(?![\w/@%-]|[.,]\d)"
    r"|(?<![\w/@.#:=%-])(?=[A-Z0-9]{6,8}\b)(?=(?:[A-Z]*\d){2})(?=[0-9]*[A-Z])[A-Z0-9]{6,8}(?![\w/@%-])")


def has_code(text: str) -> bool:
    return bool(_CODE.search(text or ""))


def is_otp(subject: str, body: str) -> bool:
    subject, body = subject or "", body or ""
    if _STRONG.search(subject) or _STRONG.search(body[:3000]):
        return has_code(subject) or has_code(body)
    if _WEAK_SUBJECT.search(subject):
        return has_code(subject) or has_code(body[:2000])
    return False


def mask(text: str | None) -> str | None:
    if not text:
        return text
    return _CODE.sub(MASK, text)
