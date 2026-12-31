"""Time calculation service — FOSC schedule, BEOD, phone/offsite rollup."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import List, NamedTuple, Optional

from sqlalchemy.orm import Session

from app.config import WEEKDAY_HOURS, BEOD_MINIMUM_HOURS
from app.models import (
    TimeEntry, OffsiteEntry, PhoneSupportEntry, AfterHoursEntry, DailySummary, Employee, EntryType,
    LeaveRequest, LeaveStatus, LeaveType,
)


def get_target_hours(work_date: date) -> float:
    """Get the FOSC target hours for a given weekday (9 Mon–Thu, 4 Fri, 0 weekend)."""
    return float(WEEKDAY_HOURS.get(work_date.weekday(), 0))


def work_week_of(employee) -> str:
    """expat is Saturday–Friday. emirati is Sunday–Saturday."""
    raw = (getattr(employee, "work_week", None) or "expat").strip().lower()
    return "emirati" if raw == "emirati" else "expat"


def week_start_for(anchor: date, work_week: str = "expat") -> date:
    """First day of the work week that contains anchor."""
    if work_week == "emirati":
        return anchor - timedelta(days=(anchor.weekday() + 1) % 7)
    return anchor - timedelta(days=(anchor.weekday() - 5) % 7)


BEOD_CREDIT_HOURS = 1.0
# Allowed BEOD credits. 1h is the usual paid end-of-day break.
# Shorter lengths cover a split day (e.g. 30m lunch + 30m BEOD).
BEOD_LENGTH_HOURS = (1.0, 0.75, 0.5, 0.25)


class ProjectedCheckout(NamedTuple):
    """Standard (9h / 4h) and optional earlier BEOD (8h Mon–Thu) checkout times."""
    standard: Optional[datetime]
    beod: Optional[datetime]
    beod_claimed: bool = False


def day_work_hours(db: Session, employee_id: int, day: date) -> float:
    """Hours that count as work. Office, remote site, or a phone call. Leave is not included."""
    now = datetime.now()
    entries = (
        db.query(TimeEntry)
        .filter(TimeEntry.employee_id == employee_id, TimeEntry.date == day)
        .all()
    )
    offsites = (
        db.query(OffsiteEntry)
        .filter(OffsiteEntry.employee_id == employee_id, OffsiteEntry.date == day)
        .all()
    )
    phones = (
        db.query(PhoneSupportEntry)
        .filter(PhoneSupportEntry.employee_id == employee_id, PhoneSupportEntry.date == day)
        .all()
    )
    after = (
        db.query(AfterHoursEntry)
        .filter(AfterHoursEntry.employee_id == employee_id, AfterHoursEntry.date == day)
        .all()
    )
    summary = (
        db.query(DailySummary)
        .filter(DailySummary.employee_id == employee_id, DailySummary.date == day)
        .first()
    )
    clock = calculate_clock_hours(entries)
    if day == now.date() and entries:
        last = max(entries, key=lambda row: row.declared_time)
        if last.entry_type == EntryType.check_in:
            clock = round(clock + max(0.0, (now - last.declared_time).total_seconds() / 3600.0), 2)
    off_h = calculate_offsite_hours(offsites)
    phone_h = calculate_phone_hours(phones)
    after_h = calculate_after_hours(after)
    beod = float(summary.beod_hours or 0) if summary else 0.0
    if summary and summary.lunch_end_of_day and not summary.lunch_approved:
        claimed = float(summary.beod_requested_hours or BEOD_CREDIT_HOURS)
        if clock + off_h + phone_h + after_h >= BEOD_MINIMUM_HOURS:
            beod = claimed
    worked = round(clock + off_h + phone_h + after_h + beod, 2)
    service, _pending = national_service_cover(db, employee_id, day)
    if service > worked:
        worked = service
    return worked


def national_service_cover(db: Session, employee_id: int, day: date) -> tuple[float, bool]:
    """Target hours when an Emirati is on national service that day.

    Pending counts, same as leave. The second value is True when it is still pending.
    A rejected request does not count. Weekend days stay zero.
    """
    target = get_target_hours(day)
    if target <= 0 or not employee_id:
        return 0.0, False
    from app.models import NationalService, LeaveStatus
    rows = (
        db.query(NationalService)
        .filter(
            NationalService.employee_id == employee_id,
            NationalService.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
            NationalService.start_date <= day,
            NationalService.end_date >= day,
        )
        .all()
    )
    if not rows:
        return 0.0, False
    pending = all(row.status != LeaveStatus.approved for row in rows)
    return float(target), pending


def friday_required_hours(db: Session, employee_id: int, work_date: date) -> float:
    """Hours still required on this date.

    Monday–Thursday stay at 9. Friday starts at 4. Hours above the
    Monday–Thursday target of 36, plus off-day work in this work week,
    come off Friday. A short Monday–Thursday day reduces that credit
    first, so extra Saturday hours do not survive two early departures.
    Off days are Saturday and Sunday for an expat, Sunday for an Emirati.
    Office, remote site, phone, and after-hours all count. Leave does not.
    Friday never goes above 4 or below 0.
    """
    base = get_target_hours(work_date)
    if work_date.weekday() != 4 or base <= 0:
        return base
    monday = work_date - timedelta(days=work_date.weekday())
    worked = 0.0
    target = 0.0
    for offset in range(4):
        day = monday + timedelta(days=offset)
        target += get_target_hours(day)
        worked += day_work_hours(db, employee_id, day)
    net = round(worked - target, 2)
    person = db.query(Employee).filter(Employee.id == employee_id).first()
    kind = work_week_of(person) if person else "expat"
    extra_days = [monday - timedelta(days=1)]
    if kind != "emirati":
        extra_days.insert(0, monday - timedelta(days=2))
    for day in extra_days:
        net = round(net + day_work_hours(db, employee_id, day), 2)
    credit = max(0.0, net)
    return round(max(0.0, base - credit), 2)


def hours_to_meet_target(work_date: date, *, beod: bool = False) -> float:
    """Clock hours needed to meet FOSC target.

    Mon–Thu: 9h, or 8h when taking BEOD (+1h lunch credit).
    Friday: 4h. BEOD is not used — 4h is below the 5h BEOD floor.
    """
    target = get_target_hours(work_date)
    if target <= 0:
        return 0.0
    if beod:
        needed = target - BEOD_CREDIT_HOURS
        if needed >= BEOD_MINIMUM_HOURS:
            return needed
    return target


def beod_offered_on(work_date: date) -> bool:
    """BEOD checkbox is only offered when it can shorten the required clock day.

    True Mon–Thu (9h → 8h). False Friday (4h, below the 5h BEOD floor) and weekends.
    """
    return hours_to_meet_target(work_date, beod=True) < hours_to_meet_target(work_date)


def projected_checkout_time(
    checkin_time: datetime,
    work_date: date,
    completed_hours: float = 0.0,
    *,
    beod: bool = False,
    required_hours: Optional[float] = None,
) -> Optional[datetime]:
    """Projected checkout = open check-in + remaining hours to hit the day target.

    required_hours overrides the weekday target (Friday early-leave credit).
    Returns None when there is no remaining target (weekend, already met, or
    a return punch after a full day).
    """
    if required_hours is None:
        goal = hours_to_meet_target(work_date, beod=beod)
    else:
        goal = required_hours
        if beod:
            needed = required_hours - BEOD_CREDIT_HOURS
            if needed >= BEOD_MINIMUM_HOURS:
                goal = needed
    remaining = goal - (completed_hours or 0.0)
    if remaining <= 0:
        return None
    return checkin_time + timedelta(hours=remaining)


def projected_checkout_from_entries(
    time_entries: List[TimeEntry],
    work_date: date,
    *,
    beod_claimed: bool = False,
    required_hours: Optional[float] = None,
) -> ProjectedCheckout:
    """Projected checkout for an open session (empty if checked out / not in)."""
    pending: Optional[TimeEntry] = None
    for entry in sorted(time_entries, key=lambda e: (e.declared_time, e.id or 0)):
        if entry.entry_type == EntryType.check_in:
            pending = entry
        elif entry.entry_type == EntryType.check_out:
            pending = None
    if pending is None:
        return ProjectedCheckout(None, None, False)

    completed = calculate_clock_hours(time_entries)
    standard = projected_checkout_time(
        pending.declared_time, work_date, completed, beod=False,
        required_hours=required_hours,
    )
    beod = projected_checkout_time(
        pending.declared_time, work_date, completed, beod=True,
        required_hours=required_hours,
    )
    if beod_claimed:
        return ProjectedCheckout(beod or standard, None, True)
    if beod is not None and beod == standard:
        beod = None
    return ProjectedCheckout(standard, beod, False)


def normalize_beod_length(hours) -> float:
    """Snap a requested BEOD credit to an allowed length. Unknown → 1 hour."""
    try:
        value = float(hours)
    except (TypeError, ValueError):
        return BEOD_CREDIT_HOURS
    for choice in BEOD_LENGTH_HOURS:
        if abs(choice - value) < (1.0 / 60.0):
            return choice
    return BEOD_CREDIT_HOURS


def format_duration(hours) -> str:
    """1.5 → 1h 30m. Whole hours stay 8h. Zero is 0m."""
    try:
        minutes = int(round(float(hours) * 60))
    except (TypeError, ValueError):
        return "0m"
    sign = "-" if minutes < 0 else ""
    minutes = abs(minutes)
    whole, part = divmod(minutes, 60)
    if whole and part:
        return f"{sign}{whole}h {part}m"
    if whole:
        return f"{sign}{whole}h"
    return f"{sign}{part}m"


def split_duration(hours) -> tuple[int, int]:
    """1.75 → (1, 45). Bad input is (0, 0)."""
    try:
        minutes = int(round(float(hours) * 60))
    except (TypeError, ValueError):
        return 0, 0
    if minutes < 0:
        return 0, 0
    return divmod(minutes, 60)


def combine_duration(hours, minutes) -> float | None:
    """Hours and minutes fields → decimal hours. Minutes must be 0–59."""
    h_text = str(hours if hours is not None else "").strip() or "0"
    m_text = str(minutes if minutes is not None else "").strip() or "0"
    if not h_text.isdigit() or not m_text.isdigit():
        return None
    whole, part = int(h_text), int(m_text)
    if part > 59:
        return None
    return round(whole + part / 60.0, 2)


def format_beod_length(hours: float) -> str:
    """Compact label: 1h, 45m, 30m, 15m."""
    return format_duration(hours)


def beod_hours_value(hours) -> str:
    """Option value for a BEOD length select: '1', '0.75', '0.5', or '0.25'."""
    normalized = normalize_beod_length(hours)
    if abs(normalized - 0.75) < 1e-6:
        return "0.75"
    if abs(normalized - 0.5) < 1e-6:
        return "0.5"
    if abs(normalized - 0.25) < 1e-6:
        return "0.25"
    return "1"


def beod_pref_ui(employee, offered: bool = True, claim: bool | None = None, hours=None) -> dict:
    """Template defaults for the BEOD checkbox and length.

    Uses the employee's last choice when claim/hours are not overridden.
    Days that do not offer BEOD stay unchecked unless claim is passed in.
    """
    known = bool(getattr(employee, "beod_pref_known", False)) if employee is not None else False
    pref_claim = bool(getattr(employee, "beod_pref_claim", False)) if known else False
    pref_hours = getattr(employee, "beod_pref_hours", None) if employee is not None else None
    use_claim = pref_claim if claim is None else bool(claim)
    if not offered and claim is None:
        use_claim = False
    use_hours = pref_hours if hours is None else hours
    return {
        "beod_pref_known": known,
        "beod_pref_claim": bool(use_claim),
        "beod_pref_hours": beod_hours_value(use_hours or BEOD_CREDIT_HOURS),
    }


def remember_beod_pref(employee, claimed: bool, hours, work_date: date) -> None:
    """Store this person's BEOD choice for the next day.

    Unchecking keeps the last length, so the dropdown is ready if they claim again.
    Friday (and any day BEOD is not offered) does not change the routine.
    """
    if employee is None or not beod_offered_on(work_date):
        return
    employee.beod_pref_known = True
    employee.beod_pref_claim = bool(claimed)
    if claimed:
        employee.beod_pref_hours = normalize_beod_length(hours)
    elif not employee.beod_pref_hours:
        employee.beod_pref_hours = BEOD_CREDIT_HOURS


def resolve_beod_request(claimed: bool, explicit: float | None, stored: float | None) -> float:
    """Hours of BEOD requested. 0 if not claimed.

    An explicit choice wins. Legacy claims with nothing stored stay 1 hour.
    """
    if not claimed:
        return 0.0
    if explicit is not None:
        return normalize_beod_length(explicit)
    if stored and stored > 0:
        return normalize_beod_length(stored)
    return BEOD_CREDIT_HOURS


def calculate_clock_hours(time_entries: List[TimeEntry]) -> float:
    """Sum paired check-in / check-out durations (hours)."""
    total_seconds = 0.0
    sorted_entries = sorted(time_entries, key=lambda e: e.declared_time)
    pending_checkin: Optional[TimeEntry] = None
    for entry in sorted_entries:
        if entry.entry_type == EntryType.check_in:
            pending_checkin = entry
        elif entry.entry_type == EntryType.check_out and pending_checkin:
            delta = entry.declared_time - pending_checkin.declared_time
            total_seconds += delta.total_seconds()
            pending_checkin = None
    return round(total_seconds / 3600.0, 2)


def calculate_offsite_hours(offsite_entries: List[OffsiteEntry]) -> float:
    total_seconds = 0.0
    for offsite in offsite_entries:
        if not offsite.end_time or not offsite.start_time:
            continue
        delta = offsite.end_time - offsite.start_time
        if delta.total_seconds() > 0:
            total_seconds += delta.total_seconds()
    return round(total_seconds / 3600.0, 2)


def calculate_after_hours(entries: list) -> float:
    return round(sum(float(row.hours or 0) for row in entries or []), 2)


def after_hours_window(work_date: date, start: datetime, end: datetime):
    """SDC window. A stop after midnight belongs to the next day. Max 24 hours."""
    if end <= start:
        end = end + timedelta(days=1)
    hours = round((end - start).total_seconds() / 3600.0, 2)
    if hours <= 0 or hours > 24:
        return "Stop must be after the start, and the trip cannot be longer than 24 hours."
    if start.date() != work_date:
        return "Start must be on the day you were called."
    return start, end, hours


def calculate_phone_hours(phone_entries: List[PhoneSupportEntry]) -> float:
    return round(sum(p.hours or 0.0 for p in phone_entries), 2)


def calculate_daily_hours(
    time_entries: List[TimeEntry],
    offsite_entries: List[OffsiteEntry],
    phone_entries: Optional[List[PhoneSupportEntry]] = None,
) -> float:
    """
    FOSC Normal Time base (before BEOD credit):
    clock + offsite + phone support.
    Paid lunch on a normal day is already inside the In→Out window.
    """
    clock = calculate_clock_hours(time_entries)
    offsite = calculate_offsite_hours(offsite_entries)
    phone = calculate_phone_hours(phone_entries or [])
    return round(clock + offsite + phone, 2)


def check_compliance(total_hours: float, target_hours: float) -> bool:
    """Check if total hours meet the target (with small tolerance)."""
    return total_hours >= (target_hours - 0.01)


def _coerce_leave_type(leave_type) -> LeaveType | None:
    if leave_type is None or leave_type == "":
        return None
    if isinstance(leave_type, LeaveType):
        return leave_type
    try:
        return LeaveType(str(leave_type))
    except ValueError:
        return None


def update_daily_summary(
    db: Session,
    employee_id: int,
    work_date: date,
    lunch_end_of_day: bool = False,
    lunch_approved: bool = False,
    leave_hours: float = -1.0,
    leave_type: str | LeaveType | None = None,
    pto_approved: bool = False,
    beod_requested_hours: float | None = None,
) -> DailySummary:
    """Recalculate and update/create the daily summary for an employee.

    FOSC Normal Time = clock + offsite + phone + BEOD credit (claimed length,
    default 1h, when approved and work hours before credit >= BEOD_MINIMUM_HOURS).

    Leave hours only count toward compliance when leave_approved=True.
    leave_hours < 0 means preserve existing leave fields.
    leave_hours == 0 clears leave.
    """
    time_entries = db.query(TimeEntry).filter(
        TimeEntry.employee_id == employee_id,
        TimeEntry.date == work_date,
    ).all()

    offsite_entries = db.query(OffsiteEntry).filter(
        OffsiteEntry.employee_id == employee_id,
        OffsiteEntry.date == work_date,
    ).all()

    phone_entries = db.query(PhoneSupportEntry).filter(
        PhoneSupportEntry.employee_id == employee_id,
        PhoneSupportEntry.date == work_date,
    ).all()
    after_entries = db.query(AfterHoursEntry).filter(
        AfterHoursEntry.employee_id == employee_id,
        AfterHoursEntry.date == work_date,
    ).all()

    clock_hours = calculate_clock_hours(time_entries)
    offsite_hours = calculate_offsite_hours(offsite_entries)
    phone_hours = calculate_phone_hours(phone_entries)
    after_h = calculate_after_hours(after_entries)
    # Work hours that count toward the BEOD 5h floor (not leave)
    work_hours = round(clock_hours + offsite_hours + phone_hours + after_h, 2)
    target_hours = get_target_hours(work_date)

    summary = db.query(DailySummary).filter(
        DailySummary.employee_id == employee_id,
        DailySummary.date == work_date,
    ).first()

    # BEOD flags: once claimed, stay claimed (OR); approval can be set by blanket or manager
    eff_beod_claimed = lunch_end_of_day or (summary.lunch_end_of_day if summary else False)
    eff_beod_approved = lunch_approved or (summary.lunch_approved if summary else False)

    if leave_hours >= 0:
        eff_leave_hours = leave_hours
        eff_leave_type = _coerce_leave_type(leave_type)
        if leave_hours == 0:
            eff_leave_type = None
            eff_leave_approved_flag = False
        else:
            eff_leave_approved_flag = pto_approved
    else:
        eff_leave_hours = summary.leave_hours if summary else 0.0
        eff_leave_type = summary.leave_type if summary else None
        eff_leave_approved_flag = (summary.leave_approved if summary else False) or pto_approved

    eff_requested = resolve_beod_request(
        eff_beod_claimed,
        beod_requested_hours,
        summary.beod_requested_hours if summary else None,
    )

    beod_hours = 0.0
    total_hours = work_hours
    if eff_beod_claimed and eff_beod_approved and work_hours >= BEOD_MINIMUM_HOURS:
        credit = eff_requested if eff_requested > 0 else BEOD_CREDIT_HOURS
        beod_hours = credit
        total_hours = round(work_hours + credit, 2)
    elif eff_beod_claimed and work_hours < BEOD_MINIMUM_HOURS:
        # Claimed but below floor — no credit; keep claim + requested length
        beod_hours = 0.0

    approved_leave = eff_leave_hours if eff_leave_approved_flag else 0.0
    effective_total = total_hours + approved_leave
    is_compliant = check_compliance(effective_total, target_hours)

    if summary:
        summary.total_hours = total_hours
        summary.clock_hours = clock_hours
        summary.offsite_hours = offsite_hours
        summary.phone_hours = phone_hours
        summary.after_hours = after_h
        summary.beod_hours = beod_hours
        summary.beod_requested_hours = eff_requested
        summary.leave_hours = eff_leave_hours
        summary.leave_type = eff_leave_type
        summary.leave_approved = eff_leave_approved_flag
        summary.target_hours = target_hours
        summary.is_compliant = is_compliant
        summary.lunch_end_of_day = eff_beod_claimed
        summary.lunch_approved = eff_beod_approved
    else:
        summary = DailySummary(
            employee_id=employee_id,
            date=work_date,
            total_hours=total_hours,
            clock_hours=clock_hours,
            offsite_hours=offsite_hours,
            phone_hours=phone_hours,
            after_hours=after_h,
            beod_hours=beod_hours,
            beod_requested_hours=eff_requested,
            leave_hours=eff_leave_hours,
            leave_type=eff_leave_type,
            leave_approved=eff_leave_approved_flag,
            target_hours=target_hours,
            is_compliant=is_compliant,
            lunch_end_of_day=eff_beod_claimed,
            lunch_approved=eff_beod_approved,
        )
        db.add(summary)

    db.commit()
    db.refresh(summary)
    return summary


def get_weekly_summary(
    db: Session,
    employee_id: int,
    week_start: date,
) -> dict:
    """One work week, seven days. Expat starts Saturday. Emirati starts Sunday.

    Office time, a remote site, or a phone call all count, including Saturday and Sunday.
    Leave is counted even while it is still pending, so a day off is visible.
    """
    week_end = week_start + timedelta(days=6)
    entries = (
        db.query(TimeEntry)
        .filter(
            TimeEntry.employee_id == employee_id,
            TimeEntry.date >= week_start,
            TimeEntry.date <= week_end,
        )
        .all()
    )
    offsites = (
        db.query(OffsiteEntry)
        .filter(
            OffsiteEntry.employee_id == employee_id,
            OffsiteEntry.date >= week_start,
            OffsiteEntry.date <= week_end,
        )
        .all()
    )
    phones = (
        db.query(PhoneSupportEntry)
        .filter(
            PhoneSupportEntry.employee_id == employee_id,
            PhoneSupportEntry.date >= week_start,
            PhoneSupportEntry.date <= week_end,
        )
        .all()
    )
    after_rows = (
        db.query(AfterHoursEntry)
        .filter(
            AfterHoursEntry.employee_id == employee_id,
            AfterHoursEntry.date >= week_start,
            AfterHoursEntry.date <= week_end,
        )
        .all()
    )
    summaries = (
        db.query(DailySummary)
        .filter(
            DailySummary.employee_id == employee_id,
            DailySummary.date >= week_start,
            DailySummary.date <= week_end,
        )
        .all()
    )
    leaves = (
        db.query(LeaveRequest)
        .filter(
            LeaveRequest.employee_id == employee_id,
            LeaveRequest.status.in_([LeaveStatus.pending, LeaveStatus.approved]),
            LeaveRequest.start_date <= week_end,
            LeaveRequest.end_date >= week_start,
        )
        .all()
    )
    by_entry: dict[date, list] = {}
    for row in entries:
        by_entry.setdefault(row.date, []).append(row)
    by_off: dict[date, list] = {}
    for row in offsites:
        by_off.setdefault(row.date, []).append(row)
    by_phone: dict[date, list] = {}
    for row in phones:
        by_phone.setdefault(row.date, []).append(row)
    by_after: dict[date, list] = {}
    for row in after_rows:
        by_after.setdefault(row.date, []).append(row)
    by_sum = {row.date: row for row in summaries}

    days = []
    total_worked = 0.0
    total_target = 0.0
    now = datetime.now()
    today = now.date()

    for i in range(7):
        day = week_start + timedelta(days=i)
        summary = by_sum.get(day)
        target = get_target_hours(day)
        day_entries = by_entry.get(day, [])
        clock = calculate_clock_hours(day_entries)
        if day == today and day_entries and day_entries[-1].entry_type == EntryType.check_in:
            clock = round(clock + max(0.0, (now - day_entries[-1].declared_time).total_seconds() / 3600.0), 2)
        off_h = calculate_offsite_hours(by_off.get(day, []))
        phone_h = calculate_phone_hours(by_phone.get(day, []))
        after_h = calculate_after_hours(by_after.get(day, []))
        beod = float(summary.beod_hours or 0) if summary else 0.0
        if summary and summary.lunch_end_of_day and not summary.lunch_approved:
            claimed = float(summary.beod_requested_hours or BEOD_CREDIT_HOURS)
            if clock + off_h + phone_h + after_h >= BEOD_MINIMUM_HOURS:
                beod = claimed
        worked = round(clock + off_h + phone_h + after_h + beod, 2)

        leave_hrs = float(summary.leave_hours or 0) if summary else 0.0
        leave_type = summary.leave_type if summary else None
        leave_pending = bool(summary and leave_hrs and not summary.leave_approved)
        if leave_hrs <= 0 and target > 0:
            covering = [
                row for row in leaves
                if row.start_date <= day <= row.end_date
            ]
            if covering:
                leave_hrs = target
                leave_type = covering[0].leave_type
                leave_pending = covering[0].status != LeaveStatus.approved
        service, service_pending = (0.0, False)
        if leave_hrs <= 0:
            service, service_pending = national_service_cover(db, employee_id, day)
            if service > worked:
                worked = service
        effective = round(worked + leave_hrs, 2)
        label = ""
        if leave_type and leave_hrs:
            raw = leave_type.value if isinstance(leave_type, LeaveType) else str(leave_type)
            label = {
                "vacation": "Vacation",
                "sick": "Sick",
                "covid_sick": "COVID",
                "uae_holiday": "Holiday",
            }.get(raw, raw.replace("_", " ").title())
            if leave_pending:
                label += " pending"
        elif service:
            label = "NS pending" if service_pending else "NS"

        days.append({
            "date": day,
            "day_name": day.strftime("%A"),
            "worked": worked,
            "leave_hours": leave_hrs,
            "leave_label": label,
            "off": target <= 0,
            "effective": effective,
            "target": target,
            "compliant": effective + 0.01 >= target if target else True,
            "clock_hours": round(clock, 2),
            "phone_hours": round(phone_h, 2),
            "after_hours": round(after_h, 2),
            "offsite_hours": round(off_h, 2),
            "beod_hours": round(beod, 2),
        })
        total_worked += effective
        total_target += target

    return {
        "days": days,
        "total_worked": round(total_worked, 2),
        "total_target": total_target,
        "week_compliant": total_worked >= (total_target - 0.01),
    }


def _week_leave_mark(row) -> str:
    """Short label for a PTO day on the check-in week line."""
    raw = (row.get("leave_label") or "").lower()
    hours = float(row.get("leave_hours") or 0)
    target = float(row.get("target") or 0)
    if raw.startswith("ns"):
        name = "NS"
    elif "covid" in raw:
        name = "COVID"
    elif "sick" in raw:
        name = "Sick"
    elif "holiday" in raw:
        name = "Hol"
    else:
        name = "PTO"
    if target and 0 < hours < target - 0.05:
        return f"{name} {format_duration(hours)}"
    return name


def week_progress(db: Session, employee, today: date, week_start: date | None = None) -> dict:
    """One line per day for emails. Future leave shows as PTO, not a dash."""
    start = week_start or week_start_for(today, work_week_of(employee))
    week = get_weekly_summary(db, employee.id, start)
    days = []
    done = 0.0
    for row in week["days"]:
        day = row["date"]
        future = day > today
        if not future:
            done += float(row["effective"] or 0)
        worked = float(row["worked"] or 0)
        if row.get("leave_label") and (future or worked < 0.05):
            shown = _week_leave_mark(row)
        elif future:
            shown = "—"
        elif row.get("off") and float(row["effective"] or 0) < 0.05:
            shown = "off"
        elif day == today and float(row["effective"] or 0) < 0.05:
            shown = "in"
        else:
            shown = format_duration(row["effective"])
        days.append({
            "label": day.strftime("%a"),
            "date": day.strftime("%d %b"),
            "hours": shown,
            "today": day == today,
        })
    target = float(week["total_target"] or 0)
    done = round(done, 2)
    return {
        "week_days": days,
        "week_done": done,
        "week_target": target,
        "week_left": round(max(0.0, target - done), 2),
        "week_start": start,
        "week_end": start + timedelta(days=6),
    }


def checkin_notice(db: Session, employee, checkin_time: datetime) -> dict:
    """Facts for the check-in email: BEOD leave time, reminder time, week so far."""
    today = checkin_time.date()
    required = friday_required_hours(db, employee.id, today)
    standard = checkin_time + timedelta(hours=required)
    usual = False
    credit = 0.0
    if beod_offered_on(today):
        if getattr(employee, "beod_pref_known", False) and employee.beod_pref_claim:
            usual = True
            credit = float(employee.beod_pref_hours or BEOD_CREDIT_HOURS)
        else:
            credit = BEOD_CREDIT_HOURS
    beod_at = None
    if credit > 0 and required - credit >= BEOD_MINIMUM_HOURS:
        beod_at = checkin_time + timedelta(hours=round(required - credit, 2))
    leave_at = beod_at if usual and beod_at else standard
    progress = week_progress(db, employee, today)
    return {
        "beod_at": beod_at,
        "beod_label": format_beod_length(credit) if beod_at else "",
        "beod_usual": usual,
        "reminder_at": leave_at - timedelta(minutes=15),
        "week_days": progress["week_days"],
        "week_done": progress["week_done"],
        "week_target": progress["week_target"],
    }
