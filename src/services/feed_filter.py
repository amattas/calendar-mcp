"""Reduces a downloaded feed to what the service uses, before any library reads it.

The calendar libraries build objects for every line of a feed, pick the parser of a value
from a parameter of it, and accept every recurrence rule. A few hundred bytes can then
keep them busy for hours (a rule that never produces an occurrence, a time zone that
changes every second), and 2 MiB of well-chosen values can take gigabytes. A check during
the expansion cannot be the guarantee: code that never yields never reaches it. Nor can a
guess of what a library makes of text that is passed through.

So nothing is passed through. ``filter_feed`` reads each value it knows by a strict
grammar and writes it again: icalendar only ever gets lines made here, of the kinds listed
in ``WEIGHTS``, each with a measured cost. What is not listed, or does not match its
grammar, is left out and counted for the client. Only recurrence rules whose cost is small
by construction remain. An event whose rule is refused keeps its first occurrence; the
other events are not affected.

The costs hold only if each line is read as the one value it was written as, and by every
reader. icalendar turns a value that it rejects into a larger object, and hands each custom
time zone as text to dateutil, which splits lines at more characters. So what is written
here has to be valid for both, and ``feed_check`` compares the result of the parse with it.
"""

import codecs
import re
import unicodedata
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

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

# The kinds of values that are written, and the only ones.
TEXT = "TEXT"
ADDRESS = "CAL-ADDRESS"
INTEGER = "INTEGER"
DURATION = "DURATION"
DATE = "DATE"
DATE_TIME = "DATE-TIME"
PERIOD = "PERIOD"
RULE = "RECUR"
OFFSET = "UTC-OFFSET"
# The one other parameter that is written, as a part of the line's name: the event changes
# all later occurrences too. It has its own weights below.
THIS_AND_FUTURE = "RECURRENCE-ID;RANGE=THISANDFUTURE"


@dataclass(frozen=True)
class Weight:
    """The cost of a line, without its text."""

    line: int
    item: int = 0  # each value of a list, each part and each further value of a rule


_OBSERVANCES = ("STANDARD", "DAYLIGHT")
# What a feed costs, in units of memory: each line that can be written, by component,
# property and kind of value. One unit stands for at most 500 bytes at the peak of a load.
# tests/test_feed_budget.py measures every entry. There is no default, so a line without
# an entry cannot be written. docs/configuration.md says what the limits on the sum mean.
WEIGHTS: dict[tuple[str, str, str], Weight] = {
    **{
        ("VCALENDAR", name, TEXT): Weight(1)
        for name in ("NAME", "X-WR-CALNAME", "X-WR-CALDESC", "X-WR-TIMEZONE")
    },
    **{
        ("VEVENT", name, TEXT): Weight(1)
        for name in ("UID", "SUMMARY", "DESCRIPTION", "LOCATION", "STATUS")
    },
    ("VEVENT", "ORGANIZER", ADDRESS): Weight(1),
    ("VEVENT", "ATTENDEE", ADDRESS): Weight(1),
    ("VEVENT", "CATEGORIES", TEXT): Weight(1, item=1),
    ("VEVENT", "SEQUENCE", INTEGER): Weight(2),
    ("VEVENT", "DURATION", DURATION): Weight(1),
    **{
        ("VEVENT", name, kind): Weight(2)
        for name in ("DTSTART", "DTEND", "RECURRENCE-ID", THIS_AND_FUTURE)
        for kind in (DATE, DATE_TIME)
    },
    **{
        ("VEVENT", name, kind): Weight(2, item=item)
        for name in ("RDATE", "EXDATE")
        for kind, item in ((DATE, 2), (DATE_TIME, 1))
    },
    ("VEVENT", "RDATE", PERIOD): Weight(2, item=2),
    ("VEVENT", "RRULE", RULE): Weight(1, item=2),
    ("VTIMEZONE", "TZID", TEXT): Weight(1),
    **{
        (component, *line): weight
        for component in _OBSERVANCES
        for line, weight in {
            ("DTSTART", DATE_TIME): Weight(2),
            ("TZOFFSETFROM", OFFSET): Weight(1),
            ("TZOFFSETTO", OFFSET): Weight(1),
            ("TZNAME", TEXT): Weight(1),
            ("RDATE", DATE_TIME): Weight(2),
            ("RRULE", RULE): Weight(4, item=2),
        }.items()
    },
}
COST_CALENDAR = 15
COST_EVENT = 2
COST_OBSERVANCE = 20  # a STANDARD or DAYLIGHT
COST_ZONE_CHANGES = 10  # this many offset changes cost one unit
COST_TZID = 1  # the time zone of a line with dates
COST_TEXT_BYTES = 100  # this many bytes of text, as Python stores it, cost one unit

_CHILDREN = {
    "": {"VCALENDAR"},
    "VCALENDAR": {"VEVENT", "VTIMEZONE"},
    "VTIMEZONE": {"STANDARD", "DAYLIGHT"},
}
# An event without these is not shown: it would appear at a wrong time, or twice.
_REQUIRED = {"DTSTART", "RECURRENCE-ID"}
LIST_PROPERTIES = {"ATTENDEE", "CATEGORIES", "RRULE", "RDATE", "EXDATE"}
_PROPERTIES: dict[str, dict[str, set[str]]] = {}
for _component, _name, _kind in WEIGHTS:
    # THIS_AND_FUTURE is a way to write its property, not one of its own.
    _PROPERTIES.setdefault(_component, {}).setdefault(
        _name.partition(";")[0], set()
    ).add(_kind)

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
# One parameter: its name and its value, still quoted.
_PARAMETER = re.compile(r';([^=;:"]++)=((?:"[^"]*+"|[^";]++)*+)')
MAX_ZONE_NAME_LENGTH = 255
# What the name of a time zone may be made of, by Unicode category: letters, marks,
# numbers, punctuation, symbols, spaces, and the direction marks in some of Windows'
# localized names. No line break is in any of these.
_ZONE_NAME_CATEGORIES = ("L", "M", "N", "P", "S", "Zs", "Cf")
_ESCAPE = re.compile(r"\\([\\;,:\"nN])")
_ESCAPED = str.maketrans({"\\": "\\\\", ";": "\\;", ",": "\\,", "\n": "\\n"})
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # all but tab and newline
_SEPARATOR = re.compile("[\u2028\u2029]")  # of lines and paragraphs
_BEYOND_LATIN_1 = re.compile("[^\x00-\xff]")
_BEYOND_16_BITS = re.compile("[^\x00-\uffff]")
_CATEGORY = re.compile(r"(?:[^\\,]++|\\.)++", re.DOTALL)
_INTEGER = re.compile(r"[+-]?[0-9]{1,9}")
_TIME = re.compile(
    r"([0-9]{4})([0-9]{2})([0-9]{2})(?:T([0-9]{2})([0-9]{2})([0-9]{2})(Z?))?"
)
_DURATION = re.compile(
    r"([+-]?)P(?=[0-9T])(?:([0-9]{1,9})W)?(?:([0-9]{1,9})D)?"
    r"(?:T(?=[0-9])(?:([0-9]{1,9})H)?(?:([0-9]{1,9})M)?(?:([0-9]{1,9})S)?)?"
)
_MAX_DURATION = timedelta(days=36_525)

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
_LEADING_ZEROS = re.compile(r"(?<![0-9])(?:\+|(-))?0*+([0-9])")
_MAX_WEEKDAYS = 77  # each of 7 days: every one, or the 1st to 5th and last to 5th last
_WEEKDAY = re.compile(r"([+-]?[1-9][0-9]?)?(MO|TU|WE|TH|FR|SA|SU)")
_NUMBER = re.compile(r"[+-]?[0-9]{1,3}")
_SINGLE_PARTS = {
    "INTERVAL": re.compile(r"[1-9][0-9]{0,5}"),
    "COUNT": re.compile(r"-?[0-9]{1,9}"),  # the library ignores a negative one
    "UNTIL": re.compile(r"[0-9]{8}(T[0-9]{6}Z?)?"),
    "WKST": re.compile(r"MO|TU|WE|TH|FR|SA|SU"),
}
_OFFSET = re.compile(r"[+-](?:[01][0-9]|2[0-3])[0-5][0-9](?:[0-5][0-9])?")
_ZONE_PARTS = {
    "FREQ", "INTERVAL", "COUNT", "UNTIL", "WKST", "BYMONTH", "BYDAY", "BYMONTHDAY",
    "BYHOUR", "BYMINUTE", "BYSECOND", "BYSETPOS",
}  # fmt: skip


@dataclass(frozen=True)
class Observance:
    """A STANDARD or DAYLIGHT as it was written."""

    name: str
    offset_from: str
    offset_to: str
    start: str
    rule: str
    dates: tuple[str, ...]


@dataclass
class FilteredFeed:
    """The text to parse, and what is missing from it, for the client.

    ``lines`` and ``zones`` say what the text holds, for ``feed_check``: how often each
    component (as "BEGIN") and property was written, and each time zone with its name.
    """

    text: str
    warnings: list[str]
    cost: int
    lines: Counter[tuple[str, str]]
    zones: list[tuple[str, tuple[Observance, ...]]]


@dataclass(frozen=True)
class _Value:
    """A value that matched its grammar, written again. ``items`` is what it holds."""

    kind: str
    text: str
    items: int = 1
    tzid: str = ""
    future: bool = False  # written as THIS_AND_FUTURE


@dataclass
class _Block:
    """A component being read, and what its finished children cost and hold."""

    name: str
    values: dict[str, list[_Value]] = field(default_factory=dict)
    rules: list[str] = field(default_factory=list)  # RRULEs, not yet checked
    entries: int = 0  # attendees and categories
    dates: int = 0  # RDATEs and EXDATEs
    changes: int = 0  # VTIMEZONE: offset changes of its observances
    cost: int = 0
    parts: list[str] = field(default_factory=list)
    lines: Counter[tuple[str, str]] = field(default_factory=Counter)
    observances: list[Observance] = field(default_factory=list)  # VTIMEZONE
    valid: bool = True

    def first(self, name: str) -> str:
        found = self.values.get(name)
        return found[0].text if found else ""


def _time(text: str) -> tuple[str, str] | None:
    """Kind and text of an existing date, or date and time; None if it is neither."""
    match = _TIME.fullmatch(text)
    if match is None:
        return None
    year, month, day, hour, minute, second, utc = match.groups()
    try:
        date(int(year), int(month), int(day))
        if hour is None:
            return DATE, text
        # Python has no leap seconds.
        moment = datetime(1, 1, 1, int(hour), int(minute), min(int(second), 59))
        if second > "60":
            return None
    except ValueError:
        return None
    return DATE_TIME, f"{year}{month}{day}T{moment:%H%M%S}{utc}"


def _overflows(text: str) -> bool:
    """Whether a date and time can leave the years 1 to 9999 on its way to UTC."""
    return text[:4] in ("0001", "9999") and not text.endswith("Z")


def _duration(text: str) -> tuple[str, timedelta] | None:
    """A DURATION in its shortest form, and its length; None if it is not one."""
    match = _DURATION.fullmatch(text)
    if match is None:
        return None
    weeks, days, hours, minutes, seconds = (
        int(part or 0) for part in match.groups()[1:]
    )
    length = timedelta(
        weeks=weeks, days=days, hours=hours, minutes=minutes, seconds=seconds
    )
    if length > _MAX_DURATION:
        return None
    minutes, seconds = divmod(length.seconds, 60)
    hours, minutes = divmod(minutes, 60)
    sign = "-" if match[1] == "-" else ""
    return (
        f"{sign}P{length.days}DT{hours}H{minutes}M{seconds}S",
        -length if sign else length,
    )


def _period(text: str) -> str | None:
    """A period: a start, and an end or a duration, not before the start."""
    start_text, _, end_text = text.partition("/")
    start = _time(start_text)
    if start is None or start[0] != DATE_TIME or _overflows(start[1]):
        return None
    if duration := _duration(end_text):
        try:
            end = datetime.fromisoformat(start[1].rstrip("Z")) + duration[1]
        except OverflowError:
            return None
        return (
            f"{start[1]}/{duration[0]}"
            if duration[1] >= timedelta(0) and end.year < 9999
            else None
        )
    last = _time(end_text)
    if (
        last is None
        or len(last[1]) != len(start[1])  # both dates and times, both in UTC or not
        or last[1] < start[1]
        or _overflows(last[1])
    ):
        return None
    return f"{start[1]}/{last[1]}"


def _date_value(text: str, declared: str, tzid: str) -> _Value | None:
    """A date, date and time or period. What it looks like decides, not ``VALUE``."""
    text = text.strip()
    if "/" in text:
        period = _period(text)
        return _Value(PERIOD, period, tzid=tzid) if period else None
    found = _time(text)
    if found is None:
        return None
    if found[0] == DATE or declared == DATE:
        return _Value(DATE, found[1][:8])
    return _Value(DATE_TIME, found[1], tzid=tzid)


def _clean(text: str) -> str:
    """A TEXT value without its escapes and control characters, cut if it is long."""
    text = _ESCAPE.sub(lambda m: "\n" if m[1] in "nN" else m[1], text)
    text = _CONTROL.sub("", _SEPARATOR.sub("\n", text))
    if len(text) > MAX_TEXT_LENGTH:
        text = text[:MAX_TEXT_LENGTH] + TRUNCATION_MARKER
    return text


def _text(text: str) -> str:
    return _clean(text).translate(_ESCAPED)


def _address(text: str) -> str | None:
    """A CAL-ADDRESS, empty if there is none; None if it has a line break within.

    icalendar rejects that, even escaped. Without the line break it would be another
    address, so it is not repaired.
    """
    text = _clean(text).strip()
    return None if "\n" in text else text.translate(_ESCAPED)


def _is_zone_name(text: str) -> bool:
    return (
        0 < len(text) <= MAX_ZONE_NAME_LENGTH
        and '"' not in text
        and "^" not in text  # RFC 6868 escapes start with it
        and "\ufeff" not in text  # dropped on the way to dateutil
        and all(unicodedata.category(c).startswith(_ZONE_NAME_CATEGORIES) for c in text)
    )


def _rule_parts(rule: str) -> dict[str, list[str]] | None:
    """The parts of an RRULE, each value within its range; None if one is not."""
    if len(rule) > MAX_RULE_LENGTH:
        return None
    parts: dict[str, list[str]] = {}
    for part in filter(None, rule.upper().replace(" ", "").split(";")):
        name, _, value = part.partition("=")
        if name in parts:
            return None
        if name in _RANGES or name in ("INTERVAL", "COUNT"):
            value = _LEADING_ZEROS.sub(r"\1\2", value)
        values = list(dict.fromkeys(value.split(",")))
        if name in _SINGLE_PARTS:
            valid = bool(_SINGLE_PARTS[name].fullmatch(value))
            if valid and name == "UNTIL":
                until = _time(value)
                valid = until is not None
                values = [until[1]] if until else []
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
        self._dropped_events = 0
        self._dropped_values = 0
        self._dropped_ranges = 0
        self._stack = [_Block("")]
        self._skipped = 0  # depth inside a component that is left out
        self._zones: list[tuple[str, tuple[Observance, ...]]] = []

    def run(self, body: bytes) -> FilteredFeed:
        for name, value in _content_lines(body):
            if name == "BEGIN":
                self._begin(value[1:].strip().upper())
            elif name == "END":
                self._end()
            elif not self._skipped:
                self._property(name, value)
        root = self._stack[0]
        text = "".join([*root.parts, "\r\n"])
        text_cost = len(text) * _width(text) // COST_TEXT_BYTES
        return FilteredFeed(
            text, self._warnings(), root.cost + text_cost, root.lines, self._zones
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
            self._write(parent, block, COST_CALENDAR)
        elif block.name == "VEVENT":
            self._event(parent, block)
        elif block.name == "VTIMEZONE":
            self._zone(parent, block)
        else:
            self._observance(parent, block)

    def _write(self, parent: _Block, block: _Block, cost: int) -> None:
        """Add a finished component to its parent. The only place that writes lines.

        Raises FeedFetchError if a line would be more than one for any reader: str knows
        more line breaks than RFC 5545, and dateutil splits with it. No value that gets
        here should hold one.
        """
        lines = [f"BEGIN:{block.name}\r\n"]
        written = parent.lines
        written.update(block.lines)
        written[block.name, "BEGIN"] += 1
        for name, values in block.values.items():
            for value in values:
                line = THIS_AND_FUTURE if value.future else name
                weight = WEIGHTS[block.name, line, value.kind]
                cost += weight.line + weight.item * value.items
                parameters = ""
                if value.kind in (DATE, PERIOD):
                    parameters = f";VALUE={value.kind}"
                if value.tzid:
                    parameters += f';TZID="{value.tzid}"'
                    cost += COST_TZID
                written[block.name, name] += 1
                content = f"{line}{parameters}:{value.text}"
                if len(content.splitlines()) != 1:
                    raise FeedFetchError(f"a line break in a value of {name}")
                lines.append(f"{content}\r\n")
        text = "".join([*lines, *block.parts, f"END:{block.name}\r\n"])
        parent.cost += block.cost + cost
        # Zones first: the library parses a feed twice if an event precedes its zone.
        if block.name == "VTIMEZONE":
            parent.parts.insert(0, text)
        else:
            parent.parts.append(text)

    def _property(self, name: str, text: str) -> None:
        block = self._stack[-1]
        kinds = _PROPERTIES.get(block.name, {}).get(name)
        if kinds is None or (name in block.values and name not in LIST_PROPERTIES):
            return  # unknown, or not the first one
        match = _PARAMETERS.fullmatch(text)
        if match is None:
            self._drop_value(block, name)
            return
        parameters, value = match.groups()
        if name == "RRULE":
            if len(block.rules) <= MAX_RULES_PER_EVENT:
                block.rules.append(value)
        elif name in ("ATTENDEE", "CATEGORIES"):
            self._entry(block, name, value)
        elif DATE_TIME in kinds:
            self._date_property(block, name, parameters, value)
        elif TEXT in kinds:
            block.values[name] = [_Value(TEXT, _text(value))]
        elif ADDRESS in kinds:
            address = _address(value)
            if address is None:
                self._drop_value(block, name)
            elif address:
                block.values[name] = [_Value(ADDRESS, address)]
        else:
            self._number(block, name, value.strip())

    def _drop_value(self, block: _Block, name: str) -> None:
        self._dropped_values += 1
        if name in _REQUIRED:
            block.valid = False

    def _number(self, block: _Block, name: str, value: str) -> None:
        """An integer, a duration or a UTC offset."""
        found = None
        if name == "SEQUENCE" and _INTEGER.fullmatch(value):
            found = _Value(INTEGER, str(int(value)))
        elif name == "DURATION" and (duration := _duration(value.upper())):
            found = _Value(DURATION, duration[0])
        elif name.startswith("TZOFFSET") and _OFFSET.fullmatch(value):
            found = _Value(OFFSET, value)
        if found is not None:
            block.values[name] = [found]
        elif value:
            self._drop_value(block, name)

    def _date_property(
        self, block: _Block, name: str, parameters: str, text: str
    ) -> None:
        """DTSTART, DTEND, RECURRENCE-ID, or the dates of an RDATE or EXDATE line."""
        declared = tzid = ""
        future = False
        for match in _PARAMETER.finditer(parameters):
            parameter, value = match[1].upper(), match[2].strip('"')
            if parameter == "TZID":
                tzid = value
            elif parameter == "VALUE":
                declared = value.upper()
            elif parameter == "RANGE" and name == "RECURRENCE-ID":
                future = value.upper() == "THISANDFUTURE"
                self._dropped_ranges += not future
        several = name in LIST_PROPERTIES
        if several:
            block.dates += text.count(",") + 1
            if block.dates > MAX_DATES_PER_EVENT:
                return  # the event, or the zone, is checked when it ends
        usable = not tzid or _is_zone_name(tzid)
        by_kind: dict[str, list[_Value]] = {}
        for item in text.split(",") if several else [text]:
            value_ = _date_value(item, declared, tzid) if usable else None
            if (
                value_ is not None
                and value_.kind in _PROPERTIES[block.name][name]
                and not (
                    block.name == "VEVENT"
                    and value_.kind == DATE_TIME
                    and _overflows(value_.text)
                )
            ):
                by_kind.setdefault(value_.kind, []).append(value_)
            elif item.strip() or name in _REQUIRED:
                self._drop_value(block, name)
        for kind, values in by_kind.items():
            block.values.setdefault(name, []).append(
                _Value(
                    kind,
                    ",".join(v.text for v in values),
                    len(values),
                    values[0].tzid,
                    future,
                )
            )

    def _entry(self, block: _Block, name: str, value: str) -> None:
        """One attendee, or a line of categories (all of them become one line)."""
        if name == "ATTENDEE":
            address = _address(value)
            if address is None:
                self._drop_value(block, name)
            entries = [address] if address else []
        else:
            entries = [match[0] for match in _CATEGORY.finditer(value)]
        room = min(
            MAX_ENTRIES_PER_EVENT - block.entries, MAX_ENTRIES_PER_FEED - self._entries
        )
        kept = entries[: max(room, 0)]
        if name == "CATEGORIES":
            kept = [text for entry in kept if (text := _text(entry))]
        block.entries += len(kept)
        self._entries += len(kept)
        self._dropped_entries += max(len(entries) - max(room, 0), 0)
        if not kept:
            return
        found = block.values.setdefault(name, [])
        if name == "ATTENDEE":
            found += [_Value(ADDRESS, text) for text in kept]
        else:
            previous = [found[0].text] if found else []
            items = len(kept) + (found[0].items if found else 0)
            found[:] = [_Value(TEXT, ",".join([*previous, *kept]), items)]

    def _event(self, parent: _Block, block: _Block) -> None:
        """Write an event, without its recurrence if that is not acceptable."""
        if not block.valid or "DTSTART" not in block.values:
            self._dropped_events += 1
            return
        rules = [_bounded_rule(rule) for rule in block.rules]
        if (
            len(rules) > MAX_RULES_PER_EVENT
            or None in rules
            or block.dates > min(MAX_DATES_PER_EVENT, MAX_DATES_PER_FEED - self._dates)
        ):
            # All three go: without its EXDATEs a rule would show cancelled events.
            self._dropped_rules += 1
            for name in ("RDATE", "EXDATE"):
                block.values.pop(name, None)
        else:
            self._dates += block.dates
            if rules:
                block.values["RRULE"] = [_rule_value(rule) for rule in rules if rule]
        self._write(parent, block, COST_EVENT)

    def _zone(self, parent: _Block, block: _Block) -> None:
        self._zone_changes += block.changes
        name = _clean(block.first("TZID"))
        if (
            block.valid
            and block.parts
            and _is_zone_name(name)
            and block.changes <= MAX_ZONE_CHANGES
            and self._zone_changes <= MAX_ZONE_CHANGES_PER_FEED
        ):
            self._write(parent, block, block.changes // COST_ZONE_CHANGES)
            self._zones.append((name, tuple(block.observances)))
        else:
            self._dropped_zones += 1

    def _observance(self, zone: _Block, block: _Block) -> None:
        """Write a STANDARD or DAYLIGHT, or make its zone invalid."""
        starts = block.values.pop("DTSTART", [])
        lines = block.values.pop("RDATE", [])
        dates = dict.fromkeys(text for line in lines for text in line.text.split(","))
        zone.changes += block.dates + 1
        zone.valid = (
            zone.valid
            and block.valid
            and bool(starts)
            and len(block.rules) <= 1
            and zone.changes <= MAX_ZONE_CHANGES
            # Local times, so neither a date, nor a UTC time.
            and all(len(text) == 15 for text in [starts[0].text, *dates])
            and sum(line.items for line in lines) == block.dates
            and {"TZOFFSETFROM", "TZOFFSETTO"} <= block.values.keys()
        )
        if not zone.valid:
            return
        start, rule = starts[0].text, ""
        if block.rules:
            bounded = _bounded_zone_rule(start, block.rules[0])
            if bounded is None:
                zone.valid = False
                return
            start, rule, changes = bounded
            zone.changes += changes
            block.values["RRULE"] = [_rule_value(rule)]
        name = re.sub(r"[^\w+:./ -]", "", _clean(block.first("TZNAME")))[:64]
        block.values["TZNAME"] = [_Value(TEXT, name)]
        block.values["DTSTART"] = [_Value(DATE_TIME, start)]
        block.values["RDATE"] = [_Value(DATE_TIME, text) for text in dates]
        self._write(zone, block, COST_OBSERVANCE)
        zone.observances.append(
            Observance(
                block.name,
                block.first("TZOFFSETFROM"),
                block.first("TZOFFSETTO"),
                start,
                rule,
                tuple(dates),
            )
        )

    def _warnings(self) -> list[str]:
        warnings = []
        if self._dropped_events:
            warnings.append(
                f"{self._dropped_events} event(s) were left out, their start or "
                "recurrence ID is missing or invalid"
            )
        if self._dropped_values:
            warnings.append(f"{self._dropped_values} invalid value(s) were left out")
        if self._dropped_ranges:
            warnings.append(
                f"{self._dropped_ranges} change(s) with an unsupported RANGE are "
                "shown for one occurrence only"
            )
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
    if text.isascii() or not _BEYOND_LATIN_1.search(text):
        return 1
    return 4 if _BEYOND_16_BITS.search(text) else 2


def _rule_value(rule: str) -> _Value:
    return _Value(RULE, rule, rule.count(";") + 1 + rule.count(","))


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


def filter_feed(body: bytes, max_events: int) -> FilteredFeed:
    """What to parse of a downloaded feed.

    Raises FeedFetchError if it holds more than ``max_events`` events.
    """
    return _Filter(max_events).run(body.removeprefix(codecs.BOM_UTF8))
