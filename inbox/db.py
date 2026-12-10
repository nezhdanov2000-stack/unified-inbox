"""Local SQLite: message queue, evaluations, notifications, collector state.

The Google Sheet is a mirror for people; the source of truth for retries is here.
Both processes (collector and bot) use the same DB in WAL mode.
"""
import json
import sqlite3
import time
from contextlib import contextmanager

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,              -- tg:<chat_id>:<msg_id>
    source TEXT NOT NULL,
    chat_id INTEGER NOT NULL,
    msg_id INTEGER NOT NULL,
    sender TEXT,
    text TEXT,                        -- full text (the sheet gets a shortened one)
    ts INTEGER NOT NULL,              -- unix time
    media_kind TEXT,                  -- photo / voice / video / audio / document / sticker / ...
    media_path TEXT,
    media_text TEXT,                  -- voice/video transcript, track title, etc.
    frames TEXT,                      -- JSON list of video frame paths
    eval_status TEXT NOT NULL DEFAULT 'pending',  -- pending / evaluated
    eval_attempts INTEGER NOT NULL DEFAULT 0,
    importance INTEGER,
    summary TEXT,
    reason TEXT,
    lesson TEXT,
    draft TEXT,
    status TEXT NOT NULL DEFAULT 'new',
    sheet_synced INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_eval ON messages(eval_status);
CREATE INDEX IF NOT EXISTS idx_msg_chat ON messages(chat_id, msg_id);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_ids TEXT NOT NULL,        -- JSON list of ids from messages
    importance INTEGER NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',  -- pending / active / digest / acked / done
    sends INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER,                  -- when to send the next push
    created_at INTEGER NOT NULL,
    acked_at INTEGER,
    bot_msg_ids TEXT NOT NULL DEFAULT '[]',  -- bot messages with the button (to remove it after "Read")
    sheet_done INTEGER NOT NULL DEFAULT 0    -- status "seen" written to the sheet
);
CREATE INDEX IF NOT EXISTS idx_notif_state ON notifications(state, next_at);

-- Short chat feed as evaluation context where history can't be fetched
-- from the server (WhatsApp): incoming messages and what Gleb wrote from his phone.
CREATE TABLE IF NOT EXISTS chat_log (
    chat_key TEXT NOT NULL,
    ts INTEGER NOT NULL,
    who TEXT NOT NULL,                -- me / them
    text TEXT
);
CREATE INDEX IF NOT EXISTS idx_chatlog ON chat_log(chat_key, ts);

-- Gleb's replies (stage 6). The bot or the "Outbox" sheet puts the confirmed text here;
-- the process that owns the source sends it: Telegram by the collector (Telethon session),
-- mail by the mail collector (SMTP). The bot then shows the result.
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin TEXT NOT NULL,             -- bot / sheet
    sheet_id TEXT UNIQUE,             -- row id in the "Outbox" sheet (guards against sending twice)
    target_id TEXT NOT NULL,          -- messages.id we are replying to
    source TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,             -- draft / confirmed / sending / sent / error / cancelled
    result TEXT,
    preview TEXT,                     -- preview text in the bot
    bot_msg_id INTEGER,               -- bot message with the preview
    notified INTEGER NOT NULL DEFAULT 0,  -- result shown in the bot / written to the sheet
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, source);

-- Collector service warnings (alerts.py): the bot shows them as a "⚠️" line in the panel.
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    shown INTEGER NOT NULL DEFAULT 0,      -- panel already re-sent with sound
    dismissed INTEGER NOT NULL DEFAULT 0   -- "✓ Got it" pressed
);

-- Pending meetings (pending.py): what Gleb proposed or agreed to.
CREATE TABLE IF NOT EXISTS pending_meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_key TEXT NOT NULL,
    source TEXT NOT NULL,
    message_id TEXT NOT NULL,         -- messages row that was replied to
    who TEXT NOT NULL,
    kind TEXT NOT NULL,               -- lesson / interview / personal / other
    action TEXT NOT NULL DEFAULT 'new',   -- new / reschedule / cancel
    original TEXT,                    -- JSON {date, start}: original lesson time (move, cancel)
    topic TEXT,
    slots TEXT NOT NULL,              -- JSON [{start, end}] in Bangkok time
    slot TEXT,                        -- JSON {start, end}: agreed slot
    student_id TEXT,
    status TEXT NOT NULL,             -- proposed / agreed / scheduled / dropped
    agreed_by TEXT,                   -- me / them
    outbox_id INTEGER,
    event_id TEXT,
    note TEXT,
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_pending_chat ON pending_meetings(chat_key, status);

-- "Exchange" sheet with Daily Tracker (exchange.py): rows in both directions and their fate.
CREATE TABLE IF NOT EXISTS exchange (
    id TEXT PRIMARY KEY,              -- U-YYYYMMDD-NN (ours) or row id from DT
    created_at INTEGER NOT NULL,
    origin TEXT NOT NULL,             -- UI / DT
    type TEXT NOT NULL,               -- lesson_added / lesson_moved / lesson_cancelled / payment_claimed / payment_reminder
    student_id TEXT,
    who TEXT,
    summary TEXT,
    lesson_date TEXT,
    source_msg TEXT,                  -- row id in "Inbox"
    status TEXT NOT NULL,             -- new / taken / done / rejected
    result TEXT,
    processed_at INTEGER,
    synced INTEGER NOT NULL DEFAULT 0,    -- 0: change not yet written to the sheet
    draft TEXT,                       -- payment_reminder: reminder text
    chat_key TEXT,                    -- payment_reminder: where to send
    outbox_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_exchange_status ON exchange(origin, status);

-- "Contacts" sheet: whose chat this is (student, parent, other). One question per chat.
CREATE TABLE IF NOT EXISTS contacts (
    chat_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    address TEXT,
    name TEXT,
    student_id TEXT,
    role TEXT NOT NULL,               -- student / parent / other
    created_at INTEGER NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0
);
"""


# Columns added later (stage 2: mail)
MIGRATIONS = {
    "messages": {
        "chat_key": "TEXT",   # debounce/grouping key: tg:<chat_id>, gmail-main:<address>
        "kind": "TEXT",       # kind: personal / email / newsletter / promo
        "meta": "TEXT",       # JSON: subject, Message-ID, List-Unsubscribe, etc.
        "topic": "TEXT",      # topic in 4–6 words for the bot panel
        "category": "TEXT",   # study / work / students / personal / other (panel filters)
        "meeting": "TEXT",    # JSON {meeting, analysis}: meeting proposal and calendar check
    },
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, typ in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {typ}")
    conn.execute("UPDATE messages SET chat_key='tg:'||chat_id WHERE chat_key IS NULL AND source='telegram'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_msg_chatkey ON messages(chat_key, eval_status)")


def connect() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=30000")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


@contextmanager
def tx(conn: sqlite3.Connection):
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise


def kv_get(conn, k, default=None):
    r = conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
    return r["v"] if r else default


def kv_set(conn, k, v):
    conn.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def now() -> int:
    return int(time.time())


def loads(s, default=None):
    try:
        return json.loads(s) if s else default
    except ValueError:
        return default
