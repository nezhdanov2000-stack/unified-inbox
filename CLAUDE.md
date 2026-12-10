# Unified Inbox: instructions for Claude in this project

## What we are building
The system watches all of Gleb's incoming messages (Telegram, WhatsApp, LINE, several mailboxes), evaluates their importance, reminds him about unanswered ones and lets him reply from one place. Gleb always writes the replies himself. Claude only sorts, reminds and suggests, and does nothing without confirmation.

## Architecture: three layers
1. **Linux server (runs 24/7)**: collectors triggered by events, not by a timer:
   - Telegram: Telethon (official API), new message handler.
   - WhatsApp: Baileys (or the mautrix-whatsapp bridge), connected as a linked device.
   - Mail: IMAP IDLE for each mailbox (Gmail and the others).
   - LINE: the official LINE extension for Chrome + Playwright, with a MutationObserver on the page for new and unread chats.
   - Each collector stores the ID of the last processed message and leaves older ones alone.
2. **Google Sheet**: the bridge and a small database.
   - "Inbox" sheet: id, source, chat/sender, text (short), time, importance 1–5, status (new / read / answered), reason for the evaluation.
   - "Outbox" sheet: commands for Linux: reply (source, chat, text), "trash", "unsubscribe". Status: waiting / done / error.
   - Old rows are deleted once a day.
3. **Claude**:
   - Importance is evaluated by `claude -p` with Sonnet (on the Max subscription). New rows are sent in a batch every 5–10 minutes, not one call per message.
   - The project coordinator reads the spreadsheet and writes replies dictated by Gleb to the "Outbox" sheet.
   - Notifications about important messages come through a Telegram bot. Gleb can answer with a reply, and the script delivers it to the right messenger.

## Decisions made later (they override the scheme above where they differ)
- **Personal messages only.** Groups and channels in all messengers are ignored by default and never go to Claude. Later there will be a list of favorite groups with a short digest every 1–2 hours.
- **Evaluation on trigger, one message at a time.** The collector first writes the row to the spreadsheet, then calls the evaluation right away. Debounce of a few seconds: if a person sends several messages in a row, they go in one call. Model Sonnet: `claude -p --model sonnet`, on the Max subscription. If Claude is unavailable, the row stays `pending` (not evaluated) and is processed again.
- **No media in the spreadsheet.** Files are stored in `data/media/` (or on Google Drive); the spreadsheet holds only the path and a short description from Claude.
  - Photos and screenshots are passed to Claude as images.
  - Voice messages are transcribed locally with Whisper (faster-whisper); Claude gets the text.
  - Video: audio transcription + 3–5 frames via ffmpeg.
  - Links: Claude may open them and summarize briefly.
  - Music: name only.
  - Once a week media older than N days are deleted.
- **Notifications by level.** Importance 5: persistent, repeat every few minutes until Gleb taps "Read". Importance 3–4: a normal push and one reminder after an hour. 1–2: only in the daily digest. The channel is free: a Telegram bot with a button or ntfy (can run on the same Linux box). Tapping the button sets the status "seen" in the spreadsheet.
- **Lesson requests.** Claude extracts the student, date and time from the message. The script checks Google Calendar. If there is no event or it overlaps something, a push with an "Add to calendar" button arrives. Never add anything to the calendar on its own.
  - **Done (stage "meetings", display only):** `meeting` field in the evaluation, .ics parsed by code, `inbox/gcal.py` (busy times and free slots in Asia/Bangkok, all-day events only for vacation or trips), `inbox/meeting.py` (second Sonnet call: verdict, Moscow/Bangkok time zone, 2–3 options, each re-checked by code). Columns "meeting", "options", "meeting analysis", a "📅 Meeting" block in the panel card. No separate meeting notifications, everything is in the panel.
  - **Done (meeting buttons and calendar):** "Option N" / "Accept" → draft in the outbox (sent as before, after "Send"); WhatsApp and LINE get only text for copying and a wa.me link. Pending meetings are the `pending_meetings` table (`inbox/pending.py`); the model detects that the other person confirmed a slot (`pending_choice`). The calendar is changed only after two taps and only the primary one: a lesson is green (colorId 10) with the name from Students, a reschedule is a patch of the found event, a cancellation is a delete after a separate confirmation, everything else is not green, 30-minute reminder, no guests. A fresh conflict check runs before writing. The log is `data/actions.log`.
  - Do not name the calendar module `calendar.py`: that name shadows the Python standard module.
  - The repository is public. Calendar IDs, the Students spreadsheet ID, student names and texts of real messages live only in `.env` and `data/`. They are not in code, tests or commits.
- **Reply drafts.** Claude may attach a draft to an important message, taking the calendar into account. Only Gleb sends, in his own words.
- **Link to the Daily Tracker project** (calories, finances, students, workouts): each project has its own spreadsheet, plus a shared bridge sheet "Exchange" (who, what, when, "processed" status). The inbox writes there, for example, confirmed lessons. Never write directly into Daily Tracker's spreadsheets.
  - **Done ("Exchange" sheet):** header id (`U-YYYYMMDD-NN` for ours), created, from (UI|DT), type, Student ID, who, summary, lesson date, source message, status (new|taken|done|rejected), result, processed. From us: lesson_added / lesson_moved / lesson_cancelled after a calendar action, payment_claimed from the evaluator (field `payment_claim`). From DT: payment_reminder — the notifier takes new rows every 15 minutes (new → taken), Sonnet writes the reminder draft, the panel shows "Send / Edit / Not needed", sending only through the outbox after "Send"; WhatsApp and LINE get text for copying. Only the notifier writes the sheet (`inbox/exchange.py`, table `exchange` in the database).
  - **"Contacts" sheet:** source, chat/address, name, Student ID, role (student / parent / other); filled only after Gleb answers in the panel, one question per chat. Nightly cleanup touches neither "Exchange" nor "Contacts".
  - Since 2026-12-10 all sheet names, headers and stored values are in English (see README for the old → new table).

## Hard rules
- **No auto-replies.** Only text that Gleb wrote or explicitly approved may be sent. Claude may suggest a draft, but sending always happens after confirmation.
- **Write only to existing chats.** No new contacts, no broadcasts, no mass sending.
- **Deleting emails only with confirmation.** Claude sends a list of candidates, one line per email: from, subject, why it is junk. Act only after an answer like "delete all except the third". Emails are only moved to trash, nothing is ever deleted permanently.
- **Unsubscribing also only with confirmation.** Candidates are frequent senders whose emails Gleb does not open. Unsubscribe goes through the List-Unsubscribe header (one-click), after which the sender's old emails go to trash.
- Secrets (tokens, sessions, app passwords, the Google service account key) are stored only in `.env` and the sessions folder. They never go into git (`.gitignore`).
- **The project is in English** (UI, prompts, logs, comments, docs, sheet names). Russian appears only in patterns that match incoming Russian content; drafts and replies are written in the language of the conversation.

## Care with WhatsApp and LINE (lowering the ban risk)
Unofficial clients break WhatsApp and LINE rules. The risk is low but not zero, so:
- **Stability.** The device is linked once, without extra re-logins. The server runs on the home internet connection, no VPN, no IP changes. The phone with the main app should be online from time to time.
- **Human-like behavior.** When sending, first mark messages as read, then turn on "typing" (in Baileys `sendPresenceUpdate('composing')`), wait a few seconds in proportion to the text length, and only then send. No back-to-back sends.
- **Read only by default.** Sending through the server is rare and only to existing chats.
- **Libraries must be fresh.** Update Baileys regularly: outdated versions differ the most from the real client.
- **LINE:** normal Chrome (not headless) with a persistent profile; the session is kept, do not log in again.
- Test new versions of the WhatsApp collector on a second number first.
- If the linked device is disconnected or a warning arrives, stop the collector and tell Gleb. Do not reconnect automatically.

## Development order
1. Spreadsheet (sheets and schema) and the Telegram notification bot.
2. Telegram collector, then importance evaluation via `claude -p`.
3. Mail (all mailboxes via IMAP IDLE), trash and unsubscribe after confirmation.
4. WhatsApp (on a test number first).
5. LINE via the Chrome extension.
6. Replies from one place: the "Outbox" sheet and replies in the bot.
