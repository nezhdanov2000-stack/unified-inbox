"""Локальная SQLite: очередь сообщений, оценки, уведомления, состояние сборщика.

Таблица в Google — зеркало для людей; источник правды для повторов здесь.
Оба процесса (сборщик и бот) работают с одной БД в режиме WAL.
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
    text TEXT,                        -- полный текст (в таблицу идёт обрезанный)
    ts INTEGER NOT NULL,              -- unix time
    media_kind TEXT,                  -- photo / voice / video / audio / document / sticker / ...
    media_path TEXT,
    media_text TEXT,                  -- расшифровка голосового/видео, название трека и т.п.
    frames TEXT,                      -- JSON-список путей к кадрам видео
    eval_status TEXT NOT NULL DEFAULT 'не оценено',  -- не оценено / оценено
    eval_attempts INTEGER NOT NULL DEFAULT 0,
    importance INTEGER,
    summary TEXT,
    reason TEXT,
    lesson TEXT,
    draft TEXT,
    status TEXT NOT NULL DEFAULT 'новое',
    sheet_synced INTEGER NOT NULL DEFAULT 0,
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_msg_eval ON messages(eval_status);
CREATE INDEX IF NOT EXISTS idx_msg_chat ON messages(chat_id, msg_id);

CREATE TABLE IF NOT EXISTS notifications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    message_ids TEXT NOT NULL,        -- JSON-список id из messages
    importance INTEGER NOT NULL,
    body TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending',  -- pending / active / digest / acked / done
    sends INTEGER NOT NULL DEFAULT 0,
    next_at INTEGER,                  -- когда слать следующий пуш
    created_at INTEGER NOT NULL,
    acked_at INTEGER,
    bot_msg_ids TEXT NOT NULL DEFAULT '[]',  -- сообщения бота с кнопкой (чтобы убрать кнопку после «Прочитал»)
    sheet_done INTEGER NOT NULL DEFAULT 0    -- статус «увидено» записан в таблицу
);
CREATE INDEX IF NOT EXISTS idx_notif_state ON notifications(state, next_at);

-- Короткая лента переписки для контекста оценки там, где историю нельзя
-- запросить у сервера (WhatsApp): входящие и то, что Глеб написал с телефона.
CREATE TABLE IF NOT EXISTS chat_log (
    chat_key TEXT NOT NULL,
    ts INTEGER NOT NULL,
    who TEXT NOT NULL,                -- me / them
    text TEXT
);
CREATE INDEX IF NOT EXISTS idx_chatlog ON chat_log(chat_key, ts);

-- Ответы Глеба (этап 6). Бот или лист «Исходящие» кладут сюда подтверждённый текст,
-- отправляет процесс, которому принадлежит источник: Telegram — сборщик (сессия Telethon),
-- почта — сборщик почты (SMTP). Бот потом показывает итог.
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    origin TEXT NOT NULL,             -- bot / sheet
    sheet_id TEXT UNIQUE,             -- id строки листа «Исходящие» (защита от повторной отправки)
    target_id TEXT NOT NULL,          -- messages.id, на что отвечаем
    source TEXT NOT NULL,
    text TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL,             -- draft / confirmed / sending / sent / error / cancelled
    result TEXT,
    preview TEXT,                     -- текст предпросмотра в боте
    bot_msg_id INTEGER,               -- сообщение бота с предпросмотром
    notified INTEGER NOT NULL DEFAULT 0,  -- итог показан в боте / записан в лист
    created_at INTEGER NOT NULL,
    updated_at INTEGER NOT NULL,
    sent_at INTEGER
);
CREATE INDEX IF NOT EXISTS idx_outbox_status ON outbox(status, source);

-- Служебные предупреждения сборщиков (alerts.py): бот показывает их строкой «⚠️» в панели.
CREATE TABLE IF NOT EXISTS alerts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    text TEXT NOT NULL,
    created_at INTEGER NOT NULL,
    shown INTEGER NOT NULL DEFAULT 0,      -- панель уже переслана со звуком
    dismissed INTEGER NOT NULL DEFAULT 0   -- нажато «✓ Понял»
);

-- Ожидающие встречи (pending.py): что Глеб предложил или на что согласился.
CREATE TABLE IF NOT EXISTS pending_meetings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_key TEXT NOT NULL,
    source TEXT NOT NULL,
    message_id TEXT NOT NULL,         -- строка messages, на которую отвечали
    who TEXT NOT NULL,
    kind TEXT NOT NULL,               -- lesson / interview / personal / other
    action TEXT NOT NULL DEFAULT 'new',   -- new / reschedule / cancel
    original TEXT,                    -- JSON {date, start}: исходное время урока (перенос, отмена)
    topic TEXT,
    slots TEXT NOT NULL,              -- JSON [{start, end}] по Бангкоку
    slot TEXT,                        -- JSON {start, end}: согласованный слот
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

-- Лист «Обмен» с Daily Tracker (exchange.py): строки в обе стороны и их судьба.
CREATE TABLE IF NOT EXISTS exchange (
    id TEXT PRIMARY KEY,              -- U-YYYYMMDD-NN (наши) или id строки от DT
    created_at INTEGER NOT NULL,
    origin TEXT NOT NULL,             -- UI / DT
    type TEXT NOT NULL,               -- lesson_added / lesson_moved / lesson_cancelled / payment_claimed / payment_reminder
    student_id TEXT,
    who TEXT,
    summary TEXT,
    lesson_date TEXT,
    source_msg TEXT,                  -- id строки «Входящих»
    status TEXT NOT NULL,             -- new / taken / done / rejected
    result TEXT,
    processed_at INTEGER,
    synced INTEGER NOT NULL DEFAULT 0,    -- 0: изменение ещё не записано в лист
    draft TEXT,                       -- payment_reminder: текст напоминания
    chat_key TEXT,                    -- payment_reminder: куда отправлять
    outbox_id INTEGER
);
CREATE INDEX IF NOT EXISTS idx_exchange_status ON exchange(origin, status);

-- Лист «Контакты»: чей это чат (ученик, родитель, другое). Один вопрос на чат.
CREATE TABLE IF NOT EXISTS contacts (
    chat_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    address TEXT,
    name TEXT,
    student_id TEXT,
    role TEXT NOT NULL,               -- ученик / родитель / другое
    created_at INTEGER NOT NULL,
    synced INTEGER NOT NULL DEFAULT 0
);
"""


# Колонки, добавленные позже (этап 2: почта)
MIGRATIONS = {
    "messages": {
        "chat_key": "TEXT",   # ключ debounce/группировки: tg:<chat_id>, gmail-main:<адрес>
        "kind": "TEXT",       # тип: личное / письмо / рассылка / промо
        "meta": "TEXT",       # JSON: тема, Message-ID, List-Unsubscribe и т.п.
        "topic": "TEXT",      # тема в 4–6 словах для панели бота
        "category": "TEXT",   # учёба / работа / ученики / личное / прочее (фильтры панели)
        "meeting": "TEXT",    # JSON {meeting, analysis}: предложение встретиться и сверка с календарём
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
