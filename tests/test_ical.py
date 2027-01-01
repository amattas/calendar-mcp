"""Unit tests for iCalendar service"""

import base64
import gzip
import io
import threading
import time
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest
import recurring_ical_events
import requests
from icalendar import Calendar, Event

from src.services import expansion
from src.services.feed_fetch import FeedDownloader
from src.services.ical import CalendarFeed, MultiCalendarService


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
            url="https://example.com/calendar.ics", name="Work Calendar"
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

    @patch("icalendar.Calendar.from_ical")
    @patch("requests.Session.send")
    def test_refresh_single_calendar_success(self, mock_get, mock_from_ical):
        """Test successful calendar refresh"""
        service = MultiCalendarService([])
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        service.feeds[feed.id] = feed

        mock_get.side_effect = _ok_response

        # Mock calendar parsing
        mock_calendar = MagicMock()
        mock_from_ical.return_value = mock_calendar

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

    @patch("recurring_ical_events.of")
    def test_get_events_single_feed(self, mock_recurring):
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

        # Mock the recurring_ical_events.of().between() chain
        mock_between = MagicMock(return_value=[event])
        mock_recurring.return_value.between = mock_between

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

    @patch("recurring_ical_events.of")
    def test_get_events_with_pagination(self, mock_recurring):
        """Test getting events with pagination"""
        service = MultiCalendarService([])

        # Create mock feed with calendar
        feed = CalendarFeed("https://example.com/test.ics", "Test")
        cal = Calendar()
        cal.add("prodid", "-//Test//Test//EN")
        cal.add("version", "2.0")

        # Create 10 mock events
        mock_events = []
        for i in range(10):
            event = Event()
            event.add("summary", f"Event {i}")
            event.add("dtstart", datetime(2024, 1, i + 1, 10, 0, 0, tzinfo=UTC))
            event.add("dtend", datetime(2024, 1, i + 1, 11, 0, 0, tzinfo=UTC))
            event.add("uid", f"event-{i}@example.com")
            cal.add_component(event)
            mock_events.append(event)

        feed.calendar = cal
        service.feeds[feed.id] = feed

        # Mock the recurring_ical_events.of().between() chain
        mock_between = MagicMock(return_value=mock_events)
        mock_recurring.return_value.between = mock_between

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
        ("/redirect-loop", "redirects"),
        ("/drip-body", "timed out"),
        ("/drip-headers", "timed out"),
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


def _service_with(*vevents):
    service = MultiCalendarService([])
    service.stop()
    feed = CalendarFeed("https://example.com/test.ics", "Test")
    feed.calendar = Calendar.from_ical(
        "\r\n".join(["BEGIN:VCALENDAR", "VERSION:2.0", *vevents, "END:VCALENDAR", ""])
    )
    service.feeds[feed.id] = feed
    return service


ONCE = _vevent("once", "DTSTART:20260103T100000Z")
_0_TO_59 = ",".join(map(str, range(60)))


@pytest.mark.parametrize(
    ("rule", "start", "kept", "warning"),
    [
        ("FREQ=MINUTELY", "20260101T000000Z", 50, "first 50"),
        ("FREQ=SECONDLY", "20000101T000000Z", 0, "omitted"),
        ("FREQ=DAILY;INTERVAL=0;BYMONTH=2", "20260101T000000Z", 0, "omitted"),
        ("FREQ=SECONDLY;BYSETPOS=5", "20260101T000000Z", 0, "omitted"),
        (
            f"FREQ=DAILY;BYHOUR=0,1,2;BYMINUTE={_0_TO_59};BYSECOND={_0_TO_59}",
            "20260101T000000Z",
            0,
            "omitted",
        ),
    ],
    ids=["minutely", "secondly-since-2000", "interval-0", "never-matches", "time-set"],
)
def test_hostile_rule_is_cut_short_and_reported(
    monkeypatch, rule, start, kept, warning
):
    monkeypatch.setenv("ICAL_MAX_OCCURRENCES_PER_EVENT", "50")
    hostile = _vevent("hostile", f"DTSTART:{start}", f"RRULE:{rule}")
    service = _service_with(hostile, ONCE)

    result = service.get_events_between_resource("2026-01-02", "2026-01-04")

    summaries = [event["summary"] for event in result["events"]]
    assert summaries.count("once") == 1  # the other events of the feed survive
    assert summaries.count("hostile") == kept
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


def test_expansion_within_limits_matches_the_library():
    """Guarded expansion changes nothing for ordinary rules, and adds no flag."""
    service = _service_with(
        ONCE,
        _vevent(
            "dst",
            "DTSTART;TZID=America/New_York:20251020T090000",
            "DTEND;TZID=America/New_York:20251020T093000",
            "RRULE:FREQ=WEEKLY;BYDAY=MO,WE;UNTIL=20260131T000000",
            "EXDATE;TZID=America/New_York:20260107T090000",
        ),
        _vevent("moved", "DTSTART:20260101T080000Z", "RRULE:FREQ=DAILY;COUNT=10"),
        _vevent(
            "moved",
            "DTSTART:20260105T120000Z",
            "RECURRENCE-ID:20260104T080000Z",
        ),
        _vevent("all-day", "DTSTART;VALUE=DATE:20200110", "RRULE:FREQ=YEARLY"),
        _vevent("rdate", "DTSTART:20251201T080000Z", "RDATE:20260110T080000Z"),
        _vevent(
            "part-day",
            "DTSTART:20260108T090000Z",
            "RRULE:FREQ=MINUTELY;INTERVAL=20;BYHOUR=9,10;BYDAY=TH",
        ),
    )
    [feed] = service.feeds.values()
    start, end = datetime(2025, 12, 1, tzinfo=UTC), datetime(2026, 2, 1, tzinfo=UTC)
    expected = sorted(
        (str(e["SUMMARY"]), service._event_to_dict(e, feed)["start"])
        for e in recurring_ical_events.of(feed.calendar).between(start, end)
    )

    result = service.get_events_between_resource("2025-12-01", "2026-02-01")

    assert sorted((e["summary"], e["start"]) for e in result["events"]) == expected
    assert {name for name, _ in expected} == {
        "once", "dst", "moved", "all-day", "rdate", "part-day",
    }  # fmt: skip
    assert not {"truncated", "warnings"} & result.keys()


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
