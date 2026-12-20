"""SolarEdge's SunSpec Modbus protocol: register map, decoding, discovery.

Knows nothing about PHC: device.py adapts it, discover.py reuses it, and
everything but ModbusLink runs on plain register lists through an injected
`read(address, count)` coroutine.

Sources: SolarEdge's SunSpec implementation technical note, and the
register map of `solaredged` v0.5.0, the library behind Home Assistant's
solaredge_modbus. That library needs Python 3.12, so it is ported, not
depended on.

Addresses are the ones the technical note lists (40000 = "SunS"), sent as
they are: SolarEdge's map is zero-based on the wire.
"""

import asyncio
import math
import struct
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field

from pymodbus.client import AsyncModbusTcpClient
from pymodbus.exceptions import ModbusIOException

Read = Callable[[int, int], Awaitable[list[int]]]

SUNSPEC_BASE = 40000
_SUNS = [0x5375, 0x6E53]
# Bounds the chain walk against a map that never ends it.
_MAX_MODELS = 20

INVERTER_MODELS = {101: "single phase", 102: "split phase", 103: "three phase"}
METER_MODELS = {201: "single phase", 202: "split phase", 203: "three phase wye",
                204: "three phase delta"}
MMPPT_MODEL = 160
STORAGE_MODEL = 713
# SolarEdge's own battery blocks, outside the SunSpec chain. Not 0xE300.
BATTERY_BASES = (0xE100, 0xE200, 0xE400)
# Block lengths, in registers. One Modbus read carries at most 125.
_BATTERY_IDENTITY_SPAN = 68
_BATTERY_SPAN = 68
_COMMON_SPAN = 66

INVERTER_STATUS = {1: "off", 2: "sleeping", 3: "starting", 4: "producing", 5: "throttled",
                   6: "shutting down", 7: "fault", 8: "standby"}
BATTERY_STATUS = {0: "off", 1: "standby", 2: "initializing", 3: "charging", 4: "discharging",
                  5: "fault", 6: "preserving charge", 7: "idle", 10: "power saving"}
_SLEEPING, _FAULT, _CHARGING = 2, 7, 3


class Refused(Exception):
    """The device answered with a Modbus exception, e.g. illegal address."""


class LinkDown(Exception):
    """A read skipped while the link waits to reconnect after a failure."""


class SunSpecError(Exception):
    """The device cannot serve what was asked: not SunSpec, no such meter."""


def _run(names: str, offset: int, kind: str, sf: int | None, step: int = 1) -> dict:
    """Points stored back to back from `offset`, e.g. a total and phases A-C."""
    return {name: (offset + i * step, kind, sf) for i, name in enumerate(names.split())}


# field -> (offset from the block start, type, scale-factor offset or None).
# Inverter models 101-103, integer + scale-factor variant; block start is
# the model header.
_INVERTER = {
    **_run("ac_current ac_current_a ac_current_b ac_current_c", 2, "u16", 6),
    **_run("ac_voltage_ab ac_voltage_bc ac_voltage_ca ac_voltage_an ac_voltage_bn "
           "ac_voltage_cn", 7, "u16", 13),
    "ac_power": (14, "i16", 15),
    "ac_frequency": (16, "u16", 17),
    "ac_apparent_power": (18, "i16", 19),
    "ac_reactive_power": (20, "i16", 21),
    "ac_power_factor": (22, "i16", 23),
    "energy_total": (24, "acc32", 26),
    "dc_current": (27, "u16", 28),
    "dc_voltage": (29, "u16", 30),
    "dc_power": (31, "i16", 32),
    "temperature": (34, "i16", 37),     # heatsink
    "status": (38, "u16", None),
    "vendor_status": (39, "u16", None),
}
_INVERTER_SPAN = 40

# Meter models 201-204. Energies are uint32, not SunSpec's acc32: a fresh
# meter's genuine 0 must not read as "not implemented".
_METER = {
    **_run("ac_current ac_current_a ac_current_b ac_current_c", 2, "i16", 6),
    **_run("ac_voltage ac_voltage_an ac_voltage_bn ac_voltage_cn ac_voltage_ll "
           "ac_voltage_ab ac_voltage_bc ac_voltage_ca", 7, "i16", 15),
    "ac_frequency": (16, "i16", 17),
    **_run("ac_power ac_power_a ac_power_b ac_power_c", 18, "i16", 22),
    **_run("ac_apparent_power ac_apparent_power_a ac_apparent_power_b ac_apparent_power_c",
           23, "i16", 27),
    **_run("ac_reactive_power ac_reactive_power_a ac_reactive_power_b ac_reactive_power_c",
           28, "i16", 32),
    **_run("ac_power_factor ac_power_factor_a ac_power_factor_b ac_power_factor_c",
           33, "i16", 37),
    **_run("energy_exported energy_exported_a energy_exported_b energy_exported_c",
           38, "u32", 54, step=2),
    **_run("energy_imported energy_imported_a energy_imported_b energy_imported_c",
           46, "u32", 54, step=2),
}
_METER_SPAN = 55
_METER_ENERGY = [name for name in _METER if name.startswith("energy_")]

# SolarEdge battery telemetry; block start is the battery base + 68.
# Multi-register values are word-swapped (least significant word first).
_BATTERY = {
    **_run("max_charge_power max_discharge_power max_charge_peak_power "
           "max_discharge_peak_power", 0, "f32", None, step=2),
    **_run("temperature temperature_max dc_voltage dc_current dc_power", 40, "f32", None, step=2),
    **_run("energy_exported energy_imported", 50, "u64", None, step=4),
    **_run("energy_max energy_available state_of_health state_of_energy", 58, "f32", None, step=2),
    "status": (66, "u32le", None),
}
_BATTERY_ENERGY = ("energy_exported", "energy_imported", "energy_max", "energy_available",
                   "rated_energy")

# SunSpec model 713, storage capacity of the whole DER.
_STORAGE = {"state_of_charge": (4, "u16", 8)}
_STORAGE_SPAN = 9

SITE_FIELDS = ("production", "consumption", "self_consumption", "feed_in", "purchased")
_IDENTITY_FIELDS = ("manufacturer", "model", "serial_number", "firmware")

FIELDS = {
    "inverter": frozenset((*_INVERTER, "ac_voltage", "problem", *_IDENTITY_FIELDS)),
    "meter": frozenset((*_METER, "import_power", "export_power", "role", *_IDENTITY_FIELDS)),
    "battery": frozenset((*_BATTERY, "rated_energy", "charging", *_IDENTITY_FIELDS)),
    "storage": frozenset(_STORAGE),
    "site": frozenset(SITE_FIELDS),
}


@dataclass
class Identity:
    """What a common model 1 (or a battery's own block) names its device as."""

    manufacturer: str
    model: str
    option: str             # a meter's role, e.g. "Export+Import"
    firmware: str
    serial_number: str
    serial_address: int     # where the serial is stored; discover.py blanks it

    def fields(self) -> dict:
        """The identity endpoint fields."""
        return {"manufacturer": self.manufacturer, "model": self.model,
                "serial_number": self.serial_number, "firmware": self.firmware}


@dataclass
class Block:
    """One SunSpec model found on the chain, with its device's identity."""

    model: int
    address: int            # of its model header
    identity: Identity | None


@dataclass
class Topology:
    """What one unit id serves, as discovered from its SunSpec model chain."""

    identity: Identity
    inverter: Block
    meters: list[Block] = field(default_factory=list)
    mmppt: Block | None = None
    storage: Block | None = None
    # Battery number -> (identity, rated energy in Wh), or None when absent.
    # Filled on first read: batteries are not on the chain, and probing for
    # one costs a timeout on firmware that goes silent instead of refusing.
    batteries: dict[int, tuple[Identity, float] | None] = field(default_factory=dict)

    def grid_meter(self) -> int | None:
        """Number of the first Export+Import meter (at the grid), if any."""
        for number, meter in enumerate(self.meters, start=1):
            role = meter.identity.option.lower() if meter.identity else ""
            if "export" in role and "import" in role:
                return number
        return None


# ----------------------------------------------------------------- decoding

def _int16(word: int) -> int:
    """Read a register as two's complement."""
    return word - 0x10000 if word & 0x8000 else word


def _float32(words) -> float | None:
    """Decode a word-swapped float32; NaN or infinity is "not implemented".

    Rounded to float32's 7 significant digits, so 52.3 reads as 52.3, not
    52.29999923706055.
    """
    value = struct.unpack(">f", struct.pack(">HH", words[1], words[0]))[0]
    return None if not math.isfinite(value) else float(f"{value:.7g}")


def _raw(regs: list[int], offset: int, kind: str):
    """Decode one unscaled point; None for its "not implemented" value."""
    word = regs[offset]
    if kind == "u16":
        return None if word == 0xFFFF else word
    if kind == "i16":
        return None if word == 0x8000 else _int16(word)
    if kind == "f32":
        return _float32(regs[offset:offset + 2])
    if kind == "u64":
        value = sum(regs[offset + i] << (16 * i) for i in range(4))
        return None if value == 0xFFFF_FFFF_FFFF_FFFF else value
    if kind == "u32le":
        value = word | regs[offset + 1] << 16
        return None if value == 0xFFFF_FFFF else value
    value = word << 16 | regs[offset + 1]
    if kind == "acc32":
        # SunSpec's "not accumulated" is 0; the prototype also saw all-ones.
        return None if value in (0, 0xFFFF_FFFF) else value
    return None if value == 0xFFFF_FFFF else value       # u32


def _scale(value: int, sf_word: int) -> float | None:
    """Apply a SunSpec scale factor; 0x8000 is "not implemented"."""
    if sf_word == 0x8000:
        return None
    sf = _int16(sf_word)
    # Division for a negative sf: 23015 / 100 is 230.15, 23015 * 0.01 is not.
    return value / 10 ** -sf if sf < 0 else float(value * 10 ** sf)


def _decode(regs: list[int], table: dict) -> dict:
    """Decode every point of `table`, applying its scale factor."""
    values = {}
    for name, (offset, kind, sf_offset) in table.items():
        value = _raw(regs, offset, kind)
        if value is not None and sf_offset is not None:
            value = _scale(value, regs[sf_offset])
        values[name] = value
    return values


def _string(regs: list[int], offset: int, count: int) -> str:
    """Decode a big-endian ASCII string, NUL and space padded."""
    data = b"".join(word.to_bytes(2, "big") for word in regs[offset:offset + count])
    return data.decode("ascii", errors="replace").strip("\x00 ")


def _identity(regs: list[int], address: int) -> Identity:
    """Decode common model 1; regs[0] is its header, stored at `address`."""
    return Identity(manufacturer=_string(regs, 2, 16), model=_string(regs, 18, 16),
                    option=_string(regs, 34, 8), firmware=_string(regs, 42, 8),
                    serial_number=_string(regs, 50, 16), serial_address=address + 50)


def _kwh(values: dict, names) -> None:
    """Convert the named Wh values to kWh, in place."""
    for name in names:
        if values.get(name) is not None:
            values[name] = values[name] / 1000


# ---------------------------------------------------------------- discovery

async def discover(read: Read) -> Topology:
    """Walk the SunSpec model chain to find the inverter, meters and storage.

    Each model's header gives its id and length, so the next one starts
    right after it; meters (201-204) shift on their own behind an MMPPT
    model (160), with no offsets to know. A meter's identity, including
    its role, is the common model 1 just before it.
    """
    head = await read(SUNSPEC_BASE, 69)
    if head[:2] != _SUNS or head[2] != 1:
        raise SunSpecError(f"not a SunSpec device: no 'SunS' marker at {SUNSPEC_BASE}")
    identity = last = _identity(head[2:], SUNSPEC_BASE + 2)
    inverter: Block | None = None
    mmppt: Block | None = None
    storage: Block | None = None
    meters: list[Block] = []
    address = SUNSPEC_BASE + 4 + head[3]
    for _ in range(_MAX_MODELS):
        try:
            model, length = await read(address, 2)
        except Refused:
            break
        except TimeoutError:
            # Some firmware goes silent past its last model instead of
            # ending the chain with 0xFFFF.
            if inverter is None:
                raise
            break
        if model in (0, 0xFFFF):
            break
        if model == 1:
            last = _identity(await read(address, _COMMON_SPAN), address)
        elif model in INVERTER_MODELS and inverter is None:
            inverter = Block(model, address, last)
        elif model in METER_MODELS:
            meters.append(Block(model, address, last))
        elif model == MMPPT_MODEL:
            mmppt = Block(model, address, None)
        elif model == STORAGE_MODEL:
            storage = Block(model, address, None)
        address += 2 + length
    if inverter is None:
        if identity.model.upper().startswith("SE-EV-SA"):
            raise SunSpecError(f"{identity.model} is an EV charger, which reports no "
                               f"measurements over Modbus")
        raise SunSpecError(f"no SunSpec inverter model (101-103) on {identity.manufacturer} "
                           f"{identity.model}")
    return Topology(identity, inverter, meters, mmppt, storage)


# ------------------------------------------------------------------ readers

async def read_inverter(read: Read, topology: Topology, index: int = 0) -> dict:
    """Read the inverter's measurements (one request). `index` is unused."""
    values = _decode(await read(topology.inverter.address, _INVERTER_SPAN), _INVERTER)
    status = values["status"]
    # A sleeping inverter reports its heatsink at 0 rather than not at all.
    if status == _SLEEPING and values["temperature"] == 0:
        values["temperature"] = None
    values["ac_voltage"] = values["ac_voltage_an"]
    values["problem"] = None if status is None else status == _FAULT
    _kwh(values, ["energy_total"])
    return {**values, **topology.identity.fields()}


async def read_meter(read: Read, topology: Topology, index: int) -> dict:
    """Read meter `index` (1-based; one request).

    Positive power flows to the grid: SolarEdge's sign convention for a
    meter at the grid connection, which export_power/import_power split.
    """
    if not 1 <= index <= len(topology.meters):
        raise SunSpecError(f"no meter {index} found (found: {len(topology.meters)})")
    meter = topology.meters[index - 1]
    values = _decode(await read(meter.address, _METER_SPAN), _METER)
    power = values["ac_power"]
    values["export_power"] = None if power is None else max(power, 0.0)
    values["import_power"] = None if power is None else max(-power, 0.0)
    _kwh(values, _METER_ENERGY)
    if meter.identity is not None:
        values.update(meter.identity.fields(), role=meter.identity.option)
    return values


async def read_battery(read: Read, topology: Topology, index: int) -> dict:
    """Read battery `index` (1-based; one request, two the first time)."""
    base = BATTERY_BASES[index - 1]
    if index not in topology.batteries:
        topology.batteries[index] = await _battery_identity(read, base)
    known = topology.batteries[index]
    if known is None:
        raise SunSpecError(f"no battery {index} found")
    identity, rated = known
    values = _decode(await read(base + _BATTERY_IDENTITY_SPAN, _BATTERY_SPAN), _BATTERY)
    # An initializing battery reports percentages outside 0-100: garbage.
    for name in ("state_of_energy", "state_of_health"):
        if values[name] is not None and not 0 <= values[name] <= 100:
            values[name] = None
    if values["energy_max"] is not None and values["energy_max"] > rated:
        values["energy_max"] = None
    values["rated_energy"] = rated
    values["charging"] = None if values["status"] is None else values["status"] == _CHARGING
    _kwh(values, _BATTERY_ENERGY)
    return {**values, **identity.fields()}


async def _battery_identity(read: Read, base: int) -> tuple[Identity, float] | None:
    """Read a battery's identity block; None when no battery answers there.

    Present means a positive rated energy. A refusal or a timeout is
    absence: firmware without a battery may go silent instead of refusing.
    """
    try:
        regs = await read(base, _BATTERY_IDENTITY_SPAN)
    except (Refused, TimeoutError):
        return None
    rated = _float32(regs[66:68])
    if rated is None or rated <= 0:
        return None
    return (Identity(manufacturer=_string(regs, 0, 16), model=_string(regs, 16, 16), option="",
                     firmware=_string(regs, 32, 16), serial_number=_string(regs, 48, 16),
                     serial_address=base + 48), rated)


async def read_storage(read: Read, topology: Topology, index: int = 0) -> dict:
    """Read SunSpec storage model 713 (one request). `index` is unused.

    The whole DER's state of charge, for inverters (Home Hub) whose
    battery block is not reachable over Modbus.
    """
    if topology.storage is None:
        raise SunSpecError("no SunSpec storage model (713) found")
    return _decode(await read(topology.storage.address, _STORAGE_SPAN), _STORAGE)


READERS: dict[str, Callable[[Read, Topology, int], Awaitable[dict]]] = {
    "inverter": read_inverter,
    "meter": read_meter,
    "battery": read_battery,
    "storage": read_storage,
}


def site_flows(inverter: dict, meter: dict) -> dict:
    """Derive site power flows from the inverter and the grid meter.

    production + purchased = consumption + feed_in, on the AC side: with a
    DC-coupled battery, production includes what the battery discharges.
    Clamped at 0, as readings taken moments apart can dip below.
    """
    production = inverter.get("ac_power")
    production = None if production is None else max(production, 0.0)
    feed_in, purchased = meter.get("export_power"), meter.get("import_power")
    flows = dict.fromkeys(SITE_FIELDS)
    flows.update(production=production, feed_in=feed_in, purchased=purchased)
    if production is not None and feed_in is not None:
        flows["self_consumption"] = max(production - feed_in, 0.0)
        if purchased is not None:
            flows["consumption"] = max(production + purchased - feed_in, 0.0)
    return flows


# --------------------------------------------------------------- connection

# Seconds to wait before reconnecting after a failure; the last repeats.
RETRY_DELAYS = (5.0, 10.0, 30.0, 60.0)


class ModbusLink:
    """One Modbus TCP connection, shared by every unit id behind an address.

    pymodbus' own reconnect is off: after close(), the next read connects
    again, so the caller decides when to give up on a socket.

    After failed() the caller's check() raises LinkDown until a growing
    delay has passed. Each attempt on a dead inverter costs a timeout, and
    PHC's tick waits for its slowest fetch: without the delay every device
    of the inverter would pay one per poll, and stall all of PHC with it.
    """

    def __init__(self, host: str, port: int, timeout: float):
        """Prepare the client; nothing connects until the first read."""
        self.address = f"{host}:{port}"
        self._client = AsyncModbusTcpClient(host, port=port, timeout=timeout, retries=0,
                                            reconnect_delay=0)
        # The inverter answers one request at a time.
        self.lock = asyncio.Lock()
        self._failures = 0
        self._retry_at = 0.0
        self._last_error = ""

    def check(self) -> None:
        """Raise LinkDown while waiting to reconnect after a failure."""
        wait = self._retry_at - time.monotonic()
        if wait > 0:
            raise LinkDown(f"{self._last_error} (retrying in {wait:.0f}s)")

    def failed(self, error: str) -> None:
        """Drop the connection and hold off reconnecting, longer each time."""
        self.close()
        self._last_error = error
        self._retry_at = time.monotonic() + RETRY_DELAYS[min(self._failures, len(RETRY_DELAYS) - 1)]
        self._failures += 1

    def succeeded(self) -> None:
        """Reset the delay once the inverter answers again."""
        self._failures = 0
        self._retry_at = 0.0

    async def read(self, unit: int, address: int, count: int) -> list[int]:
        """Read `count` holding registers of `unit` from `address`."""
        if not self._client.connected and not await self._client.connect():
            raise ConnectionError(f"cannot connect to {self.address}")
        try:
            response = await self._client.read_holding_registers(address, count=count,
                                                                 device_id=unit)
        except ModbusIOException as exc:
            # The request is abandoned: a late answer must not meet the
            # next request on this socket.
            self.close()
            raise TimeoutError(f"no answer from {self.address} unit {unit} reading "
                               f"{count} registers at {address}") from exc
        if response.isError():
            raise Refused(f"{count} registers at {address}: Modbus exception "
                          f"{getattr(response, 'exception_code', '?')}")
        if len(response.registers) != count:
            raise Refused(f"{count} registers at {address}: got {len(response.registers)}")
        return list(response.registers)

    def close(self) -> None:
        """Drop the connection; the next read opens a new one."""
        self._client.close()
