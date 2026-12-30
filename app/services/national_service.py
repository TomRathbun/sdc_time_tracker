"""Emirati national service. A date range counts as work hours, with no punches."""

from __future__ import annotations

from datetime import date

from sqlalchemy.orm import Session

from app.models import LeaveRequest, LeaveStatus, NationalService
from app.services.leave_balance import count_workdays
from app.services.time_calc import work_week_of


def request_national_service(
    db: Session, employee, start: date, end: date, note: str,
) -> tuple[str | None, NationalService | None]:
    """Create a pending range. Hours count immediately. Returns (error, row)."""
    if work_week_of(employee) != "emirati":
        return "National service is only for Emirati employees.", None
    if end < start:
        return "The end date must be on or after the start date.", None
    if (end - start).days > 366:
        return "A national service range cannot be longer than a year. Split it.", None
    days = count_workdays(start, end)
    if days <= 0:
        return "That range has no workdays. Saturday and Sunday are not national service days.", None
    overlap = (
        db.query(NationalService)
        .filter(
            NationalService.employee_id == employee.id,
            NationalService.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
            NationalService.start_date <= end,
            NationalService.end_date >= start,
        )
        .first()
    )
    if overlap:
        return "Those dates overlap national service that is already recorded.", None
    leave = (
        db.query(LeaveRequest)
        .filter(
            LeaveRequest.employee_id == employee.id,
            LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
            LeaveRequest.start_date <= end,
            LeaveRequest.end_date >= start,
        )
        .first()
    )
    if leave:
        return "Those dates overlap leave. Remove the leave or change the dates.", None
    row = NationalService(
        employee_id=employee.id,
        start_date=start,
        end_date=end,
        status=LeaveStatus.pending,
        comments=(note or "").strip()[:500],
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return None, row


def remove_national_service(db: Session, employee, row_id: int) -> str | None:
    """Remove the employee's own range. Returns an error, or None."""
    row = (
        db.query(NationalService)
        .filter(NationalService.id == row_id, NationalService.employee_id == employee.id)
        .first()
    )
    if row is None:
        return "That national service entry was not found."
    if row.status == LeaveStatus.rejected:
        return "That request was already rejected."
    db.delete(row)
    db.commit()
    return None
