"""Bounded expansion of recurring events.

``recurring_ical_events`` expands a rule by walking it from DTSTART with dateutil, and
returns every occurrence in the range. A feed is remote input, and one short RRULE can
make that walk endless (``INTERVAL=0``), very long (``FREQ=SECONDLY`` since 2000) or
its result huge. ``expand_events`` bounds the work and the result per feed, and says
what it left out instead of dropping it silently.
"""

import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import recurring_ical_events
from icalendar import Calendar, Component
from recurring_ical_events import ComponentsWithName, Occurrence, Series

DEFAULT_MAX_QUERY_DAYS = 366
DEFAULT_MAX_OCCURRENCES_PER_EVENT = 2_000
DEFAULT_MAX_OCCURRENCES_PER_FEED = 10_000
# Occurrences walked from DTSTART to the end of the range, per rule: about a year of
# a per-minute rule, 57 years of an hourly one.
MAX_RULE_STEPS = 500_000
# Per feed and query. CPU time, not elapsed time: a throttled container gets the same
# result as an idle one. Checked between rules and every _CPU_CHECK_STEPS steps.
MAX_EXPANSION_CPU_SECONDS = 5.0
_CPU_CHECK_STEPS = 1_000
# Times of day a single rule may list (BYHOUR x BYMINUTE x BYSECOND): one a minute.
MAX_RULE_TIMES = 1_440
MAX_RULE_LENGTH = 2_000
# Overlapping pairs of events one conflict query looks at.
MAX_CONFLICT_PAIRS = 10_000

_SUB_DAILY = frozenset({"HOURLY", "MINUTELY", "SECONDLY"})


@dataclass
class ExpansionGuard:
    """The limits for one feed in one query, and what they cut."""

    per_event: int
    per_feed: int
    occurrences: int = 0
    _cut: set[str] = field(default_factory=set)
    _omitted: int = 0
    _started: float = field(default_factory=time.thread_time)

    def out_of_time(self) -> bool:
        if time.thread_time() - self._started < MAX_EXPANSION_CPU_SECONDS:
            return False
        self._cut.add("the time limit for expanding recurring events was reached")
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

    def cut_event(self) -> None:
        self._cut.add(
            f"only the first {self.per_event} occurrences of each recurring event are "
            "returned (ICAL_MAX_OCCURRENCES_PER_EVENT)"
        )

    def omit_rule(self) -> None:
        self._omitted += 1

    def warnings(self) -> list[str]:
        """What is missing from the result, for the client; empty if nothing is."""
        warnings = sorted(self._cut)
        if self._omitted:
            warnings.insert(
                0,
                f"{self._omitted} recurrence rule(s) omitted as invalid or too "
                "expensive to expand",
            )
        return warnings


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


class _GuardedRule:
    """Stands in for a dateutil rule inside recurring_ical_events.

    The library uses a rule through ``until`` and ``between``. The rule is rebuilt for
    each ``between`` so neither its set of times nor its cache outlives the call.
    """

    def __init__(
        self, build: Callable[[], Any] | None, until: Any, guard: ExpansionGuard
    ) -> None:
        self._build = build
        self.until = until
        self._guard = guard

    def between(
        self, after: datetime, before: datetime, inc: bool = True
    ) -> list[datetime]:
        """Like dateutil's ``between(inc=True)``, but it always ends."""
        guard = self._guard
        if self._build is None:
            guard.omit_rule()
            return []
        found: list[datetime] = []
        try:
            for step, start in enumerate(self._build()):
                if start > before:
                    break
                if step >= MAX_RULE_STEPS:
                    guard.omit_rule()
                    return []
                if step % _CPU_CHECK_STEPS == 0 and guard.out_of_time():
                    return []
                if start >= after:
                    if len(found) == guard.per_event:
                        guard.cut_event()
                        break
                    found.append(start)
        except ValueError:  # dateutil: a combination that can never match
            guard.omit_rule()
            return []
        return found


def _guarded_series(guard: ExpansionGuard) -> type[Series]:
    """The library's Series, with its rules and its output under ``guard``."""

    class GuardedRules(Series.RecurrenceRules):
        def rrulestr(self, rule_string: str) -> Any:
            if not _is_safe_rule(rule_string):
                return _GuardedRule(None, None, guard)
            parse: Callable[[str], Any] = super().rrulestr
            # Built here too: the library catches the ValueError of a bad UNTIL,
            # repairs the rule and calls again.
            until = parse(rule_string).until
            return _GuardedRule(lambda: parse(rule_string), until, guard)

    class GuardedSeries(Series):
        RecurrenceRules = GuardedRules

        def between(self, span_start: Any, span_stop: Any) -> Generator[Occurrence]:
            if guard.out_of_time():
                return
            for occurrence in super().between(span_start, span_stop):
                if not guard.admit():
                    return
                yield occurrence

    return GuardedSeries


def expand_events(
    calendar: Calendar, start: datetime, end: datetime, guard: ExpansionGuard
) -> list[Component]:
    """Every event occurrence between ``start`` and ``end``, within the guard's limits."""
    events = ComponentsWithName("VEVENT", series=_guarded_series(guard))
    query = recurring_ical_events.of(calendar, components=[events])
    return list(query.between(start, end))
