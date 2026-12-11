"""Binary sensor platform for Periodical."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from homeassistant.components.binary_sensor import (
    ENTITY_ID_FORMAT,
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from . import schedule as sched
from .const import ABSENCE_STATUSES, DATA_ABSENCES, DATA_API_HEALTH, DATA_ME
from .coordinator import PeriodicalCoordinator
from .entity import PeriodicalEntity, async_cleanup_registry
from .schedule import Attrs, Data

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class PeriodicalBinarySensorDescription(BinarySensorEntityDescription):
    """Describe a Periodical binary sensor."""

    is_on_fn: Callable[[Data], bool | None]
    attr_fn: Callable[[Data], Attrs] | None = None


def _working_attrs(data: Data) -> Attrs:
    day = sched.today_day(data)
    if day is None:
        return {}
    active = sched.active_shift(data)
    shift = (active.shift if active is not None else None) or day.get("shift") or {}
    attrs: Attrs = {
        "status": day.get("status"),
        "shift_code": shift.get("code"),
        "scheduled_shift_code": day.get("planned_code"),
        "scheduled_shift_label": (
            sched.shift_index(data).get(day.get("planned_code") or "") or {}
        ).get("label"),
        "carried_over_shift": bool(active and active.carried_over),
        "source": day.get("source"),
    }
    if overtime := sched.overtime_hours(day):
        attrs["overtime_hours"] = overtime
    return {key: value for key, value in attrs.items() if value is not None}


def _on_call_attrs(data: Data) -> Attrs:
    day = sched.today_day(data)
    if day is None:
        return {}
    return {
        "date": day.get("date"),
        "called_in": sched.overtime_hours(day) > 0,
        "overtime_hours": sched.overtime_hours(day),
    }


def _is_absent_today(data: Data) -> bool | None:
    """Absent today: the day's own status, with /absences as a cross-check.

    While last night's shift still runs the user is at work, so a day booked
    away only counts once that shift has ended.
    """
    absent = sched.is_absent_today(data)
    if absent is not None:
        return absent
    if data.get(DATA_ABSENCES) is None:
        return None
    today = dt_util.now().date().isoformat()
    return any(
        item.get("date") == today and item.get("type") in ABSENCE_STATUSES
        for item in sched.absence_items(data)
    )


def _absence_attrs(data: Data) -> Attrs:
    day = sched.today_day(data)
    if day is None:
        return {}
    attrs: Attrs = {"status": day.get("status"), "date": day.get("date")}
    if sched.day_is_absence(day):
        attrs["absence_type"] = sched.day_status(day)
    if (detail := day.get("absence_detail")) and detail.get("partial"):
        attrs["partial_day"] = detail["partial"]
    return attrs


def _account_active(data: Data) -> bool | None:
    """Whether the account is active, from /me."""
    me = data.get(DATA_ME)
    person = me.get("person") if isinstance(me, dict) else None
    value = person.get("active") if isinstance(person, dict) else None
    return None if value is None else bool(value)


def _api_problem(data: Data) -> bool | None:
    health = data.get(DATA_API_HEALTH)
    if not isinstance(health, dict):
        return None
    api = health.get("api") if isinstance(health.get("api"), dict) else {}
    return bool(
        not health.get("connected", False)
        or health.get("partial_failure")
        or health.get("using_stale_data")
        or health.get("failed_endpoints")
        or api.get("circuit_open")
    )


def _api_health_attrs(data: Data) -> Attrs:
    health = data.get(DATA_API_HEALTH)
    if not isinstance(health, dict):
        return {}
    api = health.get("api") if isinstance(health.get("api"), dict) else {}
    # Operational status only.  Granular counters (request/retry/DNS/timeout
    # totals, backoff timers) stay on the client for the debug log.
    attrs: Attrs = {
        "connected": health.get("connected"),
        "partial_failure": health.get("partial_failure"),
        "using_stale_data": health.get("using_stale_data"),
        "failed_endpoints": health.get("failed_endpoints"),
        "stale_endpoints": health.get("stale_endpoints"),
        "forbidden_endpoints": health.get("forbidden_endpoints"),
        "last_error": health.get("last_error"),
        "api_circuit_open": api.get("circuit_open"),
        "api_last_success": api.get("last_success"),
    }
    return {key: value for key, value in attrs.items() if value is not None}


BINARY_SENSOR_DESCRIPTIONS: tuple[PeriodicalBinarySensorDescription, ...] = (
    PeriodicalBinarySensorDescription(
        key="working_today",
        translation_key="working_today",
        device_class=BinarySensorDeviceClass.OCCUPANCY,
        is_on_fn=sched.is_working_now,
        attr_fn=_working_attrs,
    ),
    PeriodicalBinarySensorDescription(
        key="on_call_today",
        translation_key="on_call_today",
        is_on_fn=sched.is_on_call_today,
        attr_fn=_on_call_attrs,
    ),
    # Deliberately no device_class: being on holiday is not a PROBLEM.
    PeriodicalBinarySensorDescription(
        key="absent_today",
        translation_key="absent_today",
        is_on_fn=_is_absent_today,
        attr_fn=_absence_attrs,
    ),
    PeriodicalBinarySensorDescription(
        key="api_problem",
        translation_key="api_problem",
        device_class=BinarySensorDeviceClass.PROBLEM,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=_api_problem,
        attr_fn=_api_health_attrs,
    ),
    PeriodicalBinarySensorDescription(
        key="account_active",
        translation_key="account_active",
        device_class=BinarySensorDeviceClass.RUNNING,
        entity_category=EntityCategory.DIAGNOSTIC,
        is_on_fn=_account_active,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Periodical binary sensors."""
    coordinator: PeriodicalCoordinator = entry.runtime_data
    async_cleanup_registry(hass, entry, BINARY_SENSOR_DESCRIPTIONS, "binary_sensor")
    async_add_entities(
        PeriodicalBinarySensor(coordinator, entry, description)
        for description in BINARY_SENSOR_DESCRIPTIONS
    )


class PeriodicalBinarySensor(PeriodicalEntity, BinarySensorEntity):
    """A Periodical binary sensor."""

    entity_description: PeriodicalBinarySensorDescription

    def __init__(
        self,
        coordinator: PeriodicalCoordinator,
        entry: ConfigEntry,
        description: PeriodicalBinarySensorDescription,
    ) -> None:
        """Initialise the binary sensor from its description."""
        super().__init__(coordinator, entry, description, ENTITY_ID_FORMAT)

    @property
    def is_on(self) -> bool | None:
        """State, or None if the payload could not be read."""
        return self._evaluate(self.entity_description.is_on_fn, "state")
