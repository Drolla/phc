# Concepts

Pylon Home Control (PHC) polls and controls a tree of pluggable **devices**
(weather stations, sun position, virtual/test devices, and anything you
add), and runs **tasks** — condition- or time-driven automations — against
their state, all on a fixed-heartbeat scheduler.

- **Device** — a node in a tree that exposes zero or more **endpoints**
  (readable/writable state) and may have child devices. Devices are backed
  by a plugin **module** (e.g. `meteoswiss`, `open_meteo`, `waveplus_bridge`,
  `zway`, `sun`, `virtual`, `host`), declared in a system YAML file.
- **Module** — a device plugin: a `phc/devices/<name>/device.py` (the `Device`
  subclass) plus a `phc/devices/<name>/module.yaml` describing its parameters
  and endpoints declaratively. Modules are discovered automatically at
  startup.
- **Task** — an automation gated by a schedule (`time`/`repeat`), by a
  device endpoint changing (`condition`), by both together (e.g. "fire at
  22:00, but only if X"), or by neither (due every tick) — performing one
  or more **actions** (`set`, `toggle`, `log`, `create_task`, `kill_task`,
  `script`, ...), with an optional `min_interval` retrigger cooldown. See
  [Tasks](configuration.md#tasks) for `repeat`'s one-shot/permanent/
  repeating modes.
- **Scheduler** — drives each device's fetch on its own interval and
  evaluates tasks once per heartbeat tick, running device I/O concurrently.

See [`examples/`](../examples/) for complete system configurations, and the
`module.yaml` file in each [`phc/devices/`](../phc/devices/) subfolder for what
parameters/endpoints a given device module supports.

[`phc/extensions/`](../phc/extensions/) is the home for non-device PHC extensions
(e.g. [`phc/extensions/logdb/`](../phc/extensions/logdb/), a CSV-backed sample store,
and [`phc/extensions/random_light/`](../phc/extensions/random_light/), randomized
light control), following the same package-plus-descriptor pattern as
device modules.


## Device Health

Polling fails sometimes — a controller reboots, WiFi drops, a sensor's
battery dies. PHC never lets that stall the tick or affect other devices:
the failure is recorded against that device and everything else carries
on.

What it does *not* do is throw away the last known values, so a device
that has stopped answering keeps showing its final reading. Each device
therefore tracks whether its most recent poll succeeded, and each endpoint
tracks when it last produced an actual value. That is what
`available()`/`age()` read in a task condition (see
[scripting](scripting.md#is-this-reading-still-trustworthy)), what the
web UI marks as "not responding", what the debug portal shows in its poll
queue, and what the `phc.health` logger reports when a device starts
failing or recovers.


## Endpoint Types, Units & Text

Unless otherwise specified, an endpoint's value is untyped and passes
through unchanged. An endpoint definition may opt into:

- `type` — `int`, `float`, `bool`, or `str`. A `bool` endpoint's reading
  is coerced to an actual `True`/`False`, since hardware and web APIs
  usually report `0`/`1`; `None` (a failed or not-yet-taken reading)
  stays `None`.
- `unit` — a display unit, e.g. `"°C"`, appended when formatting a
  numeric value as text.
- `values` — a raw value → text label mapping, e.g.
  `{ false: "off", true: "on" }`.
- `min`/`max` — the valid range of a numeric endpoint (either bound may
  be left out). A reading outside it is ignored and the endpoint becomes
  `None` (N/A, like a failed read), with one warning in the log per
  streak; a write outside it follows `on_invalid`. The range is applied
  after `read_transform`, and
  [`phc/extensions/web_ui/`](../phc/extensions/web_ui/) also uses it to
  give a writable numeric endpoint a bounded slider. The same range
  covers readings and writes, so it must not be narrower than what the
  device can legitimately report. `bool` and `str` endpoints are never
  checked.
- `on_invalid` — what to do with a write outside `min`/`max`: `reject`
  (the default: raise, so the value never reaches the hardware and the
  mistake is visible rather than silently clipped), `clamp` (write the
  nearest in-range value), or `pass` (write it anyway, as before this
  check was the default). Checked before `write_transform`, since
  `min`/`max` describe the logical value you write, not the raw one the
  hardware receives. Non-numeric values and `None` are never checked.
- `format` — a Python format-spec string (e.g. `".2f"`) applied by
  `to_text()`. Defaults to `".1f"` for a `float` endpoint, since `str()` on
  a raw float otherwise shows however many digits happen to round-trip
  (e.g. `3.140000000000001`); set `format: ""` to opt back into full,
  unrounded precision. Other `type`s default to no formatting.
- `name` — an optional per-instance display label (e.g. `"Corridor Light"`),
  distinct from `description` (free-form documentation text). A UI prefers
  `name` over `description` over the endpoint's own `key` when picking a
  label. Typically left unset on a module's own endpoints/profiles (which
  don't know what a specific installation will call the thing) and set at
  the system-config level instead — see [Endpoint and device
  profiles](profiles.md).
- `read_transform`/`write_transform` — restricted-Python expressions (the
  same sandbox as a task's `expr:`, see [Conditions, scripted actions &
  sticky values](scripting.md)) that correct a raw value on the way in or
  out, e.g. a sensor's calibration offset or an inverted polarity.
  `read_transform` runs on a value just read from hardware, before it
  becomes the endpoint's stored state (`value` is the raw reading, e.g.
  `read_transform: "value - 1.5"`); `write_transform` runs on a value about
  to be written to hardware, after `set_text()`'s `from_text()` conversion
  (`value` is the logical value being written, e.g.
  `write_transform: "value + 1.5"`). Both default to unset (pass through
  unchanged); a round-trip endpoint (read and written) needs both declared
  consistently — they aren't derived from one another.
- `history` — keeps a short in-memory buffer of this endpoint's past
  numeric values, sampled on a cadence, for the `history()`/`fractile()`/
  `median()`/`average()` functions in a task's `condition`/`script`/`set`
  `expr:` — see [Value history & fractiles](scripting.md#value-history--fractiles).
  Not the same thing as [`phc/extensions/logdb`](logdb.md)'s long-term,
  disk-backed history used for graphing.
- `aggregation` — `max` (the default) or `min`: how to collapse several
  observations into one when sampling is slower than the value changes.
  `max` keeps brief pulses from being lost. Used by
  [`phc/extensions/logdb`](logdb.md), `sticky()` (see
  [Sticky values](scripting.md#sticky-values)), and
  [web UI](web-ui.md#binary-series) graphs.

Given these, `Endpoint.to_text()`/`from_text()` (and the matching
`Device.get_text()`/`set_text()`) are the standard way to format a raw
value as display text and to parse text (or a raw value/label, e.g. `1` or
`"on"`) back into the endpoint's raw value — used by the `log` action's
`{text}` placeholder and the `set` action's `value:` parameter (or its
`expr:` alternative — see [Conditions, scripted actions & sticky
values](scripting.md)).

### Two-state endpoints

Anything genuinely two-state — on/off, open/closed, armed/disarmed,
clear/triggered — should be `type: bool` with a `values` mapping:

```yaml
- key: armed
  writable: true
  type: bool
  values: { false: "disarmed", true: "armed" }
```

Declaring both is deliberate, and the two are read in opposite orders:

- The web UI picks its widget from the *type* first, so a bool endpoint
  gets a **toggle** rather than a two-item dropdown.
- `to_text()` resolves the *mapping* first, so the value still displays
  as `"armed"` rather than `"true"` — in the UI, in logs, and in a
  `{text}` placeholder.

Conditions then read as plain truth tests (`armed.state`,
`not alarm.state`) instead of comparisons against a magic `0`/`1`. Note
that `== 1`/`== 0` keep working regardless, since `True == 1` in Python.

Reserve an `int` with a `values` mapping for something with three or more
states (a fan's off/low/high, say). If the hardware's own value isn't
`0`/`1` — zWave's `switch_binary` uses `0`/`255` — keep that in a
`read_transform`/`write_transform` rather than exposing it to every task
that writes the endpoint.
