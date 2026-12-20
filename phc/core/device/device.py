"""Device: the base class every device module (phc/devices/<name>/device.py) subclasses."""

import asyncio
import logging
from contextvars import ContextVar

from phc.core.endpoint import Endpoint
from phc.core.health import DeviceHealth

health_logger = logging.getLogger("phc.health")

# When a tick is active the Scheduler installs a write collector here so that
# transmit()s issued via set() during the tick are batched and flushed
# concurrently at the end of the tick, instead of each one blocking inline.
# Outside a tick (default None) set() transmits immediately, so direct use --
# e.g. dev.set("on") before a tick, as tests do -- keeps its current behavior.
_write_collector: ContextVar[list | None] = ContextVar("phc_write_collector", default=None)


class Device:
    """Base class for every device module.

    A device holds zero-or-more Endpoints and zero-or-more child Devices at
    the same time. A pure grouping/"host" device is simply a Device with no
    endpoints of its own -- there is no separate host/leaf class hierarchy.

    get/set/get_text/set_text/get_event/get_update_time all share one
    dispatch: called with no `name`, they target the whole device -- a
    bare scalar shortcut when there's exactly one endpoint and no
    children, else a dict keyed by endpoint/child name. Called with
    `name`, they target that one endpoint or child directly.
    """

    def __init__(self, id: str, *, name: str = "", params: dict | None = None,
                 endpoints: list[Endpoint] | None = None,
                 children: list["Device"] | None = None,
                 update_interval: float | None = None,
                 parent_qualified_id: str | None = None,
                 context: dict | None = None):
        self.id = id
        self.name = name or id
        self.qualified_id = f"{parent_qualified_id}.{id}" if parent_qualified_id else id
        self.params = params or {}
        # Scratch space shared by every device built from ONE system config
        # (see phc.core.device.config._build_device, which creates one dict
        # per load and hands it to every device). A module needing state
        # shared between its own instances -- a connection pool, a batched
        # request registry, a cached session cookie -- keeps it here, under
        # its own key, instead of at module scope.
        #
        # Module-level state would be shared by every system loaded in the
        # process instead, which is the wrong lifetime: it outlives the
        # System it belongs to, leaks between two systems loaded in one
        # process, and forces tests to reach in and reset module internals
        # by hand. Available from setup() onwards (assigned just below).
        # Defaults to a private dict so a directly-constructed Device (a
        # test, a script) still works with no ceremony.
        self.context = context if context is not None else {}
        self.endpoints: dict[str, Endpoint] = {e.key: e for e in (endpoints or [])}
        self.children: dict[str, Device] = {c.id: c for c in (children or [])}
        self.update_interval = update_interval
        # Negative infinity so a freshly built device is immediately due on
        # the scheduler's first tick, rather than waiting a full interval.
        self._last_run = float("-inf")
        # In-flight guard: True while a blocking receive() is running on a
        # worker thread (default receive_async() bridge). Checked at the top
        # of fetch() -- see fetch()'s docstring for why it lives there rather
        # than inside receive_async() itself.
        self._fetch_thread_running = False
        # Whether this device's I/O is currently working (see
        # phc.core.health.DeviceHealth). Updated by the Scheduler, which is
        # the one place that sees an I/O attempt succeed or fail.
        self.health = DeviceHealth()
        # Set by report_failure() during a fetch, consumed by the Scheduler
        # right after it -- see report_failure() for why this indirection
        # exists rather than the device writing to self.health directly.
        self._reported_failure: str | None = None

        self.setup()

    def setup(self):
        """Optional one-time init hook (e.g. open a connection). No-op by default."""
        pass

    async def close(self) -> None:
        """Optional shutdown hook: release what the device opened. No-op by default.

        Awaited once by Scheduler.close(), on the loop the device was polled
        on, after the last tick -- for a connection or server whose asyncio
        objects belong to that loop and should be shut down properly rather
        than destroyed with it. Bounded by a timeout; an exception is
        logged and does not stop the other devices from closing. Devices
        sharing one resource (via self.context) must make closing it
        idempotent: each of them is closed."""

    def report_failure(self, error: str) -> None:
        """Report an I/O failure this device handled itself.

        The Scheduler records health from whether fetch() raised, which
        covers a device that lets errors propagate. But most real modules
        catch their own network errors and report every endpoint as None
        instead (see devices/zway, meteoswiss, open_meteo,
        waveplus_bridge), precisely so one unreachable controller cannot
        take down a tick -- and from the Scheduler's side that is
        indistinguishable from a completely successful fetch. Without this,
        health would never trip for exactly the network-backed modules it
        matters most for.

        Call it from receive_async()/receive() at the point the error is
        caught. The Scheduler consumes it immediately after awaiting the
        fetch, so it counts as that attempt's outcome; reporting it here
        rather than writing to self.health directly is what keeps
        "one attempt, one outcome" true -- a device that reports several
        failures during one fetch (several endpoints, one dead controller)
        still counts as one failed attempt."""
        self._reported_failure = error

    def consume_reported_failure(self) -> str | None:
        """Return and clear any failure reported during the last fetch.

        Called by the Scheduler; not part of a device module's API."""
        reported, self._reported_failure = self._reported_failure, None
        return reported

    # ---------- 1. Physical device interface (async; the Scheduler's only path) ----------
    #
    # receive_async()/transmit_async() are what fetch()/the Scheduler actually
    # await. By default they bridge a device's plain blocking receive()/
    # transmit() onto the event loop's executor (the Scheduler points that at
    # its bounded thread pool), so a device author writes only simple
    # synchronous I/O and still gets concurrency for free. A device whose I/O
    # is genuinely async-friendly (e.g. a network sensor over an async HTTP
    # client) overrides receive_async()/transmit_async() directly to await
    # real async I/O and skip the thread entirely -- and, unlike a thread,
    # such a coroutine is truly cancellable on timeout.

    def receive(self) -> dict:
        """Read raw state(s) from hardware -> {endpoint_key: raw_value}.

        Default (sync, blocking) override point; bridged onto a worker
        thread by the default receive_async(). No-op base implementation
        (returns {})."""
        return {}

    def transmit(self, state: dict) -> None:
        """Push a requested state change to hardware.

        `state` is {endpoint_key: value}. Default (sync, blocking)
        override point; bridged onto a worker thread by the default
        transmit_async(). No-op base implementation (read-only/group
        devices)."""
        pass

    async def receive_async(self) -> dict:
        """Default: bridge the blocking receive() onto the loop's executor.

        A native-async device overrides this directly instead of
        receive()."""
        self._fetch_thread_running = True
        return await asyncio.to_thread(self._receive_and_clear)

    def _receive_and_clear(self) -> dict:
        """Worker-thread body for the default receive_async().

        Runs receive(), then always releases the in-flight guard --
        regardless of whether the awaiting coroutine was itself
        cancelled/abandoned by a timeout in the meantime (a thread can't
        be force-cancelled, so this is the only place it's safe to clear
        the flag)."""
        try:
            return self.receive()
        finally:
            self._fetch_thread_running = False

    async def transmit_async(self, state: dict) -> None:
        """Default: bridge the blocking transmit() onto the loop's executor.

        No in-flight guard is needed: each tick's write is one-shot and
        never re-issued, so a timed-out write's thread finishing late is
        harmless."""
        await asyncio.to_thread(self.transmit, state)

    def _emit(self, state: dict) -> None:
        """Route a write from set().

        Defers into an active tick's write collector, else transmits
        immediately via the synchronous transmit() -- a no-op for a
        native-async device (overrides transmit_async() directly, e.g.
        phc.devices.zway.ZWayDevice); use set_text_async() for those
        outside a tick instead."""
        collector = _write_collector.get()
        if collector is None:
            self.transmit(state)
        else:
            collector.append((self, state))

    async def _emit_async(self, state: dict) -> None:
        """_emit(), but awaits transmit_async() directly.

        So it reaches a native-async device's override too."""
        collector = _write_collector.get()
        if collector is None:
            await self.transmit_async(state)
        else:
            collector.append((self, state))

    # ---------- 2. PHC control interface (driven by the scheduler) ----------
    #
    # fetch()/update_state() are deliberately not recursive into children
    # (unlike get()/get_text()/set()/etc. below): phc.core.scheduler.Scheduler
    # drives every device -- parent and descendant alike -- directly from
    # the flat device dict (see phc.core.device.config._build_device), so recursing
    # here would redo a child's own, separately-scheduled work a second
    # time in the same tick.

    async def fetch(self) -> None:
        """Stage this device's own raw state via receive_async().

        The single always-async orchestration method -- identical for
        every device, sync-bridged or native-async. Not recursive into
        children (see section banner above) -- which also makes each
        device's own `update:` authoritative: a child doesn't inherit
        its parent's poll cadence just by being nested under it.

        In-flight guard: if a previous receive_async() bridge call (this
        device's own blocking receive(), offloaded to a worker thread) is
        still running -- only possible when the Scheduler's fetch_timeout
        abandoned that await, since a thread can't be force-cancelled --
        skip this fetch until that thread clears, so receive() is never
        entered a second time concurrently. A native-async device's
        receive_async() override never touches this flag, so the check is
        always a no-op for it (a real coroutine is actually cancelled by
        fetch_timeout -- no orphaned call to guard against)."""
        if self._fetch_thread_running:
            return
        self._reported_failure = None
        raw = await self.receive_async()
        for key, value in raw.items():
            if key in self.endpoints:
                self._set_raw_logged(self.endpoints[key], value)

    def _set_raw_logged(self, ep: Endpoint, value) -> None:
        """Stage a reading, logging when it enters or leaves `min`/`max`.

        Logs once per out-of-range streak, not on every poll."""
        previous = ep.rejected_reading
        ep.set_raw(value)
        if ep.rejected_reading is not None and previous is None:
            health_logger.warning(
                "%s/%s: reading %r outside valid range %s..%s, ignored",
                self.qualified_id, ep.key, ep.rejected_reading, ep.min, ep.max)
        elif ep.rejected_reading is None and previous is not None and value is not None:
            health_logger.info("%s/%s: reading back in valid range",
                               self.qualified_id, ep.key)

    def update_state(self):
        """Commit every endpoint's staged value (see Endpoint.update_state).

        Not recursive into children (see section banner above) -- doing so
        would double-commit, and reset the freshly-computed
        Endpoint.get_event() of, any device with children a second time in
        the same tick."""
        for ep in self.endpoints.values():
            ep.update_state()

    def due(self, mono: float) -> bool:
        """True if this device is poll-eligible now.

        Has an update_interval and at least that long has passed since
        mark_run().

        `mono` must be the same clock mark_run() and next_due() are read
        in -- the Scheduler drives all three with Now.mono (monotonic), so
        a wall-clock step (NTP, DST) can neither stall polling nor trigger
        a catch-up burst; see phc.core.scheduler.Scheduler's class
        docstring."""
        if self.update_interval is None:
            return False
        return (mono - self._last_run) >= self.update_interval

    def mark_run(self, mono: float):
        """Record `mono` as this device's last poll time, for due().

        Same clock as due() -- monotonic, when driven by the Scheduler."""
        self._last_run = mono

    def next_due(self) -> float:
        """Return the clock reading at which due() next becomes True.

        See due(). +inf for a device with no update_interval (never
        auto-polled)."""
        if self.update_interval is None:
            return float("inf")
        return self._last_run + self.update_interval

    # ---------- 3. User task API ----------

    def _resolve(self, key: str):
        """Return ('endpoint', Endpoint) or ('child', Device) for a given key."""
        if key in self.endpoints:
            return "endpoint", self.endpoints[key]
        if key in self.children:
            return "child", self.children[key]
        raise KeyError(f"{self.qualified_id}: no endpoint or child named {key!r}")

    def get(self, name: str | None = None):
        """The current value(s) -- see class docstring for the dispatch."""
        if name is not None:
            _, target = self._resolve(name)
            return target.get()
        if self.endpoints and len(self.endpoints) == 1 and not self.children:
            return next(iter(self.endpoints.values())).get()
        result = {n: ep.get() for n, ep in self.endpoints.items()}
        result.update({cid: child.get() for cid, child in self.children.items()})
        return result

    def set(self, value, name: str | None = None):
        """Write value(s) -- see class docstring for the dispatch.

        Each endpoint value passes through its own to_raw() (its
        declared write_transform, if any) on the way to transmit(); the
        change only becomes observable via get() after the next
        fetch()/update_state() cycle."""
        if name is not None:
            kind, target = self._resolve(name)
            if kind == "endpoint":
                if not target.writable:
                    raise AttributeError(f"{self.qualified_id}: endpoint {name!r} is read-only")
                self._emit({name: target.to_raw(value)})
            else:
                target.set(value)
            return
        if self.endpoints and len(self.endpoints) == 1 and not self.children:
            ep = next(iter(self.endpoints.values()))
            if not ep.writable:
                raise AttributeError(f"{self.qualified_id}: endpoint {ep.key!r} is read-only")
            self._emit({ep.key: ep.to_raw(value)})
            return
        if not isinstance(value, dict):
            raise TypeError(f"{self.qualified_id}: multi-endpoint/child device requires dict state")
        writes = {}
        for key, val in value.items():
            kind, target = self._resolve(key)
            if kind == "endpoint":
                if not target.writable:
                    raise AttributeError(f"{self.qualified_id}: endpoint {key!r} is read-only")
                writes[key] = target.to_raw(val)
            else:
                target.set(val)
        if writes:
            self._emit(writes)

    def get_text(self, name: str | None = None):
        """Like get(), but each endpoint's formatted display text.

        (Endpoint.to_text) instead of its raw value."""
        if name is not None:
            kind, target = self._resolve(name)
            return target.to_text() if kind == "endpoint" else target.get_text()
        if self.endpoints and len(self.endpoints) == 1 and not self.children:
            return next(iter(self.endpoints.values())).to_text()
        result = {n: ep.to_text() for n, ep in self.endpoints.items()}
        result.update({cid: child.get_text() for cid, child in self.children.items()})
        return result

    def _prepare_text_writes(self, text, name: str | None = None):
        """Shared set_text()/set_text_async() logic, short of emitting.

        -> ({endpoint_key: raw_value}, [(child_device, text)])."""
        if name is not None:
            kind, target = self._resolve(name)
            if kind == "endpoint":
                if not target.writable:
                    raise AttributeError(f"{self.qualified_id}: endpoint {name!r} is read-only")
                return {name: target.to_raw(target.from_text(text))}, []
            return {}, [(target, text)]
        if self.endpoints and len(self.endpoints) == 1 and not self.children:
            ep = next(iter(self.endpoints.values()))
            if not ep.writable:
                raise AttributeError(f"{self.qualified_id}: endpoint {ep.key!r} is read-only")
            return {ep.key: ep.to_raw(ep.from_text(text))}, []
        if not isinstance(text, dict):
            raise TypeError(f"{self.qualified_id}: multi-endpoint/child device requires dict text")
        writes = {}
        children = []
        for key, val in text.items():
            kind, target = self._resolve(key)
            if kind == "endpoint":
                if not target.writable:
                    raise AttributeError(f"{self.qualified_id}: endpoint {key!r} is read-only")
                writes[key] = target.to_raw(target.from_text(val))
            else:
                children.append((target, val))
        return writes, children

    def set_text(self, text, name: str | None = None):
        """Like set(), but `text` is formatted display text.

        (Endpoint.from_text) rather than a raw value."""
        writes, children = self._prepare_text_writes(text, name)
        for child, val in children:
            child.set_text(val)
        if writes:
            self._emit(writes)

    async def set_text_async(self, text, name: str | None = None):
        """set_text(), but via _emit_async() -- see its docstring."""
        writes, children = self._prepare_text_writes(text, name)
        for child, val in children:
            await child.set_text_async(val)
        if writes:
            await self._emit_async(writes)

    def get_event(self, name: str | None = None):
        """Like get(), but each endpoint's change event.

        (Endpoint.get_event) instead of its current value."""
        if name is not None:
            _, target = self._resolve(name)
            return target.get_event()
        if self.endpoints and len(self.endpoints) == 1 and not self.children:
            return next(iter(self.endpoints.values())).get_event()
        result = {n: ep.get_event() for n, ep in self.endpoints.items()}
        result.update({cid: child.get_event() for cid, child in self.children.items()})
        return result

    def get_update_time(self, name: str | None = None):
        """No args: the most recent update_time across all endpoints/children.

        0.0 if none. With `name`: that one endpoint's or child's
        update_time."""
        if name is not None:
            _, target = self._resolve(name)
            return target.get_update_time()
        times = [ep.get_update_time() for ep in self.endpoints.values()]
        times += [child.get_update_time() for child in self.children.values()]
        return max(times, default=0.0)

    state = property(get, set)
    event = property(get_event)
    update_time = property(get_update_time)

    def endpoint(self, name: str) -> Endpoint:
        """Direct access to the Endpoint object itself.

        For callers that want its full interface
        (get/set/event/update_time, readable/writable/parameters)
        rather than the device-level get(name)/set(name, value)
        dispatchers."""
        return self.endpoints[name]

    def child(self, id: str) -> "Device":
        """Direct access to a child Device by its (unqualified) id."""
        return self.children[id]
