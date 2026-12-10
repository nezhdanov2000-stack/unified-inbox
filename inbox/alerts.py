"""Служебные сообщения Глебу в бот (сборщик остановлен, нужна новая версия и т.п.).

Без кнопки «Прочитал» и мимо очереди уведомлений: отправляются сразу.
"""
import logging

import httpx

from . import config, db

log = logging.getLogger("alerts")


async def alert(text: str) -> None:
    """Сообщение Глебу в бот напрямую (служебное, без кнопки «Прочитал»)."""
    conn = db.connect()
    owner = config.OWNER_CHAT_ID or int(db.kv_get(conn, "tg_owner_id", 0) or 0)
    if not config.BOT_TOKEN or not owner:
        log.error("Не могу уведомить: нет BOT_TOKEN или OWNER_CHAT_ID")
        return
    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/sendMessage"
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            r = await http.post(url, json={"chat_id": owner, "text": text, "disable_web_page_preview": True})
            if not r.json().get("ok"):
                log.error("Бот не принял уведомление: HTTP %s", r.status_code)
    except Exception as e:  # токен в URL — не логируем исключение целиком
        log.error("Не удалось отправить уведомление в бот: %s", type(e).__name__)
