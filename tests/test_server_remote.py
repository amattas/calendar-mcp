"""Tests for src.server_remote: path-secret auth, bind policy, headers and logs.

Isolated from real configuration: the variables the server reads are removed, the
calendar services are never initialized (a recorder replaces them) and the tarpit
never sleeps. Keys and salts are throwaway values generated per run.
"""

from __future__ import annotations

import hashlib
import io
import logging
import os
import secrets
import socket
import subprocess
import sys
import urllib.parse
from collections.abc import Iterator
from contextlib import contextmanager
from http import HTTPStatus
from pathlib import Path
from typing import Any

import pytest
from starlette.testclient import TestClient
from uvicorn.logging import TRACE_LOG_LEVEL, AccessFormatter, DefaultFormatter
from uvicorn.middleware.message_logger import MessageLoggerMiddleware
from uvicorn.protocols.utils import get_client_addr, get_path_with_query_string

from src import log_redaction, server, server_remote
from src._version import __version__

KEY = "k" + secrets.token_hex(16) + "-_" + secrets.token_hex(4)
SALT = secrets.token_hex(12)


def sha256_hex(text: str) -> str:
    """The documented recipe: printf '%s' "$MD5_SALT$MCP_API_KEY" | shasum -a 256."""
    return hashlib.sha256(text.encode()).hexdigest()


HASH = sha256_hex(SALT + KEY)
PREFIX = f"/app/{KEY}/{HASH}"
MCP_PATH = f"{PREFIX}/mcp"
HEALTH = "/app/health"
SERVER_NAME = "CalendarMCP"
R = "[REDACTED]"

# Every variable the server or its services read that could carry real settings.
SERVER_ENV = (
    "MCP_API_KEY",
    "MD5_SALT",
    "HOST",
    "PORT",
    "DEBUG",
    "ICAL_FEED_CONFIGS",
    "DATABASE_URL",
    "CACHE_BACKEND",
)

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "0"},
    },
}
MCP_HEADERS = {"Accept": "application/json, text/event-stream"}

EXPECTED_SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "x-xss-protection": "1; mode=block",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store, no-cache, must-revalidate, private",
    "content-security-policy": "default-src 'none'",
}


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in SERVER_ENV:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def init_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Calendar services are never really initialized (no feeds, no network)."""
    calls: list[int] = []
    monkeypatch.setattr("src.server.initialize_services", lambda: calls.append(1))
    return calls


@pytest.fixture(autouse=True)
def tarpit_calls(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """The tarpit sleep records its duration instead of waiting."""
    calls: list[float] = []

    async def record(seconds: float) -> None:
        calls.append(seconds)

    monkeypatch.setattr(server_remote, "_sleep", record)
    return calls


@contextmanager
def running(
    api_key: str | None = KEY,
    salt: str = SALT,
    host: str = "127.0.0.1",
    base_url: str = "http://testserver",
) -> Iterator[TestClient]:
    app = server_remote.create_app(api_key, salt, host=host)
    with TestClient(app, base_url=base_url, raise_server_exceptions=False) as client:
        yield client


def assert_no_secrets(response: Any) -> None:
    exposed = response.text + repr(response.headers.multi_items())
    assert KEY not in exposed
    assert HASH[:8] not in exposed
    assert "location" not in response.headers


def assert_security_headers(response: Any) -> None:
    for name, value in EXPECTED_SECURITY_HEADERS.items():
        assert response.headers.get(name) == value, name
    assert "server" not in response.headers
    assert "x-powered-by" not in response.headers


@pytest.mark.parametrize(
    ("server_salt", "client_salt", "status"),
    [
        ("", "", 200),
        (SALT, SALT, 200),
        (SALT, "", 404),
        ("", SALT, 404),
        (SALT, SALT + "x", 404),
    ],
    ids=["unsalted", "salted", "salt-dropped", "salt-added", "salt-changed"],
)
def test_salt_is_part_of_the_path_secret(
    tarpit_calls: list[float], server_salt: str, client_salt: str, status: int
) -> None:
    path = f"/app/{KEY}/{sha256_hex(client_salt + KEY)}/mcp"
    with running(salt=server_salt) as client:
        response = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == status
    assert (SERVER_NAME in response.text) is (status == 200)
    assert tarpit_calls == ([] if status == 200 else [30.0])
    assert server_remote.compute_api_key_hash(KEY, server_salt) == sha256_hex(
        server_salt + KEY
    )


@pytest.mark.parametrize(
    ("method", "path", "status", "tarpitted"),
    [
        ("POST", MCP_PATH, 200, False),
        ("POST", f"/app/wrong-key-0123456789/{HASH}/mcp", 404, True),
        ("POST", f"/app/{KEY}/{'0' * 64}/mcp", 404, True),
        ("POST", f"/app/{KEY}/{HASH[:-1]}/mcp", 404, True),
        ("POST", f"/app/{HASH}/{KEY}/mcp", 404, True),
        ("POST", f"/app/{KEY}/mcp", 404, True),
        ("POST", PREFIX, 404, True),
        ("POST", f"/app/{KEY}/", 404, True),
        ("POST", "/app/health/", 404, True),
        # Past the secret: the caller has proven it, so a 404 here is not tarpitted.
        ("POST", f"{MCP_PATH}/", 404, False),
        ("POST", f"{PREFIX}/", 404, False),
        ("POST", "/mcp", 404, False),
        ("GET", "/", 404, False),
        ("GET", MCP_PATH, 405, False),
        ("POST", "/app/health", 405, False),
    ],
    ids=[
        "valid",
        "wrong-key",
        "wrong-hash",
        "truncated-hash",
        "swapped",
        "missing-hash",
        "prefix-without-slash",
        "key-trailing-slash",
        "health-trailing-slash",
        "mcp-trailing-slash",
        "prefix-trailing-slash",
        "unauthenticated-endpoint-absent",
        "root",
        "mcp-get-stream",
        "health-post",
    ],
)
def test_routing_auth_and_response_hygiene(
    tarpit_calls: list[float],
    init_calls: list[int],
    method: str,
    path: str,
    status: int,
    tarpitted: bool,
) -> None:
    with running() as client:
        response = client.request(method, path, json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == status
    assert tarpit_calls == ([30.0] if tarpitted else [])
    # Only a request that carries both secrets may initialize the calendar services.
    assert init_calls == ([1] if path.startswith(f"{PREFIX}/") else [])
    assert_security_headers(response)
    assert_no_secrets(response)
    if status == 200:
        assert SERVER_NAME in response.text
    if tarpitted:
        assert response.content == b""


def test_failed_initialization_is_a_bare_503_and_retried(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    outcomes = [RuntimeError(f"feed error for {MCP_PATH}"), None]

    def initialize() -> None:
        outcome = outcomes.pop(0)
        if outcome is not None:
            raise outcome

    monkeypatch.setattr("src.server.initialize_services", initialize)
    caplog.set_level(logging.INFO)
    with running() as client:
        first = client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS)
        second = client.post(MCP_PATH, json=INITIALIZE, headers=MCP_HEADERS)
    assert (first.status_code, first.content) == (503, b"")
    assert_security_headers(first)
    assert second.status_code == 200
    assert "RuntimeError" in caplog.text
    assert_no_secret_runs(caplog.text)


@pytest.mark.parametrize("api_key", [KEY, None], ids=["keyed", "no-key"])
def test_health_is_public_and_minimal(
    api_key: str | None, tarpit_calls: list[float], init_calls: list[int]
) -> None:
    with running(api_key=api_key) as client:
        response = client.get("/app/health")
    assert response.status_code == 200
    # No "initialized": an unauthenticated caller must not learn whether it was used.
    assert response.json() == {
        "status": "healthy",
        "server": SERVER_NAME,
        "version": __version__,
    }
    assert_security_headers(response)
    assert_no_secrets(response)
    assert tarpit_calls == []
    assert init_calls == []


@pytest.mark.parametrize(
    ("candidate", "outcome"),
    [
        ("bad/key-0123456789abcdef", "exit"),
        ("has space-0123456789abcdef", "exit"),
        ("dots.key.0123456789abcdef", "exit"),
        ("pct%2e%2e0123456789abcdef", "exit"),
        ("newline0123456789abcdef\n", "exit"),
        ("unicodeé٣-0123456789abcdef", "exit"),
        ("fullwidth１２３0123456789abcdef", "exit"),
        ("---___", "exit"),
        ("short-key", "warn"),
        ("k-1234", "warn-unredacted"),
        (KEY, "ok"),
    ],
    ids=[
        "slash",
        "space",
        "dots",
        "percent",
        "trailing-newline",
        "non-ascii-letter-digit",
        "fullwidth-digits",
        "no-alnum",
        "short-redacted",
        "below-redaction-minimum",
        "valid",
    ],
)
def test_api_key_validation(
    caplog: pytest.LogCaptureFixture, candidate: str, outcome: str
) -> None:
    caplog.set_level(logging.INFO)
    if outcome == "exit":
        with pytest.raises(SystemExit) as exc:
            server_remote.create_app(candidate, SALT, host="0.0.0.0")
        message = str(exc.value.code)
        assert "MCP_API_KEY" in message
        assert candidate.strip() not in message
        assert candidate.strip() not in caplog.text
        return
    server_remote.create_app(candidate, SALT, host="0.0.0.0")
    warnings = caplog.text
    assert ("too short" in warnings) is outcome.startswith("warn")
    # A key under the redaction minimum would mangle every log line, so it is not
    # registered, and the warning says so; the hash is registered either way.
    assert ("log redaction is disabled" in warnings) is (outcome == "warn-unredacted")
    assert candidate not in warnings
    hash_ = sha256_hex(SALT + candidate)
    logging.getLogger("probe.key").warning("key=%s hash=%s", candidate, hash_)
    probe = caplog.records[-1].getMessage()
    assert hash_ not in probe
    assert (candidate in probe) is (outcome == "warn-unredacted")


@pytest.mark.parametrize(
    ("api_key", "host", "mcp_status"),
    [
        (None, "0.0.0.0", None),
        (None, "::", None),
        (None, "192.168.1.10", None),
        (None, "calendar.example.com", None),
        ("", "0.0.0.0", None),
        # IPv4-mapped loopback is loopback to ipaddress but not reliably bindable.
        (None, "::ffff:127.0.0.1", None),
        (None, "127.1", None),
        (None, "localhost.", None),
        # Normalized exactly once: one pair of brackets, no zone id.
        (None, "[[::1]]", None),
        (None, "::1%lo0", None),
        (None, "[::1%lo0]", None),
        (None, "127.0.0.1", 200),
        (None, " 127.0.0.1 ", 200),
        (None, "127.10.0.1", 200),
        (None, "::1", 200),
        (None, "[::1]", 200),
        (None, "localhost", 200),
        (None, "LOCALHOST", 200),
        (KEY, "0.0.0.0", 404),
    ],
    ids=[
        "no-key-any-v4",
        "no-key-any-v6",
        "no-key-lan",
        "no-key-hostname",
        "empty-key-any",
        "no-key-v4-mapped",
        "no-key-short-v4",
        "no-key-localhost-dot",
        "no-key-double-bracketed",
        "no-key-v6-zone",
        "no-key-v6-zone-bracketed",
        "no-key-v4-loopback",
        "no-key-v4-loopback-spaces",
        "no-key-v4-loopback-range",
        "no-key-v6-loopback",
        "no-key-v6-bracketed",
        "no-key-localhost",
        "no-key-localhost-upper",
        "key-any",
    ],
)
def test_bind_policy_without_key_is_loopback_only(
    caplog: pytest.LogCaptureFixture,
    api_key: str | None,
    host: str,
    mcp_status: int | None,
) -> None:
    # As run() does: the HOST setting is normalized once, and that value is checked
    # (and bound); messages quote the setting as typed.
    bind_host = server_remote.normalize_host(host)
    if mcp_status is None:
        with pytest.raises(SystemExit) as exc:
            server_remote.create_app(api_key, SALT, host=bind_host, host_setting=host)
        message = str(exc.value.code)
        assert "MCP_API_KEY" in message and repr(host) in message
        return
    if api_key is None and bind_host != "127.10.0.1":
        # Every accepted spelling binds as run() would bind it (127.x other than
        # 127.0.0.1 binds only where the OS configured it, e.g. not on macOS; run()
        # then exits 1, see test_run_exits_1_when_it_cannot_bind).
        server_remote._ensure_bindable(bind_host, 0)
    with (
        caplog.at_level(logging.WARNING),
        running(api_key=api_key, host=bind_host) as client,
    ):
        response = client.post("/mcp", json=INITIALIZE, headers=MCP_HEADERS)
    assert response.status_code == mcp_status
    assert ("UNAUTHENTICATED" in caplog.text) is (api_key is None)
    if mcp_status == 200:
        assert SERVER_NAME in response.text
        assert_security_headers(response)


@pytest.mark.parametrize(
    ("api_key", "path", "headers", "status"),
    [
        (None, None, {"Host": "127.0.0.1:8080"}, 200),
        (
            None,
            None,
            {"Host": "localhost:8080", "Origin": "http://localhost:3000"},
            200,
        ),
        (None, None, {"Host": "attacker.example"}, 421),
        (
            None,
            None,
            {"Host": "127.0.0.1:8080", "Origin": "https://attacker.example"},
            403,
        ),
        # Without a key the guard wraps the whole app: health and 404s too.
        (None, HEALTH, {"Host": "attacker.example"}, 421),
        (
            None,
            HEALTH,
            {"Host": "127.0.0.1:8080", "Origin": "https://attacker.example"},
            403,
        ),
        (None, "/nope", {"Host": "attacker.example"}, 421),
        # With a key the path secret does the job; a local reverse proxy may forward
        # the public Host header.
        (KEY, None, {"Host": "calendar.example.com"}, 200),
        (KEY, HEALTH, {"Host": "calendar.example.com"}, 200),
    ],
    ids=[
        "loopback-host",
        "loopback-origin",
        "rebound-host",
        "foreign-origin",
        "health-rebound-host",
        "health-foreign-origin",
        "unknown-path-rebound-host",
        "keyed-proxied",
        "keyed-health-proxied",
    ],
)
def test_host_origin_guard_only_without_key(
    init_calls: list[int],
    api_key: str | None,
    path: str | None,
    headers: dict[str, str],
    status: int,
) -> None:
    path = path or (MCP_PATH if api_key else "/mcp")
    with running(api_key=api_key, base_url="http://127.0.0.1:8080") as client:
        if path == HEALTH:
            response = client.get(path, headers=headers)
        else:
            response = client.post(
                path, json=INITIALIZE, headers={**MCP_HEADERS, **headers}
            )
    assert response.status_code == status
    assert_security_headers(response)
    # Only an accepted MCP request initializes the calendar services; a request the
    # guard rejects never does.
    is_mcp = path.endswith("/mcp")
    assert init_calls == ([1] if status == 200 and is_mcp else [])


@pytest.mark.parametrize(
    ("env", "host", "port"),
    [
        ({"MCP_API_KEY": KEY, "MD5_SALT": SALT}, "0.0.0.0", 8080),
        (
            {"MCP_API_KEY": KEY, "MD5_SALT": SALT, "HOST": "", "PORT": ""},
            "0.0.0.0",
            8080,
        ),
        ({"MCP_API_KEY": KEY, "HOST": "   "}, "0.0.0.0", 8080),
        ({"MCP_API_KEY": KEY, "HOST": "10.1.2.3", "PORT": "9001"}, "10.1.2.3", 9001),
        ({"HOST": "127.0.0.1"}, "127.0.0.1", 8080),
        ({"HOST": "[::1]"}, "::1", 8080),
        ({"HOST": "LOCALHOST"}, "localhost", 8080),
    ],
    ids=[
        "keyed-defaults",
        "empty-means-default",
        "whitespace-means-default",
        "keyed-lan",
        "no-key-loopback",
        "no-key-v6-bracketed",
        "no-key-localhost-upper",
    ],
)
def test_run_reads_env_and_never_logs_secrets(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    env: dict[str, str],
    host: str,
    port: int,
) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls: list[dict[str, Any]] = []
    probes: list[tuple[str, int]] = []
    monkeypatch.setattr(
        server_remote.uvicorn, "run", lambda app, **kwargs: calls.append(kwargs)
    )
    monkeypatch.setattr(
        server_remote, "_ensure_bindable", lambda h, p, *_: probes.append((h, p))
    )
    caplog.set_level(logging.INFO)
    server_remote.run()
    [kwargs] = calls
    assert (kwargs["host"], kwargs["port"]) == (host, port)
    assert probes == [(host, port)]  # the address checked is the address bound
    assert (kwargs["loop"], kwargs["http"]) == ("uvloop", "httptools")
    assert kwargs["access_log"] is False
    assert kwargs["server_header"] is False
    assert "MCP endpoint" in caplog.text
    display = f"[{host}]" if ":" in host else host
    assert f"http://{display}:{port}/" in caplog.text  # well-formed, never [[::1]]
    if "MCP_API_KEY" in env:
        hash_ = server_remote.compute_api_key_hash(KEY, env.get("MD5_SALT", ""))
        assert f"/app/{R}/{R}/mcp" in caplog.text
        assert KEY not in caplog.text
        assert hash_[:8] not in caplog.text


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"HOST": "127.0.0.1"}, "Cannot bind HOST='127.0.0.1'"),
        # localhost is every address it resolves to: one taken is enough to refuse.
        ({"HOST": "localhost"}, "Cannot bind HOST='localhost'"),
        # A label over 63 characters: the IDNA codec raises, never a traceback.
        ({"MCP_API_KEY": KEY, "HOST": "a" * 64 + ".example"}, "Cannot bind HOST="),
        # Refused as typed, never as a once-more-normalized host.
        ({"HOST": "[[::1]]"}, "MCP_API_KEY is not set and HOST='[[::1]]'"),
        ({"HOST": "::1%lo0"}, "MCP_API_KEY is not set and HOST='::1%lo0'"),
        # Whitespace only is unset: the default is what is checked (and refused).
        ({"HOST": "   "}, "MCP_API_KEY is not set and HOST='0.0.0.0'"),
    ],
    ids=[
        "taken-v4",
        "localhost-v4-taken",
        "label-too-long",
        "double-bracketed",
        "zone",
        "whitespace-means-default",
    ],
)
def test_run_exits_1_when_it_cannot_bind(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str], expected: str
) -> None:
    # A port held by a listening socket of this test: uvicorn would fail to bind it
    # with its own exit code; run() refuses first with the documented exit 1.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        held.listen()
        port = held.getsockname()[1]
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        monkeypatch.setenv("PORT", str(port))
        monkeypatch.setattr(server_remote.uvicorn, "run", pytest.fail)
        with pytest.raises(SystemExit) as exc:
            server_remote.run()
    assert expected in str(exc.value.code)


def _minimal_env(**overrides: str) -> dict[str, str]:
    """Only what the interpreter needs: no inherited configuration or credentials."""
    env = {"PATH": os.environ.get("PATH", ""), "PYTHONDONTWRITEBYTECODE": "1"}
    env.update(overrides)
    return env


ENTRY = ["-m", "src.server_remote"]
# uvicorn's CLI with the import string the Docker image used before the factory.
UVICORN_CLI = ["-m", "uvicorn", "src.server_remote:app", "--host", "0.0.0.0"]


@pytest.mark.parametrize(
    ("argv", "env", "code", "expected"),
    [
        # The refusal names the default bind address and says what to set.
        (
            ENTRY,
            {},
            1,
            ("MCP_API_KEY is not set", "'0.0.0.0'", "HOST=127.0.0.1"),
        ),
        (
            ENTRY,
            {"HOST": "10.1.2.3", "MCP_API_KEY": ""},
            1,
            ("MCP_API_KEY is not set", "'10.1.2.3'"),
        ),
        (
            ENTRY,
            {"HOST": "127.0.0.1", "MCP_API_KEY": "bad/key-0123456789abcdef"},
            1,
            ("invalid characters",),
        ),
        (ENTRY, {"HOST": "127.0.0.1", "PORT": "eighty"}, 1, ("PORT must be",)),
        # Refused with the standard exit 1, never a bind failure (uvicorn's exit 3).
        (ENTRY, {"HOST": "::ffff:127.0.0.1"}, 1, ("MCP_API_KEY is not set",)),
        # The module has no ASGI app to import: uvicorn's CLI cannot skip the checks.
        (UVICORN_CLI, {"MCP_API_KEY": KEY}, 3, ('Attribute "app" not found',)),
    ],
    ids=[
        "no-key-default-host",
        "empty-key-lan",
        "bad-key",
        "bad-port",
        "no-key-v4-mapped",
        "uvicorn-cli",
    ],
)
def test_entry_point_refuses_to_start(
    tmp_path: Path,
    argv: list[str],
    env: dict[str, str],
    code: int,
    expected: tuple[str, ...],
) -> None:
    # tmp_path as the working directory: no .env file is loaded.
    result = subprocess.run(
        [sys.executable, *argv],
        check=False,
        cwd=tmp_path,
        env=_minimal_env(**env),
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == code
    for text in expected:
        assert text in result.stderr
    assert "Traceback" not in result.stderr
    if env.get("MCP_API_KEY"):
        assert env["MCP_API_KEY"] not in result.stderr


@pytest.mark.parametrize(
    "env",
    [{}, {"FASTMCP_TRANSPORT": "http", "FASTMCP_HOST": "0.0.0.0"}],
    ids=["plain", "transport-env-set"],
)
def test_stdio_entry_point_never_serves_http(
    monkeypatch: pytest.MonkeyPatch, env: dict[str, str]
) -> None:
    # src/server.py loads .env files into the environment, so FASTMCP_* there must not
    # turn the stdio entry point into an unauthenticated HTTP server.
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    monkeypatch.setattr(
        server.mcp, "run", lambda *args, **kwargs: calls.append((args, kwargs))
    )
    server.main()
    assert calls == [((), {"transport": "stdio"})]


class UvicornAccessLog:
    """Logs each request exactly as uvicorn's HTTP protocols do (`--access-log`)."""

    last_target = ""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_and_log(message: Any) -> None:
            if message["type"] == "http.response.start":
                target = get_path_with_query_string(scope)
                UvicornAccessLog.last_target = target
                logging.getLogger("uvicorn.access").info(
                    '%s - "%s %s HTTP/%s" %d',
                    get_client_addr(scope),
                    scope["method"],
                    target,
                    scope["http_version"],
                    message["status"],
                )
            await send(message)

        await self.app(scope, receive, send_and_log)


def _encoded(text: str, times: int = 1) -> str:
    encoded = "".join(f"%{b:02X}" for b in text.encode())
    for _ in range(times - 1):
        encoded = encoded.replace("%", "%25")
    return encoded


def _runs(secret: str, length: int = 12) -> set[str]:
    folded = secret.casefold()
    return {folded[i : i + length] for i in range(len(folded) - length + 1)}


SECRET_RUNS = _runs(KEY) | _runs(HASH)


def assert_no_secret_runs(text: str) -> None:
    """No 12-character run of the key or hash, in any case, after up to 3 decodes."""
    forms = [text]
    for _ in range(3):
        forms.append(urllib.parse.unquote(forms[-1]))
    for form in forms:
        folded = form.casefold()
        assert not [run for run in SECRET_RUNS if run in folded], form


@pytest.mark.parametrize(
    ("path", "status", "logged"),
    [
        (MCP_PATH, 200, R),
        (f"/app/{_encoded(KEY)}/{HASH}/mcp", 200, R),
        (f"/%2561pp/{_encoded(KEY, times=2)}/{_encoded(HASH, times=2)}/mcp", 200, R),
        (f"/app/{KEY[:-1]}/{HASH}/mcp", 404, R),
        (f"/app/health?x={KEY}", 405, R),
        ("/app/health", 405, "/app/health"),
    ],
    ids=[
        "exact",
        "key-encoded",
        "double-encoded",
        "key-truncated",
        "health-query",
        "health",
    ],
)
def test_uvicorn_request_lines_never_log_secrets(
    caplog: pytest.LogCaptureFixture, path: str, status: int, logged: str
) -> None:
    caplog.set_level(logging.INFO)
    caplog.set_level(TRACE_LOG_LEVEL, logger="uvicorn.asgi")
    app = server_remote.create_app(KEY, SALT)
    traced = MessageLoggerMiddleware(UvicornAccessLog(app))  # type: ignore[arg-type]
    with TestClient(traced, raise_server_exceptions=False) as client:
        response = client.post(path, json=INITIALIZE, headers=MCP_HEADERS)
        target = UvicornAccessLog.last_target
        logging.getLogger("uvicorn.error").info(
            '%s - "WebSocket %s" 403', "testclient:50000", target
        )
    access = AccessFormatter('%(client_addr)s - "%(request_line)s" %(status_code)s')
    default = DefaultFormatter("%(levelprefix)s %(message)s", use_colors=False)
    server_side: dict[str, list[str]] = {}
    for record in caplog.records:
        if record.name.startswith("uvicorn"):
            formatter = access if record.name == "uvicorn.access" else default
            server_side.setdefault(record.name, []).append(formatter.format(record))
    assert response.status_code == status
    assert {"uvicorn.access", "uvicorn.asgi", "uvicorn.error"} <= server_side.keys()
    phrase = HTTPStatus(status).phrase
    assert server_side["uvicorn.access"] == [
        f'testclient:50000 - "POST {logged} HTTP/1.1" {status} {phrase}'
    ]
    assert f'testclient:50000 - "WebSocket {logged}" 403' in "\n".join(
        server_side["uvicorn.error"]
    )
    for messages in server_side.values():
        for message in messages:
            assert_no_secret_runs(message)


@pytest.mark.parametrize("name", ["fastmcp", "fastmcp.server.http"])
def test_non_propagating_loggers_and_late_handlers_are_redacted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    # FastMCP's loggers need not propagate to the root and may bring their own
    # handlers, and a handler can be added after startup: none may see the secrets.
    server_remote.create_app(KEY, SALT)
    fastmcp_logger = logging.getLogger("fastmcp")
    monkeypatch.setattr(fastmcp_logger, "propagate", False)
    stream = io.StringIO()
    late = logging.StreamHandler(stream)
    late.setFormatter(logging.Formatter("%(name)s %(message)s"))
    fastmcp_logger.addHandler(late)
    logger = logging.getLogger(name)
    try:
        logger.warning("request for %s", MCP_PATH)
        logger.warning(f"inline {MCP_PATH}")
        logger.warning("%s%s", KEY[:6], KEY[6:])
        logger.warning("%r", {"path": _encoded(MCP_PATH)})
        try:
            raise RuntimeError(f"failed on {MCP_PATH}")
        except RuntimeError:
            logger.exception("handler crashed")
    finally:
        fastmcp_logger.removeHandler(late)
    late_text = stream.getvalue()
    assert late_text.count(R) >= 5, late_text
    assert "RuntimeError" in late_text  # the traceback is kept, only masked
    # FastMCP's own handlers write to stderr.
    for text in (late_text, capsys.readouterr().err):
        assert_no_secret_runs(text)


def test_redaction_failure_drops_the_record(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server_remote.create_app(KEY, SALT)

    def broken(record: logging.LogRecord) -> bool:
        raise ValueError("redaction bug")

    monkeypatch.setattr(log_redaction._redacting_filter, "filter", broken)
    caplog.set_level(logging.INFO)
    try:
        raise RuntimeError(MCP_PATH)
    except RuntimeError:
        logging.getLogger("fastmcp.probe").exception("request for %s", MCP_PATH)
    [record] = [r for r in caplog.records if r.name == "fastmcp.probe"]
    assert record.getMessage() == "[log record dropped: redaction failed]"
    assert record.exc_info is None
    assert_no_secret_runs(caplog.text)
