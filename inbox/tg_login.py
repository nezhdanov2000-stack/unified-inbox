"""Первый вход в личный Telegram. Запускается один раз вручную в терминале.

.venv/bin/python -m inbox.tg_login

Спросит номер телефона, код из Telegram и, если включена, облачный пароль (2FA).
Сессия сохраняется в secrets/ и дальше используется сервисом без повторного входа.
"""
import asyncio

from telethon import TelegramClient

from . import config


async def main():
    if not config.TG_API_ID or not config.TG_API_HASH:
        print("Сначала заполните TG_API_ID и TG_API_HASH в .env")
        return
    client = TelegramClient(str(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    await client.start()  # интерактивно: телефон, код, пароль 2FA
    me = await client.get_me()
    print(f"Готово: вошли как {me.first_name} (id {me.id}). Сессия: {config.TG_SESSION}.session")
    print(f"Этот id можно вписать в .env как OWNER_CHAT_ID={me.id}")
    await client.disconnect()
    config.TG_SESSION.with_suffix(".session").chmod(0o600)


if __name__ == "__main__":
    asyncio.run(main())
