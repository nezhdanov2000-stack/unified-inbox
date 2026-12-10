"""Журнал действий: data/actions.log, по одной JSON-строке на действие.

Пишутся все отправки ответов (подтверждение, итог) и все изменения календаря
(создание, перенос, удаление события). Паролей, токенов и ключей здесь нет:
в журнал передаются только явно перечисленные поля.

Несколько сервисов пишут в один файл: строка короче PIPE_BUF дописывается
одним вызовом write в режиме append, поэтому строки не перемешиваются.
"""
import json
import logging
import os
from datetime import datetime

from . import config

log = logging.getLogger(__name__)

LOG_PATH = config.DATA_DIR / "actions.log"
_SECRET_KEYS = ("password", "token", "secret", "key", "authorization", "cookie")


def record(action: str, **fields) -> None:
    """action: reply_confirmed / reply_sent / reply_error / reply_copy / calendar_create /
    calendar_move / calendar_delete / calendar_error / meeting_agreed / meeting_dropped …"""
    clean = {k: (v[:1000] + "…" if isinstance(v, str) and len(v) > 1000 else v)
             for k, v in fields.items() if not any(s in k.lower() for s in _SECRET_KEYS)}
    line = json.dumps({"ts": datetime.now().astimezone().isoformat(timespec="seconds"), "action": action, **clean},
                      ensure_ascii=False, default=str)
    try:
        fd = os.open(LOG_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (line + "\n").encode())
        finally:
            os.close(fd)
    except OSError as e:
        log.error("Журнал действий не записался: %s", e)
