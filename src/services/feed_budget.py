"""The cost of every calendar the process holds, against one limit.

The size of each feed is not enough to bound memory: there may be many feeds, and a
refresh holds the old and the new calendar of a feed at the same time. A reservation is
made before a calendar is parsed and ends when the calendar object is freed, whoever
held it last: the feed, a running query or a service that was replaced.
"""

import itertools
import threading
import weakref

from icalendar import Calendar

from .feed_fetch import FeedFetchError

DEFAULT_MAX_FEED_COST = 250_000
DEFAULT_MAX_TOTAL_COST = 600_000


class CostBudget:
    def __init__(self) -> None:
        self._reserve_lock = threading.Lock()
        self._tickets = itertools.count()
        # Releasing takes no lock: it can happen at any point of any thread, also in
        # the middle of reserve(). Adding and removing a key are atomic.
        self._reserved: dict[int, int] = {}

    @property
    def held(self) -> int:
        """The cost of the calendars that exist or are being parsed."""
        return sum(list(self._reserved.values()))

    def reserve(self, cost: int, limit: int) -> int:
        """Reserve ``cost`` and return the ticket, or raise FeedFetchError."""
        with self._reserve_lock:
            total = self.held + cost
            if total > limit:
                raise FeedFetchError(
                    f"cost {cost} would raise the total of all loaded calendars to "
                    f"{total}, {total - limit} over the limit of {limit} "
                    "(ICAL_MAX_TOTAL_COST)"
                )
            ticket = next(self._tickets)
            self._reserved[ticket] = cost
            return ticket

    def release(self, ticket: int) -> None:
        self._reserved.pop(ticket, None)

    def release_with(self, ticket: int, calendar: Calendar) -> None:
        """Keep the reservation until ``calendar`` is freed."""
        weakref.finalize(calendar, self.release, ticket).atexit = False


# One for the process, because memory is.
BUDGET = CostBudget()
