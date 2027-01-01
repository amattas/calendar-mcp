"""Bounded expansion of recurring events.

``recurring_ical_events`` expands a rule by walking it from DTSTART with dateutil, and
returns every occurrence in the range. A feed is remote input, and its rules can make
that walk very long (``FREQ=SECONDLY`` since 2000) or its result huge.
``expand_events`` bounds the work and the result per feed, and says what it left out
instead of dropping it silently.

The size of a result is measured as JSON in ASCII, the longest form in which it is sent,
and collecting stops at the first event that does not fit. Nothing larger is ever built.

These limits are checked between steps, so they hold only while each step is cheap.
``feed_filter`` guarantees that when the feed is loaded, by refusing other rules.
"""

import json
import logging
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import recurring_ical_events
from dateutil.rrule import rrulestr
from icalendar import Calendar, Component
from recurring_ical_events import ComponentsWithName, Series

from .feed_filter import MAX_RULE_LENGTH, MAX_RULE_TIMES

logger = logging.getLogger(__name__)

DEFAULT_MAX_QUERY_DAYS = 366
DEFAULT_MAX_OCCURRENCES_PER_EVENT = 2_000
DEFAULT_MAX_OCCURRENCES_PER_FEED = 10_000
# The events or conflicts of one tool result, as json_size counts them. It is sent twice,
# as structured content and as text, which is JSON within JSON and up to twice as long:
# at most three times this. The MCP client for Python aborts at 1 MiB, but only if the
# answer is a server-sent event, which the SDK sends once a call has taken 15 seconds.
# Warnings and the like are not counted; response_limit measures the finished result.
DEFAULT_MAX_RESULT_CHARS = 300_000
# Occurrences walked from DTSTART to the end of the range, per rule: about a year of
# a per-minute rule, 57 years of an hourly one.
MAX_RULE_STEPS = 500_000
# Per feed and query. CPU time, not elapsed time: a throttled container gets the same
# result as an idle one. Checked before each event, rule and occurrence.
MAX_EXPANSION_CPU_SECONDS = 3.0
# Overlapping pairs of events one conflict query looks at.
MAX_CONFLICT_PAIRS = 10_000

_SUB_DAILY = frozenset({"HOURLY", "MINUTELY", "SECONDLY"})


@dataclass
class ExpansionGuard:
    """The limits for one feed in one query, and what they cut."""

    per_event: int
    per_feed: int
    max_size: int = DEFAULT_MAX_RESULT_CHARS
    occurrences: int = 0
    size: int = 0
    _cut: set[str] = field(default_factory=set)
    _omitted_rules: int = 0
    _omitted_events: int = 0
    _started: float = field(default_factory=time.thread_time)

    def out_of_time(self) -> bool:
        if time.thread_time() - self._started < MAX_EXPANSION_CPU_SECONDS:
            return False
        self._cut.add("the time limit for reading the feed's events was reached")
        return True

    def admit(self) -> bool:
        """Count one more event for the result; False if the feed's limit is used up."""
        if self.occurrences >= self.per_feed:
            self._cut.add(
                f"only {self.per_feed} events are returned per feed "
                "(ICAL_MAX_OCCURRENCES_PER_FEED)"
            )
            return False
        self.occurrences += 1
        return True

    def admit_event(self, event: dict[str, Any]) -> bool:
        """Count an event for the result; False if there is no room, so stop here."""
        size = json_size(event)
        if self.size + size > self.max_size:
            self._cut.add(
                "some events were left out, the result is too large "
                "(ICAL_MAX_RESULT_CHARS)"
            )
            return False
        self.size += size
        return True

    def cut_event(self) -> None:
        self._cut.add(
            f"only the first {self.per_event} occurrences of each recurring event are "
            "returned (ICAL_MAX_OCCURRENCES_PER_EVENT)"
        )

    def omit_rule(self) -> None:
        self._omitted_rules += 1

    def omit_event(self, reason: Exception) -> None:
        # The type only: the text can quote the feed.
        logger.debug("Event omitted (%s)", type(reason).__name__)
        self._omitted_events += 1

    def attempt[*A, T](self, step: Callable[[*A], T], *args: *A) -> T | None:
        """What ``step`` makes of one event. If it fails, None, and the event is counted
        as omitted: one bad event must not hide the others."""
        try:
            return step(*args)
        except Exception as exc:
            self.omit_event(exc)
            return None

    def warnings(self) -> list[str]:
        """What is missing from the result, for the client; empty if nothing is."""
        warnings = sorted(self._cut)
        if self._omitted_events:
            warnings.insert(0, f"{self._omitted_events} invalid event(s) omitted")
        if self._omitted_rules:
            warnings.insert(
                0,
                f"{self._omitted_rules} recurrence rule(s) omitted as invalid or too "
                "expensive to expand",
            )
        return warnings


def json_size(value: Any) -> int:
    """The bytes a value takes in a result: as JSON, with all but ASCII escaped. The SDK
    writes events like that, so an emoji takes 12 bytes there and not 4."""
    return len(json.dumps(value))


def _is_safe_rule(rule: str) -> bool:
    """Whether dateutil can build and step through this RRULE at a bounded cost.

    Refused: rules that never advance (INTERVAL=0), that step without ever producing
    an occurrence (a BYSETPOS beyond a sub-daily rule's tiny set), that build a huge
    set of times, and text dateutil would read as more than one rule.
    """
    if len(rule) > MAX_RULE_LENGTH or ":" in rule or len(rule.split()) != 1:
        return False
    parts = dict(part.partition("=")[::2] for part in rule.upper().split(";"))
    try:
        interval = int(parts.get("INTERVAL", "1"))
    except ValueError:
        return False
    times = 1
    for name in ("BYHOUR", "BYMINUTE", "BYSECOND"):
        times *= parts.get(name, "").count(",") + 1
    return (
        interval >= 1
        and times <= MAX_RULE_TIMES
        and not (parts.get("FREQ") in _SUB_DAILY and "BYSETPOS" in parts)
    )


def _can_match(rule: str, start: datetime) -> bool:
    """Whether the rule produces an occurrence within 400 years of its start.

    dateutil looks for the next occurrence until the year 9999. The calendar repeats
    every 400 years, so the same walk from a start shifted close to that end gives the
    answer at a small part of the cost. Once a rule matches, its next match is no
    further away than that either.
    """
    parts = dict(part.partition("=")[::2] for part in rule.upper().split(";"))
    limits = {name for name in parts if name.startswith("BY")}
    if not limits or (
        limits == {"BYDAY"}
        and parts.get("FREQ") != "DAILY"  # every 7 days, on another weekday
        and not any(map(str.isdigit, parts["BYDAY"]))
    ):
        return True
    endless = ";".join(
        f"{name}={value}"
        for name, value in parts.items()
        if name not in ("UNTIL", "COUNT")
    )
    shifted = start.replace(
        tzinfo=None, year=start.year + (9_599 - start.year) // 400 * 400
    )
    try:
        return next(iter(rrulestr(endless, dtstart=shifted)), None) is not None
    except IndexError:  # dateutil, for the 9th Monday of a month
        return False


class _GuardedRule:
    """Stands in for a dateutil rule inside recurring_ical_events.

    The library uses a rule through ``until`` and ``between``. The rule is rebuilt for
    each ``between`` so neither its set of times nor its cache outlives the call.
    """

    def __init__(
        self, build: Callable[[], Any], until: Any, guard: ExpansionGuard
    ) -> None:
        self._build = build
        self.until = until
        self._guard = guard

    def between(
        self, after: datetime, before: datetime, inc: bool = True
    ) -> list[datetime]:
        """Like dateutil's ``between(inc=True)``, but it always ends."""
        guard = self._guard
        found: list[datetime] = []
        for step, start in enumerate(self._build()):
            if start > before:
                break
            if step >= MAX_RULE_STEPS:
                guard.omit_rule()
                return []
            if guard.out_of_time():
                return []
            if start >= after:
                if len(found) == guard.per_event:
                    guard.cut_event()
                    break
                found.append(start)
        return found


def _guarded_series(guard: ExpansionGuard) -> Callable[[Sequence[Any]], Any]:
    """The library's Series, with its rules and its output under ``guard``."""

    class GuardedRules(Series.RecurrenceRules):
        def rrulestr(self, rule_string: str) -> Any:
            if guard.out_of_time():
                return _GuardedRule(list, None, guard)
            parse: Callable[[str], Any] = super().rrulestr
            if _is_safe_rule(rule_string):
                # Built here too: the library catches the ValueError of a bad UNTIL,
                # repairs the rule and calls again.
                until = parse(rule_string).until
                if _can_match(rule_string, self.start):  # type: ignore[arg-type]
                    return _GuardedRule(lambda: parse(rule_string), until, guard)
            guard.omit_rule()
            return _GuardedRule(list, None, guard)

    class GuardedSeries(Series):
        RecurrenceRules = GuardedRules

        def rrule_between(self, span_start: Any, span_stop: Any) -> Generator[Any]:
            """The library walks these for the query, and again for each override that
            recurs itself. What it skips is not seen by DeferredSeries."""
            if guard.out_of_time():
                return
            for start in super().rrule_between(span_start, span_stop):
                if guard.out_of_time():
                    return
                yield start

    class DeferredSeries:
        """All components with one UID. Nothing is computed before its turn comes."""

        def __init__(self, components: Sequence[Any]) -> None:
            self._components = components
            self.recurs = len(components) > 1 or components[0].has_recurrence_rules()

        def between(self, start: Any, stop: Any) -> Generator[Component]:
            if guard.out_of_time():
                return
            try:
                for occurrence in GuardedSeries(self._components).between(start, stop):
                    if guard.out_of_time() or not guard.admit():
                        return
                    # The library would build all of them, and only then return.
                    yield occurrence.as_component(keep_recurrence_attributes=False)
            except Exception as exc:  # as in guard.attempt
                guard.omit_event(exc)

    return DeferredSeries


def expand_events(
    calendar: Calendar, start: datetime, end: datetime, guard: ExpansionGuard
) -> Iterator[Component]:
    """Every event occurrence between ``start`` and ``end``, within the guard's limits.

    Single events come first, so that recurring ones cannot use up their time. Each is
    built when the caller asks for it, not before as the library's ``between`` does.
    """
    events = ComponentsWithName("VEVENT", series=_guarded_series(guard))  # type: ignore[arg-type]
    query = recurring_ical_events.of(calendar, components=[events])
    query.series.sort(key=lambda series: series.recurs)  # type: ignore[attr-defined]
    series: list[Any] = query.series  # DeferredSeries
    return (event for each in series for event in each.between(start, end))
