# Unified Inbox: stage 1 (Telegram)

Collects personal Telegram messages → Google Sheet → evaluation with `claude -p --model sonnet` → notifications in a separate Telegram bot.
It sends nothing on your behalf and does not mark messages as read. Project rules are in [CLAUDE.md](CLAUDE.md).

## How it works

```
Telethon (personal account) ──► SQLite data/inbox.sqlite3 ──► "Inbox" sheet
        │ media → data/media/, voice/video → faster-whisper, frames → ffmpeg
        └► 8 s debounce per chat ──► claude -p (JSON) ──► same row + notification
Bot (Bot API) ◄── notification queue in SQLite ──► "Read" → status "seen"
```

- `inbox/collector.py`: collector and evaluator (service `inbox-collector`)
- `inbox/notifier.py`: notification bot (service `inbox-notifier`)
- `inbox/setup_sheets.py`: creates or checks the spreadsheet sheets
- `inbox/tg_login.py`: first Telegram login (once, by hand)
- `inbox/mail_collector.py`: mail collector, IMAP IDLE (service `inbox-mail`)
- `inbox/pipeline.py`: shared pipeline for all collectors (row → evaluation → notification)
- `inbox/cleanup.py`: nightly cleanup (timer `inbox-cleanup.timer`, 3:00)
- `inbox/wa_collector.py` + `wa/bridge.mjs`: WhatsApp collector, Baileys (service `inbox-whatsapp`)
- `inbox/line_collector.py`: LINE collector, Chrome extension (service `inbox-line`)
- `inbox/wa_update.py`: Baileys freshness check (timer `inbox-wa-update.timer`, Mon 10:00)
- `inbox/gcal.py`: Google Calendar, busy times and free slots (read only)
- `inbox/meeting.py`: analysis of meeting proposals (second Sonnet call)
- `inbox/ics.py`: invitations in emails (.ics, text/calendar)
- `inbox/pending.py`: pending meetings and calendar writes after confirmation
- `inbox/exchange.py`: "Exchange" sheet (bridge to Daily Tracker) and "Contacts" sheet
- `inbox/actions.py`: log of sends and calendar changes (`data/actions.log`)

If Claude is unavailable, the row stays `pending` (not evaluated) and evaluation is retried every 5 minutes.
If the spreadsheet is unavailable, rows are sent later from SQLite.

## Installation

```bash
cd ~/unified-inbox
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
```

### 1. Google Sheet and service account
1. Open https://console.cloud.google.com/ and create a project (for example, `unified-inbox`).
2. **APIs & Services → Library**: find **Google Sheets API** and click **Enable**.
3. **APIs & Services → Credentials → Create credentials → Service account**. Name: `inbox-bot`. No roles needed, click **Done**.
4. Open the new account, tab **Keys → Add key → Create new key → JSON**. A file is downloaded.
5. Put it in `secrets/service_account.json` and run `chmod 600 secrets/service_account.json`.
6. Create an empty spreadsheet at https://sheets.new. Click **Share** and add the service account email (`inbox-bot@<project>.iam.gserviceaccount.com`, it is in the `client_email` field of the JSON) as **Editor**.
7. Put the spreadsheet ID from the address `docs.google.com/spreadsheets/d/<ID>/edit` into `.env`, field `SPREADSHEET_ID`.
8. Run `.venv/bin/python -m inbox.setup_sheets`: it creates the sheets "Inbox", "Outbox", "Exchange", "Contacts". If a sheet has no data and an outdated header, the whole header is replaced.

You create the spreadsheet, not the script: the service account has no Google Drive space of its own.

### 2. Telegram API (personal account)
1. Open https://my.telegram.org and log in with your phone number. The code arrives in the Telegram app.
2. **API development tools**: App title `unified-inbox`, Short name `uinbox`, Platform `Desktop`, the rest can stay empty.
3. Copy `api_id` and `api_hash` into `.env` (fields `TG_API_ID`, `TG_API_HASH`). Never show them to anyone.
4. Run `.venv/bin/python -m inbox.tg_login` and enter the phone number, the code from Telegram and the cloud password, if you have one.
   The session is saved in `secrets/telegram.session`. It is full access to the account, so keep it like a password.

### 3. Notification bot
1. In Telegram, message @BotFather, command `/newbot`, set a name and username.
2. Put the token into `.env`, field `BOT_TOKEN`.
3. Put your numeric id (`tg_login` prints it) into `OWNER_CHAT_ID`.
4. Send `/start` to your bot, otherwise the bot cannot message you.

### 4. Claude for the service
systemd does not see your Claude Desktop login, so a separate subscription token is needed:
```bash
claude setup-token
```
Put the token into `.env`, field `CLAUDE_CODE_OAUTH_TOKEN`.

### 5. Running as services
```bash
scripts/install_services.sh
loginctl enable-linger $USER   # so services run without a login session
```
Logs:
```bash
journalctl --user -u inbox-collector -f
journalctl --user -u inbox-notifier -f
journalctl --user -u inbox-mail -f
```

## Mail
Each mailbox from `MAIL_ACCOUNTS` is watched via IMAP IDLE, one thread per mailbox.
The folder is opened read-only: emails are not marked as read, moved or deleted.
On the first run old emails are skipped; after that the last UID is stored.

The "kind" column:
| Kind | How it is detected | Evaluation |
|---|---|---|
| bank | Sber SMS that you forward to yourself with the subject `SBER` from one of your own mailboxes (addresses are taken from `MAIL_ACCOUNTS`); K PLUS notifications from KBank (`KPLUS@kasikornbank.com`) | no Claude: importance 1, status "seen" right away, no notification; not shown in the panel or the evening digest, nightly cleanup deletes the row as usual. Labels, flags and folders in the mailbox are not touched: Daily Tracker processes these emails later |
| code | one-time code (login confirmation, security code, OTP) | no Claude: importance 2, digest only; the code is replaced with "[code hidden]", images are not saved |
| promo | Gmail category "Promotions" or "Social" | no Claude: importance 1, digest only (set `MAIL_EVALUATE_PROMO=true` to evaluate them) |
| newsletter | headers List-Unsubscribe / List-Id / Precedence: bulk | Claude with a hint: usually 1–2, but bills, banks, deadlines by content |
| email | everything else | Claude, like Telegram messages |

Offline test of bank email detection (no network, Claude or spreadsheet): `.venv/bin/python -m unittest tests.test_bank -v`.

Consecutive emails from the same sender are evaluated in one call.
Images from attachments (20 KB – 4.5 MB, up to 4) are saved in `data/media/` and passed to Claude. For other attachments only the file name goes into the spreadsheet.
Subject, Message-ID and List-Unsubscribe are stored in the local DB for trash and unsubscribe.

The email time comes from the server's INTERNALDATE. The code in one-time-code emails is hidden right after parsing: it is not in the spreadsheet, the DB, Claude's input or the bot. The email itself stays in the mailbox unchanged.

Every 5 minutes the collector looks into Sent (the folder is found by its Sent attribute; otherwise `<PREFIX>_SENT_FOLDER`). Read only, headers only. If your email refers to an incoming one via In-Reply-To/References, the incoming one gets status "answered". On the first run replies from the last 3 days are counted.

Connecting to the server has a 10 s timeout per address (one of the DNS addresses of `imap.mail.ru` does not answer), server responses have 60 s.

### Connect Gmail
1. Turn on 2-Step Verification: https://myaccount.google.com/security
2. Create an app password: https://myaccount.google.com/apppasswords
3. In Gmail: Settings → Forwarding and POP/IMAP → IMAP enabled (usually on by default).
4. In `.env`: `GMAIL_MAIN_USER=address@gmail.com`, `GMAIL_MAIN_APP_PASSWORD=password` (spaces may stay).
5. Check the login: `.venv/bin/python -m inbox.mail_collector --check`

### Mail.ru
1. https://id.mail.ru → Security → "Passwords for external apps" → create one (IMAP access is enough, "Read and change" is not needed).
2. In `.env`: `MAILRU_USER=address@mail.ru`, `MAILRU_APP_PASSWORD=password`. The server `imap.mail.ru` is filled in automatically.

Mail.ru has no categories like Gmail, so promo there is marked as "newsletter" (by headers).

### Add another mailbox
Set a pair `<PREFIX>_USER` and `<PREFIX>_APP_PASSWORD` in `.env`: the mailbox is picked up automatically, and its name in the "source" column is the prefix in lowercase (`GMAIL_WORK` → `gmail-work`).
The server is chosen by domain (Gmail, Mail.ru, inbox/list/bk.ru, Yandex). For other domains add `<PREFIX>_HOST`.
To watch only some mailboxes, list them explicitly: `MAIL_ACCOUNTS=gmail-main,mailru`.
```bash
.venv/bin/python -m inbox.mail_collector --check
systemctl --user restart inbox-mail
```

Only the INBOX folder is watched. Emails that Gmail filters put into other folders (for example, `INBOX/Newsletters`) do not reach the system. If needed, set `<PREFIX>_FOLDER` or add a second mailbox entry with the same login/password.

## WhatsApp
Baileys (Node.js) connects as a linked device. **Read only**: the bridge sends nothing, does not set "read" or "typing", and does not turn on "online". Notifications on the phone stay as they were.

```
wa/bridge.mjs (Baileys) ──JSON lines──► inbox/wa_collector.py ──► same pipeline, source "whatsapp"
   │ personal chats only: groups, statuses, channels, broadcasts, bots are dropped
   └ media → data/media/  (voice → Whisper, photos → Claude, video → audio + frames)
```

- The session (device keys) lives in `secrets/whatsapp/` and is not in git. Contact names are cached in `data/wa_contacts.json`.
- On the first run old messages are skipped: counting starts from the time of the last processed message (`wa_last_ts` in the DB).
- For evaluation context (the server cannot be asked for history) a short 30-day chat feed is kept; what you wrote from the phone goes there too.
- Music and audio files are not downloaded, only the name goes into the spreadsheet. GIFs and stickers are not downloaded either.

### Connect (once)
Node.js 20+ is required. Log in from a normal terminal (ssh is fine), not via `!` in Claude Code: the QR code is drawn with characters.
```bash
cd ~/unified-inbox/wa && npm ci && cd ..
node wa/bridge.mjs --login
```
On the phone: WhatsApp → Settings → Linked devices → Link a device, scan the QR code. After the login message the process exits by itself. Then:
```bash
systemctl --user start inbox-whatsapp
journalctl --user -u inbox-whatsapp -f
```
While the service is running, a second login will not start (protection against two connections with the same keys, which WhatsApp treats as spoofing).

### Device disconnected
If the device was unlinked, WhatsApp denied access, the session was taken over, or the connection did not come back within `WA_MAX_RECONNECTS` attempts (default 6, pauses 5 s … 160 s, about 5 minutes in total), the service **stops** and sends a message to the bot. It does not reconnect by itself (systemd does not either: exit code 2). Short network drops are survived without stopping. A status 500 caused by a WebSocket or TLS error (Baileys uses 500 for any socket failure) also counts as a network drop, not a corrupted session (`wa/disconnect.mjs`). If the process itself crashes, systemd restarts it at most 3 times per hour.

To reconnect: check the phone (for any warnings), then
```bash
systemctl --user stop inbox-whatsapp
node wa/bridge.mjs --login
systemctl --user start inbox-whatsapp
```

### Updating Baileys
Once a week a timer checks npm and, if a new version is out, writes to the bot once. To update:
```bash
.venv/bin/python -m inbox.wa_update --apply      # installs baileys@latest in wa/
cd wa && npm test && cd ..
systemctl --user restart inbox-whatsapp
git add wa/package.json wa/package-lock.json && git commit -m "Baileys X.Y.Z"
```
By project rules, a new version is tested on a second number first: separate session and data folder, the bridge is started directly and just prints events, nothing goes to the spreadsheet or Claude:
```bash
export WA_SESSION_DIR=secrets/whatsapp-test DATA_DIR=data-test
node wa/bridge.mjs --login        # once, QR from the second phone
node wa/bridge.mjs                # message the second number and watch the JSON lines
```

## LINE
The official LINE extension in real Google Chrome. The window is visible, the profile is persistent: `secrets/line-profile/`, not in git.

**LINE for Chrome loses the login when the browser closes** (only a certificate is kept, with which you log in again by QR without a PIN). So there are two services:
- `inbox-line-chrome`: normal Chrome with LINE, runs all the time and does not restart itself. Do not close its window: closing Chrome means logging out of LINE.
- `inbox-line`: the collector. It connects to this Chrome via DevTools (`127.0.0.1:9333`, `LINE_CDP_PORT`), does not start or close Chrome itself. It can be restarted without losing the login.

Playwright cannot start Chrome itself: in such a Chrome `navigator.webdriver = true`, and LINE refuses to log in there. While Chrome runs, any program on this computer can connect to the DevTools port (local only).

**Only the chat list is read**: name, preview of the last message, unread counter. Chats are not opened, the collector clicks and types nothing, so senders do not see "read". Nothing is sent. The only action of the collector: switch the app to the Chats tab (`#/chats`) if another one is open.

- All personal chats are processed, groups only from `LINE_GROUPS` (exact names, comma-separated; emojis in names are ignored). The collector recognizes a group by its member counter "(41)".
- A new message: the unread counter grew, or the preview changed while the counter is non-zero. Only the last message is visible: if several arrived, the row gets the last one and a note "N more unread". Photos, stickers and voice messages are visible only as the preview caption.
- The preview changed while unread is 0: you replied from the phone, incoming messages in this chat get status "answered".
- Changes are caught by a MutationObserver, plus a safety check once a minute (`LINE_SCAN_SECONDS`).
- Do not open chats in the window (the collector will send a warning) and keep the "All" folder selected.

### Installation and login
1. Google Chrome:
   ```bash
   cd /tmp && wget https://dl.google.com/linux/direct/google-chrome-stable_current_amd64.deb
   sudo apt install ./google-chrome-stable_current_amd64.deb
   ```
2. `.venv/bin/pip install -r requirements.txt`, then `scripts/install_services.sh`.
3. Open the Chrome window with LINE (starts `inbox-line-chrome`):
   ```bash
   .venv/bin/python -m inbox.line_collector --setup
   ```
   On the first run the Chrome Web Store opens: "Add to Chrome", then the puzzle icon → LINE. Log in by QR from the iPhone. **Do not close the window.**
4. Check (connects to the open Chrome, does not open a new window; names and texts in the output are truncated):
   ```bash
   .venv/bin/python -m inbox.line_collector --probe
   ```
5. `systemctl --user start inbox-line`

Both services are bound to the desktop session (GDM autologin is on). After a reboot Chrome opens by itself, but LINE will be on the login screen: the collector sends a request to the bot to scan the QR code.

### Logged out or Chrome closed
If LINE shows the login screen for more than a minute, or Chrome closed or crashed, the collector **stops** and writes to the bot. It does not restart by itself. To log in again:
```bash
.venv/bin/python -m inbox.line_collector --setup   # open the window, scan the QR, do not close the window
systemctl --user start inbox-line
```
If LINE changes its markup, the selectors can be overridden in `.env` based on `--probe` output (`LINE_SEL_ITEM`, `LINE_SEL_NAME`, `LINE_SEL_PREVIEW`, `LINE_SEL_BADGE`, `LINE_SEL_GROUP` …).

## Notifications: the panel in the bot
The chat with the bot holds a single panel message. Your messages to the bot are deleted after the bot has read them, so only the panel stays in the chat.

The home screen is a summary by source:
```
📥 Waiting for reply: 15
🔴 2 important · 🟡 1 medium · ⚪ 12 unimportant

✈️ Telegram — 1  🔴 1
🟢 WhatsApp — 1
✉️ Gmail main — 12  🔴 1
✉️ Mail.ru — 1

[✈️ Telegram · 1] [🟢 WhatsApp · 1]
[✉️ Gmail main · 12] [✉️ Mail.ru · 1]
[🔴 All important · 2] [🗂 By topic]
[⚪ Read all unimportant (12)]
```
- A source button (Telegram, WhatsApp, LINE or a mailbox) opens its list. The list is plain text grouped by importance (🔴 4–5, 🟡 3, ⚪ 1–2): number, who, how long it has been waiting, topic in 4–6 words. Below the list are number buttons in an even grid, like a numeric keypad (8 → 4+4): they open the message. If there are more than 8 messages, "◀️ Back" and "Next ▶️" appear (only the ones needed).
- **Select several:** the "☑️ Select" button under the list turns the numbers into checkboxes "☐ 1" / "☑ 1"; "☑ All on page" selects the whole page, the selection is kept while paging. As soon as something is selected, "👁 Read (N)" (removes from the panel right away and sets "seen") and "🗑 To trash (N)" appear. Trash is for emails only: first a confirmation screen with the list (mailbox, from, subject), and the emails go to their mailbox's Trash only after "🗑 Yes, move to trash (N)". Messenger messages can only be read. "✖️ Cancel" leaves select mode. There is no separate "read unimportant" button in the lists: all unimportant messages are read with one tap only from home ("⚪ Read all unimportant").
- "🔴 All important" shows important messages from all sources. "🗂 By topic" opens the topics: students, study, work, personal, other. Claude sets the topic and category of a message during evaluation.
- The message card shows who, when, the summary, the text as a quote (long text is collapsed) and the draft. If someone proposes a meeting, it has a "📅 Meeting" block (see "Meetings and Google Calendar"), and the list row has 📅. Buttons "✍️ Reply", "📝 Reply with draft", "👁 Read, remove", "⬅️ To list". WhatsApp, LINE, promo and code emails have no reply buttons.
- Read and answered messages disappear from the panel.
- **🗑 To trash** (emails only): after the "Yes, move to trash" confirmation the email is moved to its mailbox's Trash (Gmail: "[Gmail]/Trash" or its localized name, Mail.ru: the Trash folder, iCloud: "Deleted Messages"). Nothing is ever deleted permanently. The row gets status "trashed" and leaves the panel, nightly cleanup removes it from the spreadsheet. Telegram, WhatsApp and LINE messages are not deleted: they can only be removed from the panel with the "👁" button.

| Event | What happens |
|---|---|
| New, importance 3–5 | The old panel is deleted, a new one arrives with sound |
| New, importance 1–2 | Same, silent |
| Importance 5 not read | The panel is re-sent every 3 minutes |
| Importance 3–4 not read | One reminder after an hour, re-sent the same way |
| Evening (`DIGEST_TIME`, 21:00) | Panel with a "🗒 Daily summary" line on top |
| Your taps and replies | The panel is only edited, no new message |
| Collector warning (WhatsApp disconnected, etc.) | A "⚠️" line on top and the panel with sound, stays until "✓ Got it" |

Commands: `/start` (send the panel again), `/status` (queue), `/digest` (digest now).

**"Answered".** When you reply, the row gets status "answered" in the spreadsheet, repeats stop and the row leaves the panel:
- Telegram and WhatsApp: any message of yours in the same personal chat (from phone or computer) marks all incoming messages in it up to that moment. Telegram replies sent while the service was off are caught up at startup.
- Mail: via Sent, see "Mail".

## Meetings and Google Calendar
If a message proposes to meet or have a call (a lesson, a reschedule, an interview, a personal meeting), it shows in the panel. Sending and calendar writes happen only on your taps, see "Meeting buttons and the calendar".

1. **Detection.** The first Sonnet call during evaluation fills the `meeting` field: type (lesson / interview / personal / other), proposed dates and times in the other person's time zone, duration, a time zone hint, a quote and the student. Relative dates ("tomorrow", "on Friday") are counted from the message time. The "lesson request" column is filled from `meeting` if it is a lesson. Invitations in emails (text/calendar, .ics) are parsed by code, without the model.
2. **Calendar check.** The window is the proposed days plus 2 days, but no more than 7 days. `gcal.get_busy` reads events of all `CALENDAR_BUSY_IDS` (events.list: titles and color). Cancelled events, events marked "free" and events you declined do not count. All-day events count only if they are a vacation or a trip. Free slots are computed within `MEET_EARLIEST`–`MEET_LATEST` Bangkok time, with no buffer between meetings: lessons go back to back. If an invitation is already in the calendar as tentative, the event with the same iCalUID is not counted as a conflict.
3. **Analysis.** A second Sonnet call, only if a meeting was found. The model gets busy times, free slots, a check of the proposed time in Moscow and Bangkok time, the text, the sender and students from the Students spreadsheet. The answer contains: a verdict (free / conflict / unclear), what is in the way, the likely time zone and confidence, 2–3 options with drafts (in the other person's language and time zone) and the Student ID. Code re-checks each option against fresh busy times: busy, past and outside-meeting-hours options are dropped.
4. **Result.** Importance is at least 3. On the "Inbox" sheet the columns "meeting" (none / free / conflict / unclear), "options" (JSON, Bangkok time) and "meeting analysis" are filled. The draft (an acceptance if the time is free, otherwise the first option) goes into "draft" and can be sent via "📝 Reply with draft". In the panel list such a row has 📅, and the card has a "📅 Meeting" block. If the calendar is unavailable, the evaluation is still saved and the meeting gets status "unclear".

Settings in `.env` (see `.env.example`): `CALENDAR_PRIMARY_ID`, `CALENDAR_BUSY_IDS` (comma-separated), `SPREADSHEET_STUDENTS_ID`, `MEET_EARLIEST`, `MEET_LATEST`. Calendars and the Students spreadsheet must be shared with the service account: the primary calendar with "Make changes to events", the others with "See all event details", Students with "Viewer". The Google Calendar API must be enabled in the service account's project (`gcloud services enable calendar-json.googleapis.com`). New columns are added to the spreadsheet by `.venv/bin/python -m inbox.setup_sheets`.

### Meeting buttons and the calendar
Every action takes two taps: choose and confirm.

- In a meeting card: "Option N · time" (as many as the analysis found), "✅ Accept" (only if the time is free), "✍️ Own reply" (like the usual "Reply") and "⏭ Skip" (the meeting buttons disappear, the usual ones stay).
- "Option" and "Accept" create a draft in the normal reply queue (outbox): then the same preview, "✅ Send", "✏️ Rewrite", "✖️ Don't send".
- WhatsApp and LINE: nothing is sent from here. The panel shows the text as a monospace block (tap to copy), and for WhatsApp also a link `https://wa.me/<number>?text=…` if the number is known.
- **Pending meetings** (table `pending_meetings` in `data/inbox.sqlite3`). After "Send" the option is stored with status `proposed`; all slots are kept, the chosen one first. An acceptance is stored with status `agreed`. When the next message arrives in the chat, the model sees the proposed slots. If the other person confirmed one of them, home shows "📅 {who}: confirmed {slot}. Add to calendar?". No answer for 7 days → `dropped`; agreed but not added, after the slot has passed → also `dropped`.
- **"📅 Add to calendar"** opens a confirmation screen (title, time, color, conflicts); the event appears only after "✅ Create". If another event has taken the time meanwhile, it will not be added. After creation the panel shows one line: title, date and time in Bangkok.
- Only the primary calendar is used (`CALENDAR_PRIMARY_ID`); the service account needs "Make changes to events".
  - **Lesson:** the title is exactly the student's name in Students (with emoji), the color is the lesson color — colorId 10 ("Basil"), duration from the message or 1 hour. If the student is not identified, the lesson is not added.
  - **Lesson reschedule:** the student's green event on the original date is found and moved itself (patch, including an instance of a recurring event); no new event is created.
  - **Lesson cancellation:** "🗑 Remove lesson from calendar" → "🗑 Yes, delete".
  - **Other meetings:** "{who} — {topic}" (date and time are cut from the topic, they are already in the event), color "Peacock" (never green), a 30-minute reminder, no guests, no invitations are sent to anyone.
- **Log** `data/actions.log`: one JSON line per action — confirmation and result of every send, text for copying, agreements, event creation, moves and deletions, errors. No passwords or tokens in it.

Tests without network and Claude: `.venv/bin/python -m unittest tests.test_meeting tests.test_meeting_actions -v`.

## "Exchange" sheet: bridge to Daily Tracker
Daily Tracker (DT) and the inbox exchange rows through the "Exchange" sheet. Neither writes directly into the other's spreadsheets.

**Since 2026-12-10 the sheet and its columns are in English.** Old → new names:

| old | new |
|---|---|
| Обмен (sheet) | Exchange |
| id | id |
| создано | created |
| от | from |
| тип | type |
| Student ID | Student ID |
| кто | who |
| суть | summary |
| дата урока | lesson date |
| исходное сообщение | source message |
| статус | status |
| результат | result |
| обработано | processed |
| Контакты (sheet) | Contacts |
| источник | source |
| чат/адрес | chat/address |
| имя | name |
| роль | role (values: student / parent / other) |

| column | contents |
|---|---|
| id | `U-YYYYMMDD-NN` for inbox rows (NN is the number within the day); DT rows use their own id |
| created, processed | time `YYYY-MM-DD HH:MM` |
| from | `UI` (inbox) or `DT` |
| type | see below |
| Student ID, who, summary, lesson date | who it is about and what; lesson date is `YYYY-MM-DD` |
| source message | id of the "Inbox" row |
| status | `new` → `taken` → `done` or `rejected` |
| result | outcome of processing |

**Rows from the inbox** (status `new`, then DT takes them):
- `lesson_added`, `lesson_moved`, `lesson_cancelled` — after a lesson is created, moved or deleted in the calendar (meeting buttons);
- `payment_claimed` — a student or parent writes that they have paid (for example, "I've paid"). The evaluator detects it (field `payment_claim`: detected, amount, currency); the Student ID comes from "Contacts".

**Rows from DT:** `payment_reminder`, with the debt amount and the number of lessons in "summary". There is no separate service: inbox-notifier reads DT rows with status `new` every 15 minutes and sets them to `taken`. Sonnet writes a polite draft in the language of the conversation with the student. Home shows "💸 Reminder: {name}":
- "✅ Send" — the usual preview and "Send" to the last personal chat with this student (from "Contacts"), via the reply queue. After sending the status is `done`;
- "✏️ Edit" — send the new text as a message to the bot;
- "🚫 Not needed" — status `rejected`.
- WhatsApp, LINE or no chat found: only text for copying (for WhatsApp with a wa.me link) and a "✅ Sent it myself" button (`done`).

Inbox rows and status changes are first saved in the database (`exchange`), and inbox-notifier writes them to the sheet once a minute.

### "Contacts" sheet
Source, chat/address, name, Student ID, role (student, parent, other). In the card of a message in the "students" category (or about a lesson) the bot asks once per chat "👩‍🎓 Is this student {name from Students} ({Student ID})?": "✅ Yes", "❌ No" (stored as "other") or "📋 Choose" (a list of students from Students, then "Student" or "Parent"). The guess comes from the meeting analysis or the name; if Students has two people with that name, the bot does not guess and offers to choose.

Tests without network: `.venv/bin/python -m unittest tests.test_exchange -v`.

## Replies (Telegram and mail)
Only what you wrote or approved yourself is sent. WhatsApp and LINE are not answered from here.

**From the bot (in the panel).** Open a message and tap "✍️ Reply" (except promo, code emails and WhatsApp/LINE):
1. Write the reply as a normal message in the chat with the bot, or tap "📝 Use draft". It takes the "draft" column of the row in "Inbox", so you can edit the draft in the spreadsheet first. "📝 Reply with draft" in the card opens the preview with the draft right away.
2. The panel shows how the reply will go out: to whom, from which mailbox, subject, text. Buttons "✅ Send", "✏️ Rewrite", "✖️ Don't send".
3. After "Send" the panel returns to the list with a "⏳ queued" line. Then "✅ sent" or "❌ not sent" with the reason and a "🔁 Try again" button appears. "Try again" shows the preview again, and sending again happens only on the button.

Where it goes:
- **Telegram**: from your account (Telethon) to the same personal chat. The chat is marked as read first.
- **Mail**: via SMTP of the mailbox the email came to, to Reply-To or From, no "reply all". Subject "Re: …", headers In-Reply-To and References, so the reply joins the same thread. Gmail puts a copy into Sent itself; for Mail.ru and iCloud the copy is added via IMAP. SMTP is chosen by mailbox (Gmail, Mail.ru, iCloud, Yandex); otherwise set `<PREFIX>_SMTP_HOST` and `<PREFIX>_SMTP_PORT`.
- Emails forwarded from Outlook or Exchange (headers `Resent-From` and `X-MS-Exchange-Inbox-Rules-Loop`) get a warning in the preview: the reply goes out from gmail-main, not from the Outlook address. Other warnings: no-reply addresses, emails from yourself, emails not addressed to this mailbox.

After sending, incoming messages in this chat get status "answered".

**From the "Outbox" sheet.** Once a minute the bot runs rows with status `confirmed` and command `reply` (or empty):

| column | what to write |
|---|---|
| source | `telegram`, `gmail-main`, `mailru`… (may be empty) |
| chat | id of an "Inbox" row (`tg:123:456`, `gmail-main:1:6397`), a chat key (`tg:123`, `gmail-main:<address>`), a Telegram chat id or an email address. The reply goes to the last incoming message of this chat |
| text | the reply text |
| status | empty → you change it to `confirmed` → `sending` → `done` or `error` |

What happened is written to "result", and a short outcome appears in the panel. Chats that are not among incoming messages are rejected: we write only to existing chats. An empty `id` is filled in automatically, and it prevents a second send. Mail commands are described below; "unsubscribe" is not executed yet (such rows are left alone).

The collectors do the sending: `inbox-collector` sends Telegram, `inbox-mail` sends mail. The bot only queues replies (table `outbox` in `data/inbox.sqlite3`). If a service crashes in the middle of sending, the reply is marked as an error "check manually" and is not retried automatically. `/status` shows how many replies are waiting to be sent.

## Mail commands from "Outbox"
`inbox-mail` runs rows of the "Outbox" sheet with status `confirmed` and one of the commands once a minute. Works with all mailboxes (gmail-*, mailru, icloud).

| command | what it does |
|---|---|
| `trash` | moves emails to the mailbox's Trash (Gmail: `[Gmail]/Trash` or its localized name, Mail.ru: its Trash folder, iCloud: `Deleted Messages`) |
| `read` | sets the "read" flag |
| `move` | moves to the folder given in the "text" column. The folder must already exist, new folders are not created |
| `archive` | Gmail: "All Mail" (the email leaves the inbox), Mail.ru: `Archive`. iCloud has no archive folder, use `move` |

The **"chat"** column can contain one of three things:
- **an "Inbox" row id** (`gmail-main:1:6412`): one email, runs right away;
- **a Message-ID** (`<abc@mail.example.com>`): one email in the mailbox's INBOX, runs right away. If no mailbox is given, the email is searched in all mailboxes. If it is found in several, you need to specify the mailbox;
- **an IMAP search** in the mailbox's INBOX, for example `FROM duolingo.com BEFORE 01-Jan-2026`, `SUBJECT "order"`, `OR FROM a.com FROM b.com`, for Gmail `X-GM-RAW "category:promotions older_than:1y"`. The mailbox goes in the "source" column (`gmail-main`) or as a prefix right in "chat": `gmail-main: FROM duolingo.com`.

**A search runs in two steps.** First only a count: the number of matching emails and the five latest (from and subject) are written to "result", the status changes to `awaiting confirmation`. The action runs only after you set `confirmed` again, and only on the emails found during the count: emails that arrived later are not touched. If you change the row after the count (command, mailbox, search or folder), the emails are counted again.

Statuses: `confirmed` → (`awaiting confirmation` → `confirmed`) → `running` → `done` or `error`. "Inbox" rows for these emails are closed: after trash they get status "trashed", after other commands "seen", and they leave the panel.

Nothing is ever deleted permanently. Emails are only moved: with the MOVE command, and where it is missing (iCloud), by copying and then deleting exactly these emails from the source folder (UID EXPUNGE). A finished row is never run again, even if its status is set back to `confirmed`. To repeat a command, create a new row.

## Nightly cleanup
Every day at 3:00, rows with status "seen" or "answered" older than 7 days (`KEEP_DAYS`) are deleted from "Inbox", together with their files in `data/media/` and records in the local DB.
Rows with "new", "read" or no status are not touched. The status is taken from the spreadsheet, so "answered" can be set by hand.
The other sheets ("Outbox", "Exchange", "Contacts") and the meeting, exchange and contact tables in the database are not touched by cleanup.
If the computer was off at 3:00, cleanup runs when it is turned on. If rows in the spreadsheet have shifted before deletion (for example, after sorting), cleanup deletes nothing and retries the next night.

See what would be deleted without deleting anything:
```bash
.venv/bin/python -m inbox.cleanup --dry-run
```

## Upgrading from the Russian version

Until 2026-12-10 the project stored Russian values (statuses, kinds, categories) and the sheets had Russian names. To upgrade an old installation, stop the services and run once:

```bash
.venv/bin/python -m inbox.migrate_english --dry-run   # show what would change
.venv/bin/python -m inbox.migrate_english
```

It maps the stored values in SQLite to English, renames the sheets and their headers and maps the values in the status-like columns. Running it again changes nothing.

## What is not processed
Groups (except `LINE_GROUPS`), channels, bots, WhatsApp statuses and broadcasts, the Telegram service account 777000 (login codes) and your outgoing messages.
On the first run old messages are skipped: counting starts from the last ID.
