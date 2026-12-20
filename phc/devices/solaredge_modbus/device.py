"""SolarEdgeModbusDevice: a SolarEdge inverter's readings over SunSpec Modbus TCP.

Thin adapter over sunspec.py, which owns the protocol. Each endpoint names
a `source` -- the inverter, a meter, a battery, the storage model, or the
site flows derived from inverter and grid meter -- and a `field` of it. A
device reads only the sources its endpoints name, one request each.
"""

import asyncio
import functools
import logging
import time

from pymodbus.exceptions import ModbusException

from phc.core.device import Device
from phc.core.errors import ConfigError
from phc.core.intervals import parse_duration
from phc.core.registry import register_module
from phc.devices.solaredge_modbus import sunspec

logger = logging.getLogger("phc.devices.solaredge_modbus")
# pymodbus logs every failed connect and unanswered request, outside the
# "phc" tree that the `log:` config reaches, so they print unformatted.
# The device reports the same failures in its own health warning.
logging.getLogger("pymodbus").setLevel(logging.ERROR)

# Discovery runs again this often, so a meter connected later is found.
_TOPOLOGY_MAX_AGE = 900.0
# Failures of the connection itself, as opposed to the inverter refusing.
_TRANSPORT_ERRORS = (ModbusException, TimeoutError, OSError)


class _SolarEdgeModbusState:
    """Connections, discovered topologies and reads one system's devices share.

    Per-system, not per-process: see _ZWayState for why. Holds no asyncio
    objects itself; each link builds its own on the loop that uses it.
    """

    def __init__(self) -> None:
        """Start with no connections and nothing discovered."""
        # (host, port, id(loop)) -> (loop, link). Keyed by loop as well, as
        # each Scheduler runs its own; the loop is kept and compared, since
        # id() can be reused once a loop is collected.
        self.links: dict[tuple[str, int, int],
                         tuple[asyncio.AbstractEventLoop, sunspec.ModbusLink]] = {}
        # (host, port, unit) -> (discovered_at, topology).
        self.topologies: dict[tuple[str, int, int], tuple[float, sunspec.Topology]] = {}
        # (host, port, unit, source, index) -> (read_at, values).
        self.cache: dict[tuple, tuple[float, dict]] = {}

    def link(self, host: str, port: int, timeout: float) -> sunspec.ModbusLink:
        """Return the shared connection to host:port on the running loop."""
        loop = asyncio.get_running_loop()
        key = (host, port, id(loop))
        existing = self.links.get(key)
        if existing is not None and existing[0] is loop:
            return existing[1]
        link = sunspec.ModbusLink(host, port, timeout)
        self.links[key] = (loop, link)
        return link

    def forget(self, host: str, port: int) -> None:
        """Drop the topologies behind host:port, to rediscover on reconnect."""
        for key in [key for key in self.topologies if key[:2] == (host, port)]:
            del self.topologies[key]


@register_module("solaredge_modbus")
class SolarEdgeModbusDevice(Device):
    """One SolarEdge inverter (or its meter or battery), polled locally. Read-only."""

    def setup(self):
        """Read this device's resolved params and join the shared state.

        No I/O here: an unreachable inverter must surface as this device
        being unhealthy, not as PHC failing to start.
        """
        # get-then-assign, not setdefault, which would build a state per
        # device just to discard all but the first.
        state = self.context.get("solaredge_modbus")
        if state is None:
            state = self.context["solaredge_modbus"] = _SolarEdgeModbusState()
        self._state = state

        # .get(..., default) mirrors module.yaml's defaults for a device built
        # directly (tests, scripts) rather than through load_system().
        self._host = str(self.params["host"])
        self._port = int(self.params.get("port", 1502))
        self._unit = int(self.params.get("unit_id", 1))
        self._index = {"meter": int(self.params.get("meter", 1)),
                       "battery": int(self.params.get("battery", 1))}
        for name, index in self._index.items():
            if not 1 <= index <= 3:
                raise ConfigError(f"device {self.id!r}: {name} must be 1, 2 or 3, not {index}")
        self._timeout = parse_duration(self.params.get("request_timeout", "3s"))
        self._cache_time = parse_duration(self.params.get("cache_time", "1s"))

        self._reads = {key: (ep.params.get("source"), ep.params.get("field"))
                       for key, ep in self.endpoints.items()}
        for key, (source, field) in self._reads.items():
            if source not in sunspec.FIELDS:
                logger.warning("%s: endpoint %r has unknown source %r (known: %s)",
                               self.qualified_id, key, source, ", ".join(sunspec.FIELDS))
            elif field not in sunspec.FIELDS[source]:
                logger.warning("%s: endpoint %r has unknown field %r for source %r",
                               self.qualified_id, key, field, source)
        self._sources = sorted({source for source, _ in self._reads.values()
                                if source in sunspec.FIELDS})

    async def receive_async(self) -> dict:
        """Read every source an endpoint names, return {endpoint_key: value}.

        Holding the connection's lock across the cache check is what lets
        sibling devices due in the same tick share one read.
        """
        link = self._state.link(self._host, self._port, self._timeout)
        data: dict[str, dict | None] = {}
        try:
            async with link.lock:
                link.check()
                for source in self._sources:
                    data[source] = await self._source(link, source)
            link.succeeded()
        except sunspec.LinkDown as exc:
            self.report_failure(str(exc))
        except _TRANSPORT_ERRORS as exc:
            # An inverter can stop answering on a socket it keeps open, so
            # a failure drops it; reconnecting rediscovers.
            message = f"{link.address} unit {self._unit}: {type(exc).__name__}: {exc}"
            link.failed(message)
            self._state.forget(self._host, self._port)
            self.report_failure(message)
        except asyncio.CancelledError:
            # Cancelled by fetch_timeout mid-request: a late answer must not
            # meet the next request on this socket.
            link.close()
            raise
        return {key: (data.get(source) or {}).get(field)
                for key, (source, field) in self._reads.items()}

    async def _source(self, link: sunspec.ModbusLink, source: str) -> dict | None:
        """Return one source's values; None when this inverter cannot serve it.

        Connection failures propagate: they end the whole fetch.
        """
        try:
            if source == "site":
                return await self._site(link)
            return await self._block(link, source, self._index.get(source, 0))
        except (sunspec.SunSpecError, sunspec.Refused) as exc:
            self.report_failure(f"{source}: {exc}")
            return None

    async def _site(self, link: sunspec.ModbusLink) -> dict:
        """Derive the site flows from the inverter and the grid meter."""
        inverter = await self._block(link, "inverter", 0)
        topology = await self._topology(link)
        grid = topology.grid_meter()
        if grid is None:
            roles = ", ".join(repr(m.identity.option) for m in topology.meters if m.identity)
            raise sunspec.SunSpecError(f"no export/import meter for site flows "
                                       f"(meter roles found: {roles or 'none'})")
        return sunspec.site_flows(inverter, await self._block(link, "meter", grid))

    async def _block(self, link: sunspec.ModbusLink, source: str, index: int) -> dict:
        """Return one block's decoded values, reusing a read while fresh."""
        key = (self._host, self._port, self._unit, source, index)
        mono = time.monotonic()
        cached = self._state.cache.get(key)
        if cached is not None and (mono - cached[0]) < self._cache_time:
            return cached[1]
        topology = await self._topology(link)
        read = functools.partial(link.read, self._unit)
        values = await sunspec.READERS[source](read, topology, index)
        # Only a successful read reaches here: a failure is never cached.
        self._state.cache[key] = (mono, values)
        return values

    async def _topology(self, link: sunspec.ModbusLink) -> sunspec.Topology:
        """Return this unit's discovered topology, discovering when stale."""
        key = (self._host, self._port, self._unit)
        mono = time.monotonic()
        known = self._state.topologies.get(key)
        if known is None or (mono - known[0]) >= _TOPOLOGY_MAX_AGE:
            topology = await sunspec.discover(functools.partial(link.read, self._unit))
            known = self._state.topologies[key] = (mono, topology)
        return known[1]
