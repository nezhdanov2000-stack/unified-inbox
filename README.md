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
- `inbox/mail_collector.py`: сборщик почты, IMAP IDLE (сервис `inbox-mail`)
- `inbox/pipeline.py`: общий конвейер для всех сборщиков (строка → оценка → уведомление)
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
journalctl --user -u inbox-mail -f
```

## Почта
Каждый ящик из `MAIL_ACCOUNTS` слушается через IMAP IDLE, для каждого ящика свой поток.
Папка открывается только для чтения: письма не помечаются прочитанными, не перемещаются и не удаляются.
При первом запуске старые письма пропускаются, дальше хранится последний UID.

Колонка «тип»:
| Тип | Как определяется | Оценка |
|---|---|---|
| промо | категория Gmail «Промоакции» или «Соцсети» | без Claude: важность 1, только сводка (`MAIL_EVALUATE_PROMO=true`, чтобы оценивать) |
| рассылка | заголовки List-Unsubscribe / List-Id / Precedence: bulk | Claude с подсказкой: обычно 1–2, но счета, банки, дедлайны по содержанию |
| письмо | всё остальное | Claude, как сообщения Telegram |

Письма от одного отправителя, пришедшие подряд, оцениваются одним вызовом.
Картинки из вложений (20 КБ – 4,5 МБ, до 4 шт.) сохраняются в `data/media/` и передаются Claude. У остальных вложений в таблицу пишется только название.
Тема, Message-ID и List-Unsubscribe сохраняются в локальной БД для будущих корзины и отписки.

### Подключить Gmail
1. Включите двухэтапную проверку: https://myaccount.google.com/security
2. Создайте пароль приложения: https://myaccount.google.com/apppasswords
3. В Gmail: Настройки → Пересылка и POP/IMAP → IMAP включён (обычно включён по умолчанию).
4. В `.env`: `GMAIL_MAIN_USER=адрес@gmail.com`, `GMAIL_MAIN_APP_PASSWORD=пароль` (пробелы можно оставить).
5. Проверьте вход: `.venv/bin/python -m inbox.mail_collector --check`

### Mail.ru
1. https://id.mail.ru → Безопасность → «Пароли для внешних приложений» → создать (доступ: «Чтение и изменение» не нужен, достаточно IMAP).
2. В `.env`: `MAILRU_USER=адрес@mail.ru`, `MAILRU_APP_PASSWORD=пароль`. Сервер `imap.mail.ru` подставится сам.

Категорий, как в Gmail, у Mail.ru нет, поэтому промо там помечается как «рассылка» (по заголовкам).

### Добавить ещё ящик
Задайте в `.env` пару `<ПРЕФИКС>_USER` и `<ПРЕФИКС>_APP_PASSWORD`: ящик найдётся сам, а имя в колонке «источник» будет префиксом строчными (`GMAIL_WORK` → `gmail-work`).
Сервер определяется по домену (Gmail, Mail.ru, inbox/list/bk.ru, Яндекс). Для остальных доменов добавьте `<ПРЕФИКС>_HOST`.
Чтобы слушать только часть ящиков, перечислите их явно: `MAIL_ACCOUNTS=gmail-main,mailru`.
```bash
.venv/bin/python -m inbox.mail_collector --check
systemctl --user restart inbox-mail
```

Слушается только папка «Входящие» (INBOX). Письма, которые фильтры Gmail раскладывают по другим папкам (например, `INBOX/Newsletters`), не попадают в систему. Если нужно, задайте `<ПРЕФИКС>_FOLDER` или заведите второй ящик-запись с той же парой логин/пароль.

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
