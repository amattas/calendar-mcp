"""Reduces a downloaded feed to what the service uses, before any library reads it.

The calendar libraries build an object for every line of a feed and accept every
recurrence rule. A few hundred bytes can then keep them busy for hours (a rule that
never produces an occurrence, a time zone that changes every second), and 10 MiB of
tiny properties can take gigabytes. A check during the expansion cannot be the
guarantee: code that never yields never reaches it.

``filter_feed`` is an allow-list. It copies the components and properties the service
uses, with bounded counts and lengths, and only recurrence rules whose cost is small
by construction. An event whose rule is refused keeps its first occurrence; the other
events are not affected.
"""

import codecs
import re
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

from .feed_fetch import FeedFetchError

DEFAULT_MAX_FEED_EVENTS = 50_000
# Google's limit for a description. Also applies to every other text.
MAX_TEXT_LENGTH = 8_192
# Bytes read of one content line, each fold counted as one. More than any accepted
# property needs (2,000 dates of an RDATE), so what is cut off would be refused anyway.
MAX_LINE_LENGTH = 100_000
TRUNCATION_MARKER = "... [truncated]"
# Attendees plus categories, and RDATEs plus EXDATEs: per event and per feed.
MAX_ENTRIES_PER_EVENT = 500
MAX_ENTRIES_PER_FEED = 100_000
MAX_DATES_PER_EVENT = 2_000
MAX_DATES_PER_FEED = 100_000
MAX_RULES_PER_EVENT = 10
MAX_RULE_LENGTH = 2_000
# Times of day a single rule may list (BYHOUR x BYMINUTE x BYSECOND): one a minute.
MAX_RULE_TIMES = 1_440
# Changes of the UTC offset until _ZONE_END. Each conversion of an event's time scans
# the changes of its zone, and the first one computes them all.
MAX_ZONE_CHANGES = 2_000
MAX_ZONE_CHANGES_PER_FEED = 20_000
_ZONE_END = 2100
# Outlook's zones start in 1601; nothing before this year matters to a calendar.
_ZONE_START = 1900

# What a feed costs, in units of memory. One unit stands for at most 0.5 KB of resident
# memory at the peak of a load, in the worst feed of each kind (measured).
# docs/configuration.md says what the limits on the sum guarantee.
COST_EVENT = 2
COST_ZONE = 30  # a STANDARD or DAYLIGHT
COST_ZONE_CHANGES = 10  # this many offset changes cost one unit
COST_PROPERTY = 1
COST_DATE = 1  # a date property, in addition, and each of its parameters
COST_RULE_PART = 2  # FREQ, INTERVAL, BYDAY ...
COST_RULE_VALUE = 2  # each further value of a rule part: BYDAY=MO,TU has one
COST_VALUE = 1  # a value of RDATE, EXDATE or CATEGORIES
COST_TEXT_BYTES = 100  # this many bytes of text, as Python stores it, cost one unit

_CHILDREN = {
    "": {"VCALENDAR"},
    "VCALENDAR": {"VEVENT", "VTIMEZONE"},
    "VTIMEZONE": {"STANDARD", "DAYLIGHT"},
}
_DATE_PROPERTIES = {"DTSTART", "DTEND", "RECURRENCE-ID", "RDATE", "EXDATE"}
_LIST_PROPERTIES = {"ATTENDEE", "CATEGORIES", "RRULE", "RDATE", "EXDATE"}
_CALENDAR_PROPERTIES = {
    "VERSION", "PRODID", "CALSCALE", "NAME",
    "X-WR-CALNAME", "X-WR-CALDESC", "X-WR-TIMEZONE",
}  # fmt: skip
_EVENT_PROPERTIES = {
    "UID", "SUMMARY", "DESCRIPTION", "LOCATION", "STATUS", "ORGANIZER", "DURATION",
    "SEQUENCE",
} | _DATE_PROPERTIES | _LIST_PROPERTIES  # fmt: skip
_ZONE_PROPERTIES = {"TZID"}
_OBSERVANCE_PROPERTIES = {
    "DTSTART", "TZOFFSETFROM", "TZOFFSETTO", "TZNAME", "RRULE", "RDATE",
}  # fmt: skip
_PROPERTIES = {
    "VCALENDAR": _CALENDAR_PROPERTIES,
    "VEVENT": _EVENT_PROPERTIES,
    "VTIMEZONE": _ZONE_PROPERTIES,
    "STANDARD": _OBSERVANCE_PROPERTIES,
    "DAYLIGHT": _OBSERVANCE_PROPERTIES,
}

# Every unbounded repetition below is possessive and, over a whole feed, repeats a single
# character class: the regex engine then keeps no state per repetition. A repeated group
# that can backtrack costs it over 100 bytes per repetition.
#
# The first physical line of a content line of interest. Everything else is passed over
# inside the regex engine, which keeps 10 MiB of junk cheap.
_LINE = re.compile(
    (
        "^(BEGIN|END|"
        + "|".join(sorted(set().union(*_PROPERTIES.values()), key=len, reverse=True))
        + r")(?=[;:])([^\n]*+)"
    ).encode(),
    re.MULTILINE | re.IGNORECASE,
)
# A folded continuation line; blank lines before it are ignored.
_CONTINUATION = re.compile(rb"\n[\r\n]*+[ \t]([^\n]*+)")
# Parameters, and the value: after the first colon outside quotes.
_PARAMETERS = re.compile(r'((?:;[^:"]*+(?:"[^"]*+"[^:"]*+)*+)?):(.*)', re.DOTALL)
_DATE_PARAMETER = re.compile(
    r';(TZID|VALUE|RANGE)=(?:"([^"]{1,255})"|([^;:,"]{1,255}))', re.IGNORECASE
)
_CATEGORY = re.compile(r"(?:[^\\,]++|\\.)++", re.DOTALL)

_SUB_DAILY = {"HOURLY", "MINUTELY", "SECONDLY"}
# BYSETPOS values per frequency. Each one costs a pass over the days of the period.
_MAX_SET_POSITIONS = {"DAILY": 1, "WEEKLY": 7, "MONTHLY": 31, "YEARLY": 31}
# Per BYxxx part: highest value, whether it may be 0 or negative, longest list.
_RANGES = {
    "BYMONTH": (12, False, False, 12),
    "BYWEEKNO": (53, False, True, 106),
    "BYYEARDAY": (366, False, True, 100),
    "BYMONTHDAY": (31, False, True, 62),
    "BYHOUR": (23, True, False, 24),
    "BYMINUTE": (59, True, False, 60),
    "BYSECOND": (59, True, False, 60),
    "BYSETPOS": (366, False, True, 31),
}
_MAX_WEEKDAYS = 77  # each of 7 days: every one, or the 1st to 5th and last to 5th last
_WEEKDAY = re.compile(r"([+-]?[1-9][0-9]?)?(MO|TU|WE|TH|FR|SA|SU)")
_NUMBER = re.compile(r"[+-]?[0-9]{1,3}")
_SINGLE_PARTS = {
    "INTERVAL": re.compile(r"0*+[1-9][0-9]{0,5}"),
    "COUNT": re.compile(r"-?[0-9]{1,9}"),  # the library ignores a negative one
    "UNTIL": re.compile(r"[0-9]{8}(T[0-9]{6}Z?)?"),
    "WKST": re.compile(r"MO|TU|WE|TH|FR|SA|SU"),
}
_OFFSET = re.compile(r"[+-]([01][0-9]|2[0-3])[0-5][0-9]([0-5][0-9])?")
_ZONE_PARTS = {
    "FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST", "BYMONTH", "BYDAY", "BYMONTHDAY",
    "BYHOUR", "BYMINUTE", "BYSECOND", "BYSETPOS",
}  # fmt: skip


@dataclass
class FilteredFeed:
    """The text to parse, and what is missing from it, for the client."""

    text: str
    warnings: list[str]
    cost: int


@dataclass
class _Block:
    """A component being read: its allowed properties, as (parameters, value)."""

    name: str
    properties: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    changes: int = 0  # VTIMEZONE: offset changes of its observances
    parts: list[str] = field(default_factory=list)  # its finished children
    valid: bool = True

    def first(self, name: str) -> str:
        return self.properties.get(name, [("", "")])[0][1]


def _is_time(value: str) -> bool:
    """Whether this is an existing date (and time), as iCalendar writes it."""
    try:
        time.strptime(value[:8], "%Y%m%d")
        if len(value) > 8:
            time.strptime(value[8:15], "T%H%M%S")
    except ValueError:
        return False
    return not value.startswith("0000")


def _rule_parts(rule: str) -> dict[str, list[str]] | None:
    """The parts of an RRULE, each value within its range; None if one is not."""
    if len(rule) > MAX_RULE_LENGTH:
        return None
    parts: dict[str, list[str]] = {}
    for part in filter(None, rule.upper().replace(" ", "").split(";")):
        name, _, value = part.partition("=")
        if name in parts:
            return None
        values = list(dict.fromkeys(value.split(",")))
        if name in _SINGLE_PARTS:
            valid = bool(_SINGLE_PARTS[name].fullmatch(value)) and (
                name != "UNTIL" or _is_time(value)
            )
        elif name == "FREQ":
            valid = value in _SUB_DAILY or value in _MAX_SET_POSITIONS
        elif name == "BYDAY":
            valid = len(values) <= _MAX_WEEKDAYS and all(
                map(_WEEKDAY.fullmatch, values)
            )
        elif name in _RANGES:
            high, zero, negative, most = _RANGES[name]
            valid = len(values) <= most and all(
                _NUMBER.fullmatch(v)
                and (-high if negative else 0) <= int(v) <= high
                and (zero or int(v) != 0)
                for v in values
            )
        else:
            valid = False
        if not valid:
            return None
        parts[name] = values
    return parts if "FREQ" in parts else None


def _bounded_rule(rule: str) -> str | None:
    """The RRULE, if every step that dateutil takes through it is cheap, else None.

    DAILY to YEARLY rules take at most one step a day, and their lists are short.
    Below that, a rule without BYxxx parts produces an occurrence with each step, so
    the limits on occurrences and time see all of its cost; one with BYxxx parts can
    take a step for every second of 8,000 years without producing any.
    """
    parts = _rule_parts(rule)
    if parts is None:
        return None
    [frequency] = parts["FREQ"]
    if frequency in _SUB_DAILY:
        if any(name.startswith("BY") for name in parts):
            return None
    else:
        if len(parts.get("BYSETPOS", ())) > _MAX_SET_POSITIONS[frequency]:
            return None
        times = 1
        for name in ("BYHOUR", "BYMINUTE", "BYSECOND"):
            times *= len(parts.get(name, "1"))
        if times > MAX_RULE_TIMES:
            return None
        # RFC 5545 has these for YEARLY rules only.
        if frequency != "YEARLY" and {"BYYEARDAY", "BYWEEKNO"} & parts.keys():
            return None
    return ";".join(f"{name}={','.join(values)}" for name, values in parts.items())


def _bounded_zone_rule(start: str, rule: str) -> tuple[str, str, int] | None:
    """The DTSTART and RRULE of a zone's observance, and how often it occurs."""
    parts = _rule_parts(rule)
    if (
        parts is None
        or parts["FREQ"] != ["YEARLY"]
        or not parts.keys() <= _ZONE_PARTS
        or len(parts.get("BYMONTHDAY", ())) > 7  # "first Sunday on or after the 8th"
        or any(
            len(values) > 1 for name, values in parts.items() if name != "BYMONTHDAY"
        )
    ):
        return None
    year = int(start[:4])
    if "COUNT" in parts:
        years = int(parts["COUNT"][0])
        if years < 1:
            return None
    else:
        until = parts.get("UNTIL", ["9999"])[0]
        if int(until[:4]) >= _ZONE_END:
            until = f"{_ZONE_END}0101T000000Z"
            parts["UNTIL"] = [until]
        if (
            year < _ZONE_START <= int(until[:4])
            and parts.get("INTERVAL", ["1"]) == ["1"]
            and start[4:8] != "0229"
        ):
            year, start = _ZONE_START, f"{_ZONE_START}{start[4:]}"
        years = int(until[:4]) - year + 1
    text = ";".join(f"{name}={','.join(values)}" for name, values in parts.items())
    return start, text, max(years, 1)


class _Filter:
    def __init__(self, max_events: int) -> None:
        self._max_events = max_events
        self._events = 0
        self._entries = 0
        self._dates = 0
        self._zone_changes = 0
        self._dropped_rules = 0
        self._dropped_entries = 0
        self._dropped_zones = 0
        self._stack = [_Block("")]
        self._skipped = 0  # depth inside a component that is left out
        self._cost = 0
        self._length = 0  # of the filtered text, and the bytes it needs per character
        self._width = 1

    def run(self, body: bytes) -> FilteredFeed:
        for name, value in _content_lines(body):
            if name == "BEGIN":
                self._begin(value[1:].strip().upper())
            elif name == "END":
                self._end()
            elif not self._skipped:
                self._property(name, value)
        text_cost = self._length * self._width // COST_TEXT_BYTES
        return FilteredFeed(
            "".join([*self._stack[0].parts, "\r\n"]),
            self._warnings(),
            self._cost + text_cost,
        )

    def _begin(self, name: str) -> None:
        if self._skipped or name not in _CHILDREN.get(self._stack[-1].name, ()):
            self._skipped += 1
            return
        if name == "VEVENT":
            self._events += 1
            if self._events > self._max_events:
                raise FeedFetchError(
                    f"more than {self._max_events} events (ICAL_MAX_FEED_EVENTS)"
                )
        self._stack.append(_Block(name))

    def _end(self) -> None:
        if self._skipped:
            self._skipped -= 1
            return
        if len(self._stack) == 1:
            raise FeedFetchError("not a valid calendar")
        block = self._stack.pop()
        parent = self._stack[-1]
        if block.name == "VCALENDAR":
            self._render(parent, block, [*self._lines(block), *block.parts])
        elif block.name == "VEVENT":
            self._render(parent, block, self._event(block))
        elif block.name == "VTIMEZONE":
            self._zone(parent, block)
        else:
            self._observance(parent, block)

    def _render(self, parent: _Block, block: _Block, lines: list[str]) -> None:
        text = f"BEGIN:{block.name}\r\n{''.join(lines)}END:{block.name}\r\n"
        # Zones first: the library parses a feed twice if an event precedes its zone.
        if block.name == "VTIMEZONE":
            parent.parts.insert(0, text)
        else:
            parent.parts.append(text)

    def _property(self, name: str, text: str) -> None:
        block = self._stack[-1]
        if name not in _PROPERTIES.get(block.name, ()):
            return
        found = block.properties.setdefault(name, [])
        if found and name not in _LIST_PROPERTIES:
            return  # the first one counts
        match = _PARAMETERS.fullmatch(text)
        if match is None:
            return
        parameters, value = match.groups()
        if name not in _DATE_PROPERTIES:
            parameters = ""
        elif parameters:
            # Each name once. Always quoted, which means the same and leaves no way out.
            kept = {
                match[1].upper(): match[2] or match[3]
                for match in _DATE_PARAMETER.finditer(parameters)
            }
            parameters = "".join(f';{key}="{text}"' for key, text in kept.items())
        if name in ("ATTENDEE", "CATEGORIES"):
            self._entry(block, name, value)
        elif name in ("RRULE", "RDATE", "EXDATE"):
            # Counted when the component ends; one line more than allowed is enough.
            if len(found) <= MAX_DATES_PER_EVENT:
                found.append((parameters, value))
        else:
            found.append((parameters, _clip(value)))

    def _entry(self, block: _Block, name: str, value: str) -> None:
        """One attendee, or a line of categories (all of them become one line)."""
        entries = (
            [value]
            if name == "ATTENDEE"
            else [match[0] for match in _CATEGORY.finditer(_clip(value))]
        )
        room = min(
            MAX_ENTRIES_PER_EVENT - block.changes, MAX_ENTRIES_PER_FEED - self._entries
        )
        kept = entries[: max(room, 0)]
        block.changes += len(kept)
        self._entries += len(kept)
        self._dropped_entries += len(entries) - len(kept)
        found = block.properties[name]
        if name == "ATTENDEE":
            found += [("", _clip(entry)) for entry in kept]
        elif kept:
            previous = [found[0][1]] if found else []
            found[:] = [("", ",".join([*previous, *kept]))]

    def _event(self, block: _Block) -> list[str]:
        """The lines of an event, without its recurrence if that is not acceptable."""
        rules = block.properties.get("RRULE", [])
        bounded = [
            _bounded_rule(value) for _, value in rules[: MAX_RULES_PER_EVENT + 1]
        ]
        dates = sum(
            value.count(",") + 1
            for name in ("RDATE", "EXDATE")
            for _, value in block.properties.get(name, ())
        )
        if (
            len(rules) > MAX_RULES_PER_EVENT
            or None in bounded
            or dates > min(MAX_DATES_PER_EVENT, MAX_DATES_PER_FEED - self._dates)
        ):
            # All three go: without its EXDATEs a rule would show cancelled events.
            self._dropped_rules += 1
            for name in ("RRULE", "RDATE", "EXDATE"):
                block.properties.pop(name, None)
        else:
            self._dates += dates
            if rules:
                block.properties["RRULE"] = [("", rule or "") for rule in bounded]
        self._cost += COST_EVENT
        return self._lines(block)

    def _lines(self, block: _Block) -> list[str]:
        """The lines of a component's own properties; adds their cost."""
        lines = []
        for name, found in block.properties.items():
            for parameters, value in found:
                line = f"{name}{parameters}:{value}\r\n"
                lines.append(line)
                self._cost += _line_cost(name, parameters, value)
                self._length += len(line)
                if not line.isascii():
                    self._width = max(self._width, _width(line))
        return lines

    def _zone(self, parent: _Block, block: _Block) -> None:
        zone = block.first("TZID")
        self._zone_changes += block.changes
        if (
            block.valid
            and block.parts
            and 0 < len(zone) <= 255
            and zone.isprintable()
            and block.changes <= MAX_ZONE_CHANGES
            and self._zone_changes <= MAX_ZONE_CHANGES_PER_FEED
        ):
            self._cost += len(block.parts) * COST_ZONE
            self._cost += block.changes // COST_ZONE_CHANGES
            self._render(parent, block, [*self._lines(block), *block.parts])
        else:
            self._dropped_zones += 1

    def _observance(self, zone: _Block, block: _Block) -> None:
        """Rebuild a STANDARD or DAYLIGHT, or make its zone invalid."""
        start = block.first("DTSTART")
        offsets = [block.first("TZOFFSETFROM"), block.first("TZOFFSETTO")]
        rules = block.properties.get("RRULE", [])
        dates = [
            date
            for _, value in block.properties.get("RDATE", ())
            for date in value.split(",", MAX_ZONE_CHANGES)
        ]
        zone.changes += len(dates) + 1
        zone.valid = (
            zone.valid
            and len(rules) <= 1
            and zone.changes <= MAX_ZONE_CHANGES
            and all(len(date) == 15 and _is_time(date) for date in [start, *dates])
            and all(map(_OFFSET.fullmatch, offsets))
        )
        if not zone.valid:
            return
        lines = [
            f"TZOFFSETFROM:{offsets[0]}\r\n",
            f"TZOFFSETTO:{offsets[1]}\r\n",
            *(f"RDATE:{date}\r\n" for date in dates),
        ]
        if name := re.sub(r"[^\w+:./ -]", "", block.first("TZNAME"))[:64]:
            lines.append(f"TZNAME:{name}\r\n")
        if rules:
            bounded = _bounded_zone_rule(start, rules[0][1])
            if bounded is None:
                zone.valid = False
                return
            start, rule, changes = bounded
            zone.changes += changes
            lines.append(f"RRULE:{rule}\r\n")
        self._render(zone, block, [f"DTSTART:{start}\r\n", *lines])

    def _warnings(self) -> list[str]:
        warnings = []
        if self._dropped_rules:
            warnings.append(
                f"the recurrence of {self._dropped_rules} event(s) was omitted as "
                "invalid or too expensive to expand; only their first occurrence is "
                "considered"
            )
        if self._dropped_zones:
            warnings.append(
                f"{self._dropped_zones} custom time zone(s) were ignored as invalid "
                "or too expensive; the times of their events may be wrong"
            )
        if self._dropped_entries:
            warnings.append(
                f"{self._dropped_entries} attendee(s) or categories were omitted"
            )
        return warnings


def _width(text: str) -> int:
    """Bytes per character that Python needs to store the text."""
    highest = max(text)
    return 1 if highest < "\u0100" else 2 if highest < "\U00010000" else 4


def _line_cost(name: str, parameters: str, value: str) -> int:
    """The cost of a property, without its text."""
    cost = COST_PROPERTY
    if name in _DATE_PROPERTIES:
        cost += COST_DATE * (1 + parameters.count(";"))
    if name == "RRULE":
        cost += (value.count(";") + 1) * COST_RULE_PART
        cost += value.count(",") * COST_RULE_VALUE
    elif name in ("RDATE", "EXDATE"):
        # A period is two dates.
        cost += (value.count(",") + 1 + value.count("/")) * COST_VALUE
    elif name == "CATEGORIES":
        cost += (value.count(",") + 1) * COST_VALUE
    return cost


def _content_lines(body: bytes) -> Iterator[tuple[str, str]]:
    """Name and the rest (parameters, ":" and value) of each line of interest.

    Works on bytes: one emoji makes Python use four bytes for every character of a text.
    """
    for match in _LINE.finditer(body):
        rest = _unfolded(body, match).decode("utf-8", "replace")
        yield match[1].decode("ascii").upper(), rest


def _unfolded(body: bytes, line: re.Match[bytes]) -> bytes:
    """The rest of a content line and its continuation lines, up to MAX_LINE_LENGTH."""
    pieces = []
    room = MAX_LINE_LENGTH
    part: re.Match[bytes] | None = line
    while part is not None and room > 0:
        start, end = part.span(part.re.groups)
        pieces.append(body[start : min(end, start + room)].removesuffix(b"\r"))
        room -= end - start + 1
        part = _CONTINUATION.match(body, end)
    return b"".join(pieces)


def _clip(value: str) -> str:
    if len(value) <= MAX_TEXT_LENGTH:
        return value
    value = value[:MAX_TEXT_LENGTH]
    trailing = len(value) - len(value.rstrip("\\"))
    return value[: len(value) - trailing % 2] + TRUNCATION_MARKER  # no half escape


def filter_feed(body: bytes, max_events: int) -> FilteredFeed:
    """What to parse of a downloaded feed.

    Raises FeedFetchError if it holds more than ``max_events`` events.
    """
    return _Filter(max_events).run(body.removeprefix(codecs.BOM_UTF8))
