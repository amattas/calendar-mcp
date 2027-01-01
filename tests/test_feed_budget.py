"""The cost budget: what items cost, and the limits per feed and for the process."""

import asyncio
import gc
import json
import logging
import os
import resource
import subprocess
import sys
import threading
import tracemalloc
import weakref
from collections import Counter
from unittest.mock import patch

import pytest
from fastmcp import Client, FastMCP
from icalendar import Calendar

from src import server
from src.services import feed_budget, feed_filter, ical
from src.services.feed_budget import BYTES_PER_UNIT, CostBudget, MemoryCheck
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
        (["EXDATE;VALUE=DATE:20260103,20260104"], 6),
        (["RDATE;VALUE=PERIOD:20260103T100000Z/PT1H"], 4),
        (["ATTENDEE:mailto:a@example.com"] * 3, 3),
        (["CATEGORIES:a,b", "CATEGORIES:c"], 4),
        ([], 0),
        # Not kept.
        (
            [
                "X-OTHER:a",
                "RRULE:FREQ=DAILY;INTERVAL=0",
                "DTEND;VALUE=RECUR:FREQ=DAILY",
            ],
            0,
        ),
    ],
)
def test_cost_of_an_events_lines(monkeypatch, lines, cost):
    monkeypatch.setattr(feed_filter, "COST_TEXT_BYTES", 10**9)
    bare = _vevent("a", START)
    event = feed_filter.COST_EVENT + 4  # UID, SUMMARY and DTSTART, which is a date
    assert _cost(bare, bare) - _cost(bare) == event
    assert _cost(_vevent("a", START, *lines)) - _cost(bare) == cost


# An input line, and what the calendar library gets to see of it.
@pytest.mark.parametrize(
    ("line", "written"),
    [
        ("DTEND;X=y;VALUE=date-time:20260102T110000", "DTEND:20260102T110000"),
        ("DTEND;VALUE=DATE-TIME:20260102", "DTEND;VALUE=DATE:20260102"),
        ("DTEND;VALUE=DATE:20260102T110000", "DTEND;VALUE=DATE:20260102"),
        (
            "DTEND;TZID=Eastern Time (US, Canada):20260102T110060",
            'DTEND;TZID="Eastern Time (US, Canada)":20260102T110059',
        ),
        ("DTEND;VALUE=RECUR:FREQ=DAILY", None),
        ("DTEND:20260230", None),
        ("DTEND:20260102T250000", None),
        ("DTEND:00010101T000000", None),  # overflows when it is converted to UTC
        ("DTEND;TZID=a^b:20260102T110000", None),
        (
            "RDATE:20260103T100000Z,x,20260104T100000Z/PT1H,",
            "RDATE:20260103T100000Z|RDATE;VALUE=PERIOD:20260104T100000Z/P0DT1H0M0S",
        ),
        ("RDATE:20260104T100000Z/20260104T090000Z", None),
        ("EXDATE:20260104T100000Z/PT1H", None),
        (
            "RECURRENCE-ID;range=thisAndFuture;TZID=UTC:20260102T100000",
            'RECURRENCE-ID;RANGE=THISANDFUTURE;TZID="UTC":20260102T100000',
        ),
        (
            "RECURRENCE-ID;VALUE=DATE;RANGE=THISANDFUTURE:20260102",
            "RECURRENCE-ID;RANGE=THISANDFUTURE;VALUE=DATE:20260102",
        ),
        ("RECURRENCE-ID;RANGE=THISANDPRIOR:20260102", "RECURRENCE-ID;VALUE=DATE:20260102"),
        ("RECURRENCE-ID;RANGE=THISANDFUTURES:20260102", "RECURRENCE-ID;VALUE=DATE:20260102"),
        ("EXDATE;RANGE=THISANDFUTURE:20260102", "EXDATE;VALUE=DATE:20260102"),
        ("DURATION:+PT90M", "DURATION:P0DT1H30M0S"),
        ("DURATION:-P2W", "DURATION:-P14DT0H0M0S"),
        ("DURATION:P", None),
        ("DURATION:P900000D", None),
        ("SEQUENCE:007", "SEQUENCE:7"),
        ("SEQUENCE:1e9", None),
        ("LOCATION;LANGUAGE=en:a\\, b\\N\x07\\x;c", "LOCATION:a\\, b\\n\\\\x\\;c"),
        ("ATTENDEE;CN=a:mailto:a@b.c", "ATTENDEE:mailto:a@b.c"),
        ("CATEGORIES;VALUE=RECUR:a\\,b,,c", "CATEGORIES:a\\,b,c"),
        ("RRULE;X=y:byday=+1MO;FREQ=MONTHLY;COUNT=05",
         "RRULE:BYDAY=+1MO;FREQ=MONTHLY;COUNT=5"),
    ],
)  # fmt: skip
def test_values_are_written_again_or_dropped(line, written):
    filtered = feed_filter.filter_feed(_calendar(_vevent("a", START, line)), 10)
    bare = feed_filter.filter_feed(_calendar(_vevent("a", START)), 10)
    added = Counter(filtered.text.split("\r\n")) - Counter(bare.text.split("\r\n"))
    assert list(added) == (written.split("|") if written else [])
    [event] = Calendar.from_ical(filtered.text).walk("VEVENT")
    assert not event.errors


@pytest.mark.parametrize(
    "lines",
    [
        ["X-NO:start"],
        ["DTSTART:x"],
        ["DTSTART;VALUE=RECUR:FREQ=DAILY"],
        [START, "RECURRENCE-ID:x"],
        [START, "RECURRENCE-ID:"],
        [START, 'RECURRENCE-ID;TZID="a:20260102T100000'],
    ],
)
def test_event_without_usable_times_is_left_out(lines):
    """It would show at a wrong time; without its RECURRENCE-ID, as another event."""
    filtered = feed_filter.filter_feed(_calendar(_vevent("a", *lines)), 10)
    assert "VEVENT" not in filtered.text
    assert "1 event(s) were left out" in filtered.warnings[0]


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
        "RECURRENCE-ID;RANGE=THISANDFUTURE;TZID=America/New_York:20260102T000000",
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
    "zone-dates": (4, lambda n: [
        component.replace("RRULE:FREQ=YEARLY", "RDATE:" + ",".join(
            f"{1970 + i // 300}{i // 25 % 12 + 1:02}{i % 25 + 1:02}T000000"
            for i in range(900)
        ))
        for _ in range(min(n, 10)) for component in _zone("FREQ=YEARLY")
    ]),
    # Parameters that make the library build an object for each item of a value.
    **{
        f"value-{kind.lower()}": (40, lambda n, kind=kind, value=value: _events(
            n, f"DTEND;VALUE={kind}:{value}", f"EXDATE;VALUE={kind}:{value}"
        ))
        for kind, value in (
            ("RECUR", "FREQ=DAILY;BYMONTHDAY=" + ",".join("1" * 3_900)),
            ("CATEGORIES", ",".join("a" * 3_900)),
        )
    },
    "malformed": (400, lambda n: _events(
        n, "DTEND:x", "SEQUENCE:x", "DURATION:x", "RDATE:x", "EXDATE:x",
        "RDATE;VALUE=PERIOD:20260105T000000/x", "RRULE:x",
    )),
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
    assert peak <= feed.cost * BYTES_PER_UNIT


_VALUES = {
    feed_filter.TEXT: ["a"],
    feed_filter.ADDRESS: ["a"],
    feed_filter.INTEGER: ["1"],
    feed_filter.DURATION: ["PT1H"],
    feed_filter.DATE: ["20260102"],
    feed_filter.DATE_TIME: ["20260102T100000", "20260102T100000Z"],
    feed_filter.PERIOD: ["20260102T100000/PT1H", "20260102T100000/20260102T110000"],
    feed_filter.OFFSET: ["+0100"],
    feed_filter.RULE: [
        "FREQ=YEARLY;COUNT=2",
        "FREQ=YEARLY;COUNT=9;INTERVAL=2;WKST=MO;BYMONTH=1;BYDAY=1MO;BYHOUR=1;BYMINUTE=2",
        "FREQ=YEARLY;COUNT=2;BYMONTHDAY=" + ",".join(map(str, range(1, 32))),
    ],
}
_REQUIRED = {
    "VCALENDAR": {},
    "VEVENT": {"DTSTART": START},
    "VTIMEZONE": {},
    "STANDARD": {
        "DTSTART": "DTSTART:20200101T000000",
        "TZOFFSETFROM": "TZOFFSETFROM:+0100",
        "TZOFFSETTO": "TZOFFSETTO:+0100",
    },
}
_REQUIRED["DAYLIGHT"] = _REQUIRED["STANDARD"]


def _lines_to_measure():
    """Every kind of line that can be written, alone and with many items."""
    for (component, name, kind), weight in feed_filter.WEIGHTS.items():
        for value in _VALUES[kind]:
            if component in ("STANDARD", "DAYLIGHT") and value.endswith(("Z", "31")):
                continue  # local times and short rules only
            line = f"{name}:{value}"
            yield pytest.param(
                component, name, kind, [line], id=f"{component}-{line}"[:60]
            )
            if kind in (feed_filter.DATE_TIME, feed_filter.PERIOD) and (
                component == "VEVENT"
            ):
                zoned = f"{name};TZID=Europe/Berlin:{value}"
                yield pytest.param(component, name, kind, [zoned], id=zoned[:60])
            if weight.item and kind != feed_filter.RULE:
                many = f"{name}:" + ",".join([value] * 300)
                yield pytest.param(
                    component, name, kind, [many], id=f"{name}-{kind}-many"
                )


def _sample(component, lines, count):
    given = {line.partition(":")[0].partition(";")[0] for line in lines}
    text = "\r\n".join(
        lines + [v for k, v in _REQUIRED[component].items() if k not in given]
    )
    if component == "VCALENDAR":
        return _calendar(text) if text else _calendar()
    if component == "VEVENT":
        return _calendar(*[f"BEGIN:VEVENT\r\n{text}\r\nEND:VEVENT"] * count)
    if component == "VTIMEZONE":
        component = "STANDARD"
        text = "\r\n".join(_REQUIRED[component].values())
    return _calendar(
        *(
            f"BEGIN:VTIMEZONE\r\nTZID:{i}\r\nBEGIN:{component}\r\n{text}\r\n"
            f"END:{component}\r\nEND:VTIMEZONE"
            for i in range(count)
        )
    )


def _load_peak(body):
    """Peak of the memory of a load, and the cost of the feed."""
    feed = CalendarFeed("https://example.com/x")
    tracemalloc.start()
    try:
        feed.load(body, 50_000)
        return tracemalloc.get_traced_memory()[1], feed.cost
    finally:
        tracemalloc.stop()
        feed.unload()


@pytest.mark.parametrize(("component", "name", "kind", "lines"), [*_lines_to_measure()])
def test_weight_covers_the_memory_of_its_line(component, name, kind, lines):
    """For every entry of WEIGHTS; a line that has none cannot be written."""
    count = 20 if "," in lines[0] else 100
    text = feed_filter.filter_feed(_sample(component, lines, 1), 10).text
    parameter = f";VALUE={kind}" if kind in ("DATE", "PERIOD") else ""
    assert f"\r\n{name}{parameter}" in text
    _load_peak(_sample(component, lines, 1))  # warm-up
    peak, cost = _load_peak(_sample(component, lines, count))
    if name not in _REQUIRED[component] and component not in ("VCALENDAR", "VTIMEZONE"):
        base_peak, base_cost = _load_peak(_sample(component, [], count))
        peak, cost = peak - base_peak, cost - base_cost
        if name == "TZNAME":
            return  # always written, so it is part of the base
    assert peak <= cost * BYTES_PER_UNIT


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


@pytest.fixture
def no_gc():
    """Only an explicit collection frees reference cycles."""
    gc.disable()
    yield
    gc.enable()


@pytest.mark.parametrize("cycle", [False, True], ids=["bad-line", "reference-cycle"])
def test_every_refresh_finds_its_budget(monkeypatch, budget, no_gc, cycle):
    """Also if the old calendar is in a reference cycle, as a line that the library
    cannot parse used to cause: its memory and its cost are free before the next one.
    """
    body = _calendar(*_events(50, "DTEND:x"))
    cost = feed_filter.filter_feed(body, 50).cost
    parse = Calendar.from_ical

    def parse_into_cycle(text):
        calendar = parse(text)
        calendar.cycle = calendar
        return calendar

    if cycle:
        monkeypatch.setattr(ical.Calendar, "from_ical", parse_into_cycle)
    feeds = [CalendarFeed(f"https://example.com/{i}") for i in range(3)]
    for _ in range(4):
        for feed in feeds:
            old = weakref.ref(feed.calendar) if feed.calendar else lambda: None
            feed.load(body, 50, cost, 4 * cost)
            assert old() is None
    assert budget.held == sum(feed.cost for feed in feeds) == 3 * cost
    for feed in feeds:
        feed.unload()
    assert budget.held == 0


@pytest.mark.parametrize("measure", ["objects", "bytes"])
def test_feed_that_takes_more_memory_than_its_cost_is_discarded(
    monkeypatch, budget, measure
):
    """The defence against a kind of value that WEIGHTS gets wrong."""
    with patch("src.services.ical.FeedDownloader.fetch", return_value=BODY):
        service = MultiCalendarService(
            [{"url": "https://h.example/secret", "name": "n"}]
        )
        service.stop()
        [feed] = service.feeds.values()
        previous = feed.calendar
        if measure == "objects":
            monkeypatch.setattr(feed_budget, "_BLOCKS_PER_UNIT", 0)
            monkeypatch.setattr(feed_budget, "_SPARE_BLOCKS", -(10**9))
        else:
            peaks = iter([0, 2 * COST * BYTES_PER_UNIT + 128 * 2**20 + 1])
            monkeypatch.setattr(MemoryCheck, "_peak_bytes", lambda _: next(peaks))
        [result] = service.refresh_all_calendars()["results"]
    assert result["status"] == "error"
    assert f"used more memory than its cost of {COST} allows" in result["error"]
    assert "secret" not in result["error"]
    assert feed.calendar is previous
    assert budget.held == COST


@pytest.mark.parametrize(
    ("make", "exceeded"),
    [
        (lambda: [object() for _ in range(1_100_000)], True),
        (lambda: [object() for _ in range(900_000)], False),
        (
            lambda: [cycle.append(cycle) for cycle in ([] for _ in range(1_100_000))],
            False,
        ),
    ],
    ids=["objects", "within-the-spare-room", "garbage"],
)
def test_memory_check_counts_objects_in_use(no_gc, make, exceeded):
    check = MemoryCheck()
    kept = make()
    assert check.exceeded(0) is exceeded
    del kept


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
# each is refused, before it is parsed. Time zones and refused values cannot fill it.
FULL = {
    shape: [(shape, 45_000)] * 12 + [(shape, 240_000)]
    for shape in SHAPES
    if not shape.startswith(("zone-", "zones", "value-"))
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
            assert size < 4_000_000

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
