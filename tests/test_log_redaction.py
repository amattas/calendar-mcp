"""Tests for src.log_redaction and for feed/database URL secrets in the logs.

The conftest fixture gives each test a redaction filter that knows no secret. Feed
fetches never touch the network (requests.get is replaced) and every value here is a
throwaway generated per run.
"""

from __future__ import annotations

import json
import logging
import secrets
import urllib.parse
from collections.abc import Callable, Iterator
from typing import Any
from unittest.mock import MagicMock

import pytest
import requests

from src import log_redaction, server

SECRET = secrets.token_hex(16)
R = "[REDACTED]"
DROPPED = "[log record dropped: redaction failed]"

# A feed URL whose path segment and query value are secret tokens.
TOKEN = "tok" + secrets.token_hex(12)
QUERY_TOKEN = "q" + secrets.token_hex(10)
FEED_HOST = "calendar.example.com"
FEED_URL = f"https://{FEED_HOST}/ical/{TOKEN}/basic.ics?key={QUERY_TOKEN}"
DB_PW_MARKER = "pw" + secrets.token_hex(8)
DATABASE_URL = f"postgresql://cal:{DB_PW_MARKER}@db.example.com:5432/calendar_mcp"
MARKERS = (TOKEN, QUERY_TOKEN, DB_PW_MARKER)

ICAL = b"""BEGIN:VCALENDAR
VERSION:2.0
BEGIN:VEVENT
UID:one@example.com
DTSTART:20240101T090000Z
DTEND:20240101T100000Z
SUMMARY:Standup
END:VEVENT
END:VCALENDAR"""


def assert_no_markers(text: str) -> None:
    """No marker in any case, raw or after up to three percent-decodes."""
    forms = [text]
    for _ in range(3):
        forms.append(urllib.parse.unquote(forms[-1]))
    for form in forms:
        for marker in MARKERS:
            assert marker.casefold() not in form.casefold(), form


class _BadStr:
    def __str__(self) -> str:
        raise RuntimeError("unprintable")


def _emit(logger: logging.Logger, *args: Any, **kwargs: Any) -> None:
    logger.info(*args, **kwargs)


def _emit_stack(logger: logging.Logger) -> None:
    record = logger.makeRecord(
        logger.name,
        logging.INFO,
        __file__,
        1,
        "with stack",
        (),
        None,
        sinfo=f'Stack (most recent call last):\n  File "x", line 1, in /app/{SECRET}',
    )
    logger.handle(record)


@pytest.mark.parametrize(
    ("emit", "expected", "masked"),
    [
        (
            lambda log: _emit(log, "payload %s", {"path": ["a", "b"]}),
            "payload {'path': ['a', 'b']}",
            False,
        ),
        (
            lambda log: _emit(
                log, '%s - "%s %s HTTP/%s" %d', "c", "GET", ["x"], "1", 1
            ),
            "c - \"GET ['x'] HTTP/1\" 1",
            False,
        ),
        (
            lambda log: _emit(log, "%s", {"path": "/calendar/today", "n": 2}),
            "{'path': '/calendar/today', 'n': 2}",
            False,
        ),
        (
            lambda log: _emit(log, "%s", {"path": f"/x/{SECRET}", "n": 2}),
            "{'path': '/x/[REDACTED]', 'n': 2}",
            True,
        ),
        (
            lambda log: _emit(log, "%(path)s", {"path": f"/x/{SECRET}"}),
            "/x/[REDACTED]",
            True,
        ),
        (lambda log: _emit(log, _BadStr()), "<unprintable _BadStr>", False),
        (lambda log: _emit(log, "%s", _BadStr()), "<unprintable _BadStr>", False),
        (_emit_stack, "with stack", True),
    ],
    ids=[
        "unhashable-arg",
        "unhashable-request-target",
        "dict-with-path-no-secret",
        "dict-with-path-secret",
        "mapping-args-secret",
        "msg-str-raises",
        "arg-str-raises",
        "stack-info-secret",
    ],
)
def test_redaction_is_total_over_odd_records(
    caplog: pytest.LogCaptureFixture,
    emit: Callable[[logging.Logger], None],
    expected: str,
    masked: bool,
) -> None:
    log_redaction.register_secrets(SECRET)
    caplog.set_level(logging.INFO)
    emit(logging.getLogger("probe.odd"))
    [record] = [r for r in caplog.records if r.name == "probe.odd"]
    message = record.getMessage()
    assert message != DROPPED
    assert expected in message
    rendered = message + (record.stack_info or "")
    assert SECRET not in rendered
    assert (R in rendered) is masked


@pytest.mark.parametrize(
    ("secrets_", "probe", "masked"),
    [
        (["abcdefg"], "x abcdefg y", False),
        (["abcdefgh"], "x abcdefgh y", True),
        (log_redaction.url_secrets(FEED_URL), f"got {TOKEN}", True),
        (log_redaction.url_secrets(FEED_URL), f"got {QUERY_TOKEN}", True),
        (
            log_redaction.url_secrets("https://h.example.com/ical/basic.ics?alt=ics"),
            "ical basic.ics alt ics h.example.com",
            False,
        ),
        (log_redaction.url_secrets(DATABASE_URL), f"pw {DB_PW_MARKER}", True),
        (log_redaction.url_secrets("postgresql://u:short@db/x"), "a short b", False),
    ],
    ids=[
        "below-minimum",
        "at-minimum",
        "feed-path-token",
        "feed-query-token",
        "feed-short-parts-stay-readable",
        "database-password",
        "short-database-password",
    ],
)
def test_minimum_secret_length(
    caplog: pytest.LogCaptureFixture, secrets_: list[str], probe: str, masked: bool
) -> None:
    log_redaction.register_secrets(*secrets_)
    caplog.set_level(logging.INFO)
    logging.getLogger("probe.min").info(probe)
    assert (caplog.records[-1].getMessage() == probe) is not masked


@pytest.fixture
def fresh_services(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """server.py's lazily created services, reset; no cache, no MCP tool registration."""
    for name in ("ICAL_FEED_CONFIGS", "DATABASE_URL", "CACHE_BACKEND"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(server, "_ical_service", None)
    monkeypatch.setattr(server, "_ical_service_config", None)
    monkeypatch.setattr(server, "_cache_service", None)
    monkeypatch.setattr(server, "_cache_initialized", True)
    monkeypatch.setattr(server, "mcp", None)
    yield
    if server._ical_service is not None:
        server._ical_service.stop()


def _response(status: int) -> MagicMock:
    response = MagicMock(status_code=status, content=ICAL)
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(
            f"{status} Client Error: Not Found for url: {FEED_URL}", response=response
        )
    return response


def _connection_error(*args: Any, **kwargs: Any) -> Any:
    raise requests.ConnectionError(
        f"HTTPSConnectionPool(host='{FEED_HOST}', port=443): Max retries exceeded "
        f"with url: /ical/{TOKEN}/basic.ics?key={QUERY_TOKEN}"
    )


VALID_CONFIG = json.dumps([{"name": "Work", "url": FEED_URL}])


@pytest.mark.parametrize(
    ("config", "fetch", "readable"),
    [
        (VALID_CONFIG, lambda *a, **k: _response(200), ("Work", FEED_HOST)),
        (VALID_CONFIG, lambda *a, **k: _response(404), ("Work", FEED_HOST, "404")),
        (VALID_CONFIG, _connection_error, ("Work", FEED_HOST, "ConnectionError")),
        (VALID_CONFIG[:-2], lambda *a, **k: _response(200), ("JSON",)),
        (f'Feeds="{VALID_CONFIG[:-2]}"', lambda *a, **k: _response(200), ("JSON",)),
    ],
    ids=[
        "fetch-ok",
        "http-error",
        "connection-error",
        "malformed-json",
        "malformed-name-json",
    ],
)
def test_feed_url_secrets_never_logged(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fresh_services: None,
    config: str,
    fetch: Callable[..., Any],
    readable: tuple[str, ...],
) -> None:
    monkeypatch.setenv("ICAL_FEED_CONFIGS", config)
    monkeypatch.setattr("src.services.ical.requests.get", fetch)
    caplog.set_level(logging.DEBUG)
    service = server.get_ical_service()
    if service is not None:
        # A later failure whose text carries the URL (auto-refresh), and a stray
        # record: the source logs no URL, the redaction set catches the rest.
        monkeypatch.setattr(
            service,
            "refresh_all_calendars",
            MagicMock(side_effect=RuntimeError(f"failed {FEED_URL}")),
        )
        service._auto_refresh()
        logging.getLogger("probe.stray").error("stray %s", FEED_URL)
    for text in readable:
        assert text in caplog.text
    assert_no_markers(caplog.text)


def test_service_init_failure_logs_no_url(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fresh_services: None,
) -> None:
    monkeypatch.setenv("ICAL_FEED_CONFIGS", VALID_CONFIG)

    def broken(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError(f"cannot use {FEED_URL}")

    monkeypatch.setattr(server, "MultiCalendarService", broken)
    caplog.set_level(logging.DEBUG)
    assert server.get_ical_service() is None
    assert "RuntimeError" in caplog.text
    assert_no_markers(caplog.text)


def test_database_url_password_is_registered(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fresh_services: None,
) -> None:
    monkeypatch.setenv("DATABASE_URL", DATABASE_URL)
    monkeypatch.setattr(server, "_cache_initialized", False)
    monkeypatch.setattr(server.Cache, "from_env", classmethod(lambda cls: None))
    caplog.set_level(logging.DEBUG)
    server.get_cache_service()
    logging.getLogger("psycopg.probe").error("connection to %s failed", DATABASE_URL)
    logging.getLogger("psycopg.probe").error("password %s rejected", DB_PW_MARKER)
    assert "connection to" in caplog.text
    assert_no_markers(caplog.text)


# Userinfo parts: random, so no fragment can occur in a log line by chance.
USER = "usr" + secrets.token_hex(4)
PW_PARTS = (
    "pa" + secrets.token_hex(3),
    "wd" + secrets.token_hex(3),
    "zz" + secrets.token_hex(5),
)


@pytest.mark.parametrize(
    ("url", "name"),
    [
        (f"https://{USER}:{PW_PARTS[0]}@cal.invalid/x.ics", "cal"),
        (f"https://{USER}:{'.'.join(PW_PARTS)}@cal.invalid/x.ics", "cal"),
        (f"https://{USER}@cal.invalid:8443/x.ics", "cal"),
        (
            f"https://{USER}:{PW_PARTS[0]}%40{PW_PARTS[1]}@www.cal.invalid/team",
            "cal-team",
        ),
        (f"https://{USER.upper()}:{PW_PARTS[0]}@CAL.invalid/x.ics", "cal"),
        (f"https://cal.invalid/feeds/{TOKEN}", "cal"),
        ("not a url", "calendar"),
    ],
    ids=[
        "user-password",
        "dotted-password",
        "user-only-with-port",
        "encoded-at-www-path",
        "upper-case",
        "token-path-segment",
        "no-host",
    ],
)
def test_generated_feed_name_carries_no_url_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    fresh_services: None,
    url: str,
    name: str,
) -> None:
    monkeypatch.setenv("ICAL_FEED_CONFIGS", json.dumps([{"url": url}]))
    monkeypatch.setattr("src.services.ical.requests.get", _connection_error)
    caplog.set_level(logging.DEBUG)
    service = server.get_ical_service()
    assert service is not None
    # The name MCP clients see (list_feeds, event source_feed_name) and the logs.
    [feed] = service.list_feeds()
    assert feed["name"] == name
    exposed = (feed["name"] + caplog.text).casefold()
    for fragment in (USER, *PW_PARTS, TOKEN):
        assert fragment.casefold() not in exposed


# A registered secret with both quote characters and a backslash: inside a container
# it is rendered by repr(), which escapes it.
QUOTED = "pa'ss\"wo\\rd" + secrets.token_hex(4)
# Without '"', repr() escapes "'" only when the surrounding string also holds '"'.
SINGLE = "pa'ss\\wd" + secrets.token_hex(4)
QUOTED_FORMS = tuple(
    form
    for value in (QUOTED, SINGLE)
    for form in (
        value,
        repr(value)[1:-1],
        repr('"' + value)[2:-1],
        json.dumps(value)[1:-1],
    )
)


@pytest.mark.parametrize(
    ("msg", "arg"),
    [
        ("list %s", [QUOTED, "ok"]),
        ("tuple %s", ("ok", QUOTED)),
        ("dict %s", {"password": QUOTED}),
        ("dict key %s", {QUOTED: 1}),
        ("set %s", {QUOTED}),
        ("nested %s", [{"a": (QUOTED,)}]),
        ("repr %r", QUOTED),
        ("json %s", json.dumps({"password": QUOTED})),
        ("mixed %s", [f'say "hi" {SINGLE}']),
        # Deeper than the recursion limit: only the rendered text is matched.
        ("deep %s", [[[[[[f'say "hi" {SINGLE}']]]]]]),
    ],
    ids=[
        "list",
        "tuple",
        "dict-value",
        "dict-key",
        "set",
        "nested",
        "repr",
        "json",
        "escaped-by-neighbour",
        "escaped-beyond-depth",
    ],
)
def test_secrets_with_quotes_are_masked_in_containers(
    caplog: pytest.LogCaptureFixture, msg: str, arg: object
) -> None:
    log_redaction.register_secrets(QUOTED, SINGLE)
    caplog.set_level(logging.INFO)
    logging.getLogger("probe.quoted").info(msg, arg)
    message = caplog.records[-1].getMessage()
    assert message.startswith(msg.split()[0]) and R in message
    for form in QUOTED_FORMS:
        assert form not in message
