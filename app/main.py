"""Main FastAPI application."""

import sys
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

# Hosted runtimes may import this file as the entrypoint. Keep the repo root
# on sys.path so `app.*` imports resolve even when cwd is the app package.
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.config import APP_NAME, APP_VERSION, BASE_DIR
from app.database import init_db
from app.routes import auth, dashboard, time_entry, leave, admin, reports, quick_action, suggestions, inbox, changes

STATIC_DIR = BASE_DIR / "app" / "static"
for _static_subdir in ("css", "js"):
    try:
        STATIC_DIR.joinpath(_static_subdir).mkdir(parents=True, exist_ok=True)
    except OSError:
        pass

app = FastAPI(title=APP_NAME, version=APP_VERSION)

# Mount static files from an absolute path so hosting cwd does not matter
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/health")
async def health():
    """Liveness probe for hosted deploys."""
    return {"ok": True, "app": APP_NAME, "demo": True}

# Include routers
app.include_router(auth.router)
app.include_router(dashboard.router)
app.include_router(time_entry.router)
app.include_router(leave.router)
app.include_router(admin.router)
app.include_router(reports.router)
app.include_router(quick_action.router)
app.include_router(suggestions.router)
app.include_router(inbox.router)
app.include_router(changes.router)


@app.middleware("http")
async def attach_pending_approvals(request: Request, call_next):
    """Load pending approval counts for manager/supervisor nav badges."""
    request.state.pending_approvals = {
        "pending_leave": 0,
        "pending_beod": 0,
        "pending_pto": 0,
        "pending_offset": 0,
        "total": 0,
    }
    path = request.url.path or ""
    if path.startswith("/static"):
        return await call_next(request)
    if path.startswith("/api/") and not path.startswith("/api/quick"):
        return await call_next(request)
    try:
        from app.database import SessionLocal
        from app.auth import decode_session_token
        from app.config import SESSION_COOKIE_NAME
        from app.models import Employee
        from app.services.pending import get_pending_approvals, is_approver

        token = request.cookies.get(SESSION_COOKIE_NAME)
        if not token:
            return await call_next(request)
        data = decode_session_token(token)
        if not data:
            return await call_next(request)

        db = SessionLocal()
        try:
            emp = db.query(Employee).filter(
                Employee.id == data["employee_id"],
                Employee.is_active == True,  # noqa: E712
            ).first()
            if emp and emp.role.value == "customer" and _customer_blocked(path, request.method):
                if path.startswith("/api/"):
                    return JSONResponse(
                        {"ok": False, "error": "Customers do not log time."},
                        status_code=403,
                    )
                return RedirectResponse(url="/admin/timesheet", status_code=303)
            if is_approver(emp):
                request.state.pending_approvals = get_pending_approvals(db, emp.id)
        finally:
            db.close()
    except Exception:
        pass
    return await call_next(request)


def _customer_blocked(path: str, method: str) -> bool:
    """Customers may only read the team timeline. No punches, leave, or admin."""
    if path.startswith("/time") or path.startswith("/leave") or path.startswith("/my-time"):
        return True
    if path.startswith("/api/quick"):
        return True
    if path.startswith("/reports") or path.startswith("/audit"):
        return True
    if path == "/admin" or path.startswith("/admin/"):
        return not (path == "/admin/timesheet" and method == "GET")
    return False


@app.on_event("startup")
async def startup():
    """Initialize database and seed default data on startup."""
    init_db()
    _seed_default_data()

    # Seed feature toggle settings
    from app.database import SessionLocal
    from app.services.settings import seed_settings
    db = SessionLocal()
    try:
        seed_settings(db)
        from app.services.leave_sync import recalc_beod_floor, trim_historical_leave
        trimmed = trim_historical_leave(db)
        if trimmed:
            print(f"Reduced {trimmed}h of leave on earlier weeks where work ran over 40.")
        gained = recalc_beod_floor(db)
        if gained:
            print(f"BEOD floor is 5h. Credit added on {gained} earlier day(s).")
    finally:
        db.close()

    # Start background checkout reminder scheduler
    from app.services.scheduler import start_scheduler
    start_scheduler()


def _seed_default_data():
    """Create the demo roster if the database has no employees yet.

    Also hide any leftover names that are not on the dummy roster so a copied
    database cannot show real staff in this hosted preview.
    """
    from app.database import SessionLocal
    from app.models import Employee
    from app.auth import hash_pin, verify_pin
    from app.live_roster import LIVE_ROSTER, INITIAL_PIN, PIN_NEEDS_RESET

    db = SessionLocal()
    try:
        pin_hash = hash_pin(INITIAL_PIN)
        wanted = {name: role for name, role in LIVE_ROSTER}
        existing = {emp.name: emp for emp in db.query(Employee).all()}

        created = 0
        for name, role in LIVE_ROSTER:
            emp = existing.get(name)
            if emp is None:
                db.add(Employee(
                    name=name,
                    pin_hash=pin_hash,
                    role=role,
                    is_active=True,
                    pin_needs_reset=PIN_NEEDS_RESET,
                ))
                created += 1
            else:
                emp.role = role
                emp.is_active = True
                if PIN_NEEDS_RESET and verify_pin(INITIAL_PIN, emp.pin_hash):
                    emp.pin_needs_reset = True

        hidden = 0
        for emp in db.query(Employee).all():
            if emp.name not in wanted and emp.is_active:
                emp.is_active = False
                hidden += 1

        db.commit()
        if created:
            print(f"Seeded {created} demo employees (PIN {INITIAL_PIN})")
        if hidden:
            print(f"Hid {hidden} non-demo roster name(s)")
    finally:
        db.close()
