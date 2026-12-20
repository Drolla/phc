# Writing a Device Module

A new device type is a new package containing a `device.py` and a
`module.yaml`. It does **not** have to live inside PHC — see [Shipping a
module outside PHC](#shipping-a-module-outside-phc) below. Bundled
modules live in `phc/devices/<name>/`, and everything in this page applies
to all three cases equally.

A new bundled device type is a new `phc/devices/<name>/` package containing:

- `device.py` — a `Device` subclass decorated with `@register_module("<name>")`.
- `module.yaml` — its declared parameters, endpoints, and (if any endpoint
  needs a protocol field like zway's `device`) declared
  `endpoint_parameters:`.

**Start from the template.**
[`examples/device-template/`](../../examples/device-template/) is a
complete, working module written to be copied. It demonstrates everything
on this page in one place, runs with no hardware and no network, and has
its own test so it cannot quietly rot against a changed API. Copy it,
replace its two I/O methods with your protocol, and delete what your device
doesn't need — its
[README](../../examples/device-template/README.md) lists what each part is
for and when to keep it.

The rest of this page is the reference behind that template: what each
piece does, and why. For real modules at other points on the spectrum, see
[`phc/devices/virtual/`](../../phc/devices/virtual/) for the minimal shape,
[`phc/devices/meteoswiss/`](../../phc/devices/meteoswiss/) for a
network-backed one, or [`phc/devices/zway/`](../../phc/devices/zway/) for
`endpoint_parameters:`, an endpoint profile library, and a long-lived
connection shared between a module's devices.


## `device.py`

A device module's Python half is one `Device` subclass, decorated with
`@register_module("<name>")`. Its endpoints are **not** declared here —
they're built entirely from `module.yaml` (see [`module.yaml`
schema](#moduleyaml-schema) below) by the time `setup()` runs, and available
from then on as `self.endpoints` (an `{key: Endpoint}` dict) and
`self.params` (this device's resolved parameters, already merged against
`module.yaml`'s declared defaults).

```python
"""AcmeWidgetDevice: polls an AcmeWidget controller's local REST API."""

import aiohttp

from phc.core.device import Device
from phc.core.registry import register_module


@register_module("acme_widget")
class AcmeWidgetDevice(Device):
    """One AcmeWidget controller, polled over its local REST API."""

    def setup(self):
        """Read this device's resolved params."""
        self._host = self.params["host"]

    async def receive_async(self) -> dict:
        """Fetch current state -> {endpoint_key: raw_value}."""
        try:
            async with aiohttp.ClientSession() as session:
                async with session.get(f"http://{self._host}/status") as resp:
                    resp.raise_for_status()
                    payload = await resp.json()
        except (aiohttp.ClientError, TimeoutError) as exc:
            self.report_failure(f"{type(exc).__name__}: {exc}")
            return {key: None for key in self.endpoints}
        return {"power": payload["power"], "brightness": payload["brightness"]}

    async def transmit_async(self, state: dict) -> None:
        """Push a write to hardware. `state` is {endpoint_key: value}."""
        async with aiohttp.ClientSession() as session:
            await session.post(f"http://{self._host}/set", json=state)
```

- `setup()` — optional one-time init (open a connection, read `self.params`
  into instance attributes). No-op by default.
- `async close()` — optional shutdown hook, awaited once when the
  `Scheduler` closes, on the loop the device was polled on. Stop what the
  device started there (a long-lived connection, a server). Bounded by a
  timeout; an exception is logged and never blocks other devices. Devices
  sharing a resource through `self.context` are each closed, so make
  closing it idempotent. No-op by default.
- `receive()`/`transmit(state)` — the default, synchronous I/O pair. Write
  plain blocking code here (a serial port, a sync SDK); PHC bridges it onto
  a worker thread automatically. `receive()` returns
  `{endpoint_key: raw_value}`; a key not declared as an endpoint in
  `module.yaml` is silently ignored, so a typo there looks like a value
  that never arrives. `transmit(state)` receives `{endpoint_key: value}`
  for whichever writable endpoints were just written.
- `receive_async()`/`transmit_async(state)` — override these instead of
  `receive()`/`transmit()` when the I/O is genuinely async-friendly (an
  `aiohttp` client, as above). Unlike a thread-bridged blocking call, a
  native coroutine is actually cancellable on timeout. Override one pair
  or the other, not both, for the same direction.
- A read-only device implements only the receive side; a write-only or
  group/"host" device (no endpoints of its own, just children) can skip
  both and rely on the no-op base implementations.
- `self.context` — see [Sharing state between a module's
  devices](#sharing-state-between-a-modules-devices) below.

### Reporting I/O Failures

If your `receive()`/`receive_async()` lets an exception propagate, PHC
records the failure for you: the device is marked unhealthy, shown as such
in the web UI and debug portal, and `available()` goes false for its
endpoints.

Most real modules don't do that, though — they catch their own network
errors and report every endpoint as `None`, so that one unreachable
controller can't disturb the tick. From PHC's side that is
indistinguishable from a completely successful fetch, so tell it:

```python
try:
    payload = await self._get()
except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
    self.report_failure(f"{type(exc).__name__}: {exc}")
    payload = None
```

Call it where you catch the error. One fetch counts as one attempt no
matter how many times you call it, and a fetch that reports nothing counts
as a success. Every bundled network module (`zway`, `meteoswiss`,
`open_meteo`, `waveplus_bridge`) does this.

### Sharing State Between a Module's Devices

A module often needs state shared by several of its own device instances:
a connection or session, a cache, a registry that lets sibling devices
coalesce their reads into one request. Put it in `self.context`, a plain
dict shared by every device built from one system config, under a key
named for your module:

```python
def setup(self):
    state = self.context.get("mymodule")
    if state is None:
        state = self.context["mymodule"] = MyModuleState()
    self._state = state
```

`self.context` is assigned before `setup()` runs, so it is available from
there onwards. A directly-constructed `Device` (a test, a script) that
passes no context simply gets its own empty dict.

Do **not** keep this at module scope. A module-level dict is shared by
every system loaded in the process, which is the wrong lifetime: it
outlives the `System` it belongs to, leaks between two systems loaded
together, and forces tests to reach in and reset your module's internals
by hand. It is a particularly bad home for an `asyncio.Lock`, which binds
to the first event loop that contends for it and then fails against any
later one.

Every bundled module that shares state does it this way:
[`phc/devices/zway/`](../../phc/devices/zway/) shows the pattern at full
size (`_ZWayState` — the live WebSocket connections to each controller,
with their device caches and reconnect state, keyed by URL/token *and* by
event loop), while `meteoswiss`, `open_meteo` and `waveplus_bridge` each
keep just a response cache and its lock there. All of them are shared
between the devices of one system and isolated from any other.


## `module.yaml` Schema

Every endpoint should set a `name` (and usually a `description`) following
the convention in [Endpoint Display Text](../configuration.md#endpoint-display-text-name-vs-description) —
the web UI falls back to a humanized `key` otherwise, which rarely reads
well for anything but the most self-explanatory keys.

`parameters:` declares the module's device-level params: a list of `{name,
description, default, override, scope}` entries. A declared name becomes an
ordinary top-level field on a device entry (and, for a `scope: module`
param, under `modules.<name>` too) — there is no `params:` nesting.
`override` is one of `allowed` (default), `required`, or `none`; `scope` is
`device` (default) or `module` (see [Modules and shared
configuration](../configuration.md) for how a system config supplies these
values). A parameter name is checked against every reserved device/modules
entry key (and the literal name `"params"`) so it can't collide.

`endpoint_parameters:` declares the module's own per-endpoint protocol
fields (e.g. zway's `device`/`match_case`) — a list of `{name,
description}` entries, mirroring `parameters:`'s schema but with no
`default`/`override`/`scope` (an endpoint has no equivalent of
`modules.<name>` to resolve against). A declared name becomes a legal
top-level key on any endpoint spec of this module, folded into
`Endpoint.params` once every profile/overlay/`{param}` step has resolved —
read it back in `device.py` via `self.endpoints[key].params.get("name")`
(see `meteoswiss`'s `column`, above).

`endpoint_profiles`/`device_profiles` are an optional reusable-endpoint
library a module can ship: an **endpoint profile** is a full endpoint spec
(the same shape a user writes by hand) with `{param}` templates in any of
its string fields (typically a declared endpoint parameter like `address`,
but `description`/`unit`/`values` work too), and a **device profile** names
one product — optional `brand`/`type`/`product`/`description` metadata,
plus a named `endpoints:` list of `{key, endpoint_profile, ...}` entries
(typically supplying the product's addresses, which an endpoint profile
never hardcodes). A device opts in via `device_profile:` (whole device) or
an endpoint's own `endpoint_profile:` (single endpoint) — writing endpoints
out fully explicitly, with neither key anywhere, is unaffected either way.
`{param}` templating itself is not tied to profiles at all — it runs on
every endpoint of every device, whether or not a profile was used to
produce it.

`device_profiles` is mutually exclusive with a non-empty `endpoints:` on
the same module: `endpoints:` is unconditional (every device of the module
gets them, e.g. meteoswiss's six), while a `device_profiles` entry is
opt-in — mixing the two would make one of "module endpoints" or "profile
endpoints" the base and the other the overlay depending on call order,
which is not something a reader of the YAML could tell.

A system config can extend a module's profile library too, without
touching the module's own `module.yaml` — see [Endpoint and device
profiles](../profiles.md).


## Testing

Two patterns cover every bundled module's tests, and copying one means
never needing to read `phc/core/`'s own source to write them:

- **Through the real config loader** — build a system from a YAML string
  or file and drive it with a `Scheduler`, the way a reader's own config
  will load the module. This is the only way to actually confirm
  `module.yaml` parses, and the one to use when exercising `plugin_paths:`,
  `modules:`-scoped params, or multiple devices wired together. Import
  `load_system` from `phc.core.config` (not `phc.core.config.system`,
  though that also works — `phc.core.config` re-exports it as the stable
  public entry point):

  ```python
  from phc.core.config import load_system
  from phc.core.scheduler import Scheduler

  system = load_system(path_to_yaml)   # a Path, or a str path
  scheduler = Scheduler(system.devices)
  scheduler.tick(now=0.0)
  scheduler.close()
  assert system.devices["hall"].get("temperature") == 21.5
  ```

  See [`tests/test_device_template.py`](../../tests/test_device_template.py)
  for the full pattern, including a `tmp_path`-written system YAML for
  cases that need one-off device lists per test.

- **Constructing a `Device` directly** — skips config parsing and is
  quicker to write when a test only needs to drive `receive_async()`/
  `transmit_async()` against a fixed set of endpoints (e.g. testing a
  caching/failure path in isolation). Build `Endpoint` instances by hand
  and pass them to the module's `Device` subclass along with `params` and
  (if the module shares state — see above) a `context` dict:

  ```python
  from phc.core.endpoint import Endpoint
  from phc.devices.mymodule.device import MyModuleDevice

  device = MyModuleDevice(
      "hall",                                    # device id
      params={"host": "10.0.0.42"},
      endpoints=[
          Endpoint("temperature", params={"channel": "temp"}),
          Endpoint("humidity", params={"channel": "hum"}),
      ],
      update_interval=0.0,
      context=None,                               # or a shared dict
  )
  ```

  `Endpoint(key, ...)` mirrors its endpoint-level `module.yaml` fields:
  `params` carries whatever `endpoint_parameters:` your module declared
  (read back in `device.py` via `ep.params.get("name")`), and
  `readable`/`writable`/`value_type`/`unit` mirror the corresponding
  `module.yaml` keys when a test needs to assert on them directly — a
  directly-constructed `Endpoint` otherwise defaults to readable,
  untyped. See
  [`tests/test_meteoswiss.py`](../../tests/test_meteoswiss.py) for the
  full pattern, including a throwaway local `http.server` standing in for
  the real API and a shared `context` dict to test cache coalescing
  across sibling devices.

Both drive the device through a real `Scheduler` rather than mocking
`device.py` internals — see
[`.agentic_flowspace/skills/agentic-adding-a-device-module.md`](../../.agentic_flowspace/skills/agentic-adding-a-device-module.md)
for which existing test to copy for a new module.


## Shipping a Module Outside PHC

A device module is discovered by the same mechanism wherever it lives, and
a system YAML cannot tell the difference — `module: <name>` either way.
Its `module.yaml` is always read from the package its `Device` subclass was
defined in, so it travels with the code.

**As part of a distribution** — the normal way to publish a plugin.
Advertise an entry point in the `phc.devices` group (or `phc.extensions`
for an extension), where the *name* is what configs write and the *value*
is the package holding `device.py` and `module.yaml`:

```toml
[project.entry-points."phc.devices"]
acme_sensor = "acme_phc.acme_sensor"
```

Installing that distribution alongside PHC is all that is needed; there is
nothing to register and no PHC file to edit.

**As a local directory** — for a private module not worth packaging, e.g.
one belonging to a single household's config. Point `plugin_paths:` at a
directory laid out like [`phc/devices/`](../../phc/devices/), one subdirectory per module:

```yaml
plugin_paths: ["./my_modules"]

devices:
  - id: shed
    module: acme_sensor      # from ./my_modules/acme_sensor/
```

Paths are resolved relative to the system YAML's own directory, so a
config that carries its private modules alongside itself stays
relocatable. Each directory goes on `sys.path`, so its subdirectories are
imported as ordinary top-level packages — give them distinctive names.

If a plugin's own `device.py` fails to import (a missing dependency, say),
that error is raised, naming what went wrong. It is not treated as "no
such module".
