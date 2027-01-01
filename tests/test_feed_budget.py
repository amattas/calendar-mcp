"""The cost budget: what items cost, and the limits per feed and for the process."""

import json
import logging
import os
import resource
import subprocess
import sys
import threading
import tracemalloc
from contextlib import suppress
from unittest.mock import patch

import pytest
from icalendar import Calendar

from src import server
from src.services import feed_filter, ical
from src.services.feed_budget import CostBudget
from src.services.feed_fetch import FeedFetchError
from src.services.ical import CalendarFeed, MultiCalendarService

from .test_ical import _calendar, _vevent, _zone
from .test_log_redaction import fresh_services  # noqa: F401

START = "DTSTART:20260102T100000Z"
EMOJI = "\U0001f600"
DAYS = ",".join(map(str, range(1, 101)))


def _cost(*components):
    return feed_filter.filter_feed(_calendar(*components), 50_000).cost


@pytest.mark.parametrize(
    ("lines", "cost"),
    [
        (["LOCATION:a"], 1),
        (["DTEND:20260102T110000Z"], 2),
        (["DTEND;TZID=UTC:20260102T110000"], 3),
        (["RRULE:FREQ=DAILY"], 3),
        ([f"RRULE:FREQ=YEARLY;BYYEARDAY={DAYS}"], 203),
        (["RRULE:FREQ=DAILY"] * 2, 6),
        (["EXDATE:20260103T100000Z,20260104T100000Z"], 4),
        (["RDATE;VALUE=PERIOD:20260103T100000Z/PT1H"], 5),
        (["ATTENDEE:mailto:a@example.com"] * 3, 3),
        (["CATEGORIES:a,b", "CATEGORIES:c"], 4),
        ([], 0),
        (["X-OTHER:a", "RRULE:FREQ=DAILY;INTERVAL=0"], 0),  # not kept
    ],
)
def test_cost_of_an_events_lines(monkeypatch, lines, cost):
    monkeypatch.setattr(feed_filter, "COST_TEXT_BYTES", 10**9)
    bare = _vevent("a", START)
    event = feed_filter.COST_EVENT + 4  # UID, SUMMARY and DTSTART, which is a date
    assert _cost(bare, bare) - _cost(bare) == event
    assert _cost(_vevent("a", START, *lines)) - _cost(bare) == cost


@pytest.mark.parametrize(
    ("text", "bytes_per_character"),
    [("a", 1), ("\u00e9", 1), ("\u4e00", 2), (EMOJI, 4)],
)
def test_cost_of_text_depends_on_its_widest_character(text, bytes_per_character):
    event = _vevent("a", START, "DESCRIPTION:" + "a" * 7_999 + text)
    extra = _cost(event) - _cost(_vevent("a", START))
    expected = 8_000 * bytes_per_character / feed_filter.COST_TEXT_BYTES
    assert expected <= extra <= expected + 10


def _events(count, *lines, start=START):
    return [_vevent(f"u{i}", start, *lines) for i in range(count)]


# Name: (events for a quick test, the components of a feed with that many events).
SHAPES = {
    "bare": (1_000, lambda n: _events(n)),
    "year-days": (100, lambda n: _events(n, f"RRULE:FREQ=YEARLY;BYYEARDAY={DAYS}")),
    "ten-rules": (200, lambda n: _events(n, *["RRULE:FREQ=DAILY;BYDAY=MO,TU,WE"] * 10)),
    "properties": (400, lambda n: _events(
        n, "LOCATION:a", "DESCRIPTION:a", "STATUS:a", "ORGANIZER:a", "SEQUENCE:1",
        "DURATION:PT1H", "RRULE:FREQ=DAILY;BYDAY=MO,TU;WKST=MO", "ATTENDEE:a",
        "CATEGORIES:b", "EXDATE:20260104T000000Z", "RDATE:20260105T000000Z",
    )),
    "properties-emoji": (400, lambda n: _events(
        n, f"LOCATION:a{EMOJI}", f"DESCRIPTION:a{EMOJI}", f"STATUS:a{EMOJI}",
        "RRULE:FREQ=DAILY;BYDAY=MO,TU;WKST=MO", "ATTENDEE:a", "ATTENDEE:b",
    )),
    "zoned-dates": (400, lambda n: _events(
        n, "DTEND;TZID=America/New_York;VALUE=DATE-TIME:20260102T235900",
        "RECURRENCE-ID;TZID=America/New_York;RANGE=THISANDFUTURE:20260102T000000",
        start="DTSTART;TZID=America/New_York:20260102T100000",
    )),
    "rdate-lines": (5, lambda n: _events(
        n, *["RDATE;TZID=America/New_York:20260105T000000"] * 500
    )),
    "attendees": (10, lambda n: _events(n, *["ATTENDEE:a"] * 500)),
    "categories": (10, lambda n: _events(n, "CATEGORIES:" + ",".join(["a"] * 500))),
    "long-text": (100, lambda n: _events(n, "DESCRIPTION:" + "a" * 8_000)),
    "one-emoji": (100, lambda n: [
        *_events(n, "DESCRIPTION:" + "a" * 8_000), _vevent(EMOJI, START),
    ]),
    "emoji-text": (100, lambda n: _events(n, "DESCRIPTION:" + EMOJI * 8_000)),
    "zones": (20, lambda n: [
        line for _ in range(min(n, 45)) for line in _zone("FREQ=YEARLY;BYMONTH=3")
    ]),
}  # fmt: skip


@pytest.mark.parametrize("shape", SHAPES)
def test_cost_covers_the_memory_of_a_load(shape):
    """One unit is at most 0.5 KB; the limits' guarantee rests on it."""
    count, components = SHAPES[shape]
    body = _calendar(*components(count))
    feed = CalendarFeed("https://example.com/x")
    feed.load(_calendar(_vevent("warm-up", START)), 50_000)
    tracemalloc.start()
    try:
        feed.load(body, 50_000)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak <= feed.cost * 500


@pytest.fixture
def budget(monkeypatch):
    """An empty budget: other tests' calendars may still exist."""
    budget = CostBudget()
    monkeypatch.setattr(ical, "BUDGET", budget)
    return budget


BODY = _calendar(_vevent("a", START))
COST = _cost(_vevent("a", START))


def _load(feed, max_total, max_feed=1_000):
    return feed.load(BODY, 50_000, max_feed, max_total)


def test_feed_over_its_limit_is_refused(budget):
    feed = CalendarFeed("https://example.com/x")
    previous = _load(feed, COST, max_feed=COST)
    with pytest.raises(
        FeedFetchError, match=rf"cost {COST} is 1 over .* {COST - 1} .*FEED_COST"
    ):
        _load(feed, 1_000, max_feed=COST - 1)
    assert feed.calendar is previous


def test_total_counts_every_calendar_that_exists(budget):
    """Two feeds fit, and with them no third calendar, not even to refresh one."""
    first, second = (CalendarFeed(f"https://example.com/{i}") for i in "ab")
    previous = _load(first, 2 * COST)
    _load(second, 2 * COST)
    with pytest.raises(
        FeedFetchError, match=rf"total .* to {3 * COST}, {COST} over .*TOTAL_COST"
    ):
        _load(first, 2 * COST)
    assert first.calendar is previous
    assert budget.held == 2 * COST

    second.unload()
    _load(first, 2 * COST)
    assert budget.held == 2 * COST  # the replaced calendar is still in use here
    del previous
    assert budget.held == COST


def test_failed_parse_returns_its_reservation(budget):
    feed = CalendarFeed("https://example.com/x")
    with (
        patch("src.services.ical.Calendar.from_ical", side_effect=ValueError),
        pytest.raises(ValueError),
    ):
        _load(feed, COST)
    assert budget.held == 0


def test_calendar_being_parsed_is_counted(budget):
    """Two loads at once cannot both pass the check."""
    parsing, proceed = threading.Event(), threading.Event()
    parse = Calendar.from_ical

    def slow_parse(text):
        parsing.set()
        assert proceed.wait(5)
        return parse(text)

    first, second = (CalendarFeed(f"https://example.com/{i}") for i in "ab")
    with patch("src.services.ical.Calendar.from_ical", side_effect=slow_parse):
        thread = threading.Thread(target=_load, args=(first, COST))
        thread.start()
        assert parsing.wait(5)
        with pytest.raises(FeedFetchError, match="ICAL_MAX_TOTAL_COST"):
            _load(second, COST)
        proceed.set()
        thread.join(5)
    assert first.calendar is not None


def test_replaced_service_frees_its_calendars(monkeypatch, budget, fresh_services):  # noqa: F811
    """Also while something, such as a registered tool, still refers to the service."""
    monkeypatch.setenv("ICAL_MAX_TOTAL_COST", str(2 * COST))
    services = []
    with patch("src.services.ical.FeedDownloader.fetch", return_value=BODY):
        for path in "ab":
            monkeypatch.setenv(
                "ICAL_FEED_CONFIGS", json.dumps([{"url": f"https://h.example/{path}"}])
            )
            services.append(server.get_ical_service())
            [feed] = services[-1].feeds.values()
            assert feed.error is None
            assert budget.held == COST
        services[0].refresh_all_calendars()  # was still in progress
        services[0]._auto_refresh()
    assert budget.held == COST
    assert services[0]._refresh_timer is None


def test_cost_is_reported(monkeypatch, caplog, budget):
    """In the tool result and the log, without the URL or a name made from it."""
    monkeypatch.setenv("ICAL_MAX_TOTAL_COST", str(2 * COST - 1))
    caplog.set_level(logging.INFO)
    with patch("src.services.ical.FeedDownloader.fetch", return_value=BODY):
        service = MultiCalendarService(
            [{"url": f"https://h.example/{path}"} for path in ("token-a", "token-b")]
        )
    service.stop()

    listed = service.get_feeds_list_resource()
    assert listed["cost"] == {
        "total": COST, "max_total": 2 * COST - 1, "max_per_feed": 250_000,
    }  # fmt: skip
    loaded, refused = listed["feeds"]
    assert (loaded["cost"], loaded["error"]) == (COST, None)
    assert refused["cost"] == 0
    assert "1 over the limit" in refused["error"]
    assert "ICAL_MAX_TOTAL_COST" in refused["error"]

    [line] = [m for m in caplog.messages if "loaded: cost" in m]
    assert line.startswith(f"Feed {loaded['id']} loaded: cost {COST} ")
    assert "h.example" not in line


def _peak_of_a_full_budget(shape):
    """Peak memory in MB of this process, after it loaded, refreshed and queried.

    Without the MCP response: its size follows ICAL_MAX_RESULT_CHARS, not the feeds.
    """
    count, components = SHAPES[shape]
    each = _cost(*components(count)) / count
    bodies = [
        _calendar(*components(int(cost / each))) for cost in (240_000, 240_000, 100_000)
    ]
    service = MultiCalendarService([])
    service.stop()
    for i, body in enumerate(bodies):
        feed = CalendarFeed(f"https://h.example/{i}")
        feed.load(body, 50_000)
        service.feeds[feed.id] = feed
    for _ in range(2):  # refused, and with one feed less accepted
        for feed, body in zip(service.feeds.values(), bodies, strict=True):
            with suppress(FeedFetchError):
                feed.load(body, 50_000)
        feed.unload()
    service.query_events("2026-01-01", "2026-12-31")
    service.query_search("u")
    unit = 2**20 if sys.platform == "darwin" else 2**10
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit


@pytest.mark.skipif(
    "TEST_MEMORY" not in os.environ, reason="TEST_MEMORY not set: needs 700 MB"
)
@pytest.mark.parametrize("shape", SHAPES)
def test_process_stays_under_700_mb(shape):
    name = _peak_of_a_full_budget.__name__
    code = f"from {__name__} import {name}; print({name}({shape!r}))"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert float(result.stdout.split()[-1]) < 700
