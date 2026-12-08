# Единый инбокс: этап 1 (Telegram)

Сборщик личных сообщений Telegram → Google Таблица → оценка через `claude -p --model sonnet` → уведомления в отдельном Telegram-боте.
Ничего не отправляет от вашего имени и не отмечает сообщения прочитанными. Правила проекта в [CLAUDE.md](CLAUDE.md).

## Как устроено

```
Telethon (личный аккаунт) ──► SQLite data/inbox.sqlite3 ──► лист «Входящие»
        │ медиа → data/media/, голос/видео → faster-whisper, кадры → ffmpeg
        └► debounce 8 с на чат ──► claude -p (JSON) ──► та же строка + уведомление
Бот (Bot API) ◄── очередь уведомлений в SQLite ──► «Прочитал» → статус «увидено»
```

- `inbox/collector.py`: сборщик и оценщик (сервис `inbox-collector`)
- `inbox/notifier.py`: бот уведомлений (сервис `inbox-notifier`)
- `inbox/setup_sheets.py`: создаёт или проверяет листы таблицы
- `inbox/tg_login.py`: первый вход в Telegram (один раз, вручную)
- `inbox/cleanup.py`: ночная чистка (таймер `inbox-cleanup.timer`, 3:00)

Если Claude недоступен, строка остаётся «не оценено», и раз в 5 минут оценка повторяется.
Если недоступна таблица, строки досылаются позже из SQLite.

## Установка

```bash
cd ~/unified-inbox
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
```

### 1. Google Таблица и сервисный аккаунт
1. Откройте https://console.cloud.google.com/ и создайте проект (например, `unified-inbox`).
2. **APIs & Services → Library**: найдите **Google Sheets API** и нажмите **Enable**.
3. **APIs & Services → Credentials → Create credentials → Service account**. Имя: `inbox-bot`. Роли не нужны, нажмите **Done**.
4. Откройте созданный аккаунт, вкладка **Keys → Add key → Create new key → JSON**. Скачается файл.
5. Положите его в `secrets/service_account.json` и выполните `chmod 600 secrets/service_account.json`.
6. Создайте пустую таблицу на https://sheets.new. Нажмите **Поделиться** и добавьте email сервисного аккаунта (`inbox-bot@<проект>.iam.gserviceaccount.com`, указан в JSON в поле `client_email`) с правами **Редактор**.
7. ID таблицы из адреса `docs.google.com/spreadsheets/d/<ID>/edit` впишите в `.env` в поле `SPREADSHEET_ID`.
8. Запустите `.venv/bin/python -m inbox.setup_sheets`: он создаст листы «Входящие», «Исходящие», «Обмен».

Таблицу создаёте вы, а не скрипт: у сервисного аккаунта нет своего места на Google Drive.

### 2. Telegram API (личный аккаунт)
1. Откройте https://my.telegram.org и войдите по номеру. Код придёт в приложение Telegram.
2. **API development tools**: App title `unified-inbox`, Short name `uinbox`, Platform `Desktop`, остальное можно не заполнять.
3. Скопируйте `api_id` и `api_hash` в `.env` (поля `TG_API_ID`, `TG_API_HASH`). Никому их не показывайте.
4. Выполните `.venv/bin/python -m inbox.tg_login` и введите номер, код из Telegram и облачный пароль, если он есть.
   Сессия сохранится в `secrets/telegram.session`. Это полный доступ к аккаунту, так что храните его как пароль.

### 3. Бот уведомлений
1. В Telegram напишите @BotFather, команда `/newbot`, задайте имя и username.
2. Токен впишите в `.env` в поле `BOT_TOKEN`.
3. Ваш числовой id (его печатает `tg_login`) впишите в `OWNER_CHAT_ID`.
4. Напишите своему боту `/start`, иначе бот не сможет вам писать.

### 4. Claude для сервиса
systemd не видит ваш вход в Claude Desktop, поэтому нужен отдельный токен подписки:
```bash
claude setup-token
```
Полученный токен впишите в `.env` в поле `CLAUDE_CODE_OAUTH_TOKEN`.

### 5. Запуск как сервисы
```bash
scripts/install_services.sh
loginctl enable-linger $USER   # чтобы сервисы работали без входа в систему
```
Логи:
```bash
journalctl --user -u inbox-collector -f
journalctl --user -u inbox-notifier -f
```

## Уведомления
| Важность | Что происходит |
|---|---|
| 5 | Пуш и повтор каждые 3 минуты, пока не нажата «Прочитал» |
| 3–4 | Пуш и одно напоминание через час |
| 1–2 | Только в дневной сводке (`DIGEST_TIME`, по умолчанию 21:00) |

Команды бота: `/status` (очередь), `/digest` (сводка сейчас).

## Ночная чистка
Каждый день в 3:00 из «Входящих» удаляются строки со статусом «увидено» или «отвечено» старше 7 дней (`KEEP_DAYS`), вместе с их файлами в `data/media/` и записями в локальной БД.
Строки «новое», «прочитано» и без статуса не трогаются. Статус берётся из таблицы, так что «отвечено» можно ставить руками.
Если компьютер был выключен в 3:00, чистка запустится при включении. Если перед удалением строки в таблице сдвинулись (например, после сортировки), чистка ничего не удаляет и повторяет попытку на следующую ночь.

Посмотреть, что будет удалено, ничего не удаляя:
```bash
.venv/bin/python -m inbox.cleanup --dry-run
```

## Что не обрабатывается
Группы, каналы, боты, служебный аккаунт Telegram 777000 (коды входа) и ваши исходящие.
При первом запуске старые сообщения пропускаются: отсчёт идёт с последнего ID.
