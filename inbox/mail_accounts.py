"""List of mailboxes from .env.

To add a mailbox, set a pair of variables <PREFIX>_USER and <PREFIX>_APP_PASSWORD.
If MAIL_ACCOUNTS is not set, mailboxes are found from such pairs; the mailbox name
(the "source" column) is the prefix in lowercase with "_" → "-": GMAIL_MAIN → gmail-main,
MAILRU → mailru. The server is picked by the address domain (Gmail, Mail.ru, Yandex);
others need <PREFIX>_HOST.

You can list mailboxes explicitly (then only they are used):

    MAIL_ACCOUNTS=gmail-main,gmail-work,yandex
    GMAIL_WORK_USER=...
    GMAIL_WORK_APP_PASSWORD=...
    YANDEX_USER=...
    YANDEX_APP_PASSWORD=...
    YANDEX_HOST=imap.yandex.ru          # needed only if the domain is not in KNOWN_HOSTS
    # optional: <PREFIX>_PORT (993), <PREFIX>_FOLDER (INBOX)

The mailbox name goes into the "source" column as is.
"""
import os
from dataclasses import dataclass

from . import config  # noqa: F401  — loads .env

GMAIL_HOST = "imap.gmail.com"

# IMAP server by address domain
KNOWN_HOSTS = {
    "gmail.com": GMAIL_HOST, "googlemail.com": GMAIL_HOST,
    "mail.ru": "imap.mail.ru", "inbox.ru": "imap.mail.ru", "list.ru": "imap.mail.ru",
    "bk.ru": "imap.mail.ru", "internet.ru": "imap.mail.ru", "xmail.ru": "imap.mail.ru",
    "yandex.ru": "imap.yandex.ru", "ya.ru": "imap.yandex.ru", "yandex.com": "imap.yandex.ru",
    "icloud.com": "imap.mail.me.com", "me.com": "imap.mail.me.com", "mac.com": "imap.mail.me.com",
}

# SMTP for replies by IMAP server: (host, port). 465 is direct SSL, 587 is STARTTLS.
SMTP_BY_IMAP = {
    GMAIL_HOST: ("smtp.gmail.com", 465),
    "imap.mail.ru": ("smtp.mail.ru", 465),
    "imap.yandex.ru": ("smtp.yandex.ru", 465),
    "imap.mail.me.com": ("smtp.mail.me.com", 587),
}


@dataclass(frozen=True)
class Account:
    name: str
    user: str
    password: str
    host: str
    port: int = 993
    folder: str = "INBOX"
    sent_folder: str = ""   # empty: find by the SPECIAL-USE "Sent" attribute
    smtp_host: str = ""     # empty: replying from this mailbox is not possible
    smtp_port: int = 465

    @property
    def is_gmail(self) -> bool:
        return self.host == GMAIL_HOST

    def __repr__(self) -> str:  # the password must not reach the log
        return f"Account({self.name}, {self.host}:{self.port}/{self.folder})"


def _env(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


def load_accounts() -> tuple[list[Account], list[str]]:
    """(mailboxes, config errors)."""
    explicit = _env("MAIL_ACCOUNTS")
    if explicit:
        names = [n.strip() for n in explicit.split(",") if n.strip()]
    else:
        names = discover()
    accounts, errors = [], []
    for name in names:
        p = name.upper().replace("-", "_").replace(".", "_")
        user = _env(f"{p}_USER")
        # Google app passwords are shown with spaces; strip them
        password = (_env(f"{p}_APP_PASSWORD") or _env(f"{p}_PASSWORD")).replace(" ", "")
        host = _env(f"{p}_HOST")
        if not host:
            host = KNOWN_HOSTS.get(user.rpartition("@")[2].lower(), "")
        if not host and name.startswith("gmail"):
            host = GMAIL_HOST
        missing = [k for k, v in ((f"{p}_USER", user), (f"{p}_APP_PASSWORD", password), (f"{p}_HOST", host)) if not v]
        if missing:
            errors.append(f"{name}: not set: {', '.join(missing)}")
            continue
        smtp_host, smtp_port = SMTP_BY_IMAP.get(host, ("", 465))
        smtp_host = _env(f"{p}_SMTP_HOST", smtp_host)
        smtp_port = int(_env(f"{p}_SMTP_PORT", str(smtp_port)))
        accounts.append(Account(name=name, user=user, password=password, host=host,
                                port=int(_env(f"{p}_PORT", "993")), folder=_env(f"{p}_FOLDER", "INBOX"),
                                sent_folder=_env(f"{p}_SENT_FOLDER"),
                                smtp_host=smtp_host, smtp_port=smtp_port))
    return accounts, errors


def discover() -> list[str]:
    """Mailbox names from <PREFIX>_USER + <PREFIX>_APP_PASSWORD (or _PASSWORD) pairs in the environment."""
    skip = {"TG", "BOT", "CLAUDE", "GOOGLE", "MAIL"}
    names = []
    for key in sorted(os.environ):
        for suffix in ("_APP_PASSWORD", "_PASSWORD"):
            if key.endswith(suffix):
                prefix = key[: -len(suffix)]
                if prefix and prefix not in skip and _env(f"{prefix}_USER") and _env(key):
                    name = prefix.lower().replace("_", "-")
                    if name not in names:
                        names.append(name)
                break
    return names
