"""solaredge_modbus against register maps and a fake Modbus TCP inverter.

Decoding and discovery run on plain register dicts. The device runs
through load_system and a real Scheduler against a local Modbus TCP server
serving the same maps: a capture of a real SE5K with an export/import meter
(tests/fixtures/solaredge_modbus/, written by `discover --dump`), and
synthetic layouts for what that site lacks -- single phase, MMPPT,
batteries, storage model 713, a follower unit.
"""

import asyncio
import json
import logging
import socketserver
import struct
import threading
from pathlib import Path

import pytest

from phc.core.config import load_system
from phc.core.scheduler import Scheduler
from phc.devices.solaredge_modbus import sunspec

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "solaredge_modbus"


def _fixture(name: str) -> dict[int, int]:
    """A `discover --dump` file as an {address: register} map."""
    data = json.loads((FIXTURES / name).read_text(encoding="utf-8"))
    return {block["address"] + i: word
            for block in data["blocks"] for i, word in enumerate(block["registers"])}


SE5K = _fixture("se5k_meter.json")


# ------------------------------------------------------- synthetic maps

def _s16(value: int) -> int:
    """A signed value as its register word."""
    return value & 0xFFFF


def _text(text: str, count: int) -> list[int]:
    """A NUL-padded ASCII string over `count` registers."""
    data = text.encode().ljust(2 * count, b"\0")
    return [int.from_bytes(data[i:i + 2], "big") for i in range(0, 2 * count, 2)]


def _f32(value: float) -> list[int]:
    """A word-swapped float32, as SolarEdge's battery block stores it."""
    high, low = struct.unpack(">HH", struct.pack(">f", value))
    return [low, high]


def _u64(value: int) -> list[int]:
    """A word-swapped uint64."""
    return [(value >> (16 * i)) & 0xFFFF for i in range(4)]


def _common(model: str, serial: str, option: str = "") -> list[int]:
    """A common model 1: header plus 65 registers."""
    return [1, 65, *_text("SolarEdge", 16), *_text(model, 16), *_text(option, 8),
            *_text("1.0", 8), *_text(serial, 16), 1]


def _inverter(*, status: int = 4, temperature: int = 4125, energy: int = 36_200_268,
              ac_power: int = 2400) -> list[int]:
    """A single-phase inverter model 101: phases B and C not implemented."""
    block = [101, 50] + [0] * 50
    block[2:7] = [1050, 1050, 0xFFFF, 0xFFFF, _s16(-2)]
    block[7:14] = [0xFFFF, 0xFFFF, 0xFFFF, 23015, 0xFFFF, 0xFFFF, _s16(-2)]
    block[14:24] = [_s16(ac_power), 0, 5001, _s16(-2), 2450, 0, _s16(-120), 0, 9900, _s16(-2)]
    block[24:27] = [energy >> 16, energy & 0xFFFF, 0]
    block[27:33] = [650, _s16(-2), 3800, _s16(-1), 2470, 0]
    block[33:40] = [0x8000, temperature, 0x8000, 0x8000, _s16(-2), status, 0]
    return block


def _meter(power: int) -> list[int]:
    """A single-phase meter model 201; per-phase values not implemented."""
    block = [201, 105] + [0] * 105
    block[2:7] = [65, 65, 0x8000, 0x8000, _s16(-1)]
    block[7:16] = [2301, 2301, 0x8000, 0x8000, 0x8000, 0x8000, 0x8000, 0x8000, _s16(-1)]
    block[16:23] = [5000, _s16(-2), _s16(power), _s16(power), 0x8000, 0x8000, 0]
    block[38:46] = [1_234_567 >> 16, 1_234_567 & 0xFFFF, *[0xFFFF] * 6]     # exported
    block[46:54] = [7_654_321 >> 16, 7_654_321 & 0xFFFF, *[0xFFFF] * 6]     # imported
    return block


MMPPT = [160, 48] + [0] * 48
STORAGE = [713, 7, 9700, 4800, 495, 980, 0, 0, _s16(-1)]


def _sunspec(*models: list[int]) -> dict[int, int]:
    """A register map: "SunS", `models` back to back, then the end marker."""
    regs: dict[int, int] = {}
    address = sunspec.SUNSPEC_BASE
    for words in ([0x5375, 0x6E53], *models, [0xFFFF, 0]):
        regs.update(zip(range(address, address + len(words)), words, strict=True))
        address += len(words)
    return regs


def _battery(base: int, *, soe: float, energy_max: float, status: int) -> dict[int, int]:
    """A SolarEdge battery: identity block at `base`, telemetry after it."""
    identity = [*_text("SolarEdge", 16), *_text("BAT-10K1P", 16), *_text("DSP 1.1", 16),
                *_text("BAT0001", 16), 0, 0, *_f32(9700.0)]
    telemetry = [0] * 68
    telemetry[0:8] = [*_f32(5000.0), *_f32(5000.0), *_f32(7500.0), *_f32(7500.0)]
    telemetry[40:50] = [*_f32(25.5), *_f32(27.0), *_f32(403.2), *_f32(-6.2), *_f32(-2500.0)]
    telemetry[50:58] = [*_u64(1_234_000), *_u64(1_456_000)]
    telemetry[58:68] = [*_f32(energy_max), *_f32(4750.0), *_f32(98.0), *_f32(soe), status, 0]
    words = identity + telemetry
    return dict(zip(range(base, base + len(words)), words, strict=True))


SINGLE_PHASE = _sunspec(_common("SE3000H-RW000BNN4", "7E000001"), _inverter())
# Every optional block: MMPPT shifts the meters, a grid and a consumption
# meter, storage model 713, two batteries (the second one initializing).
FULL = {
    **_sunspec(_common("SE10K-RWS48BNN4", "7E000002"), _inverter(), MMPPT,
               _common("SE-MTR-1P", "M1", "Export+Import"), _meter(-1500),
               _common("SE-MTR-1P", "M2", "Consumption"), _meter(800), STORAGE),
    **_battery(0xE100, soe=50.0, energy_max=9500.0, status=3),
    **_battery(0xE200, soe=150.0, energy_max=9800.0, status=4),
}


def _reader(regs: dict[int, int]):
    """A read() over `regs` that refuses unmapped addresses, as firmware does."""
    async def read(address: int, count: int) -> list[int]:
        words = [regs.get(a) for a in range(address, address + count)]
        if None in words:
            raise sunspec.Refused(f"{count} registers at {address}")
        return words  # type: ignore[return-value]
    return read


def _read(regs, reader, index: int = 0) -> dict:
    """Discover `regs`, then run one sunspec reader on it."""
    async def run():
        read = _reader(regs)
        return await reader(read, await sunspec.discover(read), index)
    return asyncio.run(run())


# ------------------------------------------------------- decoding

def test_inverter_scale_factors_signs_and_not_implemented_values():
    values = _read(SINGLE_PHASE, sunspec.read_inverter)
    assert values["ac_current"] == 10.5
    assert values["ac_current_b"] is None                   # uint16 0xFFFF
    assert values["ac_voltage"] == values["ac_voltage_an"] == 230.15
    assert values["ac_voltage_ab"] is None
    assert values["ac_power"] == 2400.0
    assert values["ac_reactive_power"] == -120.0            # int16, negative
    assert values["ac_frequency"] == 50.01
    assert values["energy_total"] == 36200.268              # acc32, Wh -> kWh
    assert values["dc_voltage"] == 380.0
    assert values["temperature"] == 41.25
    assert values["status"] == 4 and values["problem"] is False
    assert values["model"] == "SE3000H-RW000BNN4" and values["serial_number"] == "7E000001"


@pytest.mark.parametrize("change, field", [
    ({"energy": 0}, "energy_total"),                        # acc32: not accumulated
    ({"status": 2, "temperature": 0}, "temperature"),       # asleep: heatsink reads 0
])
def test_inverter_values_that_read_unavailable(change, field):
    regs = _sunspec(_common("SE3000H", "S"), _inverter(**change))
    assert _read(regs, sunspec.read_inverter)[field] is None


def test_not_implemented_scale_factor_blanks_its_values():
    regs = dict(SINGLE_PHASE)
    regs[40069 + 6] = 0x8000                                # A_SF
    values = _read(regs, sunspec.read_inverter)
    assert values["ac_current"] is None and values["ac_power"] == 2400.0


def test_fault_status_is_a_problem():
    regs = _sunspec(_common("SE3000H", "S"), _inverter(status=7))
    assert _read(regs, sunspec.read_inverter)["problem"] is True


def test_meter_power_splits_into_import_and_export():
    importing = _read(FULL, sunspec.read_meter, 1)
    assert importing["ac_power"] == -1500.0
    assert (importing["import_power"], importing["export_power"]) == (1500.0, 0.0)
    assert importing["ac_current"] == 6.5 and importing["ac_voltage"] == 230.1
    assert importing["ac_power_b"] is None
    assert importing["energy_exported"] == 1234.567 and importing["energy_imported"] == 7654.321
    assert importing["energy_exported_a"] is None           # uint32 0xFFFFFFFF
    assert importing["role"] == "Export+Import"
    exporting = _read(FULL, sunspec.read_meter, 2)
    assert (exporting["import_power"], exporting["export_power"]) == (0.0, 800.0)


def test_battery_word_swapped_values():
    values = _read(FULL, sunspec.read_battery, 1)
    assert values["state_of_energy"] == 50.0
    assert values["dc_voltage"] == 403.2                    # float32, not 403.20001220703125
    assert values["dc_power"] == -2500.0
    assert values["energy_exported"] == 1234.0              # uint64 Wh -> kWh
    assert values["energy_imported"] == 1456.0
    assert values["energy_max"] == 9.5 and values["rated_energy"] == 9.7
    assert values["status"] == 3 and values["charging"] is True
    assert values["model"] == "BAT-10K1P"


def test_battery_garbage_while_initializing_reads_unavailable():
    values = _read(FULL, sunspec.read_battery, 2)
    assert values["state_of_energy"] is None                # 150%
    assert values["energy_max"] is None                     # above rated energy
    assert values["charging"] is False


def test_storage_model_713():
    assert _read(FULL, sunspec.read_storage)["state_of_charge"] == 49.5


# ------------------------------------------------------- discovery

def test_discovery_walks_the_chain_past_mmppt():
    topology = asyncio.run(sunspec.discover(_reader(FULL)))
    assert topology.inverter.model == 101 and topology.inverter.address == 40069
    assert topology.mmppt is not None
    # Without MMPPT the first meter sits at 40188; its 50 registers shift it.
    assert [m.address for m in topology.meters] == [40238, 40412]
    assert topology.grid_meter() == 1
    assert topology.storage is not None


def test_discovery_of_the_real_se5k():
    topology = asyncio.run(sunspec.discover(_reader(SE5K)))
    assert topology.inverter.model == 103
    assert topology.identity.model == "SE5K-RW0TEBNN4"
    assert topology.identity.serial_number == ""            # blanked by --dump
    assert [(m.model, m.address) for m in topology.meters] == [(203, 40188)]
    assert topology.meters[0].identity.option == "Export+Import"
    assert topology.mmppt is None and topology.storage is None


def test_real_se5k_without_a_battery():
    """Its battery block answers, with -FLT_MAX as the rated energy."""
    with pytest.raises(sunspec.SunSpecError, match="no battery 1"):
        _read(SE5K, sunspec.read_battery, 1)


@pytest.mark.parametrize("regs, message", [
    ({40000 + i: 0 for i in range(69)}, "not a SunSpec device"),
    (_sunspec(_common("SE-EV-SA-US-40P", "E")), "EV charger"),
    (_sunspec(_common("SE3000H", "S"), [64, 2, 0, 0]), "no SunSpec inverter model"),
])
def test_discovery_rejects(regs, message):
    with pytest.raises(sunspec.SunSpecError, match=message):
        asyncio.run(sunspec.discover(_reader(regs)))


def test_site_flows_balance():
    flows = sunspec.site_flows({"ac_power": 3000.0}, {"export_power": 1000.0, "import_power": 0.0})
    assert flows == {"production": 3000.0, "consumption": 2000.0, "self_consumption": 2000.0,
                     "feed_in": 1000.0, "purchased": 0.0}
    night = sunspec.site_flows({"ac_power": -5.0}, {"export_power": 0.0, "import_power": 400.0})
    assert night["production"] == 0.0 and night["consumption"] == 400.0


# ------------------------------------------------------- fake inverter

def _recv(sock, count: int) -> bytes | None:
    """Read exactly `count` bytes; None once the peer has closed."""
    data = b""
    while len(data) < count:
        chunk = sock.recv(count - len(data))
        if not chunk:
            return None
        data += chunk
    return data


class FakeInverter:
    """A Modbus TCP server answering read-holding-registers from maps.

    `units` maps a unit id to {address: register}. A read touching an
    unmapped address is refused with exception 2 (illegal data address),
    as SolarEdge firmware refuses absent blocks. `silent` swallows
    requests; `down` drops each connection at its next request.
    """

    def __init__(self, units: dict[int, dict[int, int]]):
        self.units = units
        self.requests: list[tuple[int, int, int]] = []
        self.connections = 0
        self.silent = False
        self.down = False
        fake = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                fake.connections += 1
                while True:
                    header = _recv(self.request, 7)
                    if header is None:
                        return
                    transaction, _, length, unit = struct.unpack(">HHHB", header)
                    function, address, count = struct.unpack(">BHH", _recv(self.request, length - 1))
                    # Dropped only once the request is read: closing on unread
                    # data sends a reset, which asyncio's Windows loop fails to
                    # clean up after (a socket left unclosed).
                    if fake.down:
                        return
                    fake.requests.append((unit, address, count))
                    if fake.silent:
                        continue
                    regs = fake.units.get(unit, {})
                    words = [regs.get(a) for a in range(address, address + count)]
                    reply = (bytes([function | 0x80, 2]) if function != 3 or None in words
                             else struct.pack(f">BB{count}H", 3, 2 * count, *words))
                    self.request.sendall(
                        struct.pack(">HHHB", transaction, 0, len(reply) + 1, unit) + reply)

        self.server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def reads(self, address: int, count: int) -> int:
        """How many requests read `count` registers at `address`."""
        return sum(1 for _, a, c in self.requests if (a, c) == (address, count))

    def close(self):
        """Stop serving and release the listening socket."""
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def inverter():
    """A fake SE5K with its meter on unit 1."""
    fake = FakeInverter({1: SE5K})
    yield fake
    fake.close()


@pytest.fixture
def run(tmp_path):
    """Load a system from devices YAML, tick it; closes everything after.

    cache_time defaults to 0s: the cache runs on the real monotonic clock,
    while ticks here only advance the Scheduler's.
    """
    started: list[tuple[Scheduler, dict]] = []

    def start(devices: str, port: int, *, ticks=(0.0,), request_timeout="1s", cache_time="0s"):
        path = tmp_path / "system.yaml"
        path.write_text(f"""
heartbeat: 1s
modules:
  solaredge_modbus:
    host: 127.0.0.1
    port: {port}
    request_timeout: {request_timeout}
    cache_time: {cache_time}
devices:
{devices}
""", encoding="utf-8")
        system = load_system(path)
        scheduler = Scheduler(system.devices)
        started.append((scheduler, system.devices))
        for now in ticks:
            scheduler.tick(now=now)
        return system.devices, scheduler

    yield start
    for scheduler, devices in started:
        state = next(iter(devices.values())).context.get("solaredge_modbus")
        for _, link in (state.links.values() if state else ()):
            link.close()
        # Closing a transport completes on the loop's next turn; the
        # Scheduler only turns it during a tick (as tests/test_zway.py does).
        scheduler._loop.run_until_complete(asyncio.sleep(0.05))
        scheduler.close()


def test_real_se5k_profiles_read_what_discover_printed(inverter, run):
    devices, _ = run("""
  - { id: inv, module: solaredge_modbus, device_profile: inverter_three_phase }
  - { id: grid, module: solaredge_modbus, device_profile: meter_three_phase }
  - { id: site, module: solaredge_modbus, device_profile: site }
""", inverter.port)
    inv, grid, site = devices["inv"], devices["grid"], devices["site"]
    assert inv.health.healthy and grid.health.healthy and site.health.healthy
    assert inv.get() == {
        "ac_power": 52.0, "ac_current": 2.23, "ac_current_a": 0.75, "ac_current_b": 0.74,
        "ac_current_c": 0.74, "ac_voltage": 237.0, "ac_voltage_an": 237.0,
        "ac_voltage_bn": 237.3, "ac_voltage_cn": 236.3, "ac_frequency": 50.01,
        "dc_power": 52.79, "dc_current": 0.07057, "dc_voltage": 748.0,
        "energy_total": 37116.2, "temperature": 43.22, "status": 4, "problem": False}
    assert inv.get_text("status") == "producing"
    assert grid.get("ac_power") == -4918.0
    assert grid.get("import_power") == 4918.0 and grid.get("export_power") == 0.0
    assert grid.get("energy_imported") == 42717.68
    assert site.get() == {"production": 52.0, "consumption": 4970.0, "self_consumption": 52.0,
                          "feed_in": 0.0, "purchased": 4918.0}


def test_siblings_due_together_share_one_connection_and_read(inverter, run):
    run("""
  - { id: inv, module: solaredge_modbus, device_profile: inverter }
  - { id: site, module: solaredge_modbus, device_profile: site }
""", inverter.port, cache_time="1s")
    assert inverter.connections == 1
    assert inverter.reads(40069, 40) == 1                   # inverter block, for both
    assert inverter.reads(sunspec.SUNSPEC_BASE, 69) == 1    # discovered once


def test_discovery_is_kept_between_polls(inverter, run):
    run("  - { id: inv, module: solaredge_modbus, device_profile: inverter }",
        inverter.port, ticks=(0.0, 5.0, 10.0))
    assert inverter.reads(40069, 40) == 3
    assert inverter.reads(sunspec.SUNSPEC_BASE, 69) == 1


def test_missing_meter_blanks_only_its_endpoints(inverter, run):
    devices, _ = run("""
  - id: mixed
    module: solaredge_modbus
    meter: 2
    endpoints:
      - { key: power, endpoint_profile: power, source: inverter, field: ac_power }
      - { key: grid, endpoint_profile: power, source: meter, field: ac_power }
""", inverter.port)
    mixed = devices["mixed"]
    assert mixed.get("power") == 52.0 and mixed.get("grid") is None
    assert not mixed.health.healthy
    assert "no meter 2 found (found: 1)" in mixed.health.last_error


def test_site_without_a_grid_meter(run):
    fake = FakeInverter({1: SINGLE_PHASE})
    try:
        devices, _ = run("  - { id: site, module: solaredge_modbus, device_profile: site }",
                         fake.port)
    finally:
        fake.close()
    assert devices["site"].get("consumption") is None
    assert "no export/import meter" in devices["site"].health.last_error


def test_lost_connection_reconnects_and_spares_other_inverters(inverter, run, monkeypatch):
    monkeypatch.setattr(sunspec, "RETRY_DELAYS", (0.0,))
    healthy = FakeInverter({1: SINGLE_PHASE})
    try:
        devices, scheduler = run(f"""
  - {{ id: inv, module: solaredge_modbus, device_profile: inverter }}
  - {{ id: other, module: solaredge_modbus, device_profile: inverter, port: {healthy.port} }}
""", inverter.port)
        inverter.down = True
        scheduler.tick(now=5.0)
        inv = devices["inv"]
        assert not inv.health.healthy and inv.get("ac_power") is None
        assert devices["other"].health.healthy and devices["other"].get("ac_power") == 2400.0

        inverter.down = False
        scheduler.tick(now=10.0)
        assert inv.health.healthy and inv.get("ac_power") == 52.0
        assert inverter.connections >= 2
        assert inverter.reads(sunspec.SUNSPEC_BASE, 69) == 2    # rediscovered
    finally:
        healthy.close()


def test_failure_holds_off_reconnecting(inverter, run):
    """Siblings, and later polls, wait instead of each paying a timeout."""
    devices, scheduler = run("""
  - { id: inv, module: solaredge_modbus, device_profile: inverter }
  - { id: site, module: solaredge_modbus, device_profile: site }
""", inverter.port)
    inverter.down = True
    scheduler.tick(now=5.0)
    scheduler.tick(now=10.0)
    assert inverter.connections == 1                        # no reconnect attempt yet
    for device in devices.values():
        assert not device.health.healthy
        assert "retrying in" in device.health.last_error


def test_silent_inverter_times_out(inverter, run):
    devices, scheduler = run("  - { id: inv, module: solaredge_modbus, device_profile: inverter }",
                             inverter.port, request_timeout="300ms")
    inverter.silent = True
    scheduler.tick(now=5.0)
    assert not devices["inv"].health.healthy
    assert "TimeoutError" in devices["inv"].health.last_error


def test_unreachable_inverter(run):
    fake = FakeInverter({})
    port = fake.port
    fake.close()                                            # nothing listens there now
    devices, _ = run("  - { id: inv, module: solaredge_modbus, device_profile: inverter }", port)
    assert not devices["inv"].health.healthy
    assert devices["inv"].get("ac_power") is None


def test_follower_unit_shares_the_leaders_connection(run):
    fake = FakeInverter({1: SE5K, 2: SINGLE_PHASE})
    try:
        devices, _ = run("""
  - { id: leader, module: solaredge_modbus, device_profile: inverter }
  - { id: follower, module: solaredge_modbus, device_profile: inverter, unit_id: 2 }
""", fake.port)
    finally:
        fake.close()
    assert devices["leader"].get("ac_power") == 52.0
    assert devices["follower"].get("ac_power") == 2400.0
    assert fake.connections == 1


def test_batteries_and_storage_through_profiles(run):
    fake = FakeInverter({1: FULL})
    try:
        devices, _ = run("""
  - { id: bat1, module: solaredge_modbus, device_profile: battery }
  - { id: bat2, module: solaredge_modbus, device_profile: battery, battery: 2 }
  - { id: bat3, module: solaredge_modbus, device_profile: battery, battery: 3 }
  - id: soc
    module: solaredge_modbus
    endpoints:
      - { key: soc, endpoint_profile: percent, source: storage, field: state_of_charge }
""", fake.port)
    finally:
        fake.close()
    assert devices["bat1"].get("state_of_energy") == 50.0
    assert devices["bat1"].get_text("charging") == "charging"
    assert devices["bat1"].get("energy_available") == 4.75
    assert devices["bat2"].get_text("status") == "discharging"
    assert devices["bat3"].get("state_of_energy") is None
    assert "no battery 3 found" in devices["bat3"].health.last_error
    assert devices["soc"].get("soc") == 49.5


def test_example_config_loads_once_host_is_filled_in(tmp_path, inverter):
    """test_examples only proves the shipped example refuses to start."""
    example = Path(__file__).resolve().parent.parent / "examples" / "solaredge_modbus_system.yaml"
    text = example.read_text(encoding="utf-8").replace(
        "host: !placeholder <inverter IP address>", f"host: 127.0.0.1\n    port: {inverter.port}")
    path = tmp_path / "system.yaml"
    path.write_text(text, encoding="utf-8")
    # load_system() reconfigures the shared "phc" logger; restore it after,
    # as test_examples' isolated_run does.
    phc_logger = logging.getLogger("phc")
    saved = (list(phc_logger.handlers), phc_logger.level, phc_logger.propagate)
    try:
        system = load_system(path)
        scheduler = Scheduler(system.devices)
        scheduler.tick(now=0.0)
        assert system.devices["pv-site"].get("purchased") == 4918.0
        for _, link in system.devices["pv-site"].context["solaredge_modbus"].links.values():
            link.close()
        scheduler._loop.run_until_complete(asyncio.sleep(0.05))
        scheduler.close()
    finally:
        phc_logger.handlers, phc_logger.level, phc_logger.propagate = saved


def test_meter_out_of_range_is_a_config_error(tmp_path):
    from phc.core.errors import ConfigError
    path = tmp_path / "system.yaml"
    path.write_text("""
devices:
  - { id: m, module: solaredge_modbus, host: 127.0.0.1, device_profile: meter, meter: 4 }
""", encoding="utf-8")
    with pytest.raises(ConfigError, match="meter must be 1, 2 or 3"):
        load_system(path)
