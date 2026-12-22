"""Authentication routes — PIN login / logout."""

from datetime import date, datetime, timedelta

from fastapi import APIRouter, Request, Depends, Form
from fastapi.responses import RedirectResponse, HTMLResponse
from app.templating import get_templates
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.database import get_db
from app.auth import check_pin_attempt, create_session_token, get_current_employee, is_valid_pin
from app.config import SESSION_COOKIE_NAME, BEOD_MINIMUM_HOURS
from app.models import Employee, TimeEntry, EntryType, LeaveRequest, LeaveStatus, DailySummary, OffsiteEntry, Role
from app.services.audit import log_action
from app.services.settings import get_setting, get_bool_setting, parse_hhmm_setting
from app.services.time_calc import (
    projected_checkout_from_entries, beod_offered_on, friday_required_hours,
)

router = APIRouter()
templates = get_templates()


def _beod_login_flags(db: Session) -> dict:
    return {
        "beod_offered": beod_offered_on(date.today()),
        "beod_blanket": get_bool_setting(db, "beod_blanket_approval"),
        "beod_minimum_hours": BEOD_MINIMUM_HOURS,
    }


def _comment_threshold(db: Session) -> int:
    try:
        return int(get_setting(db, "comment_threshold_minutes"))
    except (ValueError, TypeError):
        return 30


def _empty_status(**overrides):
    base = {
        "status": "not_started",
        "time": None,
        "minutes": None,
        "projected_checkout": None,
        "projected_checkout_beod": None,
        "beod_claimed": False,
        "open_offsite": False,
        "checkin": "",
        "checkin_submitted": "",
        "checkin_min": "",
        "checkin_max": "",
    }
    base.update(overrides)
    return base


def _checkin_fix_fields(entries) -> dict:
    """Latest check-in today, plus the punches that bound a correction."""
    cis = [e for e in entries if e.entry_type == EntryType.check_in]
    if not cis:
        return {}
    ci = cis[-1]
    idx = entries.index(ci)
    prev = entries[idx - 1] if idx else None
    nxt = entries[idx + 1] if idx + 1 < len(entries) else None
    return {
        "checkin": ci.declared_time.strftime("%H:%M"),
        "checkin_submitted": ci.submission_time.strftime("%H:%M"),
        "checkin_min": prev.declared_time.strftime("%H:%M") if prev else "",
        "checkin_max": nxt.declared_time.strftime("%H:%M") if nxt else "",
    }


def _get_employee_status(db: Session, employees):
    """Build a dict of employee_id → today's punch status and projected checkout."""
    today = date.today()
    beod_claimed_ids = {
        row.employee_id
        for row in db.query(DailySummary).filter(
            DailySummary.date == today,
            DailySummary.lunch_end_of_day == True,  # noqa: E712
        )
    }
    status_map = {}
    for emp in employees:
        entries = db.query(TimeEntry).filter(
            TimeEntry.employee_id == emp.id,
            TimeEntry.date == today,
        ).order_by(TimeEntry.declared_time).all()
        if not entries:
            status_map[emp.id] = _empty_status()
        elif entries[-1].entry_type == EntryType.check_in:
            last_time = entries[-1].declared_time
            proj = projected_checkout_from_entries(
                entries, today, beod_claimed=emp.id in beod_claimed_ids,
                required_hours=friday_required_hours(db, emp.id, today),
            )
            status_map[emp.id] = _empty_status(
                status="checked_in",
                time=last_time.strftime("%H:%M"),
                minutes=last_time.hour * 60 + last_time.minute,
                projected_checkout=proj.standard.strftime("%H:%M") if proj.standard else None,
                projected_checkout_beod=proj.beod.strftime("%H:%M") if proj.beod else None,
                beod_claimed=proj.beod_claimed,
                **_checkin_fix_fields(entries),
            )
        else:
            last_time = entries[-1].declared_time
            status_map[emp.id] = _empty_status(
                status="checked_out",
                time=last_time.strftime("%H:%M"),
                minutes=last_time.hour * 60 + last_time.minute,
                **_checkin_fix_fields(entries),
            )
    open_offsite_ids = {
        row[0]
        for row in db.query(OffsiteEntry.employee_id).filter(
            OffsiteEntry.date == today,
            OffsiteEntry.end_time.is_(None),
        )
    }
    for emp_id, info in status_map.items():
        info["open_offsite"] = emp_id in open_offsite_ids
    return status_map


def _get_avg_times(db: Session, employees):
    """Compute average check-in and check-out times (as minutes since midnight)
    per employee from the last 30 days of history.
    Returns dict: employee_id → {"avg_checkin": float|None, "avg_checkout": float|None}
    """
    cutoff = date.today() - timedelta(days=30)
    result = {}
    for emp in employees:
        entries = db.query(TimeEntry).filter(
            TimeEntry.employee_id == emp.id,
            TimeEntry.date >= cutoff,
            TimeEntry.date < date.today(),   # exclude today
        ).all()

        ci_minutes = []
        co_minutes = []
        for e in entries:
            mins = e.declared_time.hour * 60 + e.declared_time.minute
            if e.entry_type == EntryType.check_in:
                ci_minutes.append(mins)
            else:
                co_minutes.append(mins)

        result[emp.id] = {
            "avg_checkin": sum(ci_minutes) / len(ci_minutes) if ci_minutes else None,
            "avg_checkout": sum(co_minutes) / len(co_minutes) if co_minutes else None,
        }
    return result


def _is_on_leave_today(db: Session, emp_id: int) -> bool:
    """Check if an employee has approved full-day leave today."""
    today = date.today()
    leave = db.query(LeaveRequest).filter(
        LeaveRequest.employee_id == emp_id,
        LeaveRequest.start_date <= today,
        LeaveRequest.end_date >= today,
        LeaveRequest.status == LeaveStatus.approved,
    ).first()
    if leave:
        return True
    # Also check DailySummary for full-day leave
    summary = db.query(DailySummary).filter(
        DailySummary.employee_id == emp_id,
        DailySummary.date == today,
        DailySummary.leave_hours >= 8,
    ).first()
    return summary is not None


def _smart_sort_employees(employees, status_map, avg_times, on_leave_map, now_minutes, surface_after_minutes):
    """Sort employee list intelligently.

    Before surface_after_minutes, people who have not checked in stay on top.
    At and after that time, people who are checked in move to the top so the
    list is who is still here. Callers pass 13:00 Monday–Thursday and 09:00
    on Friday (both configurable).

    Tiers (lower = higher in list), morning / afternoon:
      0 — Not checked in / Checked in
      1 — Checked in / Not checked in
      2 — Already checked out
      3 — On leave
      4 — Supervisors (don't track time)
    """
    LARGE_VAL = 9999
    afternoon = now_minutes >= surface_after_minutes

    def sort_key(emp):
        eid = emp.id
        status_info = status_map.get(eid, {})
        status = status_info.get("status", "not_started")
        on_leave = on_leave_map.get(eid, False)
        avg = avg_times.get(eid, {})
        actual_mins = status_info.get("minutes")

        # Supervisors and customers do not track time — keep them at the bottom
        if emp.role.value in ("supervisor", "customer"):
            return (4, LARGE_VAL, emp.name.lower())

        # 2. On leave
        if on_leave:
            return (3, LARGE_VAL, emp.name.lower())

        # 3. Time-tracking roles
        if status == "not_started":
            # Morning: top. Afternoon: below people who are still checked in.
            avg_ci = avg.get("avg_checkin")
            tier = 1 if afternoon else 0
            return (tier, avg_ci if avg_ci is not None else LARGE_VAL, emp.name.lower())

        if status == "checked_in":
            # Morning: below people still expected. Afternoon: top of the list.
            tier = 0 if afternoon else 1
            return (tier, actual_mins if actual_mins is not None else LARGE_VAL, emp.name.lower())

        if status == "checked_out":
            return (2, actual_mins if actual_mins is not None else LARGE_VAL, emp.name.lower())

        return (5, LARGE_VAL, emp.name.lower())

    return sorted(employees, key=sort_key)


@router.get("/innovations", response_class=HTMLResponse)
async def innovations_page(request: Request):
    """Show all innovations."""
    import os
    import json
    from app.config import BASE_DIR
    json_path = str(BASE_DIR / "app" / "static" / "lockheed_weapons.json")
    weapons = []
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                weapons = json.load(f)
        except Exception:
            pass
    
    return templates.TemplateResponse("innovations.html", {
        "request": request,
        "weapons": weapons,
    })


@router.get("/systems-engineering", response_class=HTMLResponse)
async def systems_engineering_page(request: Request, db: Session = Depends(get_db)):
    """Public teaching page: SE artifacts derived from this system's design."""
    from app.config import APP_NAME, APP_VERSION

    employee = get_current_employee(request, db)
    return templates.TemplateResponse("systems_engineering.html", {
        "request": request,
        "employee": employee,
        "app_name": APP_NAME,
        "app_version": APP_VERSION,
    })


@router.get("/use-cases", response_class=HTMLResponse)
async def use_cases_page(request: Request, db: Session = Depends(get_db)):
    """Public demo page: scenarios mapped to the screens that perform them."""
    from app.use_cases import USE_CASE_GROUPS, featured_cases

    employee = get_current_employee(request, db)
    return templates.TemplateResponse("use_cases.html", {
        "request": request,
        "employee": employee,
        "groups": USE_CASE_GROUPS,
        "featured": featured_cases(),
    })


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, db: Session = Depends(get_db)):
    """Show employee list for login.

    Always serve the kiosk list — do not bounce an existing session to the
    dashboard. Extra browser tabs need to keep taking PINs.
    """
    employees = db.query(Employee).filter(Employee.is_active == True).order_by(Employee.name).all()
    status_map = _get_employee_status(db, employees)
    avg_times = _get_avg_times(db, employees)
    on_leave_map = {e.id: _is_on_leave_today(db, e.id) for e in employees}
    now = datetime.now()
    surface_key = (
        "login_surface_checked_in_after_friday"
        if now.weekday() == 4
        else "login_surface_checked_in_after"
    )
    surface_after = parse_hhmm_setting(get_setting(db, surface_key))
    sorted_employees = _smart_sort_employees(
        employees, status_map, avg_times, on_leave_map,
        now.hour * 60 + now.minute,
        surface_after,
    )

    display_count = int(get_setting(db, "login_names_display_count"))

    return templates.TemplateResponse("login.html", {
        "request": request,
        "employees": sorted_employees,
        "selected_employee": None,
        "error": None,
        "status_map": status_map,
        "on_leave_map": on_leave_map,
        "weapon": _get_random_weapon(),
        "display_count": display_count,
        "comment_threshold": _comment_threshold(db),
        "surface_after": f"{surface_after // 60:02d}{surface_after % 60:02d}",
        **_beod_login_flags(db),
    })


def _get_random_weapon():
    """Pick a random Lockheed weapon system from the static JSON."""
    import os
    import json
    import random
    from app.config import BASE_DIR
    json_path = str(BASE_DIR / "app" / "static" / "lockheed_weapons.json")
    if os.path.exists(json_path):
        try:
            with open(json_path, "r", encoding="utf-8") as f:
                weapons = json.load(f)
                if weapons:
                    return random.choice(weapons)
        except Exception:
            pass
    return None


@router.get("/login/{employee_id}", response_class=HTMLResponse)
async def login_pin_page(employee_id: int, request: Request, db: Session = Depends(get_db)):
    """Show PIN entry for a specific employee. Keep this page even if another
    tab already has a session cookie — otherwise the PIN field is wiped."""
    selected = db.query(Employee).filter(Employee.id == employee_id, Employee.is_active == True).first()
    if not selected:
        return RedirectResponse(url="/login", status_code=303)

    employees = db.query(Employee).filter(Employee.is_active == True).order_by(Employee.name).all()
    display_count = int(get_setting(db, "login_names_display_count"))
    return templates.TemplateResponse("login.html", {
        "request": request,
        "employees": employees,
        "selected_employee": selected,
        "error": None,
        "weapon": _get_random_weapon(),
        "display_count": display_count,
        "comment_threshold": _comment_threshold(db),
        **_beod_login_flags(db),
    })


@router.post("/login", response_class=HTMLResponse)
async def login_submit(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    db: Session = Depends(get_db),
):
    """Validate PIN for the selected employee and create session."""
    selected = db.query(Employee).filter(Employee.id == employee_id, Employee.is_active == True).first()
    employees = db.query(Employee).filter(Employee.is_active == True).order_by(Employee.name).all()

    pin_error = check_pin_attempt(selected, pin)
    if pin_error:
        display_count = int(get_setting(db, "login_names_display_count"))
        return templates.TemplateResponse("login.html", {
            "request": request,
            "employees": employees,
            "selected_employee": selected,
            "error": pin_error if pin_error != "Invalid PIN." else "Invalid PIN. Please try again.",
            "weapon": _get_random_weapon(),
            "display_count": display_count,
            "comment_threshold": _comment_threshold(db),
            **_beod_login_flags(db),
        })

    matched = selected

    # Determine redirect URL
    redirect_url = "/admin/timesheet" if matched.role == Role.customer else "/"
    if matched.pin_needs_reset:
        redirect_url = "/reset-pin"

    # Create session
    token = create_session_token(matched.id)
    response = RedirectResponse(url=redirect_url, status_code=303)
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        samesite="lax",
        max_age=8 * 60 * 60,
    )

    log_action(
        db, action="login", entity_type="Employee",
        entity_id=matched.id, employee_id=matched.id,
        ip_address=request.client.host if request.client else "",
    )

    return response


@router.get("/reset-pin", response_class=HTMLResponse)
async def reset_pin_page(request: Request, db: Session = Depends(get_db)):
    """Show PIN reset form."""
    employee = get_current_employee(request, db)
    if not employee:
        return RedirectResponse(url="/login", status_code=303)

    return templates.TemplateResponse("reset_pin.html", {
        "request": request,
        "employee": employee,
        "error": None,
    })


@router.post("/reset-pin", response_class=HTMLResponse)
async def reset_pin_submit(
    request: Request,
    new_pin: str = Form(...),
    confirm_pin: str = Form(...),
    db: Session = Depends(get_db),
):
    """Update employee PIN."""
    employee = get_current_employee(request, db)
    if not employee:
        return RedirectResponse(url="/login", status_code=303)

    if new_pin != confirm_pin:
        return templates.TemplateResponse("reset_pin.html", {
            "request": request,
            "employee": employee,
            "error": "PINs do not match.",
        })

    if not is_valid_pin(new_pin):
        return templates.TemplateResponse("reset_pin.html", {
            "request": request,
            "employee": employee,
            "error": "PIN must be exactly 4 digits.",
        })

    from app.live_roster import INITIAL_PIN
    if new_pin == INITIAL_PIN:
        return templates.TemplateResponse("reset_pin.html", {
            "request": request,
            "employee": employee,
            "error": "Choose a PIN other than the first-login PIN.",
        })

    # Update PIN
    from app.auth import hash_pin
    employee.pin_hash = hash_pin(new_pin)
    employee.pin_needs_reset = False
    db.commit()

    log_action(
        db, action="reset_pin", entity_type="Employee",
        entity_id=employee.id, employee_id=employee.id,
        ip_address=request.client.host if request.client else "",
    )

    return RedirectResponse(url="/", status_code=303)


@router.get("/logout")
async def logout(request: Request, db: Session = Depends(get_db)):
    """Clear session and redirect to login."""
    emp = get_current_employee(request, db)
    if emp:
        log_action(
            db, action="logout", entity_type="Employee",
            entity_id=emp.id, employee_id=emp.id,
            ip_address=request.client.host if request.client else "",
        )

    response = RedirectResponse(url="/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE_NAME)
    return response
