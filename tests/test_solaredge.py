"""SolarEdge device against a fake Monitoring API v2 and token endpoint.

Driven through the real async HTTP path and the Scheduler, so these cover
the aiohttp fetch, OAuth token use and renewal, response parsing,
per-source failure isolation, caching and backoff end to end.
"""

import http.server
import json
import os
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs

import pytest

import phc.devices.solaredge.auth as auth_module
import phc.devices.solaredge.device as solaredge_module
from phc.core.config import load_system
from phc.core.endpoint import Endpoint
from phc.core.scheduler import Scheduler
from phc.devices.solaredge.device import SolarEdgeDevice

NOW = datetime(2026, 12, 13, 12, 0, tzinfo=timezone(timedelta(hours=1)))

def _series(unit, *points):
    """A v2 Measurements envelope of (timestamp, value) points."""
    return {"unit": unit, "values": [{"timestamp": ts, "value": v} for ts, v in points]}


# Shapes as the real API returns them (captured with `authorize probe`).
POWER = _series("W", ("2026-12-13T11:15:00+01:00", 143.5), ("2026-12-13T11:30:00+01:00", 121.0),
                ("2026-12-13T11:45:00+01:00", None))  # newest bucket not reported yet
LIFETIME = {"energy": 36200.268, "unit": "KWH", "lastUpdateTime": "2026-12-13T10:55:08.944Z"}
ENERGY_MONTHS = _series("WH", ("2026-01-01T00:00:00+01:00", 1000.0),
                        ("2026-11-01T00:00:00+01:00", 200.0), ("2026-12-01T00:00:00+01:00", 50.0))
ENERGY_TODAY = _series("WH", ("2026-12-13T00:00:00+01:00", 931.0))
# A grid meter and a consumption reading, but no production meter.
METERS = {"resolution": "QUARTER_HOUR", "meters": {
    "606450181": {
        "importPower": _series("W", ("2026-12-13T11:15:00+01:00", 2190.0),
                               ("2026-12-13T11:30:00+01:00", 1960.0)),
        "exportPower": _series("W", ("2026-12-13T11:15:00+01:00", 0.0),
                               ("2026-12-13T11:30:00+01:00", 0.0)),
        "importEnergy": _series("WH", ("2026-12-13T11:30:00+01:00", 496.0)),
    },
    "CONSUMPTION": {
        "consumptionPower": _series("W", ("2026-12-13T11:15:00+01:00", 2270.0),
                                    ("2026-12-13T11:30:00+01:00", 1965.5),
                                    ("2026-12-13T11:45:00+01:00", None)),
    },
}}

PATHS = {
    "power": "/sites/123/power",
    "lifetime_energy": "/sites/123/lifetime-energy",
    "energy": "/sites/123/energy?resolution=MONTH",
    "energy_today": "/sites/123/energy?resolution=DAY",
    "meters": "/sites/123/meters/telemetry",
}
ALL_OK = {PATHS["power"]: (200, POWER), PATHS["lifetime_energy"]: (200, LIFETIME),
          PATHS["energy"]: (200, ENERGY_MONTHS), PATHS["energy_today"]: (200, ENERGY_TODAY),
          PATHS["meters"]: (200, METERS)}

ENDPOINTS = {
    "current_power": ("power", "power"),
    "lifetime_energy": ("lifetime_energy", "energy"),
    "year": ("energy", "year"),
    "month": ("energy", "month"),
    "day": ("energy_today", "day"),
    "production": ("meters", "productionPower"),
    "consumption": ("meters", "consumptionPower"),
    "self_consumption": ("meters", "selfConsumptionPower"),
    "feed_in": ("meters", "exportPower"),
    "purchased": ("meters", "importPower"),
}


class FakeSolarEdge:
    """A fake v2 API and token endpoint on a throwaway local HTTP server.

    `responses` maps a GET path -- with "?resolution=X" appended when the
    request has one -- to (status, body[, headers]); a GET whose
    bearer token is not in `valid_tokens` gets 401. Each POST /token pops
    the next (status, body) from `token_responses`; an issued
    access_token becomes valid.
    """

    def __init__(self, responses):
        self.responses = responses
        self.valid_tokens = {"access-1"}
        self.token_responses: list[tuple[int, dict]] = []
        self.token_posts: list[dict] = []
        self.hits: Counter = Counter()
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                path, _, query = self.path.partition("?")
                resolution = parse_qs(query).get("resolution")
                if resolution:
                    path += f"?resolution={resolution[0]}"
                fake.hits[path] += 1
                token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                if token not in fake.valid_tokens:
                    self._reply(401, {"message": "Unauthorized"})
                    return
                self._reply(*fake.responses.get(path, (404, {"detail": "not found"})))

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                fake.token_posts.append(json.loads(self.rfile.read(length)))
                status, body = fake.token_responses.pop(0)
                if "access_token" in body:
                    fake.valid_tokens.add(body["access_token"])
                self._reply(status, body)

            def _reply(self, status, body, headers=None):
                payload = json.dumps(body).encode()
                self.send_response(status)
                for name, value in {"Content-Type": "application/json", **(headers or {})}.items():
                    self.send_header(name, value)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        """Stop serving and release the listening socket."""
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def api(monkeypatch):
    """A FakeSolarEdge every SolarEdge request in the test goes to."""
    fake = FakeSolarEdge(dict(ALL_OK))
    monkeypatch.setattr(solaredge_module, "_BASE_URL", fake.url)
    monkeypatch.setattr(auth_module, "TOKEN_URL", fake.url + "/token")
    monkeypatch.setattr(solaredge_module, "_now", lambda: NOW)
    yield fake
    fake.close()


@pytest.fixture
def token_file(tmp_path):
    """A token file authorized for site 123, valid for another hour."""
    path = tmp_path / "token.json"
    _write_tokens(path)
    return path


def _write_tokens(path, site_id="123", access="access-1", expires_in=3600.0):
    """Write a token record as the authorize command would."""
    path.write_text(json.dumps({"site_id": site_id, "access_token": access,
                                "refresh_token": "refresh-1", "expires_at": time.time() + expires_in}))


def _device(token_file, endpoints=ENDPOINTS, cache_time="0s", context=None):
    """One SolarEdgeDevice for site 123 reading `endpoints` {key: (source, field)}."""
    return SolarEdgeDevice(
        "site",
        params={"site_id": "123", "client_id": "cid", "client_secret": "secret",
                "token_file": str(token_file), "cache_time": cache_time},
        endpoints=[Endpoint(key, params={"source": source, "field": field})
                   for key, (source, field) in endpoints.items()],
        update_interval=0.0,
        context=context,
    )


def _tick(*devices, times=(0.0,)):
    """Run one Scheduler tick per entry of `times` over `devices`."""
    scheduler = Scheduler({f"d{i}": dev for i, dev in enumerate(devices)})
    for now in times:
        scheduler.tick(now=now)
    scheduler.close()


def test_reads_every_source(api, token_file):
    dev = _device(token_file)
    _tick(dev)
    assert dev.get("current_power") == 121.0  # walks back past the unreported bucket
    assert dev.get("lifetime_energy") == pytest.approx(36200268.0)  # "KWH" -> Wh
    assert (dev.get("year"), dev.get("month"), dev.get("day")) == (1250.0, 50.0, 931.0)
    assert dev.get("consumption") == 1965.5
    assert dev.get("purchased") == 1960.0
    assert dev.get("feed_in") == 0.0
    # No production meter: production = consumption - import + export.
    assert dev.get("production") == pytest.approx(5.5)
    assert dev.get("self_consumption") == pytest.approx(5.5)
    assert dev.health.healthy


def test_meters_derive_consumption_from_a_production_meter():
    flows = solaredge_module._parse_meters({"meters": {
        "P": {"productionPower": _series("W", ("2026-12-13T11:30:00+01:00", 500.0))},
        "G": {"importPower": _series("W", ("2026-12-13T11:30:00+01:00", 0.0)),
              "exportPower": _series("W", ("2026-12-13T11:30:00+01:00", 200.0))},
    }})
    assert flows["consumptionPower"] == 300.0
    assert flows["selfConsumptionPower"] == 300.0


def test_fetches_only_sources_in_use(api, token_file):
    dev = _device(token_file, endpoints={"current_power": ("power", "power")})
    _tick(dev)
    assert dev.get("current_power") == 121.0
    assert set(api.hits) == {PATHS["power"]}


def test_failed_source_blanks_only_its_endpoints(api, token_file):
    api.responses[PATHS["power"]] = (500, {"detail": "upstream error"})
    dev = _device(token_file)
    _tick(dev)
    assert dev.get("current_power") is None
    assert dev.get("consumption") == 1965.5
    assert not dev.health.healthy
    assert "upstream error" in dev.health.last_error


def test_reuses_cache_within_cache_time(api, token_file):
    dev = _device(token_file, endpoints={"current_power": ("power", "power")}, cache_time="60s")
    _tick(dev, times=(0.0, 0.1))
    assert api.hits[PATHS["power"]] == 1


def test_shares_cache_across_devices(api, token_file):
    # One context, as load_system() gives every device of a system; both
    # due in the same tick, exercising the double-checked locking.
    context = {}
    devs = [_device(token_file, cache_time="60s", context=context) for _ in range(2)]
    _tick(*devs)
    assert all(api.hits[path] == 1 for path in PATHS.values())
    assert devs[1].get("current_power") == 121.0


def test_failed_fetch_is_not_cached(api, token_file):
    api.responses[PATHS["power"]] = (500, {"detail": "upstream error"})
    dev = _device(token_file, endpoints={"current_power": ("power", "power")}, cache_time="60s")
    _tick(dev, times=(0.0, 0.1))
    assert api.hits[PATHS["power"]] == 2


def test_refreshes_expiring_token_and_saves_the_new_one(api, token_file):
    _write_tokens(token_file, expires_in=10.0)  # inside the refresh margin
    api.token_responses.append((200, {"access_token": "access-2", "refresh_token": "refresh-2",
                                      "expires_in": 3600}))
    dev = _device(token_file, endpoints={"current_power": ("power", "power")})
    _tick(dev)
    assert dev.get("current_power") == 121.0
    assert api.token_posts == [{"grant_type": "refresh_token", "refresh_token": "refresh-1",
                                "client_id": "cid", "client_secret": "secret"}]
    saved = json.loads(token_file.read_text())
    assert (saved["access_token"], saved["refresh_token"]) == ("access-2", "refresh-2")


def test_rejected_token_is_renewed_once_and_retried(api, token_file):
    api.valid_tokens = set()  # the stored access token no longer works
    api.token_responses.append((200, {"access_token": "access-2", "expires_in": 3600}))
    dev = _device(token_file, endpoints={"current_power": ("power", "power")})
    _tick(dev)
    assert dev.get("current_power") == 121.0
    assert api.hits[PATHS["power"]] == 2
    # No refresh_token in the response: the old one stays valid.
    assert json.loads(token_file.read_text())["refresh_token"] == "refresh-1"


def test_refused_refresh_backs_off_until_reauthorized(api, token_file):
    _write_tokens(token_file, expires_in=0.0)
    api.token_responses.append((400, {"error": "invalid_grant", "error_description": "token revoked"}))
    dev = _device(token_file, endpoints={"current_power": ("power", "power")})
    _tick(dev, times=(0.0, 0.1))
    assert dev.get("current_power") is None
    assert len(api.token_posts) == 1  # the second tick was held off
    assert "token revoked" in dev.health.last_error
    assert "phc.devices.solaredge.authorize" in dev.health.last_error

    # The owner authorizes again: the rewritten file lifts the backoff.
    _write_tokens(token_file)
    later = time.time() + 5
    os.utime(token_file, (later, later))
    _tick(dev, times=(1.0,))
    assert dev.get("current_power") == 121.0


def test_missing_token_file_asks_to_authorize(api, tmp_path):
    dev = _device(tmp_path / "missing.json")
    _tick(dev)
    assert dev.get("current_power") is None
    assert "not authorized yet" in dev.health.last_error
    assert not api.hits and not api.token_posts


def test_token_file_of_another_site_is_rejected(api, token_file):
    _write_tokens(token_file, site_id="999")
    dev = _device(token_file, endpoints={"current_power": ("power", "power")})
    _tick(dev)
    assert dev.get("current_power") is None
    assert "site 999, not 123" in dev.health.last_error
    assert not api.hits


def test_rate_limit_pauses_calls_for_retry_after(api, token_file):
    api.responses[PATHS["power"]] = (429, {"message": "API rate limit exceeded"}, {"Retry-After": "120"})
    dev = _device(token_file, endpoints={"current_power": ("power", "power")})
    _tick(dev, times=(0.0, 0.1))
    assert api.hits[PATHS["power"]] == 1
    assert "API rate limit exceeded" in dev.health.last_error


def test_profiles_give_each_device_its_own_calls_and_interval(tmp_path):
    config = tmp_path / "system.yaml"
    config.write_text(f"""
heartbeat: 1s
modules:
  solaredge:
    site_id: "123"
    client_id: cid
    client_secret: secret
    token_file: {(tmp_path / "token.json").as_posix()}
devices:
  - {{ id: live, module: solaredge, device_profile: live, update: 30m }}
  - {{ id: today, module: solaredge, device_profile: today, update: 6h }}
  - {{ id: totals, module: solaredge, device_profile: totals }}
""")
    devices = load_system(config).devices
    assert {qid: (dev._sources, dev.update_interval) for qid, dev in devices.items()} == {
        "live": (["meters"], 1800.0),
        "today": (["energy_today"], 21600.0),
        "totals": (["energy", "lifetime_energy"], 86400.0),  # the module's default update
    }
