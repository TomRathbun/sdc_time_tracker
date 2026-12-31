"""A manager can ask the box to git pull. The tracker pulls and mails the result."""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import threading
from datetime import datetime
from html import escape
from pathlib import Path

from app.config import BASE_DIR, EMAIL_ENABLED
from app.models import Role

logger = logging.getLogger(__name__)

REQUEST_PATH = BASE_DIR / "update.request"
INFLIGHT_PATH = BASE_DIR / "update.inflight"
RESULT_PATH = BASE_DIR / "update.result"
WATCHER_PATH = BASE_DIR / "update.watcher"
RESTART_PATH = BASE_DIR / "update.restart"

_LOCK = threading.Lock()


def request_remote_update(employee) -> str | None:
    """Ask for a pull. Returns an error, or None when the flag is written."""
    if employee.role != Role.manager:
        return "Only a manager can update the tracker."
    if not (employee.email or "").strip():
        return "Your user has no email address, so the result cannot be sent."
    if REQUEST_PATH.exists() or INFLIGHT_PATH.exists():
        return "An update is already running. You should get a result email within a few minutes."
    payload = {
        "email": employee.email.strip(),
        "name": employee.name,
        "requested_at": datetime.now().isoformat(timespec="seconds"),
    }
    REQUEST_PATH.write_text(json.dumps(payload), encoding="utf-8")
    return None


def _git_exe() -> str | None:
    found = shutil.which("git")
    if found:
        return found
    for candidate in (
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return None


def _run(args: list[str], timeout: int) -> tuple[int, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GCM_INTERACTIVE"] = "Never"
    try:
        proc = subprocess.run(
            args,
            cwd=BASE_DIR,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired as exc:
        out = (exc.stdout or "") if isinstance(exc.stdout, str) else ""
        err = (exc.stderr or "") if isinstance(exc.stderr, str) else ""
        return 1, f"Timed out after {timeout}s.\n{out}\n{err}".strip()
    except OSError as exc:
        return 1, str(exc)
    output = f"{proc.stdout or ''}{proc.stderr or ''}".strip()
    return proc.returncode, output


def _read_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        logger.exception("Could not read %s", path.name)
        return None
    return data if isinstance(data, dict) else None


def _send_result(data: dict) -> bool:
    if not EMAIL_ENABLED:
        print("Update: mail is off, so the result email was not sent.")
        return False
    email = (data.get("email") or "").strip()
    if "@" not in email:
        print("Update: no manager address on the request, so the result email was not sent.")
        return False
    from app.database import SessionLocal
    from app.models import Employee
    from app.services.email import _send_email
    from app.services.email_layout import render_email

    db = SessionLocal()
    try:
        people = (
            db.query(Employee)
            .filter(
                Employee.is_active == True,  # noqa: E712
                Employee.role == Role.manager,
            )
            .all()
        )
    finally:
        db.close()
    match = next((row for row in people if (row.email or "").strip().lower() == email.lower()), None)
    if match is None:
        print(f"Update: {email} is not an active manager, so the result email was not sent.")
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
    print(f"Update: result email sent to {email}." if sent else f"Update: result email to {email} failed.")
    return sent


def deliver_update_result() -> bool:
    """Email a result the pull already wrote. False when there is nothing to send."""
    if not RESULT_PATH.exists():
        return False
    data = _read_json(RESULT_PATH)
    if data is None:
        return False
    if not _send_result(data):
        return False
    try:
        RESULT_PATH.unlink(missing_ok=True)
    except OSError:
        logger.exception("Could not remove update result")
    return True


def _write_result(email: str, name: str, ok: bool, output: str) -> None:
    RESULT_PATH.write_text(
        json.dumps({"email": email, "name": name, "ok": ok, "output": output}),
        encoding="utf-8",
    )


def _pull(email: str, name: str) -> bool:
    """Pull. Returns True when the process should restart."""
    git = _git_exe()
    if git is None:
        _write_result(email, name, False, "git was not found, so the tracker was not updated.")
        return False
    code, before = _run([git, "rev-parse", "HEAD"], 30)
    if code != 0:
        _write_result(email, name, False, f"git could not read this folder.\n{before}")
        return False
    code, pull = _run([git, "pull"], 180)
    if code != 0:
        _write_result(email, name, False, f"git pull failed. The tracker was left running.\n{pull}")
        return False
    code, after = _run([git, "rev-parse", "HEAD"], 30)
    after = after if code == 0 else before
    if before.strip() == after.strip():
        _write_result(email, name, True, f"Already up to date. Nothing was restarted.\n{pull}")
        return False
    code, sync = _run(["uv", "sync"], 180)
    note = f"Updated {before.strip()} to {after.strip()}.\n{pull}\n{sync}"
    if code != 0:
        _write_result(email, name, False, f"Code updated but uv sync failed. The site will still restart.\n{note}")
    else:
        _write_result(email, name, True, note)
    return True


def _watcher_alive() -> bool:
    if not WATCHER_PATH.exists():
        return False
    try:
        pid = int(WATCHER_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes
        handle = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return False
        ctypes.windll.kernel32.CloseHandle(handle)
        return True
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


def _restart_process() -> None:
    RESTART_PATH.write_text("1", encoding="utf-8")
    if _watcher_alive():
        os._exit(0)
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        subprocess.Popen(
            [
                "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                "-File", str(BASE_DIR / "start-sdc.ps1"),
            ],
            cwd=BASE_DIR,
            creationflags=flags,
            close_fds=True,
        )
    else:
        subprocess.Popen(
            ["uv", "run", "python", "run.py", "--no-ssl"],
            cwd=BASE_DIR,
            start_new_session=True,
        )
    os._exit(0)


def process_update_request() -> None:
    """Pull if a manager asked, then email the result. Restart only when code changed."""
    if not _LOCK.acquire(blocking=False):
        return
    try:
        if RESULT_PATH.exists():
            deliver_update_result()
            return
        if REQUEST_PATH.exists() and not INFLIGHT_PATH.exists():
            try:
                REQUEST_PATH.replace(INFLIGHT_PATH)
            except OSError:
                logger.exception("Could not start the update")
                return
        if not INFLIGHT_PATH.exists():
            return
        data = _read_json(INFLIGHT_PATH) or {}
        email = (data.get("email") or "").strip()
        name = (data.get("name") or "").strip()
        restart = False
        try:
            print("Update: pulling.")
            restart = _pull(email, name)
        except Exception:
            logger.exception("Update failed")
            _write_result(email, name, False, "The update stopped before it finished.")
        try:
            INFLIGHT_PATH.unlink(missing_ok=True)
        except OSError:
            logger.exception("Could not remove inflight update")
        deliver_update_result()
        if restart:
            print("Update: restarting.")
            _restart_process()
    finally:
        _LOCK.release()
