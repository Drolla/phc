"""OAuth 2.0 tokens for SolarEdge's Monitoring API v2 (Site Access).

Shared by SolarEdgeDevice and the one-time authorize command. The site
owner approves once in a browser (Authorization Code flow); from then on
the refresh token renews the access token without them. Per SolarEdge's
Authentication docs: access tokens last 2 hours, every refresh rotates the
refresh token, and a refresh token unused for 14 days expires.

The token file holds both tokens, the site they were issued for (Site
Access tokens are single-site) and an absolute wall-clock expiry, so it
stays valid across restarts.
"""

import asyncio
import json
import os
import time
from pathlib import Path
from urllib.parse import urlencode

import aiohttp

AUTHORIZE_URL = "https://connect.solaredge.com/authorize"
TOKEN_URL = "https://monitoringapi.solaredge.com/v2/oauth2/token"

# Refresh this long before expiry, so a token cannot lapse mid-request.
_EXPIRY_MARGIN = 60.0
# Assumed lifetime when a token response omits expires_in.
_DEFAULT_LIFETIME = 7200.0


class AuthError(Exception):
    """A token could not be obtained.

    `permanent`: retrying cannot help until the owner authorizes again (or
    the config is fixed), so callers back off instead of retrying per poll.
    """

    def __init__(self, message: str, permanent: bool = False):
        """Record whether only a new authorization can help."""
        super().__init__(message)
        self.permanent = permanent


def authorize_url(client_id: str) -> str:
    """Return the browser link asking the site owner for approval.

    Only client_id: SolarEdge always returns to the application's
    registered redirect URL and documents no state parameter.
    """
    return AUTHORIZE_URL + "?" + urlencode({"client_id": client_id})


async def exchange_code(session: aiohttp.ClientSession, client_id: str, client_secret: str,
                        code: str, site_id: str) -> dict:
    """Trade an authorization code for this site's first token pair."""
    body = await _request_tokens(session, client_id, client_secret,
                                 grant_type="authorization_code", code=code)
    return _tokens_from(body, site_id, None)


async def _request_tokens(session: aiohttp.ClientSession, client_id: str, client_secret: str,
                          **grant: str) -> dict:
    """POST one grant (JSON) to the token endpoint; return the response."""
    payload = {**grant, "client_id": client_id, "client_secret": client_secret}
    async with session.post(TOKEN_URL, json=payload) as response:
        try:
            body = await response.json(content_type=None)
        except ValueError:
            body = None
        if response.status < 400 and isinstance(body, dict) and body.get("access_token"):
            return body
        body = body if isinstance(body, dict) else {}
        detail = (body.get("error_description") or body.get("message") or body.get("error")
                  or f"HTTP {response.status}")
        # SolarEdge answers a refused grant (a used or expired code or
        # refresh token, a wrong client) with HTTP 400, deterministically;
        # 5xx and the like may pass.
        permanent = 400 <= response.status < 500
        raise AuthError(f"token request refused: {detail}", permanent=permanent)


def _tokens_from(body: dict, site_id: str, previous_refresh: str | None) -> dict:
    """Build the token-file record from a token response.

    SolarEdge rotates the refresh token on every refresh; should a
    response omit it, the old one is kept.
    """
    expires_in = float(body.get("expires_in") or _DEFAULT_LIFETIME)
    return {
        "site_id": str(site_id),
        "access_token": body["access_token"],
        "refresh_token": body.get("refresh_token") or previous_refresh,
        "expires_at": time.time() + expires_in,
    }


def load_tokens(path: str | Path) -> dict | None:
    """Return the token record in `path`, or None if there is none yet."""
    try:
        with open(path, encoding="utf-8") as f:
            tokens = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        raise AuthError(f"cannot read token file {path}: {exc}", permanent=True) from None
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        raise AuthError(f"token file {path} holds no access token", permanent=True)
    return tokens


def save_tokens(path: str | Path, tokens: dict) -> None:
    """Write the token record, readable by its owner only.

    Written to a temporary file and renamed over the old one: a crash
    mid-write must not lose the refresh token, which only a new browser
    approval could replace.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(tokens, f, indent=2)
    os.replace(tmp, path)


class TokenManager:
    """Valid access tokens from one token file, refreshed as needed.

    One per token file per system: devices sharing a file must refresh
    once between them, since a rotated refresh token invalidates the old
    one and two concurrent refreshes would lock each other out.
    """

    def __init__(self, token_file: str, client_id: str, client_secret: str):
        """Bind to one token file and the application's credentials."""
        self.token_file = token_file
        self._client_id = client_id
        self._client_secret = client_secret
        self._tokens: dict | None = None
        self._lock = asyncio.Lock()

    async def access_token(self, session: aiohttp.ClientSession, site_id: str,
                           rejected: str | None = None) -> str:
        """Return an access token for site_id, refreshed if due.

        `rejected` is a token the API just answered 401 to: it is replaced
        unless another caller already did so. Any failure drops the cached
        record, so the next call re-reads the file -- which picks up a
        fresh authorization made while PHC kept running.
        """
        async with self._lock:
            try:
                tokens = self._tokens or self._load()
                if str(tokens.get("site_id")) != str(site_id):
                    raise AuthError(f"token file {self.token_file} was authorized for site "
                                    f"{tokens.get('site_id')}, not {site_id}", permanent=True)
                expiring = float(tokens.get("expires_at") or 0) - time.time() < _EXPIRY_MARGIN
                if tokens["access_token"] == rejected or expiring:
                    tokens = await self._refresh(session, tokens)
            except AuthError:
                self._tokens = None
                raise
            self._tokens = tokens
            return tokens["access_token"]

    def _load(self) -> dict:
        """Read the token file; a missing one means not authorized yet."""
        tokens = load_tokens(self.token_file)
        if tokens is None:
            raise AuthError(f"not authorized yet: no token file at {self.token_file}", permanent=True)
        return tokens

    async def _refresh(self, session: aiohttp.ClientSession, tokens: dict) -> dict:
        """Renew the access token and persist the result immediately."""
        if not tokens.get("refresh_token"):
            raise AuthError("the token file has no refresh token", permanent=True)
        body = await _request_tokens(session, self._client_id, self._client_secret,
                                     grant_type="refresh_token", refresh_token=tokens["refresh_token"])
        renewed = _tokens_from(body, tokens["site_id"], tokens["refresh_token"])
        save_tokens(self.token_file, renewed)
        return renewed
