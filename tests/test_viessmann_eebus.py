"""Tests for phc.devices.viessmann_eebus.

Three layers:

- the pure SPINE decoders, on plain dicts;
- EebusLink against a simulated Vitocal over a real SHIP + SPINE
  connection on localhost (pyeebus on both ends, mDNS off), the simulated
  device built from tests/fixtures/viessmann_eebus/ -- the same shape
  `discover features --dump` writes;
- the PHC device through a real Scheduler, with a fake link for the
  connection states a localhost pair cannot produce (an unaccepted
  pairing, a device never found).
"""

import asyncio
import copy
import json
import logging
import time
from pathlib import Path

import pytest
from pyeebus.service import EebusService
from pyeebus.ship import Identity, ShipError, State, TrustStore
from pyeebus.spine import Role

from phc.core.config import load_system
from phc.core.scheduler import Scheduler
from phc.devices.viessmann_eebus.eebus_link import (
    CONNECTED,
    CONNECTING,
    DISCONNECTED,
    FN_MEASUREMENTS,
    FN_OVERRUNS,
    NOT_FOUND,
    WAITING_FOR_TRUST,
    EebusLink,
    PeerStatus,
    load_identity,
    measurement_value,
    overrun_active,
)

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "viessmann_eebus" / "vitocal_200a.json"
VITOCONNECT_SKI = "7a2279cc370a6b46630e333b255af7de1e1b0cad"
LOCAL = {"host": "127.0.0.1", "announce": False, "discover": False, "auto_connect": False}


def fixture() -> dict:
    """The recorded (here: synthetic) Vitocal data."""
    return json.loads(FIXTURE.read_text(encoding="utf-8"))


def feature_data(feature_type: str) -> dict:
    """One feature's SPINE data from the fixture."""
    for entity in fixture()["entities"]:
        for feature in entity["features"]:
            if feature["type"] == feature_type:
                return feature["data"]
    raise KeyError(feature_type)


# ---------- pure decoding ----------


def descriptions_and_values():
    """The fixture's measurement descriptions and values as item lists."""
    data = feature_data("Measurement")
    return (data["measurementDescriptionListData"]["measurementDescriptionData"],
            data["measurementListData"]["measurementData"])


def test_measurement_is_found_by_scope():
    descriptions, values = descriptions_and_values()
    assert measurement_value(descriptions, values, "acPowerTotal") == 1321
    assert measurement_value(descriptions, values, "acEnergyConsumed") == 270500


@pytest.mark.parametrize("number, scale, expected", [(2705, 2, 270500), (13215, -1, 1321.5)])
def test_measurement_scale_is_applied(number, scale, expected):
    """The Vitocal sends scale 0, but SPINE does not promise it."""
    descriptions = [{"measurementId": 3, "scopeType": "acEnergyConsumed"}]
    values = [{"measurementId": 3, "value": {"number": number, "scale": scale}}]
    assert measurement_value(descriptions, values, "acEnergyConsumed") == pytest.approx(expected)


def test_missing_ambiguous_or_abnormal_measurements_read_none():
    descriptions, values = descriptions_and_values()
    # Advertised and listed, but sent without a value: None, not 0.
    assert measurement_value(descriptions, values, "acFrequency") is None
    assert measurement_value(descriptions, [], "acPowerTotal") is None
    # Per-phase power: three descriptions share the scope, so no single answer.
    assert measurement_value(descriptions, values, "acPower") is None
    power = next(v for v in values if v["measurementId"] == 9)
    assert measurement_value(descriptions, [{**power, "valueState": "error"}], "acPowerTotal") is None


@pytest.mark.parametrize("status, expected", [
    ("active", True), ("running", True), ("inactive", False), ("finished", False),
    ("somethingNew", None), (None, None)])
def test_overrun_status_maps_to_a_bool(status, expected):
    descriptions = [{"overrunId": 4, "overrunType": "sgReadyCondition3"}]
    overruns = [{"overrunId": 4, "overrunStatus": status}]
    assert overrun_active(descriptions, overruns, "sgReadyCondition3") is expected


def test_overruns_are_matched_by_type_not_id():
    data = feature_data("HVAC")
    descriptions = data["hvacOverrunDescriptionListData"]["hvacOverrunDescriptionData"]
    overruns = [{"overrunId": 1, "overrunStatus": "active"}]    # id 1 is condition 3
    assert overrun_active(descriptions, overruns, "sgReadyCondition3") is True
    assert overrun_active(descriptions, overruns, "sgReadyCondition1") is None
    assert overrun_active(descriptions, overruns, "sgReadyCondition2") is None


# ---------- identity ----------


def test_identity_is_created_once_and_reused(tmp_path):
    first, _ = load_identity(tmp_path / "id")
    second, trust = load_identity(tmp_path / "id")
    assert first.ski == second.ski
    assert (tmp_path / "id" / "key.pem").exists()
    assert trust.peers == {}


# ---------- link state ----------


def test_waiting_for_trust_survives_the_hello_timeout(tmp_path):
    link = EebusLink(tmp_path)
    ski = link.add_peer(VITOCONNECT_SKI.upper())
    assert ski == VITOCONNECT_SKI
    link._on_state(ski, State.HELLO_WAITING_FOR_TRUST, None)
    # A remote that keeps answering "pending" lets the hello time out.
    link._on_state(ski, State.ERROR, ShipError("hello timeout"))
    assert link.status(ski).state == WAITING_FOR_TRUST
    link._on_state(ski, State.COMPLETE, None)
    # A COMPLETE callback without a live connection behind it is not trusted.
    assert link.status(ski).state == DISCONNECTED


def test_status_polled_mid_discovery_does_not_stick(tmp_path):
    """Regression (real Vitoconnect trial): polling status() between SHIP
    complete and SPINE discovery froze the peer as disconnected."""
    async def body():
        phc_identity, _ = load_identity(tmp_path)
        vitocal = simulated_vitocal(phc_identity)
        await vitocal.start()
        link = EebusLink(tmp_path, port=0, **LOCAL)
        ski = link.add_peer(vitocal.ski)
        await link.ensure_started()
        assert link.service is not None
        try:
            # Discovery replies need the loop to turn, so this sees the gap.
            await link.service.node.connect("127.0.0.1", vitocal.node.port, ski)
            seen = {link.status(ski).state}
            await eventually(lambda: link.status(ski).state == CONNECTED or None)
            assert seen <= {CONNECTING, CONNECTED}
        finally:
            await link.close()
            await vitocal.stop()

    asyncio.run(body())


def test_unknown_peer_is_not_found(tmp_path):
    assert EebusLink(tmp_path).status(VITOCONNECT_SKI).state == NOT_FOUND


# ---------- a real SHIP + SPINE connection on localhost ----------


def simulated_vitocal(phc_identity: Identity) -> EebusService:
    """A Vitoconnect stand-in serving the fixture's features, trusting PHC.

    Feature ids differ from the real device's -- deliberately harmless,
    since the link matches by description."""
    data = fixture()
    trust = TrustStore()
    trust.trust(phc_identity.ski, phc_identity.cert_pem)
    service = EebusService(
        Identity.create("vitoconnect"), brand="Viessmann", model="Heatbox2", serial="B9FE79",
        device_type=data["device_type"], entity_types=tuple(e["type"] for e in data["entities"]),
        port=0, trust=trust, **LOCAL)
    for entity, spec in zip(service.entities, data["entities"], strict=True):
        for feature_spec in spec["features"]:
            feature = entity.add_feature(feature_spec["type"], Role.SERVER)
            for function, access in feature_spec["functions"].items():
                feature.add_function(function, write=access == "rw")
            feature.data.update(copy.deepcopy(feature_spec["data"]))
    return service


async def eventually(check, timeout: float = 10.0):
    """Wait until check() returns something other than None; return it."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (result := check()) is not None:
            return result
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


async def connected_pair(tmp_path: Path, link: EebusLink | None = None):
    """Start a simulated Vitocal and a link, connect them, wait for data."""
    phc_identity, _ = load_identity(tmp_path)
    vitocal = simulated_vitocal(phc_identity)
    await vitocal.start()
    link = link or EebusLink(tmp_path, port=0, **LOCAL)
    ski = link.add_peer(vitocal.ski)
    assert await link.ensure_started()
    assert link.service is not None
    await link.service.node.connect("127.0.0.1", vitocal.node.port, ski)
    await eventually(lambda: link.measurement(ski, "acPowerTotal"))
    await eventually(lambda: link.overrun(ski, "sgReadyCondition1"))
    return vitocal, link, ski


def server_feature(service: EebusService, feature_type: str):
    """The simulated Vitocal's server feature of one type."""
    return service.entities[0].feature(feature_type, Role.SERVER)


def test_link_reads_the_heat_pump_over_ship(tmp_path):
    async def body():
        vitocal, link, ski = await connected_pair(tmp_path)
        try:
            assert link.status(ski).state == CONNECTED
            assert link.measurement(ski, "acPowerTotal") == 1321
            assert link.measurement(ski, "acEnergyConsumed") == 270500
            assert [link.overrun(ski, f"sgReadyCondition{n}") for n in (1, 3, 4)] == [False] * 3
            assert link.overrun(ski, "sgReadyCondition2") is None
            # PHC's trust in the peer, and the peer's certificate, persist.
            assert ski in json.loads((tmp_path / "trust.json").read_text())
        finally:
            await link.close()
            await vitocal.stop()

    asyncio.run(body())


def test_pushed_changes_update_the_values(tmp_path):
    async def body():
        vitocal, link, ski = await connected_pair(tmp_path)
        try:
            server_feature(vitocal, "Measurement").set_data(FN_MEASUREMENTS, {"measurementData": [
                {"measurementId": 9, "value": {"number": 1234, "scale": 0}}]})
            server_feature(vitocal, "HVAC").set_data(FN_OVERRUNS, {"hvacOverrunData": [
                {"overrunId": 1, "overrunStatus": "active"}]})
            await eventually(lambda: link.measurement(ski, "acPowerTotal") == 1234 or None)
            await eventually(lambda: link.overrun(ski, "sgReadyCondition3") or None)
        finally:
            await link.close()
            await vitocal.stop()

    asyncio.run(body())


def test_resync_rereads_values_a_notification_missed(tmp_path):
    async def body():
        vitocal, link, ski = await connected_pair(tmp_path)
        try:
            # Changed without notifying: only a re-read can see it.
            server_feature(vitocal, "Measurement").set_data(FN_MEASUREMENTS, {"measurementData": [
                {"measurementId": 9, "value": {"number": 777, "scale": 0}}]}, notify=False)
            link.resync_interval = 0
            link.resync_if_due()
            await eventually(lambda: link.measurement(ski, "acPowerTotal") == 777 or None)
        finally:
            await link.close()
            await vitocal.stop()

    asyncio.run(body())


def test_read_all_reproduces_the_dump_it_was_built_from(tmp_path):
    """--dump's output, served back by a simulated device, dumps the same."""
    async def body():
        vitocal, link, ski = await connected_pair(tmp_path)
        try:
            dump = await link.read_all(ski)
        finally:
            await link.close()
            await vitocal.stop()
        return dump

    dump = asyncio.run(body())
    expected = fixture()
    assert dump["device_type"] == expected["device_type"]
    for got, want in zip(dump["entities"], expected["entities"], strict=True):
        assert (got["entity"], got["type"]) == (want["entity"], want["type"])
        assert ({f["type"]: (f["functions"], f["data"]) for f in got["features"]}
                == {f["type"]: (f["functions"], f["data"]) for f in want["features"]})


def test_lost_connection_reads_none(tmp_path):
    async def body():
        vitocal, link, ski = await connected_pair(tmp_path)
        try:
            await vitocal.stop()
            await eventually(lambda: link.status(ski).state == DISCONNECTED or None)
            assert link.measurement(ski, "acPowerTotal") is None
            assert link.overrun(ski, "sgReadyCondition1") is None
        finally:
            await link.close()

    asyncio.run(body())


# ---------- the PHC device ----------


def build_system(tmp_path: Path, devices: str):
    """Load a system with the given device entries, identity under tmp_path."""
    config = tmp_path / "system.yaml"
    config.write_text(
        f"modules:\n  viessmann_eebus:\n    identity_dir: '{tmp_path.as_posix()}'\n"
        f"    port: 0\n    connect_grace: 30s\ndevices:\n{devices}", encoding="utf-8")
    return load_system(config)


HEATPUMP = f"  - id: heatpump\n    module: viessmann_eebus\n    ski: '{VITOCONNECT_SKI}'\n"


class FakeLink:
    """Stands in for EebusLink: a fixed status and values, no network."""

    built = 0

    def __init__(self, identity_dir, **options):
        FakeLink.built += 1
        self.identity_dir, self.options = identity_dir, options
        self.ski = "ab" * 20
        self.started_at: float | None = time.monotonic()
        self.last_error: str | None = None
        self.running = True
        self.peer = PeerStatus(state=CONNECTED)
        self.values: dict = {}
        self.peers: set[str] = set()
        self.closed = 0

    async def close(self):
        self.closed += 1

    def add_peer(self, ski):
        self.peers.add(ski)
        return ski

    async def ensure_started(self):
        return self.running

    def status(self, ski):
        return self.peer

    def resync_if_due(self):
        pass

    def measurement(self, ski, scope):
        return self.values.get(scope)

    def overrun(self, ski, overrun_type):
        return self.values.get(overrun_type)


def run_with_fake(tmp_path, configure, devices=HEATPUMP):
    """Tick a system once with a FakeLink configured by configure(link)."""
    system = build_system(tmp_path, devices)
    links = []

    def factory(identity_dir, **options):
        link = FakeLink(identity_dir, **options)
        configure(link)
        links.append(link)
        return link

    for device in system.devices.values():
        device._state.factory = factory
    scheduler = Scheduler(system.devices, heartbeat=1.0)
    try:
        scheduler.tick(now=0.0)
    finally:
        scheduler.close()
    return system.devices, links


def test_device_reads_values_with_scale(tmp_path):
    def configure(link):
        link.values = {"acPowerTotal": 1321, "acEnergyConsumed": 270500, "sgReadyCondition1": False,
                       "sgReadyCondition3": True, "sgReadyCondition4": None}

    devices, links = run_with_fake(tmp_path, configure)
    heatpump = devices["heatpump"]
    assert heatpump.get("power") == 1321
    assert heatpump.get("energy") == pytest.approx(270.5)
    assert heatpump.get("sg_ready_condition_1") is False
    assert heatpump.get("sg_ready_condition_3") is True
    assert heatpump.get("sg_ready_condition_4") is None
    assert heatpump.health.healthy
    assert links[0].options["port"] == 0
    assert links[0].identity_dir == tmp_path.as_posix()


def test_disconnected_reads_none_and_reports_why(tmp_path):
    def configure(link):
        link.peer = PeerStatus(state=DISCONNECTED, error="ConnectionResetError: reset by peer")
        link.values = {"acPowerTotal": 1321}

    devices, _ = run_with_fake(tmp_path, configure)
    heatpump = devices["heatpump"]
    assert heatpump.get("power") is None
    assert not heatpump.health.healthy
    assert "reset by peer" in heatpump.health.last_error


def test_waiting_for_trust_says_what_to_do(tmp_path):
    def configure(link):
        link.peer = PeerStatus(state=WAITING_FOR_TRUST)

    devices, _ = run_with_fake(tmp_path, configure)
    message = devices["heatpump"].health.last_error
    assert "Pylon Home Control" in message and "ab" * 20 in message


def test_not_found_is_only_a_failure_after_the_grace_period(tmp_path):
    def within(link):
        link.peer = PeerStatus(state=NOT_FOUND)

    devices, _ = run_with_fake(tmp_path, within)
    assert devices["heatpump"].health.healthy
    assert devices["heatpump"].get("power") is None

    def after(link):
        link.peer = PeerStatus(state=NOT_FOUND)
        link.started_at = time.monotonic() - 3600

    devices, _ = run_with_fake(tmp_path, after)
    assert "not found" in devices["heatpump"].health.last_error


def test_connecting_is_never_a_failure(tmp_path):
    def configure(link):
        link.peer = PeerStatus(state=CONNECTING)
        link.started_at = time.monotonic() - 3600

    devices, _ = run_with_fake(tmp_path, configure)
    assert devices["heatpump"].health.healthy
    assert devices["heatpump"].get("power") is None


def test_a_service_that_cannot_start_is_reported(tmp_path):
    def configure(link):
        link.running = False
        link.last_error = "OSError: address in use"

    devices, _ = run_with_fake(tmp_path, configure)
    assert "address in use" in devices["heatpump"].health.last_error


def test_devices_share_one_link(tmp_path):
    second = HEATPUMP.replace("heatpump", "second").replace(VITOCONNECT_SKI, "cd" * 20)
    FakeLink.built = 0
    _, links = run_with_fake(tmp_path, lambda link: None, HEATPUMP + second)
    assert FakeLink.built == 1
    assert links[0].peers == {VITOCONNECT_SKI, "cd" * 20}
    assert links[0].closed == 1  # by the Scheduler's close(), once for both devices


def test_device_through_scheduler_over_real_ship(tmp_path, caplog):
    """End to end: module.yaml endpoints, the Scheduler's own loop, real SHIP."""
    system = build_system(tmp_path, HEATPUMP)
    heatpump = system.devices["heatpump"]
    scheduler = Scheduler(system.devices, heartbeat=1.0)
    scheduler._ensure_runtime()
    loop = scheduler._loop
    link = EebusLink(tmp_path, port=0, **LOCAL)
    vitocal, link, ski = loop.run_until_complete(connected_pair(tmp_path, link))
    heatpump._ski = ski
    heatpump._state.factory = lambda *args, **kwargs: link
    try:
        scheduler.tick(now=0.0)
        assert heatpump.get("power") == 1321
        assert heatpump.get("energy") == pytest.approx(270.5)
        assert heatpump.get("sg_ready_condition_1") is False
        assert heatpump.health.healthy
        # The device's close() hook stops the link (what Scheduler.close() runs),
        # without warning about the disconnect it causes itself.
        # PHC's logging setup stops "phc" propagating, so attach caplog directly.
        link_logger = logging.getLogger("phc.devices.viessmann_eebus")
        link_logger.addHandler(caplog.handler)
        try:
            with caplog.at_level("WARNING", logger="phc.devices.viessmann_eebus"):
                loop.run_until_complete(scheduler._close_devices())
                # SHIP reports the closed connection after close() has returned.
                loop.run_until_complete(
                    eventually(lambda: link._peers[ski].state == DISCONNECTED or None))
        finally:
            link_logger.removeHandler(caplog.handler)
        assert link.service is None
        assert heatpump._state.links == {}
        assert "disconnected" not in caplog.text
    finally:
        loop.run_until_complete(link.close())
        loop.run_until_complete(vitocal.stop())
        scheduler.close()
