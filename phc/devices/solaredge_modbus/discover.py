"""Command-line probe of a SolarEdge inverter over SunSpec Modbus TCP.

Shows what one inverter reports -- identity, type, meters, batteries and
every field -- and prints `devices:` entries to paste into a PHC config:

    python -m phc.devices.solaredge_modbus.discover --host 192.168.1.101

--dump FILE also saves every register read, serial numbers blanked, as a
JSON log whose first line says what it is; tests serve such logs back.

The inverter accepts few Modbus TCP connections at a time: if this cannot
connect, stop other Modbus clients first.
"""

import argparse
import asyncio
import json
import sys
from datetime import date
from pathlib import Path

from pymodbus.exceptions import ModbusException

from phc.devices.solaredge_modbus import sunspec

_MODULE = "solaredge_modbus"


def main(argv: list[str] | None = None) -> int:
    """Parse arguments, probe the inverter, print the result; exit status."""
    parser = argparse.ArgumentParser(
        prog=f"python -m phc.devices.{_MODULE}.discover",
        description="Show what a SolarEdge inverter reports over SunSpec Modbus TCP.")
    parser.add_argument("--host", required=True, help="inverter IP address or host name")
    parser.add_argument("--port", type=int, default=1502, help="Modbus TCP port (default 1502)")
    parser.add_argument("--unit-id", type=int, default=1, help="Modbus device id (default 1)")
    parser.add_argument("--timeout", type=float, default=3.0,
                        help="seconds to wait for each answer (default 3)")
    parser.add_argument("--dump", metavar="FILE", help="also save the registers read, as JSON")
    args = parser.parse_args(argv)
    try:
        topology, readings, registers = asyncio.run(_probe(args))
    except (sunspec.SunSpecError, sunspec.Refused, ModbusException, TimeoutError, OSError) as exc:
        print(f"error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    _print(args, topology, readings)
    if args.dump:
        _dump(Path(args.dump), args.unit_id, topology, registers)
        print(f"\nRegisters saved to {args.dump}")
    return 0


async def _probe(args) -> tuple[sunspec.Topology, dict, dict[int, int]]:
    """Discover the inverter and read every block it has, recording registers."""
    link = sunspec.ModbusLink(args.host, args.port, args.timeout)
    registers: dict[int, int] = {}

    async def read(address: int, count: int) -> list[int]:
        """Read through the link, keeping every register for --dump."""
        words = await link.read(args.unit_id, address, count)
        registers.update(zip(range(address, address + count), words, strict=True))
        return words

    try:
        topology = await sunspec.discover(read)
        readings = {("inverter", 0): await sunspec.read_inverter(read, topology)}
        for number in range(1, len(topology.meters) + 1):
            readings[("meter", number)] = await sunspec.read_meter(read, topology, number)
        # Batteries are numbered without gaps; stop at the first missing one
        # rather than wait out a timeout per number.
        for number in range(1, len(sunspec.BATTERY_BASES) + 1):
            try:
                readings[("battery", number)] = await sunspec.read_battery(read, topology, number)
            except sunspec.SunSpecError:
                break
        if topology.storage is not None:
            readings[("storage", 0)] = await sunspec.read_storage(read, topology)
    finally:
        link.close()
    return topology, readings, registers


def _print(args, topology: sunspec.Topology, readings: dict) -> None:
    """Print the topology, every reading and a devices: block to paste."""
    ident, inverter = topology.identity, topology.inverter
    print(f"{ident.manufacturer} {ident.model} at {args.host}:{args.port}, unit {args.unit_id}")
    print(f"  firmware {ident.firmware}, serial {ident.serial_number}")
    print(f"  inverter: SunSpec model {inverter.model} "
          f"({sunspec.INVERTER_MODELS[inverter.model]}) at {inverter.address}")
    if topology.mmppt is not None:
        print(f"  MMPPT: SunSpec model {sunspec.MMPPT_MODEL} at {topology.mmppt.address}")
    for number, meter in enumerate(topology.meters, start=1):
        mid = meter.identity
        role = mid.option if mid else "?"
        print(f"  meter {number}: SunSpec model {meter.model} ({sunspec.METER_MODELS[meter.model]})"
              f" at {meter.address}, role {role!r}"
              + (f", {mid.manufacturer} {mid.model}, serial {mid.serial_number}" if mid else ""))
    for number, known in sorted(topology.batteries.items()):
        if known is not None:
            bid, rated = known
            print(f"  battery {number}: {bid.manufacturer} {bid.model}, serial "
                  f"{bid.serial_number}, rated {rated / 1000:g} kWh")
    if topology.storage is not None:
        print(f"  storage: SunSpec model {sunspec.STORAGE_MODEL} at {topology.storage.address}")
    if not topology.meters and not any(topology.batteries.values()):
        print("  no meters or batteries found")

    for (source, number), values in readings.items():
        print(f"\n{source}{f' {number}' if number else ''}:")
        for name in sorted(values):
            print(f"  {name:28} {values[name]!r}")

    print(f"\nPaste into your config:\n\nmodules:\n  {_MODULE}:\n    host: {args.host}")
    if args.port != 1502:
        print(f"    port: {args.port}")
    unit = f", unit_id: {args.unit_id}" if args.unit_id != 1 else ""
    print("devices:")
    phases = "_three_phase" if inverter.model == 103 else ""
    print(f"  - {{ id: pv-inverter, module: {_MODULE}, device_profile: inverter{phases}{unit} }}")
    for number, meter in enumerate(topology.meters, start=1):
        phases = "_three_phase" if meter.model in (203, 204) else ""
        print(f"  - {{ id: pv-meter-{number}, module: {_MODULE}, "
              f"device_profile: meter{phases}, meter: {number}{unit} }}")
    if topology.grid_meter() is not None:
        print(f"  - {{ id: pv-site, module: {_MODULE}, device_profile: site{unit} }}")
    for number, known in sorted(topology.batteries.items()):
        if known is not None:
            print(f"  - {{ id: pv-battery-{number}, module: {_MODULE}, "
                  f"device_profile: battery, battery: {number}{unit} }}")


def _dump(path: Path, unit_id: int, topology: sunspec.Topology, registers: dict[int, int]) -> None:
    """Write the registers read as contiguous blocks, serial numbers zeroed."""
    identities = [topology.identity, *(m.identity for m in topology.meters if m.identity),
                  *(known[0] for known in topology.batteries.values() if known)]
    for identity in identities:
        for address in range(identity.serial_address, identity.serial_address + 16):
            if address in registers:
                registers[address] = 0
    blocks: list[tuple[int, list[int]]] = []
    for address in sorted(registers):
        if blocks and address == blocks[-1][0] + len(blocks[-1][1]):
            blocks[-1][1].append(registers[address])
        else:
            blocks.append((address, [registers[address]]))
    identity = topology.identity
    description = (f"Modbus register log of a SolarEdge {identity.model} (firmware "
                   f"{identity.firmware}), recorded {date.today()} by "
                   f"phc.devices.solaredge_modbus.discover --dump; serial numbers zeroed.")
    lines = ",\n".join(f'  {{"address": {address}, "registers": {json.dumps(words)}}}'
                       for address, words in blocks)
    path.write_text(f'{{"description": {json.dumps(description)},\n'
                    f' "unit_id": {unit_id}, "blocks": [\n{lines}\n]}}\n', encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
