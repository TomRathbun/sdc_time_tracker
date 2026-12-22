"""Admin routes — user management, remote authorizations."""

from datetime import date, datetime, timedelta, time

from fastapi import APIRouter, Request, Depends, Form, Query
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from app.templating import get_templates
from sqlalchemy.orm import Session

from app.database import get_db
from app.auth import get_current_employee, hash_pin, is_valid_pin
from app.models import (
    Employee, Role, RemoteAuthorization, AuthorizationStatus,
    DailySummary, TimeEntry, EntryType, LeaveRequest, LeaveStatus, LeaveType,
    OffsiteEntry, PhoneSupportEntry, AfterHoursEntry, AuditLog,
)
from app.services.audit import log_action
from app.services.time_calc import (
    BEOD_CREDIT_HOURS,
    beod_offered_on,
    combine_duration,
    format_beod_length,
    format_duration,
    get_target_hours,
    normalize_beod_length,
    update_daily_summary,
)
from app.services.time_offset import reject_time_offset
from app.services.leave_sync import apply_leave_approval, clear_full_day_leave_for_request
from app.services.time_state import squash_continuous_sessions

router = APIRouter()
templates = get_templates()


def _parse_role(value: str) -> Role | None:
    try:
        return Role(value)
    except ValueError:
        return None


def _can_assign_role(actor: Employee, role: Role) -> bool:
    """Managers may assign any role. Supervisors may not create or promote managers."""
    if actor.role == Role.manager:
        return True
    return actor.role == Role.supervisor and role != Role.manager


def _can_manage_employee(actor: Employee, target: Employee) -> bool:
    """Supervisors may manage staff, but not a manager account."""
    if actor.role == Role.manager:
        return True
    return actor.role == Role.supervisor and target.role != Role.manager


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, db: Session = Depends(get_db)):
    """Admin dashboard."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    employees = db.query(Employee).filter(Employee.is_active == True).order_by(Employee.name).all()  # noqa: E712
    authorizations = db.query(RemoteAuthorization).filter(
        RemoteAuthorization.date >= date.today(),
    ).order_by(RemoteAuthorization.date).all()

    return templates.TemplateResponse("admin.html", {
        "request": request,
        "employee": employee,
        "employees": employees,
        "authorizations": authorizations,
        "error": None,
        "success": None,
    })


@router.post("/admin/employee", response_class=HTMLResponse)
async def add_employee(
    request: Request,
    name: str = Form(...),
    pin: str = Form(...),
    role: str = Form("employee"),
    email: str = Form(""),
    db: Session = Depends(get_db),
):
    """Add a new employee."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    assigned_role = _parse_role(role)
    if assigned_role is None or not _can_assign_role(employee, assigned_role):
        return RedirectResponse(url="/admin", status_code=303)
    if not is_valid_pin(pin):
        return RedirectResponse(url="/admin", status_code=303)

    new_emp = Employee(
        name=name,
        email=email.strip() or None,
        pin_hash=hash_pin(pin),
        role=assigned_role,
        is_active=True,
    )
    db.add(new_emp)
    db.commit()

    log_action(
        db, action="add_employee", entity_type="Employee",
        entity_id=new_emp.id, employee_id=employee.id,
        new_values={"name": name, "role": role, "email": email.strip() or None},
        ip_address=request.client.host if request.client else "",
    )

    return RedirectResponse(url="/admin", status_code=303)


@router.post("/admin/authorization", response_class=HTMLResponse)
async def create_authorization(
    request: Request,
    employee_id: int = Form(...),
    auth_date: str = Form(...),
    max_hours: float = Form(...),
    location: str = Form("WFH"),
    db: Session = Depends(get_db),
):
    """Create a remote work authorization."""
    employee = get_current_employee(request, db)
    if not employee or employee.role != Role.manager:
        return RedirectResponse(url="/login", status_code=303)

    auth = RemoteAuthorization(
        employee_id=employee_id,
        authorized_by=employee.id,
        date=date.fromisoformat(auth_date),
        max_hours=max_hours,
        location=location,
        status=AuthorizationStatus.active,
    )
    db.add(auth)
    db.commit()

    log_action(
        db, action="create_authorization", entity_type="RemoteAuthorization",
        entity_id=auth.id, employee_id=employee.id,
        new_values={
            "target_employee": employee_id,
            "date": auth_date,
            "max_hours": max_hours,
            "location": location,
        },
        ip_address=request.client.host if request.client else "",
    )

    return RedirectResponse(url="/admin", status_code=303)


@router.post("/admin/employee/{emp_id}/toggle")
async def toggle_employee(
    emp_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Activate/deactivate an employee."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    target = db.query(Employee).filter(Employee.id == emp_id).first()
    if target and target.id != employee.id and _can_manage_employee(employee, target):
        old_val = target.is_active
        target.is_active = not target.is_active
        db.commit()

        log_action(
            db, action="toggle_employee", entity_type="Employee",
            entity_id=target.id, employee_id=employee.id,
            old_values={"is_active": old_val},
            new_values={"is_active": target.is_active},
            ip_address=request.client.host if request.client else "",
        )

    return RedirectResponse(url="/admin", status_code=303)


@router.post("/admin/employee/{emp_id}/edit")
async def edit_employee(
    emp_id: int,
    request: Request,
    name: str = Form(...),
    email: str = Form(""),
    role: str = Form("employee"),
    reset_pin: str = Form(""),
    vacation_days: float = Form(22.0),
    sick_days: float = Form(15.0),
    work_week: str = Form("expat"),
    db: Session = Depends(get_db),
):
    """Edit an employee's details."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    target = db.query(Employee).filter(Employee.id == emp_id).first()
    if not target:
        return RedirectResponse(url="/admin", status_code=303)
    if not _can_manage_employee(employee, target):
        return RedirectResponse(url="/admin", status_code=303)

    assigned_role = _parse_role(role)
    if assigned_role is None or not _can_assign_role(employee, assigned_role):
        return RedirectResponse(url="/admin", status_code=303)

    new_pin = reset_pin.strip()
    if new_pin and not is_valid_pin(new_pin):
        return RedirectResponse(url="/admin", status_code=303)

    old_values = {
        "name": target.name,
        "email": target.email,
        "role": target.role.value,
        "vacation_days": target.vacation_days_per_year,
        "sick_days": target.sick_days_per_year,
        "work_week": target.work_week,
    }

    target.name = name.strip()
    target.email = email.strip() or None
    target.role = assigned_role
    target.vacation_days_per_year = max(0.0, float(vacation_days))
    target.sick_days_per_year = max(0.0, float(sick_days))
    target.work_week = "emirati" if (work_week or "").strip().lower() == "emirati" else "expat"

    from app.services.email_prefs import save_prefs
    form = await request.form()
    if form.getlist("mail_shown"):
        save_prefs(target, form.getlist("mail_shown"), set(form.getlist("mail_on")))

    # Optionally reset PIN
    if new_pin:
        target.pin_hash = hash_pin(new_pin)
        target.pin_needs_reset = True

    db.commit()

    log_action(
        db, action="edit_employee", entity_type="Employee",
        entity_id=target.id, employee_id=employee.id,
        old_values=old_values,
        new_values={
            "name": target.name,
            "email": target.email,
            "role": target.role.value,
            "vacation_days": target.vacation_days_per_year,
            "sick_days": target.sick_days_per_year,
            "work_week": target.work_week,
        },
        ip_address=request.client.host if request.client else "",
    )

    return RedirectResponse(url="/admin", status_code=303)


@router.post("/admin/employee/{emp_id}/test-email")
async def test_employee_email(
    emp_id: int,
    request: Request,
    email: str = Form(""),
    db: Session = Depends(get_db),
):
    """Send one test message to the address in the edit dialog."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return JSONResponse({"ok": False, "message": "Not allowed."}, status_code=403)

    target = db.query(Employee).filter(Employee.id == emp_id).first()
    if not target:
        return JSONResponse({"ok": False, "message": "That person is not on the roster."}, status_code=404)
    if not _can_manage_employee(employee, target):
        return JSONResponse({"ok": False, "message": "Not allowed."}, status_code=403)

    from app.services.email import send_test_email

    address = email.strip() or (target.email or "")
    ok, message = send_test_email(address, target.name)
    if ok and address != (target.email or ""):
        message += " Save the employee so check-in mail uses this address."
    log_action(
        db, action="test_email", entity_type="Employee",
        entity_id=target.id, employee_id=employee.id,
        new_values={"to": address, "ok": ok},
        ip_address=request.client.host if request.client else "",
    )
    return JSONResponse({"ok": ok, "message": message})


@router.post("/admin/employee/{emp_id}/delete")
async def delete_employee(
    emp_id: int,
    request: Request,
    db: Session = Depends(get_db),
):
    """Delete an employee (only if they have no time entries)."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    target = db.query(Employee).filter(Employee.id == emp_id).first()
    if not target or target.id == employee.id or not _can_manage_employee(employee, target):
        return RedirectResponse(url="/admin", status_code=303)

    # Check for existing time data
    has_entries = db.query(TimeEntry).filter(TimeEntry.employee_id == emp_id).first()
    if has_entries:
        # Can't delete — has data. Deactivate instead.
        target.is_active = False
        db.commit()
        return RedirectResponse(url="/admin", status_code=303)

    log_action(
        db, action="delete_employee", entity_type="Employee",
        entity_id=target.id, employee_id=employee.id,
        old_values={"name": target.name, "role": target.role.value},
        ip_address=request.client.host if request.client else "",
    )

    db.delete(target)
    db.commit()

    return RedirectResponse(url="/admin", status_code=303)


def _monday_of_week(d: date) -> date:
    """Return the Monday of the week containing date d."""
    return d - timedelta(days=d.weekday())


@router.get("/admin/timesheet", response_class=HTMLResponse)
async def team_timesheet(
    request: Request,
    week: str = Query(None),
    db: Session = Depends(get_db),
):
    """Show all employees' time for a given week.

    Managers and supervisors approve from this page. Customers may open it
    read-only and only see declared times.
    """
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor, Role.customer):
        return RedirectResponse(url="/login", status_code=303)

    # Determine the week to display
    today = date.today()
    if week:
        try:
            week_start = date.fromisoformat(week)
            week_start = _monday_of_week(week_start)
        except ValueError:
            week_start = _monday_of_week(today)
    else:
        week_start = _monday_of_week(today)

    week_end = week_start + timedelta(days=6)  # Sunday
    prev_week = week_start - timedelta(days=7)
    next_week = week_start + timedelta(days=7)
    is_current_week = week_start == _monday_of_week(today)
    # Future weeks allowed (e.g. advance vacation approvals)
    is_future = week_start > _monday_of_week(today)

    # Monday through Sunday. Weekend target is 0, so a quiet day is not "missing".
    days = []
    for i in range(7):
        d = week_start + timedelta(days=i)
        days.append({
            "date": d,
            "label": d.strftime("%a"),
            "full_label": d.strftime("%a %d %b"),
            "target": get_target_hours(d),
            "is_today": d == today,
        })

    # Get all active employees
    employees = db.query(Employee).filter(
        Employee.is_active == True,  # noqa: E712
        Employee.role != Role.customer,
        Employee.role != Role.supervisor,
    ).order_by(Employee.name).all()
    viewer_is_customer = employee.role == Role.customer

    # Pre-fetch all entries for these employees for the week
    all_emp_ids = [e.id for e in employees]
    all_week_entries = db.query(TimeEntry).filter(
        TimeEntry.employee_id.in_(all_emp_ids),
        TimeEntry.date >= week_start,
        TimeEntry.date <= week_end
    ).all()
    
    # Organize entries by [employee_id][date]
    entry_lookup = {}
    for e in all_week_entries:
        if e.employee_id not in entry_lookup:
            entry_lookup[e.employee_id] = {}
        if e.date not in entry_lookup[e.employee_id]:
            entry_lookup[e.employee_id][e.date] = []
        entry_lookup[e.employee_id][e.date].append(e)

    # Build grid: employee rows × day columns
    rows = []
    for emp in employees:
        summaries = db.query(DailySummary).filter(
            DailySummary.employee_id == emp.id,
            DailySummary.date >= week_start,
            DailySummary.date <= week_end,
        ).all()
        summary_map = {s.date: s for s in summaries}

        # Check-in status for "Live" view if week is current
        today_entry = None
        if is_current_week or week_start <= today <= week_end:
            today_entry = db.query(TimeEntry).filter(
                TimeEntry.employee_id == emp.id,
                TimeEntry.date == today
            ).order_by(TimeEntry.declared_time.desc()).first()
            
            # Get all entries for today to calculate live hours
            today_time_entries = db.query(TimeEntry).filter(
                TimeEntry.employee_id == emp.id,
                TimeEntry.date == today
            ).all()
            today_offsite_entries = db.query(OffsiteEntry).filter(
                OffsiteEntry.employee_id == emp.id,
                OffsiteEntry.date == today
            ).all()

        # Check for approved or pending leave days
        leaves = db.query(LeaveRequest).filter(
            LeaveRequest.employee_id == emp.id,
            LeaveRequest.status.in_([LeaveStatus.approved, LeaveStatus.pending]),
            LeaveRequest.start_date <= week_end,
            LeaveRequest.end_date >= week_start,
        ).all()
        
        leave_map = {} # date -> LeaveRequest
        for l in leaves:
            d_curr = max(l.start_date, week_start)
            while d_curr <= min(l.end_date, week_end):
                # Approved takes priority in the map
                if d_curr not in leave_map or l.status == LeaveStatus.approved:
                    leave_map[d_curr] = l
                d_curr += timedelta(days=1)

        day_cells = []
        week_total = 0.0
        week_target = 0.0
        for day_info in days:
            d = day_info["date"]
            s = summary_map.get(d)
            target = day_info["target"]
            l_req = leave_map.get(d)
            is_leave_approved = (l_req and l_req.status == LeaveStatus.approved)
            is_leave_pending = (l_req and l_req.status == LeaveStatus.pending)

            worked = s.total_hours if s else 0.0
            
            # Live tracking for today
            is_in = False
            live_worked = worked
            live_base_hours = worked
            last_checkin_iso = None
            if d == today:
                is_in = (today_entry and today_entry.entry_type == EntryType.check_in)
                if is_in:
                    # Calculate live elapsed time
                    from app.services.time_calc import calculate_daily_hours
                    # Hours from COMPLETED sessions and offsite entries
                    live_base_hours = calculate_daily_hours(today_time_entries, today_offsite_entries)
                    
                    # Add current session for server-side display fallback
                    now = datetime.now()
                    session_delta = (now - today_entry.declared_time).total_seconds() / 3600.0
                    live_worked = round(live_base_hours + max(0, session_delta), 2)
                    last_checkin_iso = today_entry.declared_time.isoformat()
                else:
                    live_base_hours = worked
                    last_checkin_iso = None
            
            leave_hrs = s.leave_hours if s else 0.0
            
            # For full-day leave requests, we treat the whole day as target hours for display/compliance
            if (is_leave_approved or is_leave_pending) and leave_hrs <= 0.0:
                leave_hrs = target
                
            leave_approved_flag = s.leave_approved if s else is_leave_approved
            leave_type_val = s.leave_type.value if s and s.leave_type else (l_req.leave_type.value if l_req else None)
            
            compliant = s.is_compliant if s else ((is_leave_approved or is_in) and (live_worked + leave_hrs) >= target)
            lunch_pending = (s.lunch_end_of_day and not s.lunch_approved) if s else False
            lunch_approved_flag = (s.lunch_end_of_day and s.lunch_approved) if s else False
            
            pto_pending = (leave_hrs > 0 and not leave_approved_flag) or is_leave_pending
            pto_approved = (leave_hrs > 0 and leave_approved_flag) or is_leave_approved

            # Effective total: only include approved PTO
            approved_leave = leave_hrs if leave_approved_flag else 0.0
            effective = live_worked + approved_leave
            week_total = round(week_total + effective, 2)
            if not is_leave_approved:
                week_target += target

            # Leave type labels (FOSC spreadsheet buckets)
            leave_type_label = None
            if leave_type_val == "vacation":
                leave_type_label = "Vacation"
            elif leave_type_val == "sick":
                leave_type_label = "Sick"
            elif leave_type_val == "covid_sick":
                leave_type_label = "COVID Sick"
            elif leave_type_val == "uae_holiday":
                leave_type_label = "UAE Holiday"

            # Punch detail: declared vs submission (actual punch time)
            day_entries = entry_lookup.get(emp.id, {}).get(d, [])
            check_ins = sorted(
                [e for e in day_entries if e.entry_type == EntryType.check_in],
                key=lambda e: e.declared_time,
            )
            check_outs = sorted(
                [e for e in day_entries if e.entry_type == EntryType.check_out],
                key=lambda e: e.declared_time,
            )

            def _punch_info_one(e):
                dec = e.declared_time
                sub = e.submission_time
                diff = abs((sub - dec).total_seconds()) / 60.0 if sub else 0.0
                over = not bool(getattr(e, "offset_approved", True))
                return {
                    "id": e.id,
                    "declared": dec.strftime("%H:%M"),
                    "submitted": sub.strftime("%H:%M") if sub else "—",
                    "diff_min": int(round(diff)),
                    "needs_approval": over,
                    "comments": (e.comments or "").strip(),
                }

            # Re-checkout (touching sessions) → first in / last out.
            # A real gap (doctor visit, etc.) stays as separate pairs.
            punch_sessions = []
            for ci_e, co_e in squash_continuous_sessions(day_entries):
                punch_sessions.append({
                    "ci": _punch_info_one(ci_e),
                    "co": _punch_info_one(co_e) if co_e else None,
                })
            ci_punches = [s["ci"] for s in punch_sessions]
            co_punches = [s["co"] for s in punch_sessions if s["co"]]
            offset_pending = any(
                not bool(getattr(e, "offset_approved", True)) for e in day_entries
            )
            pending_offset_ids = [
                e.id for e in day_entries if not bool(getattr(e, "offset_approved", True))
            ]

            # Determine cell status — pending items take priority
            if offset_pending:
                status = "offset_pending"
            elif lunch_pending:
                status = "lunch_pending"
            elif pto_pending:
                status = "pto_pending"
            elif is_leave_approved:
                status = "leave"
            elif d > today and not check_ins and not check_outs and leave_hrs <= 0:
                status = "future"
            elif target <= 0 and worked <= 0 and leave_hrs <= 0 and not check_ins and not check_outs:
                status = "off"
            elif worked <= 0 and leave_hrs <= 0 and d < today:
                status = "missing"
            elif compliant:
                status = "compliant"
            else:
                status = "partial"
            if viewer_is_customer and status in ("offset_pending", "lunch_pending"):
                status = "compliant" if compliant else "partial"
            elif viewer_is_customer and status == "pto_pending":
                status = "leave"

            # Punctuality dots (declared times)
            ci_dot = "empty"
            if check_ins:
                first_ci = min(e.declared_time for e in check_ins)
                ci_dot = "green" if first_ci.time() <= time(8, 0) else "red"

            co_dot = "empty"
            if check_outs:
                last_co = max(e.declared_time for e in check_outs)
                co_dot = "green" if last_co.time() <= time(17, 0) else "red"

            day_cells.append({
                "date": d,
                "worked": worked,
                "is_in": is_in,
                "live_worked": live_worked,
                "live_base_hours": live_base_hours if is_in else None,
                "last_checkin_iso": last_checkin_iso,
                "remaining": round(max(0, target - live_worked - approved_leave), 2),
                "ci_dot": ci_dot,
                "co_dot": co_dot,
                "ci_punches": ci_punches,
                "co_punches": co_punches,
                "punch_sessions": punch_sessions,
                "offset_pending": offset_pending,
                "pending_offset_ids": pending_offset_ids,
                "leave_hours": leave_hrs,
                "display_leave_hours": leave_hrs if pto_pending or pto_approved else 0.0,
                "leave_type_label": leave_type_label,
                "leave_type_value": leave_type_val,
                "pto_pending": pto_pending,
                "pto_approved": pto_approved,
                "effective": round(effective, 2),
                "target": target,
                "status": status,
                "is_leave": is_leave_approved,
                "lunch_pending": lunch_pending,
                "lunch_approved": lunch_approved_flag,
                "can_add_beod": (
                    beod_offered_on(d)
                    and d <= today
                    and not (s and s.lunch_end_of_day)
                    and (bool(check_ins) or worked > 0)
                ),
                "summary_id": s.id if s else None,
                "leave_request_id": l_req.id if is_leave_pending else None,
                "clock_hours": s.clock_hours if s else 0.0,
                "phone_hours": s.phone_hours if s else 0.0,
                "after_hours": s.after_hours if s else 0.0,
                "offsite_hours": s.offsite_hours if s else 0.0,
                "beod_hours": s.beod_hours if s else 0.0,
                "beod_label": (
                    format_beod_length(
                        (s.beod_hours or s.beod_requested_hours or 1.0) if s else 0
                    )
                    if s and (s.beod_hours or s.lunch_end_of_day) else ""
                ),
            })

        rows.append({
            "employee": emp,
            "days": day_cells,
            "week_total": round(week_total, 2),
            "week_target": week_target,
            "week_compliant": week_total >= (week_target - 0.01),
        })

    from app.services.time_offset import get_comment_threshold_minutes
    threshold = get_comment_threshold_minutes(db)

    # Week-level pending counts for banner
    week_pending_offset = sum(
        1 for r in rows for c in r["days"] if c.get("offset_pending")
    )
    week_pending_beod = sum(
        1 for r in rows for c in r["days"] if c.get("lunch_pending")
    )
    week_pending_leave = sum(
        1 for r in rows for c in r["days"] if c.get("pto_pending")
    )

    return templates.TemplateResponse("admin_timesheet.html", {
        "request": request,
        "employee": employee,
        "days": days,
        "rows": rows,
        "week_start": week_start,
        "week_end": week_end,
        "prev_week": prev_week.isoformat(),
        "next_week": next_week.isoformat(),
        "is_current_week": is_current_week,
        "is_future": is_future,
        "today": today,
        "comment_threshold": threshold,
        "week_pending_offset": week_pending_offset,
        "week_pending_beod": week_pending_beod,
        "week_pending_leave": week_pending_leave,
        "viewer_is_customer": viewer_is_customer,
        "pto_err": request.query_params.get("pto_err"),
    })


@router.post("/admin/approve-offset", response_class=HTMLResponse)
async def approve_time_offset(
    request: Request,
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Approve declared-vs-submission time offsets for one or more punches."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    form = await request.form()
    # Support entry_id single or entry_ids multi
    ids = form.getlist("entry_id") if hasattr(form, "getlist") else []
    if not ids:
        single = form.get("entry_id")
        if single:
            ids = [single]
    # Also accept comma-separated entry_ids
    bulk = form.get("entry_ids", "")
    if bulk:
        ids = [x.strip() for x in str(bulk).split(",") if x.strip()]

    approved_ids = []
    for raw in ids:
        try:
            eid = int(raw)
        except (TypeError, ValueError):
            continue
        entry = db.query(TimeEntry).filter(TimeEntry.id == eid).first()
        if entry and not entry.offset_approved:
            entry.offset_approved = True
            approved_ids.append(eid)

    if approved_ids:
        db.commit()
        log_action(
            db, action="approve_time_offset", entity_type="TimeEntry",
            entity_id=approved_ids[0], employee_id=employee.id,
            new_values={"entry_ids": approved_ids},
            ip_address=request.client.host if request.client else "",
        )

    redirect_url = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/admin/reject-offset", response_class=HTMLResponse)
async def reject_time_offset_route(
    request: Request,
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Disapprove a time variance: declared time reverts to the actual punch time."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    form = await request.form()
    ids = form.getlist("entry_id") if hasattr(form, "getlist") else []
    if not ids:
        single = form.get("entry_id")
        if single:
            ids = [single]
    bulk = form.get("entry_ids", "")
    if bulk:
        ids = [x.strip() for x in str(bulk).split(",") if x.strip()]

    rejected = []
    touched = set()
    for raw in ids:
        try:
            eid = int(raw)
        except (TypeError, ValueError):
            continue
        entry = db.query(TimeEntry).filter(TimeEntry.id == eid).first()
        if entry and not entry.offset_approved:
            info = reject_time_offset(entry)
            rejected.append(info)
            touched.add((entry.employee_id, entry.date))

    if rejected:
        for emp_id, work_date in touched:
            update_daily_summary(db, emp_id, work_date)
        db.commit()
        log_action(
            db, action="reject_time_offset", entity_type="TimeEntry",
            entity_id=rejected[0]["entry_id"], employee_id=employee.id,
            new_values={"entries": rejected},
            ip_address=request.client.host if request.client else "",
        )

    redirect_url = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/admin/approve-lunch", response_class=HTMLResponse)
async def approve_lunch(
    request: Request,
    summary_id: int = Form(...),
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Approve BEOD (break at end of day). Adds the claimed length when eligible."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    summary = db.query(DailySummary).filter(DailySummary.id == summary_id).first()
    if not summary:
        return RedirectResponse(url=f"/admin/timesheet?week={week}", status_code=303)

    # Capture stats for audit before update
    old_total = summary.total_hours

    # Approve and recalculate using the length claimed at checkout
    updated = update_daily_summary(
        db, summary.employee_id, summary.date,
        lunch_end_of_day=True, lunch_approved=True,
    )

    log_action(
        db, action="approve_lunch", entity_type="DailySummary",
        entity_id=summary.id, employee_id=employee.id,
        new_values={
            "target_employee": summary.employee_id,
            "date": str(summary.date),
            "lunch_approved": True,
        },
        ip_address=request.client.host if request.client else "",
    )

    redirect_url = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"
    
    # Notify managers of administrative modification
    import threading
    from app.services.email import send_past_day_modification_email
    from app.services.email_prefs import recipient_emails
    mgr_emails = recipient_emails(db, "admin_notice")
    
    target_employee = db.query(Employee).filter(Employee.id == summary.employee_id).first()
    emp_name = target_employee.name if target_employee else "Unknown Employee"
    
    threading.Thread(
        target=send_past_day_modification_email,
        args=(
            employee.name, emp_name, str(summary.date), 
            "Approve Lunch EOD Deviation", "Approved via timesheet", 
            mgr_emails,
            [
                ("Status", "Pending → Approved"),
                ("BEOD", format_beod_length(updated.beod_hours or updated.beod_requested_hours or 1)),
                ("Total Worked", f"{old_total}h → {updated.total_hours}h"),
            ]
        ),
        daemon=True,
    ).start()

    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/admin/set-beod", response_class=HTMLResponse)
async def set_beod(
    request: Request,
    employee_id: int = Form(...),
    work_date: str = Form(...),
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Manager adds an approved BEOD claim on a day that lost it."""
    actor = get_current_employee(request, db)
    if not actor or actor.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    back = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"
    try:
        day = date.fromisoformat(work_date)
    except ValueError:
        return RedirectResponse(url=back, status_code=303)
    if not beod_offered_on(day) or day > date.today():
        return RedirectResponse(url=back, status_code=303)

    person = db.query(Employee).filter(Employee.id == employee_id).first()
    if not person:
        return RedirectResponse(url=back, status_code=303)

    hours = BEOD_CREDIT_HOURS
    if getattr(person, "beod_pref_known", False) and person.beod_pref_hours:
        hours = normalize_beod_length(person.beod_pref_hours)

    updated = update_daily_summary(
        db, person.id, day,
        lunch_end_of_day=True,
        lunch_approved=True,
        beod_requested_hours=hours,
    )
    log_action(
        db, action="set_beod", entity_type="DailySummary",
        entity_id=updated.id, employee_id=actor.id,
        new_values={
            "target_employee": person.id,
            "date": str(day),
            "beod_hours": updated.beod_hours,
        },
        ip_address=request.client.host if request.client else "",
    )
    return RedirectResponse(url=back, status_code=303)


def _pto_bucket(value: str | None) -> str | None:
    if value in ("sick", "covid_sick"):
        return "sick"
    if value == "vacation":
        return "vacation"
    return None


@router.post("/admin/set-pto", response_class=HTMLResponse)
async def set_pto(
    request: Request,
    employee_id: int = Form(...),
    work_date: str = Form(...),
    leave_type: str = Form(...),
    leave_h: str = Form(""),
    leave_m: str = Form(""),
    leave_hours: str = Form(""),
    full_day: str = Form(""),
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Manager records approved PTO on one workday. Zero hours clears that day."""
    from urllib.parse import quote

    from app.services.leave_balance import can_request_leave, get_leave_balance, partial_pto_error

    actor = get_current_employee(request, db)
    if not actor or actor.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    back = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"

    def fail(message: str):
        joiner = "&" if "?" in back else "?"
        return RedirectResponse(url=f"{back}{joiner}pto_err={quote(message)}", status_code=303)

    try:
        day = date.fromisoformat(work_date)
    except ValueError:
        return fail("That date is not valid.")
    target = get_target_hours(day)
    if target <= 0:
        return fail("That date is not a workday.")
    try:
        kind = LeaveType(leave_type)
    except ValueError:
        return fail("Pick a PTO type.")

    person = db.query(Employee).filter(Employee.id == employee_id, Employee.is_active == True).first()
    if not person or person.role == Role.customer:
        return fail("That person does not take PTO.")

    if full_day == "1":
        hours = float(target)
    elif str(leave_h).strip() or str(leave_m).strip():
        combined = combine_duration(leave_h or "0", leave_m or "0")
        if combined is None:
            return fail("Minutes must be from 0 to 59.")
        hours = combined
    else:
        try:
            hours = round(float(leave_hours), 2)
        except (TypeError, ValueError):
            return fail("Enter hours and minutes, or choose Full day.")
    if hours < 0 or hours > target + 0.001:
        return fail(f"PTO must be from 0m to {format_duration(target)}.")

    covering = (
        db.query(LeaveRequest)
        .filter(
            LeaveRequest.employee_id == person.id,
            LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
            LeaveRequest.start_date <= day,
            LeaveRequest.end_date >= day,
        )
        .all()
    )
    exact = [row for row in covering if row.start_date == day and row.end_date == day]
    if any(row not in exact for row in covering):
        span = next(row for row in covering if row not in exact)
        return fail(
            f"That day is inside leave from {span.start_date.isoformat()} "
            f"to {span.end_date.isoformat()}. Change it on Leave approvals."
        )

    summary = (
        db.query(DailySummary)
        .filter(DailySummary.employee_id == person.id, DailySummary.date == day)
        .first()
    )
    old_hours = float(summary.leave_hours or 0) if summary else 0.0
    old_type = summary.leave_type.value if summary and summary.leave_type else None
    new_bucket = _pto_bucket(kind.value)
    old_bucket = _pto_bucket(old_type)
    credit_back = 0.0
    if exact and new_bucket:
        for row in exact:
            if _pto_bucket(row.leave_type.value) == new_bucket:
                credit_back += float(target)
    elif not exact and old_bucket == new_bucket:
        credit_back = old_hours

    err = None
    if hours > 0 and hours + 0.001 >= target:
        err = can_request_leave(
            db, person, kind, day, day,
            exclude_request_id=exact[0].id if exact else None,
        )
        if err and new_bucket and "Not enough" in err and credit_back:
            balance = get_leave_balance(db, person, year=day.year)
            if hours <= balance[new_bucket]["remaining"] + credit_back + 0.01:
                err = None
        elif err and exact and "Overlaps" in err:
            err = None
    elif hours > 0 and new_bucket:
        check_old = old_bucket if old_bucket == new_bucket else None
        err = partial_pto_error(
            db, person, new_bucket, day, hours, credit_back, check_old,
        )
    if err:
        return fail(err)

    for row in exact:
        clear_full_day_leave_for_request(db, row)
        row.status = LeaveStatus.rejected
        row.comments = ((row.comments or "").strip() + " Replaced from the timesheet.").strip()
        db.commit()

    if hours <= 0:
        update_daily_summary(db, person.id, day, leave_hours=0, leave_type=None, pto_approved=False)
    elif hours + 0.001 >= target:
        leave = LeaveRequest(
            employee_id=person.id,
            leave_type=kind,
            start_date=day,
            end_date=day,
            status=LeaveStatus.approved,
            approved_by=actor.id,
            comments=f"Entered by {actor.name} on the timesheet.",
        )
        db.add(leave)
        db.commit()
        db.refresh(leave)
        apply_leave_approval(db, leave)
    else:
        update_daily_summary(
            db, person.id, day,
            leave_hours=hours,
            leave_type=kind.value,
            pto_approved=True,
        )

    log_action(
        db, action="set_pto", entity_type="DailySummary",
        entity_id=person.id, employee_id=actor.id,
        new_values={
            "target_employee": person.id,
            "date": day.isoformat(),
            "leave_type": kind.value,
            "leave_hours": hours,
        },
        ip_address=request.client.host if request.client else "",
    )
    return RedirectResponse(url=back, status_code=303)


@router.post("/admin/approve-pto", response_class=HTMLResponse)
async def approve_pto(
    request: Request,
    summary_id: int = Form(...),
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Approve a PTO request. Adds leave_hours to compliance calculation."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    summary = db.query(DailySummary).filter(DailySummary.id == summary_id).first()
    if not summary:
        return RedirectResponse(url=f"/admin/timesheet?week={week}", status_code=303)

    # Capture stats for audit
    old_approved = summary.leave_approved
    hrs = summary.leave_hours
    ltype = summary.leave_type.value if summary.leave_type else "PTO"

    # Approve PTO and recalculate compliance
    update_daily_summary(
        db, summary.employee_id, summary.date,
        pto_approved=True,
    )

    log_action(
        db, action="approve_pto", entity_type="DailySummary",
        entity_id=summary.id, employee_id=employee.id,
        new_values={
            "target_employee": summary.employee_id,
            "date": str(summary.date),
            "leave_approved": True,
            "leave_type": summary.leave_type.value if summary.leave_type else None,
            "leave_hours": summary.leave_hours,
        },
        ip_address=request.client.host if request.client else "",
    )

    redirect_url = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"

    # Notify managers of administrative modification
    import threading
    from app.services.email import send_past_day_modification_email
    from app.services.email_prefs import recipient_emails
    mgr_emails = recipient_emails(db, "admin_notice")
    
    target_employee = db.query(Employee).filter(Employee.id == summary.employee_id).first()
    emp_name = target_employee.name if target_employee else "Unknown Employee"
    
    threading.Thread(
        target=send_past_day_modification_email,
        args=(
            employee.name, emp_name, str(summary.date), 
            "Approve PTO Request", "Approved via timesheet", 
            mgr_emails,
            [
                ("Adjustment", f"{hrs}h {ltype.capitalize()}"),
                ("Approval Status", "Pending → Approved")
            ]
        ),
        daemon=True,
    ).start()

    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/admin/approve-leave-request")
async def admin_approve_leave_request(
    request: Request,
    leave_id: int = Form(...),
    week: str = Form(None),
    db: Session = Depends(get_db),
):
    """Approve a full-day leave request from the timesheet."""
    employee = get_current_employee(request, db)
    if not employee or employee.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    leave = db.query(LeaveRequest).filter(LeaveRequest.id == leave_id).first()
    if leave and leave.status == LeaveStatus.pending:
        old_status = leave.status.value
        leave.status = LeaveStatus.approved
        leave.approved_by = employee.id
        db.commit()

        apply_leave_approval(db, leave)

        log_action(
            db, action="approve_leave_admin", entity_type="LeaveRequest",
            entity_id=leave.id, employee_id=employee.id,
            old_values={"status": old_status},
            new_values={"status": "approved"},
            ip_address=request.client.host if request.client else "",
        )

    redirect_url = f"/admin/timesheet?week={week}" if week else "/admin/timesheet"
    return RedirectResponse(url=redirect_url, status_code=303)


@router.post("/admin/approve-all")
async def approve_all_for_week(
    request: Request,
    week: str = Form(""),
    db: Session = Depends(get_db),
):
    """Approve every pending offset, BEOD, and leave request on this timeline week."""
    actor = get_current_employee(request, db)
    if not actor or actor.role not in (Role.manager, Role.supervisor):
        return RedirectResponse(url="/login", status_code=303)

    try:
        week_start = _monday_of_week(date.fromisoformat(week)) if week else _monday_of_week(date.today())
    except ValueError:
        week_start = _monday_of_week(date.today())
    week_end = week_start + timedelta(days=6)

    people = db.query(Employee).filter(
        Employee.is_active == True,  # noqa: E712
        Employee.role != Role.customer,
        Employee.role != Role.supervisor,
    ).all()
    ids = [person.id for person in people]

    offsets = []
    if ids:
        offsets = db.query(TimeEntry).filter(
            TimeEntry.employee_id.in_(ids),
            TimeEntry.date >= week_start,
            TimeEntry.date <= week_end,
            TimeEntry.offset_approved == False,  # noqa: E712
        ).all()
    for entry in offsets:
        entry.offset_approved = True

    leave_ids = []
    if ids:
        pending_leave = db.query(LeaveRequest).filter(
            LeaveRequest.employee_id.in_(ids),
            LeaveRequest.status == LeaveStatus.pending,
            LeaveRequest.start_date <= week_end,
            LeaveRequest.end_date >= week_start,
        ).all()
        for leave in pending_leave:
            leave.status = LeaveStatus.approved
            leave.approved_by = actor.id
            leave_ids.append(leave.id)
        if pending_leave:
            db.commit()
            for leave in pending_leave:
                apply_leave_approval(db, leave)

    beod_rows = []
    pto_rows = []
    if ids:
        summaries = db.query(DailySummary).filter(
            DailySummary.employee_id.in_(ids),
            DailySummary.date >= week_start,
            DailySummary.date <= week_end,
        ).all()
        for summary in summaries:
            if summary.lunch_end_of_day and not summary.lunch_approved:
                beod_rows.append(summary)
            if summary.leave_hours and not summary.leave_approved:
                pto_rows.append(summary)
    for summary in beod_rows:
        update_daily_summary(
            db, summary.employee_id, summary.date,
            lunch_end_of_day=True, lunch_approved=True,
        )
    for summary in pto_rows:
        db.refresh(summary)
        if summary.leave_hours and not summary.leave_approved:
            update_daily_summary(
                db, summary.employee_id, summary.date,
                pto_approved=True,
            )

    if offsets:
        db.commit()

    log_action(
        db, action="approve_all", entity_type="Timesheet",
        entity_id=None, employee_id=actor.id,
        new_values={
            "week": week_start.isoformat(),
            "offsets": len(offsets),
            "beod": len(beod_rows),
            "leave_requests": len(leave_ids),
            "pto_days": len(pto_rows),
        },
        ip_address=request.client.host if request.client else "",
    )

    return RedirectResponse(url=f"/admin/timesheet?week={week_start.isoformat()}", status_code=303)


# ── Feature Configuration ─────────────────────────────────────────────

@router.get("/admin/config", response_class=HTMLResponse)
async def config_page(request: Request, db: Session = Depends(get_db)):
    """Feature configuration page."""
    employee = get_current_employee(request, db)
    if not employee or employee.role != Role.manager:
        return RedirectResponse(url="/login", status_code=303)

    from app.services.settings import get_all_settings
    settings = get_all_settings(db)

    return templates.TemplateResponse("admin_config.html", {
        "request": request,
        "employee": employee,
        "settings": settings,
        "success": request.query_params.get("saved"),
    })


@router.post("/admin/config", response_class=HTMLResponse)
async def save_config(request: Request, db: Session = Depends(get_db)):
    """Save feature configuration toggles."""
    employee = get_current_employee(request, db)
    if not employee or employee.role != Role.manager:
        return RedirectResponse(url="/login", status_code=303)

    from app.services.settings import set_setting, FEATURE_DEFAULTS

    form = await request.form()

    for key, info in FEATURE_DEFAULTS.items():
        # Check if the existing value is a "boolean" string
        if info["value"] in ("true", "false"):
            # Checkbox: present in form → true, absent → false
            value = "true" if form.get(key) else "false"
        else:
            # Regular text/number input
            value = form.get(key, info["value"])
            if key in (
                "login_surface_checked_in_after",
                "login_surface_checked_in_after_friday",
                "summary_daily_time",
                "summary_weekly_time",
                "missed_entry_time",
            ):
                from app.services.settings import format_hhmm_setting
                value = format_hhmm_setting(str(value or ""))
            elif key == "missed_entry_days":
                digits = "".join(ch for ch in str(value or "") if ch.isdigit())
                number = int(digits) if digits else 14
                value = str(min(60, max(1, number)))
            elif key == "summary_weekly_day":
                day = str(value or "").strip().lower()
                value = day if day in (
                    "monday", "tuesday", "wednesday", "thursday",
                    "friday", "saturday", "sunday",
                ) else "friday"
        set_setting(db, key, value)

    log_action(
        db, action="update_config", entity_type="AppSetting",
        entity_id=None, employee_id=employee.id,
        new_values={k: form.get(k, "off") for k in FEATURE_DEFAULTS},
        ip_address=request.client.host if request.client else "",
    )

    return RedirectResponse(url="/admin/config?saved=1", status_code=303)


# ── Production cutover / cleanup ──────────────────────────────────────

@router.get("/admin/data-reset", response_class=HTMLResponse)
async def data_reset_page(request: Request, db: Session = Depends(get_db)):
    """Manager-only page to clear audit log and demo data before go-live."""
    employee = get_current_employee(request, db)
    if not employee or employee.role != Role.manager:
        return RedirectResponse(url="/login", status_code=303)

    counts = {
        "employees": db.query(Employee).count(),
        "time_entries": db.query(TimeEntry).count(),
        "offsite": db.query(OffsiteEntry).count(),
        "phone": db.query(PhoneSupportEntry).count(),
        "after_hours": db.query(AfterHoursEntry).count(),
        "summaries": db.query(DailySummary).count(),
        "leave": db.query(LeaveRequest).count(),
        "audit": db.query(AuditLog).count(),
        "remote_auth": db.query(RemoteAuthorization).count(),
    }
    return templates.TemplateResponse("admin_data_reset.html", {
        "request": request,
        "employee": employee,
        "counts": counts,
        "message": request.query_params.get("msg"),
        "error": request.query_params.get("err"),
    })


@router.post("/admin/data-reset", response_class=HTMLResponse)
async def data_reset_submit(
    request: Request,
    confirm: str = Form(""),
    clear_audit: str = Form(""),
    clear_time_data: str = Form(""),
    remove_other_employees: str = Form(""),
    db: Session = Depends(get_db),
):
    """
    Destructive cleanup for production cutover.

    - clear_audit: wipe AuditLog
    - clear_time_data: wipe punches, offsite, phone, summaries, leave, remote auth
    - remove_other_employees: delete all employees except the logged-in manager
    """
    employee = get_current_employee(request, db)
    if not employee or employee.role != Role.manager:
        return RedirectResponse(url="/login", status_code=303)

    if confirm.strip().upper() != "RESET":
        return RedirectResponse(
            url="/admin/data-reset?err=Type+RESET+to+confirm",
            status_code=303,
        )

    do_audit = clear_audit.lower() in ("true", "on", "1", "yes")
    do_time = clear_time_data.lower() in ("true", "on", "1", "yes")
    do_emps = remove_other_employees.lower() in ("true", "on", "1", "yes")

    if not (do_audit or do_time or do_emps):
        return RedirectResponse(
            url="/admin/data-reset?err=Select+at+least+one+option",
            status_code=303,
        )

    actions = []
    try:
        if do_time or do_emps:
            # Order matters for FKs
            n = db.query(TimeEntry).delete()
            actions.append(f"time_entries={n}")
            n = db.query(OffsiteEntry).delete()
            actions.append(f"offsite={n}")
            n = db.query(PhoneSupportEntry).delete()
            actions.append(f"phone={n}")
            n = db.query(AfterHoursEntry).delete()
            actions.append(f"after_hours={n}")
            n = db.query(DailySummary).delete()
            actions.append(f"summaries={n}")
            n = db.query(LeaveRequest).delete()
            actions.append(f"leave={n}")
            n = db.query(RemoteAuthorization).delete()
            actions.append(f"remote_auth={n}")

        if do_emps:
            # Keep current manager only
            others = (
                db.query(Employee)
                .filter(Employee.id != employee.id)
                .all()
            )
            for o in others:
                db.delete(o)
            actions.append(f"employees_removed={len(others)}")

        if do_audit:
            n = db.query(AuditLog).delete()
            actions.append(f"audit={n}")

        db.commit()

        # Log a single post-reset breadcrumb (only if we didn't just wipe audit
        # and then have nothing — still write one entry for accountability)
        log_action(
            db,
            action="data_reset",
            entity_type="System",
            entity_id=None,
            employee_id=employee.id,
            new_values={"actions": actions},
            ip_address=request.client.host if request.client else "",
        )
    except Exception as exc:
        db.rollback()
        return RedirectResponse(
            url=f"/admin/data-reset?err={str(exc)[:120]}",
            status_code=303,
        )

    msg = "Completed:+" + "+".join(actions)
    return RedirectResponse(url=f"/admin/data-reset?msg={msg}", status_code=303)

