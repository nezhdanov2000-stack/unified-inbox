"""Свежесть Baileys: устаревшие версии сильнее отличаются от настоящего клиента.

  --check  (по умолчанию, раз в неделю из inbox-wa-update.timer): сравнить
           установленную версию с последней в npm; если вышла новая — один раз
           написать Глебу в бот.
  --apply  поставить baileys@latest в wa/ (package.json и package-lock.json
           обновятся). Службу после этого перезапустить руками:
           systemctl --user restart inbox-whatsapp
           По CLAUDE.md новую версию сначала проверить на втором номере.

Запуск: .venv/bin/python -m inbox.wa_update [--check | --apply]
"""
import argparse
import asyncio
import json
import logging
import shutil
import subprocess
import sys

from . import config, db
from .wa_collector import alert

log = logging.getLogger("wa_update")
WA_DIR = config.ROOT / "wa"


def installed() -> str:
    try:
        return json.loads((WA_DIR / "node_modules" / "baileys" / "package.json").read_text())["version"]
    except (OSError, ValueError, KeyError):
        return ""


def npm() -> str:
    exe = shutil.which("npm")
    if not exe:
        raise RuntimeError("npm не найден в PATH")
    return exe


def latest() -> str:
    r = subprocess.run([npm(), "view", "baileys", "version"], capture_output=True, text=True, timeout=120, cwd=WA_DIR)
    if r.returncode != 0:
        raise RuntimeError(f"npm view: {r.stderr.strip()[-200:]}")
    return r.stdout.strip()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--check", action="store_true")
    g.add_argument("--apply", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, stream=sys.stdout, format="%(levelname)s %(name)s: %(message)s")

    cur, new = installed(), latest()
    log.info("Baileys: установлена %s, последняя %s", cur or "—", new)
    if args.apply:
        if cur == new:
            print("Уже последняя версия.")
            return 0
        r = subprocess.run([npm(), "install", "--no-audit", "--no-fund", f"baileys@{new}"], cwd=WA_DIR)
        if r.returncode != 0:
            return r.returncode
        print(f"Baileys {cur} → {installed()}. Перезапустите службу: systemctl --user restart inbox-whatsapp")
        print("Не забудьте закоммитить wa/package.json и wa/package-lock.json.")
        return 0

    if cur and cur != new:
        conn = db.connect()
        if db.kv_get(conn, "wa_update_notified") != new:
            asyncio.run(alert(
                f"⬆️ Вышла Baileys {new} (стоит {cur}).\n"
                "Обновить: .venv/bin/python -m inbox.wa_update --apply, "
                "затем systemctl --user restart inbox-whatsapp.\n"
                "По правилам проекта новую версию сначала проверить на втором номере."))
            db.kv_set(conn, "wa_update_notified", new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
