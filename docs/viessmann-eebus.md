# Viessmann Heat Pump over Local EEBUS

[`phc/devices/viessmann_eebus/`](../phc/devices/viessmann_eebus/) reads a
Viessmann Vitocal heat pump locally, through its Vitoconnect gateway, over
EEBUS. It needs no Viessmann account and no internet access, and the ViCare
app keeps working alongside it.

```yaml
modules:
  viessmann_eebus:
    identity_dir: /var/phc/viessmann_eebus

devices:
  - id: heatpump
    module: viessmann_eebus
    name: Heat Pump
    ski: "7a2279cc370a6b46630e333b255af7de1e1b0cad"
```

A runnable example is in
[`examples/viessmann_eebus_system.yaml`](../examples/viessmann_eebus_system.yaml).

| Endpoint | Type | Meaning |
|---|---|---|
| `power` | W | electrical power the heat pump draws |
| `energy` | kWh | electrical energy consumed in total |
| `sg_ready_condition_1` | true/false | Smart Grid condition 1: the utility blocks the heat pump |
| `sg_ready_condition_3` | true/false | Smart Grid condition 3: increased operation recommended |
| `sg_ready_condition_4` | true/false | Smart Grid condition 4: increased operation commanded |

**What EEBUS does not provide:** temperatures, hot water, the compressor
state, defrost, the auxiliary heater, or detailed diagnostics. For those,
run the cloud module [`viessmann`](viessmann.md) alongside this one.

Tested with a Vitocal 200-A with a Vitotronic 200 WO1C controller and a
Vitoconnect OPTO2.


## What You Need

- **The Vitoconnect and PHC on the same network.** PHC finds the Vitoconnect
  by mDNS, which does not cross routers or VLANs.
- **EEBUS turned on in the Vitoconnect**, in its local web interface under
  EEBUS configuration.
- **A directory for PHC's EEBUS identity** (`identity_dir`). This holds PHC's
  certificate, private key and trusted devices. The Vitoconnect pairs with
  this identity, so it must survive updates and reinstalls.
  - The default is `~/.phc/viessmann_eebus`. On a
    [Raspberry Pi service install](raspberry-pi-install.md), `~` is
    `/opt/phc`, the code checkout, so set `identity_dir:
    /var/phc/viessmann_eebus` instead.
  - Never share the directory: the private key in it is what the Vitoconnect
    trusts.


## Find the Vitoconnect

```text
python -m phc.devices.viessmann_eebus.discover discover
```

This listens for 30 seconds (`--timeout` to change), then lists every EEBUS
device on the network with its SKI. The Vitoconnect shows up as *Viessmann
OptolinkHeatpumpAdapter*. It ends with a `devices:` entry to paste into
your config. On the Pi, run it as the PHC user:

```text
cd /opt/phc
sudo -u phc .venv/bin/python -m phc.devices.viessmann_eebus.discover discover --identity-dir /var/phc/viessmann_eebus
```

The SKI is also shown in the Vitoconnect's EEBUS settings.


## Pair

EEBUS devices only talk to devices they trust, and trust has to be set up on
**both** sides. PHC's side is the `ski` in your config. The Vitoconnect's
side is a one-time step in its web interface, and it only works **while PHC
is running**: the Vitoconnect finds PHC through PHC's announcement on the
network.

1. **Start PHC with the module configured.** Put the Vitoconnect's `ski` in
   your config (see [Find the Vitoconnect](#find-the-vitoconnect)) and start
   PHC. PHC now trusts the Vitoconnect and announces itself on the network
   as **Pylon Home Control**. Until you finish step 4, the device shows as
   unhealthy, with a message that names these steps and PHC's own SKI.
2. **Put the Vitoconnect into discovery mode.** Open the Vitoconnect's local
   web interface in a browser, at its IP address, e.g.
   `http://192.168.1.24/`. Go to the **EEBUS configuration** (EEBUS
   management) and start the **discovery**.
3. **Find PHC in the discovered devices.** It is listed as **Pylon Home
   Control**, brand **PHC**. Check that its SKI is PHC's: the health
   message shows it, and so does the `identity` command below. If PHC does
   not appear, check that PHC is running and on the same network, and run
   the discovery again.
4. **Add it to the trusted devices** on the Vitoconnect.

Within a minute PHC connects and the endpoints fill in. Both sides store the
pairing, so it survives restarts of PHC and of the Vitoconnect. You only
pair again if PHC's identity changes: a new or emptied `identity_dir`, or a
new host without a copy of it.

To see PHC's own SKI, run this (it also creates the identity if there is none
yet):

```text
python -m phc.devices.viessmann_eebus.discover identity --identity-dir /var/phc/viessmann_eebus
```

**Reusing an earlier pairing:** if you already paired the Vitoconnect with
pyeebus's own command line, it trusts that identity, which lives in
`~/.config/pyeebus`. Copy `cert.pem`, `key.pem` and `trust.json` from there
into `identity_dir` to keep the pairing. Otherwise pair once, as above.


## See What the Vitoconnect Reports

```text
python -m phc.devices.viessmann_eebus.discover features --ski 7a2279cc370a6b46630e333b255af7de1e1b0cad
```

This connects with PHC's identity, so pair first. If the Vitoconnect has
not accepted PHC yet, the command prints the pairing steps and keeps
waiting, so you can also pair while it runs.
It prints every entity and feature, each measurement with its value and each
Smart Grid condition with its state.

- **Stop PHC first:** it uses the same identity and port.
- `--dump FILE` saves everything read as JSON. Attach it when you report a
  problem with another model.
- `--timeout` sets how many seconds to wait for the connection (default 120).


## Parameters

| Parameter | Default | Meaning |
|---|---|---|
| `ski` | required | the Vitoconnect's SKI |
| `identity_dir` | `~/.phc/viessmann_eebus` | PHC's EEBUS identity and trusted devices (module-wide) |
| `port` | 4712 | TCP port PHC accepts EEBUS connections on (module-wide) |
| `resync_interval` | 5m | how often every value is re-read as a safety net (module-wide) |
| `connect_grace` | 60s | how long after a start a Vitoconnect that has not connected yet is not reported as a failure |

The Vitoconnect pushes values as they change. PHC hands them to its endpoints
every 10 seconds; set `update:` to change that.


## N/A Values and Failures

- **A value the Vitoconnect does not send reads N/A, never 0.** For example,
  the Vitoconnect advertises per-phase power, current and voltage but sends
  no values for them, which is why there are no endpoints for them.
- **When the Vitoconnect is unreachable,** every endpoint reads N/A and the
  device shows as unhealthy in the web UI and debug portal, with the reason:
  - not found on the network
  - not accepted yet
  - disconnected, with the error

  PHC keeps reconnecting on its own, at first after 2 seconds, then backing
  off to every 2 minutes. You never need to pair again after a connection
  error.


## Smart Grid (SG Ready)

The `sg_ready_condition_*` endpoints show which Smart Grid condition is
active. They are **read-only**. The Vitoconnect offers them for writing, but
PHC does not set them.

Writing them only has an effect once Smart Grid is enabled on the controller
(parameter 7E80 on the Vitotronic 200). The correct value depends on the
controller and its firmware, so do not change it without checking with
Viessmann or your installer. Setting Smart Grid conditions from PHC, for
example to use solar surplus, is a possible later addition.


## Security

PHC and the Vitoconnect authenticate each other with certificates over TLS.
Only devices you trusted on both sides can connect. Keep `identity_dir`
readable only by the user running PHC: PHC creates the private key with
owner-only permissions, and PHC never logs it.
