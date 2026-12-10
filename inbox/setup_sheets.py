"""Создаёт или проверяет листы «Входящие», «Исходящие», «Обмен», «Контакты».

Запуск: .venv/bin/python -m inbox.setup_sheets
"""
import sys

from .sheets import Sheets


def main() -> int:
    try:
        s = Sheets()
    except Exception as e:
        print(f"Не удалось открыть таблицу: {type(e).__name__}: {e}")
        print("Проверьте SPREADSHEET_ID в .env, файл ключа и что таблица расшарена на сервисный аккаунт (Редактор).")
        return 1
    print(f"Таблица: {s.sh.title}")
    print(f"Сервисный аккаунт: {s.service_email}")
    for line in s.ensure_schema():
        print(" -", line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
