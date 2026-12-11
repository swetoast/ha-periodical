# Periodical for Home Assistant

[![Validate](https://github.com/swetoast/ha-periodical/actions/workflows/main.yml/badge.svg)](https://github.com/swetoast/ha-periodical/actions/workflows/main.yml)
[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://hacs.xyz/)
[![License](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

Bring your shift schedule from a self-hosted Periodical server into Home Assistant: today's shift and status, what comes next, who you work with, hours and shifts for the week, month and year, vacation days, pay and a calendar of every shift.

Version 2 reads Periodical API v2, which builds every day with the same code as the Periodical web pages. Swaps, shift changes, on-call changes, stand-in bookings, overtime and absences therefore come out exactly as the web shows them.

## Highlights

- Today: shift start and end (night shifts keep running past midnight), status, working, on call and absent.
- Co-workers for the day, and who you actually work alongside: people whose shift overlaps yours by more than 30 minutes, plus the handover.
- Tomorrow and the next shift.
- Shifts and hours for the week, month and year, with on-call and overtime counted apart, the way payroll counts them.
- Vacation days left, used and in total.
- Your own payslip for this month and last month: net, gross, unsocial hours (OB) per code, on-call, overtime and deductions.
- A calendar with every shift at its real times and absences as all-day events. A changed shift says what it replaced.
- Actions that return the schedule for a date, a week or a range of up to 366 days, your payslip and your vacation balance.
- Switches on time: the integration asks again the moment a shift starts or ends, and unchanged answers cost almost nothing (ETag).
- Set up, reauthenticate and reconfigure from the UI. No YAML.

## Requirements

- Home Assistant 2026.12.2 or newer.
- A Periodical server with API v2, reachable from Home Assistant.
- A Periodical v2 API key. See [API key](#api-key).
- HACS 2.0.0 or newer to install through HACS.

## Installation

### HACS

1. Open HACS in Home Assistant.
2. Open the menu and choose **Custom repositories**.
3. Add `https://github.com/swetoast/ha-periodical` as an **Integration** repository.
4. Search for **Periodical** and install it.
5. Restart Home Assistant.

### Manual installation

1. Copy `custom_components/periodical` from this repository into the `custom_components` folder of your Home Assistant configuration, so that the path is `config/custom_components/periodical/manifest.json`.
2. Restart Home Assistant.

## API key

On your Periodical profile page, create a v2 key for Home Assistant. The key starts with `pdl_` and is shown only once, so copy it straight away. Choose the scopes:

| Scope | Needed for |
|---|---|
| `schedule:read` | Required. Your days, now and next, shift types. |
| `team:read` | Co-workers, and co-workers in the calendar. |
| `absence:read` | Vacation and absence sensors. |
| `pay:read` | Pay sensors. Only your own pay is ever available. |

A scope the key lacks is not an error: those sensors stay unknown and the API Problem sensor lists the endpoint under `forbidden_endpoints`.

## Configuration

Go to **Settings > Devices & services > Add integration > Periodical** and enter:

- **Server address**, for example `https://periodical.example.org`. The `/api/v2` path is added if you leave it out, and an old `/api/v1` address is moved to `/api/v2`.
- **API key**, your v2 key.

When the key expires or is revoked, Home Assistant asks for a new one. **Reconfigure** changes the address or key in place, as long as the key belongs to the same Periodical user.

## Entities

Entity ids are `periodical_<key>`. With a second account, ids carry that account's user id.

### Today and next

| Entity | State | Notable attributes |
|---|---|---|
| Shift Start Today | timestamp | `shift_code`, `start_time`, `end_time`, `carried_over`, `on_call`, `scheduled_shift_code` |
| Shift End Today | timestamp | |
| Status Today | `working`, `off`, `vacation`, `sick`, `vab`, `leave`, `parental` | `working`, `on_call`, `absence`, `source`, `planned_shift_code`, `late`, `overtime` |
| Co-workers Today | people | `co_workers`, `same_shift`, `handover` |
| Tomorrow Shift Date, Start, End | date, HH:MM | `shift_code`, `status`, `on_call`, `scheduled_shift_code` |
| Next Shift Date, Start, End | date, HH:MM | `days_from_today`, `shift_code`, `start`, `end`, `on_call` |
| Working Today (binary) | on while at work, a called-in day from on-call too | |
| On Call Today (binary) | on during an on-call day | `called_in`, `overtime_hours` |
| Absent Today (binary) | on when booked away | `absence_type`, `partial_day` |

An on-call day reports status `working` with `on_call: true`, and late arrivals report `working` with `late` set, so automations built on earlier versions keep working.

### Totals

| Entity | State |
|---|---|
| Shifts This Week | shifts, with a day-by-day `days` attribute |
| Hours This Week, Hours This Year | worked hours, with on-call and overtime as attributes |
| Working Days This Month | shifts |
| Shifts This Year, Shifts Remaining This Year | shifts |

### Vacation, pay and account

| Entity | State |
|---|---|
| Vacation Days Remaining, Used, Total | days |
| Monthly Pay (Net), Monthly Pay (Gross), Last Month Pay (Net) | SEK, with OB per code, on-call, overtime and the payslip rows |
| Monthly Unsocial Hours Pay | SEK, with hours and pay per OB code |
| Monthly On-call Pay and Hours, Monthly Overtime Pay | SEK, h |
| Monthly Hours Worked, Monthly Shifts | h, shifts |
| Monthly Sick Days and Hours, Sick-Child Care Days, Leave Days | days, h |
| Monthly Absence | SEK deducted, with days and hours per absence type |
| Absences This Year | days away, listed in `absences` |
| Account (diagnostic) | your name, with role, key name, scopes and expiry. Never the key. |
| Account Active, API Problem (diagnostic) | |

### Calendar

`calendar.periodical_shifts` holds this year and next. Shifts carry their real start and end, so a night shift ends the next morning. Absences are all-day events.

## Actions

| Action | Returns |
|---|---|
| `periodical.get_schedule_date` | one day |
| `periodical.get_schedule_week` | Monday to Sunday of the week containing a date |
| `periodical.get_schedule_range` | every day from `from_date` to `to_date`, at most 366 days |
| `periodical.get_pay_month` | your payslip for a `year` and `month` (default this month) |
| `periodical.get_vacation_balance` | your vacation balance for a vacation `year` |

Each action takes an optional `config_entry_id`. Use `response_variable` to read the answer. Without one, a `periodical_<action>` event carries the data.

```yaml
- action: periodical.get_schedule_range
  data:
    from_date: "2026-01-01"
    to_date: "2026-12-31"
  response_variable: year
```

## Card

The integration serves a Lovelace card at `/periodical-static/periodical-card.js` and adds it as a resource in storage-mode dashboards.

## Moving from version 1

Version 1 used API v1. After updating, Home Assistant moves the address to `/api/v2` and asks for a new key, since v1 keys do not work on v2. Create a v2 key and enter it in the reauthentication dialog. Entities, ids and history are kept.

Three sensors are removed because API v2 has no such figures: Unsocial Hours Pay Today, Rotation Week and Monthly Sick-Leave Unsocial Hours Pay. The vacation projection (days to save or cash out) is gone from Vacation Days Remaining for the same reason.

## Troubleshooting

- **API Problem is on**: its attributes name the failing endpoints and the last error. The integration keeps showing the last good data meanwhile.
- **Sensors unknown but no problem**: the key lacks a scope; see `forbidden_endpoints`.
- **Every request refused**: Periodical rate limits to 120 calls a minute per key and bans addresses that keep sending wrong keys.

Download diagnostics from the integration's menu when reporting an issue. They hold no key, address, names or pay.

## Development

```bash
python -m pip install pytest pytest-cov ruff pytest-homeassistant==2026.12.2
python -m ruff check custom_components tests
python -m pytest -q --cov=custom_components/periodical
```

The tests run against a fake Periodical API v2 with a generated, anonymous schedule.

## License

MIT, see [LICENSE](LICENSE).
