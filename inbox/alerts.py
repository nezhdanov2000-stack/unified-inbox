"""Service messages for Gleb (a collector stopped, a new version is needed, etc.).

Written to the alerts table; the bot shows them as a "⚠️" line at the top of the panel and
re-sends the panel with sound. They stay until "✓ Got it" is pressed.
"""
import logging

from . import db

log = logging.getLogger("alerts")


async def alert(text: str) -> None:
    """Warning for the bot panel."""
    try:
        conn = db.connect()
        conn.execute("INSERT INTO alerts(text, created_at) VALUES(?,?)", (text[:1000], db.now()))
        conn.close()
        log.warning("Warning sent to the bot: %s", text[:200])
    except Exception as e:
        log.error("Could not save a warning for the bot: %s", type(e).__name__)
