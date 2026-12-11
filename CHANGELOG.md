# Changelog

## 2.0.0

Moves to Periodical API v2, which builds every day with the same code as the Periodical web pages.

- Stand-ins no longer show up with a made-up rotation shift, and swaps, shift changes and on-call changes are reflected for co-workers too.
- Co-workers: `same_shift` is who you actually work alongside (shifts overlapping by more than 30 minutes, night shifts past midnight included), and `handover` lists the shift handover.
- Called-in overtime from on-call is counted as overtime, not as a shift, matching payroll.
- The calendar uses each shift's real start and end, and a changed shift says what it replaced.
- Refreshes when a shift starts or ends (`refresh_at`), and uses ETags so unchanged answers cost almost nothing.
- v2 keys with scopes: a missing scope leaves its sensors unknown instead of raising an API problem. Expired and revoked keys start reauthentication.
- `get_schedule_range` accepts up to 366 days.
- Existing entries move to `/api/v2` and ask for a v2 key. Entity ids and attributes are unchanged.
- Removed, as API v2 has no such figures: Unsocial Hours Pay Today, Rotation Week, Monthly Sick-Leave Unsocial Hours Pay, and the vacation projection.
- Tests against a fake API v2, with CI for ruff, pytest, hassfest and HACS.

## 1.4.1

Last release on API v1.
