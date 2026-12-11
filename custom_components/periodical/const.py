"""Constants for the Periodical integration."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "periodical"

CONF_API_KEY: Final = "api_key"
CONF_BASE_URL: Final = "base_url"
CONF_USER_ID: Final = "user_id"
CONF_USER_NAME: Final = "user_name"

# Periodical is self-hosted, so there is deliberately no default server: a
# default host would send every new user's API key to whoever runs it.
API_PATH: Final = "/api/v2"
LEGACY_API_PATH: Final = "/api/v1"
SCAN_INTERVAL: Final = timedelta(minutes=15)

# GET /people/{who}/days?from=&to= rejects spans wider than this.
MAX_RANGE_DAYS: Final = 366

# v2 keys look like pdl_<id>_<secret>; a v1 key is refused by /api/v2.
KEY_PREFIX: Final = "pdl_"

# Key scopes (API v2 section 4.2).
SCOPE_SCHEDULE: Final = "schedule:read"
SCOPE_TEAM: Final = "team:read"
SCOPE_ABSENCE: Final = "absence:read"
SCOPE_PAY: Final = "pay:read"

# Coordinator data keys.
DATA_ME: Final = "me"
DATA_SHIFTS: Final = "shifts"
# /people/me/now: the shift running now (a night shift keeps yesterday's date
# until it ends), its colleagues, the next shift and refresh_at.
DATA_NOW: Final = "now"
# Own days yesterday..tomorrow: today's status, tomorrow's shift, and
# yesterday's night shift as a fallback when /now is missing.
DATA_SCHEDULE_WINDOW: Final = "schedule_window"
# Everyone's days yesterday..tomorrow, for the co-worker roster.
DATA_TEAM_WINDOW: Final = "team_window"
DATA_SCHEDULE_WEEK: Final = "schedule_week"
DATA_SCHEDULE_MONTH: Final = "schedule_month"
DATA_SCHEDULE_YEAR: Final = "schedule_year"
DATA_SCHEDULE_NEXT_YEAR: Final = "schedule_next_year"
DATA_VACATION_BALANCE: Final = "vacation_balance"
DATA_ABSENCES: Final = "absences"
DATA_PAY_MONTH: Final = "pay_month"
DATA_PAY_LAST_MONTH: Final = "pay_last_month"
DATA_API_HEALTH: Final = "api_health"

# Day statuses as the entities report them.  API v2 also has "oncall",
# "late_paid" and "late_unpaid"; those are reported as "working" with the
# on_call / late detail in attributes, which is what every consumer of the
# entities has always read (see schedule.normalize_day).
STATUS_WORKING: Final = "working"
STATUS_OFF: Final = "off"
STATUS_VACATION: Final = "vacation"
STATUS_SICK: Final = "sick"
STATUS_VAB: Final = "vab"
STATUS_LEAVE: Final = "leave"
STATUS_PARENTAL: Final = "parental"

API_STATUS_ONCALL: Final = "oncall"
LATE_STATUSES: Final = frozenset({"late_paid", "late_unpaid"})

# Statuses that mean "booked away, not working".
ABSENCE_STATUSES: Final = frozenset(
    {STATUS_VACATION, STATUS_SICK, STATUS_VAB, STATUS_LEAVE, STATUS_PARENTAL}
)

# Shift codes that are stand-by rather than worked hours.  On-call spans a
# full 24 h and is not added to worked-hour totals.
ONCALL_SHIFT_CODES: Final = frozenset({"OC"})
OVERTIME_SHIFT_CODE: Final = "OT"

# Day sources (API v2 section 6.2).
SOURCE_OVERTIME: Final = "overtime"

# The OB (unsocial hours) supplement codes payroll uses; /pay rows carry them
# as their key.
OB_CODES: Final = ("OB1", "OB2", "OB3", "OB4", "OB5")
