"""First login to the personal Telegram account. Run once by hand in a terminal.

.venv/bin/python -m inbox.tg_login

It asks for the phone number, the code from Telegram and, if enabled, the cloud password (2FA).
The session is saved in secrets/ and the service then uses it without logging in again.
"""
import asyncio

from telethon import TelegramClient

from . import config


async def main():
    if not config.TG_API_ID or not config.TG_API_HASH:
        print("Fill in TG_API_ID and TG_API_HASH in .env first")
        return
    client = TelegramClient(str(config.TG_SESSION), config.TG_API_ID, config.TG_API_HASH)
    await client.start()  # interactive: phone, code, 2FA password
    me = await client.get_me()
    print(f"Done: logged in as {me.first_name} (id {me.id}). Session: {config.TG_SESSION}.session")
    print(f"You can put this id in .env as OWNER_CHAT_ID={me.id}")
    await client.disconnect()
    config.TG_SESSION.with_suffix(".session").chmod(0o600)


if __name__ == "__main__":
    asyncio.run(main())
