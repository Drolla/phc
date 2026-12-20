"""ViessmannEebusDevice: a Vitocal heat pump read locally over EEBUS.

Thin adapter over phc.devices.viessmann_eebus.eebus_link, which owns the
protocol and knows nothing about PHC. One PHC device is one Vitoconnect,
named by its SKI; reads come from the link's data, which SPINE
subscriptions keep current, so a poll costs no network round trip.

Read-only by design: the Vitoconnect advertises the SG-ready overruns as
writable, but writing them is unverified and needs the controller's Smart
Grid setting (7E80) changed first -- see docs/viessmann-eebus.md.
"""

import asyncio
import time
from collections.abc import Callable

from phc.core.device import Device
from phc.core.intervals import parse_duration
from phc.core.registry import register_module
from phc.devices.viessmann_eebus.eebus_link import (
    CONNECTED,
    CONNECTING,
    FOUND,
    NOT_FOUND,
    WAITING_FOR_TRUST,
    EebusLink,
    pairing_steps,
)


class _ViessmannEebusState:
    """The links one system's devices share.

    Per-system rather than per-process (see phc.core.device.Device.context).
    One link per identity_dir: it is one SHIP node with one port and one
    mDNS announcement, however many Vitoconnects it talks to. Keyed by
    event loop as well, as matter's _MatterState is, since a link's asyncio
    objects belong to the loop that started it."""

    def __init__(self):
        # Tests swap this for a fake link factory.
        self.factory: Callable[..., EebusLink] = EebusLink
        # (identity_dir, id(loop)) -> (loop, link)
        self.links: dict[tuple[str, int], tuple[asyncio.AbstractEventLoop, EebusLink]] = {}

    def link_for(self, identity_dir: str, **options) -> EebusLink:
        """Return this identity's link on the running loop, building it once."""
        loop = asyncio.get_running_loop()
        key = (identity_dir, id(loop))
        existing = self.links.get(key)
        if existing is not None and existing[0] is loop:
            return existing[1]
        link = self.factory(identity_dir, **options)
        self.links[key] = (loop, link)
        return link


@register_module("viessmann_eebus")
class ViessmannEebusDevice(Device):
    """One Vitoconnect (and the heat pump behind it), by SKI.

    Each endpoint reads either a measurement, by its SPINE scopeType
    (`measurement:`), or an SG-ready overrun, by its overrunType
    (`overrun:`), optionally multiplied by `scale`."""

    def setup(self):
        """Read params; nothing connects before the first poll, which has a loop."""
        state = self.context.get("viessmann_eebus")
        if state is None:
            state = self.context["viessmann_eebus"] = _ViessmannEebusState()
        self._state = state

        self._ski = str(self.params["ski"])
        # The .get() defaults mirror module.yaml, for devices built directly
        # (tests, scripts) rather than through load_system().
        self._identity_dir = str(self.params.get("identity_dir") or "~/.phc/viessmann_eebus")
        self._options = {
            "port": int(self.params.get("port", 4712)),
            "resync_interval": parse_duration(self.params.get("resync_interval", "5m")),
        }
        self._connect_grace = parse_duration(self.params.get("connect_grace", "60s"))

    async def receive_async(self) -> dict:
        """Return {endpoint_key: value} from the link's data, None while unavailable."""
        link = self._state.link_for(self._identity_dir, **self._options)
        ski = link.add_peer(self._ski)
        if not await link.ensure_started():
            self.report_failure(f"EEBUS service not running: {link.last_error}")
            return dict.fromkeys(self.endpoints)

        status = link.status(ski)
        if status.state != CONNECTED:
            problem = self._problem(link, status.state, status.error)
            if problem is not None:
                self.report_failure(problem)
            return dict.fromkeys(self.endpoints)

        link.resync_if_due()
        values: dict[str, object] = {}
        for key, endpoint in self.endpoints.items():
            params = endpoint.params
            if params.get("overrun") is not None:
                values[key] = link.overrun(ski, params["overrun"])
                continue
            value = link.measurement(ski, params["measurement"]) \
                if params.get("measurement") is not None else None
            values[key] = None if value is None else value * params.get("scale", 1)
        return values

    async def close(self) -> None:
        """Stop the links on this loop: a proper SHIP close for the Vitoconnect.

        Every device sharing a link is closed; the first one takes the
        links out of the shared state before awaiting, so the rest find
        nothing left to stop."""
        loop = asyncio.get_running_loop()
        mine = [key for key, (owner, _) in self._state.links.items() if owner is loop]
        for link in [self._state.links.pop(key)[1] for key in mine]:
            await link.close()

    def _problem(self, link: EebusLink, state: str, error: str | None) -> str | None:
        """The health message for a peer that is not connected, or None.

        None during connect_grace after the service started while the peer
        is merely not seen yet -- a normal start is not a failure -- and
        always while SPINE discovery runs, which every (re)connect passes
        through for about a second. Waiting for trust is reported at once:
        that needs the user, and the message says what to do."""
        if state == CONNECTING:
            return None
        if state == WAITING_FOR_TRUST:
            return (f"Vitoconnect {self._ski[:8]} has not accepted PHC yet: "
                    f"{pairing_steps(link.ski, link.status(self._ski).address)}")
        started = link.started_at if link.started_at is not None else time.monotonic()
        if state in (NOT_FOUND, FOUND) and time.monotonic() - started < self._connect_grace:
            return None
        if state == NOT_FOUND:
            return f"Vitoconnect {self._ski[:8]} not found on the network (mDNS)"
        if state == FOUND:
            return f"Vitoconnect {self._ski[:8]} found but not connected yet"
        return f"Vitoconnect {self._ski[:8]} disconnected: {error}"
