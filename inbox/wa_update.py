"""Keep Baileys fresh: old versions differ more from the real client.

  --check  (default, weekly from inbox-wa-update.timer): compare the
           installed version with the latest on npm; if a new one is out, message
           Gleb in the bot once.
  --apply  install baileys@latest in wa/ (package.json and package-lock.json
           get updated). Then restart the service by hand:
           systemctl --user restart inbox-whatsapp
           Per CLAUDE.md, test a new version on the second number first.

Run: .venv/bin/python -m inbox.wa_update [--check | --apply]
"""
import argparse
import asyncio
import json
import logging
import shutil
import subprocess
import sys

from . import config, db
from .alerts import alert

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
        raise RuntimeError("npm not found in PATH")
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
    log.info("Baileys: installed %s, latest %s", cur or "—", new)
    if args.apply:
        if cur == new:
            print("Already the latest version.")
            return 0
        r = subprocess.run([npm(), "install", "--no-audit", "--no-fund", f"baileys@{new}"], cwd=WA_DIR)
        if r.returncode != 0:
            return r.returncode
        print(f"Baileys {cur} → {installed()}. Restart the service: systemctl --user restart inbox-whatsapp")
        print("Remember to commit wa/package.json and wa/package-lock.json.")
        return 0

    if cur and cur != new:
        conn = db.connect()
        if db.kv_get(conn, "wa_update_notified") != new:
            asyncio.run(alert(
                f"⬆️ Baileys {new} is out (installed: {cur}).\n"
                "Update: .venv/bin/python -m inbox.wa_update --apply, "
                "then systemctl --user restart inbox-whatsapp.\n"
                "Project rules: test a new version on the second number first."))
            db.kv_set(conn, "wa_update_notified", new)
    return 0


if __name__ == "__main__":
    sys.exit(main())
