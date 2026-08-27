from __future__ import annotations

import hashlib
import secrets
import socket
import threading
import time
from http.cookies import SimpleCookie
from ipaddress import ip_address, ip_network

from starlette.types import ASGIApp, Receive, Scope, Send


ACCESS_COOKIE = "shuttersync_session"
ACCESS_TTL_SECONDS = 12 * 60 * 60


LOCAL_NETWORKS = tuple(
    ip_network(value)
    for value in (
        "127.0.0.0/8",
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


def is_local_network_address(value: str) -> bool:
    """Return whether a direct peer address belongs to this machine or its LAN."""
    try:
        address = ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in network for network in LOCAL_NETWORKS if address.version == network.version)


def is_loopback_address(value: str) -> bool:
    try:
        address = ip_address(value.split("%", 1)[0])
    except ValueError:
        return False
    if address.version == 6 and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


def local_ipv4_addresses() -> list[str]:
    """Return private/link-local LAN addresses without contacting a service."""
    addresses: set[str] = set()
    try:
        for entry in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addresses.add(str(entry[4][0]))
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("10.255.255.255", 1))
            addresses.add(str(probe.getsockname()[0]))
    except OSError:
        pass
    return sorted(
        address for address in addresses
        if is_local_network_address(address) and not is_loopback_address(address)
    )


_host_address_cache_lock = threading.Lock()
_host_address_cache: tuple[float, set[str]] = (0.0, set())


def is_host_address(value: str) -> bool:
    if is_loopback_address(value):
        return True
    global _host_address_cache
    now = time.monotonic()
    with _host_address_cache_lock:
        expiry, addresses = _host_address_cache
        if expiry <= now:
            addresses = set(local_ipv4_addresses())
            _host_address_cache = (now + 30, addresses)
    return value.split("%", 1)[0] in addresses


class LanAccessManager:
    """Issue expiring invitation tokens and HttpOnly-session credentials."""

    def __init__(self, ttl_seconds: int = ACCESS_TTL_SECONDS):
        self.ttl_seconds = ttl_seconds
        self._lock = threading.Lock()
        self._invites: dict[str, float] = {}
        self._sessions: dict[str, float] = {}

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _prune(self, now: float) -> None:
        self._invites = {key: expiry for key, expiry in self._invites.items() if expiry > now}
        self._sessions = {key: expiry for key, expiry in self._sessions.items() if expiry > now}

    def issue_invite(self, now: float | None = None) -> tuple[str, float]:
        current = time.time() if now is None else now
        token = secrets.token_urlsafe(32)
        expiry = current + self.ttl_seconds
        with self._lock:
            self._prune(current)
            self._invites[self._digest(token)] = expiry
        return token, expiry

    def claim(self, token: str, now: float | None = None) -> tuple[str, float] | None:
        current = time.time() if now is None else now
        with self._lock:
            self._prune(current)
            expiry = self._invites.pop(self._digest(token), None)
            if expiry is None:
                return None
            session = secrets.token_urlsafe(32)
            # A claimed browser session never outlives its invitation.
            self._sessions[self._digest(session)] = expiry
            return session, expiry

    def valid_session(self, session: str, now: float | None = None) -> bool:
        if not session:
            return False
        current = time.time() if now is None else now
        with self._lock:
            self._prune(current)
            return self._sessions.get(self._digest(session), 0) > current


lan_access = LanAccessManager()


class LanSessionMiddleware:
    """Require an expiring session on LAN peers; loopback remains the issuer UI."""

    def __init__(self, app: ASGIApp, manager: LanAccessManager = lan_access):
        self.app = app
        self.manager = manager

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            client = scope.get("client")
            address = str(client[0]) if client else ""
            path = str(scope.get("path") or "")
            if not is_host_address(address) and path != "/access":
                headers = {key.lower(): value for key, value in scope.get("headers", [])}
                cookie = SimpleCookie()
                try:
                    cookie.load(headers.get(b"cookie", b"").decode("latin-1"))
                except Exception:
                    cookie = SimpleCookie()
                morsel = cookie.get(ACCESS_COOKIE)
                if not morsel or not self.manager.valid_session(morsel.value):
                    if scope["type"] == "websocket":
                        await send({"type": "websocket.close", "code": 1008})
                    else:
                        body = b"A valid ShutterSync invitation is required. Scan the QR code shown on the host."
                        await send({
                            "type": "http.response.start", "status": 401,
                            "headers": [
                                (b"content-type", b"text/plain; charset=utf-8"),
                                (b"content-length", str(len(body)).encode("ascii")),
                                (b"cache-control", b"no-store"),
                            ],
                        })
                        await send({"type": "http.response.body", "body": body})
                    return
        await self.app(scope, receive, send)


class LocalNetworkOnlyMiddleware:
    """Reject direct HTTP peers outside loopback and private/link-local networks."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] in {"http", "websocket"}:
            client = scope.get("client")
            address = str(client[0]) if client else ""
            if not is_local_network_address(address):
                if scope["type"] == "websocket":
                    await send({"type": "websocket.close", "code": 1008})
                else:
                    body = b"ShutterSync is available only on the local network."
                    await send({
                        "type": "http.response.start",
                        "status": 403,
                        "headers": [
                            (b"content-type", b"text/plain; charset=utf-8"),
                            (b"content-length", str(len(body)).encode("ascii")),
                        ],
                    })
                    await send({"type": "http.response.body", "body": body})
                return
        await self.app(scope, receive, send)
