"""Служебные сообщения Глебу (сборщик остановлен, нужна новая версия и т.п.).

Пишутся в таблицу alerts; бот показывает их строкой «⚠️» наверху панели и
пересылает панель со звуком. Висят, пока не нажато «✓ Понял».
"""
import logging

from . import db

log = logging.getLogger("alerts")


async def alert(text: str) -> None:
    """Предупреждение в панель бота."""
    try:
        conn = db.connect()
        conn.execute("INSERT INTO alerts(text, created_at) VALUES(?,?)", (text[:1000], db.now()))
        conn.close()
        log.warning("Предупреждение в бот: %s", text[:200])
    except Exception as e:
        log.error("Не удалось записать предупреждение для бота: %s", type(e).__name__)
