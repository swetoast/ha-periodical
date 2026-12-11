"""Reading the Periodical API v2 schedule payloads.

API v2 builds every day with the same code as the Periodical web pages, so a
day already says what the person actually works after every swap, shift change,
on-call change, booking and absence (docs/API_V2.md section 6.2)::

    {"date": "2026-12-11", "person": {...}, "status": "working",
     "shift": {"code": "N1", "label": "Day shift",
               "start": "2026-12-11T06:00:00+01:00", "end": "2026-12-11T14:30:00+01:00",
               "overnight": false},
     "planned": {"code": "N3"}, "source": "change",
     "overtime": [{"start": ..., "end": ..., "hours": 2.0, "kind": "overtime", "extension": false}],
     "absence": null}

normalize_day() turns that into the day the entities, the work card, the
templates and the automations have always read: status "working" for on-call
and late days (with on_call / late detail beside it), the shift with local
HH:MM start_time / end_time next to the ISO start / end, and the rotation's
planned shift as the scheduled shift.  The helpers below only read normalized
days, so the v2 shape is handled in one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, NamedTuple

from homeassistant.util import dt as dt_util

from .const import (
    ABSENCE_STATUSES,
    API_STATUS_ONCALL,
    DATA_ABSENCES,
    DATA_ME,
    DATA_NOW,
    DATA_SCHEDULE_WINDOW,
    DATA_SHIFTS,
    DATA_TEAM_WINDOW,
    LATE_STATUSES,
    ONCALL_SHIFT_CODES,
    OVERTIME_SHIFT_CODE,
    SOURCE_OVERTIME,
    STATUS_WORKING,
)

Data = dict[str, Any]
"""The coordinator payload: one key per API endpoint."""

Attrs = dict[str, Any]
"""Extra state attributes for one entity."""

Day = dict[str, Any]
Shift = dict[str, Any]
ShiftIndex = dict[str, Shift]

ONCALL_HOURS = 24.0


# ---------------------------------------------------------------------------
# Parsing primitives
# ---------------------------------------------------------------------------
def parse_iso_date(value: Any) -> date | None:
    """Parse 'YYYY-MM-DD', returning None rather than raising."""
    if not isinstance(value, str) or not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


def parse_moment(value: Any) -> datetime | None:
    """An ISO 8601 date-time with offset as a local, tz-aware datetime."""
    if not isinstance(value, str) or "T" not in value:
        return None
    parsed = dt_util.parse_datetime(value)
    if parsed is None:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    return dt_util.as_local(parsed)


def clock(moment: datetime | None) -> str | None:
    """Local HH:MM of a moment."""
    return None if moment is None else moment.strftime("%H:%M")


def shift_index(data: Data) -> ShiftIndex:
    """Index the /shift-types catalog by shift code."""
    catalog = data.get(DATA_SHIFTS)
    if not isinstance(catalog, list):
        return {}
    return {item["code"]: item for item in catalog if isinstance(item, dict) and item.get("code")}


# ---------------------------------------------------------------------------
# v2 day -> normalized day
# ---------------------------------------------------------------------------
def normalize_shift(block: Any) -> Shift | None:
    """A v2 shift with local start_time / end_time added next to start / end."""
    if not isinstance(block, dict) or not block.get("code"):
        return None
    start = parse_moment(block.get("start"))
    end = parse_moment(block.get("end"))
    return {
        "code": block.get("code"),
        "label": block.get("label"),
        "start": block.get("start"),
        "end": block.get("end"),
        "start_time": clock(start),
        "end_time": clock(end),
        "overnight": bool(block.get("overnight"))
        or (start is not None and end is not None and end.date() > start.date()),
    }


def normalize_day(raw: Any) -> Day | None:
    """One API v2 day as the entities read it (see the module docstring)."""
    if not isinstance(raw, dict) or not raw.get("date"):
        return None
    api_status = str(raw.get("status") or "").lower()
    shift = normalize_shift(raw.get("shift"))
    planned = raw.get("planned") if isinstance(raw.get("planned"), dict) else {}
    planned_code = planned.get("code")
    source = raw.get("source")
    absence = raw.get("absence") if isinstance(raw.get("absence"), dict) else None

    # Called in from on-call: v2 shows the overtime shift that was worked, with
    # the rotation's OC as planned.  The person was still on call that day.
    called_in = (
        planned_code in ONCALL_SHIFT_CODES
        and source == SOURCE_OVERTIME
        and api_status == STATUS_WORKING
    )
    on_call = api_status == API_STATUS_ONCALL or called_in

    status = api_status
    if api_status == API_STATUS_ONCALL or api_status in LATE_STATUSES:
        status = STATUS_WORKING

    overtime = [o for o in raw.get("overtime") or [] if isinstance(o, dict)]
    hours = 0.0
    for block in overtime:
        try:
            hours += float(block.get("hours") or 0)
        except TypeError, ValueError:
            continue

    return {
        "date": str(raw["date"])[:10],
        "status": status,
        "api_status": api_status,
        "shift": shift,
        "planned_code": planned_code,
        "source": source,
        "on_call": on_call,
        "called_in": called_in,
        "absence": status in ABSENCE_STATUSES,
        "absence_detail": absence,
        "late": api_status if api_status in LATE_STATUSES else None,
        "overtime": overtime,
        "overtime_hours": round(hours, 2),
        "person": raw.get("person") if isinstance(raw.get("person"), dict) else None,
    }


def normalize_days(block: Any) -> list[Day]:
    """A /days answer as normalized days, sorted by date."""
    if not isinstance(block, list):
        return []
    days = [day for day in (normalize_day(raw) for raw in block) if day is not None]
    return sorted(days, key=lambda day: day["date"])


# ---------------------------------------------------------------------------
# Day classification (normalized days only)
# ---------------------------------------------------------------------------
def day_status(day: Any) -> str:
    """Status of a day, or '' when there isn't one."""
    return day.get("status") or "" if isinstance(day, dict) else ""


def day_is_working(day: Any) -> bool:
    """True when the person works or is on call that day."""
    return day_status(day) == STATUS_WORKING


def day_is_absence(day: Any) -> bool:
    """True when the day is booked away: vacation, sickness, VAB, leave or parental."""
    return isinstance(day, dict) and bool(day.get("absence"))


def working_shift(day: Any) -> Shift | None:
    """The shift worked (or stood by for) that day, or None."""
    if not day_is_working(day):
        return None
    shift = day.get("shift")
    return shift if isinstance(shift, dict) and shift.get("start") else None


def is_oncall_shift(shift: Any) -> bool:
    """Whether a shift is on-call stand-by rather than worked time."""
    return isinstance(shift, dict) and shift.get("code") in ONCALL_SHIFT_CODES


def is_called_in_shift(day: Day) -> bool:
    """A called-in overtime shift, which payroll books as overtime, not as a shift."""
    shift = day.get("shift") or {}
    return day.get("source") == SOURCE_OVERTIME and shift.get("code") == OVERTIME_SHIFT_CODE


def counts_as_shift(day: Any) -> bool:
    """A worked rota shift, as payroll counts it: not on-call, not called-in overtime."""
    return (
        day_is_working(day)
        and not day.get("on_call")
        and not is_called_in_shift(day)
        and working_shift(day) is not None
    )


def overtime_hours(day: Any) -> float:
    """Overtime booked on a day; none on a day booked away."""
    if not isinstance(day, dict) or day_is_absence(day):
        return 0.0
    return float(day.get("overtime_hours") or 0.0)


def shift_hours(shift: Any) -> float:
    """Hours a shift spans, from its own start and end."""
    if not isinstance(shift, dict):
        return 0.0
    start = parse_moment(shift.get("start"))
    end = parse_moment(shift.get("end"))
    if start is None or end is None or end <= start:
        return 0.0
    return round((end - start).total_seconds() / 3600, 2)


def type_hours(code: Any, index: ShiftIndex) -> float:
    """Hours of a shift code from the /shift-types HH:MM times (wraps midnight)."""
    item = index.get(code or "")
    if not item or not item.get("start") or not item.get("end"):
        return 0.0
    try:
        sh, sm = (int(x) for x in item["start"].split(":")[:2])
        eh, em = (int(x) for x in item["end"].split(":")[:2])
    except ValueError, AttributeError:
        return 0.0
    minutes = (eh * 60 + em) - (sh * 60 + sm)
    if minutes <= 0:
        minutes += 24 * 60
    return round(minutes / 60, 2)


@dataclass(slots=True)
class Tally:
    """Shift and hour totals over a set of days, split the way payroll splits them.

    On-call is a 24 h stand-by block and overtime is booked separately, so
    neither is folded into the worked figures.
    """

    shifts: int = 0
    worked_hours: float = 0.0
    oncall_days: int = 0
    oncall_hours: float = 0.0
    overtime_hours: float = 0.0

    def as_attrs(self) -> dict[str, Any]:
        """Attribute view for an hours or shifts sensor."""
        return {
            "shifts": self.shifts,
            "worked_hours": self.worked_hours,
            "oncall_days": self.oncall_days,
            "oncall_hours": self.oncall_hours,
            "overtime_hours": self.overtime_hours,
            "total_hours_including_oncall": round(self.worked_hours + self.oncall_hours, 2),
        }


def tally(days: list[Day]) -> Tally:
    """Count shifts and split hours across a set of normalized days."""
    result = Tally()
    for day in days:
        result.overtime_hours += overtime_hours(day)
        if not day_is_working(day):
            continue
        if day.get("on_call"):
            result.oncall_days += 1
            shift = day.get("shift")
            result.oncall_hours += shift_hours(shift) if is_oncall_shift(shift) else ONCALL_HOURS
        elif counts_as_shift(day):
            result.shifts += 1
            result.worked_hours += shift_hours(day.get("shift"))
    result.worked_hours = round(result.worked_hours, 2)
    result.oncall_hours = round(result.oncall_hours, 2)
    result.overtime_hours = round(result.overtime_hours, 2)
    return result


# ---------------------------------------------------------------------------
# Locating yesterday, today and tomorrow
# ---------------------------------------------------------------------------
def today() -> date:
    """Today in Home Assistant's time zone."""
    return dt_util.now().date()


def window_days(data: Data) -> dict[str, Day]:
    """Each date in the own-days window mapped to its day."""
    days = data.get(DATA_SCHEDULE_WINDOW)
    return {day["date"]: day for day in days or [] if isinstance(day, dict) and day.get("date")}


def day_at_offset(data: Data, offset: int) -> Day | None:
    """The window day `offset` days from today (-1, 0 or +1)."""
    return window_days(data).get((today() + timedelta(days=offset)).isoformat())


def today_day(data: Data) -> Day | None:
    """Today's day."""
    return day_at_offset(data, 0)


def tomorrow_day(data: Data) -> Day | None:
    """Tomorrow's day."""
    return day_at_offset(data, 1)


def my_id(data: Data) -> int | None:
    """The key owner's user id, from /me."""
    me = data.get(DATA_ME)
    person = me.get("person") if isinstance(me, dict) else None
    value = person.get("id") if isinstance(person, dict) else None
    return value if isinstance(value, int) else None


# ---------------------------------------------------------------------------
# What is happening now
# ---------------------------------------------------------------------------
class ActiveShift(NamedTuple):
    """The shift that describes what the user is doing now, or today."""

    shift: Shift
    start_date: date
    carried_over: bool
    """True when the shift began yesterday and is still running past midnight."""
    on_call: bool
    colleagues: list[dict[str, Any]] | None
    """Colleagues from /now (overlap over 30 minutes), or None outside a running shift."""
    handover: list[dict[str, Any]] | None


def _running(shift: Shift | None) -> bool:
    end = parse_moment((shift or {}).get("end"))
    start = parse_moment((shift or {}).get("start"))
    now = dt_util.now()
    return start is not None and end is not None and start <= now < end


def _now_current(data: Data) -> ActiveShift | None:
    """/now's current shift, re-checked against the clock (the answer may be minutes old)."""
    block = data.get(DATA_NOW)
    current = block.get("current") if isinstance(block, dict) else None
    if not isinstance(current, dict):
        return None
    shift = normalize_shift(current.get("shift"))
    start_date = parse_iso_date(current.get("date"))
    if shift is None or start_date is None or not _running(shift):
        return None
    return ActiveShift(
        shift=shift,
        start_date=start_date,
        carried_over=start_date < today(),
        on_call=current.get("status") == API_STATUS_ONCALL or is_oncall_shift(shift),
        colleagues=[c for c in current.get("colleagues") or [] if isinstance(c, dict)],
        handover=[c for c in current.get("handover") or [] if isinstance(c, dict)],
    )


def active_shift(data: Data) -> ActiveShift | None:
    """The shift relevant today, or None when nothing is worked.

    /now's current shift first (it keeps a night shift that started yesterday
    until it ends), then yesterday's night shift from the window while it still
    runs, then today's own shift, started or not.  Days booked away never give
    a shift.
    """
    if (current := _now_current(data)) is not None:
        return current

    yesterday = day_at_offset(data, -1)
    shift = working_shift(yesterday)
    if shift is not None and _running(shift):
        return ActiveShift(
            shift,
            parse_iso_date(yesterday["date"]) or today(),
            True,
            bool(yesterday.get("on_call")),
            None,
            None,
        )

    day = today_day(data)
    shift = working_shift(day)
    if shift is not None:
        return ActiveShift(
            shift,
            parse_iso_date(day["date"]) or today(),
            False,
            bool(day.get("on_call")),
            None,
            None,
        )
    return None


def is_working_now(data: Data) -> bool | None:
    """Whether the user is at work today, as opposed to off or only on stand-by.

    A night shift carried over from yesterday counts.  A pure on-call day does
    not, unless the user was called in (overtime booked on the day).
    """
    active = active_shift(data)
    # A worked shift running past midnight, a called-in night from on-call too;
    # only the on-call stand-by block itself is not work.
    if active is not None and active.carried_over and not is_oncall_shift(active.shift):
        return True
    day = today_day(data)
    if day is None:
        return None
    if not day_is_working(day):
        return False
    return not day.get("on_call") or overtime_hours(day) > 0


def is_on_call_today(data: Data) -> bool | None:
    """Whether today is an on-call day."""
    day = today_day(data)
    if day is None:
        return None
    return day_is_working(day) and bool(day.get("on_call"))


def is_absent_today(data: Data) -> bool | None:
    """Whether today is booked away, ignoring the tail of last night's shift."""
    day = today_day(data)
    if day is None:
        return None
    if not day_is_absence(day):
        return False
    active = active_shift(data)
    return not (active is not None and active.carried_over)


# ---------------------------------------------------------------------------
# Co-workers
# ---------------------------------------------------------------------------
def team_day(data: Data, on: date) -> list[dict[str, Any]]:
    """Everyone's raw v2 day on one date, from the team window."""
    block = data.get(DATA_TEAM_WINDOW)
    if not isinstance(block, list):
        return []
    for entry in block:
        if isinstance(entry, dict) and entry.get("date") == on.isoformat():
            return [p for p in entry.get("people") or [] if isinstance(p, dict)]
    return []


def coworkers(data: Data) -> list[dict[str, Any]] | None:
    """Everyone else at work or on call on the day of the shift that matters now.

    During a night shift carried over from yesterday that is yesterday's roster.
    None when the team window has not been fetched (no team:read scope, or the
    API is down), so the count is unknown rather than zero.
    """
    if not isinstance(data.get(DATA_TEAM_WINDOW), list):
        return None
    active = active_shift(data)
    on = active.start_date if active is not None else today()
    me = my_id(data)
    roster = []
    for raw in team_day(data, on):
        person = raw.get("person") if isinstance(raw.get("person"), dict) else {}
        if me is not None and person.get("id") == me:
            continue
        day = normalize_day(raw)
        shift = working_shift(day)
        if shift is None:
            continue
        roster.append(
            {
                "name": person.get("name"),
                "shift_code": shift.get("code"),
                "shift_label": shift.get("label"),
                "start_time": shift.get("start_time"),
                "end_time": shift.get("end_time"),
                "on_call": bool(day.get("on_call")),
                "kind": person.get("kind"),
                "source": day.get("source"),
            }
        )
    return roster


def colleague_names(block: list[dict[str, Any]] | None) -> list[str] | None:
    """Names out of a /now colleagues or handover list."""
    if block is None:
        return None
    names = []
    for entry in block:
        person = entry.get("person") if isinstance(entry.get("person"), dict) else {}
        if person.get("name"):
            names.append(person["name"])
    return names


# ---------------------------------------------------------------------------
# Next shift
# ---------------------------------------------------------------------------
def next_shift(data: Data) -> tuple[date, Shift, bool] | None:
    """(date, shift, on_call) of the next shift from /now."""
    block = data.get(DATA_NOW)
    nxt = block.get("next") if isinstance(block, dict) else None
    if not isinstance(nxt, dict):
        return None
    shift = normalize_shift(nxt.get("shift"))
    on = parse_iso_date(nxt.get("date"))
    if shift is None or on is None:
        return None
    return on, shift, nxt.get("status") == API_STATUS_ONCALL or is_oncall_shift(shift)


def refresh_at(data: Data) -> datetime | None:
    """The next moment /now can change."""
    block = data.get(DATA_NOW)
    return parse_moment(block.get("refresh_at")) if isinstance(block, dict) else None


# ---------------------------------------------------------------------------
# Absences
# ---------------------------------------------------------------------------
def absence_items(data: Data) -> list[dict[str, Any]]:
    """Entries from /absences: one per day away."""
    block = data.get(DATA_ABSENCES)
    if not isinstance(block, list):
        return []
    return [item for item in block if isinstance(item, dict)]
