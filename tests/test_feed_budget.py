"""The cost budget: what items cost, and the limits per feed and for the process."""

import asyncio
import json
import logging
import os
import resource
import subprocess
import sys
import threading
import tracemalloc
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP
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
    previous = _load(feed, 1_000, max_feed=COST)
    with pytest.raises(
        FeedFetchError, match=rf"cost {COST} is 1 over .* {COST - 1} .*FEED_COST"
    ):
        _load(feed, 1_000, max_feed=COST - 1)
    assert feed.calendar is previous


@pytest.mark.parametrize(
    ("loaded", "replaces", "cost", "excess"),
    [
        ([], None, 300, 0),
        ([], None, 301, 2),  # could not be refreshed
        ([200], None, 200, 0),
        ([250], None, 250, 150),
        ([250], None, 99, 0),
        ([250, 99], None, 2, 1),  # the largest sets the room, not the new one
        ([100] * 4, None, 100, 0),
        ([100] * 5, None, 100, 100),
        ([200, 200], 0, 200, 0),
        ([200, 200], 0, 201, 1),
        ([50, 50, 200], 0, 250, 150),  # fits now, but no refresh would after it
        ([50, 50, 200], 0, 150, 0),
    ],
)
def test_admission_leaves_room_for_a_refresh(loaded, replaces, cost, excess):
    budget, limit = CostBudget(), 600
    tickets = [budget.reserve(each, 10**9) for each in loaded]
    old = None if replaces is None else tickets[replaces]
    if not excess:
        budget.reserve(cost, limit, old)
        assert budget.held == sum(loaded) + cost
        return
    with pytest.raises(FeedFetchError, match=rf"\b{excess} over .*TOTAL_COST"):
        budget.reserve(cost, limit, old)
    assert budget.held == sum(loaded)


def test_total_counts_every_calendar_that_exists(budget):
    feed = CalendarFeed("https://example.com/a")
    previous = _load(feed, 2 * COST)
    _load(feed, 2 * COST)
    assert budget.held == 2 * COST  # the replaced calendar is still in use here
    with pytest.raises(FeedFetchError, match=rf"total .* to {3 * COST}, {COST} over"):
        _load(feed, 2 * COST)
    del previous
    assert budget.held == COST


def test_failed_parse_returns_its_reservation(budget):
    feed = CalendarFeed("https://example.com/x")
    with (
        patch("src.services.ical.Calendar.from_ical", side_effect=ValueError),
        pytest.raises(ValueError),
    ):
        _load(feed, 2 * COST)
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
        thread = threading.Thread(target=_load, args=(first, 2 * COST))
        thread.start()
        assert parsing.wait(5)
        with pytest.raises(FeedFetchError, match="ICAL_MAX_TOTAL_COST"):
            _load(second, 2 * COST)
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
    """In the tool result and the log, without the URL or a name made from it.

    The second feed is refused for the room that refreshing the first one needs.
    """
    monkeypatch.setenv("ICAL_MAX_TOTAL_COST", str(3 * COST - 1))
    caplog.set_level(logging.INFO)
    with patch("src.services.ical.FeedDownloader.fetch", return_value=BODY):
        service = MultiCalendarService(
            [{"url": f"https://h.example/{path}"} for path in ("token-a", "token-b")]
        )
        service.stop()
        caplog.clear()
        service.refresh_all_calendars()

    listed = service.get_feeds_list_resource()
    assert listed["cost"] == {
        "total": COST, "max_total": 3 * COST - 1, "max_per_feed": 250_000,
    }  # fmt: skip
    loaded, refused = listed["feeds"]
    assert (loaded["cost"], loaded["error"]) == (COST, None)
    assert refused["cost"] == 0
    assert "to refresh" in refused["error"]
    assert "1 over the limit" in refused["error"]
    assert "ICAL_MAX_TOTAL_COST" in refused["error"]

    [line] = [m for m in caplog.messages if "loaded: cost" in m]
    assert line.startswith(f"Feed {loaded['id']} loaded: cost {COST} ")
    assert "h.example" not in line


# Shapes of a feed set that fills the budget: (shape, cost) per feed. The last feed of
# each is refused, before it is parsed. Time zones alone cannot fill it.
FULL = {
    shape: [(shape, 45_000)] * 12 + [(shape, 240_000)]
    for shape in SHAPES
    if shape != "zones"
} | {
    "mixed": [
        *[("properties", 95_000), ("one-emoji", 95_000), ("zoned-dates", 95_000)],
        *[("year-days", 95_000), ("emoji-text", 95_000), ("properties", 240_000)],
    ],
    "two-large": [("properties", 195_000)] * 2 + [("one-emoji", 240_000)],
}


async def _use(mcp, service, load_all):
    async with Client(mcp) as client:

        async def query(day):
            result = await client.call_tool_mcp(
                "get_events_between_dates",
                {"start_date": f"2026-01-{day:02}", "end_date": "2026-12-31"},
            )
            assert not result.is_error
            # As the HTTP transport encodes it. Text in it is JSON within JSON.
            size = len(result.model_dump_json().encode())
            assert size < 4 * service.max_result_chars

        for day in (1, 2):
            load_all()
            await query(day)
            for tool, arguments in (
                ("search_calendar_events", {"query": "u"}),
                ("analyze_calendar_conflicts", {"days_ahead": "365"}),
            ):
                result = await client.call_tool_mcp(tool, arguments)
                assert not result.is_error
        await asyncio.gather(*map(query, range(3, 7)))


def _peak_of_a_full_budget(name):
    """Peak memory in MB of this process, after loads, refreshes and MCP tool calls."""
    bodies = []
    for shape, cost in FULL[name]:
        count, components = SHAPES[shape]
        each = _cost(*components(count)) / count
        bodies.append(_calendar(*components(int(cost / each))))
    mcp = FastMCP("test")
    service = MultiCalendarService([], mcp=mcp)
    service.stop()
    for i in range(len(bodies)):
        feed = CalendarFeed(f"https://h.example/{i}")
        service.feeds[feed.id] = feed

    def load_all():
        *accepted, refused = zip(service.feeds.values(), bodies, strict=True)
        for feed, body in accepted:
            feed.load(body, 50_000)
        with pytest.raises(FeedFetchError, match="ICAL_MAX_TOTAL_COST"):
            refused[0].load(refused[1], 50_000)

    asyncio.run(_use(mcp, service, load_all))
    unit = 2**20 if sys.platform == "darwin" else 2**10
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / unit


@pytest.mark.skipif(
    "TEST_MEMORY" not in os.environ, reason="TEST_MEMORY not set: needs 700 MB"
)
@pytest.mark.parametrize("name", FULL)
def test_process_stays_under_700_mb(name):
    peak = _peak_of_a_full_budget.__name__
    code = f"from {__name__} import {peak}; print({peak}({name!r}))"
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert float(result.stdout.split()[-1]) < 700
