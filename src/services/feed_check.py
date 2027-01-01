"""Checks that the libraries read a feed as ``feed_filter`` wrote it.

The filter's promise, that every line has a known cost, depends on how two libraries read
these lines: icalendar, and dateutil, to which icalendar hands each custom time zone as
text. Where they disagree with the filter, its limits mean nothing: a value that icalendar
rejects becomes an object several times as large, which fails when a query touches it, and
a name that dateutil reads as more than one line can add a rule that changes the offset
every second.

So the result of each parse is compared with what was written, before it is used. This
does not look for known mistakes: whatever the next one is, the feed is refused.
"""

from collections import Counter
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

from dateutil.rrule import rrulestr
from icalendar import Calendar, Component
from icalendar.prop import vBroken
from icalendar.timezone import tzp

from .feed_filter import LIST_PROPERTIES, FilteredFeed, Observance


def find_problem(calendar: Calendar, filtered: FilteredFeed) -> str | None:
    """Where the parsed calendar differs from what was written; None if it does not.

    Call it before another feed is parsed: icalendar then forgets the time zones of this
    one. The time it takes is in proportion to the lines written. The text it returns
    holds nothing from the feed.
    """
    lines: Counter[tuple[str, str]] = Counter()
    zones: set[str] = set()
    for component in _components(calendar):
        name = str(component.name)
        if component.errors:
            return f"a line of a {name} is broken"
        lines[name, "BEGIN"] += 1
        for key, value in component.items():
            values = value if isinstance(value, list) else [value]
            if len(values) > 1 and key not in LIST_PROPERTIES:
                return f"a {name} has a property twice"
            if any(isinstance(each, vBroken) for each in values):
                return f"a value of a {name} is broken"
            lines[name, key] += len(values)
        if name == "VTIMEZONE":
            zones.add(_zone_id(str(component.get("TZID"))))
    if lines != filtered.lines:
        return "it has other lines"

    written: dict[str, list[tuple[Observance, ...]]] = {}
    for tzid, observances in filtered.zones:
        written.setdefault(_zone_id(tzid), []).append(observances)
    if zones != written.keys():
        return "it has other time zones"
    for tzid, candidates in written.items():
        zone: Any = tzp.timezone(tzid)
        if getattr(zone, "key", None) is not None:
            continue  # the system knows this name, so its own definition is used
        try:
            same = any(_is_built_as(zone._comps, each) for each in candidates)
        except AttributeError:
            return (
                "this version of python-dateutil does not let its time zones be checked"
            )
        if not same:
            return "a time zone has other rules"
    return None


def _components(calendar: Calendar) -> Iterator[Component]:
    """The calendar and all that is in it, without recursion."""
    pending: list[Component] = [calendar]
    while pending:
        component = pending.pop()
        yield component
        pending += component.subcomponents


def _zone_id(tzid: str) -> str:
    """As icalendar keeps them: two names that differ only in this are one zone."""
    return tzid.strip("/")


def _is_built_as(built: list[Any], written: tuple[Observance, ...]) -> bool:
    """Whether dateutil's zone has exactly the observances that were written."""
    return len(built) == len(written) and all(
        map(_is_observance, built, written, strict=True)
    )


def _is_observance(built: Any, written: Observance) -> bool:
    text = [f"DTSTART:{written.start}"]
    if written.rule:
        text.append(f"RRULE:{written.rule}")
    text += [f"RDATE:{each}" for each in written.dates]
    # As dateutil does it, but from these lines only.
    expected: Any = rrulestr("\n".join(text), compatible=True, ignoretz=True)
    found = built.rrule
    return (
        built.isdst == (written.name == "DAYLIGHT")
        and built.tzoffsetfrom == _offset(written.offset_from)
        and built.tzoffsetto == _offset(written.offset_to)
        and not found._exrule
        and not found._exdate
        and list(map(str, found._rrule)) == list(map(str, expected._rrule))
        and sorted(found._rdate) == sorted(expected._rdate)
    )


def _offset(text: str) -> timedelta:
    length = timedelta(
        hours=int(text[1:3]), minutes=int(text[3:5]), seconds=int(text[5:] or 0)
    )
    return -length if text[0] == "-" else length
