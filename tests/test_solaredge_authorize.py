"""The one-time SolarEdge authorize command: callback parsing and the login flow.

The browser is simulated by requesting the redirect URL the way SolarEdge
would send it there after approval.
"""

import asyncio
import json
import socket
import threading
import urllib.request
from urllib.parse import parse_qs, urlsplit

import pytest

import phc.devices.solaredge.auth as auth_module
import phc.devices.solaredge.authorize as authorize
import phc.devices.solaredge.device as solaredge_module
from tests.test_solaredge import FakeSolarEdge


def test_parse_callback_returns_code_and_site():
    assert authorize.parse_callback(
        "http://localhost:8765/callback?code=abc&site_id=123") == ("abc", "123")
    assert authorize.parse_callback("/callback?code=abc") == ("abc", None)


@pytest.mark.parametrize("address, message", [
    ("/callback?error=access_denied", "did not grant access"),
    ("/callback?site_id=123", "no code"),
])
def test_parse_callback_rejects(address, message):
    with pytest.raises(authorize._LoginError, match=message):
        authorize.parse_callback(address)


@pytest.fixture
def login_env(monkeypatch, tmp_path):
    """A fake SolarEdge, a free local redirect port, and login params for site 123."""
    fake = FakeSolarEdge({"/sites/123": (200, {"name": "My Site"})})
    fake.valid_tokens = {"access-1"}
    fake.token_responses.append((200, {"access_token": "access-1", "refresh_token": "refresh-1",
                                       "expires_in": 3600}))
    monkeypatch.setattr(solaredge_module, "_BASE_URL", fake.url)
    monkeypatch.setattr(auth_module, "TOKEN_URL", fake.url + "/token")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    params = {"site_id": "123", "client_id": "cid", "client_secret": "secret",
              "token_file": str(tmp_path / "token.json"),
              "redirect_url": f"http://127.0.0.1:{port}/callback"}
    yield fake, params
    fake.close()


def _approve_in_browser(monkeypatch, redirect_url, site_id):
    """Make webbrowser.open act like an owner approving `site_id`.

    SolarEdge returns to the application's registered redirect URL.
    """
    def open_url(url):
        assert parse_qs(urlsplit(url).query) == {"client_id": ["cid"]}
        redirect = f"{redirect_url}?code=the-code&site_id={site_id}"
        threading.Thread(target=lambda: urllib.request.urlopen(redirect).read(), daemon=True).start()
    monkeypatch.setattr(authorize.webbrowser, "open", open_url)


def test_login_saves_tokens_from_local_callback(login_env, monkeypatch):
    fake, params = login_env
    _approve_in_browser(monkeypatch, params["redirect_url"], "123")
    message = asyncio.run(authorize.login(params, open_browser=True, timeout=10))
    assert message.startswith("Authorized site 123 (My Site).")
    assert fake.token_posts == [{"client_id": "cid", "client_secret": "secret",
                                 "grant_type": "authorization_code", "code": "the-code"}]
    with open(params["token_file"], encoding="utf-8") as f:
        saved = json.load(f)
    assert (saved["site_id"], saved["access_token"], saved["refresh_token"]) == \
        ("123", "access-1", "refresh-1")


def test_login_refuses_a_different_site(login_env, monkeypatch, tmp_path):
    fake, params = login_env
    _approve_in_browser(monkeypatch, params["redirect_url"], "999")
    with pytest.raises(authorize._LoginError, match="approved site 999"):
        asyncio.run(authorize.login(params, open_browser=True, timeout=10))
    assert not fake.token_posts
    assert not (tmp_path / "token.json").exists()


def _system_config(tmp_path, devices):
    """Write a config with `devices` ((id, site_id) pairs) sharing one token file."""
    path = tmp_path / "system.yaml"
    entries = "\n".join(
        f"  - {{ id: {dev_id}, module: solaredge, device_profile: today, site_id: '{site}' }}"
        for dev_id, site in devices)
    path.write_text(f"""
heartbeat: 1s
modules:
  solaredge: {{ client_id: cid, client_secret: secret, token_file: {(tmp_path / 't.json').as_posix()} }}
devices:
{entries}
""")
    return str(path)


def test_find_device_accepts_several_devices_of_one_site(tmp_path):
    config = _system_config(tmp_path, [("a", "1"), ("b", "1")])
    assert authorize.find_device(config, None)._site_id == "1"


def test_find_device_asks_for_a_choice_between_sites(tmp_path):
    config = _system_config(tmp_path, [("a", "1"), ("b", "2")])
    with pytest.raises(authorize._LoginError, match="--device"):
        authorize.find_device(config, None)
    assert authorize.find_device(config, "b")._site_id == "2"
