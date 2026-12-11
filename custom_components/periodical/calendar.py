"""Periodical calendar: worked shifts with their real times, absences as all-day events."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
from typing import Any

from homeassistant.components.calendar import (
    CalendarEntity,
    CalendarEntityDescription,
    CalendarEvent,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import schedule as sched
from .const import (
    DATA_SCHEDULE_NEXT_YEAR,
    DATA_SCHEDULE_WEEK,
    DATA_SCHEDULE_WINDOW,
    DATA_SCHEDULE_YEAR,
    DOMAIN,
)
from .coordinator import PeriodicalCoordinator
from .entity import PeriodicalEntity

PARALLEL_UPDATES = 0

_LOGGER = logging.getLogger(__name__)
DESCRIPTION = CalendarEntityDescription(key="shifts", translation_key="shifts")
# Day status -> absence code in the /shift-types catalog (its label is the name shown, e.g. SEM = "Semester").
ABSENCE_CODES = {"vacation": "SEM", "sick": "SICK", "vab": "VAB", "leave": "LEAVE"}
FALLBACK_LABELS = {
    "en": {
        "vacation": "Vacation",
        "sick": "Sick",
        "vab": "Sick-child care",
        "leave": "Leave",
        "parental": "Parental leave",
    },
    "sv": {
        "vacation": "Semester",
        "sick": "Sjuk",
        "vab": "VAB",
        "leave": "Ledigt",
        "parental": "Föräldraledig",
    },
}
# Event description texts, in Home Assistant's language (shift names themselves come from the Periodical API)
TEXT = {
    "en": {"code": "Code", "oncall": "On call", "coworkers": "Co-workers", "instead": "Instead of"},
    "sv": {
        "code": "Kod",
        "oncall": "Beredskap",
        "coworkers": "Kollegor",
        "instead": "I stället för",
    },
}


# English names for the Periodical shift codes; Swedish uses the service's own labels.
EN_SHIFT_NAMES = {
    "N1": "Day shift",
    "N2": "Evening shift",
    "N3": "Night shift",
    "OC": "On call",
    "OT": "Overtime",
    "OT-N1": "Overtime (day shift)",
    "OT-N2": "Overtime (evening shift)",
    "OT-N3": "Overtime (night shift)",
    "SEM": "Vacation",
    "SICK": "Sick",
    "VAB": "Sick-child care",
    "LEAVE": "Leave",
    "OFF": "Off",
}


def _shift_name(code: str | None, label: str | None, lang: str) -> str | None:
    if lang == "en" and code in EN_SHIFT_NAMES:
        return EN_SHIFT_NAMES[code]
    return label


def _lang(language: str | None) -> str:
    return "sv" if (language or "").lower().startswith("sv") else "en"


def _days_by_date(data: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """All known days; fresher sources (week, then the realtime window) win over the year."""
    out: dict[str, dict[str, Any]] = {}
    for key in (
        DATA_SCHEDULE_YEAR,
        DATA_SCHEDULE_NEXT_YEAR,
        DATA_SCHEDULE_WEEK,
        DATA_SCHEDULE_WINDOW,
    ):
        for day in data.get(key) or []:
            if isinstance(day, dict) and day.get("date"):
                out[day["date"]] = day
    return out


def _team_names(data: dict[str, Any], on: date) -> list[str]:
    """Who else works or is on call that date, where the team window covers it."""
    me = sched.my_id(data)
    names = []
    for raw in sched.team_day(data, on):
        person = raw.get("person") or {}
        if me is not None and person.get("id") == me:
            continue
        if sched.working_shift(sched.normalize_day(raw)) is not None and person.get("name"):
            names.append(person["name"])
    return names


def _event(
    day: dict[str, Any], data: dict[str, Any], index: dict[str, Any], lang: str = "en"
) -> CalendarEvent | None:
    t, fallback = TEXT[lang], FALLBACK_LABELS[lang]
    on = sched.parse_iso_date(day.get("date"))
    if on is None:
        return None
    shift = sched.working_shift(day)
    planned = day.get("planned_code")
    if shift is not None:
        start = sched.parse_moment(shift.get("start"))
        end = sched.parse_moment(shift.get("end"))
        if start is None or end is None or end <= start:
            return None
        code = shift.get("code")
        label = (
            _shift_name(code, shift.get("label"), lang)
            or code
            or ("Pass" if lang == "sv" else "Shift")
        )
        replaced = (
            _shift_name(planned, index.get(planned, {}).get("label"), lang)
            if planned and planned != code and planned != "OFF"
            else None
        )
        names = _team_names(data, on)
        details = [
            f"{t['code']}: {code}" if code else None,
            t["oncall"] if day.get("on_call") else None,
            f"{t['instead']}: {replaced}" if replaced else None,
            f"{t['coworkers']}: {', '.join(names)}" if names else None,
        ]
        return CalendarEvent(
            start=start,
            end=end,
            summary=label,
            description="\n".join(x for x in details if x) or None,
            uid=f"{DOMAIN}-{day['date']}-{code}",
        )
    status = (day.get("status") or "").lower()
    if sched.day_is_absence(day):
        replaced = (
            _shift_name(planned, index.get(planned or "", {}).get("label"), lang)
            if planned and planned != "OFF"
            else None
        )
        code = ABSENCE_CODES.get(status, "")
        summary = (
            _shift_name(code, index.get(code, {}).get("label"), lang)
            or fallback.get(status)
            or status.capitalize()
            or "Absence"
        )
        return CalendarEvent(
            start=on,
            end=on + timedelta(days=1),
            summary=summary,
            description=f"{t['instead']}: {replaced}" if replaced else None,
            uid=f"{DOMAIN}-{day['date']}-{status}",
        )
    return None  # off days are left out


def build_events(data: dict[str, Any], language: str | None = None) -> list[CalendarEvent]:
    index, lang = sched.shift_index(data), _lang(language)
    events = [e for e in (_event(d, data, index, lang) for d in _days_by_date(data).values()) if e]
    return sorted(events, key=lambda e: _sort_key(e.start))


def _sort_key(value: date | datetime) -> datetime:
    if isinstance(value, datetime):
        return dt_util.as_utc(value)
    return dt_util.as_utc(
        datetime.combine(value, datetime.min.time(), tzinfo=dt_util.DEFAULT_TIME_ZONE)
    )


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback
) -> None:
    """Set up the shift calendar."""
    coordinator: PeriodicalCoordinator = entry.runtime_data
    async_add_entities([PeriodicalCalendar(coordinator, entry)])


class PeriodicalCalendar(PeriodicalEntity, CalendarEntity):
    """Shifts (this year and next) on the Home Assistant calendar."""

    def __init__(self, coordinator: PeriodicalCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, DESCRIPTION, "calendar.{}")
        self._events: list[CalendarEvent] = []
        self._rebuild()

    @callback
    def _rebuild(self) -> None:
        self._events = build_events(
            self.coordinator.data or {}, self.coordinator.hass.config.language
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        self._rebuild()
        super()._handle_coordinator_update()

    @property
    def event(self) -> CalendarEvent | None:
        """The shift/absence happening now, or the next one."""
        now = dt_util.now()
        return next((e for e in self._events if _sort_key(e.end) > dt_util.as_utc(now)), None)

    async def async_get_events(
        self, hass: HomeAssistant, start_date: datetime, end_date: datetime
    ) -> list[CalendarEvent]:
        """Events overlapping the requested range (this year and next are cached)."""
        s, e = dt_util.as_utc(start_date), dt_util.as_utc(end_date)
        return [ev for ev in self._events if _sort_key(ev.end) > s and _sort_key(ev.start) < e]
