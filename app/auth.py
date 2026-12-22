"""PIN authentication and session management."""

from datetime import datetime
from threading import Lock
from time import time
from typing import Optional

from fastapi import Request, HTTPException
from fastapi.responses import RedirectResponse
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from passlib.hash import pbkdf2_sha256
from sqlalchemy.orm import Session

from app.config import SECRET_KEY, SESSION_COOKIE_NAME, SESSION_MAX_AGE
from app.models import Employee


serializer = URLSafeTimedSerializer(SECRET_KEY)

# Four-digit PINs are easy to guess, so failed checks lock that account briefly.
PIN_MAX_FAILURES = 5
PIN_LOCK_SECONDS = 15 * 60
_pin_failures: dict[int, list[float]] = {}
_pin_lock = Lock()
PIN_LOCKED_MESSAGE = "Too many PIN attempts. Try again later."
PIN_INVALID_MESSAGE = "Invalid PIN."


def is_valid_pin(pin: str) -> bool:
    """PINs are exactly four digits."""
    return bool(pin) and pin.isdigit() and len(pin) == 4


def hash_pin(pin: str) -> str:
    """Hash a PIN for storage."""
    return pbkdf2_sha256.hash(pin)


def verify_pin(pin: str, pin_hash: str) -> bool:
    """Verify a PIN against its hash."""
    return pbkdf2_sha256.verify(pin, pin_hash)


def _prune_pin_failures(employee_id: int, now: float) -> list[float]:
    stamps = [stamp for stamp in _pin_failures.get(employee_id, []) if now - stamp < PIN_LOCK_SECONDS]
    if stamps:
        _pin_failures[employee_id] = stamps
    else:
        _pin_failures.pop(employee_id, None)
    return stamps


def pin_is_locked(employee_id: int) -> bool:
    """True when this account has too many recent failed PIN checks."""
    now = time()
    with _pin_lock:
        return len(_prune_pin_failures(employee_id, now)) >= PIN_MAX_FAILURES


def check_pin_attempt(employee: Optional[Employee], pin: str) -> Optional[str]:
    """Validate a PIN for one employee.

    Returns None on success, otherwise a short error message. Failed checks
    count toward a temporary lock on that account.
    """
    if employee is None:
        return PIN_INVALID_MESSAGE
    if pin_is_locked(employee.id):
        return PIN_LOCKED_MESSAGE
    if not verify_pin(pin, employee.pin_hash):
        now = time()
        with _pin_lock:
            stamps = _prune_pin_failures(employee.id, now)
            stamps.append(now)
            _pin_failures[employee.id] = stamps
            locked = len(stamps) >= PIN_MAX_FAILURES
        return PIN_LOCKED_MESSAGE if locked else PIN_INVALID_MESSAGE
    with _pin_lock:
        _pin_failures.pop(employee.id, None)
    return None


def create_session_token(employee_id: int) -> str:
    """Create a signed session token."""
    return serializer.dumps({"employee_id": employee_id})


def decode_session_token(token: str) -> Optional[dict]:
    """Decode and validate a session token."""
    try:
        return serializer.loads(token, max_age=SESSION_MAX_AGE)
    except (BadSignature, SignatureExpired):
        return None


def get_current_employee(request: Request, db: Session) -> Optional[Employee]:
    """Get the currently authenticated employee from session cookie."""
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None

    data = decode_session_token(token)
    if not data:
        return None

    employee = db.query(Employee).filter(
        Employee.id == data["employee_id"],
        Employee.is_active == True
    ).first()

    # Enforce PIN reset if required. Never hijack the kiosk login/PIN pages —
    # extra tabs need to keep taking PINs for other people.
    path = request.url.path or ""
    if (
        employee
        and employee.pin_needs_reset
        and path not in ("/reset-pin", "/logout", "/use-cases")
        and path != "/login"
        and not path.startswith("/login/")
    ):
        raise HTTPException(status_code=303, headers={"Location": "/reset-pin"})

    return employee


def require_auth(request: Request, db: Session) -> Employee:
    """Require authentication; redirect to login if not authenticated."""
    employee = get_current_employee(request, db)
    if not employee:
        raise HTTPException(status_code=303, headers={"Location": "/login"})
    return employee


def require_role(employee: Employee, *roles):
    """Require the employee to have one of the specified roles."""
    if employee.role not in roles:
        raise HTTPException(status_code=403, detail="Insufficient permissions")
    return employee
