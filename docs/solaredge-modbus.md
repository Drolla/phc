# SolarEdge Local Integration (Modbus TCP)

[`phc/devices/solaredge_modbus/`](../phc/devices/solaredge_modbus/) reads a
SolarEdge inverter, its meters and its batteries over the local network
through SunSpec Modbus TCP, every 5 seconds. It needs no SolarEdge account and
uses no API credits.

```yaml
modules:
  solaredge_modbus:
    host: 192.168.1.101

devices:
  - { id: pv-inverter, module: solaredge_modbus, device_profile: inverter_three_phase }
  - { id: pv-meter,    module: solaredge_modbus, device_profile: meter_three_phase }
  - { id: pv-site,     module: solaredge_modbus, device_profile: site }
```

A runnable example is in
[`examples/solaredge_modbus_system.yaml`](../examples/solaredge_modbus_system.yaml).
For energy per day, month and year, which the inverter does not keep, use the
cloud module [`solaredge`](solaredge.md). Both can run side by side.


## Enable Modbus TCP

On inverters set up with SetApp, Modbus TCP is off until you enable it:

1. Move the inverter's switch to **P** and join the inverter's Wi-Fi access
   point.
2. Open `http://172.16.0.1`.
3. Enable **Modbus TCP** under **Site Communication**.

PHC's defaults are port **1502** and device ID **1**. The SE4000-ER-01-NED
and SE3000H-RW000NNN2 use port **502**.

- Give the inverter a fixed IP address with a DHCP reservation in your
  router.
- Connect it by Ethernet if you can: SolarEdge may drop Modbus over Wi-Fi in
  a future firmware.
- **The inverter accepts only a few connections at once, often one.** If PHC
  reports `cannot connect`, stop any other Modbus client, such as a test
  script, Home Assistant or a second PHC. All PHC devices of one inverter
  share a single connection.


## Discover

The discover command lists the inverter, its meters and its batteries with
every value they report. It ends with a `devices:` block to paste into your
config:

```text
python -m phc.devices.solaredge_modbus.discover --host 192.168.1.101
```

On a [Raspberry Pi service install](raspberry-pi-install.md), stop PHC first,
since it holds the connection. Then run:

```text
cd /opt/phc
.venv/bin/python -m phc.devices.solaredge_modbus.discover --host 192.168.1.101
```

Options:

- `--port`, `--unit-id`
- `--timeout`: seconds to wait for each answer.
- `--dump FILE`: saves every register read as a JSON log, with serial numbers
  blanked. Attach it when you report a problem with an untested model.


## Profiles and Parameters

| Profile | Endpoints |
|---|---|
| `inverter` | `ac_power`, `ac_current`, `ac_voltage`, `ac_frequency`, `dc_power`, `dc_current`, `dc_voltage`, `energy_total` (kWh), `temperature`, `status`, `problem` |
| `inverter_three_phase` | the `inverter` endpoints, plus `ac_current_a`/`_b`/`_c` and `ac_voltage_an`/`_bn`/`_cn` |
| `meter` | `ac_power`, `export_power`, `import_power`, `energy_exported`, `energy_imported` (kWh), `ac_current`, `ac_voltage`, `ac_frequency` |
| `meter_three_phase` | the `meter` endpoints, plus `ac_power_a`/`_b`/`_c`, `ac_current_a`/`_b`/`_c` and `ac_voltage_an`/`_bn`/`_cn` |
| `battery` | `state_of_energy`, `dc_power`, `charging`, `status`, `energy_available`, `energy_imported`, `energy_exported` (kWh), `state_of_health`, `dc_voltage`, `dc_current`, `temperature` |
| `site` | `production`, `consumption`, `self_consumption`, `feed_in`, `purchased` (W) |

Set each parameter once under `modules: solaredge_modbus:` or on a single
device:

| Parameter | Default | Meaning |
|---|---|---|
| `host` | required | the inverter's IP address or host name |
| `port` | 1502 | Modbus TCP port |
| `unit_id` | 1 | Modbus device ID, for reading a follower inverter |
| `meter` | 1 | which meter (1–3) the device reads |
| `battery` | 1 | which battery (1–3) the device reads |
| `request_timeout` | 3s | how long to wait for one answer |
| `cache_time` | 1s | how long devices of one inverter share a reading |

To poll a device at a rate other than every 5 seconds, set its `update:`.

An inverter with its own IP address is a separate `host`. Follower inverters
connected to a leader over RS485 are read through the leader's connection,
one device each with its own `unit_id`.


## Other Fields

Every endpoint has a `source` and a `field`. To read a field that no profile
includes, add it to a device as an endpoint:

```yaml
devices:
  - id: pv-inverter
    module: solaredge_modbus
    device_profile: inverter_three_phase
    endpoints:
      - { key: ac_voltage_ab, endpoint_profile: voltage, name: AC Voltage A-B,
          source: inverter, field: ac_voltage_ab }
```

Endpoint profiles: `power` (W), `apparent_power` (VA), `reactive_power` (var),
`power_factor` (%), `current` (A), `voltage` (V), `frequency` (Hz), `energy`
(kWh), `temperature` (°C), `percent`, `inverter_status`, `battery_status`,
`flag` (true/false), `code` (a number) and `text`.

| Source | Fields |
|---|---|
| `inverter` | `ac_power`, `ac_current` and `_a`/`_b`/`_c`, `ac_voltage` (phase A to neutral), `ac_voltage_an`/`_bn`/`_cn`/`_ab`/`_bc`/`_ca`, `ac_frequency`, `ac_apparent_power`, `ac_reactive_power`, `ac_power_factor`, `energy_total`, `dc_power`, `dc_current`, `dc_voltage`, `temperature` (heatsink), `status`, `vendor_status` (SolarEdge's own code), `problem` (status is fault) |
| `meter` | `ac_power` (positive exporting, negative importing), `export_power` and `import_power` (that power split into two values, each 0 or more), `ac_current`, `ac_voltage` (average phase to neutral), `ac_voltage_ll` (average phase to phase), `ac_voltage_an`/`_bn`/`_cn`/`_ab`/`_bc`/`_ca`, `ac_frequency`, `ac_apparent_power`, `ac_reactive_power`, `ac_power_factor`, `energy_exported`, `energy_imported`, `role` (e.g. `Export+Import`). Power, current, apparent power, reactive power, power factor and energy are also available per phase as `_a`/`_b`/`_c`. |
| `battery` | `state_of_energy`, `state_of_health`, `dc_power`, `dc_current`, `dc_voltage`, `energy_available`, `energy_max`, `rated_energy`, `energy_imported` (charged), `energy_exported` (discharged), `temperature` (average), `temperature_max`, `max_charge_power`, `max_discharge_power`, `max_charge_peak_power`, `max_discharge_peak_power`, `status`, `charging` |
| `storage` | `state_of_charge`, the inverter's own figure, for models whose battery block cannot be read over Modbus, such as some Home Hubs |

Inverters, meters and batteries also report the text fields `manufacturer`,
`model`, `serial_number` and `firmware`.


## Site Power Flows

The `site` profile works out the power flows from the inverter and the grid
meter. The grid meter is the first meter whose role is `Export+Import`.

- `production`: the inverter's AC output. With a DC-coupled battery, this
  includes what the battery discharges.
- `feed_in` and `purchased`: power to and from the grid.
- `consumption` = production + purchased − feed_in.
- `self_consumption` = production − feed_in.

These are the same keys as in the cloud module's `live` profile. Without an
`Export+Import` meter, the `site` endpoints read N/A and the device reports
why.


## N/A Values and Failures

These values read N/A instead of a made-up number:
- values the inverter does not implement, such as phases B and C on a
  single-phase inverter;
- the heatsink temperature while the inverter sleeps at night;
- battery percentages outside 0–100.

If a device asks for something the inverter lacks, such as `meter: 2` with
one meter attached, only those endpoints read N/A. The error names what PHC
found.

When the inverter does not answer, its devices read N/A and show as unhealthy
in the web UI and debug portal. PHC reconnects after 5 s, 10 s and 30 s, then
once a minute, and other devices keep polling meanwhile. PHC looks for meters
and storage again every 15 minutes, so a meter added later appears without a
restart.


## Compatibility

This module follows Home Assistant's
[SolarEdge Modbus integration](https://www.home-assistant.io/integrations/solaredge_modbus/)
and ports its register map. PHC finds devices by SunSpec model number, not by
model name, so any SolarEdge inverter with Modbus TCP should work.

| Hardware | Status |
|---|---|
| SE5K-RW0TEBNN4 (firmware 0004.0012.0028), three-phase, with an SE-MTR-3Y-400V-A meter | tested |
| SE3800, SE4K, SE5000H, SE8000H, SE10K, SE10000H, SE15K, SE17K; SE4000-ER-01-NED and SE3000H-RW000NNN2 on port 502 | expected to work (listed by Home Assistant), not tested |
| Single-phase inverters, meters 2 and 3, multi-MPPT inverters, batteries, storage, follower inverters | tested against simulated registers only |
| EV chargers (SE-EV-SA…) | not supported: they report no measurements |

Differences from Home Assistant:

- **Read-only.** None of Home Assistant's settings are available, such as
  export limit, storage control, backup reserve or power limit.
- No `on_grid` value.
- No RS485 (Modbus RTU) connection.
- No network discovery and no automatically created devices. The discover
  command prints the configuration instead.
- Energy is in kWh, where Home Assistant uses Wh.
- PHC polls every 5 s; Home Assistant polls every 10 s.
- Neither reads per-optimizer or per-panel data, because Modbus does not
  provide it.


## Security

Modbus TCP has no password: anything on your network can read the inverter
and change its settings. PHC only reads. Keep the inverter on a network you
trust, and never forward its Modbus port to the internet.
