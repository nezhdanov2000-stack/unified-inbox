"""Ночная чистка (systemd-таймер, 3:00).

Удаляет из листа «Входящие» строки со статусом «увидено» или «отвечено»,
которые старше KEEP_DAYS (7) дней, вместе с их файлами в data/media/
и записями в локальной БД. Строки с любым другим статусом
(новое, прочитано, пусто) не трогает.

Статус берётся из таблицы: Глеб может сам поставить там «отвечено».

Другие листы («Исходящие», «Обмен», «Контакты») и таблицы exchange / contacts /
pending_meetings в базе чистка не трогает: работает только с листом «Входящие».

Запуск: .venv/bin/python -m inbox.cleanup [--dry-run] [--days N]
"""
import argparse
import json
import logging
import sys
import time
from datetime import datetime
from pathlib import Path

from . import config, db
from .sheets import INBOX, INBOX_FIELDS, Sheets, with_retry

log = logging.getLogger("cleanup")

DONE_STATUSES = {"увидено", "отвечено", "в корзине"}
TIME_FMT = "%Y-%m-%d %H:%M:%S"


def _parse_time(s: str) -> float | None:
    try:
        return datetime.strptime(s.strip(), TIME_FMT).timestamp()
    except (ValueError, AttributeError):
        return None


def _media_files(row: dict | None, sheet_media: str) -> list[Path]:
    """Файлы сообщения: само медиа и кадры видео. Только внутри data/media/."""
    raw = []
    if row:
        raw.append(row["media_path"])
        raw += db.loads(row["frames"], []) or []
    raw.append(sheet_media)
    media_root = config.MEDIA_DIR.resolve()
    out = []
    for p in raw:
        if not p:
            continue
        path = Path(p)
        if not path.is_absolute():
            path = config.ROOT / path
        path = path.resolve()
        if path.is_relative_to(media_root) and path != media_root and path not in out:
            out.append(path)
    return out


def _row_ranges(rows: list[int]) -> list[tuple[int, int]]:
    """Номера строк (1-based) -> непрерывные диапазоны, снизу вверх."""
    ranges = []
    for r in sorted(rows):
        if ranges and r == ranges[-1][1] + 1:
            ranges[-1][1] = r
        else:
            ranges.append([r, r])
    return [tuple(x) for x in reversed(ranges)]


def run(days: int, dry_run: bool) -> int:
    cutoff = time.time() - days * 86400
    conn = db.connect()
    sheets = Sheets()
    ws = sheets.ws(INBOX)
    if ws.title != INBOX:  # защита: «Обмен» и «Контакты» чистка не трогает никогда
        raise RuntimeError(f"чистка ждёт лист «{INBOX}», а открыт «{ws.title}»")

    values = with_retry(ws.get_all_values)
    if not values:
        log.info("Лист «%s» пуст", INBOX)
        return 0
    hdr = values[0]
    try:
        c_id = hdr.index(INBOX_FIELDS["id"])
        c_status = hdr.index(INBOX_FIELDS["status"])
        c_time = hdr.index(INBOX_FIELDS["time"])
    except ValueError as e:
        log.error("В листе «%s» нет нужной колонки: %s", INBOX, e)
        return 1
    c_media = hdr.index(INBOX_FIELDS["media"]) if INBOX_FIELDS["media"] in hdr else None

    def cell(line, i):
        return line[i].strip() if i is not None and i < len(line) else ""

    # 1) строки таблицы
    targets: dict[int, str] = {}       # номер строки -> id
    files: list[Path] = []
    ids: list[str] = []
    for n, line in enumerate(values[1:], start=2):
        mid = cell(line, c_id)
        if not mid or cell(line, c_status) not in DONE_STATUSES:
            continue
        ts = _parse_time(cell(line, c_time))
        row = conn.execute("SELECT * FROM messages WHERE id=?", (mid,)).fetchone()
        if ts is None and row:
            ts = row["ts"]
        if ts is None or ts >= cutoff:
            continue
        targets[n] = mid
        ids.append(mid)
        files += _media_files(row, cell(line, c_media))

    # 2) записи только в БД (в таблицу не попали или уже удалены оттуда руками)
    in_sheet = {cell(line, c_id) for line in values[1:]}
    for row in conn.execute(
        f"SELECT * FROM messages WHERE status IN ({','.join('?' * len(DONE_STATUSES))}) AND ts < ?",
        (*DONE_STATUSES, cutoff),
    ):
        if row["id"] not in in_sheet and row["id"] not in ids:
            ids.append(row["id"])
            files += _media_files(row, "")

    files = list(dict.fromkeys(f for f in files if f.exists()))
    log.info("К удалению: %d строк в таблице, %d записей в БД, %d файлов (старше %d дн.)%s",
             len(targets), len(ids), len(files), days, " — пробный прогон" if dry_run else "")
    for n, mid in sorted(targets.items()):
        log.info("  строка %d: %s", n, mid)
    if dry_run or not ids:
        return 0

    # 3) удаление строк: сначала убеждаемся, что таблицу не пересортировали
    if targets:
        col = with_retry(ws.col_values, c_id + 1)
        moved = [n for n, mid in targets.items() if n > len(col) or col[n - 1] != mid]
        if moved:
            log.error("Строки сдвинулись с момента чтения (%d шт.), ничего не удаляю — повторю завтра", len(moved))
            return 1
        requests = [
            {"deleteDimension": {"range": {"sheetId": ws.id, "dimension": "ROWS",
                                           "startIndex": a - 1, "endIndex": b}}}
            for a, b in _row_ranges(list(targets))
        ]
        with_retry(sheets.sh.batch_update, {"requests": requests})
        log.info("Удалено строк из «%s»: %d", INBOX, len(targets))

    # 4) файлы
    removed = 0
    for f in files:
        try:
            f.unlink()
            removed += 1
        except OSError as e:
            log.warning("Не удалился %s: %s", f, e)
    for d in sorted(config.MEDIA_DIR.iterdir() if config.MEDIA_DIR.exists() else [], reverse=True):
        if d.is_dir() and not any(d.iterdir()):
            d.rmdir()
    log.info("Удалено файлов: %d", removed)

    # 5) локальная БД
    with db.tx(conn):
        for mid in ids:
            conn.execute("DELETE FROM messages WHERE id=?", (mid,))
        # уведомления, все сообщения которых удалены и которые уже закрыты
        for n in conn.execute("SELECT id, message_ids FROM notifications WHERE state IN ('acked','done')").fetchall():
            if set(db.loads(n["message_ids"], [])) <= set(ids):
                conn.execute("DELETE FROM notifications WHERE id=?", (n["id"],))
    log.info("Удалено записей из БД: %d", len(ids))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="только показать, что будет удалено")
    ap.add_argument("--days", type=int, default=int(getattr(config, "KEEP_DAYS", 7)))
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")
    try:
        return run(args.days, args.dry_run)
    except Exception:
        log.exception("Чистка упала")
        return 1


if __name__ == "__main__":
    sys.exit(main())
