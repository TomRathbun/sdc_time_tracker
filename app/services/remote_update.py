"""A manager can ask the box to git pull. The start script does the pull."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from html import escape

from app.config import BASE_DIR, EMAIL_ENABLED
from app.models import Role

logger = logging.getLogger(__name__)

REQUEST_PATH = BASE_DIR / "update.request"
RESULT_PATH = BASE_DIR / "update.result"


def request_remote_update(employee) -> str | None:
    """Ask the watcher to pull. Returns an error, or None when the flag is written."""
    if employee.role != Role.manager:
        return "Only a manager can update the tracker."
    if not (employee.email or "").strip():
        return "Your user has no email address, so the result cannot be sent."
    if REQUEST_PATH.exists():
        return "An update is already waiting. It should start within a minute."
    payload = {
        "email": employee.email.strip(),
        "name": employee.name,
        "requested_at": datetime.now().isoformat(timespec="seconds"),
    }
    REQUEST_PATH.write_text(json.dumps(payload), encoding="utf-8")
    return None


def deliver_update_result() -> bool:
    """Email the manager who asked, once the watcher has written a result."""
    if not RESULT_PATH.exists() or not EMAIL_ENABLED:
        return False
    try:
        data = json.loads(RESULT_PATH.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        logger.exception("Could not read update result")
        return False
    email = (data.get("email") or "").strip()
    if "@" not in email:
        return False
    from app.database import SessionLocal
    from app.models import Employee
    from app.services.email import _send_email
    from app.services.email_layout import render_email

    db = SessionLocal()
    try:
        person = (
            db.query(Employee)
            .filter(
                Employee.is_active == True,  # noqa: E712
                Employee.role == Role.manager,
            )
            .all()
        )
    finally:
        db.close()
    match = next((row for row in person if (row.email or "").strip().lower() == email.lower()), None)
    if match is None:
        try:
            RESULT_PATH.unlink(missing_ok=True)
        except OSError:
            pass
        return False
    ok = bool(data.get("ok"))
    title = "Tracker updated" if ok else "Tracker update failed"
    output = (data.get("output") or "").strip() or "No output."
    if len(output) > 4000:
        output = output[:4000] + "…"
    html = render_email(
        title,
        "<pre style=\"margin:0;white-space:pre-wrap;font-size:13px;color:#e2e8f0;\">"
        f"{escape(output)}</pre>",
        kicker=match.name,
    )
    sent = _send_email(email, title, html, f"{title}\n\n{output}")
    if sent:
        try:
            RESULT_PATH.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not remove update result")
    return sent
