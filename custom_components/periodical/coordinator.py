"""DataUpdateCoordinator for Periodical with a tiered refresh strategy."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from functools import partial
import logging
import time as _time
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from . import schedule as sched
from .api import PeriodicalApi, PeriodicalAuthError, PeriodicalForbiddenError
from .const import (
    CONF_API_KEY,
    CONF_BASE_URL,
    CONF_USER_ID,
    DATA_ABSENCES,
    DATA_API_HEALTH,
    DATA_ME,
    DATA_NOW,
    DATA_PAY_LAST_MONTH,
    DATA_PAY_MONTH,
    DATA_SCHEDULE_MONTH,
    DATA_SCHEDULE_NEXT_YEAR,
    DATA_SCHEDULE_WEEK,
    DATA_SCHEDULE_WINDOW,
    DATA_SCHEDULE_YEAR,
    DATA_SHIFTS,
    DATA_TEAM_WINDOW,
    DATA_VACATION_BALANCE,
    DOMAIN,
    SCAN_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

# Tiered refresh intervals keep API load proportional to how fast each
# endpoint's answer actually changes.  Unchanged answers cost a 304 (ETag).
REFRESH_REALTIME: Final = timedelta(minutes=15)
REFRESH_HOURLY: Final = timedelta(hours=1)
REFRESH_FOUR_HOURS: Final = timedelta(hours=4)
REFRESH_DAILY: Final = timedelta(hours=24)

# A scheduled cycle can fire slightly before a full interval has elapsed (and
# _last_refresh is stamped at cycle start, not completion).  Without slack, a
# tier whose interval equals SCAN_INTERVAL would skip every other cycle.
REFRESH_TOLERANCE: Final = timedelta(seconds=60)

REFRESH_TIERS: Final[dict[str, timedelta]] = {
    # Real-time: what is happening right now.
    DATA_NOW: REFRESH_REALTIME,
    DATA_SCHEDULE_WINDOW: REFRESH_REALTIME,
    DATA_TEAM_WINDOW: REFRESH_REALTIME,
    # Hourly: may change during the day, but not minute to minute.
    DATA_SCHEDULE_WEEK: REFRESH_HOURLY,
    DATA_ABSENCES: REFRESH_HOURLY,
    # Every four hours.
    DATA_SCHEDULE_MONTH: REFRESH_FOUR_HOURS,
    DATA_VACATION_BALANCE: REFRESH_FOUR_HOURS,
    DATA_PAY_MONTH: REFRESH_FOUR_HOURS,
    # Daily.
    DATA_ME: REFRESH_DAILY,
    DATA_SHIFTS: REFRESH_DAILY,
    DATA_SCHEDULE_YEAR: REFRESH_DAILY,
    DATA_SCHEDULE_NEXT_YEAR: REFRESH_DAILY,
    DATA_PAY_LAST_MONTH: REFRESH_DAILY,
}

# Answers scoped to the current day / month / year.  When the local calendar
# rolls over they are stale by definition, so the tier gate is bypassed once.
DAY_SCOPED: Final = frozenset(
    {DATA_NOW, DATA_SCHEDULE_WINDOW, DATA_TEAM_WINDOW, DATA_SCHEDULE_WEEK}
)
MONTH_SCOPED: Final = frozenset({DATA_SCHEDULE_MONTH, DATA_PAY_MONTH, DATA_PAY_LAST_MONTH})
YEAR_SCOPED: Final = frozenset(
    {DATA_SCHEDULE_YEAR, DATA_SCHEDULE_NEXT_YEAR, DATA_VACATION_BALANCE, DATA_ABSENCES}
)
# What refresh_at (the next moment /now can change) re-reads.
NOW_SCOPED: Final = frozenset({DATA_NOW, DATA_SCHEDULE_WINDOW, DATA_TEAM_WINDOW})

# Own-day lists, stored normalized (schedule.normalize_days).
DAY_LISTS: Final = frozenset(
    {
        DATA_SCHEDULE_WINDOW,
        DATA_SCHEDULE_WEEK,
        DATA_SCHEDULE_MONTH,
        DATA_SCHEDULE_YEAR,
        DATA_SCHEDULE_NEXT_YEAR,
    }
)

# refresh_at further away than this is left to the normal polling.
MAX_REFRESH_AHEAD: Final = timedelta(hours=26)
# Ask a little after the change, so the server's clock has passed it too.
REFRESH_AT_DELAY: Final = timedelta(seconds=20)

Fetcher = Callable[[], Awaitable[Any]]


@dataclass(slots=True)
class CycleOutcome:
    """How one refresh cycle went, for the health summary."""

    failed: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    forbidden: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    succeeded: int = 0


class PeriodicalCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Fetch and cache all Periodical data for one user."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Build the API client and refresh bookkeeping for one config entry."""
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN}_{entry.entry_id}",
            update_interval=SCAN_INTERVAL,
        )
        self.entry = entry
        self.api = PeriodicalApi(
            base_url=entry.data[CONF_BASE_URL],
            api_key=entry.data[CONF_API_KEY],
            session=async_get_clientsession(hass),
        )
        self.user_id: int = entry.data[CONF_USER_ID]
        self._last_good_data: dict[str, Any] = {}
        # Monotonic timestamps; immune to wall-clock and DST jumps.
        self._last_refresh: dict[str, float] = {}
        self._calendar_day: date | None = None
        self._forced: set[str] = set()
        # Endpoints this key may not read (missing scope).  Not an API problem.
        self._forbidden: set[str] = set()
        self._refresh_at: datetime | None = None
        self._unsub_refresh_at: CALLBACK_TYPE | None = None

    # ------------------------------------------------------------------
    # Scheduling
    # ------------------------------------------------------------------

    def _should_refresh(self, key: str, now: float, forced: frozenset[str]) -> bool:
        """Whether an endpoint is due.  Pure: no counters, no side effects."""
        if key in forced or key not in self._last_refresh:
            return True
        interval = REFRESH_TIERS.get(key, REFRESH_REALTIME)
        threshold = max(interval.total_seconds() - REFRESH_TOLERANCE.total_seconds(), 0.0)
        return (now - self._last_refresh[key]) >= threshold

    def _rollover_keys(self, today: date) -> frozenset[str]:
        """Keys invalidated because the local calendar advanced since last cycle."""
        previous = self._calendar_day
        self._calendar_day = today
        if previous is None or previous == today:
            return frozenset()

        forced = set(DAY_SCOPED)
        if (previous.year, previous.month) != (today.year, today.month):
            forced |= MONTH_SCOPED
        if previous.year != today.year:
            forced |= YEAR_SCOPED
        _LOGGER.debug(
            "Calendar rollover %s -> %s, forcing refresh of %s",
            previous,
            today,
            ", ".join(sorted(forced)),
        )
        return frozenset(forced)

    def _build_fetchers(self, today: date) -> dict[str, Fetcher]:
        """Every endpoint this integration reads, bound to today's parameters."""
        api = self.api
        yesterday = today - timedelta(days=1)
        tomorrow = today + timedelta(days=1)
        monday = today - timedelta(days=today.weekday())
        first = today.replace(day=1)
        last = (first + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        last_month = first - timedelta(days=1)
        return {
            DATA_NOW: api.get_now,
            DATA_SCHEDULE_WINDOW: partial(api.get_days, yesterday, tomorrow),
            DATA_TEAM_WINDOW: partial(api.get_team_days, yesterday, tomorrow),
            DATA_SCHEDULE_WEEK: partial(api.get_days, monday, monday + timedelta(days=6)),
            DATA_ABSENCES: api.get_absences,
            DATA_SCHEDULE_MONTH: partial(api.get_days, first, last),
            DATA_VACATION_BALANCE: api.get_vacation,
            DATA_PAY_MONTH: api.get_pay,
            DATA_ME: api.get_me,
            DATA_SHIFTS: api.get_shift_types,
            DATA_SCHEDULE_YEAR: partial(
                api.get_days, date(today.year, 1, 1), date(today.year, 12, 31)
            ),
            # Next year, so the calendar reaches past New Year.
            DATA_SCHEDULE_NEXT_YEAR: partial(
                api.get_days, date(today.year + 1, 1, 1), date(today.year + 1, 12, 31)
            ),
            # The variable pay of a month (OB, on-call, overtime) is paid out the month after.
            DATA_PAY_LAST_MONTH: partial(api.get_pay, last_month.year, last_month.month),
        }

    def _plan(self, today: date, now: float) -> tuple[dict[str, Fetcher], list[str]]:
        """Every endpoint bound to today's parameters, plus which ones are due."""
        fetchers = self._build_fetchers(today)
        forced = self._rollover_keys(today) | frozenset(self._forced)
        self._forced.clear()
        due = [key for key in fetchers if self._should_refresh(key, now, forced)]
        if skipped := [key for key in fetchers if key not in due]:
            _LOGGER.debug(
                "Fetching %d/%d endpoints (skipping %s, still within interval)",
                len(due),
                len(fetchers),
                ", ".join(skipped),
            )
        return fetchers, due

    # ------------------------------------------------------------------
    # refresh_at: switch on time without polling every minute
    # ------------------------------------------------------------------

    @callback
    def _schedule_refresh_at(self, data: dict[str, Any]) -> None:
        """Wake up just after the next moment /now can change (a shift starts or ends)."""
        moment = sched.refresh_at(data)
        now = dt_util.now()
        if moment is None or moment <= now or moment - now > MAX_REFRESH_AHEAD:
            return
        if moment == self._refresh_at and self._unsub_refresh_at is not None:
            return
        self.async_cancel_refresh_at()
        self._refresh_at = moment
        self._unsub_refresh_at = async_track_point_in_utc_time(
            self.hass, self._handle_refresh_at, dt_util.as_utc(moment + REFRESH_AT_DELAY)
        )

    @callback
    def async_cancel_refresh_at(self) -> None:
        """Drop a pending refresh_at wake-up (on unload too)."""
        if self._unsub_refresh_at is not None:
            self._unsub_refresh_at()
            self._unsub_refresh_at = None
        self._refresh_at = None

    async def _handle_refresh_at(self, _now: datetime) -> None:
        self._unsub_refresh_at = None
        self._refresh_at = None
        self._forced |= NOW_SCOPED
        await self.async_request_refresh()

    # ------------------------------------------------------------------
    # Update cycle
    # ------------------------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        """Refresh whichever endpoints are due and merge them over the cache."""
        now = _time.monotonic()
        fetchers, due = self._plan(dt_util.now().date(), now)

        results: list[Any] = []
        if due:
            results = await asyncio.gather(
                *(fetchers[key]() for key in due), return_exceptions=True
            )

        data: dict[str, Any] = dict(self._last_good_data)
        outcome = CycleOutcome()

        for key, result in zip(due, results, strict=True):
            self._merge(key, result, now, data, outcome)

        if outcome.succeeded == 0 and not self._last_good_data:
            raise UpdateFailed(
                outcome.errors[0] if outcome.errors else "all Periodical API requests failed"
            )

        data[DATA_API_HEALTH] = self._health(outcome)
        self._schedule_refresh_at(data)
        return data

    def _merge(
        self,
        key: str,
        result: Any,
        now: float,
        data: dict[str, Any],
        outcome: CycleOutcome,
    ) -> None:
        """Fold one gathered result into the payload, recording how it went."""
        if not isinstance(result, BaseException):
            if key in DAY_LISTS:
                result = sched.normalize_days(result)
            data[key] = result
            self._forbidden.discard(key)
            if result is not None:
                self._last_good_data[key] = result
                outcome.succeeded += 1
            self._last_refresh[key] = now
            return

        # A rejected key cannot recover on its own: hand it to the reauth flow.
        # /me needs no scope, so a 403 there also means the key is dead.
        if isinstance(result, PeriodicalAuthError) or (
            key == DATA_ME and isinstance(result, PeriodicalForbiddenError)
        ):
            raise ConfigEntryAuthFailed(str(result)) from result

        if isinstance(result, PeriodicalForbiddenError):
            # The key lacks the scope (e.g. no pay:read): the data is simply not
            # ours to show.  Ask again on the endpoint's normal tier.
            self._forbidden.add(key)
            self._last_good_data.pop(key, None)
            data[key] = None
            self._last_refresh[key] = now
            outcome.forbidden.append(key)
            _LOGGER.debug("Key may not read %s: %s", key, result)
            return

        outcome.failed.append(key)
        outcome.errors.append(f"{key}: {result}")
        if key in self._last_good_data:
            data[key] = self._last_good_data[key]
            outcome.stale.append(key)
        else:
            data[key] = None
        _LOGGER.debug("Failed to fetch %s, falling back to cached data: %s", key, result)

    def _health(self, outcome: CycleOutcome) -> dict[str, Any]:
        """Summary consumed by the API Problem diagnostic entity."""
        api = self.api.diagnostics
        return {
            "connected": (
                not api.get("circuit_open", False)
                and not outcome.failed
                and bool(self._last_good_data)
            ),
            "partial_failure": bool(outcome.failed) and outcome.succeeded > 0,
            "using_stale_data": bool(outcome.stale),
            "failed_endpoints": outcome.failed,
            "stale_endpoints": outcome.stale,
            "forbidden_endpoints": sorted(self._forbidden),
            "last_error": outcome.errors[0] if outcome.errors else None,
            "api": api,
        }
