# Installing PHC on a Raspberry Pi

This guide sets up PHC on a Raspberry Pi running Raspberry Pi OS (Bookworm
or later), running under a dedicated system user, and optionally as a
`systemd` service that starts on boot and restarts on failure.


## 1. Prerequisites

PHC needs Python 3.11+. Raspberry Pi OS Bookworm ships Python 3.11 by
default; check what you have:

```
python3 --version
```

If it's older than 3.11, either upgrade to a current Raspberry Pi OS image
or install a newer Python via [pyenv](https://github.com/pyenv/pyenv) —
covering that is out of scope here.

Install the OS packages PHC's virtual environment will need to build/run:

```
sudo apt update
sudo apt install -y python3-venv python3-pip git
```


## 2. Create a Dedicated User (Recommended)

Running PHC as its own unprivileged user (rather than `pi`) limits what a
bug or a compromised dependency could touch on the rest of the system:

```
sudo useradd --system --home-dir /opt/phc --shell /usr/sbin/nologin phc
```

No `--create-home`: `/opt/phc` doesn't exist yet at this point, it's just
recorded as `phc`'s home directory for later — step 3's `git clone` creates
it. (`--create-home` would populate it with shell skeleton dotfiles a
`nologin` account has no use for anyway, and `git clone` refuses to clone
into a directory that already has anything in it.)

Everything below assumes PHC lives at `/opt/phc` and runs as the `phc`
user. If you'd rather run it under your own account (e.g. `pi`), skip this
step and substitute your own home directory/user throughout.


## 3. Fetch PHC

```
sudo git clone https://github.com/Drolla/phc.git /opt/phc
sudo chown -R phc:phc /opt/phc
```

(No public repository yet? `sudo -u phc git clone <your-fork-url> /opt/phc`,
or copy the project tree over with `rsync`/`scp` and `chown` it to `phc`
afterwards.)


## 4. Install PHC Into a Virtual Environment

```
sudo -u phc -H bash -c '
  cd /opt/phc
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -e .
'
```

This installs PHC's dependencies (`PyYAML`, `aiohttp`, `astral`, `Jinja2`,
`psutil`) and generates a `phc` console command at
`/opt/phc/.venv/bin/phc` — this is the executable the systemd unit below
calls directly, so there's no need to activate the virtual environment or
put it on `PATH`.

Confirm it works (the config path is relative, so `cd` into `/opt/phc`
first):

```
cd /opt/phc
sudo -u phc /opt/phc/.venv/bin/phc --config examples/emulated_system.yaml
```

You should see startup log lines on stdout and a live tick countdown; stop
it with Ctrl+C.


## 5. Write Your System Configuration

Copy one of the [`examples/`](../examples/) files as a starting point for your own house,
rather than editing an example in place:

```
sudo -u phc cp /opt/phc/examples/emulated_system.yaml /opt/phc/system.yaml
```

Edit `/opt/phc/system.yaml` to describe your actual devices — see
[`docs/concepts.md`](concepts.md) and
[`docs/configuration.md`](configuration.md) for the config format, and
each `phc/devices/<name>/module.yaml` for what a given module supports. If
your Pi drives real hardware (e.g. a Razberry/Z-Wave controller), see
[`docs/zway.md`](zway.md).

A Pi is also a natural target for `system_monitor` — a device module that
reports the Pi's own CPU load, memory, disk usage, throughput, and
temperature, with no extra dependencies beyond `psutil` (already
installed). Add it to `system.yaml`:

```yaml
devices:
  - id: pi
    module: system_monitor
    name: Raspberry Pi
```

The directory referenced by extensions such as `timer`, `recovery`, and
`logdb` (log file paths) is resolved relative to the current working
directory PHC is started from, not the YAML file's location — the systemd
unit below sets that explicitly with `WorkingDirectory=`, so a relative
`path: "logs/timers.yaml"` (timer), `path: "logs/recovery.yaml"`
(recovery), or `csv_path: "logs/house_log.csv"` (logdb) in your config
lands under `/opt/phc/`:

```
sudo -u phc mkdir -p /opt/phc/logs
```

Validate the config actually loads before wiring up the service:

```
sudo -u phc /opt/phc/.venv/bin/phc --config /opt/phc/system.yaml
```

Ctrl+C to stop once you're satisfied it starts cleanly.


## 6. Run as a systemd Service

Create `/etc/systemd/system/phc.service`:

```ini
[Unit]
Description=Pylon Home Control
After=network-online.target
Wants=network-online.target
# If Z-Way runs on this same machine (/etc/init.d/z-way-server exists),
# uncomment these plus the ExecStartPre below to start PHC after it.
#After=z-way-server.service
#Requires=z-way-server.service

[Service]
Type=simple
User=phc
Group=phc
WorkingDirectory=/opt/phc
# Pairs with z-way-server above: gives it 30s to actually come up.
#ExecStartPre=/bin/sleep 30
ExecStart=/opt/phc/.venv/bin/phc --config /opt/phc/system.yaml
# Equivalent, if you'd rather call the venv's Python directly:
#ExecStart=/opt/phc/.venv/bin/python -m phc --config /opt/phc/system.yaml
Restart=on-failure
RestartSec=30

[Install]
WantedBy=multi-user.target
```

`After=`/`Wants=network-online.target` delays startup until the network is
up — worth having if your config includes devices that fetch over the
network (`meteoswiss`, `open_meteo`, `zway`). `Restart=on-failure` brings
PHC back up if it crashes, without masking a config error as a boot loop
(a bad config exits immediately and non-zero, `systemctl status` will show
it, and `RestartSec=30` keeps retries from spinning tight).

Enable and start it:

```
sudo systemctl daemon-reload
sudo systemctl enable --now phc.service
```

Check status and logs:

```
sudo systemctl status phc.service
sudo journalctl -u phc.service -f
```

PHC logs to stdout by default (see [Logging](configuration.md#logging)),
which systemd captures into the journal automatically — `journalctl` above
is the log viewer, no separate log file needed. To also keep a persistent
file log (e.g. for [`phc/extensions/web_ui`](web-ui.md) or `logdb` history
independent of journal rotation), add a file `dest:` to `system.yaml`'s
`log:` list — see [Logging](configuration.md#logging).

Stop or restart after a config change:

```
sudo systemctl restart phc.service
```

### Optional: serve the web UI on port 80

Ports below 1024 are reserved for root on Linux. To use `port: 80` for
[`web_ui`](web-ui.md), lower that limit:

```
echo 'net.ipv4.ip_unprivileged_port_start=80' | sudo tee /etc/sysctl.d/50-unprivileged-port-80.conf
sudo sysctl --system
```

This works for the service and for PHC started from the command line. It
lets any user and program on the Pi open ports 80 to 1023.


## 7. Control PHC With phc-control.sh

[`scripts/phc-control.sh`](../scripts/phc-control.sh) wraps the commands
of this guide. Make it available as `phc-control`:

```
sudo chmod +x /opt/phc/scripts/phc-control.sh
sudo ln -s /opt/phc/scripts/phc-control.sh /usr/local/bin/phc-control
```

Run it from any directory. Commands that change the system must be started
with `sudo`; without it they stop and say so. `status`, `journal` and `log`
run as yourself (`journal` needs the `adm` group, which the default user
has on Raspberry Pi OS):

| Command | What it does |
|---|---|
| `sudo phc-control start` | Start the service and follow its journal |
| `sudo phc-control stop` | Stop the service |
| `sudo phc-control restart` | Restart the service and follow its journal |
| `phc-control status` | Show the service status |
| `phc-control journal` | Follow the service journal |
| `phc-control log` | Follow the log file set in `PHC_LOG` |
| `sudo phc-control check` | Validate the configuration without starting PHC |
| `sudo phc-control run` | Run PHC in the foreground (the service must be stopped) |
| `sudo phc-control pull` | Fetch and pull the latest code |
| `sudo phc-control pip` | Reinstall PHC into its virtual environment |
| `sudo phc-control update` | Pull, reinstall, validate, then restart (step 9) |

Its defaults match this guide: PHC in `/opt/phc`, user `phc`, service
`phc.service`, configuration `/opt/phc/system.yaml`. If yours differ, set
them as environment variables, e.g. for a configuration in its own
directory:

```
sudo PHC_CONFIG=/opt/phc/house/house_system.yaml phc-control check
```

The variables are `PHC_ROOT`, `PHC_USER`, `PHC_SERVICE`, `PHC_CONFIG` and
`PHC_LOG`; `phc-control help` shows their current values. To avoid
repeating them, put them in a small script of your own that exports them
and then calls `/opt/phc/scripts/phc-control.sh "$@"`.


## 8. Optional: Web UI Dashboard

If your config includes [`phc/extensions/web_ui`](web-ui.md), it binds to
`0.0.0.0` by default (all interfaces, no authentication) — reachable from
any device on the Pi's LAN at `http://<raspberry-pi-address>:8080`, so
only do this on a network you trust. If you'd rather keep it off the LAN
entirely, set `host: 127.0.0.1` in the config to restrict it to the Pi
itself, and reach it from elsewhere through an SSH tunnel:

```
ssh -L 8080:localhost:8080 pi@<raspberry-pi-address>
```

then open `http://localhost:8080` locally. Either way, since there's no
built-in authentication, consider putting a reverse proxy with auth (e.g.
`nginx`) in front of it if you expose it beyond a fully trusted LAN.


## 9. Updating PHC

```
sudo phc-control update
```

This pulls the latest code, re-runs `pip install -e .` in case
dependencies changed (a no-op if they haven't), validates the
configuration and restarts the service. If any step fails, it stops
there and does not restart the service.

Without the control script:

```
sudo -u phc -H bash -c '
  cd /opt/phc
  git pull
  .venv/bin/pip install -e .
  .venv/bin/phc validate --config /opt/phc/system.yaml
'
sudo systemctl restart phc.service
```


## Troubleshooting

- **Service won't start / exits immediately** — run `sudo phc-control check`
  (or step 5's validation command); a config error prints a clear message
  there, whereas `systemctl status` only shows the exit code.
- **`ModuleNotFoundError` under systemd but not when run manually** — the
  unit's `ExecStart` must point at `/opt/phc/.venv/bin/phc` (the
  virtual environment's own console script), not a bare `phc` or the
  system `python3`.
- **Permission denied on a log/state file path** — paths under `path:`/
  `csv_path:` in `system.yaml` are resolved relative to
  `WorkingDirectory:`; confirm the directory exists and is owned by the
  `phc` user (step 5).
- **Shell script fails with “cannot execute: required file not found”** —
  the file likely has Windows CRLF line endings; convert it with
  `dos2unix`.
- **PHC commands behave incorrectly when run outside `/opt/phc`** —
  run manual commands from the installation directory, as relative paths
  in the config depend on it. `phc-control` does this by itself.
- **Service does not pick up code changes** —
  restart PHC after modifying Python files:
  `sudo systemctl restart phc.service`.
- **PHC runs with the wrong Python interpreter** —
  a bare `phc` or `python -m phc` picks up whatever is on `PATH`; use the
  virtual environment's own executable, `/opt/phc/.venv/bin/phc` (step 4).
- **Log directory missing or unwritable** —
  the `logs/` directory an extension writes to is relative to
  `WorkingDirectory:`; create it and fix ownership with
  `sudo -u phc mkdir -p /opt/phc/logs` (step 5).
- **Nothing in a log file** —
  there is no log file by default: PHC logs to stdout and systemd
  captures it, so `journalctl -u phc.service -f` is the log viewer. A
  file log exists only if `system.yaml`'s `log:` list declares a file
  `dest:` — see [Logging](configuration.md#logging).
