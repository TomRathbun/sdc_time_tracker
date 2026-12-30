"""SQLAlchemy ORM models for the SDC Time Tracker."""

import enum
from datetime import datetime, date

from sqlalchemy import (
    Column, Integer, String, Boolean, Float, Date, DateTime,
    Enum, Text, ForeignKey, JSON, UniqueConstraint,
)
from sqlalchemy.orm import relationship

from app.database import Base


# ── Enums ──────────────────────────────────────────────────────────────

class Role(str, enum.Enum):
    employee = "employee"
    supervisor = "supervisor"
    manager = "manager"
    customer = "customer"  # views the team timeline; does not log time or approve


class EntryType(str, enum.Enum):
    check_in = "check_in"
    check_out = "check_out"


class LocationType(str, enum.Enum):
    office = "office"
    remote = "remote"
    offsite = "offsite"


class LeaveType(str, enum.Enum):
    vacation = "vacation"
    sick = "sick"
    covid_sick = "covid_sick"
    uae_holiday = "uae_holiday"


class LeaveStatus(str, enum.Enum):
    pending = "pending"
    approved = "approved"
    rejected = "rejected"


class AuthorizationStatus(str, enum.Enum):
    active = "active"
    used = "used"
    expired = "expired"


# ── Models ─────────────────────────────────────────────────────────────

class Employee(Base):
    __tablename__ = "employees"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String(100), nullable=False)
    email = Column(String(200), nullable=True)
    pin_hash = Column(String(255), nullable=False)
    role = Column(Enum(Role), default=Role.employee, nullable=False)
    is_active = Column(Boolean, default=True, nullable=False)
    pin_needs_reset = Column(Boolean, default=True, nullable=False)
    # Last BEOD choice (claim + length). Pre-fills the next checkout.
    beod_pref_known = Column(Boolean, default=False, nullable=False)
    beod_pref_claim = Column(Boolean, default=False, nullable=False)
    beod_pref_hours = Column(Float, default=1.0, nullable=False)
    # FOSC leave entitlements (work days per calendar year; balances are tracked in hours)
    vacation_days_per_year = Column(Float, default=22.0, nullable=False)
    sick_days_per_year = Column(Float, default=15.0, nullable=False)
    # JSON map of email kind -> false when the person opted out. Missing means on.
    email_prefs = Column(Text, default="", nullable=False)
    # expat = Saturday–Friday. emirati = Sunday–Saturday.
    work_week = Column(String(20), default="expat", nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    time_entries = relationship("TimeEntry", back_populates="employee", lazy="dynamic")
    offsite_entries = relationship("OffsiteEntry", back_populates="employee", lazy="dynamic")
    phone_support_entries = relationship("PhoneSupportEntry", back_populates="employee", lazy="dynamic")
    after_hours_entries = relationship("AfterHoursEntry", back_populates="employee", lazy="dynamic")
    daily_summaries = relationship("DailySummary", back_populates="employee", lazy="dynamic")
    leave_requests = relationship("LeaveRequest", back_populates="employee",
                                  foreign_keys="LeaveRequest.employee_id", lazy="dynamic")
    suggestions = relationship(
        "Suggestion",
        back_populates="employee",
        foreign_keys="Suggestion.employee_id",
        lazy="dynamic",
    )
    remote_authorizations = relationship("RemoteAuthorization", back_populates="employee",
                                         foreign_keys="RemoteAuthorization.employee_id", lazy="dynamic")

    def __repr__(self):
        return f"<Employee {self.name} ({self.role.value})>"


class TimeEntry(Base):
    __tablename__ = "time_entries"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    date = Column(Date, nullable=False, index=True)
    declared_time = Column(DateTime, nullable=False)
    submission_time = Column(DateTime, default=datetime.utcnow, nullable=False)
    entry_type = Column(Enum(EntryType), nullable=False)
    location_type = Column(Enum(LocationType), default=LocationType.office, nullable=False)
    is_remote = Column(Boolean, default=False)
    authorization_id = Column(Integer, ForeignKey("remote_authorizations.id"), nullable=True)
    comments = Column(Text, default="")
    # When |declared − submission| exceeds comment_threshold_minutes, requires manager approval
    offset_approved = Column(Boolean, default=True, nullable=False)

    # Relationships
    employee = relationship("Employee", back_populates="time_entries")
    authorization = relationship("RemoteAuthorization")

    def __repr__(self):
        return f"<TimeEntry {self.entry_type.value} {self.declared_time}>"


class OffsiteEntry(Base):
    __tablename__ = "offsite_entries"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    date = Column(Date, nullable=False, index=True)
    location = Column(String(200), nullable=False)
    start_time = Column(DateTime, nullable=False)
    end_time = Column(DateTime, nullable=True)  # null = still offsite; check-in fills it
    comments = Column(Text, default="")
    submission_time = Column(DateTime, default=datetime.utcnow, nullable=False)
    needs_review = Column(Boolean, default=False)

    # Relationships
    employee = relationship("Employee", back_populates="offsite_entries")


class PhoneSupportEntry(Base):
    """After-hours / phone support hours (additive to FOSC Normal Time)."""
    __tablename__ = "phone_support_entries"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    date = Column(Date, nullable=False, index=True)
    hours = Column(Float, nullable=False)
    comments = Column(Text, default="")
    submission_time = Column(DateTime, default=datetime.utcnow, nullable=False)

    # Relationships
    employee = relationship("Employee", back_populates="phone_support_entries")


class AfterHoursEntry(Base):
    """Weekend or after-hours support. Not a check-in or check-out.

    Home is a duration. SDC is when the person was told to head in and when
    they got back, so travel both ways is inside the window.
    """
    __tablename__ = "after_hours_entries"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    date = Column(Date, nullable=False, index=True)
    location = Column(String(20), nullable=False)  # home or sdc
    hours = Column(Float, nullable=False)
    start_time = Column(DateTime, nullable=True)
    end_time = Column(DateTime, nullable=True)
    comments = Column(Text, default="")
    submission_time = Column(DateTime, default=datetime.utcnow, nullable=False)

    employee = relationship("Employee", back_populates="after_hours_entries")


class NationalService(Base):
    """Emirati national service. Work hours for a date range, with no punches."""
    __tablename__ = "national_service"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    status = Column(Enum(LeaveStatus), default=LeaveStatus.pending, nullable=False)
    comments = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    employee = relationship("Employee")


class DailySummary(Base):
    __tablename__ = "daily_summaries"
    __table_args__ = (
        UniqueConstraint("employee_id", "date", name="uq_employee_date"),
    )

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    date = Column(Date, nullable=False, index=True)
    # FOSC Normal Time components (total_hours = clock + offsite + phone + BEOD credit)
    total_hours = Column(Float, default=0.0)
    clock_hours = Column(Float, default=0.0)
    offsite_hours = Column(Float, default=0.0)
    phone_hours = Column(Float, default=0.0)
    after_hours = Column(Float, default=0.0)
    beod_hours = Column(Float, default=0.0)  # applied credit: 0, 0.25, 0.5, 0.75, or 1
    beod_requested_hours = Column(Float, default=0.0)  # claimed length; legacy claims are 1h
    leave_hours = Column(Float, default=0.0)
    leave_type = Column(Enum(LeaveType), nullable=True)
    leave_approved = Column(Boolean, default=False)
    target_hours = Column(Float, nullable=False)
    is_compliant = Column(Boolean, default=False)
    lunch_end_of_day = Column(Boolean, default=False)  # BEOD claimed
    lunch_approved = Column(Boolean, default=False)    # BEOD approved (blanket or manager)

    # Relationships
    employee = relationship("Employee", back_populates="daily_summaries")


class RemoteAuthorization(Base):
    __tablename__ = "remote_authorizations"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    authorized_by = Column(Integer, ForeignKey("employees.id"), nullable=False)
    date = Column(Date, nullable=False)
    max_hours = Column(Float, nullable=False)
    location = Column(String(200), default="WFH")
    status = Column(Enum(AuthorizationStatus), default=AuthorizationStatus.active)
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    employee = relationship("Employee", foreign_keys=[employee_id], back_populates="remote_authorizations")
    authorizer = relationship("Employee", foreign_keys=[authorized_by])


class LeaveRequest(Base):
    __tablename__ = "leave_requests"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    leave_type = Column(Enum(LeaveType), nullable=False)
    start_date = Column(Date, nullable=False)
    end_date = Column(Date, nullable=False)
    status = Column(Enum(LeaveStatus), default=LeaveStatus.pending)
    approved_by = Column(Integer, ForeignKey("employees.id"), nullable=True)
    doctor_note_path = Column(String(500), nullable=True)
    comments = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow)

    # Relationships
    employee = relationship("Employee", foreign_keys=[employee_id], back_populates="leave_requests")
    approver = relationship("Employee", foreign_keys=[approved_by])


class SuggestionKind(str, enum.Enum):
    change = "change"
    feature = "feature"


class SuggestionStatus(str, enum.Enum):
    open = "open"
    planned = "planned"
    done = "done"
    declined = "declined"


class Suggestion(Base):
    """Employee request for a change or a new feature."""
    __tablename__ = "suggestions"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    kind = Column(Enum(SuggestionKind), nullable=False)
    title = Column(String(140), nullable=False)
    details = Column(Text, nullable=False)
    status = Column(Enum(SuggestionStatus), default=SuggestionStatus.open, nullable=False)
    status_note = Column(Text, default="")
    updated_by = Column(Integer, ForeignKey("employees.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.now, nullable=False)
    updated_at = Column(DateTime, default=datetime.now, nullable=False)

    employee = relationship("Employee", foreign_keys=[employee_id], back_populates="suggestions")
    updater = relationship("Employee", foreign_keys=[updated_by])

    def __repr__(self):
        return f"<Suggestion {self.id} {self.kind.value} {self.status.value}>"


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=True)
    action = Column(String(50), nullable=False)
    entity_type = Column(String(50), nullable=False)
    entity_id = Column(Integer, nullable=True)
    old_values = Column(JSON, nullable=True)
    new_values = Column(JSON, nullable=True)
    timestamp = Column(DateTime, default=datetime.utcnow, nullable=False)
    ip_address = Column(String(45), default="")

    # Relationships
    employee = relationship("Employee")


class AppSetting(Base):
    """Key-value store for application feature toggles and settings."""
    __tablename__ = "app_settings"

    key = Column(String(100), primary_key=True)
    value = Column(String(500), nullable=False, default="")
    description = Column(String(500), nullable=True)

    def __repr__(self):
        return f"<AppSetting {self.key}={self.value}>"


class TempoWeekly(Base):
    """Hours charged in Lockheed TEMPO for an employee for a week (Mon start).

    Used for discrepancy reporting: SDC tracker totals vs TEMPO.
    """
    __tablename__ = "tempo_weekly"
    __table_args__ = (
        UniqueConstraint("employee_id", "week_start", name="uq_tempo_emp_week"),
    )

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False)
    week_start = Column(Date, nullable=False, index=True)  # Monday
    hours = Column(Float, nullable=False, default=0.0)
    notes = Column(Text, default="")
    updated_at = Column(DateTime, default=datetime.utcnow)

    employee = relationship("Employee")


class InboundEmail(Base):
    """A message read from the tracker Gmail inbox."""
    __tablename__ = "inbound_emails"

    id = Column(Integer, primary_key=True, index=True)
    imap_uid = Column(Integer, nullable=False, unique=True, index=True)
    message_id = Column(String(500), default="")
    from_name = Column(String(200), default="")
    from_addr = Column(String(200), default="", index=True)
    subject = Column(String(500), default="")
    body_text = Column(Text, default="")
    received_at = Column(DateTime, nullable=True)
    fetched_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    answered = Column(Boolean, default=False, nullable=False)


class EmailForm(Base):
    """A form mailed after someone picks an action from the email menu."""
    __tablename__ = "email_forms"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    kind = Column(String(40), nullable=False)
    code = Column(String(16), nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    used_at = Column(DateTime, nullable=True)
    payload = Column(Text, default="")

    employee = relationship("Employee")


class CheckoutToken(Base):
    """One-time code mailed 15 minutes before checkout. A reply spends it."""
    __tablename__ = "checkout_tokens"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    checkin_entry_id = Column(Integer, ForeignKey("time_entries.id"), nullable=False, index=True)
    work_date = Column(Date, nullable=False)
    code = Column(String(16), nullable=False, unique=True, index=True)
    expected_time = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    used_at = Column(DateTime, nullable=True)
    notified_uid = Column(Integer, nullable=True)

    employee = relationship("Employee")


class CheckinToken(Base):
    """One-time code mailed before the usual check-in. A reply spends it."""
    __tablename__ = "checkin_tokens"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    code = Column(String(16), nullable=False, unique=True, index=True)
    expected_time = Column(DateTime, nullable=False)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    used_at = Column(DateTime, nullable=True)
    notified_uid = Column(Integer, nullable=True)

    employee = relationship("Employee")


class MissedEntryToken(Base):
    """One-time code for an end-of-day reminder. A reply records the simple fix."""
    __tablename__ = "missed_entry_tokens"

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    work_date = Column(Date, nullable=False, index=True)
    kind = Column(String(20), nullable=False)  # absent | checkout
    code = Column(String(16), nullable=False, unique=True, index=True)
    checkin_entry_id = Column(Integer, ForeignKey("time_entries.id"), nullable=True)
    expires_at = Column(DateTime, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    used_at = Column(DateTime, nullable=True)
    notified_uid = Column(Integer, nullable=True)

    employee = relationship("Employee")


class MissedDigestLog(Base):
    """One missed-entry digest per employee per day, so the window does not resend."""
    __tablename__ = "missed_digest_log"
    __table_args__ = (UniqueConstraint("employee_id", "sent_on", name="uq_missed_digest_day"),)

    id = Column(Integer, primary_key=True, index=True)
    employee_id = Column(Integer, ForeignKey("employees.id"), nullable=False, index=True)
    sent_on = Column(Date, nullable=False, index=True)

    employee = relationship("Employee")


class FeatureChange(Base):
    """A user-facing change a manager can email to the team."""
    __tablename__ = "feature_changes"

    id = Column(Integer, primary_key=True, index=True)
    slug = Column(String(80), nullable=False, unique=True, index=True)
    title = Column(String(200), nullable=False)
    summary = Column(Text, default="")
    added_on = Column(Date, nullable=False)
    audience = Column(String(200), nullable=False, default="employee")
    emailed = Column(Boolean, default=False, nullable=False)
    emailed_at = Column(DateTime, nullable=True)
