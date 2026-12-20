"""Authorize PHC for a SolarEdge site once, or probe the API with it.

  python -m phc.devices.solaredge.authorize --config FILE [--device ID]
  python -m phc.devices.solaredge.authorize --config FILE probe

`login` (default) sends the owner to SolarEdge's approval page, catches
the browser's return on the local redirect_url -- or takes the address
pasted from a browser on another machine, for a headless host -- trades
the code for tokens and writes token_file. `probe` prints the raw v2
responses the module parses, for troubleshooting.

Device params come from load_system(), not a raw YAML read: it resolves
!include, module-level defaults and per-device overrides exactly as PHC
itself does, without any device I/O.
"""

import argparse
import asyncio
import json
import sys
import threading
import webbrowser
from urllib.parse import parse_qs, urlsplit

import aiohttp
from aiohttp import web

from phc.devices.solaredge import auth
from phc.devices.solaredge import device as solaredge

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


class _LoginError(Exception):
    """The login cannot complete; the message tells the user why."""


def find_device(config: str, device_id: str | None) -> solaredge.SolarEdgeDevice:
    """Return the config's SolarEdge device, or the named one when sites differ."""
    from phc.core.config import ConfigError, load_system

    try:
        system = load_system(config)
    except ConfigError as exc:
        raise _LoginError(f"cannot load {config}: {exc}") from None
    devices = {qid: dev for qid, dev in system.devices.items()
               if isinstance(dev, solaredge.SolarEdgeDevice)}
    if device_id is not None:
        if device_id not in devices:
            raise _LoginError(f"no SolarEdge device {device_id!r} in {config} "
                              f"(found: {', '.join(devices) or 'none'})")
        return devices[device_id]
    # Devices of one site share their authorization, so any of them will do.
    if len({(dev._site_id, dev._token_file) for dev in devices.values()}) != 1:
        raise _LoginError(f"{config} has {len(devices)} SolarEdge devices "
                          f"({', '.join(devices) or 'none'}), not exactly one site; "
                          f"pick one with --device")
    return next(iter(devices.values()))


def parse_callback(address: str) -> tuple[str, str | None]:
    """Return (code, approved site_id) from SolarEdge's redirect address."""
    query = parse_qs(urlsplit(address.strip()).query)

    def get(name: str) -> str | None:
        """Return one query value, or None."""
        values = query.get(name)
        return values[0] if values else None

    if get("error"):
        raise _LoginError(f"SolarEdge did not grant access: {get('error_description') or get('error')}")
    code = get("code")
    if not code:
        raise _LoginError("no code in that address -- copy the full address from the browser's address bar")
    return code, get("site_id")


async def login(params: dict, open_browser: bool, timeout: float) -> str:
    """Run the browser approval and save the tokens; return a summary."""
    redirect_url = params.get("redirect_url") or "http://localhost:8765/callback"
    site_id = str(params["site_id"])
    url = auth.authorize_url(params["client_id"])

    loop = asyncio.get_running_loop()
    returned: asyncio.Future[str] = loop.create_future()
    runner = await _listen(redirect_url, returned)
    _read_pasted_address(loop, returned)

    print("Approve PHC's access to your site in the browser:\n")
    print(f"  {url}\n")
    print("If the browser runs on another machine, or ends on a page that cannot be")
    print("reached, paste the full address from its address bar here and press Enter.")
    if open_browser:
        webbrowser.open(url)
    # The listener stays up until the end: closing it the moment the
    # callback arrived raced the browser's follow-up request (a favicon)
    # and tripped an asyncio assertion on Windows.
    try:
        try:
            address = await asyncio.wait_for(returned, timeout)
        except TimeoutError:
            raise _LoginError(f"no approval within {timeout:.0f} seconds; start again") from None

        code, approved_site = parse_callback(address)
        if approved_site is not None and approved_site != site_id:
            raise _LoginError(f"you approved site {approved_site}, but the config's site_id is "
                              f"{site_id}; fix site_id or approve the right site")

        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as session:
            tokens = await auth.exchange_code(session, params["client_id"], params["client_secret"],
                                              code, site_id)
            auth.save_tokens(params["token_file"], tokens)
            name = await _site_name(session, site_id, tokens["access_token"])
    finally:
        if runner is not None:
            await runner.cleanup()
    label = f" ({name})" if name else ""
    return f"Authorized site {site_id}{label}. Tokens saved to {params['token_file']}."


async def _listen(redirect_url: str, returned: asyncio.Future) -> web.AppRunner | None:
    """Serve redirect_url locally so the browser's return completes the login.

    None when redirect_url is not on this machine or its port is taken:
    pasting the address still works then.
    """
    parts = urlsplit(redirect_url)
    if parts.hostname not in _LOCAL_HOSTS:
        return None

    async def callback(request: web.Request) -> web.Response:
        """Hand the return address to login(); tell the user the outcome."""
        _set_once(returned, str(request.rel_url))
        if "code" in request.query:
            return web.Response(text="SolarEdge connected. You can close this tab.")
        return web.Response(text="SolarEdge did not grant access. See the terminal.")

    app = web.Application()
    app.router.add_get(parts.path or "/", callback)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        await web.TCPSite(runner, parts.hostname, parts.port or 80).start()
    except OSError as exc:
        await runner.cleanup()
        print(f"(Cannot listen on {parts.netloc}: {exc}. Paste the address instead.)")
        return None
    return runner


def _read_pasted_address(loop: asyncio.AbstractEventLoop, returned: asyncio.Future) -> None:
    """Feed the first non-empty stdin line into `returned`.

    A daemon thread, not asyncio.to_thread: input() cannot be cancelled,
    and a pool thread blocked in it would keep the process from exiting
    once the browser's return arrived instead.
    """
    def read() -> None:
        """Wait for the pasted address on stdin."""
        try:
            for line in sys.stdin:
                if line.strip():
                    loop.call_soon_threadsafe(_set_once, returned, line.strip())
                    return
        except (OSError, ValueError, RuntimeError):
            # No usable stdin (a service, a test), or the loop already closed.
            return

    threading.Thread(target=read, daemon=True).start()


def _set_once(future: asyncio.Future, value: str) -> None:
    """Resolve `future` unless the other input already did."""
    if not future.done():
        future.set_result(value)


async def _site_name(session: aiohttp.ClientSession, site_id: str, token: str) -> str | None:
    """Return the site's name as a check the new token works, or None."""
    url = f"{solaredge._BASE_URL}/sites/{site_id}"
    async with session.get(url, headers={"Authorization": f"Bearer {token}"}) as response:
        if response.status >= 400:
            print(f"Warning: the token was saved, but reading the site failed (HTTP {response.status}).")
            return None
        body = await response.json(content_type=None)
    return body.get("name") if isinstance(body, dict) else None


async def probe(dev: solaredge.SolarEdgeDevice) -> None:
    """Print each source's raw response, as the device would request it."""
    for source in solaredge._PARSERS:
        path, params = dev._request(source)
        print(f"--- {source}: GET /sites/{dev._site_id}/{path} {params or ''}")
        try:
            body = await dev._get(path, params)
        except (TimeoutError, aiohttp.ClientError, auth.AuthError,
                solaredge._ApiError, solaredge._RateLimited) as exc:
            print(f"failed: {type(exc).__name__}: {exc}\n")
            continue
        print(json.dumps(body, indent=2, ensure_ascii=False) + "\n")


def main(argv=None) -> int:
    """Parse arguments, run the command, return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=("login", "probe"), nargs="?", default="login")
    parser.add_argument("--config", metavar="FILE", required=True,
                        help="PHC system config holding the SolarEdge device")
    parser.add_argument("--device", metavar="ID", help="which SolarEdge device, if there are several")
    parser.add_argument("--no-browser", action="store_true",
                        help="only print the approval link (e.g. on a headless machine)")
    parser.add_argument("--timeout", type=float, default=300.0, metavar="SECONDS",
                        help="how long to wait for the approval (default 300)")
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    try:
        dev = find_device(args.config, args.device)
        if args.command == "probe":
            asyncio.run(probe(dev))
        else:
            print(asyncio.run(login(dev.params, not args.no_browser, args.timeout)))
    except (_LoginError, auth.AuthError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except (TimeoutError, aiohttp.ClientError) as exc:
        print(f"Error: cannot reach SolarEdge: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
