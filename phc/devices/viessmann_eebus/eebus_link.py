"""EEBUS link to a Viessmann Vitoconnect, over pyeebus (SHIP + SPINE).

Free of PHC imports: driven by device.py for PHC and by discover.py on its
own. Every pyeebus call of this module lives here -- pyeebus is pre-alpha
and pinned exactly, so an upgrade should only ever need this file read.

pyeebus does the protocol work: the SHIP server and mDNS announcement the
Vitoconnect pairs with, the dial loop that reconnects trusted peers with
backoff, and a data store per remote feature that SPINE replies and
notifications keep current. This file adds what PHC needs on top: which
peers to trust, a connection state per peer for health messages, the
subscriptions for the data the heat pump endpoints read, and decoding of
that data into plain values.

Values are matched by their SPINE description (a measurement's scopeType,
an overrun's overrunType), never by feature number or measurement/overrun
id: those are assigned by the device and need not survive a firmware
update.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyeebus.service import EebusService
from pyeebus.ship import (
    Identity,
    RemoteAbortError,
    ShipError,
    ShipMdns,
    ShipService,
    State,
    TrustStore,
    normalize_ski,
)
from pyeebus.spine import Change, Event, EventType, LocalEntity, RemoteDevice, Role, SpineError
from pyeebus.spine.model import as_list, scaled_value
from pyeebus.usecases import MPC, ClientFeature

log = logging.getLogger(__name__)

# How PHC introduces itself; the Vitoconnect lists it under this brand/model.
BRAND = "PHC"
MODEL = "Pylon Home Control"

HVAC = "HVAC"
MEASUREMENT = "Measurement"
FN_MEASUREMENT_DESCRIPTIONS = "measurementDescriptionListData"
FN_MEASUREMENTS = "measurementListData"
FN_OVERRUN_DESCRIPTIONS = "hvacOverrunDescriptionListData"
FN_OVERRUNS = "hvacOverrunListData"

# Retry delay after the service itself failed to start (port in use, an
# unwritable identity_dir): the condition rarely clears within seconds.
START_RETRY = 60.0

# Peer connection states, as reported by status().
NOT_FOUND = "not_found"              # never seen on mDNS
FOUND = "found"                      # seen on mDNS, no SHIP connection yet
WAITING_FOR_TRUST = "waiting_for_trust"  # remote has not accepted PHC yet
CONNECTING = "connecting"            # SHIP up, SPINE discovery not done yet
CONNECTED = "connected"
DISCONNECTED = "disconnected"        # was connected or tried, and failed


def load_identity(directory: str | Path) -> tuple[Identity, TrustStore]:
    """Return PHC's identity and trust store kept in `directory`.

    Created on first use and reused from then on: the Vitoconnect pairs
    with the SKI this identity carries, so regenerating it means pairing
    again. pyeebus writes the key file 0600."""
    directory = Path(directory).expanduser()
    identity = Identity.load_or_create(directory, BRAND)
    return identity, TrustStore.load(directory / "trust.json")


def ship_id(identity: Identity) -> str:
    """PHC's SHIP id, derived from the identity so it is stable across restarts."""
    return f"{BRAND}-{identity.ski[:8]}"


def pairing_steps(phc_ski: str | None, address: str | None) -> str:
    """What the user does on the Vitoconnect to accept PHC, as one sentence.

    Shared by device.py's health message and discover.py, so both say the
    same. PHC must be running meanwhile: the Vitoconnect's discovery finds
    it by its mDNS announcement."""
    url = f"http://{address}/" if address else "the Vitoconnect's web interface"
    return (f"open {url}, go to the EEBUS configuration, start discovery, and add "
            f"'{MODEL}' (SKI {phc_ski}) to the trusted devices")


# ---------- pure decoding (plain SPINE dicts in, values out) ----------


def measurement_value(descriptions: list[dict], measurements: list[dict], scope: str) -> float | None:
    """Return the electrical measurement with this scopeType, e.g. acPowerTotal.

    None unless exactly one description matches and its value is present
    and in a normal state -- a missing value stays missing, never 0."""
    ids = [d.get("measurementId") for d in descriptions
           if d.get("scopeType") == scope and d.get("commodityType", "electricity") == "electricity"]
    if len(ids) != 1:
        return None
    item = next((m for m in measurements if m.get("measurementId") == ids[0]), None)
    if item is None or item.get("valueState") not in (None, "normal"):
        return None
    return scaled_value(item.get("value"))


def overrun_active(descriptions: list[dict], overruns: list[dict], overrun_type: str) -> bool | None:
    """Return whether the overrun of this overrunType is on, e.g. sgReadyCondition1.

    SPINE's HvacOverrunStatusType: active/running count as on,
    inactive/finished as off. None for no single match, no status, or an
    unknown status."""
    ids = [d.get("overrunId") for d in descriptions if d.get("overrunType") == overrun_type]
    if len(ids) != 1:
        return None
    item = next((o for o in overruns if o.get("overrunId") == ids[0]), None)
    status = (item or {}).get("overrunStatus")
    if not isinstance(status, str):
        return None
    return {"active": True, "running": True, "inactive": False, "finished": False}.get(status)


def _items(feature: Any, function: str, list_field: str) -> list[dict]:
    """A remote feature's cached list items, [] if none arrived yet."""
    return as_list((feature.data.get(function) or {}).get(list_field)) if feature else []


# ---------- the link ----------


@dataclass
class PeerStatus:
    """Where one remote device stands, for health messages and logging."""

    state: str = NOT_FOUND
    error: str | None = None
    address: str | None = None


class EebusLink:
    """One EEBUS service (PHC's SHIP node + SPINE device) and its peers.

    Owns asyncio objects once started, so it must only be started from a
    running loop and used from that loop only (see device.py, which keys
    links by loop). Whoever started it calls close(): in PHC the device's
    close() hook, otherwise discover.py or the tests."""

    def __init__(self, identity_dir: str | Path, *, port: int = 4712,
                 resync_interval: float = 300.0, **node_options: Any):
        self.identity_dir = Path(identity_dir).expanduser()
        self.port = port
        self.resync_interval = resync_interval
        # Forwarded to pyeebus's ShipNode (announce/discover/auto_connect);
        # tests switch mDNS off and dial explicitly.
        self.node_options = node_options
        self.service: EebusService | None = None
        self.ski: str | None = None
        self.started_at: float | None = None
        self.last_error: str | None = None
        self._retry_at = 0.0
        self._peers: dict[str, PeerStatus] = {}
        self._cem: LocalEntity | None = None
        # ski -> the RemoteDevice whose SPINE discovery completed; see remote().
        self._discovered: dict[str, RemoteDevice] = {}
        self._last_resync = 0.0
        self._lock: asyncio.Lock | None = None

    # ---------- lifecycle ----------

    def add_peer(self, ski: str) -> str:
        """Trust a remote device by SKI; return the SKI normalized.

        Trusting is PHC's half of pairing; the Vitoconnect's half is the user
        accepting PHC in its web UI. Before start() the SKI is only noted."""
        ski = normalize_ski(ski)
        if ski not in self._peers:
            self._peers[ski] = PeerStatus()
            if self.service is not None:
                self.service.trust(ski)
        return ski

    async def ensure_started(self) -> bool:
        """Start the service if needed; return whether it is running."""
        if self.service is not None:
            return True
        if time.monotonic() < self._retry_at:
            return False
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self.service is not None:
                return True
            try:
                await self._start()
            except Exception as exc:                       # noqa: BLE001 - any failure retries later
                self.last_error = f"{type(exc).__name__}: {exc}"
                self._retry_at = time.monotonic() + START_RETRY
                log.warning("EEBUS service failed to start (%s); retrying in %gs",
                            self.last_error, START_RETRY)
                return False
            return True

    async def _start(self):
        """Build and start the service, then trust every known peer.

        The local client features have to exist before any remote is
        discovered: pyeebus only talks to a remote server feature through a
        local client of the same type. MPC (monitoring of power consumption)
        adds Measurement and ElectricalConnection clients, announces the use
        case, and requests and subscribes the measurements on its own; HVAC,
        for the SG-ready overruns, has no pyeebus use case and is handled in
        _on_event."""
        identity, trust = await asyncio.to_thread(load_identity, self.identity_dir)
        service = EebusService(identity, brand=BRAND, model=MODEL, serial=identity.ski[:8],
                               ship_id=ship_id(identity), port=self.port, trust=trust,
                               **self.node_options)
        # Set before start(): a peer already in trust.json may be dialled,
        # and report state, while start() is still awaiting.
        self._cem, self.ski = service.entities[0], identity.ski
        MPC(self._cem).setup()     # kept alive by its event subscription
        self._cem.add_feature(HVAC, Role.CLIENT)
        service.device.subscribe_events(self._on_event)
        service.node.on_state = self._on_state
        await service.start()
        for ski in self._peers:
            service.trust(ski)
        self.service = service
        self.started_at = time.monotonic()
        self.last_error = None
        log.info("EEBUS service started on port %d, SKI %s", service.node.port, identity.ski)

    async def close(self):
        """Stop the service; see the class docstring for who calls this."""
        service, self.service = self.service, None
        if service is not None:
            await service.stop()

    # ---------- state ----------

    def _on_state(self, ski: str, state: State, error: Exception | None):
        """Track the SHIP connection state pyeebus reports per peer."""
        peer = self._peers.get(ski)
        if peer is None:
            return
        if state == State.HELLO_WAITING_FOR_TRUST or isinstance(error, RemoteAbortError):
            if peer.state != WAITING_FOR_TRUST:
                log.warning("EEBUS %s has not accepted PHC yet (our SKI %s)", ski[:8], self.ski)
            peer.state, peer.error = WAITING_FOR_TRUST, None
        elif state == State.COMPLETE:
            peer.state, peer.error = CONNECTED, None
        elif state in (State.CLOSED, State.ERROR):
            # A remote still deciding answers the hello with "pending" and
            # then lets it time out -- a plain ShipError. Only a completed
            # connection ends the wait.
            if peer.state == WAITING_FOR_TRUST:
                return
            if peer.state == CONNECTED and self.service is not None:   # None: close() hangs up
                log.warning("EEBUS %s disconnected%s", ski[:8], f": {error}" if error else "")
            peer.state, peer.error = DISCONNECTED, str(error) if error else "connection closed"

    def status(self, ski: str) -> PeerStatus:
        """Return a peer's status, with mDNS sightings folded in.

        Connected-ness comes from pyeebus's live connection table, not from
        the last on_state callback: a SHIP double connection closes the old
        socket after the new one completed, so callback order can't be
        trusted. Derived, never stored, so a poll can't freeze a passing
        state."""
        ski = normalize_ski(ski)
        peer = self._peers.setdefault(ski, PeerStatus())
        node = self.service.node if self.service is not None else None
        found = node.mdns.services.get(ski) if node is not None and node.mdns is not None else None
        if found is not None:
            peer.address = (found.addresses or [found.host])[0]
            if peer.state == NOT_FOUND:
                peer.state = FOUND
        connection = node.connections.get(ski) if node is not None else None
        if connection is not None and connection.is_complete:
            return PeerStatus(CONNECTED if self.remote(ski) else CONNECTING, None, peer.address)
        if peer.state == CONNECTED:
            return PeerStatus(DISCONNECTED, "connection closed", peer.address)
        return peer

    def remote(self, ski: str) -> RemoteDevice | None:
        """The SPINE device of a connected peer, once its discovery completed."""
        if self.service is None:
            return None
        ski = normalize_ski(ski)
        device = self.service.remote_devices.get(ski)
        # The very object discovery completed for: after a SHIP double
        # connection (both sides dialling at once, as the Vitoconnect does at
        # start) the surviving connection gets a fresh device, which knows its
        # address from message headers well before its own discovery is done.
        return device if device is not None and self._discovered.get(ski) is device else None

    # ---------- SPINE ----------

    def _on_event(self, event: Event):
        """Track discovered devices, subscribe HVAC data of new entities, log."""
        if event.type == EventType.DEVICE and event.change == Change.ADD and event.device:
            self._discovered[event.ski] = event.device
            log.info("EEBUS %s connected: %s", event.ski[:8], describe(event.device))
        elif event.type == EventType.DEVICE and event.change == Change.REMOVE:
            if self._discovered.get(event.ski) is event.device:
                del self._discovered[event.ski]
            log.info("EEBUS %s SPINE device removed", event.ski[:8])
        elif (event.type == EventType.ENTITY and event.change == Change.ADD and event.entity
              and self._cem is not None):
            feature = ClientFeature.find(HVAC, self._cem, event.entity)
            if feature is not None:
                feature.subscribe()
                feature.request(FN_OVERRUN_DESCRIPTIONS, FN_OVERRUNS)

    def _features(self, ski: str, feature_type: str) -> list[Any]:
        """The connected peer's server features of one type, any entity."""
        device = self.remote(ski)
        if device is None:
            return []
        return [f for entity in device.entities for f in entity.features
                if f.type == feature_type and f.role == Role.SERVER]

    def measurement(self, ski: str, scope: str) -> float | None:
        """A measurement by scopeType from whichever entity has it; see measurement_value."""
        for feature in self._features(ski, MEASUREMENT):
            value = measurement_value(
                _items(feature, FN_MEASUREMENT_DESCRIPTIONS, "measurementDescriptionData"),
                _items(feature, FN_MEASUREMENTS, "measurementData"), scope)
            if value is not None:
                return value
        return None

    def overrun(self, ski: str, overrun_type: str) -> bool | None:
        """An HVAC overrun's state by overrunType; see overrun_active."""
        for feature in self._features(ski, HVAC):
            value = overrun_active(
                _items(feature, FN_OVERRUN_DESCRIPTIONS, "hvacOverrunDescriptionData"),
                _items(feature, FN_OVERRUNS, "hvacOverrunData"), overrun_type)
            if value is not None:
                return value
        return None

    def resync_if_due(self):
        """Re-read every value list periodically, as a safety net.

        Values normally arrive by subscription; a lost notification would
        otherwise leave one stale until the next change."""
        if self.service is None or time.monotonic() - self._last_resync < self.resync_interval:
            return
        self._last_resync = time.monotonic()
        cem = self.service.entities[0]
        for ski in self._peers:
            for feature_type, function in ((MEASUREMENT, FN_MEASUREMENTS), (HVAC, FN_OVERRUNS)):
                for remote in self._features(ski, feature_type):
                    local = cem.feature(feature_type, Role.CLIENT)
                    if local is not None and function in remote.operations:
                        local.read(remote, function)


    async def read_all(self, ski: str, timeout: float = 10.0) -> dict:
        """Read every readable function of a connected peer, in the --dump shape.

        Only server features PHC has a local client for can be read (see
        _start); the others are listed with their functions and no data."""
        device = self.remote(ski)
        if self.service is None or device is None:
            raise ShipError(f"{ski[:8]} is not connected")
        cem = self.service.entities[0]
        entities = []
        for entity in device.entities[1:]:
            features = []
            for feature in entity.features:
                if feature.role != Role.SERVER:
                    continue
                local = cem.feature(feature.type, Role.CLIENT)
                data = {}
                for function, operations in feature.operations.items():
                    if local is None or not operations.read:
                        continue
                    try:
                        data[function] = await local.request(feature, function, timeout=timeout)
                    except (SpineError, TimeoutError) as exc:
                        log.debug("reading %s %s failed: %s", feature, function, exc)
                features.append({"type": feature.type, "id": feature.id,
                                 "functions": {fn: "rw" if ops.write else "r"
                                               for fn, ops in feature.operations.items()},
                                 "data": data})
            entities.append({"entity": list(entity.entity), "type": entity.type, "features": features})
        return {"device": device.address, "device_type": device.device_type, "entities": entities}


async def browse(seconds: float) -> list[ShipService]:
    """List the SHIP (EEBUS) services announced on the network, one per SKI."""
    mdns = ShipMdns()
    await mdns.browse()
    try:
        await asyncio.sleep(seconds)
    finally:
        await mdns.close()
    return list(mdns.services.values())


def describe(device: RemoteDevice) -> str:
    """One line naming a remote device's entities and their server features."""
    entities = []
    for entity in device.entities[1:]:
        features = sorted({f.type for f in entity.features if f.role == Role.SERVER})
        entities.append(f"{entity.type}{list(entity.entity)} ({', '.join(features)})")
    return f"{device.address}: " + ("; ".join(entities) or "no entities")
