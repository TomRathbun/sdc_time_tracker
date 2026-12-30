"""Emirati national service requests."""

from datetime import date

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import get_current_employee
from app.database import get_db
from app.models import NationalService, Role
from app.services.audit import log_action
from app.services.leave_balance import count_workdays
from app.services.national_service import remove_national_service, request_national_service
from app.services.time_calc import work_week_of
from app.templating import get_templates

router = APIRouter()
templates = get_templates()


def _parse_day(raw: str) -> date | None:
    try:
        return date.fromisoformat((raw or "").strip())
    except ValueError:
        return None


def _page(request, db, employee, error=None, success=None):
    rows = (
        db.query(NationalService)
        .filter(NationalService.employee_id == employee.id)
        .order_by(NationalService.start_date.desc())
        .all()
    )
    return templates.TemplateResponse("national_service.html", {
        "request": request,
        "employee": employee,
        "rows": rows,
        "error": error,
        "success": success,
        "emirati": work_week_of(employee) == "emirati",
    })


@router.get("/time/national-service", response_class=HTMLResponse)
async def national_service_page(request: Request, db: Session = Depends(get_db)):
    employee = get_current_employee(request, db)
    if not employee or employee.role == Role.customer:
        return RedirectResponse(url="/login", status_code=303)
    return _page(request, db, employee, success=request.query_params.get("ok") or None)


@router.post("/time/national-service", response_class=HTMLResponse)
async def national_service_submit(
    request: Request,
    start_date: str = Form(...),
    end_date: str = Form(...),
    comments: str = Form(""),
    db: Session = Depends(get_db),
):
    employee = get_current_employee(request, db)
    if not employee or employee.role == Role.customer:
        return RedirectResponse(url="/login", status_code=303)
    start = _parse_day(start_date)
    end = _parse_day(end_date)
    if start is None or end is None:
        return _page(request, db, employee, error="Enter a start date and an end date.")
    error, row = request_national_service(db, employee, start, end, comments)
    if error:
        return _page(request, db, employee, error=error)
    days = count_workdays(start, end)
    log_action(
        db, action="national_service", entity_type="NationalService",
        entity_id=row.id, employee_id=employee.id,
        new_values={"start": start.isoformat(), "end": end.isoformat(), "workdays": days},
        ip_address=request.client.host if request.client else "",
    )
    _notify_managers(db, employee, start, end, days)
    return RedirectResponse(url="/time/national-service?ok=Recorded.+The+hours+count+now.", status_code=303)


@router.post("/time/national-service/remove", response_class=HTMLResponse)
async def national_service_remove(
    request: Request,
    entry_id: int = Form(...),
    db: Session = Depends(get_db),
):
    employee = get_current_employee(request, db)
    if not employee or employee.role == Role.customer:
        return RedirectResponse(url="/login", status_code=303)
    error = remove_national_service(db, employee, entry_id)
    if error:
        return _page(request, db, employee, error=error)
    log_action(
        db, action="national_service_remove", entity_type="NationalService",
        entity_id=entry_id, employee_id=employee.id,
        ip_address=request.client.host if request.client else "",
    )
    return RedirectResponse(url="/time/national-service?ok=Removed", status_code=303)


def _notify_managers(db, employee, start: date, end: date, days: int) -> None:
    import threading
    from app.services.email import send_past_day_modification_email
    from app.services.email_prefs import recipient_emails
    threading.Thread(
        target=send_past_day_modification_email,
        args=(
            employee.name,
            employee.name,
            f"{start.isoformat()} to {end.isoformat()}",
            "National service",
            f"{days} workdays. The hours count as work. No check-in.",
            recipient_emails(db, "admin_notice"),
            [("Workdays", str(days))],
        ),
        daemon=True,
    ).start()
