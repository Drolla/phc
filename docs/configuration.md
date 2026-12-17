# Configuration Reference

## Top-Level Keys

A system YAML may contain these top-level keys, and no others -- a
misspelled one is an error rather than silently ignored:

| Key | Section |
| --- | --- |
| `log` | [Logging](#logging) |
| `plugin_paths` | [Using device modules and extensions from outside PHC](#using-device-modules-and-extensions-from-outside-phc) |
| `heartbeat`, `max_workers`, `fetch_timeout` | Scheduler tick length and device I/O concurrency; see [Which Clock Each Schedule Runs On](#which-clock-each-schedule-runs-on) |
| `intervals` | Named durations for `update:`/`interval:` fields |
| `modules`, `devices` | [Modules and shared configuration](#modules-and-shared-configuration) |
| `extensions` | One page per extension under [`docs/`](.) |
| `task_specs`, `tasks` | [Tasks](#tasks) |

## Splitting Configuration Across Files

A system YAML is assembled as text before it is parsed. A line of its own
of the form

```yaml
!include <relative-path>
!include <relative-path>#<path>
```

is replaced by the lines of that file, re-indented to the column the
`!include` stands at. A file holding a mapping contributes its keys, a file
holding a list its items -- right where the line is:

```yaml
# common/zway_controller.yaml
url: ws://192.168.1.21:8083
token: "..."
```

```yaml
modules:
  zway:
    update: zwave
    !include common/zway_controller.yaml   # url/token become keys of zway

tasks:
  - tag: log_history                      # an ordinary literal task
    ...
  !include radon_tasks.yaml               # its tasks become items of this list
```

An `!include` must be a line of its own; `key: !include ...` and
`- !include ...` are errors. A trailing comment needs a space before its
`#`, since a `#` directly after the file name starts the path.

The relative path is resolved against the file the `!include` appears in,
not the root config or the current directory, so an included file can
itself use `!include`. Every included file must be valid YAML once its own
`!include` lines are expanded.

### Selecting part of a file: `#<path>`

`!include <file>#<path>` inserts only what sits under `<path>` in that
file: dotted mapping keys, with a list entry picked by its `id` (or a
task's `tag`) or by position as `[n]`.

- A mapping key inserts its *content* -- the keys or list items under it,
  not the key line itself: `#modules.zway` inserts zway's `url:`/`token:`.
- A list entry is inserted *as a list item*, `- ` included:
  `#devices.house.children.porch_light` inserts that one device.
- A single value (`#modules.zway.url`) or a flow-style `{...}`/`[...]`
  value can't fill a full line and is an error.
- Comments directly above the selected key are not part of it -- keep a
  comment meant to come along *inside* the selected block.

This lets an included file hold its content at the same path it has in the
complete configuration, which keeps each file readable as a piece of the
whole, and makes an include line name exactly where its content lands:

```yaml
# site_config.yaml -- credentials, at their real paths
modules:
  zway:
    url: ws://192.168.1.21:8083
    token: "..."
extensions:
  recovery:
    house:
      path: /var/phc/recovery.yaml
```

```yaml
# lights.yaml
devices:
  - id: lights
    children:
      - id: corridor
        module: zway
        ...
```

```yaml
modules:
  zway:
    update: zwave
    !include site_config.yaml#modules.zway

devices:
  - id: lights
    module: host
    children:
      !include lights.yaml#devices.lights.children

extensions:
  recovery:
    house:
      selectors: ["lights.*/*"]
      !include site_config.yaml#extensions.recovery.house
```

The shared device files under [`examples/devices/`](../examples/devices/)
follow this convention, each holding its devices under `devices:` and
included with `!include devices/<file>#devices`.

### Duplicate keys

The assembled text is parsed as plain YAML, so a key that appears twice in
one mapping keeps its *last* value. Place a literal key after an `!include`
line to override the included value, or before it to provide a value the
included file may replace.

### Seeing the result: `phc expand`

```bash
phc expand --config myhome.yaml --output myhome.expanded.yaml
```

writes the single YAML text a split-up config adds up to, each included
block framed by `# >>> !include ...` / `# <<< !include ...` comments, and
checks its YAML syntax (`phc validate` checks its content). Errors in
either command name the original file and line.


## Placeholder Values

A value that has to be filled in with something real before a config can
run -- a credential, another system's URL -- can be tagged
`!placeholder <example>` instead of given a literal value:

```yaml
modules:
  zway:
    url: !placeholder <URL>
    token: !placeholder <Token>
```

`load_system` checks for `!placeholder` right after parsing, before
building any device or extension, and refuses to start if it finds one
anywhere in the config -- including one pulled in through `!include` --
listing every offending field by its path (e.g.
`modules.zway.url`). This is how every example config that talks to
real hardware or a real mail server ships: safe to read and copy, but not
runnable until its placeholders are replaced with real values. Plain,
un-tagged example text (e.g. `smtp_host: "smtp.example.com"`) is just
illustrative and isn't checked -- use `!placeholder` for anything that
must not be left as-is.


## Where Relative Paths Point

Every relative path in a system YAML resolves against **that file's own
directory** — a `log:` file destination, `plugin_paths:`, and an
extension's own file parameters (`logdb`'s `csv_path`, `recovery`'s and
`timer`'s `path`).

So a config directory is self-contained: it can be moved, copied or run as
a service from any working directory and its data stays with it. Give an
absolute path if you want data somewhere else deliberately.

> **Changed:** extension paths previously resolved against the process's
> working directory, so where an installation's history and recovery files
> landed depended on where it was started from. If you have existing data,
> move it next to your config — PHC logs a warning naming both locations
> when it finds data at the old one and nothing at the new one.


## Using Device Modules and Extensions From Outside PHC

`plugin_paths:` is a list of directories holding device modules or
extensions that aren't bundled with PHC — each laid out like
[`phc/devices/`](../phc/devices/), one subdirectory per module:

```yaml
plugin_paths: ["./my_modules"]

devices:
  - id: shed
    module: acme_sensor      # from ./my_modules/acme_sensor/
```

Paths are resolved relative to this YAML file's own directory (like a
`log:` file destination), so a config that carries its private modules
alongside itself stays relocatable. A listed directory that doesn't exist
is an error rather than a silent no-op.

A module installed as part of another distribution needs nothing here at
all — it is discovered automatically if that distribution advertises it in
the `phc.devices`/`phc.extensions` entry point group. Either way,
`module:` names it exactly as it would a bundled one. See [writing a
device module](developer/writing-a-device-module.md#shipping-a-module-outside-phc).


## Endpoint Display Text: `name` vs `description`

An endpoint spec may set `name` and/or `description`. The web UI resolves a
widget's label as `name` → `description` → the endpoint's `key`, humanized
(e.g. `motion_cellar` → "Motion Cellar"; an abbreviation like `temp` is only
re-cased, not expanded, so it still reads as "Temp" rather than
"Temperature").

- `name` is the short label shown on the widget itself: one to three words,
  Title Case, no trailing punctuation (e.g. `Outside Temperature`,
  `Radon (24h avg)` — a short disambiguating qualifier like a time window or
  which sensor stays in `name`; a physical unit does not, since the value
  already shows it).
- `description` is a longer, plain-English sentence explaining what the
  endpoint measures or controls (e.g. `Outdoor air temperature measured by
  the heating system`). It's shown as the widget's `(i)` tooltip when it
  adds something `name` doesn't already say. An endpoint whose only
  reasonable label is a short phrase can set `description` alone and skip
  `name` — but a long sentence belongs in `description`, never in `name`,
  and should not stand in as the only display text if a short `name` would
  otherwise be missing.
- An endpoint can omit both, but should only do so when its `key` is
  already a self-explanatory word (e.g. `state`, `armed`) — short technical
  keys like `bit0` or `fan_level` need an explicit `name`.
- A single-endpoint device rarely needs an endpoint `name` at all. A
  graph labels its series by the device name, and a widget shows the
  endpoint label under the device's own heading, where the profile's name
  or the humanized `key` ("Switch", "State", "Battery") is enough.
  Repeating the device's name there (device "Cellar Light" with its one
  endpoint also named "Cellar Light") just shows it twice.

A graph panel builds its series labels from these same fields plus the
device name, so it needs no labels of its own; see
[Graph panels](web-ui.md) for how they're chosen.

See [`docs/developer/writing-a-device-module.md`](developer/writing-a-device-module.md) for the full
`module.yaml` endpoint schema.


## Modules and Shared Configuration

A `module.yaml` declares each parameter's `scope` (default `device`) and
`override` (default `allowed`; `required` or `none` are the other two). A
declared parameter is an ordinary top-level field, set directly on a device
entry (`scope: device`) or under that module's entry in the top-level
`modules:` section (either scope) -- there is no `params:` nesting. The
top-level `modules:` section lets several devices of one module type share
configuration instead of repeating it on every device:

```yaml
modules:
  zway:
    update: zwave                       # falls between a device's own update: and module.yaml's default
    !include common/zway_controller.yaml   # url/token, shared by every zway device

devices:
  - id: lights
    module: zway
    endpoints: [ ... ]   # no params of its own -- both come from modules.zway above
  - id: sensors_garage
    module: zway
    url: "ws://a-different-controller:8083"   # overrides just this one param
    endpoints: [ ... ]
```

Precedence for a `scope: device` param: the device's own field → the same
field set directly under `modules.<name>` → the module's own `default:`. A
param declared `override: required` (e.g. zway's `url`) can be satisfied
by either the device or the module-level value — this is what lets every
device behind one controller omit `url` entirely once it's set under
`modules.zway`. `override: none` rejects a value being set anywhere but the
module's own `default:`. `modules.<name>.update` works the same way for a
device's update interval: device `update:` → `modules.<name>.update` → the
module's own `update:` default. `update` is the one key reserved at the
`modules.<name>` level -- a module cannot declare a parameter named `update`,
or `params` (reserved even though it's no longer a device/modules key
either, since a parameter literally named `params` would be indistinguishable
from the old nested-dict spelling).

Each device is polled strictly on **its own** resolved `update:` interval,
including a device nested under a `host` (or any other parent) — nesting
groups devices in the tree and in their qualified ids, but never makes one
device's poll cadence depend on another's. A child with no interval at all
(`update: null` at every level) is therefore never auto-polled, whatever
its parent does.

A parameter declared `scope: module` (e.g. `meteoswiss`'s `data_url`/
`cache_time`) is different: it has exactly one value for every device of
that module type, settable *only* directly under `modules.<name>` — setting
it on a device is a `ConfigError`.

A module may similarly declare `endpoint_parameters:` — its own per-endpoint
protocol fields (e.g. zway's `device`/`match_case`), a list of `{name,
description}` entries mirroring `parameters:`'s device-level schema, but
with no `default`/`override`/`scope` (an endpoint has no equivalent of
`modules.<name>` to resolve against). A declared name becomes a legal
top-level key on any endpoint spec of that module, folded into
`Endpoint.params` once every profile/overlay/`{param}` step has resolved —
see [Endpoint and device profiles](profiles.md) for how that combines with
profiles. There is no `params: { ... }` nesting on a device entry or an
endpoint any more; an undeclared field anywhere on either (a typo, or a
value meant for the other one) is a `ConfigError` naming the field.

`emulated_device`'s `simulate:` is an `endpoint_parameters:` field of this
kind, worth calling out because it addresses a specific problem examples run
into: a device standing in for a read-only piece of real hardware (a motion
sensor, a battery gauge) has no writable endpoint for a task or the web UI
to hand-drive, so without `simulate:` its value would never move on its own.
`simulate:` and `writable:` are independent — an endpoint can be simulated,
writable, both, or neither:

```yaml
- id: sensor_garage
  module: emulated_device
  endpoints:
    - key: state
      writable: false
      type: bool
      values: { false: "clear", true: "motion" }
      simulate: { kind: toggle, on_probability: 0.05, auto_clear_after: 30s }
    - key: battery
      writable: false
      type: int
      min: 0
      max: 100
      default: 100
      simulate: { kind: drift, step: 1 }
```

Two kinds: `toggle` flips a bool endpoint on with `on_probability` chance
each poll, then reports it clear again after `auto_clear_after` — a motion
sensor or a momentary tag-reader event, not a switch someone leaves set.
`drift` random-walks a numeric endpoint by up to `step` each poll, clamped
to its own `min`/`max` if declared. Both start from the endpoint's own
current value (its `default:` seed, for the very first reading), so
`simulate:` needs no start value of its own.


## Logging

`log:` is a list of independently-levelled destinations:

```yaml
log:
  - dest: stdout
    levels:
      default: INFO
      scheduler: DEBUG   # per-logger override, dotted suffix of "phc.<name>"
  - dest: warn_err.log    # any dest other than stdout/stderr is a file path,
    levels:               # resolved relative to this YAML's own directory
      default: WARNING    # and appended to
```

`dest` is `stdout`, `stderr`, or any other string (a file path). Each
destination's `levels` map works like `emulated_system.yaml`'s comment
explains: `default` sets the base level for any logger that doesn't have
its own entry; every other key overrides one logger by the dotted suffix
of its `"phc.<name>"` name (`scheduler`, `tasks`, `scripting`, `logdb`,
`mail_alert`, `web_ui`, ...) — name-agnostic, so a typo'd name is silently
never matched rather than rejected. Destinations are independent: the same
logger can be `INFO` on stdout and `WARNING` in a file at the same time.
At most one destination (the first stream one) shows the scheduler's live
in-place tick countdown; a file destination never receives it. `--log-level`/
`--log-level-module` only ever affect stream destinations, so a file
destination configured to stay sparse can't be accidentally flooded from
the command line.

There is no `log_levels:` top-level key — every destination carries its own
`levels:` instead.

### Memory Usage

The `memory` logger reports PHC's memory (RSS, the RES column in `top`) at
startup: at process start, after each module or extension is imported,
after the devices are built, and after each extension instance is created.
Each line shows the total and the growth since the previous line:

```yaml
log:
  - dest: stdout
    levels:
      default: INFO
      memory: DEBUG
```

or for one run:

```
phc --config system.yaml --log-level-module memory=DEBUG
```

A library used by several modules counts toward the first one that loads
it, so the lines show where memory was added, not which module owns it.

To watch memory over time, e.g. to spot a leak, add a
[`system_monitor`](system-monitor.md) device for PHC's own process and a
task that logs it periodically:

```yaml
devices:
  - id: phc_process
    module: system_monitor
    match: { self: true }

tasks:
  - tag: log_phc_memory
    time: +1m
    repeat: 1h
    action: { kind: log, device: "phc_process.memory_used", message: "PHC memory: {text}" }
```


## Tasks

A task fires its `action:`/`actions:` when it's *due* and its `condition:`
(if any) holds. Every task needs a unique `tag:` (used by `kill_task`/
`create_task` to target it, see [scripting.md](scripting.md#reusable-task-templates))
and exactly one of `action:`/`actions:`.

### Gating: `condition:` and `time:`/`repeat:`

`condition:` and `time:`/`repeat:` are independent knobs, not mutually
exclusive -- a task may give either, both, or neither:

- Neither `condition:` nor `time:`/`repeat:` -- due every heartbeat tick,
  unconditionally.
- `condition:` only (no `time:`, no `repeat:`) -- due every tick, but only
  fires when the condition holds (e.g.
  `{ device: "house.motion.state", changed: true }` or an `expr:`, see
  [scripting.md](scripting.md#conditions)). This is how to express an
  always-armed rule, since there's no separate "permanent job" category.
- `time:` and/or `repeat:` given (with or without `condition:`) -- fires on
  the schedule described below, and only when the condition also holds at
  that moment if one is given (e.g. "check at 22:00, but only if the light
  is still on").

### `repeat:` — One-Shot, Permanent, or Repeating

`repeat:` controls what happens after a due-time task fires:

- Omitted -- **one-shot**: fires once at `time:`, then the task is removed
  from the running system.
- `0` or negative -- **permanent**: `time:` only matters for the very first
  check; after that the task is due every tick, forever (subject to
  `condition:`/`min_interval:` as usual).
- A positive duration -- **repeating**: after firing, `time:` advances by
  whole multiples of `repeat:` until it's `>= now`, so a stalled process
  catches up instead of firing a burst, then the task fires again once
  that new time is reached.

`time:` is always optional. Omitting it defaults the first due-time to
"now" (the task fires on the next heartbeat) -- except with no `repeat:`
and a `condition:` given, which has no due-time schedule at all:

| `time:` | `repeat:` | `condition:` | First due-time | Behavior |
|---|---|---|---|---|
| omitted | omitted | omitted | now | one-shot, fires next heartbeat |
| omitted | omitted | given | *(none)* | always-armed, condition-gated only |
| omitted | 0/negative | either | now | permanent, fires next heartbeat then every tick |
| omitted | positive | either | now | repeating, anchored at now |
| given | omitted | either | `time:` | one-shot, fires once |
| given | 0/negative | either | `time:` | permanent, first check at `time:` |
| given | positive | either | `time:` | repeating, anchored at `time:` |

("either" means `condition:` may or may not also be given; it just adds
the condition gate on top of the due-time behavior in that row.)

### `min_interval:` — Retrigger Cooldown

An optional `min_interval:` adds a retrigger cooldown on top of the above:
once fired, a task won't fire again until at least that long has passed,
regardless of how often its condition holds or its due-time schedule comes
up in between -- primarily useful for debouncing a `changed`/`expr`
condition, or a permanent/fast-repeating task, that would otherwise
re-fire every tick.

When a task becomes due, its gates are checked in a fixed order, each one
short-circuiting the rest: `time:`/`repeat:` due-ness first, then
`condition:`, then `min_interval:`. In particular, a false `condition:` or
a cooldown still in effect stops the check right there — the task's
actions never run, and `min_interval:`'s own retrigger timer isn't touched
by a fire that didn't happen.

### Tasks and the Heartbeat: A One-Tick Lag

Every task in a running system is checked once per heartbeat `tick`, all
against the *same* snapshot of device state -- specifically, whatever the
previous tick committed. A tick first fetches every due device, then runs
tasks, then commits the newly fetched values and computes this tick's
change events. Because tasks run *before* that commit, a `condition:
{ changed: true }` (or an `expr:` using `changed()`/`event()`) reacts to a
device's change exactly one tick after the value was actually fetched --
never on the same tick the change was observed. This is deliberate and
keeps every task's view of the world consistent within a tick, rather than
having task order affect which tasks see a change first.

### Which Clock Each Schedule Runs On

PHC measures **intervals** and **absolute times** on two different clocks,
so that a clock correction can't disturb the polling loop:

| Setting | Clock | Why |
| --- | --- | --- |
| `heartbeat:` | monotonic | A tick period is an interval, not a time of day. |
| a device's `update:` | monotonic | Ditto — "every 10 minutes" means elapsed minutes. |
| an endpoint's `history.interval` | monotonic | Ditto. |
| a task's `min_interval:` | monotonic | A cooldown is elapsed time since the last firing. |
| a task's `time:` | wall clock | It names an actual time of day (`"22:00"`, an ISO date). |
| a task's `repeat:` | wall clock | It advances an absolute `time:`, staying anchored to the clock. |

The monotonic clock only ever moves forwards, at a steady rate, regardless
of what happens to the system clock. So when NTP corrects a drifting
Raspberry Pi clock, or a daylight-saving change shifts local time by an
hour, polling simply continues: nothing stalls waiting for the wall clock
to catch back up, and nothing fires a burst of catch-up polls.

Wall-clock scheduling stays exactly that, though: a task set for `22:00`
fires at 22:00 local time, and a DST change moves it with the clock — which
is the whole point of writing a time of day rather than an interval.

The heartbeat itself is a **fixed grid**: each tick is scheduled one
heartbeat after the previous tick's *start*, not after it finishes, so a
tick that takes 200ms on a 1s heartbeat is still followed by the next tick
800ms later — the period stays 1s rather than becoming 1.2s. If a tick
overruns its heartbeat entirely, the missed grid points are skipped (with
one WARNING per overrun episode) rather than queued up and worked off in a
burst.

A tick waits for every device fetch due in it, so one slow device delays
all the others -- a Z-Wave switch polled every second included.
`fetch_timeout:` (default `5s`) caps that wait: a fetch still running then
is abandoned for this poll and counts as a failure. Raise it for a device
whose fetch normally takes longer, or set `fetch_timeout: null` to wait
indefinitely.

### Actions

Each `action:`/entry in `actions:` runs one effect against a device, the
task list, or an extension -- `set`, `toggle`, `log`, `create_task`,
`kill_task`, `script`, or an extension-provided kind (e.g.
[`mail_alert`](mail-alert.md)). See
[scripting.md](scripting.md#actions) for the full list and when to reach
for each, and [Reusable task templates](scripting.md#reusable-task-templates)
for spawning/replacing tasks at runtime via `create_task`.


## Time and Duration Strings

`update:` intervals, a task's `repeat:`/`min_interval:`, an endpoint's
`history.interval` (see [Value history & fractiles](scripting.md#value-history--fractiles)),
and window bounds (e.g. [`phc/extensions/random_light`](random-light.md)'s
`windows:`) accept a **duration** string: a plain number of seconds, or a
compact string combining fixed-length units `ms`/`s`/`m`/`h`/`D` (day)/`W`
(week), e.g. `"10s"`, `"1h30m"`, `"2D12h"`. Calendar units (`Y`/`M`) aren't
valid in a duration, since they aren't a fixed number of seconds.

A device's `update:` and an endpoint's `history.interval` also accept a
**name** looked up in the system YAML's top-level `intervals:` map, instead
of a literal duration — handy for a shared cadence used by several devices,
retunable in one place:

```yaml
intervals:
  fast: 3s
  radon: 5m

devices:
  - id: desk_lamp
    module: virtual
    update: fast          # -> 3s
    endpoints:
      - { key: temp, type: float, history: { size: 4, interval: radon } }  # -> 5m
```

A device/endpoint entry can still give a literal duration directly instead
of a name — the two are interchangeable at every place that accepts one.

A task's `time:` accepts a **time** spec instead:

- a plain integer string — a literal Unix timestamp
- `"+<compact>"` (e.g. `"+1Y2M3D4h"`) — now, shifted by the given calendar
  (`Y`, `M`) and/or fixed (`W`, `D`, `h`, `m`, `s`, `ms`) offset
- `"<compact h/m/s only>"` (e.g. `"11h59m59s"`) — today at that
  time-of-day; rolled forward to tomorrow if already in the past
- `"HH:MM[:SS]"` — today at that time-of-day, no automatic roll-forward
- an ISO 8601 date/datetime string — no automatic roll-forward

If a task also sets `repeat:` and the resulting time is already in the
past, it's advanced by whole multiples of `repeat` until it's `>= now`, so
a stalled process catches up instead of firing a burst.
