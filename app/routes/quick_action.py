"""Quick check-in / check-out routes — PIN-verified, no session required."""

import logging
import math
from datetime import date, datetime, timedelta

from fastapi import APIRouter, Request, Depends, Form
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session

from app.database import get_db
from app.auth import PIN_LOCKED_MESSAGE, check_pin_attempt
from app.config import BEOD_MINIMUM_HOURS, PAST_DAY_MAX_LOOKBACK_DAYS
from app.models import Employee, TimeEntry, EntryType, LocationType, OffsiteEntry, PhoneSupportEntry, AfterHoursEntry, DailySummary
from app.services.time_calc import (
    update_daily_summary, get_target_hours, friday_required_hours,
    calculate_clock_hours, calculate_offsite_hours, calculate_phone_hours,
    beod_offered_on, normalize_beod_length, format_beod_length,
    remember_beod_pref, after_hours_window,
)
from app.services.time_state import (
    can_check_in, can_check_out, can_recheckout, current_status,
    last_checkout_entry, STATUS_CHECKED_IN, STATUS_CHECKED_OUT,
    RETURN_CHECKIN_COMMENT, RECHECKOUT_COMMENT, validate_offsite_range,
    close_open_offsites, depart_for_offsite,
    latest_checkin_entry, validate_checkin_correction, apply_checkin_correction,
)
from app.services.time_offset import (
    offset_approved_default,
    get_comment_threshold_minutes,
    offset_minutes,
    needs_offset_approval,
)
from app.services.audit import log_action
from app.services.settings import get_bool_setting

router = APIRouter(prefix="/api")
logger = logging.getLogger(__name__)


def _pin_denied(emp, pin: str):
    """Return a JSON error when the PIN check fails or the account is locked."""
    error = check_pin_attempt(emp, pin)
    if error:
        status = 429 if error == PIN_LOCKED_MESSAGE else 401
        return JSONResponse({"ok": False, "error": error}, status_code=status)
    if emp.pin_needs_reset:
        return JSONResponse(
            {"ok": False, "error": "Sign in and choose a new PIN first."},
            status_code=403,
        )
    return None


def round_down_5(dt: datetime) -> datetime:
    """Round a datetime DOWN to the nearest 5-minute mark.
    e.g. 06:23 → 06:20, 06:25 → 06:25
    """
    new_minute = (dt.minute // 5) * 5
    return dt.replace(minute=new_minute, second=0, microsecond=0)


def round_up_5(dt: datetime) -> datetime:
    """Round a datetime UP to the nearest 5-minute mark.
    e.g. 15:16 → 15:20, 15:20 → 15:20
    """
    if dt.minute % 5 == 0 and dt.second == 0:
        return dt.replace(second=0, microsecond=0)
    new_minute = math.ceil(dt.minute / 5) * 5
    if new_minute >= 60:
        # Roll over to next hour
        return (dt.replace(minute=0, second=0, microsecond=0)
                + timedelta(hours=1))
    return dt.replace(minute=new_minute, second=0, microsecond=0)


def _parse_hhmm(value: str):
    """Parse 'HH:MM' into (hour, minute), or None if blank/invalid."""
    text = (value or "").strip()
    if not text:
        return None
    parts = text.split(":")
    if len(parts) != 2:
        return None
    try:
        hour, minute = int(parts[0]), int(parts[1])
    except ValueError:
        return None
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def resolve_quick_declared(db: Session, now: datetime, declared_hhmm: str, anchor: datetime | None = None):
    """Turn an optional quick-screen time into a declared datetime.

    Returns (datetime, None) or (None, error).
    Blank means "use the automatic rounding" — caller keeps its default.
    A supplied time must be today, on a 5-minute mark, and within
    comment_threshold_minutes of the time that would have been recorded
    (rounded down on check-in, rounded up on check-out).
    """
    parsed = _parse_hhmm(declared_hhmm)
    if parsed is None:
        if (declared_hhmm or "").strip():
            return None, "Time must be HH:MM."
        return None, None
    hour, minute = parsed
    if minute % 5 != 0:
        return None, "Time must be in 5-minute steps."
    declared = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if declared.date() != now.date():
        return None, "Quick check can only record a time today."
    base = anchor or now
    threshold = get_comment_threshold_minutes(db)
    if offset_minutes(declared, base) > threshold:
        return None, (
            f"Quick check can only move the time by up to {threshold} minutes "
            f"from {base.strftime('%H:%M')}. Sign in to record a larger change."
        )
    return declared, None


def _parse_same_day_hhmm(now: datetime, raw: str):
    """Parse HH:MM into a datetime on now's date. (datetime, None) or (None, error)."""
    parsed = _parse_hhmm(raw)
    if parsed is None:
        return None, "Time must be HH:MM."
    hour, minute = parsed
    if minute % 5 != 0:
        return None, "Time must be in 5-minute steps."
    return now.replace(hour=hour, minute=minute, second=0, microsecond=0), None


@router.post("/quick-fix-checkin")
async def quick_fix_checkin(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    declared_time: str = Form(""),
    db: Session = Depends(get_db),
):
    """Move today's latest check-in. Does not change when they punched.

    A small miss (forgot to subtract 10 minutes) stays inside the no-reason
    window measured from the original punch. A larger move has to be done
    signed-in, with a reason.
    """
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()
    denied = _pin_denied(emp, pin)
    if denied:
        return denied

    now = datetime.now()
    today = date.today()
    entry = latest_checkin_entry(db, emp.id, today)
    if entry is None:
        return JSONResponse({"ok": False, "error": "No check-in to change today."}, status_code=400)

    new_time, time_err = _parse_same_day_hhmm(now, declared_time)
    if time_err:
        return JSONResponse({"ok": False, "error": time_err}, status_code=400)

    range_err = validate_checkin_correction(db, entry, new_time, now)
    if range_err:
        return JSONResponse({"ok": False, "error": range_err}, status_code=400)

    if needs_offset_approval(db, new_time, entry.submission_time):
        threshold = get_comment_threshold_minutes(db)
        return JSONResponse({
            "ok": False,
            "error": (
                f"That is more than {threshold} minutes from the punch "
                f"at {entry.submission_time.strftime('%H:%M')}. "
                "Sign in and use Fix check-in to record a reason."
            ),
        }, status_code=400)

    old = apply_checkin_correction(db, entry, new_time)
    entry.offset_approved = True
    db.commit()
    summary = update_daily_summary(db, emp.id, today)
    log_action(
        db, action="fix_checkin", entity_type="TimeEntry",
        entity_id=entry.id, employee_id=emp.id,
        new_values={
            "old_declared": str(old),
            "declared_time": str(new_time),
            "submission_time": str(entry.submission_time),
        },
        ip_address=request.client.host if request.client else "",
    )
    return JSONResponse({
        "ok": True,
        "message": (
            f"Check-in moved from {old.strftime('%H:%M')} to {new_time.strftime('%H:%M')}"
            f" · {summary.total_hours}h FOSC"
        ),
        "time": new_time.strftime("%H:%M"),
        "fosc_hours": summary.total_hours,
    })


def _note_adjusted(comment: str, adjusted: bool) -> str:
    if adjusted and "(adjusted)" not in comment:
        return comment + " (adjusted)"
    return comment


def _had_checkout_today(db: Session, emp_id: int, today: date) -> bool:
    return last_checkout_entry(db, emp_id, today) is not None


@router.get("/quick-clock")
async def quick_clock(db: Session = Depends(get_db)):
    """Server clock plus the default rounded punch and the no-reason window."""
    now = datetime.now()
    return JSONResponse({
        "now": now.strftime("%H:%M:%S"),
        "checkin_time": round_down_5(now).strftime("%H:%M"),
        "checkout_time": round_up_5(now).strftime("%H:%M"),
        "threshold_minutes": get_comment_threshold_minutes(db),
    })


@router.post("/quick-checkin")
async def quick_checkin(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    declared_time: str = Form(""),
    db: Session = Depends(get_db),
):
    """Quick check-in: verify PIN, record rounded-down time.

    After a checkout the same day this is a return punch (called back).
    """
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()

    denied = _pin_denied(emp, pin)
    if denied:
        return denied

    now = datetime.now()
    today = date.today()

    state_err = can_check_in(db, emp.id, today)
    if state_err:
        return JSONResponse({"ok": False, "error": state_err}, status_code=400)

    chosen, time_err = resolve_quick_declared(db, now, declared_time, anchor=round_down_5(now))
    if time_err:
        return JSONResponse({"ok": False, "error": time_err}, status_code=400)
    adjusted = chosen is not None
    rounded_time = chosen if adjusted else round_down_5(now)
    returning = _had_checkout_today(db, emp.id, today)

    # Prevent check-in from being earlier than the last check-out
    last_checkout = last_checkout_entry(db, emp.id, today)
    if last_checkout and rounded_time < last_checkout.declared_time:
        if adjusted:
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "Check-in cannot be earlier than your last check-out "
                        f"({last_checkout.declared_time.strftime('%H:%M')})."
                    ),
                },
                status_code=400,
            )
        rounded_time = last_checkout.declared_time

    comment = RETURN_CHECKIN_COMMENT if returning else "Quick check-in"
    entry = TimeEntry(
        employee_id=emp.id,
        date=today,
        declared_time=rounded_time,
        submission_time=now,
        entry_type=EntryType.check_in,
        location_type=LocationType.office,
        is_remote=False,
        comments=_note_adjusted(comment, adjusted),
        offset_approved=True if returning else offset_approved_default(db, rounded_time, now),
    )
    db.add(entry)
    closed = close_open_offsites(db, emp.id, today, rounded_time)
    db.commit()

    update_daily_summary(db, emp.id, today)

    log_action(
        db, action="quick_return" if returning else "quick_checkin",
        entity_type="TimeEntry",
        entity_id=entry.id, employee_id=emp.id,
        new_values={
            "declared_time": str(rounded_time),
            "submission_time": str(now),
            "returning": returning,
            "offsite_closed": [
                {"location": row.location, "start": row.start_time.strftime("%H:%M")}
                for row in closed
            ],
        },
        ip_address=request.client.host if request.client else "",
    )

    # Morning check-in email only on the first punch of the day.
    # Copy the address first. The mail thread must not use the database row.
    from app.services.settings import get_bool_setting
    from app.services.email_prefs import wants_email
    mail_to = (emp.email or "").strip()
    if mail_to and get_bool_setting(db, "checkin_email_enabled") and not returning and wants_email(emp, "checkin"):
        from app.services.email import queue_checkin_email
        from app.services.time_calc import checkin_notice
        from app.models import LeaveRequest, LeaveStatus

        target_hrs = friday_required_hours(db, emp.id, today)
        expected_checkout = rounded_time + timedelta(hours=target_hrs)
        notice = checkin_notice(db, emp, rounded_time)

        cutoff = today + timedelta(days=14)
        leaves = db.query(LeaveRequest).filter(
            LeaveRequest.employee_id == emp.id,
            LeaveRequest.start_date <= cutoff,
            LeaveRequest.end_date >= today,
            LeaveRequest.status == LeaveStatus.approved,
        ).all()
        upcoming_leave = [
            {
                "start_date": lv.start_date.strftime("%b %d"),
                "end_date": lv.end_date.strftime("%b %d"),
                "leave_type": lv.leave_type.value,
            }
            for lv in leaves
        ]

        queue_checkin_email(emp.name, mail_to, rounded_time, expected_checkout, upcoming_leave, notice)
    elif not returning and not mail_to:
        logger.info("Check-in mail skipped for %s: no email saved on that person", emp.name)

    if returning:
        msg = f"Returned at {rounded_time.strftime('%H:%M')} — check out when the extra work is done"
    else:
        msg = f"Checked in at {rounded_time.strftime('%H:%M')}"
    if closed:
        bits = ", ".join(
            f"{row.location} {row.start_time.strftime('%H:%M')}–{row.end_time.strftime('%H:%M')}"
            for row in closed
        )
        msg = f"Checked in at {rounded_time.strftime('%H:%M')}. Offsite ended: {bits}"

    return JSONResponse({
        "ok": True,
        "message": msg,
        "time": rounded_time.strftime("%H:%M"),
        "returning": returning,
    })


def _checkout_preview_payload(db: Session, emp_id: int, checkout_time: datetime = None) -> dict:
    """Hours/time that will be recorded for a quick checkout right now."""
    today = date.today()
    now = datetime.now()
    if checkout_time is None:
        checkout_time = round_up_5(now)
    status = current_status(db, emp_id, today)
    is_recheckout = status == STATUS_CHECKED_OUT

    entries = (
        db.query(TimeEntry)
        .filter(TimeEntry.employee_id == emp_id, TimeEntry.date == today)
        .order_by(TimeEntry.declared_time)
        .all()
    )
    offsites = (
        db.query(OffsiteEntry)
        .filter(OffsiteEntry.employee_id == emp_id, OffsiteEntry.date == today)
        .all()
    )
    phones = (
        db.query(PhoneSupportEntry)
        .filter(PhoneSupportEntry.employee_id == emp_id, PhoneSupportEntry.date == today)
        .all()
    )

    last_co = last_checkout_entry(db, emp_id, today)
    open_checkin = None
    if not is_recheckout:
        for e in reversed(entries):
            if e.entry_type == EntryType.check_in:
                open_checkin = e
                break
            if e.entry_type == EntryType.check_out:
                break

    clock = calculate_clock_hours(entries)
    session_hours = 0.0
    session_start = None
    if is_recheckout and last_co:
        session_start = last_co.declared_time
        session_hours = max(
            0.0,
            (checkout_time - last_co.declared_time).total_seconds() / 3600.0,
        )
        clock = round(clock + session_hours, 2)
    elif open_checkin:
        session_start = open_checkin.declared_time
        session_hours = max(
            0.0,
            (checkout_time - open_checkin.declared_time).total_seconds() / 3600.0,
        )
        clock = round(clock + session_hours, 2)

    offsite_h = calculate_offsite_hours(offsites)
    phone_h = calculate_phone_hours(phones)
    work = round(clock + offsite_h + phone_h, 2)
    target = get_target_hours(today)
    beod_eligible = work >= BEOD_MINIMUM_HOURS
    beod_offered = beod_offered_on(today)
    beod_blanket = get_bool_setting(db, "beod_blanket_approval")
    fosc_without = work
    fosc_with = round(work + 1.0, 2) if beod_eligible else work

    from app.models import DailySummary
    summary = db.query(DailySummary).filter(
        DailySummary.employee_id == emp_id,
        DailySummary.date == today,
    ).first()
    beod_already = bool(summary and summary.lunch_end_of_day)

    if is_recheckout:
        state_err = can_recheckout(db, emp_id, today, checkout_time)
    else:
        state_err = can_check_out(db, emp_id, today, declared_time=checkout_time)

    return {
        "ok": state_err is None,
        "error": state_err,
        "recheckout": is_recheckout,
        "checkout_time": checkout_time.strftime("%H:%M"),
        "checkin_time": session_start.strftime("%H:%M") if session_start else None,
        "last_checkout_time": last_co.declared_time.strftime("%H:%M") if last_co else None,
        "session_hours": round(session_hours, 2),
        "clock_hours": clock,
        "offsite_hours": offsite_h,
        "phone_hours": phone_h,
        "fosc_hours": fosc_without,
        "fosc_with_beod": fosc_with,
        "target_hours": target,
        "beod_eligible": beod_eligible,
        "beod_offered": beod_offered,
        "beod_minimum_hours": BEOD_MINIMUM_HOURS,
        "beod_blanket": beod_blanket,
        "beod_already": beod_already,
    }


@router.post("/checkout-preview")
async def checkout_preview(
    employee_id: int = Form(...),
    pin: str = Form(...),
    time: str = Form(""),
    db: Session = Depends(get_db),
):
    """Preview quick-checkout time and FOSC hours after a PIN check.

    Optional `time` (HH:MM) previews an adjusted punch inside the no-reason window.
    """
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()
    denied = _pin_denied(emp, pin)
    if denied:
        return denied
    override = None
    if (time or "").strip():
        now = datetime.now()
        override, time_err = resolve_quick_declared(db, now, time, anchor=round_up_5(now))
        if time_err:
            return JSONResponse({"ok": False, "error": time_err}, status_code=400)
    return JSONResponse(_checkout_preview_payload(db, emp.id, override))


def _remember_quick_beod(db: Session, emp: Employee, today: date, claim: bool, hours) -> None:
    """Save the kiosk choice unless BEOD was already on the day and the box was hidden."""
    if not beod_offered_on(today):
        return
    if not claim:
        existing = db.query(DailySummary).filter(
            DailySummary.employee_id == emp.id,
            DailySummary.date == today,
        ).first()
        if existing and existing.lunch_end_of_day:
            return
    remember_beod_pref(emp, claim, hours, today)


def _beod_status_note(claim_beod: bool, requested, summary, db: Session) -> str:
    """Suffix for the checkout toast describing the BEOD credit."""
    if not claim_beod:
        return ""
    length = format_beod_length(summary.beod_hours or requested or 1)
    if summary.beod_hours:
        return f" (BEOD +{length} applied)"
    if not get_bool_setting(db, "beod_blanket_approval"):
        asked = format_beod_length(requested or 1)
        return f" (BEOD {asked} requested — pending approval)"
    return f" (BEOD claimed but under {BEOD_MINIMUM_HOURS:g}h worked — no credit)"


def _record_recheckout(
    db: Session,
    emp: Employee,
    today: date,
    now: datetime,
    rounded_time: datetime,
    claim_beod: bool,
    beod_hours: float | None,
    request: Request,
    adjusted: bool = False,
):
    """Insert return check-in at last checkout + new checkout at rounded_time."""
    last_co = last_checkout_entry(db, emp.id, today)
    return_time = last_co.declared_time

    return_ci = TimeEntry(
        employee_id=emp.id,
        date=today,
        declared_time=return_time,
        submission_time=now,
        entry_type=EntryType.check_in,
        location_type=LocationType.office,
        is_remote=False,
        comments=RETURN_CHECKIN_COMMENT,
        offset_approved=True,  # synthetic punch at previous out; not a declared offset
    )
    checkout = TimeEntry(
        employee_id=emp.id,
        date=today,
        declared_time=rounded_time,
        submission_time=now,
        entry_type=EntryType.check_out,
        location_type=LocationType.office,
        is_remote=False,
        comments=_note_adjusted(
            RECHECKOUT_COMMENT + (
                f" + BEOD {format_beod_length(beod_hours or 1)}" if claim_beod else ""
            ),
            adjusted,
        ),
        offset_approved=offset_approved_default(db, rounded_time, now),
    )
    db.add(return_ci)
    db.add(checkout)
    db.commit()

    _remember_quick_beod(db, emp, today, claim_beod, beod_hours)
    beod_approved = claim_beod and get_bool_setting(db, "beod_blanket_approval")
    summary = update_daily_summary(
        db, emp.id, today,
        lunch_end_of_day=claim_beod,
        lunch_approved=beod_approved,
        beod_requested_hours=beod_hours if claim_beod else None,
    )

    extra_h = round((rounded_time - return_time).total_seconds() / 3600.0, 2)
    log_action(
        db, action="quick_recheckout", entity_type="TimeEntry",
        entity_id=checkout.id, employee_id=emp.id,
        new_values={
            "return_time": str(return_time),
            "declared_time": str(rounded_time),
            "submission_time": str(now),
            "extra_hours": extra_h,
            "beod": claim_beod,
            "beod_hours": beod_hours if claim_beod else 0,
            "beod_auto_approved": beod_approved,
        },
        ip_address=request.client.host if request.client else "",
    )
    return summary, extra_h, return_time


@router.post("/quick-checkout")
async def quick_checkout(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    beod: str = Form("false"),
    beod_hours: str = Form("1"),
    declared_time: str = Form(""),
    db: Session = Depends(get_db),
):
    """Quick check-out: verify PIN, record rounded-up time; optional BEOD claim.

    If already checked out, records a re-checkout extra session from the last
    checkout until now (boss called you back).
    """
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()

    denied = _pin_denied(emp, pin)
    if denied:
        return denied

    today = date.today()
    now = datetime.now()
    chosen, time_err = resolve_quick_declared(db, now, declared_time, anchor=round_up_5(now))
    if time_err:
        return JSONResponse({"ok": False, "error": time_err}, status_code=400)
    adjusted = chosen is not None
    rounded_time = chosen if adjusted else round_up_5(now)
    claim_beod = str(beod).lower() in ("true", "1", "on", "yes")
    if not beod_offered_on(today):
        claim_beod = False
    requested_beod = normalize_beod_length(beod_hours) if claim_beod else None
    status = current_status(db, emp.id, today)

    if status == STATUS_CHECKED_OUT:
        state_err = can_recheckout(db, emp.id, today, rounded_time)
        if state_err:
            return JSONResponse({"ok": False, "error": state_err}, status_code=400)
        summary, extra_h, return_time = _record_recheckout(
            db, emp, today, now, rounded_time, claim_beod, requested_beod, request, adjusted,
        )
        msg = (
            f"Re-checked out at {rounded_time.strftime('%H:%M')} "
            f"(+{extra_h}h extra from {return_time.strftime('%H:%M')}) "
            f"· {summary.total_hours}h FOSC"
        )
        msg += _beod_status_note(claim_beod, requested_beod, summary, db)
        return JSONResponse({
            "ok": True,
            "message": msg,
            "time": rounded_time.strftime("%H:%M"),
            "fosc_hours": summary.total_hours,
            "recheckout": True,
            "extra_hours": extra_h,
        })

    state_err = can_check_out(db, emp.id, today, declared_time=rounded_time)
    if state_err:
        return JSONResponse({"ok": False, "error": state_err}, status_code=400)

    entry = TimeEntry(
        employee_id=emp.id,
        date=today,
        declared_time=rounded_time,
        submission_time=now,
        entry_type=EntryType.check_out,
        location_type=LocationType.office,
        is_remote=False,
        comments=_note_adjusted(
            "Quick check-out" + (
                f" + BEOD {format_beod_length(requested_beod or 1)}" if claim_beod else ""
            ),
            adjusted,
        ),
        offset_approved=offset_approved_default(db, rounded_time, now),
    )
    db.add(entry)
    db.commit()

    _remember_quick_beod(db, emp, today, claim_beod, requested_beod if claim_beod else beod_hours)
    beod_approved = claim_beod and get_bool_setting(db, "beod_blanket_approval")
    summary = update_daily_summary(
        db, emp.id, today,
        lunch_end_of_day=claim_beod,
        lunch_approved=beod_approved,
        beod_requested_hours=requested_beod,
    )

    log_action(
        db, action="quick_checkout", entity_type="TimeEntry",
        entity_id=entry.id, employee_id=emp.id,
        new_values={
            "declared_time": str(rounded_time),
            "submission_time": str(now),
            "beod": claim_beod,
            "beod_hours": requested_beod or 0,
            "beod_auto_approved": beod_approved,
        },
        ip_address=request.client.host if request.client else "",
    )

    msg = f"Checked out at {rounded_time.strftime('%H:%M')} · {summary.total_hours}h FOSC"
    msg += _beod_status_note(claim_beod, requested_beod, summary, db)

    return JSONResponse({
        "ok": True,
        "message": msg,
        "time": rounded_time.strftime("%H:%M"),
        "fosc_hours": summary.total_hours,
        "recheckout": False,
    })


def _clock_on(today: date, raw: str):
    """Parse 'HH:MM' into a datetime on today, or None if invalid."""
    text = (raw or "").strip()
    try:
        hour_s, minute_s = text.split(":")
        hour, minute = int(hour_s), int(minute_s)
    except ValueError:
        return None
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        return None
    return datetime(today.year, today.month, today.day, hour, minute)


@router.post("/quick-offsite")
async def quick_offsite(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    location: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    comments: str = Form(""),
    beod: str = Form("false"),
    beod_hours: str = Form("1"),
    until_return: str = Form("false"),
    db: Session = Depends(get_db),
):
    """PIN-verified offsite block from the login list. Optional BEOD claim.

    If still checked in, also checks out at the offsite start.
    A blank end stays open until the next check-in.
    """
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()
    denied = _pin_denied(emp, pin)
    if denied:
        return denied

    place = " ".join((location or "").split())
    if not place:
        return JSONResponse({"ok": False, "error": "Enter where you worked."}, status_code=400)
    if len(place) > 200:
        return JSONResponse({"ok": False, "error": "Location is too long."}, status_code=400)

    today = date.today()
    now = datetime.now()
    start = _clock_on(today, start_time)
    if start is None:
        return JSONResponse({"ok": False, "error": "Enter a start time."}, status_code=400)
    open_ended = str(until_return).lower() in ("true", "1", "on", "yes") or not (end_time or "").strip()
    end = None
    if not open_ended:
        end = _clock_on(today, end_time)
        if end is None:
            return JSONResponse({"ok": False, "error": "Enter an end time, or leave it open until you check back in."}, status_code=400)

    was_in = current_status(db, emp.id, today) == STATUS_CHECKED_IN
    depart_err = depart_for_offsite(
        db, emp.id, today, start, now,
        offset_approved=offset_approved_default(db, start, now),
    )
    if depart_err:
        return JSONResponse({"ok": False, "error": depart_err}, status_code=400)

    range_err = validate_offsite_range(db, emp.id, today, start, end)
    if range_err:
        db.rollback()
        return JSONResponse({"ok": False, "error": range_err}, status_code=400)

    note = (comments or "").strip()
    entry = OffsiteEntry(
        employee_id=emp.id,
        date=today,
        location=place,
        start_time=start,
        end_time=end,
        comments=note,
        submission_time=now,
        needs_review=True,
    )
    db.add(entry)
    db.commit()

    claim_beod = str(beod).lower() in ("true", "1", "on", "yes") and beod_offered_on(today)
    requested_beod = normalize_beod_length(beod_hours) if claim_beod else None
    _remember_quick_beod(db, emp, today, claim_beod, beod_hours)
    beod_approved = claim_beod and get_bool_setting(db, "beod_blanket_approval")
    summary = update_daily_summary(
        db, emp.id, today,
        lunch_end_of_day=claim_beod,
        lunch_approved=beod_approved,
        beod_requested_hours=requested_beod,
    )

    hours = round((end - start).total_seconds() / 3600.0, 2) if end else 0
    log_action(
        db, action="quick_offsite", entity_type="OffsiteEntry",
        entity_id=entry.id, employee_id=emp.id,
        new_values={
            "location": place,
            "start_time": str(start),
            "end_time": str(end) if end else "",
            "open_ended": end is None,
            "checked_out_for_offsite": was_in,
            "hours": hours,
            "comments": note,
            "beod": claim_beod,
            "beod_hours": requested_beod or 0,
        },
        ip_address=request.client.host if request.client else "",
    )

    if was_in and end:
        msg = (
            f"Checked out at {start.strftime('%H:%M')}. "
            f"Offsite {start.strftime('%H:%M')}–{end.strftime('%H:%M')} at {place}"
        )
    elif was_in:
        msg = (
            f"Checked out at {start.strftime('%H:%M')}. "
            f"Offsite started at {place}. Check in when you get back to set the end."
        )
    elif end:
        msg = (
            f"Offsite {start.strftime('%H:%M')}–{end.strftime('%H:%M')} "
            f"at {place}"
        )
    else:
        msg = (
            f"Offsite started at {start.strftime('%H:%M')} at {place}. "
            "Check in when you get back to set the end."
        )
    msg += f" · {summary.total_hours}h FOSC"
    msg += _beod_status_note(claim_beod, requested_beod, summary, db)
    return JSONResponse({
        "ok": True,
        "message": msg,
        "fosc_hours": summary.total_hours,
    })


_QUICK_PHONE_HOURS = (0.25, 0.5, 0.75, 1.0, 1.5, 2.0, 3.0, 4.0)


def _quick_phone_hours(raw: str):
    try:
        hours = round(float(raw), 2)
    except (TypeError, ValueError):
        return None
    for allowed in _QUICK_PHONE_HOURS:
        if abs(hours - allowed) < 0.01:
            return allowed
    return None


def _phone_length_label(hours: float) -> str:
    minutes = int(round(hours * 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes % 60 == 0:
        return f"{minutes // 60}h"
    return f"{hours:g}h"


@router.post("/quick-phone")
async def quick_phone(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    hours: str = Form("0.5"),
    comments: str = Form(""),
    entry_date: str = Form(""),
    db: Session = Depends(get_db),
):
    """PIN-verified phone-support hours. Does not punch in or out.

    Defaults to today. A night call is usually entered the next morning,
    so the dialog may send yesterday or another day inside the lookback.
    """
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()
    denied = _pin_denied(emp, pin)
    if denied:
        return denied

    length = _quick_phone_hours(hours)
    if length is None:
        return JSONResponse({"ok": False, "error": "Pick a call length."}, status_code=400)

    note = " ".join((comments or "").split())
    if len(note) > 500:
        return JSONResponse({"ok": False, "error": "Notes are too long."}, status_code=400)

    today = date.today()
    work_date = today
    if (entry_date or "").strip():
        try:
            work_date = date.fromisoformat(entry_date.strip())
        except ValueError:
            return JSONResponse({"ok": False, "error": "Pick the day of the call."}, status_code=400)
    if work_date > today:
        return JSONResponse({"ok": False, "error": "Cannot log a phone call in the future."}, status_code=400)
    if work_date < today - timedelta(days=PAST_DAY_MAX_LOOKBACK_DAYS):
        return JSONResponse({
            "ok": False,
            "error": f"Phone calls can only be logged for the last {PAST_DAY_MAX_LOOKBACK_DAYS} days.",
        }, status_code=400)

    now = datetime.now()
    entry = PhoneSupportEntry(
        employee_id=emp.id,
        date=work_date,
        hours=length,
        comments=note,
        submission_time=now,
    )
    db.add(entry)
    db.commit()

    summary = update_daily_summary(db, emp.id, work_date)
    log_action(
        db, action="quick_phone", entity_type="PhoneSupportEntry",
        entity_id=entry.id, employee_id=emp.id,
        new_values={"date": str(work_date), "hours": length, "comments": note},
        ip_address=request.client.host if request.client else "",
    )

    label = _phone_length_label(length)
    when = "today" if work_date == today else work_date.strftime("%a %d %b")
    msg = f"Logged {label} phone call for {when}"
    if note:
        msg += f" — {note}"
    msg += f" · {summary.total_hours}h FOSC"
    return JSONResponse({
        "ok": True,
        "message": msg,
        "phone_hours": length,
        "date": str(work_date),
        "fosc_hours": summary.total_hours,
    })


@router.post("/quick-after-hours")
async def quick_after_hours(
    request: Request,
    employee_id: int = Form(...),
    pin: str = Form(...),
    location: str = Form("home"),
    hours: str = Form(""),
    entry_date: str = Form(""),
    start_time: str = Form(""),
    end_time: str = Form(""),
    comments: str = Form(""),
    db: Session = Depends(get_db),
):
    """PIN-verified after-hours support. Does not check in or out."""
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()
    denied = _pin_denied(emp, pin)
    if denied:
        return denied

    today = date.today()
    work_date = today
    if (entry_date or "").strip():
        try:
            work_date = date.fromisoformat(entry_date.strip())
        except ValueError:
            return JSONResponse({"ok": False, "error": "Pick the day you were called."}, status_code=400)
    if work_date > today:
        return JSONResponse({"ok": False, "error": "Cannot log after-hours support in the future."}, status_code=400)
    if work_date < today - timedelta(days=PAST_DAY_MAX_LOOKBACK_DAYS):
        return JSONResponse({
            "ok": False,
            "error": f"After-hours support can only be logged for the last {PAST_DAY_MAX_LOOKBACK_DAYS} days.",
        }, status_code=400)

    place = (location or "").strip().lower()
    if place not in ("home", "sdc"):
        return JSONResponse({"ok": False, "error": "Pick Home or SDC."}, status_code=400)
    note = " ".join((comments or "").split())
    if len(note) > 500:
        return JSONResponse({"ok": False, "error": "Notes are too long."}, status_code=400)

    start = end = None
    if place == "home":
        try:
            length = round(float(hours), 2)
        except (TypeError, ValueError):
            return JSONResponse({"ok": False, "error": "Enter how long."}, status_code=400)
        if length < 0.25 or length > 24:
            return JSONResponse({"ok": False, "error": "Hours must be from 0.25 to 24."}, status_code=400)
    else:
        def _clock(raw: str):
            text = (raw or "").strip()
            try:
                hour, minute = text.split(":", 1)
                return datetime.combine(
                    work_date,
                    datetime.strptime(f"{int(hour):02d}:{int(minute):02d}", "%H:%M").time(),
                )
            except (TypeError, ValueError):
                return None
        start = _clock(start_time)
        end = _clock(end_time)
        if start is None or end is None:
            return JSONResponse({
                "ok": False,
                "error": "Enter when you were told to head in, and when you got back.",
            }, status_code=400)
        window = after_hours_window(work_date, start, end)
        if isinstance(window, str):
            return JSONResponse({"ok": False, "error": window}, status_code=400)
        start, end, length = window

    entry = AfterHoursEntry(
        employee_id=emp.id,
        date=work_date,
        location=place,
        hours=length,
        start_time=start,
        end_time=end,
        comments=note,
        submission_time=datetime.now(),
    )
    db.add(entry)
    db.commit()
    summary = update_daily_summary(db, emp.id, work_date)
    from app.services.audit import log_action
    log_action(
        db, action="quick_after_hours", entity_type="AfterHoursEntry",
        entity_id=entry.id, employee_id=emp.id,
        new_values={"date": str(work_date), "location": place, "hours": length, "comments": note},
        ip_address=request.client.host if request.client else "",
    )
    when = "today" if work_date == today else work_date.strftime("%a %d %b")
    where = "at home" if place == "home" else "at SDC"
    span = f" {start.strftime('%H:%M')}–{end.strftime('%H:%M')}" if start and end else ""
    msg = f"Logged {length:g}h after-hours {where}{span} for {when}"
    if note:
        msg += f" — {note}"
    msg += f" · {summary.total_hours}h FOSC"
    return JSONResponse({"ok": True, "message": msg, "fosc_hours": summary.total_hours})


@router.get("/settings")
async def get_settings(db: Session = Depends(get_db)):
    """Return feature toggle settings for frontend use."""
    return JSONResponse({
        "onscreen_numpad_enabled": get_bool_setting(db, "onscreen_numpad_enabled"),
        "onscreen_keyboard_enabled": get_bool_setting(db, "onscreen_keyboard_enabled"),
        "beod_blanket_approval": get_bool_setting(db, "beod_blanket_approval"),
    })


@router.post("/verify-pin")
async def verify_pin_endpoint(
    employee_id: int = Form(...),
    pin: str = Form(...),
    db: Session = Depends(get_db),
):
    """Lightweight PIN check — returns valid: true/false without performing any action."""
    emp = db.query(Employee).filter(
        Employee.id == employee_id,
        Employee.is_active == True,
    ).first()

    error = check_pin_attempt(emp, pin)
    if error:
        return JSONResponse({"valid": False, "error": error})

    return JSONResponse({"valid": True})


@router.get("/weapons/random")
async def get_random_weapon():
    """Return a random Lockheed weapon system from the static JSON file."""
    import json
    from pathlib import Path

    # Get path relative to this file's location
    base_dir = Path(__file__).resolve().parent.parent # app/
    json_path = base_dir / "static" / "lockheed_weapons.json"

    if not json_path.exists():
        return JSONResponse({"error": "Weapon data not found"}, status_code=404)

    with open(json_path, "r", encoding="utf-8") as f:
        weapons = json.load(f)
        if not weapons:
            return JSONResponse({"error": "No weapons available"}, status_code=404)
        import random
        return JSONResponse(random.choice(weapons))
