"""Sensor platform for Periodical."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from homeassistant.components.sensor import (
    ENTITY_ID_FORMAT,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import schedule as sched
from .const import (
    ABSENCE_STATUSES,
    DATA_ABSENCES,
    DATA_ME,
    DATA_PAY_LAST_MONTH,
    DATA_PAY_MONTH,
    DATA_SCHEDULE_MONTH,
    DATA_SCHEDULE_WEEK,
    DATA_SCHEDULE_YEAR,
    DATA_VACATION_BALANCE,
    OB_CODES,
    ONCALL_SHIFT_CODES,
    STATUS_LEAVE,
    STATUS_OFF,
    STATUS_PARENTAL,
    STATUS_SICK,
    STATUS_VAB,
    STATUS_VACATION,
)
from .coordinator import PeriodicalCoordinator
from .entity import PeriodicalEntity, async_cleanup_registry
from .schedule import Attrs, Data

PARALLEL_UPDATES = 0

UNIT_SEK = "SEK"
UNIT_HOURS = "h"
UNIT_DAYS = "days"
UNIT_SHIFTS = "shifts"


@dataclass(frozen=True, kw_only=True)
class PeriodicalSensorDescription(SensorEntityDescription):
    """Describe a Periodical sensor."""

    value_fn: Callable[[Data], Any]
    attr_fn: Callable[[Data], Attrs] | None = None


def _prune(attrs: Attrs) -> Attrs:
    """Drop None values so absent fields do not clutter the attribute table."""
    return {key: value for key, value in attrs.items() if value is not None}


def _as_float(value: Any, digits: int = 2) -> float | None:
    """Coerce an API field to a rounded float, or None if it is not numeric."""
    if value is None:
        return None
    try:
        return round(float(value), digits)
    except TypeError, ValueError:
        return None


def _as_int(value: Any) -> int | None:
    """Coerce an API field to an int, or None if it is not numeric."""
    if value is None:
        return None
    try:
        return int(value)
    except TypeError, ValueError:
        return None


def _shift_color(data: Data, code: Any) -> str | None:
    """A shift's colour from the /shift-types catalog."""
    return (sched.shift_index(data).get(code or "") or {}).get("color")


def _type_label(data: Data, code: Any) -> str | None:
    return (sched.shift_index(data).get(code or "") or {}).get("label")


# ---------------------------------------------------------------------------
# Today
# ---------------------------------------------------------------------------
def _today_start(data: Data) -> datetime | None:
    active = sched.active_shift(data)
    return None if active is None else sched.parse_moment(active.shift.get("start"))


def _today_end(data: Data) -> datetime | None:
    active = sched.active_shift(data)
    return None if active is None else sched.parse_moment(active.shift.get("end"))


def _scheduled_attrs(data: Data, day: dict) -> Attrs:
    """What the rotation planned for the day, worked or not."""
    code = day.get("planned_code")
    if not code:
        return {}
    attrs: Attrs = {"scheduled_shift_code": code, "scheduled_shift_label": _type_label(data, code)}
    item = sched.shift_index(data).get(code) or {}
    if item.get("start") and item.get("end"):
        attrs |= {"scheduled_start_time": item["start"], "scheduled_end_time": item["end"]}
    return attrs


def _today_shift_attrs(data: Data) -> Attrs:
    """Live shift detail, plus what the rotation planned for today.

    On a day booked away the scheduled_* keys still show what the rotation
    says, while the shift_* keys stay empty because nothing is worked.
    """
    day = sched.today_day(data)
    if day is None:
        return {}

    attrs: Attrs = {
        "status": day.get("status"),
        "absence": sched.day_is_absence(day),
        "source": day.get("source"),
    }
    attrs |= _scheduled_attrs(data, day)

    if (active := sched.active_shift(data)) is not None:
        shift = active.shift
        attrs |= {
            "shift_code": shift.get("code"),
            "shift_label": shift.get("label"),
            "shift_color": _shift_color(data, shift.get("code")),
            "start_time": shift.get("start_time"),
            "end_time": shift.get("end_time"),
            "overnight": shift.get("overnight"),
            "shift_date": active.start_date.isoformat(),
            "carried_over": active.carried_over,
            "on_call": active.on_call,
        }

    if overtime := sched.overtime_hours(day):
        attrs["overtime_hours"] = overtime
    return _prune(attrs)


def _coworkers_count(data: Data) -> int | None:
    roster = sched.coworkers(data)
    return None if roster is None else len(roster)


def _coworkers_attrs(data: Data) -> Attrs:
    """The day's roster, and who you actually work alongside.

    same_shift comes from /now while a shift runs: people whose shift overlaps
    yours by more than 30 minutes, which also covers overtime and night shifts
    over midnight.  Before or after the shift it falls back to the same code.
    """
    roster = sched.coworkers(data) or []
    active = sched.active_shift(data)
    same: list[str] | None = None
    if active is not None and active.colleagues is not None:
        same = sched.colleague_names(active.colleagues)
    elif active is not None:
        code = active.shift.get("code")
        same = [p["name"] for p in roster if p.get("shift_code") == code and p.get("name")]
    return _prune(
        {
            "for_carried_over_shift": bool(active and active.carried_over),
            "same_shift": same,
            "handover": sched.colleague_names(active.handover) if active is not None else None,
            "co_workers": roster,
        }
    )


def _status_today(data: Data) -> str | None:
    day = sched.today_day(data)
    return day.get("status") if day else None


def _status_attrs(data: Data) -> Attrs:
    """Day context that has no sensor of its own."""
    day = sched.today_day(data)
    if day is None:
        return {}
    active = sched.active_shift(data)
    attrs: Attrs = {
        "working": sched.is_working_now(data),
        "on_call": sched.is_on_call_today(data),
        "absence": sched.day_is_absence(day),
        "carried_over_shift": bool(active and active.carried_over),
        "date": day.get("date"),
        "source": day.get("source"),
        "planned_shift_code": day.get("planned_code"),
        "late": day.get("late"),
    }
    if day.get("overtime"):
        attrs["overtime"] = day["overtime"]
    if detail := day.get("absence_detail"):
        attrs["absence_type"] = detail.get("type")
        if detail.get("partial"):
            attrs["partial_day"] = detail["partial"]
    return _prune(attrs)


# ---------------------------------------------------------------------------
# Tomorrow
# ---------------------------------------------------------------------------
def _tomorrow_shift_date(data: Data) -> date | None:
    """Tomorrow's date, but only when tomorrow is a working or on-call day."""
    day = sched.tomorrow_day(data)
    if sched.working_shift(day) is None:
        return None
    return sched.parse_iso_date(day.get("date"))


def _tomorrow_time(field: str) -> Callable[[Data], str | None]:
    def value_fn(data: Data) -> str | None:
        shift = sched.working_shift(sched.tomorrow_day(data))
        return shift.get(field) if shift else None

    value_fn.__name__ = f"_tomorrow_{field}"
    return value_fn


def _tomorrow_shift_attrs(data: Data) -> Attrs:
    day = sched.tomorrow_day(data)
    if day is None:
        return {}
    attrs: Attrs = {
        "date": day.get("date"),
        "status": day.get("status"),
        "absence": sched.day_is_absence(day),
        "working": sched.day_is_working(day),
        "on_call": bool(day.get("on_call")),
        "source": day.get("source"),
    }
    attrs |= _scheduled_attrs(data, day)
    if (shift := sched.working_shift(day)) is not None:
        attrs |= {
            "shift_code": shift.get("code"),
            "shift_label": shift.get("label"),
            "shift_color": _shift_color(data, shift.get("code")),
            "start_time": shift.get("start_time"),
            "end_time": shift.get("end_time"),
        }
    return _prune(attrs)


# ---------------------------------------------------------------------------
# Week / month / year aggregates
# ---------------------------------------------------------------------------
def _days_or_none(data: Data, key: str) -> list[dict] | None:
    """Normalized days for a schedule block, or None when it has no data yet.

    An empty week is 0 shifts, a missing week is unknown; collapsing the two
    turns a genuine zero into an unavailable sensor.
    """
    block = data.get(key)
    return block if isinstance(block, list) else None


def _tally(data: Data, key: str) -> sched.Tally | None:
    days = _days_or_none(data, key)
    return None if days is None else sched.tally(days)


def _count_status(days: list[dict], status: str) -> int:
    return sum(1 for day in days if sched.day_status(day) == status)


def _week_shifts(data: Data) -> int | None:
    totals = _tally(data, DATA_SCHEDULE_WEEK)
    return None if totals is None else totals.shifts


def _week_hours(data: Data) -> float | None:
    totals = _tally(data, DATA_SCHEDULE_WEEK)
    return None if totals is None else totals.worked_hours


def _week_attrs(data: Data) -> Attrs:
    """Day-by-day breakdown; carried by Shifts This Week only."""
    days = _days_or_none(data, DATA_SCHEDULE_WEEK)
    if days is None:
        return {}
    breakdown = []
    for day in days:
        shift = day.get("shift") or {}
        breakdown.append(
            {
                "date": day.get("date"),
                "status": day.get("status"),
                "working": sched.day_is_working(day),
                "absence": sched.day_is_absence(day),
                "on_call": bool(day.get("on_call")),
                "overtime_hours": sched.overtime_hours(day),
                "shift_code": shift.get("code") or day.get("planned_code"),
                "shift_label": shift.get("label") or _type_label(data, day.get("planned_code")),
                "start_time": shift.get("start_time"),
                "end_time": shift.get("end_time"),
                "planned_shift_code": day.get("planned_code"),
                "source": day.get("source"),
            }
        )
    return {
        "days": breakdown,
        "absence_days": sum(1 for entry in breakdown if entry["absence"]),
    }


def _week_hours_attrs(data: Data) -> Attrs:
    totals = _tally(data, DATA_SCHEDULE_WEEK)
    return {} if totals is None else totals.as_attrs()


def _year_shifts(data: Data) -> int | None:
    totals = _tally(data, DATA_SCHEDULE_YEAR)
    return None if totals is None else totals.shifts


def _year_remaining_shifts(data: Data) -> int | None:
    days = _days_or_none(data, DATA_SCHEDULE_YEAR)
    if days is None:
        return None
    today = sched.today().isoformat()
    return sum(1 for day in days if sched.counts_as_shift(day) and day["date"] >= today)


def _year_hours(data: Data) -> float | None:
    totals = _tally(data, DATA_SCHEDULE_YEAR)
    return None if totals is None else totals.worked_hours


def _year_hours_attrs(data: Data) -> Attrs:
    days = _days_or_none(data, DATA_SCHEDULE_YEAR)
    if days is None:
        return {}
    return sched.tally(days).as_attrs() | {
        "vacation_days": _count_status(days, STATUS_VACATION),
        "absence_days": sum(1 for day in days if sched.day_is_absence(day)),
    }


def _month_working_days(data: Data) -> int | None:
    totals = _tally(data, DATA_SCHEDULE_MONTH)
    return None if totals is None else totals.shifts


def _month_attrs(data: Data) -> Attrs:
    days = _days_or_none(data, DATA_SCHEDULE_MONTH)
    if days is None:
        return {}
    today = sched.today()
    attrs: Attrs = sched.tally(days).as_attrs() | {
        "absence_days": sum(1 for day in days if sched.day_is_absence(day)),
        "vacation_days": _count_status(days, STATUS_VACATION),
        "off_days": _count_status(days, STATUS_OFF),
        "month": today.month,
        "year": today.year,
        "ob_total": _ob_total(data, DATA_PAY_MONTH),
    }
    return _prune(attrs)


# ---------------------------------------------------------------------------
# Next shift
# ---------------------------------------------------------------------------
def _next_shift_date(data: Data) -> date | None:
    nxt = sched.next_shift(data)
    return None if nxt is None else nxt[0]


def _next_shift_time(field: str) -> Callable[[Data], str | None]:
    def value_fn(data: Data) -> str | None:
        nxt = sched.next_shift(data)
        return None if nxt is None else nxt[1].get(field)

    value_fn.__name__ = f"_next_shift_{field}"
    return value_fn


def _next_shift_attrs(data: Data) -> Attrs:
    nxt = sched.next_shift(data)
    if nxt is None:
        return {}
    on, shift, on_call = nxt
    return _prune(
        {
            "days_from_today": (on - sched.today()).days,
            "shift_code": shift.get("code"),
            "shift_label": shift.get("label"),
            "shift_color": _shift_color(data, shift.get("code")),
            "start_time": shift.get("start_time"),
            "end_time": shift.get("end_time"),
            "start": shift.get("start"),
            "end": shift.get("end"),
            "overnight": shift.get("overnight"),
            "on_call": on_call,
        }
    )


# ---------------------------------------------------------------------------
# Vacation
# ---------------------------------------------------------------------------
def _vacation_block(data: Data) -> Data:
    block = data.get(DATA_VACATION_BALANCE)
    return block if isinstance(block, dict) else {}


def _vacation_field(key: str) -> Callable[[Data], Any]:
    def value_fn(data: Data) -> Any:
        return _vacation_block(data).get(key)

    value_fn.__name__ = f"_vacation_{key}"
    return value_fn


def _vacation_total(data: Data) -> float | None:
    """Days to take this vacation year: the entitlement plus days saved from before."""
    block = _vacation_block(data)
    entitled = block.get("entitled_days")
    if entitled is None:
        return None
    return entitled + (block.get("saved_from_previous") or 0)


def _vacation_attrs(data: Data) -> Attrs:
    block = _vacation_block(data)
    if not block:
        return {}
    keep = ("year", "year_start", "year_end", "entitled_days", "saved_from_previous", "used_days")
    attrs = {key: block[key] for key in keep if block.get(key) is not None}
    attrs["total_available"] = _vacation_total(data)
    if (days := _days_or_none(data, DATA_SCHEDULE_YEAR)) is not None:
        attrs["vacation_days_scheduled"] = _count_status(days, STATUS_VACATION)
    return _prune(attrs)


# ---------------------------------------------------------------------------
# Pay: /people/me/pay is the payslip as rows {key, label, quantity, unit, amount}
# plus gross, tax and net.
# ---------------------------------------------------------------------------
def _pay(data: Data, key: str = DATA_PAY_MONTH) -> Data:
    block = data.get(key)
    return block if isinstance(block, dict) else {}


def _rows(data: Data, key: str = DATA_PAY_MONTH) -> list[dict]:
    rows = _pay(data, key).get("rows")
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _row_sum(
    data: Data, match: Callable[[str], bool], field: str, key: str = DATA_PAY_MONTH
) -> float | None:
    """Sum of one field over the payslip rows whose key matches, or None without a payslip."""
    if not _pay(data, key):
        return None
    total = 0.0
    for row in _rows(data, key):
        if match(str(row.get("key") or "")):
            total += _as_float(row.get(field)) or 0.0
    return round(total, 2)


def _is_oncall_row(key: str) -> bool:
    return key.startswith("oc_") or key == "oc"


def _is_overtime_row(key: str) -> bool:
    return key == "ot" or key.startswith("ot_")


def _ob_total(data: Data, key: str = DATA_PAY_MONTH) -> float | None:
    return _row_sum(data, lambda k: k in OB_CODES, "amount", key)


def _deductions(data: Data, key: str = DATA_PAY_MONTH) -> float | None:
    """Absence deductions (waiting day, sick leave and the like) as a positive amount."""
    if not _pay(data, key):
        return None
    total = sum(
        (
            -(_as_float(row.get("amount")) or 0.0)
            for row in _rows(data, key)
            if (_as_float(row.get("amount")) or 0.0) < 0
        ),
        0.0,
    )
    return round(total, 2)


def _ob_by_code(data: Data, field: str, key: str = DATA_PAY_MONTH) -> dict[str, float]:
    out = {code: 0.0 for code in OB_CODES}
    for row in _rows(data, key):
        if row.get("key") in out:
            out[row["key"]] = _as_float(row.get(field)) or 0.0
    return out


def _pay_value(field: str, key: str = DATA_PAY_MONTH) -> Callable[[Data], float | None]:
    def value_fn(data: Data) -> float | None:
        return _as_float(_pay(data, key).get(field))

    value_fn.__name__ = f"_pay_{key}_{field}"
    return value_fn


def _base_salary(data: Data, key: str = DATA_PAY_MONTH) -> float | None:
    for row in _rows(data, key):
        if row.get("key") == "base":
            return _as_float(row.get("amount"))
    return None


def _pay_common_attrs(data: Data, key: str) -> Attrs:
    block = _pay(data, key)
    if not block:
        return {}
    month = str(block.get("month") or "")
    return {
        "year": int(month[:4]) if month[:4].isdigit() else None,
        "month": int(month[5:7]) if month[5:7].isdigit() else None,
        "brutto_pay": _as_float(block.get("gross")),
        "tax": _as_float(block.get("tax")),
        "base_salary": _base_salary(data, key),
        "ob_pay": _ob_by_code(data, "amount", key),
        "ob_hours": _ob_by_code(data, "quantity", key),
        "ob_total_pay": _ob_total(data, key),
        "oncall_pay": _row_sum(data, _is_oncall_row, "amount", key),
        "ot_pay": _row_sum(data, _is_overtime_row, "amount", key),
        "absence_deduction": _deductions(data, key),
        "outside_employment": block.get("outside_employment"),
        "rows": _rows(data, key),
    }


def _pay_attrs(data: Data) -> Attrs:
    return _prune(_pay_common_attrs(data, DATA_PAY_MONTH))


def _month_days_of(data: Data, year: int, month: int) -> list[dict] | None:
    """A month's normalized days, from the month or year schedule."""
    today = sched.today()
    if (year, month) == (today.year, today.month):
        return _days_or_none(data, DATA_SCHEDULE_MONTH)
    days = _days_or_none(data, DATA_SCHEDULE_YEAR)
    if days is None:
        return None
    prefix = f"{year:04d}-{month:02d}-"
    found = [day for day in days if day["date"].startswith(prefix)]
    return found or None


def _last_month_attrs(data: Data) -> Attrs:
    attrs = _pay_common_attrs(data, DATA_PAY_LAST_MONTH)
    if attrs.get("year") and attrs.get("month"):
        days = _month_days_of(data, attrs["year"], attrs["month"])
        if days is not None:
            totals = sched.tally(days)
            attrs |= {"num_shifts": totals.shifts, "total_hours": totals.worked_hours}
    return _prune(attrs)


def _month_count(status: str) -> Callable[[Data], int | None]:
    def value_fn(data: Data) -> int | None:
        days = _days_or_none(data, DATA_SCHEDULE_MONTH)
        return None if days is None else _count_status(days, status)

    value_fn.__name__ = f"_month_{status}_days"
    return value_fn


def _absent_hours(data: Data, statuses: frozenset[str]) -> float | None:
    """Hours of the rotation shifts missed on this month's days with these statuses."""
    days = _days_or_none(data, DATA_SCHEDULE_MONTH)
    if days is None:
        return None
    index = sched.shift_index(data)
    total = 0.0
    for day in days:
        code = day.get("planned_code")
        if sched.day_status(day) in statuses and code and code not in ONCALL_SHIFT_CODES:
            total += sched.type_hours(code, index)
    return round(total, 2)


def _sick_hours(data: Data) -> float | None:
    return _absent_hours(data, frozenset({STATUS_SICK}))


def _month_hours(data: Data) -> float | None:
    totals = _tally(data, DATA_SCHEDULE_MONTH)
    return None if totals is None else totals.worked_hours


def _oncall_pay(data: Data) -> float | None:
    return _row_sum(data, _is_oncall_row, "amount")


def _oncall_hours(data: Data) -> float | None:
    return _row_sum(data, _is_oncall_row, "quantity")


def _overtime_pay(data: Data) -> float | None:
    return _row_sum(data, _is_overtime_row, "amount")


def _ob_summary_attrs(data: Data) -> Attrs:
    if not _pay(data):
        return {}
    pay = _ob_by_code(data, "amount")
    hours = _ob_by_code(data, "quantity")
    attrs: Attrs = {"total_hours": round(sum(hours.values()), 2)}
    for code in OB_CODES:
        attrs[f"{code.lower()}_pay"] = round(pay[code], 2)
        attrs[f"{code.lower()}_hours"] = round(hours[code], 2)
    return attrs


def _absence_summary_attrs(data: Data) -> Attrs:
    days = _days_or_none(data, DATA_SCHEDULE_MONTH)
    if days is None:
        return {}
    attrs: Attrs = {
        "absence_hours": _absent_hours(data, ABSENCE_STATUSES),
        "sick_days": _count_status(days, STATUS_SICK),
        "sick_hours": _absent_hours(data, frozenset({STATUS_SICK})),
        "vab_days": _count_status(days, STATUS_VAB),
        "vab_hours": _absent_hours(data, frozenset({STATUS_VAB})),
        "leave_days": _count_status(days, STATUS_LEAVE),
        "leave_hours": _absent_hours(data, frozenset({STATUS_LEAVE})),
        "parental_days": _count_status(days, STATUS_PARENTAL),
        "parental_hours": _absent_hours(data, frozenset({STATUS_PARENTAL})),
        "vacation_days": _count_status(days, STATUS_VACATION),
    }
    for row in _rows(data):
        amount = _as_float(row.get("amount")) or 0.0
        if amount < 0 and row.get("key"):
            attrs[f"{row['key']}_deduction"] = round(-amount, 2)
            attrs[f"{row['key']}_hours"] = _as_float(row.get("quantity"))
    return _prune(attrs)


# ---------------------------------------------------------------------------
# Absences and account
# ---------------------------------------------------------------------------
def _absences_count(data: Data) -> int | None:
    return None if data.get(DATA_ABSENCES) is None else len(sched.absence_items(data))


def _absences_attrs(data: Data) -> Attrs:
    return {"absences": sched.absence_items(data)}


def _me(data: Data) -> Data:
    me = data.get(DATA_ME)
    return me if isinstance(me, dict) else {}


def _me_name(data: Data) -> str | None:
    person = _me(data).get("person") or {}
    if name := person.get("name"):
        return str(name)
    uid = person.get("id")
    return f"User {uid}" if uid is not None else None


def _me_attrs(data: Data) -> Attrs:
    """Who the key belongs to and what it may read; never the key itself."""
    me = _me(data)
    person = me.get("person") or {}
    key = me.get("key") or {}
    return _prune(
        {
            "id": person.get("id"),
            "name": person.get("name"),
            "kind": person.get("kind"),
            "position": person.get("position"),
            "active": person.get("active"),
            "role": me.get("role"),
            "key_name": key.get("name"),
            "key_scopes": key.get("scopes"),
            "key_created_at": key.get("created_at"),
            "key_expires_at": key.get("expires_at"),
        }
    )


# ---------------------------------------------------------------------------
# Descriptions
#
# Names come from translations/en.json via translation_key; no description
# carries a redundant `name=` that Home Assistant would ignore anyway.
# ---------------------------------------------------------------------------
SENSOR_DESCRIPTIONS: tuple[PeriodicalSensorDescription, ...] = (
    # --- Today -------------------------------------------------------------
    PeriodicalSensorDescription(
        key="shift_start_today",
        translation_key="shift_start_today",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_today_start,
        attr_fn=_today_shift_attrs,
    ),
    PeriodicalSensorDescription(
        key="shift_end_today",
        translation_key="shift_end_today",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_today_end,
    ),
    PeriodicalSensorDescription(
        key="status_today",
        translation_key="status_today",
        value_fn=_status_today,
        attr_fn=_status_attrs,
    ),
    PeriodicalSensorDescription(
        key="coworkers_today",
        translation_key="coworkers_today",
        native_unit_of_measurement="people",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_coworkers_count,
        attr_fn=_coworkers_attrs,
    ),
    # --- Upcoming ----------------------------------------------------------
    PeriodicalSensorDescription(
        key="tomorrow_shift_date",
        translation_key="tomorrow_shift_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=_tomorrow_shift_date,
        attr_fn=_tomorrow_shift_attrs,
    ),
    PeriodicalSensorDescription(
        key="tomorrow_shift_start",
        translation_key="tomorrow_shift_start",
        value_fn=_tomorrow_time("start_time"),
    ),
    PeriodicalSensorDescription(
        key="tomorrow_shift_end",
        translation_key="tomorrow_shift_end",
        value_fn=_tomorrow_time("end_time"),
    ),
    PeriodicalSensorDescription(
        key="next_shift_date",
        translation_key="next_shift_date",
        device_class=SensorDeviceClass.DATE,
        value_fn=_next_shift_date,
        attr_fn=_next_shift_attrs,
    ),
    PeriodicalSensorDescription(
        key="next_shift_start",
        translation_key="next_shift_start",
        value_fn=_next_shift_time("start_time"),
    ),
    PeriodicalSensorDescription(
        key="next_shift_end",
        translation_key="next_shift_end",
        value_fn=_next_shift_time("end_time"),
    ),
    # --- Aggregates --------------------------------------------------------
    PeriodicalSensorDescription(
        key="shifts_this_week",
        translation_key="shifts_this_week",
        native_unit_of_measurement=UNIT_SHIFTS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_week_shifts,
        attr_fn=_week_attrs,
    ),
    PeriodicalSensorDescription(
        key="hours_this_week",
        translation_key="hours_this_week",
        native_unit_of_measurement=UNIT_HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_week_hours,
        attr_fn=_week_hours_attrs,
    ),
    PeriodicalSensorDescription(
        key="working_days_month",
        translation_key="working_days_month",
        native_unit_of_measurement=UNIT_DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_month_working_days,
        attr_fn=_month_attrs,
    ),
    PeriodicalSensorDescription(
        key="shifts_this_year",
        translation_key="shifts_this_year",
        native_unit_of_measurement=UNIT_SHIFTS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_year_shifts,
    ),
    PeriodicalSensorDescription(
        key="shifts_remaining_year",
        translation_key="shifts_remaining_year",
        native_unit_of_measurement=UNIT_SHIFTS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_year_remaining_shifts,
    ),
    PeriodicalSensorDescription(
        key="hours_this_year",
        translation_key="hours_this_year",
        native_unit_of_measurement=UNIT_HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_year_hours,
        attr_fn=_year_hours_attrs,
    ),
    # --- Vacation ----------------------------------------------------------
    PeriodicalSensorDescription(
        key="vacation_remaining",
        translation_key="vacation_remaining",
        native_unit_of_measurement=UNIT_DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_vacation_field("remaining_days"),
        attr_fn=_vacation_attrs,
    ),
    PeriodicalSensorDescription(
        key="vacation_used",
        translation_key="vacation_used",
        native_unit_of_measurement=UNIT_DAYS,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=_vacation_field("used_days"),
    ),
    PeriodicalSensorDescription(
        key="vacation_total",
        translation_key="vacation_total",
        native_unit_of_measurement=UNIT_DAYS,
        value_fn=_vacation_total,
    ),
    # --- Pay ---------------------------------------------------------------
    PeriodicalSensorDescription(
        key="pay_month_netto",
        translation_key="pay_month_netto",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_pay_value("net"),
        attr_fn=_pay_attrs,
    ),
    PeriodicalSensorDescription(
        key="pay_last_month_netto",
        translation_key="pay_last_month_netto",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_pay_value("net", DATA_PAY_LAST_MONTH),
        attr_fn=_last_month_attrs,
    ),
    PeriodicalSensorDescription(
        key="pay_month_gross",
        translation_key="pay_month_gross",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_pay_value("gross"),
    ),
    PeriodicalSensorDescription(
        key="pay_month_hours",
        translation_key="pay_month_hours",
        native_unit_of_measurement=UNIT_HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_month_hours,
    ),
    PeriodicalSensorDescription(
        key="pay_month_shifts",
        translation_key="pay_month_shifts",
        native_unit_of_measurement=UNIT_SHIFTS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_month_working_days,
    ),
    PeriodicalSensorDescription(
        key="pay_oncall_month",
        translation_key="pay_oncall_month",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_oncall_pay,
    ),
    PeriodicalSensorDescription(
        key="pay_oncall_hours_month",
        translation_key="pay_oncall_hours_month",
        native_unit_of_measurement=UNIT_HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_oncall_hours,
    ),
    PeriodicalSensorDescription(
        key="pay_overtime_month",
        translation_key="pay_overtime_month",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_overtime_pay,
    ),
    PeriodicalSensorDescription(
        key="pay_sick_days_month",
        translation_key="pay_sick_days_month",
        native_unit_of_measurement=UNIT_DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_month_count(STATUS_SICK),
    ),
    PeriodicalSensorDescription(
        key="pay_sick_hours_month",
        translation_key="pay_sick_hours_month",
        native_unit_of_measurement=UNIT_HOURS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_sick_hours,
    ),
    PeriodicalSensorDescription(
        key="pay_vab_days_month",
        translation_key="pay_vab_days_month",
        native_unit_of_measurement=UNIT_DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_month_count(STATUS_VAB),
    ),
    PeriodicalSensorDescription(
        key="pay_leave_days_month",
        translation_key="pay_leave_days_month",
        native_unit_of_measurement=UNIT_DAYS,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_month_count(STATUS_LEAVE),
    ),
    # Family summaries: these have no per-field equivalent, so they are the
    # only place the per-OB-code and per-absence-type figures are exposed.
    PeriodicalSensorDescription(
        key="ob_summary",
        translation_key="ob_summary",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_ob_total,
        attr_fn=_ob_summary_attrs,
    ),
    PeriodicalSensorDescription(
        key="absence_summary",
        translation_key="absence_summary",
        native_unit_of_measurement=UNIT_SEK,
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_deductions,
        attr_fn=_absence_summary_attrs,
    ),
    # --- Diagnostic --------------------------------------------------------
    PeriodicalSensorDescription(
        key="absences_count",
        translation_key="absences_count",
        native_unit_of_measurement="absences",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=_absences_count,
        attr_fn=_absences_attrs,
    ),
    PeriodicalSensorDescription(
        key="account",
        translation_key="account",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=_me_name,
        attr_fn=_me_attrs,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Periodical sensors."""
    coordinator: PeriodicalCoordinator = entry.runtime_data
    async_cleanup_registry(hass, entry, SENSOR_DESCRIPTIONS, "sensor")
    async_add_entities(
        PeriodicalSensor(coordinator, entry, description) for description in SENSOR_DESCRIPTIONS
    )


class PeriodicalSensor(PeriodicalEntity, SensorEntity):
    """A single Periodical sensor."""

    entity_description: PeriodicalSensorDescription

    def __init__(
        self,
        coordinator: PeriodicalCoordinator,
        entry: ConfigEntry,
        description: PeriodicalSensorDescription,
    ) -> None:
        """Initialise the sensor from its description."""
        super().__init__(coordinator, entry, description, ENTITY_ID_FORMAT)

    @property
    def native_value(self) -> Any:
        """State, or None if the payload could not be read."""
        return self._evaluate(self.entity_description.value_fn, "value")
