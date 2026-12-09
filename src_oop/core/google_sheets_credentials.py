"""Штатный источник учётных данных проекта для Google Sheets."""

from pathlib import Path

DEFAULT_GOOGLE_SHEETS_CREDENTIALS = Path(__file__).resolve().parents[2] / "creds" / "creds.json"
