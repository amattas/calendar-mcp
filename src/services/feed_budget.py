"""The cost of every calendar the process holds, against one limit.

The size of each feed is not enough to bound memory: there may be many feeds, and a
refresh holds the old and the new calendar of a feed at the same time. A reservation is
made before a calendar is parsed, and released by whoever replaces or drops the calendar.

What loads can also be refreshed: besides the loaded calendars there is always room for
a second copy of the largest one. A service refreshes one feed at a time.

``MemoryCheck`` is the second line: it compares what a parse really took with its cost.
``feed_check`` is another: it compares what was parsed with what was written.
"""

import gc
import itertools
import sys
import threading

from .feed_fetch import FeedFetchError

DEFAULT_MAX_FEED_COST = 250_000
DEFAULT_MAX_TOTAL_COST = 600_000
# What one unit of cost may take, see feed_filter.WEIGHTS.
BYTES_PER_UNIT = 500
# Python objects per unit of cost in a parsed calendar: at most 4 measured.
_BLOCKS_PER_UNIT = 5
# Room for what other threads do during the parse: no query runs then, but responses are
# encoded. Eight clients with full results took 150,000 and 8 MiB, queries included.
_SPARE_BLOCKS = 300_000
_SPARE_BYTES = 64 * 2**20


class CostBudget:
    def __init__(self) -> None:
        self._reserve_lock = threading.Lock()
        self._tickets = itertools.count()
        self._reserved: dict[int, int] = {}

    @property
    def held(self) -> int:
        """The cost of the calendars that exist or are being parsed."""
        with self._reserve_lock:
            return sum(self._reserved.values())

    def reserve(self, cost: int, limit: int, replaces: int | None = None) -> int:
        """Reserve ``cost`` and return the ticket, or raise FeedFetchError.

        ``replaces`` is the ticket of the calendar that the new one takes the place of.
        """
        with self._reserve_lock:
            others = [
                other for ticket, other in self._reserved.items() if ticket != replaces
            ]
            total = sum(self._reserved.values()) + cost
            if total > limit:
                raise FeedFetchError(
                    f"cost {cost} would raise the total of all loaded calendars to "
                    f"{total}, {total - limit} over the limit of {limit} "
                    "(ICAL_MAX_TOTAL_COST)"
                )
            needed = sum(others) + cost + max(cost, *others, 0)
            if needed > limit:
                raise FeedFetchError(
                    f"cost {cost} would leave no room to refresh the largest "
                    f"calendar: all loaded calendars and a second copy of it need "
                    f"{needed}, {needed - limit} over the limit of {limit} "
                    "(ICAL_MAX_TOTAL_COST)"
                )
            ticket = next(self._tickets)
            self._reserved[ticket] = cost
            return ticket

    def release(self, ticket: int | None) -> None:
        """Give back a reservation; None stands for none."""
        if ticket is not None:
            with self._reserve_lock:
                del self._reserved[ticket]


# One for the process, because memory is.
BUDGET = CostBudget()


class MemoryCheck:
    """Measures from its creation on whether a parse took more than its cost allows.

    Both measures are cheap and cover the whole process, so they have spare room and only
    catch a gross mismatch: a kind of value that is missing or wrong in ``WEIGHTS``.
    That is known only after the parse, and for one feed at a time: several feeds that
    each stay within the spare room add up. So this does not bound the memory of the
    process. Only costs that are right do.
    """

    def __init__(self) -> None:
        self._blocks = sys.getallocatedblocks()
        self._peak = self._peak_bytes()

    @staticmethod
    def _peak_bytes() -> int:
        """The most resident memory this process ever had; 0 on Windows."""
        if sys.platform == "win32":
            return 0
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == "darwin" else peak * 1024

    def exceeded(self, cost: int) -> bool:
        if self._peak_bytes() - self._peak > cost * BYTES_PER_UNIT + _SPARE_BYTES:
            return True
        allowed = self._blocks + cost * _BLOCKS_PER_UNIT + _SPARE_BLOCKS
        if sys.getallocatedblocks() <= allowed:
            return False
        gc.collect()  # objects in reference cycles do not count
        return sys.getallocatedblocks() > allowed
