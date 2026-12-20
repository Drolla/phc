"""Command-line helper for a Vitoconnect on local EEBUS.

Shows PHC's own EEBUS identity, finds the EEBUS devices on the network,
and connects to one to show what it reports -- with PHC's identity, so a
Vitoconnect that has accepted PHC answers here too:

    python -m phc.devices.viessmann_eebus.discover identity
    python -m phc.devices.viessmann_eebus.discover discover
    python -m phc.devices.viessmann_eebus.discover features --ski <SKI>

`features --dump FILE` also saves everything read as JSON, in the shape the
tests serve back from tests/fixtures/viessmann_eebus/.

The identity directory comes from a PHC config's
`modules.viessmann_eebus.identity_dir` (--config), --identity-dir, or the
module's default. Stop PHC before `features`: both would be the same
EEBUS device, and on the same port.
"""

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

from phc.devices.viessmann_eebus.eebus_link import (
    CONNECTED,
    MODEL,
    WAITING_FOR_TRUST,
    EebusLink,
    browse,
    load_identity,
    measurement_value,
    overrun_active,
    pairing_steps,
    ship_id,
)

_PROG = "python -m phc.devices.viessmann_eebus.discover"
DEFAULT_IDENTITY_DIR = "~/.phc/viessmann_eebus"


def cmd_identity(args) -> int:
    """Print PHC's SKI and SHIP id, creating the identity if missing."""
    identity, trust = load_identity(args.identity_dir)
    print(f"Identity  {Path(args.identity_dir).expanduser()}")
    print(f"SKI       {identity.ski}")
    print(f"SHIP id   {ship_id(identity)}")
    print(f"Name      {MODEL}")
    print(f"Trusts    {', '.join(trust.peers) or 'nothing yet'}")
    return 0


def cmd_discover(args) -> int:
    """List the EEBUS devices announced on the network, and YAML for each."""
    print(f"Looking for EEBUS devices for {args.timeout:g} s ...")
    services = asyncio.run(browse(args.timeout))
    if not services:
        print("None found. Is this host on the Vitoconnect's network, with mDNS "
              "(UDP 5353) allowed?")
        return 1
    _, trust = load_identity(args.identity_dir)
    for service in services:
        print(f"\n{service.brand} {service.model} ({service.device_type})".rstrip())
        print(f"  SKI      {service.ski}")
        print(f"  SHIP id  {service.ship_id}")
        print(f"  address  {', '.join(service.addresses) or service.host}:{service.port}")
        print(f"  trusted  {'yes' if trust.is_trusted(service.ski) else 'no'}")
    print("\n# Paste under `devices:` (Viessmann devices only):")
    for number, service in enumerate(s for s in services if "viessmann" in s.brand.lower()):
        suffix = f"_{number + 1}" if number else ""
        print(f"  - id: heatpump{suffix}\n    module: viessmann_eebus\n"
              f"    name: Heat Pump\n    ski: \"{service.ski}\"")
    return 0


def cmd_features(args) -> int:
    """Connect to one device and print (and optionally dump) what it reports."""
    try:
        dump = asyncio.run(_read_features(args))
    except TimeoutError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    _print_features(dump)
    if args.dump:
        Path(args.dump).write_text(json.dumps(dump, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved to {args.dump}")
    return 0


async def _read_features(args) -> dict:
    """Connect with PHC's identity, wait for the peer, and read everything."""
    link = EebusLink(args.identity_dir, port=args.port)
    ski = link.add_peer(args.ski)
    if not await link.ensure_started():
        raise TimeoutError(f"EEBUS service did not start: {link.last_error}")
    print(f"PHC SKI {link.ski}; waiting up to {args.timeout:g} s for {ski[:8]} ...")
    deadline = time.monotonic() + args.timeout
    shown = None
    try:
        while True:
            state = link.status(ski).state
            device = link.remote(ski) if state == CONNECTED else None
            if device is not None:
                dump = await link.read_all(ski)
                # The Vitoconnect often drops the first connection right
                # after discovery (SHIP double connection): read again on the
                # one that replaced it.
                if link.remote(ski) is device:
                    return dump
                state = "reconnected, reading again"
            if state != shown:
                shown = state
                print(f"  {state}")
                if state == WAITING_FOR_TRUST:
                    print(f"  -> {pairing_steps(link.ski, link.status(ski).address)}")
            if time.monotonic() > deadline:
                raise TimeoutError(f"{ski[:8]} did not connect within {args.timeout:g} s "
                                   f"(last state: {state})")
            await asyncio.sleep(0.5)
    finally:
        await link.close()


def _print_features(dump: dict):
    """Print the entities, features and decoded values of a dump."""
    print(f"\nSPINE device {dump['device']} ({dump['device_type']})")
    for entity in dump["entities"]:
        print(f"\n[{'.'.join(map(str, entity['entity']))}] {entity['type']}")
        for feature in entity["features"]:
            functions = ", ".join(f"{fn}{'(rw)' if access == 'rw' else ''}"
                                  for fn, access in feature["functions"].items())
            print(f"  {feature['id']:>3} {feature['type']}: {functions}")
            data = feature["data"]
            if feature["type"] == "Measurement":
                _print_measurements(data)
            elif feature["type"] == "HVAC":
                _print_overruns(data)


def _items(data: dict, function: str, list_field: str) -> list[dict]:
    """A dump's list items for one function, [] if it was not read."""
    items = (data.get(function) or {}).get(list_field) or []
    return items if isinstance(items, list) else [items]


def _print_measurements(data: dict):
    """One line per measurement: scope, unit and decoded value."""
    descriptions = _items(data, "measurementDescriptionListData", "measurementDescriptionData")
    values = _items(data, "measurementListData", "measurementData")
    for desc in descriptions:
        scope = desc.get("scopeType", "?")
        value = measurement_value([desc], values, scope)
        shown = "-" if value is None else f"{value:g}"
        print(f"        measurement {desc.get('measurementId')}: {scope} "
              f"({desc.get('measurementType')}) = {shown} {desc.get('unit', '')}".rstrip())


def _print_overruns(data: dict):
    """One line per overrun: type and decoded state."""
    descriptions = _items(data, "hvacOverrunDescriptionListData", "hvacOverrunDescriptionData")
    overruns = _items(data, "hvacOverrunListData", "hvacOverrunData")
    for desc in descriptions:
        overrun_type = desc.get("overrunType", "?")
        state = overrun_active([desc], overruns, overrun_type)
        shown = {True: "active", False: "inactive", None: "-"}[state]
        print(f"        overrun {desc.get('overrunId')}: {overrun_type} = {shown}")


def identity_dir_from_config(path: str) -> str | None:
    """Read `modules.viessmann_eebus.identity_dir` out of a PHC system config.

    Through PHC's own loader, so `!include`-d files resolve."""
    import yaml

    from phc.core.config.yamlio import load_yaml
    from phc.core.errors import ConfigError

    try:
        raw = load_yaml(path) or {}
    except (yaml.YAMLError, OSError, ConfigError) as exc:
        print(f"cannot read {path}: {exc}", file=sys.stderr)
        return None
    return ((raw.get("modules") or {}).get("viessmann_eebus") or {}).get("identity_dir")


COMMANDS = {"identity": cmd_identity, "discover": cmd_discover, "features": cmd_features}


def main(argv: list[str] | None = None) -> int:
    """Parse arguments and run one command; return the exit status."""
    parser = argparse.ArgumentParser(prog=_PROG, description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=list(COMMANDS))
    parser.add_argument("--config", metavar="FILE",
                        help="PHC config to read modules.viessmann_eebus.identity_dir from")
    parser.add_argument("--identity-dir", dest="identity_dir",
                        help=f"PHC's EEBUS identity directory (default {DEFAULT_IDENTITY_DIR})")
    parser.add_argument("--ski", help="features: SKI of the device to connect to")
    parser.add_argument("--port", type=int, default=4712,
                        help="features: local EEBUS port (default 4712)")
    parser.add_argument("--timeout", type=float, default=None,
                        help="seconds to look (discover, default 30) or to wait for the "
                             "connection (features, default 120)")
    parser.add_argument("--dump", metavar="FILE", help="features: also save what was read, as JSON")
    args = parser.parse_args(argv)

    # Redirected stdout defaults to cp1252 on Windows; keep output intact.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    if args.identity_dir is None and args.config:
        args.identity_dir = identity_dir_from_config(args.config)
    args.identity_dir = args.identity_dir or DEFAULT_IDENTITY_DIR
    if args.timeout is None:
        args.timeout = 120.0 if args.command == "features" else 30.0
    if args.command == "features" and not args.ski:
        parser.error("features needs --ski (see the discover command)")
    try:
        return COMMANDS[args.command](args)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
