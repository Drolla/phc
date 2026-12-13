# SolarEdge PV Integration

[`phc/devices/solaredge/`](../phc/devices/solaredge/) reads power and energy
figures for a SolarEdge photovoltaic site through SolarEdge's cloud
Monitoring API (v2). There is nothing to install at the site: the inverter
already reports to SolarEdge's cloud, and PHC reads the same data the
SolarEdge app shows.

```yaml
modules:
  solaredge:
    site_id: "1234567"
    client_id: !placeholder <Client ID>
    client_secret: !placeholder <Client secret>
    token_file: /var/phc/solaredge_token.json

devices:
  - id: pv
    module: solaredge
    name: Photovoltaic System
```

A runnable example is in
[`examples/solaredge_site.yaml`](../examples/solaredge_site.yaml).


## What You Need

- **The SolarEdge account that owns the site** — the one you sign in to the
  SolarEdge app or monitoring portal with.
- **An application in the SolarEdge developer platform**, created once at
  [developer.solaredge.com](https://developer.solaredge.com) with the same
  account (*Applications → Create Application*). Fill in its form as
  follows:

  | Field | Value |
  |---|---|
  | API Service | Monitoring API |
  | Access type | **Site Access** |
  | Scopes | **both** `SITE_DATA` and `DEVICE_DATA` |
  | Allowed Origin URL(s) | leave empty — only for apps running in a browser |
  | Allowed Redirect URL(s) — label | any name, e.g. `PHC` |
  | Allowed Redirect URL(s) — URL | `http://localhost:8765/callback` |
  | Allowed Returned URL(s) | leave empty |

  Access type and scopes cannot be changed later. The meter endpoints
  (`production` … `purchased`) need `DEVICE_DATA`; without it they read
  unavailable. Keep the redirect URL on `localhost`: SolarEdge sends a
  one-time code to it, and `localhost` keeps that code on your own machine.
- **The application's client ID and client secret**, on its
  **Credentials** tab (*Applications → your application → Credentials*).
  The secret is shown only once — store it right away. If it is lost,
  **Regenerate Secret** issues a new one and invalidates the old one at
  once: update `client_secret` in your config and restart PHC. No new
  authorization is needed — the stored tokens keep working with the new
  secret.
- **The site id**, the number in the monitoring portal's URL. The authorize
  command below also reports it.

The application shows the badge **SITE ACCESS**: it reads the one site its
owner approves.


## Authorize PHC Once

With the parameters in your config, run the authorize command once on the
machine where PHC runs, then approve access in a browser. Pick the method
that fits that machine:

- [On a computer with a browser](#on-a-computer-with-a-browser) — PHC runs
  on your desktop or laptop.
- [Remotely through an SSH tunnel](#remotely-through-an-ssh-tunnel) — PHC
  runs on a machine without a browser (e.g. a Raspberry Pi) that you reach
  over SSH. Simplest for that case.
- [Remotely by pasting the address](#remotely-by-pasting-the-address) — the
  same, when a tunnel is not possible.

In every method SolarEdge asks whether your application may **view**
information about your site (address, system size, energy production and
consumption) and performance data from its devices (inverters, batteries,
meters). Sign in with the account that owns the site and click
**Approve**. The command ends with
`Authorized site 1234567 (…). Tokens saved to …`.

That is all. PHC renews its access by itself from then on (SolarEdge's
access tokens last two hours); there is no need to repeat this unless
access is revoked, or PHC has not run for **14 days** — SolarEdge lets the
renewal expire after two weeks without use (see below).

If the config has several SolarEdge devices, pick one with `--device ID`.
Each site needs its own `token_file`.

### On a Computer with a Browser

**1.** Run:

```text
python -m phc.devices.solaredge.authorize --config house.yaml
```

**2.** Your browser opens SolarEdge's sign-in page. Sign in and approve.

**3.** The browser shows *"SolarEdge connected. You can close this tab."*
and the command finishes.

### Remotely Through an SSH Tunnel

The tunnel carries the browser's return from your computer to the waiting
command on the remote machine.

**1.** On your computer, log in to the remote machine, forwarding the port
of `redirect_url` (8765 by default):

```text
ssh -L 8765:localhost:8765 <user>@<host>
```

Replace `<user>` with your login on the remote machine and `<host>` with its
name or IP address.

**2.** In that session, run the command as the user PHC runs as, so that
user owns the token file (here `phc`, installed in `/opt/phc`):

```text
cd /opt/phc
sudo -u phc .venv/bin/python -m phc.devices.solaredge.authorize --config house.yaml --no-browser
```

**3.** Open the link it prints in your computer's browser. Sign in and
approve.

**4.** The browser shows *"SolarEdge connected. You can close this tab."*
and the command finishes.

### Remotely by Pasting the Address

Without a tunnel, you carry the browser's return to the command by hand.

**1.** Log in to the remote machine and run the command as in step 2 of the
[SSH tunnel method](#remotely-through-an-ssh-tunnel).

**2.** Open the link it prints in a browser on any computer. Sign in and
approve.

**3.** The browser ends on a page that cannot be reached — expected, since
nothing listens there. Copy the full address from its address bar, paste
it into the terminal and press Enter. The command finishes.


## Endpoints

| Endpoint | Unit | What it reports |
|---|---|---|
| `current_power` | W | Power produced, averaged over the latest reported 15 minutes |
| `lifetime_energy` | Wh | Energy produced since installation |
| `last_year_energy` | Wh | Energy produced since January 1 |
| `last_month_energy` | Wh | Energy produced since the first of the month |
| `last_day_energy` | Wh | Energy produced since midnight |
| `production` | W | Power generated by the panels, from the site's meters |
| `consumption` | W | Power consumed by the site |
| `self_consumption` | W | Produced power used on site (production minus feed-in) |
| `feed_in` | W | Power exported to the grid |
| `purchased` | W | Power imported from the grid |

`production` through `purchased` need a SolarEdge meter at the site; without
one they read unavailable. A site with a grid meter but no production meter
still reports all five: the missing flow follows from production + purchased
= consumption + feed-in. Year, month and day are counted in PHC's local time
zone, which should match the site's.


## Freshness, Quota and Failure

SolarEdge posts readings every 15 minutes, so the module polls at that
cadence by default (`update: 15m`). Each poll makes at most five API calls —
power, lifetime energy, this year's and month's energy, today's energy,
meters — and only those some endpoint actually reads. API v2 bills calls against a monthly credit
allowance, shown in the developer platform's dashboard; polling more often
costs proportionally more.

`cache_time` (default 5m) is how long a fetched reading may be reused.
Devices reading the same site share one fetch. `power_window` (default 1h)
is how far back to look for the newest reported power figure.

A failed call is never cached: its endpoints read unavailable, the device
shows as unhealthy in the web UI and debug portal, and the next poll tries
again. When SolarEdge's rate limit or the monthly credits are reached, the
module stops calling until the limit allows it again, instead of spending
further calls to rediscover it.


## Revoking and Re-Authorizing

You can withdraw PHC's access at any time on the **Integrations** page of
your SolarEdge account's user administration. Access also ends when PHC has
been stopped for more than 14 days.

PHC then reports the device unhealthy with *"SolarEdge authorization
failed: …"*, naming the fix, and checks back at growing intervals, up to
hourly. The same message appears when `client_id` or `client_secret` is
wrong — check those first. Otherwise run the authorize command again: PHC
notices the new token file and resumes on its next poll, without a
restart.


## Security

- `client_secret` is your application's password, and `token_file` grants
  read access to your site's data. Keep both private:
  make the config and the token file readable only by the user running PHC
  (`chmod 600`, or Windows ACLs). The authorize command creates the token
  file that way on Linux.
- Give `token_file` an **absolute** path: a relative one resolves against
  the directory PHC was started from, so a service-started run would not
  find a token written by a hand-started one.
- Consider keeping the credentials in their own file, pulled in with an
  `!include secrets/solaredge.yaml#modules.solaredge` line under
  `modules: solaredge:`, so the main config can be shared or
  version-controlled while the secrets are not.
- `!placeholder` (see
  [`docs/configuration.md`](configuration.md#placeholder-values)) keeps a
  config that has never been filled in from starting at all, which is why
  the shipped example uses it.
