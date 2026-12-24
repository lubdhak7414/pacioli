"""Central configuration — all hardcoded values live here, overridable via env vars."""

import os
from pathlib import Path

from dotenv import load_dotenv

_ROOT = Path(__file__).resolve().parent
load_dotenv(_ROOT / ".env")  # real environment variables take precedence

LEDGER_PATH = os.getenv("LEDGER_PATH", "data/ledger.xlsx")
# Kept outside data/, so mounting an empty volume there does not hide it.
_BUNDLED_TEMPLATE = str(_ROOT / "templates" / "ledger.template.xlsx")
LEDGER_TEMPLATE_PATH = os.getenv("LEDGER_TEMPLATE_PATH") or _BUNDLED_TEMPLATE
if not os.path.exists(LEDGER_TEMPLATE_PATH):  # e.g. the old default in a .env
    LEDGER_TEMPLATE_PATH = _BUNDLED_TEMPLATE
DB_PATH = os.getenv("DB_PATH", "data/accountant.db")
AI_MODEL = os.getenv("AI_MODEL", "gemini-3.1-flash-lite")
AI_TEMPERATURE = float(os.getenv("AI_TEMPERATURE", "0.2"))
MAX_RETRIES = int(os.getenv("MAX_RETRIES", "2"))
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")
TAX_RATE = float(os.getenv("TAX_RATE", "0.0"))
# 0 means the current year.
FISCAL_YEAR = int(os.getenv("FISCAL_YEAR") or 0)
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
# Host names (besides localhost and IP addresses) accepted without APP_PASSWORD.
ALLOWED_HOSTS = {
    h.strip().lower() for h in os.getenv("ALLOWED_HOSTS", "").split(",") if h.strip()
}
AI_TIMEOUT = int(os.getenv("AI_TIMEOUT", "45"))
MAX_INPUT_LENGTH = int(os.getenv("MAX_INPUT_LENGTH", "500"))
CHAT_RATE_LIMIT = os.getenv("CHAT_RATE_LIMIT", "10/minute")
PROPOSAL_TIMEOUT_MINUTES = int(os.getenv("PROPOSAL_TIMEOUT_MINUTES", "15"))
BACKUP_INTERVAL_HOURS = int(os.getenv("BACKUP_INTERVAL_HOURS", "24"))
BACKUP_MAX_COUNT = int(os.getenv("BACKUP_MAX_COUNT", "30"))
DEFAULT_CURRENCY = os.getenv("DEFAULT_CURRENCY", "USD")
REMINDER_CHECK_HOURS = int(os.getenv("REMINDER_CHECK_HOURS", "12"))

# Category → default tax tag for auto-tagging
TAX_CATEGORY_DEFAULTS = {
    "Food & Dining": "deductible",
    "Transportation": "deductible",
    "Housing": "deductible",
    "Utilities": "deductible",
    "Health": "deductible",
    "Education": "deductible",
    "Personal Care": "deductible",
    "Entertainment": "personal",
    "Shopping": "personal",
    "Income": "non-deductible",
    "Transfer": "non-deductible",
    "Gifts": "personal",
}
