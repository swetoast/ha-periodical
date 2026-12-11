"""Async API client for Periodical API v2."""

from __future__ import annotations

import asyncio
from datetime import UTC, date, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from http import HTTPStatus
import json
import logging
import random
import socket
from typing import Any, Final

import aiohttp

from .const import MAX_RANGE_DAYS

_LOGGER = logging.getLogger(__name__)

REQUEST_TIMEOUT_SECONDS: Final = 30
RETRY_ATTEMPTS: Final = 3
CONNECT_RETRY_ATTEMPTS: Final = 5
DNS_RETRY_ATTEMPTS: Final = 6
RETRY_BACKOFF_SECONDS: Final = 1.0
DNS_BACKOFF_SECONDS: Final = 5.0
MAX_RETRY_DELAY_SECONDS: Final = 60.0
MAX_ERROR_BODY_LENGTH: Final = 500
MAX_CONCURRENT_REQUESTS: Final = 3
CIRCUIT_FAILURE_WINDOW_SECONDS: Final = 60.0
CIRCUIT_FAILURE_THRESHOLD: Final = 5
CIRCUIT_OPEN_SECONDS: Final = 300.0

RETRY_STATUSES: Final = frozenset(
    {
        HTTPStatus.REQUEST_TIMEOUT,
        HTTPStatus.MISDIRECTED_REQUEST,
        HTTPStatus.TOO_EARLY,
        HTTPStatus.TOO_MANY_REQUESTS,
        HTTPStatus.INTERNAL_SERVER_ERROR,
        HTTPStatus.BAD_GATEWAY,
        HTTPStatus.SERVICE_UNAVAILABLE,
        HTTPStatus.GATEWAY_TIMEOUT,
        # Cloudflare origin-side failures, which have no HTTPStatus member.
        520,
        521,
        522,
        523,
        524,
    }
)


class FailureKind(StrEnum):
    """What layer a failure came from, for the circuit breaker and counters."""

    HTTP = "http"
    DNS = "dns"
    TIMEOUT = "timeout"
    CONNECTION = "connection"


class Policy(StrEnum):
    """How a response status should be handled."""

    SUCCESS = "success"
    AUTH_FAIL = "auth_fail"
    FORBIDDEN = "forbidden"
    RETRY = "retry"
    REDIRECT = "redirect"
    FAIL = "fail"


# Module-level names for the policies, part of the client's public contract.
POLICY_SUCCESS: Final = Policy.SUCCESS
POLICY_AUTH_FAIL: Final = Policy.AUTH_FAIL
POLICY_FORBIDDEN: Final = Policy.FORBIDDEN
POLICY_RETRY: Final = Policy.RETRY
POLICY_REDIRECT: Final = Policy.REDIRECT
POLICY_FAIL: Final = Policy.FAIL


class PeriodicalApiError(Exception):
    """Raised when the API returns an error."""


class PeriodicalAuthError(PeriodicalApiError):
    """Raised when the API key itself is rejected (HTTP 401).

    v2 answers 401 with unauthorized, key_expired or key_revoked; all three
    need a new key, so all three go to the reauth flow.
    """


class PeriodicalForbiddenError(PeriodicalApiError):
    """Raised when a valid key may not read a resource (HTTP 403).

    v2 keys carry scopes: a key without pay:read gets 403 insufficient_scope on
    /pay only, so a 403 is scoped to one endpoint and must not be mistaken for a
    revoked key.
    """

    def __init__(self, message: str, code: str | None = None) -> None:
        """Keep the API's error code (forbidden or insufficient_scope)."""
        super().__init__(message)
        self.code = code


class PeriodicalApi:
    """Async client for the Periodical REST API."""

    def __init__(self, base_url: str, api_key: str, session: aiohttp.ClientSession) -> None:
        """Initialise the client against `base_url` using bearer `api_key`."""
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._session = session
        self._timeout = aiohttp.ClientTimeout(
            total=REQUEST_TIMEOUT_SECONDS,
            connect=10,
            sock_connect=10,
            sock_read=20,
        )
        self._request_semaphore = asyncio.Semaphore(MAX_CONCURRENT_REQUESTS)
        self._network_backoff_until = 0.0
        self._circuit_open_until = 0.0
        self._network_failures: list[float] = []
        self._last_success_utc: str | None = None
        self._last_error_utc: str | None = None
        self._last_error: str | None = None
        self._last_error_path: str | None = None
        self._last_http_status: int | None = None
        self._total_requests = 0
        self._total_attempts = 0
        self._total_failures = 0
        self._total_retries = 0
        self._dns_failures = 0
        self._timeout_failures = 0
        self._connection_failures = 0
        self._not_modified = 0
        # url+query -> (ETag, parsed body).  v2 answers If-None-Match with 304
        # and no body, so a poll that finds nothing changed costs almost nothing.
        self._etags: dict[str, tuple[str, Any]] = {}

    # ------------------------------------------------------------------
    # Diagnostics
    # ------------------------------------------------------------------

    @property
    def diagnostics(self) -> dict[str, Any]:
        """Snapshot of client health.  Must be called from the event loop."""
        now = asyncio.get_running_loop().time()
        circuit_open_seconds = max(0.0, self._circuit_open_until - now)
        network_backoff_seconds = max(0.0, self._network_backoff_until - now)
        return {
            "base_url": self._base_url,
            "connected": self._last_success_utc is not None and circuit_open_seconds <= 0,
            "circuit_open": circuit_open_seconds > 0,
            "circuit_open_seconds": round(circuit_open_seconds, 1),
            "network_backoff_seconds": round(network_backoff_seconds, 1),
            "last_success": self._last_success_utc,
            "last_error_time": self._last_error_utc,
            "last_error": self._last_error,
            "last_error_path": self._last_error_path,
            "last_http_status": self._last_http_status,
            "total_requests": self._total_requests,
            "total_attempts": self._total_attempts,
            "total_failures": self._total_failures,
            "total_retries": self._total_retries,
            "dns_failures": self._dns_failures,
            "timeout_failures": self._timeout_failures,
            "connection_failures": self._connection_failures,
            "not_modified": self._not_modified,
        }

    # ------------------------------------------------------------------
    # Small pure helpers
    # ------------------------------------------------------------------

    @property
    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self._api_key}",
            "Accept": "application/json",
            "User-Agent": "ha-periodical (Home Assistant integration)",
        }

    @staticmethod
    def _cache_key(path: str, params: dict[str, Any] | None) -> str:
        if not params:
            return path
        return path + "?" + "&".join(f"{k}={params[k]}" for k in sorted(params))

    @staticmethod
    def _error_code(text: str) -> tuple[str | None, str]:
        """The v2 error code and message out of an error body, if it has one."""
        try:
            body = json.loads(text)
        except TypeError, ValueError:
            return None, text
        error = body.get("error") if isinstance(body, dict) else None
        if not isinstance(error, dict):
            return None, text
        code = error.get("code")
        message = error.get("message") or ""
        request_id = error.get("request_id")
        detail = f"{code}: {message}" if code else message
        if request_id:
            detail += f" (request {request_id})"
        return (code if isinstance(code, str) else None), detail

    @staticmethod
    def _utc_now() -> str:
        return datetime.now(UTC).isoformat(timespec="seconds")

    @staticmethod
    def _trim(text: str | None) -> str:
        """Collapse an error body to something safe to put in a log line."""
        if not text:
            return ""
        text = text.strip()
        if len(text) <= MAX_ERROR_BODY_LENGTH:
            return text
        return f"{text[:MAX_ERROR_BODY_LENGTH]}..."

    @staticmethod
    def _status_policy(status: int) -> Policy:
        """Classify an HTTP status.  Total over every integer, no fallthrough."""
        if status == HTTPStatus.NOT_MODIFIED:
            return Policy.SUCCESS
        if status == HTTPStatus.UNAUTHORIZED:
            return Policy.AUTH_FAIL
        if status == HTTPStatus.FORBIDDEN:
            return Policy.FORBIDDEN
        if status in RETRY_STATUSES:
            return Policy.RETRY
        if HTTPStatus.OK <= status < HTTPStatus.MULTIPLE_CHOICES:
            return Policy.SUCCESS
        if HTTPStatus.MULTIPLE_CHOICES <= status < HTTPStatus.BAD_REQUEST:
            return Policy.REDIRECT
        return Policy.FAIL

    @staticmethod
    def _retry_after_seconds(value: str | None) -> float | None:
        """Parse a Retry-After header, in either delta-seconds or HTTP-date form."""
        if not value:
            return None
        try:
            seconds = float(value)
        except TypeError, ValueError:
            pass
        else:
            return min(seconds, MAX_RETRY_DELAY_SECONDS) if seconds >= 0 else None

        try:
            retry_at = parsedate_to_datetime(value)
        except TypeError, ValueError, OverflowError:
            return None
        if retry_at is None:
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        delay = retry_at.timestamp() - datetime.now(UTC).timestamp()
        return min(delay, MAX_RETRY_DELAY_SECONDS) if delay > 0 else None

    @staticmethod
    async def _read_text(resp: aiohttp.ClientResponse) -> str:
        try:
            return PeriodicalApi._trim(await resp.text())
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _is_dns_error(err: BaseException) -> bool:
        """Whether a transport error is name resolution rather than connectivity."""
        dns_error_cls = getattr(aiohttp, "ClientConnectorDNSError", None)
        if dns_error_cls is not None and isinstance(err, dns_error_cls):
            return True
        if not isinstance(err, aiohttp.ClientConnectorError):
            return False
        if isinstance(getattr(err, "os_error", None), socket.gaierror):
            return True
        message = str(err).lower()
        return any(
            marker in message
            for marker in (
                "dns",
                "name or service not known",
                "temporary failure in name resolution",
                "server returned answer with no data",
                "no address associated with hostname",
                "nodename nor servname provided",
                "failed to resolve",
            )
        )

    @staticmethod
    def _is_connect_error(err: BaseException) -> bool:
        return isinstance(
            err,
            (aiohttp.ClientConnectorError, aiohttp.ServerDisconnectedError, aiohttp.ClientOSError),
        )

    def _max_attempts_for(self, err: BaseException) -> int:
        """Transport errors get more patience the more likely they are transient."""
        if self._is_dns_error(err):
            return DNS_RETRY_ATTEMPTS
        if self._is_connect_error(err):
            return CONNECT_RETRY_ATTEMPTS
        return RETRY_ATTEMPTS

    def _retry_delay(
        self,
        attempt: int,
        retry_after: str | None = None,
        dns_error: bool = False,
    ) -> float:
        """Exponential backoff with jitter, overridden by a Retry-After header."""
        from_header = self._retry_after_seconds(retry_after)
        if from_header is not None:
            return from_header
        base = DNS_BACKOFF_SECONDS if dns_error else RETRY_BACKOFF_SECONDS
        delay = base * (2 ** max(attempt - 1, 0))
        jitter = random.uniform(0.0, min(1.0, delay * 0.25))
        return min(delay + jitter, MAX_RETRY_DELAY_SECONDS)

    # ------------------------------------------------------------------
    # Backoff and circuit state
    # ------------------------------------------------------------------

    async def _await_network_backoff(self, path: str) -> None:
        wait = self._network_backoff_until - asyncio.get_running_loop().time()
        if wait > 0:
            _LOGGER.debug("Network backoff active for %s, waiting %.1fs", path, wait)
            await asyncio.sleep(wait)

    def _set_network_backoff(self, delay: float) -> None:
        loop = asyncio.get_running_loop()
        self._network_backoff_until = max(
            self._network_backoff_until,
            loop.time() + min(delay, MAX_RETRY_DELAY_SECONDS),
        )

    def _record_success(self, path: str, status: int | None = None) -> None:
        self._last_success_utc = self._utc_now()
        self._last_error = None
        self._last_error_path = None
        if status is not None:
            self._last_http_status = status
        self._network_failures.clear()
        self._circuit_open_until = 0.0
        # Clear any lingering 429/DNS backoff so recovery is immediate, not
        # delayed until the previously scheduled window happens to expire.
        self._network_backoff_until = 0.0

    def _record_failure(
        self,
        path: str,
        err: BaseException | str,
        status: int | None = None,
        kind: FailureKind = FailureKind.HTTP,
    ) -> None:
        """Note a failed request; transport failures also feed the circuit breaker."""
        self._total_failures += 1
        self._last_error_utc = self._utc_now()
        self._last_error = self._trim(str(err))
        self._last_error_path = path
        # Only overwrite the last status when this failure actually carried one,
        # otherwise a transport error erases the last known HTTP response code.
        if status is not None:
            self._last_http_status = status

        if kind is FailureKind.HTTP:
            return
        counter = {
            FailureKind.DNS: "_dns_failures",
            FailureKind.TIMEOUT: "_timeout_failures",
            FailureKind.CONNECTION: "_connection_failures",
        }[kind]
        setattr(self, counter, getattr(self, counter) + 1)
        self._record_network_failure()

    def _record_network_failure(self) -> None:
        """Trip the circuit once transport failures cluster in a short window."""
        now = asyncio.get_running_loop().time()
        cutoff = now - CIRCUIT_FAILURE_WINDOW_SECONDS
        self._network_failures = [ts for ts in self._network_failures if ts >= cutoff]
        self._network_failures.append(now)
        if len(self._network_failures) >= CIRCUIT_FAILURE_THRESHOLD:
            self._circuit_open_until = max(self._circuit_open_until, now + CIRCUIT_OPEN_SECONDS)

    def _circuit_error(self, path: str) -> PeriodicalApiError | None:
        remaining = self._circuit_open_until - asyncio.get_running_loop().time()
        if remaining > 0:
            return PeriodicalApiError(f"GET {path} skipped: API circuit open for {remaining:.0f}s")
        return None

    # ------------------------------------------------------------------
    # Response handling
    # ------------------------------------------------------------------

    async def _parse_success(
        self, resp: aiohttp.ClientResponse, path: str, status: int, cache_key: str
    ) -> Any:
        """Decode a 2xx body (or a 304), raising PeriodicalApiError on anything unusable."""
        if status == HTTPStatus.NOT_MODIFIED:
            cached = self._etags.get(cache_key)
            if cached is None:
                err = PeriodicalApiError(f"GET {path} failed: HTTP 304 without a cached answer")
                self._record_failure(path, err, status=status)
                raise err
            self._not_modified += 1
            self._record_success(path, status)
            return cached[1]

        if status == HTTPStatus.NO_CONTENT:
            self._record_success(path, status)
            return {}

        text = await resp.text()
        if not text.strip():
            err = PeriodicalApiError(f"GET {path} failed: HTTP {status} returned empty body")
            self._record_failure(path, err, status=status)
            raise err

        try:
            data = await resp.json(content_type=None)
        except Exception as err:
            content_type = resp.headers.get("Content-Type", "unknown")
            api_err = PeriodicalApiError(
                f"GET {path} failed: invalid JSON from HTTP {status}, "
                f"content-type={content_type}, body={self._trim(text)}"
            )
            self._record_failure(path, api_err, status=status)
            raise api_err from err

        if not isinstance(data, (dict, list)):
            api_err = PeriodicalApiError(
                f"GET {path} failed: expected JSON object/list, got {type(data).__name__}"
            )
            self._record_failure(path, api_err, status=status)
            raise api_err

        if etag := resp.headers.get("ETag"):
            self._etags[cache_key] = (etag, data)
        self._record_success(path, status)
        return data

    async def _plan_error_retry(
        self,
        resp: aiohttp.ClientResponse,
        path: str,
        status: int,
        policy: Policy,
        attempt: int,
    ) -> float:
        """Return the delay before retrying, or raise if this must not be retried.

        Returning the delay instead of sleeping here lets the caller release the
        concurrency semaphore first, so a backing-off request stops occupying a
        slot other endpoints could be using.
        """
        text = await self._read_text(resp)
        code, detail = self._error_code(text)

        if policy is Policy.AUTH_FAIL:
            err: PeriodicalApiError = PeriodicalAuthError(
                f"GET {path} failed: HTTP 401 {code or 'Unauthorized'}"
            )
            self._record_failure(path, err, status=status)
            raise err

        if policy is Policy.FORBIDDEN:
            err = PeriodicalForbiddenError(
                f"GET {path} failed: HTTP 403 {code or 'Forbidden'}", code
            )
            self._record_failure(path, err, status=status)
            raise err

        if policy is Policy.RETRY:
            if attempt >= RETRY_ATTEMPTS:
                err = PeriodicalApiError(
                    f"GET {path} failed: HTTP {status}, retries exhausted: {detail}"
                )
                self._record_failure(path, err, status=status)
                raise err
            delay = self._retry_delay(attempt, resp.headers.get("Retry-After"))
            self._total_retries += 1
            if status == HTTPStatus.TOO_MANY_REQUESTS:
                self._set_network_backoff(delay)
            _LOGGER.debug(
                "HTTP retry %s/%s for %s after HTTP %s, waiting %.1fs",
                attempt,
                RETRY_ATTEMPTS,
                path,
                status,
                delay,
            )
            return delay

        if policy is Policy.REDIRECT:
            location = resp.headers.get("Location")
            err = PeriodicalApiError(
                f"GET {path} failed: HTTP {status} redirect, Location={location}"
            )
            self._record_failure(path, err, status=status)
            raise err

        err = PeriodicalApiError(f"GET {path} failed: HTTP {status} non-retryable error: {detail}")
        self._record_failure(path, err, status=status)
        raise err

    def _plan_transport_retry(self, err: BaseException, path: str, attempt: int) -> float:
        """Return the delay before retrying a transport error, or raise if exhausted.

        The HTTP twin of _plan_error_retry: it never sleeps, so the caller can
        release the concurrency semaphore before backing off.
        """
        timeout = isinstance(err, (asyncio.TimeoutError, aiohttp.ServerTimeoutError))
        if timeout:
            kind, label, max_attempts = FailureKind.TIMEOUT, "timeout", RETRY_ATTEMPTS
        elif self._is_dns_error(err):
            kind, label, max_attempts = FailureKind.DNS, "DNS", DNS_RETRY_ATTEMPTS
        else:
            kind = FailureKind.CONNECTION
            label = "connection"
            max_attempts = self._max_attempts_for(err)

        if attempt >= max_attempts:
            detail = (
                f"timed out after {REQUEST_TIMEOUT_SECONDS}s"
                if timeout
                else f"{label} error: {err}"
            )
            api_err = PeriodicalApiError(
                f"GET {path} {detail}, retries exhausted after {max_attempts} attempts"
            )
            self._record_failure(path, api_err, kind=kind)
            raise api_err from err

        delay = self._retry_delay(attempt, dns_error=kind is FailureKind.DNS)
        self._total_retries += 1
        if kind is FailureKind.DNS:
            self._set_network_backoff(delay)
        _LOGGER.debug(
            "%s retry %s/%s for %s, waiting %.1fs: %s",
            label,
            attempt,
            max_attempts,
            path,
            delay,
            err,
        )
        return delay

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> Any:
        """Perform a GET with retries, backoff and circuit breaking."""
        circuit_error = self._circuit_error(path)
        if circuit_error is not None:
            raise circuit_error

        url = f"{self._base_url}{path}"
        cache_key = self._cache_key(path, params)
        self._total_requests += 1
        attempt = 0

        # Every branch either returns or raises, so the loop needs no secondary
        # exit condition and there is no unreachable tail to fall into.
        while True:
            attempt += 1
            self._total_attempts += 1
            await self._await_network_backoff(path)

            headers = self._headers
            if (cached := self._etags.get(cache_key)) is not None:
                headers["If-None-Match"] = cached[0]
            try:
                async with (
                    self._request_semaphore,
                    self._session.get(
                        url,
                        headers=headers,
                        params=params,
                        timeout=self._timeout,
                    ) as resp,
                ):
                    status = resp.status
                    policy = self._status_policy(status)
                    if policy is Policy.SUCCESS:
                        return await self._parse_success(resp, path, status, cache_key)
                    retry_delay = await self._plan_error_retry(resp, path, status, policy, attempt)

            except (TimeoutError, aiohttp.ServerTimeoutError, aiohttp.ClientError) as err:
                await asyncio.sleep(self._plan_transport_retry(err, path, attempt))
                continue

            # Reached only when the response was retryable; the semaphore and the
            # response are both released before we sleep.
            await asyncio.sleep(retry_delay)

    # ------------------------------------------------------------------
    # Endpoints (docs/API_V2.md section 7).  `me` stands for the key owner.
    # ------------------------------------------------------------------

    async def get_me(self) -> dict[str, Any]:
        """GET /me: the key owner as a person, their role, and this key."""
        return await self._get("/me")

    async def get_shift_types(self) -> list[dict[str, Any]]:
        """GET /shift-types: every shift code with label, HH:MM times and colour."""
        return await self._get("/shift-types")

    async def get_people(self) -> list[dict[str, Any]]:
        """GET /people: everyone on the team (id, name, kind, position, active)."""
        return await self._get("/people")

    @staticmethod
    def _range(start: date | str, end: date | str) -> dict[str, str]:
        """`from`/`to` query for a range, checked the way the API checks it."""
        try:
            first = start if isinstance(start, date) else date.fromisoformat(start)
            last = end if isinstance(end, date) else date.fromisoformat(end)
        except (TypeError, ValueError) as err:
            raise PeriodicalApiError(f"range needs ISO dates, got {start!r}..{end!r}") from err
        if last < first:
            raise PeriodicalApiError(f"range end {last} precedes start {first}")
        span = (last - first).days + 1
        if span > MAX_RANGE_DAYS:
            raise PeriodicalApiError(
                f"range {first}..{last} spans {span} days, maximum is {MAX_RANGE_DAYS}"
            )
        return {"from": first.isoformat(), "to": last.isoformat()}

    async def get_days(
        self, start: date | str, end: date | str, who: str = "me"
    ) -> list[dict[str, Any]]:
        """GET /people/{who}/days: every date in the range after every change."""
        return await self._get(f"/people/{who}/days", params=self._range(start, end))

    async def get_now(self, who: str = "me") -> dict[str, Any]:
        """GET /people/{who}/now: current shift with colleagues, next shift, refresh_at."""
        return await self._get(f"/people/{who}/now")

    async def get_team_days(self, start: date | str, end: date | str) -> list[dict[str, Any]]:
        """GET /team/days: per date, every person's day."""
        return await self._get("/team/days", params=self._range(start, end))

    async def get_team_now(self) -> dict[str, Any]:
        """GET /team/now: everyone at work or on call at this moment."""
        return await self._get("/team/now")

    async def get_absences(
        self, start: date | str | None = None, end: date | str | None = None, who: str = "me"
    ) -> list[dict[str, Any]]:
        """GET /people/{who}/absences: one entry per day away (default this year)."""
        params = self._range(start, end) if start is not None and end is not None else None
        return await self._get(f"/people/{who}/absences", params=params)

    async def get_vacation(self, year: int | None = None, who: str = "me") -> dict[str, Any]:
        """GET /people/{who}/vacation: days entitled, saved, used and left."""
        params = {"year": year} if year is not None else None
        return await self._get(f"/people/{who}/vacation", params=params)

    async def get_pay(self, year: int | None = None, month: int | None = None) -> dict[str, Any]:
        """GET /people/me/pay: the key owner's payslip for one month (default this month)."""
        params = None
        if year is not None and month is not None:
            params = {"month": f"{year:04d}-{month:02d}"}
        return await self._get("/people/me/pay", params=params)
