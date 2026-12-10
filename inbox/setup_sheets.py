"""Creates or checks the sheets "Inbox", "Outbox", "Exchange", "Contacts".

Run: .venv/bin/python -m inbox.setup_sheets
"""
import sys

from .sheets import Sheets


def main() -> int:
    try:
        s = Sheets()
    except Exception as e:
        print(f"Could not open the spreadsheet: {type(e).__name__}: {e}")
        print("Check SPREADSHEET_ID in .env, the key file, and that the spreadsheet is shared with the service account (Editor).")
        return 1
    print(f"Spreadsheet: {s.sh.title}")
    print(f"Service account: {s.service_email}")
    for line in s.ensure_schema():
        print(" -", line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
