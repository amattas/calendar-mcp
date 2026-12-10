#!/usr/bin/env python3
"""Calendar MCP remote server: streamable HTTP with path-secret authentication.

With ``MCP_API_KEY`` set, MCP is served only at
``/app/{MCP_API_KEY}/{sha256(MD5_SALT + MCP_API_KEY)}/mcp``; ``/app/health`` is
public. Without a key the server is unauthenticated at ``/mcp`` and refuses to start
unless it binds a loopback address.

Run it with ``python -m src.server_remote``. The module builds no app on import:
``create_app()`` and ``run()`` are the only ways in, and both apply the key and bind
checks. Designed to run behind a TLS-terminating gateway when exposed beyond
loopback. Calendar services initialize lazily on the first authenticated MCP
request, so cold starts and health probes stay fast.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import re
import socket

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import Response
from fastmcp.server.http import HostOriginGuardMiddleware
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

# server loads .env/.env.local (without overriding the environment) and configures
# logging on import; it builds no HTTP app.
from . import server
from ._version import __version__
from .log_redaction import MIN_REDACTED_LENGTH, register_secrets

_REDACTED = "[REDACTED]"

logger = logging.getLogger(__name__)

HEALTH_PATH = "/app/health"
# Binding to all interfaces is required for container orchestration; HOST overrides
# it. Without MCP_API_KEY this default is refused (loopback only).
DEFAULT_HOST = "0.0.0.0"  # nosec B104
DEFAULT_PORT = 8080
# Delay before answering a 404 under /app/ (anti-brute-force).
TARPIT_SECONDS: float = 30.0
# Indirection so tests can observe the tarpit without waiting for it.
_sleep = asyncio.sleep

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "X-XSS-Protection": "1; mode=block",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store, no-cache, must-revalidate, private",
    "Content-Security-Policy": "default-src 'none'",
}
_STRIPPED_HEADERS = ("server", "x-powered-by")

# ASCII letters and digits, '-' and '_', with at least one letter or digit.
# fullmatch() with [...] classes: no Unicode letters/digits, no trailing newline.
_API_KEY_PATTERN = re.compile(r"[A-Za-z0-9_-]*[A-Za-z0-9][A-Za-z0-9_-]*")
_MIN_KEY_LENGTH = 16


def compute_api_key_hash(api_key: str, md5_salt: str = "") -> str:
    """Hex SHA-256 of ``MD5_SALT + key`` (of the key alone without a salt).

    The variable is called MD5_SALT for compatibility; no MD5 is involved.
    Same derivation as scripts/verify_auth.py.
    """
    return hashlib.sha256(f"{md5_salt}{api_key}".encode()).hexdigest()


def validate_api_key(api_key: str) -> None:
    """Exit unless the key is ASCII ``[A-Za-z0-9_-]`` only; warn on short keys.

    The message never echoes the key.
    """
    if not _API_KEY_PATTERN.fullmatch(api_key):
        raise SystemExit(
            "MCP_API_KEY contains invalid characters. Use only ASCII letters, digits, "
            "'-' and '_', with at least one letter or digit "
            "(for example: openssl rand -hex 32)."
        )
    if len(api_key) < MIN_REDACTED_LENGTH:
        logger.warning(
            "MCP_API_KEY is too short, and log redaction is disabled for a key under "
            "%d characters (it would mask ordinary words), so the key can appear in "
            "logs. Use at least 32 random characters (for example: openssl rand -hex "
            "32).",
            MIN_REDACTED_LENGTH,
        )
    elif len(api_key) < _MIN_KEY_LENGTH:
        logger.warning(
            "MCP_API_KEY is too short. Use at least 32 random characters "
            "(for example: openssl rand -hex 32)."
        )


def normalize_host(host: str) -> str:
    """The HOST setting as it is checked, bound and logged; apply it exactly once.

    Surrounding whitespace and one pair of brackets around an IPv6 literal are
    dropped (uvicorn takes ``::1``, not ``[::1]``) and names are lowercased, so the
    address the loopback check accepts is exactly the one uvicorn binds. Applying
    it twice would turn ``[[::1]]`` into ``::1``; run() applies it once, and
    is_loopback_host() and create_app() take its result as is.
    """
    host = host.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    return host.lower()


def is_loopback_host(host: str) -> bool:
    """True for ``localhost`` and loopback IP literals (127.0.0.0/8, ::1).

    ``host`` is the normalized bind address (normalize_host). IPv4-mapped IPv6
    (``::ffff:127.0.0.1``) is refused: Python calls it loopback, but binding it
    depends on the platform's dual-stack settings. A zone id (``::1%lo0``) is
    refused: loopback never needs one, and it makes the logged URL invalid.
    Shorthand IPv4 (``127.1``), ``localhost.`` and anything still bracketed are
    refused too: the check accepts only what it can prove is loopback.
    """
    if host == "localhost":
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and (
        address.ipv4_mapped is not None or address.scope_id is not None
    ):
        return False
    return address.is_loopback


class SecurityHeadersMiddleware:
    """Sets the security headers on every response start (streaming included)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    headers[name] = value
                for name in _STRIPPED_HEADERS:
                    if name in headers:
                        del headers[name]
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _ServiceState:
    """Lazy, lock-guarded one-time initialization of the calendar services."""

    def __init__(self) -> None:
        self.initialized = False
        self._lock = asyncio.Lock()

    async def ensure_initialized(self) -> bool:
        if self.initialized:
            return True
        async with self._lock:
            # Re-check under the lock: another request may have initialized meanwhile.
            if not self.initialized:
                logger.info("Lazy initializing services on first request...")
                try:
                    # Blocking feed fetches run in a thread so health stays responsive.
                    await asyncio.to_thread(server.initialize_services)
                except Exception as exc:
                    logger.error(
                        "Service initialization failed (%s); retrying on the next "
                        "request",
                        type(exc).__name__,
                    )
                    return False
                self.initialized = True
                logger.info("Services initialized successfully")
        return True


class _LazyInitApp:
    """Wraps the mounted MCP app: initializes services on its first request.

    It sits inside the mount, so only requests the router has matched to the
    authenticated prefix (or to "/" without a key) trigger initialization, and
    without a key only after the Host/Origin guard around the whole app accepted
    them. A wrong guess is tarpitted, and a DNS-rebinding request rejected, without
    touching the calendar feeds. 503 if initialization fails.
    """

    def __init__(self, app: ASGIApp, state: _ServiceState) -> None:
        self.app = app
        self.state = state

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not await self.state.ensure_initialized():
            await Response(status_code=503)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_app(
    api_key: str | None,
    md5_salt: str = "",
    *,
    host: str = DEFAULT_HOST,
    host_setting: str | None = None,
) -> FastAPI:
    """Build the ASGI app.

    With a key, MCP is served only under ``/app/{key}/{hash}/mcp``. Without one it is
    served unauthenticated at ``/mcp``, and only if ``host`` (the normalized bind
    address, see normalize_host) is a loopback address; otherwise this raises
    SystemExit with a message for stderr quoting ``host_setting`` (HOST as typed).
    """
    if api_key:
        validate_api_key(api_key)
        if md5_salt:
            logger.info("MCP_API_KEY is set - path authentication with salted hash")
        else:
            logger.warning(
                "MCP_API_KEY is set but MD5_SALT is not - using an unsalted hash"
            )
        api_key_hash = compute_api_key_hash(api_key, md5_salt)
        # Encoded spellings need no entry: the filter also checks decoded text.
        register_secrets(api_key, api_key_hash)
        mount_path = f"/app/{api_key}/{api_key_hash}"
    else:
        if not is_loopback_host(host):
            raise SystemExit(
                "Refusing to start: MCP_API_KEY is not set and "
                f"HOST={host if host_setting is None else host_setting!r} is not "
                "a loopback address. Set MCP_API_KEY (and MD5_SALT) to serve on this "
                "address, or set HOST=127.0.0.1 (or ::1, localhost) to serve "
                "unauthenticated on loopback only."
            )
        logger.warning(
            "MCP_API_KEY not set - serving UNAUTHENTICATED on loopback address %s", host
        )
        mount_path = ""

    # The MCP app's own Host/Origin guard stays off: without a key the guard wraps
    # the whole app instead (below), so it also covers health and the 404 handler
    # and answers before lazy initialization.
    services = _ServiceState()
    mcp_app = server.mcp.http_app(stateless_http=True, host_origin_protection=False)
    # A trailing-slash redirect would echo the key and hash in a Location header.
    mcp_app.router.redirect_slashes = False

    app = FastAPI(
        title="Calendar MCP Remote Server",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        redirect_slashes=False,  # see above: no Location header with the secrets
        lifespan=mcp_app.lifespan,  # REQUIRED: runs the MCP session manager
    )
    if not api_key:
        # DNS-rebinding guard for the keyless (loopback-only) server: a Host that is
        # not loopback gets 421, a foreign or "null" Origin 403, on every path.
        # "strict" because a keyless server always binds loopback. With a key the
        # path secret covers this, and a reverse proxy forwards the public Host.
        app.add_middleware(HostOriginGuardMiddleware, mode="strict")
    # Added last, so outermost: the guard's 421/403 carry the headers too.
    app.add_middleware(SecurityHeadersMiddleware)

    # Public and unauthenticated; must stay fast (no service initialization) for
    # container health probes during cold starts. No secret, path or error text, and
    # no state (whether the server has been used is not public information).
    @app.get(HEALTH_PATH)
    async def health_check() -> dict[str, object]:
        return {"status": "healthy", "server": server.mcp.name, "version": __version__}

    app.mount(mount_path or "/", _LazyInitApp(mcp_app, services))

    async def not_found_handler(request: Request, exc: Exception) -> Response:
        path = request.url.path
        if mount_path and path.startswith("/app/") and path != HEALTH_PATH:
            # The path is never logged: a near-miss can carry the real key or hash.
            logger.warning(
                "Invalid authentication path attempted from %s",
                request.client.host if request.client else "unknown",
            )
            await _sleep(TARPIT_SECONDS)
        # Empty body, so an upstream proxy can render its own 404 page.
        return Response(status_code=404)

    app.add_exception_handler(404, not_found_handler)
    return app


def _ensure_bindable(host: str, port: int, host_setting: str | None = None) -> None:
    """Exit 1 with a clear message unless ``host``/``port`` can be bound now.

    ``host`` is the normalized bind address. Every address it resolves to is
    test-bound, as uvicorn binds them all (``localhost`` is 127.0.0.1 and ::1).
    This catches what the loopback check cannot know: a 127.x address the OS has
    not configured (macOS has only 127.0.0.1), ::1 without IPv6, a port in use, a
    name that cannot be encoded (a label over 63 characters).
    """
    try:
        infos = socket.getaddrinfo(
            host, port, type=socket.SOCK_STREAM, flags=socket.AI_PASSIVE
        )
        for family, kind, proto, _, address in infos:
            with socket.socket(family, kind, proto) as probe:
                probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:  # as asyncio's create_server does
                    probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                probe.bind(address)
    except (OSError, UnicodeError, ValueError) as exc:
        reason = (
            exc.strerror
            if isinstance(exc, OSError) and exc.strerror
            else f"invalid address ({type(exc).__name__})"
        )
        raise SystemExit(
            f"Cannot bind HOST={host if host_setting is None else host_setting!r} "
            f"PORT={port}: {reason}. Set HOST and PORT to an address and free port "
            "of this machine."
        ) from None


def _port_from_env() -> int:
    raw = os.getenv("PORT") or str(DEFAULT_PORT)
    try:
        port = int(raw)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise SystemExit(f"PORT must be an integer from 1 to 65535, got {raw!r}.")
    return port


def run() -> None:
    """Serve MCP over streamable HTTP, configured from the environment."""
    # Normalized exactly once; that one value is checked, bound and logged, and
    # messages quote the setting as typed.
    host_setting = os.getenv("HOST", "")
    host = normalize_host(host_setting)
    if not host:  # unset, empty or whitespace only all mean the default
        host_setting = host = DEFAULT_HOST
    port = _port_from_env()
    api_key = os.getenv("MCP_API_KEY") or None
    app = create_app(
        api_key, os.getenv("MD5_SALT", ""), host=host, host_setting=host_setting
    )
    _ensure_bindable(host, port, host_setting)

    display_host = f"[{host}]" if ":" in host else host
    base = f"http://{display_host}:{port}"
    if api_key:
        logger.info("MCP endpoint: %s/app/%s/%s/mcp", base, _REDACTED, _REDACTED)
        logger.info("Use scripts/verify_auth.py to calculate the endpoint URL")
        logger.warning(
            "Keep the API key secret and terminate TLS in front of this server"
        )
    else:
        logger.info("MCP endpoint (UNAUTHENTICATED): %s/mcp", base)
    logger.info("Health check (public): %s%s", base, HEALTH_PATH)
    if not os.getenv("ICAL_FEED_CONFIGS"):
        logger.warning("No iCalendar feeds configured (ICAL_FEED_CONFIGS)")
    logger.info("Services will initialize lazily on first MCP request")

    uvicorn.run(
        app,
        host=host,
        port=port,
        loop="uvloop",
        http="httptools",
        log_level="warning",
        access_log=False,  # request targets carry the key
        server_header=False,
        date_header=False,
        # Tarpitted requests would otherwise hold shutdown for TARPIT_SECONDS.
        timeout_graceful_shutdown=10,
    )


if __name__ == "__main__":
    run()
