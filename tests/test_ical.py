"""Unit tests for iCalendar service"""

import asyncio
import base64
import gzip
import importlib.util
import io
import itertools
import json
import signal
import threading
import time
import tracemalloc
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import httpx2
import pytest
import recurring_ical_events
import requests
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.middleware import Middleware
from icalendar import Calendar, Event

from src.services import expansion
from src.services.cache import Cache, MemoryBackend
from src.services.feed_fetch import FeedDownloader
from src.services.feed_filter import filter_feed
from src.services.ical import CalendarFeed, MultiCalendarService
from src.services.response_limit import ResponseLimit


def _ok_response(*args, **kwargs):
    """A 200 response with a readable (empty) body, as requests builds it."""
    response = requests.Response()
    response.status_code = 200
    response.raw = io.BytesIO(b"")
    return response


class TestCalendarFeed:
    """Test suite for CalendarFeed class"""

    def test_init_with_name(self):
        """Test feed initialization with explicit name"""
        feed = CalendarFeed(
            url=" https://example.com/calendar.ics\n", name="Work Calendar"
        )
        assert feed.url == "https://example.com/calendar.ics"
        assert feed.name == "Work Calendar"
        assert feed.calendar is None
        assert feed.last_fetch is None
        assert feed.error is None

    def test_init_without_name(self):
        """Test feed initialization without name (auto-generated)"""
        feed = CalendarFeed(url="https://calendar.google.com/calendar.ics")
        # The auto-generated name comes from the domain
        assert "calendar" in feed.name

        feed2 = CalendarFeed(url="https://outlook.com/work/calendar.ics")
        assert "outlook" in feed2.name

    def test_id_generation(self):
        """Test that feed ID is generated from URL hash"""
        feed = CalendarFeed(url="https://example.com/calendar.ics")
        assert len(feed.id) == 8
        # Same URL should generate same ID
        feed2 = CalendarFeed(url="https://example.com/calendar.ics")
        assert feed.id == feed2.id


class TestMultiCalendarService:
    """Test suite for MultiCalendarService"""

    # ========== INITIALIZATION TESTS ==========

    @patch("src.services.ical.MultiCalendarService.refresh_all_calendars")
    @patch("src.services.ical.MultiCalendarService._schedule_refresh")
    def test_init_with_feeds(self, mock_schedule, mock_refresh):
        """Test service initialization with feed configurations"""
        feed_configs = [
            {"url": "https://example.com/personal.ics", "name": "Personal"},
            {"url": "https://example.com/work.ics", "name": "Work"},
        ]

        service = MultiCalendarService(feed_configs, refresh_interval_minutes=30)

        assert len(service.feeds) == 2
        assert service.refresh_interval == 1800  # 30 * 60
        mock_refresh.assert_called_once()
        mock_schedule.assert_called_once()

    @patch("src.services.ical.MultiCalendarService.refresh_all_calendars")
    @patch("src.services.ical.MultiCalendarService._schedule_refresh")
    def test_init_empty_feeds(self, mock_schedule, mock_refresh):
        """Test service initialization with no feeds"""
        service = MultiCalendarService([], refresh_interval_minutes=60)
        assert len(service.feeds) == 0

    # ========== VALIDATION TESTS ==========

    def test_validate_url_valid(self):
        """Test URL validation with valid URLs"""
        service = MultiCalendarService([])

        service._validate_url("https://example.com/calendar.ics")  # Should not raise
        service._validate_url("http://example.com/calendar.ics")  # Should not raise
        service._validate_url("webcal://example.com/calendar.ics")  # Should not raise

    def test_validate_url_empty(self):
        """Test URL validation with empty URL"""
        service = MultiCalendarService([])

        with pytest.raises(ValueError, match="Calendar URL is required"):
            service._validate_url("")

    def test_validate_url_invalid_format(self):
        """Test URL validation with invalid format"""
        service = MultiCalendarService([])

        with pytest.raises(ValueError, match="Invalid URL format"):
            service._validate_url("not-a-url")

    @pytest.mark.parametrize("date_str", ["2024-12-31", "2024-01-01", "2025-06-15"])
    def test_validate_date_format_valid(self, date_str):
        """Test date format validation with valid dates"""
        service = MultiCalendarService([])
        service._validate_date_format(date_str, "start_date")  # Should not raise

    @pytest.mark.parametrize(
        "date_str", ["12/31/2024", "2024-13-01", "invalid", "31-12-2024"]
    )
    def test_validate_date_format_invalid(self, date_str):
        """Test date format validation with invalid dates"""
        service = MultiCalendarService([])

        with pytest.raises(ValueError, match="Invalid .* format"):
            service._validate_date_format(date_str, "test_date")

    def test_validate_feed_exists_valid(self):
        """Test feed validation with existing feed"""
        service = MultiCalendarService([])
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        service.feeds[feed.id] = feed

        result = service._validate_feed_exists(feed.id)
        assert result == feed

        # Test by name
        result = service._validate_feed_exists("Test")
        assert result == feed

    def test_validate_feed_exists_invalid(self):
        """Test feed validation with non-existent feed"""
        service = MultiCalendarService([])

        with pytest.raises(ValueError, match="Calendar feed .* not found"):
            service._validate_feed_exists("nonexistent")

    # ========== FEED MANAGEMENT TESTS ==========

    def test_list_feeds(self):
        """Test listing all calendar feeds"""
        service = MultiCalendarService([])

        # Add some feeds
        feed1 = CalendarFeed("https://example.com/feed1.ics", "Feed 1")
        feed2 = CalendarFeed("https://example.com/feed2.ics", "Feed 2")
        service.feeds[feed1.id] = feed1
        service.feeds[feed2.id] = feed2

        result = service.list_feeds()

        assert len(result) == 2
        assert any(f["name"] == "Feed 1" for f in result)
        assert any(f["name"] == "Feed 2" for f in result)

    # ========== CALENDAR FETCHING TESTS ==========

    @patch("requests.Session.send")
    def test_refresh_single_calendar_success(self, mock_get):
        """Test successful calendar refresh"""
        service = MultiCalendarService([])
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        service.feeds[feed.id] = feed

        response = _ok_response()
        response.raw = io.BytesIO(GOOD_FEED)
        mock_get.return_value = response

        result = service._refresh_single_calendar(feed)

        assert result["status"] == "success"
        assert feed.calendar is not None
        assert feed.last_fetch is not None
        assert feed.error is None

    @patch("requests.Session.send")
    def test_refresh_single_calendar_error(self, mock_get):
        """Test calendar refresh with error"""
        service = MultiCalendarService([])
        feed = CalendarFeed("https://example.com/test.ics", "Test")

        mock_get.side_effect = requests.RequestException("Connection error")

        result = service._refresh_single_calendar(feed)

        assert result["status"] == "error"
        # The exception type only: its text can carry the feed URL.
        assert "RequestException" in result["error"]
        assert "Connection error" not in result["error"]

    @patch("icalendar.Calendar.from_ical")
    @patch("requests.Session.send")
    def test_refresh_all_calendars(self, mock_get, mock_from_ical):
        """Test refreshing all calendars"""
        service = MultiCalendarService([])

        # Add feeds
        feed1 = CalendarFeed("https://example.com/feed1.ics", "Feed 1")
        feed2 = CalendarFeed("https://example.com/feed2.ics", "Feed 2")
        service.feeds[feed1.id] = feed1
        service.feeds[feed2.id] = feed2

        mock_get.side_effect = _ok_response

        # Mock calendar parsing
        mock_calendar = MagicMock()
        mock_from_ical.return_value = mock_calendar

        result = service.refresh_all_calendars()

        assert mock_get.call_count == 2
        assert result["feeds_refreshed"] == 2

    # ========== EVENT RETRIEVAL TESTS ==========

    def test_get_events_single_feed(self):
        """Test getting events from a single feed"""
        service = MultiCalendarService([])

        # Create mock feed with calendar
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        cal = Calendar()
        cal.add("prodid", "-//Test//Test//EN")
        cal.add("version", "2.0")

        event = Event()
        event.add("summary", "Test Event")
        event.add("dtstart", datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC))
        event.add("dtend", datetime(2024, 1, 1, 11, 0, 0, tzinfo=UTC))
        event.add("uid", "test-event@example.com")
        cal.add_component(event)

        feed.calendar = cal
        service.feeds[feed.id] = feed

        events = service.get_events(start_date="2024-01-01", end_date="2024-01-31")

        assert len(events) == 1
        assert events[0]["summary"] == "Test Event"
        assert events[0]["source_feed_name"] == "Test"

    def test_get_events_multiple_feeds(self):
        """Test getting events from multiple feeds"""
        service = MultiCalendarService([])

        # Create two feeds with calendars
        for i, name in enumerate(["Personal", "Work"]):
            feed = CalendarFeed(f"https://example.com/{name.lower()}.ics", name)
            cal = Calendar()
            cal.add("prodid", f"-//{name}//EN")
            cal.add("version", "2.0")

            event = Event()
            event.add("summary", f"{name} Event")
            event.add("dtstart", datetime(2024, 1, i + 1, 10, 0, 0, tzinfo=UTC))
            event.add("dtend", datetime(2024, 1, i + 1, 11, 0, 0, tzinfo=UTC))
            event.add("uid", f"{name.lower()}-event@example.com")
            cal.add_component(event)

            feed.calendar = cal
            service.feeds[feed.id] = feed

        with patch("recurring_ical_events.of") as mock_recurring:
            # Return the event for each call
            mock_recurring.side_effect = [
                [next(iter(cal.walk("VEVENT")))]
                for cal in [f.calendar for f in service.feeds.values()]
            ]

            events = service.get_events(start_date="2024-01-01", end_date="2024-01-31")

            assert len(events) == 2
            summaries = [e["summary"] for e in events]
            assert "Personal Event" in summaries
            assert "Work Event" in summaries
            # Check that events have the correct feed names
            feed_names = [e["source_feed_name"] for e in events]
            assert "Personal" in feed_names
            assert "Work" in feed_names

    def test_search_events(self):
        """Test searching events"""
        service = MultiCalendarService([])

        # Create feed with multiple events
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        cal = Calendar()
        cal.add("prodid", "-//Test//EN")
        cal.add("version", "2.0")

        for title in ["Meeting with John", "Lunch break", "Meeting with Jane"]:
            event = Event()
            event.add("summary", title)
            event.add("dtstart", datetime(2024, 1, 1, 10, 0, 0, tzinfo=UTC))
            event.add("dtend", datetime(2024, 1, 1, 11, 0, 0, tzinfo=UTC))
            event.add("uid", f"{title.replace(' ', '-')}@example.com")
            cal.add_component(event)

        feed.calendar = cal
        service.feeds[feed.id] = feed

        events = service.search_events("Meeting")

        assert len(events) == 2
        for event in events:
            assert "Meeting" in event["summary"]

    def test_get_events_with_pagination(self):
        """Test getting events with pagination"""
        service = MultiCalendarService([])

        # Create mock feed with calendar
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        cal = Calendar()
        cal.add("prodid", "-//Test//Test//EN")
        cal.add("version", "2.0")

        for i in range(10):
            event = Event()
            event.add("summary", f"Event {i}")
            event.add("dtstart", datetime(2024, 1, i + 1, 10, 0, 0, tzinfo=UTC))
            event.add("dtend", datetime(2024, 1, i + 1, 11, 0, 0, tzinfo=UTC))
            event.add("uid", f"event-{i}@example.com")
            cal.add_component(event)

        feed.calendar = cal
        service.feeds[feed.id] = feed

        # Get first 3 events
        events = service.get_events(
            start_date="2024-01-01", end_date="2024-01-31", limit=3, offset=0
        )
        assert len(events) == 3
        assert events[0]["summary"] == "Event 0"
        assert events[2]["summary"] == "Event 2"

        # Get next 3 events
        events = service.get_events(
            start_date="2024-01-01", end_date="2024-01-31", limit=3, offset=3
        )
        assert len(events) == 3
        assert events[0]["summary"] == "Event 3"
        assert events[2]["summary"] == "Event 5"

        # Get events with offset only
        events = service.get_events(
            start_date="2024-01-01", end_date="2024-01-31", offset=7
        )
        assert len(events) == 3
        assert events[0]["summary"] == "Event 7"
        assert events[2]["summary"] == "Event 9"

    # ========== CALENDAR INFO TESTS ==========

    def test_get_calendar_info(self):
        """Test getting calendar information"""
        service = MultiCalendarService([])

        # Add some feeds
        feed1 = CalendarFeed("https://example.com/feed1.ics", "Feed 1")
        feed2 = CalendarFeed("https://example.com/feed2.ics", "Feed 2")
        feed1.last_fetch = datetime.now(UTC)
        feed2.error = "Test error"
        service.feeds[feed1.id] = feed1
        service.feeds[feed2.id] = feed2

        info = service.get_calendar_info()

        assert info["total_feeds"] == 2
        assert info["refresh_interval_minutes"] == 60
        assert len(info["feeds"]) == 2

    # ========== TIMER/SCHEDULING TESTS ==========

    def test_schedule_refresh(self):
        """Test that refresh scheduling works"""
        service = MultiCalendarService([], refresh_interval_minutes=60)

        assert service._refresh_timer is not None
        assert service._refresh_timer.interval == 3600

        # Cancel timer for cleanup
        service._refresh_timer.cancel()

    @patch("src.services.ical.MultiCalendarService.refresh_all_calendars")
    def test_auto_refresh(self, mock_refresh):
        """Test automatic refresh functionality"""
        service = MultiCalendarService([], refresh_interval_minutes=60)

        # Reset the mock since refresh_all_calendars is called in __init__
        mock_refresh.reset_mock()

        # Manually trigger auto refresh
        service._auto_refresh()

        mock_refresh.assert_called_once()

        # Cleanup
        if service._refresh_timer:
            service._refresh_timer.cancel()


# ============================================================================
# Feed download limits (against a real loopback server: the limits depend on how
# requests and urllib3 read a socket, which a mocked response would hide)
# ============================================================================

GOOD_FEED = (
    b"BEGIN:VCALENDAR\r\nVERSION:2.0\r\nBEGIN:VEVENT\r\nUID:good\r\n"
    b"DTSTART:20260101T100000Z\r\nSUMMARY:Good\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
)
MAX_FEED_BYTES = 100_000
REDIRECT_BODY_BYTES = 64 * 1024 * 1024
BASIC_AUTH = "Basic " + base64.b64encode(b"user:pw").decode()


class _FeedServer(ThreadingHTTPServer):
    daemon_threads = True
    route = "/good"
    location: str | None = None  # where /redirect points
    redirect_bytes_sent = 0

    def __init__(self, *args):
        super().__init__(*args)
        self.seen: list[tuple[str, str | None]] = []  # (path, Authorization)


class _FeedHandler(BaseHTTPRequestHandler):
    """Each path is one server behavior; /feed is whatever the test selected."""

    server: _FeedServer

    def log_message(self, *args):
        pass

    def _send(self, body, status=200, **headers):
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # /feed/<anything> and /feed?<anything> too, so a test can add tokens
        name = self.path.split("?")[0].split("/")[1]
        path = self.server.route if name == "feed" else name
        self.server.seen.append((self.path, self.headers.get("Authorization")))
        try:
            getattr(self, "serve_" + path.strip("/").replace("-", "_"))()
        except OSError:
            pass  # the client hung up, as it should

    def serve_good(self):
        self._send(GOOD_FEED)

    def serve_plain(self):
        self._send(b"X" * (MAX_FEED_BYTES + 1))

    def serve_many_events(self):
        event = GOOD_FEED[GOOD_FEED.index(b"BEGIN:VEVENT") : -len("END:VCALENDAR\r\n")]
        self._send(GOOD_FEED.replace(event, event * 3))

    def serve_gzip(self):
        body = gzip.compress(b"X" * (MAX_FEED_BYTES * 100))
        assert len(body) < MAX_FEED_BYTES
        self._send(body, Content_Encoding="gzip")

    def serve_drip_body(self):
        self.send_response(200)
        self.end_headers()
        for _ in range(100):
            self.wfile.write(b"X")
            time.sleep(0.1)

    def serve_drip_headers(self):
        self.wfile.write(b"HTTP/1.1 200 OK\r\n")
        for _ in range(100):
            self.wfile.write(b"X")
            time.sleep(0.1)

    def serve_late_body(self):
        """The headers end after the deadline, then the body drips."""
        self.wfile.write(b"HTTP/1.1 200 OK\r\nX: ")
        for byte in b"X" * 12 + b"\r\n\r\n" + b"X" * 100:
            self.wfile.write(bytes([byte]))
            time.sleep(0.1)

    def serve_stall_after_a_chunk(self):
        self.send_response(200)
        self.end_headers()
        for seconds in (0.5, 3):  # so that the deadline comes before a read timeout
            self.wfile.write(b"X" * 32768)
            time.sleep(seconds)

    def serve_malformed_headers(self):
        """urllib3 logs a warning that quotes the URL."""
        self.wfile.write(b"HTTP/1.1 200 OK\r\nbroken header line\r\nX: y\r\n\r\n")
        self.wfile.write(GOOD_FEED)

    def serve_redirect(self):
        location = self.server.location
        self._send(b"", 302, **({} if location is None else {"Location": location}))

    def serve_redirect_loop(self):
        self._send(b"", 302, Location="/redirect-loop")

    def serve_redirect_to_oversize(self):
        self._send(b"", 302, Location="/plain")

    def serve_redirect_with_body(self):
        self.send_response(302)
        self.send_header("Location", "/needs-auth")
        self.send_header("Content-Length", str(REDIRECT_BODY_BYTES))
        self.end_headers()
        chunk = b"X" * 65536
        while self.server.redirect_bytes_sent < REDIRECT_BODY_BYTES:
            self.wfile.write(chunk)
            self.server.redirect_bytes_sent += len(chunk)

    def serve_needs_auth(self):
        authorized = self.headers.get("Authorization") == BASIC_AUTH
        self._send(GOOD_FEED if authorized else b"", 200 if authorized else 401)


@contextmanager
def _running_server():
    with _FeedServer(("127.0.0.1", 0), _FeedHandler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        yield server
        server.shutdown()


@pytest.fixture
def feed_server():
    with _running_server() as server:
        yield server


@pytest.fixture
def other_server():
    with _running_server() as server:
        yield server


@pytest.fixture
def loaded_feed(monkeypatch, feed_server):
    """A service whose one feed has loaded GOOD_FEED once, under small limits."""
    monkeypatch.setenv("ICAL_MAX_FEED_BYTES", str(MAX_FEED_BYTES))
    monkeypatch.setenv("ICAL_FETCH_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("ICAL_MAX_FEED_EVENTS", "2")
    url = f"http://user:pw@127.0.0.1:{feed_server.server_port}/feed"
    service = MultiCalendarService([{"url": url, "name": "Work"}])
    [feed] = service.feeds.values()
    assert feed.calendar is not None
    yield service, feed
    service.stop()


@pytest.mark.parametrize(
    ("route", "reason"),
    [
        ("/plain", "ICAL_MAX_FEED_BYTES"),
        ("/gzip", "ICAL_MAX_FEED_BYTES"),
        ("/redirect-to-oversize", "ICAL_MAX_FEED_BYTES"),
        ("/many-events", "ICAL_MAX_FEED_EVENTS"),
        ("/redirect-loop", "redirects"),
        ("/drip-body", "timed out"),
        ("/drip-headers", "timed out"),
        ("/late-body", "timed out"),
        ("/stall-after-a-chunk", "timed out"),
    ],
)
def test_hostile_feed_is_rejected_before_parsing(
    feed_server, loaded_feed, route, reason
):
    service, feed = loaded_feed
    previous = feed.calendar
    feed_server.route = route

    started = time.monotonic()
    with patch("src.services.ical.Calendar.from_ical") as parse:
        result = service.refresh_calendar()["results"][0]

    assert result["status"] == "error"
    assert reason in result["error"]
    assert time.monotonic() - started < 5
    parse.assert_not_called()
    assert feed.calendar is previous
    if reason == "timed out" and route != "/drip-headers":
        download = feed.downloader._abandoned
        download.join(2)  # not for the 10 s that the server takes
        assert not download.is_alive()
        assert download.body is None
        assert download.error.__traceback__ is None


def test_redirect_is_followed_without_reading_its_body(feed_server, loaded_feed):
    service, feed = loaded_feed
    previous = feed.calendar
    feed_server.route = "/redirect-with-body"

    result = service.refresh_calendar()["results"][0]

    # Same-host redirect: the URL's credentials still apply, as requests does it.
    assert result["status"] == "success"
    assert feed.calendar is not previous
    assert feed_server.redirect_bytes_sent < REDIRECT_BODY_BYTES


@pytest.mark.parametrize(
    ("location", "followed"),
    [
        # urllib.parse reads the host after "@", urllib3 connects to the one before "\\".
        ("http://localhost:{other}\\@127.0.0.1:{port}/good", None),
        ("http://localhost:{other}\t/good", None),
        ("http://x:y@127.0.0.1:{other}/good", None),
        ("http://x:y@127.0.0.1:{port}/good", None),
        ("ftp://127.0.0.1:{other}/good", None),
        ("", None),
        (None, None),
        ("http://127.0.0.1:{other}/good", ("other", None)),
        ("http://localhost:{port}/good", ("same", None)),
        ("//127.0.0.1:{port}/needs-auth", ("same", BASIC_AUTH)),
    ],
    ids=[
        "backslash", "control-character", "userinfo-other-port", "userinfo-same-origin",
        "other-scheme", "empty", "missing", "other-port", "other-host", "same-origin",
    ],
)  # fmt: skip
def test_redirect_sends_credentials_to_the_feed_origin_only(
    feed_server, other_server, loaded_feed, location, followed
):
    service, feed = loaded_feed
    previous = feed.calendar
    feed_server.route = "/redirect"
    if location is not None:
        location = location.format(port=feed_server.server_port,
                                   other=other_server.server_port)  # fmt: skip
    feed_server.location = location
    feed_server.seen.clear()

    result = service.refresh_calendar()["results"][0]

    assert feed_server.seen[0] == ("/feed", BASIC_AUTH)
    requests_after = {"same": feed_server.seen[1:], "other": other_server.seen}
    if followed is None:
        assert result["status"] == "error"
        assert "redirect" in result["error"]
        assert requests_after == {"same": [], "other": []}
        assert feed.calendar is previous
    else:
        server, authorization = followed
        [(_, sent)] = requests_after.pop(server)
        assert sent == authorization
        assert list(requests_after.values()) == [[]]
        assert result["status"] == "success"


@pytest.mark.parametrize("schemes", [("https", "http"), ("http", "https")])
def test_redirect_to_another_scheme_drops_credentials(monkeypatch, schemes):
    first, second = schemes
    sent = []

    def send(session, request, **kwargs):
        sent.append((request.url, request.headers.get("Authorization")))
        response = _ok_response()
        response.raw = io.BytesIO(GOOD_FEED)
        if len(sent) == 1:
            response.status_code = 302
            response.headers["Location"] = f"{second}://example.com/b"
        return response

    monkeypatch.setattr("requests.Session.send", send)
    FeedDownloader(f"{first}://user:pw@example.com/a").fetch(MAX_FEED_BYTES, 5)
    assert sent == [
        (f"{first}://example.com/a", BASIC_AUTH),
        (f"{second}://example.com/b", None),
    ]


# ============================================================================
# Recurrence expansion limits
# ============================================================================


def _vevent(uid, start, *lines):
    return "\r\n".join(
        ["BEGIN:VEVENT", f"UID:{uid}", f"SUMMARY:{uid}", start, *lines, "END:VEVENT"]
    )


def _calendar(*components):
    return "\r\n".join(
        ["BEGIN:VCALENDAR", "VERSION:2.0", *components, "END:VCALENDAR", ""]
    ).encode()


def _service_with(*components):
    service = MultiCalendarService([])
    service.stop()
    feed = CalendarFeed("https://example.com/test.ics", "Test")
    feed.load(_calendar(*components), service.max_feed_events)
    service.feeds[feed.id] = feed
    return service


class _CpuLimitExceeded(BaseException):
    """Not an Exception, so nothing under test can swallow it."""


@contextmanager
def _cpu_limit(seconds):
    def stop(*_):
        raise _CpuLimitExceeded

    previous = signal.signal(signal.SIGVTALRM, stop)
    signal.setitimer(signal.ITIMER_VIRTUAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_VIRTUAL, 0)
        signal.signal(signal.SIGVTALRM, previous)


ONCE = _vevent("once", "DTSTART:20260103T100000Z")
_0_TO_59 = ",".join(map(str, range(60)))
_FLOOD = ",".join(["2"] * 900)
_DATES = ",".join(f"2026{i // 1000 % 9 + 1:02}{i % 28 + 1:02}T{i % 24:02}0000Z"
                  for i in range(100_000))  # fmt: skip
_MINUTES = ",".join(f"20200101T{i // 60:02}{i % 60:02}00Z" for i in range(1, 1_440))
_zone_ids = itertools.count()
_HOSTILE_START = "DTSTART:20260101T000000Z"
_IN_RANGE = "DTSTART:20260102T100000Z"


def _hostile(*lines, start=_HOSTILE_START):
    return [_vevent("hostile", start, *lines)]


def _zone(rule, start="19700101T000000", tzid=None):
    """A two-part time zone and 30 events in it.

    Its ID is new each time by default.
    """
    tzid = tzid or f"Hostile-{next(_zone_ids)}"
    parts = [
        line
        for part, offsets in (("STANDARD", (2, 1)), ("DAYLIGHT", (1, 2)))
        for line in (
            f"BEGIN:{part}", f"DTSTART:{start}", f"RRULE:{rule}",
            f"TZOFFSETFROM:+0{offsets[0]}00", f"TZOFFSETTO:+0{offsets[1]}00",
            f"END:{part}",
        )
    ]  # fmt: skip
    return [
        "BEGIN:VTIMEZONE", f"TZID:{tzid}", *parts, "END:VTIMEZONE",
        *(_vevent(f"z{i}", f"DTSTART;TZID={tzid}:20260102T10{i:02}00")
          for i in range(30)),
    ]  # fmt: skip


def test_zones_of_one_name_belong_to_their_own_feed():
    """icalendar keeps the first custom zone of a name for the whole process."""
    hours = []
    for offset in ("+0300", "+0500"):
        zone = _zone("FREQ=YEARLY", tzid="Shared")
        body = _calendar(*zone).replace(b"+0100", offset.encode())
        body = body.replace(b"+0200", offset.encode())
        feed = CalendarFeed("https://example.com/x")
        start = feed.load(body, 50_000).walk("VEVENT")[0]["DTSTART"].dt
        hours.append(start.utcoffset().total_seconds() / 3600)
    assert hours == [3, 5]


@pytest.mark.parametrize(
    ("components", "kept", "warning"),
    [
        # Cut while expanding: every step of these rules produces an occurrence.
        (_hostile("RRULE:FREQ=MINUTELY"), 50, "first 50"),
        (
            _hostile("RRULE:FREQ=SECONDLY", start="DTSTART:20000101T000000Z"),
            0,
            "omitted",
        ),
        ([_vevent(f"h{i}", "DTSTART:19700101T000000Z", "RRULE:FREQ=DAILY")
          for i in range(2000)], 0, "time limit"),
        # Refused when the feed is loaded.
        *(
            (_hostile(f"RRULE:{rule}"), 0, "omitted")
            for rule in (
                "FREQ=DAILY;INTERVAL=0;BYMONTH=2",
                "FREQ=SECONDLY;BYSETPOS=5",
                f"FREQ=DAILY;BYHOUR=0,1,2;BYMINUTE={_0_TO_59};BYSECOND={_0_TO_59}",
                "FREQ=SECONDLY;BYMONTH=2;BYMONTHDAY=30;BYHOUR=3;BYMINUTE=3;BYSECOND=3",
                "FREQ=MINUTELY;INTERVAL=7;BYMONTH=2;BYMONTHDAY=30;BYHOUR=3",
                "FREQ=HOURLY;BYMONTH=2;BYMONTHDAY=30",
                "FREQ=SECONDLY;COUNT=999999999999",
                "FREQ=DAILY;BYSETPOS=" + ",".join(map(str, range(1, 32))),
            )
        ),
        (_hostile("RRULE:FREQ=DAILY", f"EXDATE:{_DATES}"), 0, "omitted"),
        (_hostile(f"RDATE:{_DATES}"), 0, "omitted"),
        (_hostile(*["RRULE:FREQ=DAILY"] * 11), 0, "omitted"),
        # Repeated values are dropped, then the position can never match.
        *(
            (_hostile(f"RRULE:FREQ={rule};BYSETPOS={_FLOOD}"), 0, "omitted")
            for rule in (
                "DAILY",
                "WEEKLY;BYDAY=MO",
                "MONTHLY;BYMONTHDAY=1",
                "YEARLY;BYMONTH=1;BYMONTHDAY=1",
            )
        ),
        (
            _hostile(*["RRULE:FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30"] * 10) * 10,
            0,
            "omitted",
        ),
        # The library walks the series again for each override that recurs itself. All of
        # it, as the first override makes every later occurrence last 100 years.
        (
            [
                *_hostile("SEQUENCE:5", f"RDATE:{_MINUTES}", start="DTSTART:20200101T000000Z"),
                *(
                    _vevent(
                        "hostile",
                        f"DTSTART:202002{day:02}T{hour:02}{minute:02}00Z",
                        f"RECURRENCE-ID;RANGE=THISANDFUTURE:202002{day:02}T{hour:02}{minute:02}00Z",
                        "RRULE:FREQ=DAILY",
                        "DURATION:P36500D" if (day, hour, minute) == (1, 0, 0) else "DURATION:PT1M",
                    )
                    for day in range(1, 6) for hour in range(20) for minute in range(60)
                ),
            ],
            0,
            "time limit",
        ),
        (_hostile("DURATION:P900000D", "RRULE:FREQ=DAILY"), 2, "invalid value"),
        # dateutil raises IndexError; the first occurrence is kept.
        (_hostile("RRULE:FREQ=MONTHLY;BYDAY=9MO", start=_IN_RANGE), 1, "omitted"),
        (_hostile(*["ATTENDEE:mailto:a@example.com"] * 100_000), 0, "attendee"),
        (_zone("FREQ=SECONDLY"), 0, "time zone"),
        (_zone("FREQ=YEARLY;INTERVAL=0"), 0, "time zone"),
        (_zone("FREQ=YEARLY;BYMONTHDAY=1,2,3,4,5,6,7,8", "00010101T000000"), 0,
         "time zone"),
        # These took over 100 bytes of memory per repetition.
        *(
            (_hostile("LOCATION:a" + newline * 1_000_000 + " b", start=_IN_RANGE), 1,
             None)
            for newline in ("\n", "\r\n")
        ),
        (_hostile(start="DTSTART" + ";TZID=UTC" * 500_000 + ":20260102T100000"), 0,
         "invalid"),
    ],
    ids=[
        "minutely", "secondly-since-2000", "2000-rules-since-1970", "interval-0",
        "sub-daily-setpos", "time-set", "secondly-feb-30", "minutely-feb-30",
        "hourly-feb-30", "huge-count", "long-setpos-list", "exdates", "rdates",
        "many-rules", "daily-setpos-flood", "weekly-setpos-flood",
        "monthly-setpos-flood", "yearly-setpos-flood", "100-rules-feb-30",
        "future-overrides", "huge-duration", "ninth-monday", "attendees", "zone-secondly", "zone-interval-0",
        "zone-year-1", "blank-lines-lf", "blank-lines-crlf", "parameters",
    ],
)  # fmt: skip
def test_hostile_feed_is_cheap_and_reported(monkeypatch, components, kept, warning):
    monkeypatch.setenv("ICAL_MAX_OCCURRENCES_PER_EVENT", "50")
    with _cpu_limit(5):
        service = _service_with(*components, ONCE)
        result = service.get_events_between_resource("2026-01-02", "2026-01-04")
    body = _calendar(*components, ONCE)
    tracemalloc.start()
    try:
        filter_feed(body, 50_000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 40_000_000

    summaries = [event["summary"] for event in result["events"]]
    assert summaries.count("once") == 1  # the other events of the feed survive
    assert summaries.count("hostile") == kept
    if warning is None:
        assert "truncated" not in result
    else:
        assert result["truncated"] is True
        assert "'Test'" in result["warnings"][0]
        assert warning in result["warnings"][0]


@pytest.mark.parametrize("limit", ["occurrences", "cpu-time"])
def test_feed_wide_expansion_limits(monkeypatch, limit):
    if limit == "occurrences":
        monkeypatch.setenv("ICAL_MAX_OCCURRENCES_PER_FEED", "5")
    else:
        monkeypatch.setattr(expansion, "MAX_EXPANSION_CPU_SECONDS", 0)
    daily = [
        _vevent(f"d{i}", "DTSTART:20260101T100000Z", "RRULE:FREQ=DAILY")
        for i in range(3)
    ]
    result = _service_with(*daily).get_events_between_resource(
        "2026-01-01", "2026-01-04"
    )
    assert result["events_count"] == (5 if limit == "occurrences" else 0)
    assert result["truncated"] is True


OUTLOOK_ZONE = """BEGIN:VTIMEZONE
TZID:Customized Time Zone
BEGIN:STANDARD
DTSTART:16010101T020000
TZOFFSETFROM:-0400
TZOFFSETTO:-0500
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=1SU;BYMONTH=11
END:STANDARD
BEGIN:DAYLIGHT
DTSTART:16010101T020000
TZOFFSETFROM:-0500
TZOFFSETTO:-0400
RRULE:FREQ=YEARLY;INTERVAL=1;BYDAY=2SU;BYMONTH=3
END:DAYLIGHT
END:VTIMEZONE"""


def test_ordinary_feed_is_read_as_the_libraries_read_it():
    """The load filter and the guarded expansion change nothing, and add no flag."""
    zone = "TZID=America/New_York"
    outlook = 'TZID="Customized Time Zone"'
    components = [
        "X-WR-CALNAME:Work\\, mostly",
        "X-PUBLISHED-TTL:PT1H",
        _vevent("custom-zone", f"DTSTART;{outlook}:20260112T090000",
                f"DTEND;{outlook}:20260112T100000",
                "RRULE:FREQ=MONTHLY;BYDAY=2MO;UNTIL=20270101"),
        OUTLOOK_ZONE.replace("\n", "\r\n"),
        _vevent("dst", f"DTSTART;{zone}:20251020T090000",
                f"DTEND;{zone}:20251020T093000",
                "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20260131T000000",
                f"EXDATE;{zone}:20260107T090000"),
        _vevent("moved", "DTSTART:20260101T080000Z", "RRULE:FREQ=DAILY;COUNT=10"),
        _vevent("moved", "DTSTART:20260105T120000Z", "RECURRENCE-ID:20260104T080000Z"),
        _vevent("rescheduled", "DTSTART:20260101T080000Z", "RRULE:FREQ=DAILY;COUNT=10"),
        _vevent("rescheduled", "DTSTART:20260104T120000Z", "DURATION:PT2H",
                "RECURRENCE-ID;RANGE=THISANDFUTURE:20260104T080000Z"),
        _vevent("all-day", "DTSTART;VALUE=DATE:20200110", "RRULE:FREQ=YEARLY"),
        _vevent("rdate", "DTSTART:20251201T080000Z", "RDATE:20260110T080000Z"),
        _vevent("hourly", "DTSTART:20260108T090000Z",
                "RRULE:FREQ=HOURLY;INTERVAL=5;COUNT=9"),
        _vevent("last-workday", "DTSTART:20251231T090000Z",
                "RRULE:FREQ=MONTHLY;BYDAY=MO,TU,WE,TH,FR;BYSETPOS=-1"),
        _vevent("text", "DTSTART:20260108T090000Z", "DURATION:PT30M",
                "DESCRIPTION;LANGUAGE=en:Line one\\nline two\\, with", "  a fold",
                'ATTENDEE;CN="Doe: Jane";ROLE=CHAIR:mailto:jane@example.com',
                "ATTENDEE:mailto:joe@example.com", "ORGANIZER;CN=Bo:mailto:bo@x.org",
                "LOCATION:Room 1\\; east", "STATUS:TENTATIVE", "CATEGORIES:A\\,B,C",
                "BEGIN:VALARM", "TRIGGER:-PT5M", "DESCRIPTION:alarm", "END:VALARM"),
    ]  # fmt: skip
    service = _service_with(*components)
    [feed] = service.feeds.values()
    start, end = datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
    unfiltered = Calendar.from_ical(_calendar(*components))

    def key(event):
        return event["summary"], event["start"]

    expected = [
        service._event_to_dict(event, feed)
        for event in recurring_ical_events.of(unfiltered).between(start, end)
    ]
    result = service.get_events_between_resource("2025-12-01", "2026-02-01")

    assert sorted(result["events"], key=key) == sorted(expected, key=key)
    assert len({event["summary"] for event in expected}) == 9
    assert feed.calendar["X-WR-CALNAME"] == unfiltered["X-WR-CALNAME"]
    assert not {"truncated", "warnings"} & result.keys()


def _in_days(days):
    return f"DTSTART:{datetime.now(UTC) + timedelta(days=days):%Y%m%dT%H%M%SZ}"


def test_long_text_is_cut_with_a_marker():
    """Once when the feed is loaded, so nothing copies the whole text again."""
    service = _service_with(
        _vevent("long", _HOSTILE_START, "DESCRIPTION:" + "\\n" * 100_000)
    )
    [event] = service.get_events_between_resource("2026-01-01", "2026-01-02")["events"]
    assert event["description"].endswith("\n... [truncated]")
    assert len(event["description"]) < 10_000


@pytest.mark.parametrize(
    "text",
    ["x" * 4000, "\U0001f600" * 330, '"' * 2000],
    ids=["ascii", "emoji", "escaped"],
)
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.get_week_events_resource(),
        lambda s: s.get_today_events_resource(),
        lambda s: s.get_upcoming_events_resource(),
        lambda s: s.search_events_resource("big"),
        lambda s: s.get_conflicts_resource(),
        lambda s: s.analyze_conflicts_for_mcp("7"),
    ],
    ids=["dict", "today", "upcoming", "search", "conflicts", "analyze"],
)
def test_result_is_bounded(monkeypatch, call, text):
    """By its size as JSON in ASCII, whatever the text needs there."""
    monkeypatch.setenv("ICAL_MAX_RESULT_CHARS", "50000")
    now = datetime.now(UTC)
    # Overlapping, in this week and today whatever the time and the weekday.
    times = (f"DTSTART:{now - timedelta(days=1):%Y%m%dT%H%M%SZ}",
             f"DTEND:{now + timedelta(days=1):%Y%m%dT%H%M%SZ}")  # fmt: skip
    service = _service_with(
        *(_vevent(f"big{i}{text}", *times, f"DESCRIPTION:{text}") for i in range(20)),
        *(_vevent(f"big{i}{text}", _in_days(1), "RRULE:FREQ=DAILY;COUNT=2")
          for i in range(20, 40)),
    )  # fmt: skip
    result = call(service)
    notice = result[-1] if isinstance(result, list) else result
    assert notice["truncated"] is True
    assert "ICAL_MAX_RESULT_CHARS" in notice["warnings"][0]
    assert 20_000 < len(json.dumps(result)) < 52_000


@pytest.fixture
def server_with():
    """Builds a server with these feeds, each given as its components."""
    services = []

    def build(*feeds):
        mcp = FastMCP("test")
        service = MultiCalendarService([], mcp=mcp)
        service.stop()
        services.append(service)
        for number, components in enumerate(feeds):
            feed = CalendarFeed(f"https://example.com/{number}.ics", f"Test{number}")
            feed.load(_calendar(*components), 20_000)
            service.feeds[feed.id] = feed
        return mcp

    yield build
    for service in services:
        service.close()


class _Slow(Middleware):
    async def on_call_tool(self, context, call_next):
        await asyncio.sleep(0.05)
        return await call_next(context)


def _call_as_events(mcp, calls, mode="auto"):
    """The results of concurrent calls by the stock client, and the largest SSE event.

    A call that takes longer than the SDK's 15 s is answered with an event instead of
    plain JSON, and only an event has a size limit in the client. Here every call is.
    """
    sizes = []
    mcp.add_middleware(_Slow())

    async def run():
        app = mcp.http_app(stateless_http=True, host_origin_protection=False)

        async def recorder(scope, receive, send):
            async def measure(message):
                if (body := message.get("body", b"")).startswith(b"event: message"):
                    sizes.append(len(body))
                await send(message)

            await app(scope, receive, measure)

        def connect(**options):
            return httpx2.AsyncClient(
                transport=httpx2.ASGITransport(recorder), **options
            )

        async def call(tool, arguments):
            transport = StreamableHttpTransport(
                "http://127.0.0.1/mcp", httpx_client_factory=connect
            )
            async with Client(transport, mode=mode) as client:
                return await client.call_tool_mcp(tool, arguments)

        async with app.router.lifespan_context(app):
            return await asyncio.gather(*(call(*each) for each in calls))

    with patch("mcp.server._streamable_http_modern._SSE_PING_INTERVAL", 0.01):
        results = asyncio.run(run())
    assert len(sizes) >= len(calls), "some calls were not answered with an event"
    return results, max(sizes)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
@pytest.mark.parametrize("text", ['"\\\\' * 1500, "\U0001f600" * 1500, "\xe9" * 3000],
                         ids=["escaped", "emoji", "accented"])  # fmt: skip
@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        (
            "get_events_between_dates",
            {"start_date": "2026-01-01", "end_date": "2026-01-03"},
        ),
        ("search_calendar_events", {"query": "big"}),
        ("get_upcoming_events", {}),
        ("get_today_events", {}),
        ("get_calendar_conflicts", {}),
        ("analyze_calendar_conflicts", {"days_ahead": "7"}),
    ],
)
def test_full_result_fits_into_one_sse_event(server_with, tool, arguments, text, mode):
    """The MCP client for Python aborts at 1 MiB. A result is sent twice, once of that
    as JSON within JSON, and to a current client with all but ASCII escaped."""
    starts = [_IN_RANGE, _in_days(1), _in_days(0)] * 30
    mcp = server_with(
        _vevent(f"big{i}{text}", start, "DURATION:PT20H", f"DESCRIPTION:{text}")
        for i, start in enumerate(starts)
    )
    [result], largest = _call_as_events(mcp, [(tool, arguments)], mode)
    assert "ICAL_MAX_RESULT_CHARS" in result.content[0].text
    assert result.structured_content
    assert 80_000 < largest < 950_000


@pytest.mark.parametrize(
    ("tool", "arguments", "items", "count"),
    [
        ("get_events_between_dates",
         {"start_date": "2026-01-01", "end_date": "2026-01-03"}, "events", "events_count"),
        ("get_today_events", {}, None, None),
        ("get_calendar_conflicts", {}, "conflicts", "conflict_count"),
        ("analyze_calendar_conflicts", {"days_ahead": "7"}, "conflicts", None),
    ],
)  # fmt: skip
def test_measured_limit_holds_when_the_estimate_fails(
    server_with, tool, arguments, items, count
):
    starts = [_IN_RANGE, _in_days(1), _in_days(0)] * 100
    text = "\U0001f600" * 1500
    mcp = server_with(
        _vevent(f"big{i}{text}", start, "DURATION:PT20H", f"DESCRIPTION:{text}")
        for i, start in enumerate(starts)
    )
    with patch.object(expansion, "json_size", return_value=0):
        [result], largest = _call_as_events(mcp, [(tool, arguments)])
    sent = json.loads(result.content[0].text)
    notice = sent if items else sent[-1]
    assert sent == (
        result.structured_content if items else result.structured_content["result"]
    )
    assert notice["truncated"] is True
    assert "too large for one response" in notice["warnings"][-1]
    assert "Totals" in notice["warnings"][-1]
    shown = sent[items] if items else sent[:-1]
    assert shown and all("truncated" not in item for item in shown)
    assert count is None or sent[count] == len(shown)
    if "summary" in sent:  # of all conflicts, as its warning says
        assert sent["summary"]["total_conflicts"] > len(shown)
    assert 250_000 < largest < 1_002_000


def test_response_limit_follows_the_setting_of_the_current_service(monkeypatch):
    mcp = FastMCP("test")
    for limit in ("300000", "1000", "600000"):
        monkeypatch.setenv("ICAL_MAX_RESULT_CHARS", limit)
        MultiCalendarService([], mcp=mcp).close()
    limits = [
        each.max_bytes for each in mcp.middleware if isinstance(each, ResponseLimit)
    ]
    assert limits == [2_000_000]


def test_result_that_cannot_be_shortened_becomes_an_error(server_with):
    """The last line: whatever a tool returns, the response fits."""
    mcp = server_with()
    mcp.tool(name="long")(lambda: {"text": "\xe9" * 200_000})
    [result], largest = _call_as_events(mcp, [("long", {})])
    assert result.is_error
    assert "too large" in result.structured_content["error"]
    assert largest < 2_000


def test_response_limit_holds_without_any_calendar(monkeypatch):
    """The server's own tools answer before, and without, a calendar service."""
    monkeypatch.setattr("dotenv.dotenv_values", lambda path: {})
    spec = importlib.util.find_spec("src.server")
    server = importlib.util.module_from_spec(spec)  # no other test has touched this one
    spec.loader.exec_module(server)
    monkeypatch.setattr(server, "get_cache_service", lambda: Cache(MemoryBackend()))

    async def call():
        async with Client(server.mcp) as client:
            return await client.call_tool_mcp("clear_cache", {"pattern": "q" * 600_000})

    result = asyncio.run(call())
    assert result.is_error
    assert result.structured_content == {
        "error": "The result is too large for one response",
        "truncated": True,
    }


def test_concurrent_queries_over_mixed_feeds_fit_into_sse_events(server_with):
    """Each feed gets a share of one result, so their texts add up in it."""
    at = [f"DTSTART:2026{i % 9 + 1:02}{i % 28 + 1:02}T100000Z" for i in range(200)]
    mcp = server_with(
        [
            _vevent(f"a{i}", day, "DESCRIPTION:" + "\\\\" * 4000)
            for i, day in enumerate(at)
        ],
        [
            _vevent(f"b{i}", day, "DESCRIPTION:" + "\U0001f600" * 2040)
            for i, day in enumerate(at)
        ],
        [_vevent(f"m{i}" + "\U0001f600" * 60, _in_days(0.1)) for i in range(200)],
    )
    calls = [
        ("get_events_between_dates",
         {"start_date": f"2026-0{i % 3 + 1}-{i % 28 + 1:02}", "end_date": "2026-12-20"})
        for i in range(40)
    ]  # fmt: skip
    results, largest = _call_as_events(mcp, calls)
    assert all('"truncated":true' in result.content[0].text for result in results)
    assert largest < 950_000


QUERY_TOOLS = {
    "between": lambda s: s.get_events_between_resource("2026-01-02", "2026-01-04"),
    "week": lambda s: s.get_week_events_resource(),
    "today": lambda s: s.get_today_events_resource(),
    "upcoming": lambda s: s.get_upcoming_events_resource(),
    "search": lambda s: s.search_events_resource("once"),
    "search-feed": lambda s: s.search_events_resource("once", feed="Test"),
    "conflicts": lambda s: s.get_conflicts_resource(),
    "analyze": lambda s: s.analyze_conflicts_for_mcp("7"),
}


@pytest.mark.parametrize("call", QUERY_TOOLS.values(), ids=QUERY_TOOLS)
@pytest.mark.parametrize(
    ("lines", "error", "expected"),
    [
        (None, None, "'Test': not loaded (not fetched yet), events are missing"),
        (None, "ICAL_MAX_FEED_COST", "'Test': not loaded (ICAL_MAX_FEED_COST), events"),
        ([], "HTTP error 500", "last refresh failed (HTTP error 500)"),
        (["RRULE:FREQ=DAILY;INTERVAL=0"], None, "recurrence of 1 event(s) was omitted"),
        (["RECURRENCE-ID:x"], None, "1 event(s) were left out"),
        (
            ["RECURRENCE-ID;RANGE=THISANDPRIOR:20260102T100000Z"],
            None,
            "1 change(s) with an unsupported RANGE",
        ),
    ],
    ids=["not-loaded", "refused", "stale", "recurrence", "event", "range"],
)
def test_query_says_what_its_feeds_lack(call, lines, error, expected):
    service = _service_with(_vevent("a", _IN_RANGE, *(lines or [])))
    [feed] = service.feeds.values()
    if lines is None:
        feed.unload()
    feed.error = error
    result = call(service)
    notice = result[-1] if isinstance(result, list) else result
    assert notice["truncated"] is True
    [warning] = notice["warnings"]
    assert expected in warning


@pytest.mark.parametrize("call", QUERY_TOOLS.values(), ids=QUERY_TOOLS)
@pytest.mark.parametrize(
    "line",
    [
        "ATTENDEE:a\\nb",
        "ORGANIZER:\\n",
        "RRULE:FREQ=DAILY;UNTIL=20260302T235960",
        "DTEND:x",
        None,
    ],
)
def test_broken_event_hides_only_itself(call, line):
    """Should one get past the filter and the check of the load: read without them."""

    def events(uid, start=None, *lines):
        """One that recurs every day, and one that the upcoming events include."""
        rule = "RRULE:FREQ=DAILY"
        if lines and lines[0].startswith("RRULE"):
            rule = "STATUS:x"
        return [
            _vevent(f"once-{uid}0", start or "DTSTART:20260102T000000Z", rule, *lines),
            _vevent(f"once-{uid}1", start or _in_days(1), *lines),
        ]

    broken = events("bad", None, line) if line else events("bad", "DTSTART:x")
    length = "DURATION:PT20H"
    service = _service_with()
    [feed] = service.feeds.values()
    other = CalendarFeed("https://example.com/b", "Test")
    service.feeds[other.id] = other
    feed.calendar = Calendar.from_ical(_calendar(*broken, *events("a", None, length)))
    other.calendar = Calendar.from_ical(_calendar(*events("b", None, length)))

    result = call(service)
    text = json.dumps(result)
    assert "once-a" in text
    assert "once-b" in text or '"feed": "Test"' in text
    assert "once-bad" not in text
    notice = result[-1] if isinstance(result, list) else result
    assert notice["truncated"] is True
    assert "invalid event(s) omitted" in notice["warnings"][0]


def test_collecting_stops_at_the_result_limit(monkeypatch):
    """No occurrence is built that is not returned, and they share their text."""
    monkeypatch.setenv("ICAL_MAX_RESULT_CHARS", "50000")
    service = _service_with(
        _vevent("a", _HOSTILE_START, "RRULE:FREQ=DAILY", "DESCRIPTION:" + "x" * 4000),
        _vevent("b", _HOSTILE_START, "RRULE:FREQ=DAILY"),
    )
    build = recurring_ical_events.Occurrence.as_component
    with patch.object(
        recurring_ical_events.Occurrence,
        "as_component",
        autospec=True,
        side_effect=build,
    ) as built:
        result = service.get_events_between_resource("2026-01-01", "2026-12-31")
    assert 10 <= len(result["events"]) < 13
    assert built.call_count == len(result["events"]) + 1
    assert len({id(event["description"]) for event in result["events"]}) == 1


def test_large_feed_does_not_crowd_out_the_others(monkeypatch):
    monkeypatch.setenv("ICAL_MAX_RESULT_CHARS", "50000")
    large, smaller = (
        _vevent(name, _HOSTILE_START, "RRULE:FREQ=MINUTELY", "LOCATION:" + "x" * size)
        for name, size in (("large", 5000), ("smaller", 4000))
    )
    service = _service_with(large)
    for name, event in (("b", ONCE), ("c", smaller)):
        feed = CalendarFeed(f"https://example.com/{name}.ics", name)
        feed.load(_calendar(event), 10)
        service.feeds[feed.id] = feed
    result = service.get_events_between_resource("2026-01-02", "2026-01-04")
    names = [event["summary"] for event in result["events"]]
    assert names.count("once") == 1
    # What the small feed leaves of its share goes to the large ones, and no more.
    assert 40_000 < len(json.dumps(result)) < 52_000
    # Events that start together are in the order of the feeds.
    assert names[:4] == ["large", "smaller"] * 2


def test_reversed_range_is_empty_and_not_flagged():
    service = _service_with(
        _vevent("moved", "DTSTART:20260101T080000Z", "RRULE:FREQ=DAILY"),
        _vevent("moved", "DTSTART:20260305T120000Z", "RECURRENCE-ID:20260304T080000Z"),
    )
    assert service.get_events_between_resource("2026-04-15", "2026-02-15") == {
        "start_date": "2026-04-15",
        "end_date": "2026-02-15",
        "events": [],
        "events_count": 0,
    }


@pytest.mark.parametrize(
    ("call", "allowed"),
    [
        (lambda s: s.get_events_between_resource("2026-01-01", "2026-01-11"), True),
        (lambda s: s.get_events_between_resource("2026-01-01", "2026-01-12"), False),
        (lambda s: s.analyze_conflicts_for_mcp("10"), True),
        (lambda s: s.analyze_conflicts_for_mcp("11"), False),
    ],
    ids=["between-at-limit", "between-over", "analyze-at-limit", "analyze-over"],
)
def test_query_range_limit(monkeypatch, call, allowed):
    monkeypatch.setenv("ICAL_MAX_QUERY_DAYS", "10")
    result = call(_service_with(ONCE))
    assert ("error" not in result) is allowed
    if not allowed:
        assert "11 days" in result["error"]
        assert "ICAL_MAX_QUERY_DAYS" in result["error"]


@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.get_conflicts_resource(),
        lambda s: s.analyze_conflicts_for_mcp("7", min_overlap_minutes="999"),
    ],
    ids=["simple", "analyze-all-filtered-out"],
)
def test_conflict_detection_is_bounded(monkeypatch, call):
    monkeypatch.setattr(expansion, "MAX_CONFLICT_PAIRS", 10)
    start = datetime.now(UTC) + timedelta(days=1)
    overlapping = [
        _vevent(
            f"e{i}",
            f"DTSTART:{start + timedelta(minutes=i):%Y%m%dT%H%M%SZ}",
            "DURATION:PT1H",
        )
        for i in range(8)
    ]
    result = call(_service_with(*overlapping))
    assert len(result["conflicts"]) <= 10
    assert result["truncated"] is True
    assert "10" in result["warnings"][0]


def test_list_tool_ends_with_a_notice_when_truncated(monkeypatch):
    """get_today_events returns a bare list, so the flag is its last item."""
    monkeypatch.setenv("ICAL_MAX_OCCURRENCES_PER_EVENT", "5")
    yesterday = datetime.now(UTC) - timedelta(days=1)
    service = _service_with(
        _vevent("m", f"DTSTART:{yesterday:%Y%m%dT%H%M%SZ}", "RRULE:FREQ=MINUTELY")
    )
    *events, notice = service.get_today_events_resource()
    assert [event["summary"] for event in events] == ["m"] * 5
    assert notice["truncated"] is True
    assert "first 5" in notice["warnings"][0]
