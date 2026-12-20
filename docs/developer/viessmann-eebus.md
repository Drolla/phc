# viessmann_eebus Internals

[`docs/viessmann-eebus.md`](../viessmann-eebus.md) is the user documentation,
including pairing. This page covers how the module works.

The module is split in two, along the same line as the
[matter module](matter.md):

- [`eebus_link.py`](../../phc/devices/viessmann_eebus/eebus_link.py) has **no
  PHC imports** and is the only file that touches
  [pyeebus](https://github.com/frane/pyeebus). It contains:
  - the EEBUS service and the trust in each peer;
  - the connection state of each peer;
  - the subscriptions;
  - decoding of SPINE data into values.
- [`device.py`](../../phc/devices/viessmann_eebus/device.py) is a thin
  `Device` adapter over it. It reads params, turns link state into
  health messages, and maps endpoints to values.

[`discover.py`](../../phc/devices/viessmann_eebus/discover.py) drives the
link alone, without PHC's scheduler.


## pyeebus

pyeebus is pinned exactly (`pyeebus==0.4.0` in `pyproject.toml`):

- it is pre-alpha, with one maintainer;
- 0.1 to 0.4 were released within four days;
- its README warns that the API may change.

Everything it is used for is in `eebus_link.py`, so an upgrade means reading
that one file against the new release. Read the
installed source rather than the README, which lags behind.

pyeebus provides:

- **SHIP:** the TLS WebSocket server on port 4712, and the mDNS announcement
  that lets the Vitoconnect find PHC to pair.
- **Reconnecting:** a dial loop for every trusted peer, with backoff from 2 s
  to 120 s, and at least 15 s after a rejection. The link adds no retry logic
  of its own.
- **SPINE:**
  - detailed discovery of the remote device;
  - a data store per remote feature (`RemoteFeature.data`), which replies and
    notifications keep current;
  - the MPC use case (monitoring of power consumption).

The link adds:

- **Trust:** the device's `ski` param is the trust decision.
  `add_peer()` calls `service.trust()`. There is no separate pairing step.
- **Peer state:** from `ShipNode.on_state`, `HELLO_WAITING_FOR_TRUST` or a
  `RemoteAbortError` means the remote has not accepted PHC yet. A remote
  that is still deciding lets the hello time out with a plain `ShipError`.
  So the waiting state only ends with a completed connection, rather than
  flipping to "disconnected" on every attempt.
- **HVAC:** pyeebus has no use case for SG-ready. On every remote entity
  added, the link subscribes to its HVAC server feature and reads the
  overrun descriptions and list.
- **Resync:** every `resync_interval`, the measurement and overrun lists are
  re-read, in case a notification was lost.


## Local Client Features

pyeebus reads a remote server feature only through a local **client** feature
of the same type. That is why HVAC reads failed until a client was added.
`_start()` adds the clients before the service starts, so they are part of
the first discovery the Vitoconnect sees:

- `MPC(cem).setup()` adds the Measurement and ElectricalConnection clients and
  announces the use case. It also handles the subscriptions and requests for
  the measurements: description list first, then the value list.
- `cem.add_feature("HVAC", Role.CLIENT)` adds the HVAC client.


## Matching by Description

Endpoints name a measurement by its `scopeType` (`acPowerTotal`) and an
overrun by its `overrunType` (`sgReadyCondition1`), never by id. Feature
numbers, measurement ids and overrun ids are assigned by the device and need
not survive a firmware update. On the tested Vitocal, power is measurement 9
of feature 11.

`measurement_value()` and `overrun_active()` are pure functions over plain
SPINE item lists. They return None unless exactly one description matches
and its value is present. The Vitocal advertises per-phase power as several
`acPower` measurements, which is exactly what that rule rejects.

Values are read raw rather than through MPC's own `power()`. MPC gates the
value on the connection's `positiveEnergyDirection`; the raw read only needs
the description, and works on plain dicts.


## One Link per Identity and Loop

`_ViessmannEebusState` (in `self.context`) keeps one link per
`(identity_dir, event loop)`. There is one link per identity because it is
one SHIP node, with one port and one announcement, however many Vitoconnects
it serves. There is one per loop because the link's asyncio objects belong to
the loop that started it. This is the same keying as matter's
`_MatterState`.

At shutdown the device's `close()` hook stops the links on its loop
(`service.stop()`), which closes the SHIP connection properly and withdraws
the mDNS announcement. The first device to close takes the links out of the
shared state, so a link shared by several devices is stopped once.
zeroconf runs on the caller's loop and starts no thread, so it does not hold
the process open.


## Tests

[`tests/test_viessmann_eebus.py`](../../tests/test_viessmann_eebus.py) runs
pyeebus on both ends over a real SHIP connection on localhost, with mDNS off
and an explicit `node.connect()`. The far end is a simulated Vitocal built
from
[`tests/fixtures/viessmann_eebus/`](../../tests/fixtures/viessmann_eebus/),
which has the same shape `discover features --dump` writes. The fixture is
a real dump of the tested Vitocal 200-A; a dump of another model can be
added alongside it as is.

Connection states that a localhost pair cannot produce, such as not found or
not accepted yet, use a fake link through a real `Scheduler`.
