"""Application configuration."""

import os
import secrets
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# Hosted demo: fictional roster, no outbound mail, HTTP behind the platform proxy.
DEMO_MODE = True


def _dir_is_writable(folder: Path) -> bool:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        probe = folder / ".stt_write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _runtime_data_dir() -> Path:
    """Use the app folder when it is writable; otherwise fall back to /tmp.

    Hosted deploys often mount the source tree read-only, and SQLite cannot
    start unless the database file can be created.
    """
    configured = (os.environ.get("STT_DATA_DIR") or "").strip()
    candidates = []
    if configured:
        candidates.append(Path(configured))
    candidates.append(BASE_DIR)
    candidates.append(Path("/tmp/sdc-time-tracker"))
    for folder in candidates:
        if _dir_is_writable(folder):
            return folder
    return Path("/tmp")


DATA_DIR = _runtime_data_dir()

# Database — SQLite file in the writable data directory. Override with STT_DATABASE_PATH.
_db_path = Path(os.environ.get("STT_DATABASE_PATH", str(DATA_DIR / "sdc_time.db")))
DATABASE_PATH = _db_path if _db_path.is_absolute() else (DATA_DIR / _db_path)
DATABASE_URL = f"sqlite:///{DATABASE_PATH}"

# Session / Auth
# Prefer STT_SECRET_KEY. Otherwise create a key at runtime and persist it next
# to the SQLite database so shipped files never contain a reusable secret.
_SESSION_SECRET_PATH = DATABASE_PATH.parent / ".stt_session_secret"


def _load_or_create_secret_key() -> str:
    configured = (os.environ.get("STT_SECRET_KEY") or "").strip()
    if configured:
        return configured
    try:
        if _SESSION_SECRET_PATH.exists():
            stored = _SESSION_SECRET_PATH.read_text(encoding="utf-8").strip()
            if stored:
                return stored
        generated = secrets.token_urlsafe(48)
        _SESSION_SECRET_PATH.write_text(generated, encoding="utf-8")
        try:
            os.chmod(_SESSION_SECRET_PATH, 0o600)
        except OSError:
            pass
        return generated
    except OSError:
        return secrets.token_urlsafe(48)


SECRET_KEY = _load_or_create_secret_key()
SESSION_COOKIE_NAME = "stt_session"
SESSION_MAX_AGE = 8 * 60 * 60  # 8 hours

# Upload directory for doctor's notes
UPLOAD_DIR = DATA_DIR / "uploads"
try:
    UPLOAD_DIR.mkdir(exist_ok=True)
except OSError:
    pass

# Schedule rules
WEEKDAY_HOURS = {
    0: 9,  # Monday
    1: 9,  # Tuesday
    2: 9,  # Wednesday
    3: 9,  # Thursday
    4: 4,  # Friday
    5: 0,  # Saturday
    6: 0,  # Sunday
}

# Past-day entry: only allow strictly prior workdays within this lookback window
PAST_DAY_MAX_LOOKBACK_DAYS = 14

# FOSC leave entitlements (defaults; overridable per employee).
# Stated in work days. The bank is hours: one work day of entitlement is the
# weekly average (9+9+9+9+4) / 5 = 8h. A day actually taken charges that
# weekday's target (9h Mon–Thu, 4h Friday). Partial PTO charges the hours entered.
DEFAULT_VACATION_DAYS_PER_YEAR = 22.0
DEFAULT_SICK_DAYS_PER_YEAR = 15.0
LEAVE_HOURS_PER_WORK_DAY = 8.0

# BEOD (Break at End of Day): minimum real work hours before the paid lunch credit
BEOD_MINIMUM_HOURS = 5.0

# Application info
APP_NAME = "SDC Time Tracker"
APP_VERSION = "1.2.0-demo"

# SMTP is fully disabled on this demo branch, even if SMTP_* env vars are set.
SMTP_HOST = ""
SMTP_PORT = 587
SMTP_USER = ""
SMTP_PASSWORD = ""
SMTP_FROM = "noreply@example.invalid"
SMTP_USE_TLS = False
EMAIL_ENABLED = False

# Inbox read stays off with SMTP.
IMAP_HOST = ""
IMAP_PORT = 993
IMAP_ENABLED = False

# Bind address for hosted / local HTTP. Grok Build injects PORT.
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8888"))
