"""Список почтовых ящиков из .env.

Добавить ящик = дописать имя в MAIL_ACCOUNTS и задать переменные с префиксом
из имени (дефисы → подчёркивания, заглавными):

    MAIL_ACCOUNTS=gmail-main,gmail-work,yandex
    GMAIL_WORK_USER=...
    GMAIL_WORK_APP_PASSWORD=...
    YANDEX_USER=...
    YANDEX_APP_PASSWORD=...
    YANDEX_HOST=imap.yandex.ru          # для не-Gmail обязателен
    # необязательно: <PREFIX>_PORT (993), <PREFIX>_FOLDER (INBOX)

Имя ящика попадает в колонку «источник» как есть.
"""
import os
from dataclasses import dataclass

from . import config  # noqa: F401  — загружает .env

GMAIL_HOST = "imap.gmail.com"


@dataclass(frozen=True)
class Account:
    name: str
    user: str
    password: str
    host: str
    port: int = 993
    folder: str = "INBOX"

    @property
    def is_gmail(self) -> bool:
        return self.host == GMAIL_HOST

    def __repr__(self) -> str:  # пароль не должен попасть в лог
        return f"Account({self.name}, {self.host}:{self.port}/{self.folder})"


def _env(key: str, default: str = "") -> str:
    return (os.getenv(key) or default).strip()


def load_accounts() -> tuple[list[Account], list[str]]:
    """(ящики, ошибки конфигурации)."""
    names = [n.strip() for n in _env("MAIL_ACCOUNTS", "gmail-main").split(",") if n.strip()]
    accounts, errors = [], []
    for name in names:
        p = name.upper().replace("-", "_").replace(".", "_")
        user = _env(f"{p}_USER")
        # пароли приложений Google показываются с пробелами — убираем их
        password = (_env(f"{p}_APP_PASSWORD") or _env(f"{p}_PASSWORD")).replace(" ", "")
        host = _env(f"{p}_HOST")
        if not host and (name.startswith("gmail") or user.endswith(("@gmail.com", "@googlemail.com"))):
            host = GMAIL_HOST
        missing = [k for k, v in ((f"{p}_USER", user), (f"{p}_APP_PASSWORD", password), (f"{p}_HOST", host)) if not v]
        if missing:
            errors.append(f"{name}: не заданы {', '.join(missing)}")
            continue
        accounts.append(Account(name=name, user=user, password=password, host=host,
                                port=int(_env(f"{p}_PORT", "993")), folder=_env(f"{p}_FOLDER", "INBOX")))
    return accounts, errors
