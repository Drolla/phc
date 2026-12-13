"""SolarEdgeDevice: live power/energy readings for one SolarEdge PV site.

From SolarEdge's cloud Monitoring API v2 (monitoringapi.solaredge.com/v2),
authorized per site over OAuth -- see auth.py, and authorize.py for the
one-time browser approval that creates the token file.

Each endpoint names a `source` (one API call) and a `field` of its parsed
result. Sources are fetched independently, only when some endpoint reads
them, and cached per site: API v2 bills every call against a credit quota.
"""

import asyncio
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import aiohttp

from phc.core.device import Device
from phc.core.intervals import parse_duration
from phc.core.registry import register_module
from phc.devices.solaredge.auth import AuthError, TokenManager

logger = logging.getLogger("phc.devices.solaredge")

_BASE_URL = "https://monitoringapi.solaredge.com/v2"
_BACKOFF_MAX = 3600.0
# A refused token request means a wrong client_id/client_secret or an
# expired or revoked authorization; the error alone does not say which.
_AUTH_HINT = ("Check client_id and client_secret; if they are right, authorize again with "
              "`python -m phc.devices.solaredge.authorize --config <your system config>`")

# Responses state their own unit; endpoints report W and Wh.
_UNIT_FACTORS = {"W": 1.0, "KW": 1e3, "MW": 1e6, "WH": 1.0, "KWH": 1e3, "MWH": 1e6}
# In the order _parse_meters unpacks them.
_METER_METRICS = ("productionPower", "consumptionPower", "importPower", "exportPower")


def _now() -> datetime:
    """Return local, timezone-aware now; patched by tests."""
    return datetime.now().astimezone()


class _RateLimited(Exception):
    """HTTP 429: the per-minute rate or the monthly credits are used up."""

    def __init__(self, message: str, retry_after: float | None):
        """Keep the server's Retry-After, if it sent one."""
        super().__init__(message)
        self.retry_after = retry_after


class _ApiError(Exception):
    """Any other failed API call, carrying SolarEdge's own explanation."""


class _Blocked(Exception):
    """An attempt skipped because this authorization is in backoff."""


class _SolarEdgeState:
    """Caches, token managers and backoff shared by one system's devices.

    Per-system, not per-process: see _MeteoSwissState for why a
    module-scope cache and its asyncio.Lock are the wrong lifetime.
    """

    def __init__(self) -> None:
        """Start with empty caches and no backoff."""
        # (site_id, source) -> (fetched_at, parsed values).
        self.cache: dict[tuple[str, str], tuple[float, dict]] = {}
        self.locks: dict[tuple[str, str], asyncio.Lock] = {}
        self.token_managers: dict[str, TokenManager] = {}
        # Per token file: (blocked_until, message, blocked_at_wall_clock).
        self.blocked: dict[str, tuple[float, str, float]] = {}
        self.backoff: dict[str, float] = {}

    def lock(self, key: tuple[str, str]) -> asyncio.Lock:
        """Return the fetch lock for one site's source, creating it once."""
        lock = self.locks.get(key)
        if lock is None:
            lock = self.locks[key] = asyncio.Lock()
        return lock


@register_module("solaredge")
class SolarEdgeDevice(Device):
    """One SolarEdge site, polled over Monitoring API v2. Read-only."""

    def setup(self):
        """Read this device's resolved params and join the shared state.

        No I/O here: a missing authorization must surface as this device
        being unhealthy, not as PHC failing to start.
        """
        # get-then-assign rather than setdefault, which would build (and
        # discard) a fresh state per device after the first.
        state = self.context.get("solaredge")
        if state is None:
            state = self.context["solaredge"] = _SolarEdgeState()
        self._state = state

        self._site_id = str(self.params["site_id"])
        token_file = self.params["token_file"]
        if not os.path.isabs(token_file):
            logger.warning(
                "%s: token_file %r is relative, so it resolves against the directory PHC "
                "was started from -- a service-started run will not find a token written "
                "by a hand-started one. Use an absolute path.", self.qualified_id, token_file)
        self._token_file = token_file
        managers = state.token_managers
        if token_file not in managers:
            managers[token_file] = TokenManager(
                token_file, self.params["client_id"], self.params["client_secret"])
        self._tokens = managers[token_file]

        # .get(..., default) mirrors module.yaml's defaults for a device built
        # directly (tests, scripts) rather than through load_system().
        self._cache_time = parse_duration(self.params.get("cache_time", "5m"))
        self._request_timeout = parse_duration(self.params.get("request_timeout", "10s"))
        self._power_window = parse_duration(self.params.get("power_window", "1h"))

        self._reads = {key: (ep.params.get("source"), ep.params.get("field"))
                       for key, ep in self.endpoints.items()}
        for key, (source, _) in self._reads.items():
            if source not in _PARSERS:
                logger.warning("%s: endpoint %r has unknown source %r (known: %s)",
                               self.qualified_id, key, source, ", ".join(_PARSERS))
        self._sources = sorted({source for source, _ in self._reads.values() if source in _PARSERS})

    async def receive_async(self) -> dict:
        """Fetch every source an endpoint reads, return {endpoint_key: value}.

        Sources fail independently: one failing call blanks only the
        endpoints reading it.
        """
        results = await asyncio.gather(*(self._source(s) for s in self._sources))
        data = dict(zip(self._sources, results, strict=True))
        return {key: (data.get(source) or {}).get(field)
                for key, (source, field) in self._reads.items()}

    async def _source(self, source: str) -> dict | None:
        """Return one source's parsed values, reusing them while fresh.

        Double-checked locking: the fast path keeps uncontended polls
        cheap, and the re-check means sibling devices due in the same tick
        share one fetch. None when the fetch fails or is skipped; a failure
        is never cached, so the next poll retries.
        """
        key = (self._site_id, source)
        cached = self._state.cache.get(key)
        if cached is not None and (time.monotonic() - cached[0]) < self._cache_time:
            return cached[1]
        async with self._state.lock(key):
            mono = time.monotonic()
            cached = self._state.cache.get(key)
            if cached is not None and (mono - cached[0]) < self._cache_time:
                return cached[1]
            try:
                self._check_backoff()
                path, params = self._request(source)
                values = _PARSERS[source](await self._get(path, params))
            except (TimeoutError, aiohttp.ClientError, AuthError, _RateLimited, _ApiError,
                    _Blocked, ValueError, KeyError, TypeError) as exc:
                self._report(source, exc)
                return None
            self._state.cache[key] = (mono, values)
            self._state.blocked.pop(self._token_file, None)
            self._state.backoff.pop(self._token_file, None)
            return values

    def _request(self, source: str) -> tuple[str, dict]:
        """Return the API path and query one source is fetched with.

        Times go out in UTC ("Z"): v2 rejects a time without a zone, and a
        "+01:00" offset would need escaping in the query.
        """
        now = _now()
        window = {"from": _utc(now - timedelta(seconds=self._power_window)), "to": _utc(now)}
        if source == "power":
            return "power", window
        if source == "meters":
            return "meters/telemetry", window
        if source == "lifetime_energy":
            return "lifetime-energy", {}
        if source == "energy":
            # MONTH, not DAY: DAY allows at most one month per call.
            # datetime(year, 1, 1).astimezone() applies January's UTC offset,
            # not today's -- the two differ under daylight saving time.
            jan1 = datetime(now.year, 1, 1).astimezone()
            return "energy", {"resolution": "MONTH", "from": _utc(jan1), "to": _utc(now)}
        if source == "energy_today":
            midnight = datetime(now.year, now.month, now.day).astimezone()
            return "energy", {"resolution": "DAY", "from": _utc(midnight), "to": _utc(now)}
        raise ValueError(f"unknown source {source!r}")

    async def _get(self, path: str, params: dict | None = None):
        """GET one site endpoint as JSON; renew the token once on a 401."""
        url = f"{_BASE_URL}/sites/{self._site_id}" + (f"/{path}" if path else "")
        timeout = aiohttp.ClientTimeout(total=self._request_timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            token = await self._tokens.access_token(session, self._site_id)
            status, headers, body = await _send(session, url, params, token)
            if status == 401:
                token = await self._tokens.access_token(session, self._site_id, rejected=token)
                status, headers, body = await _send(session, url, params, token)
        _raise_for_status(status, headers, body)
        return body

    def _check_backoff(self) -> None:
        """Skip this attempt while this authorization is in backoff.

        A token file rewritten since the block began (the owner re-ran
        authorize) lifts it at once, rather than after up to an hour.
        """
        blocked = self._state.blocked.get(self._token_file)
        if blocked is None:
            return
        until, message, since = blocked
        try:
            reauthorized = os.path.getmtime(self._token_file) > since
        except OSError:
            reauthorized = False
        if reauthorized:
            self._state.blocked.pop(self._token_file, None)
            self._state.backoff.pop(self._token_file, None)
        elif time.monotonic() < until:
            raise _Blocked(message)

    def _report(self, source: str, exc: Exception) -> None:
        """Report one failed source; back off where retrying cannot help."""
        if isinstance(exc, _Blocked):
            message = str(exc)
        elif isinstance(exc, _RateLimited):
            message = f"SolarEdge API limit reached: {exc}"
            self._block(message, exc.retry_after)
        elif isinstance(exc, AuthError) and exc.permanent:
            message = f"SolarEdge authorization failed: {exc}. {_AUTH_HINT}"
            self._block(message)
        else:
            # Transient, or an unexpected response: the next poll retries.
            message = f"{source}: {type(exc).__name__}: {exc}"
        self.report_failure(message)

    def _block(self, message: str, seconds: float | None = None) -> None:
        """Pause this authorization's calls: `seconds`, else a doubling wait."""
        if seconds is None:
            previous = self._state.backoff.get(self._token_file, 0.0)
            seconds = min(max(previous * 2, self._cache_time or 60.0), _BACKOFF_MAX)
            self._state.backoff[self._token_file] = seconds
        self._state.blocked[self._token_file] = (time.monotonic() + seconds, message, time.time())


async def _send(session: aiohttp.ClientSession, url: str, params: dict | None, token: str):
    """Issue one authorized GET; return (status, headers, JSON or None)."""
    async with session.get(url, params=params, headers={"Authorization": f"Bearer {token}"}) as response:
        try:
            body = await response.json(content_type=None)
        except ValueError:
            body = None
        return response.status, response.headers, body


def _raise_for_status(status: int, headers, body) -> None:
    """Raise the error a failed response stands for, with its detail.

    v2 answers 400/403/404 as RFC 7807 problem details ("detail"), and
    401/429 from its gateway as {"message": ...}.
    """
    if status < 400:
        return
    detail = f"HTTP {status}"
    if isinstance(body, dict):
        detail = (body.get("detail") or body.get("message") or body.get("error_description")
                  or body.get("title") or detail)
    if status == 401:
        raise AuthError(f"access token rejected: {detail}", permanent=True)
    if status == 429:
        # Only the per-minute limit carries Retry-After; exhausted monthly
        # credits do not, and fall back to the doubling backoff.
        retry_after = headers.get("Retry-After", "")
        raise _RateLimited(detail, float(retry_after) if retry_after.isdigit() else None)
    raise _ApiError(f"HTTP {status}: {detail}")


def _utc(moment: datetime) -> str:
    """Format an aware datetime as v2 expects it, in UTC."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _scale(value, unit) -> float:
    """Convert a reading to W or Wh from the unit its response states.

    Units arrive in varying case ("WH"), hence the case-folded lookup.
    """
    return float(value) * _UNIT_FACTORS.get(str(unit).upper(), 1.0)


def _latest(series) -> float | None:
    """Return the newest reported value of a measurement series, scaled.

    `series` is v2's Measurements envelope ({unit, values: [...]}), oldest
    first. The newest 15-minute bucket may not be reported yet (a null
    value), so this walks back to the newest bucket that has one. None
    when no bucket in the window does, or there is no series at all.
    """
    if not isinstance(series, dict):
        return None
    for item in reversed(series.get("values") or []):
        if item.get("value") is not None:
            return _scale(item["value"], series.get("unit"))
    return None


def _values(body) -> list[tuple[datetime, float]]:
    """Return an envelope's reported (timestamp, value) pairs, scaled."""
    if not isinstance(body, dict):
        raise ValueError("unexpected measurements response")
    return [(datetime.fromisoformat(item["timestamp"]), _scale(item["value"], body.get("unit")))
            for item in body.get("values") or [] if item.get("value") is not None]


def _parse_power(body) -> dict:
    """Parse GET /sites/{id}/power: the latest site power."""
    return {"power": _latest(body)}


def _parse_lifetime_energy(body) -> dict:
    """Parse GET /sites/{id}/lifetime-energy: {"energy": N, "unit": ...}."""
    if not isinstance(body, dict) or body.get("energy") is None:
        raise ValueError(f"no energy value in lifetime-energy response: {body}")
    return {"energy": _scale(body["energy"], body.get("unit"))}


def _parse_energy(body) -> dict:
    """Parse monthly energy since Jan 1 into this year's and month's totals.

    The current month's bucket is partial: energy up to now.
    """
    month = _now().month
    values = _values(body)
    return {"year": sum(v for _, v in values),
            "month": sum(v for ts, v in values if ts.month == month)}


def _parse_energy_today(body) -> dict:
    """Parse today's DAY-resolution energy into its total."""
    return {"day": sum(v for _, v in _values(body))}


def _parse_meters(body) -> dict:
    """Parse meter telemetry: each metric's latest value, summed over meters.

    The response holds {"meters": {<serial or type>: {<metric>: envelope}}}.
    A site need not report every flow -- one with a grid meter but no
    production meter reports only import, export and consumption -- so
    the missing one is filled in from the energy balance
    production + import = consumption + export. selfConsumptionPower is
    always derived (production minus export): v2 reports it only through
    the Advanced tier's per-destination endpoint.
    """
    if not isinstance(body, dict):
        raise ValueError("unexpected meter telemetry response")
    flows: dict[str, float] = {}
    for meter in (body.get("meters") or {}).values():
        for metric in _METER_METRICS:
            latest = _latest(meter.get(metric))
            if latest is not None:
                flows[metric] = flows.get(metric, 0.0) + latest
    production, consumption, imported, exported = (flows.get(m) for m in _METER_METRICS)
    # Clamped: buckets averaged separately can make the balance dip below 0.
    if imported is not None and exported is not None:
        if production is None and consumption is not None:
            production = flows["productionPower"] = max(consumption - imported + exported, 0.0)
        elif consumption is None and production is not None:
            flows["consumptionPower"] = max(production + imported - exported, 0.0)
    if production is not None and exported is not None:
        flows["selfConsumptionPower"] = max(production - exported, 0.0)
    return flows


_PARSERS: dict[str, Callable[..., dict]] = {
    "power": _parse_power,
    "lifetime_energy": _parse_lifetime_energy,
    "energy": _parse_energy,
    "energy_today": _parse_energy_today,
    "meters": _parse_meters,
}
