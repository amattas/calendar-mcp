# Changelog

Releases before 2.1.2 are described in their GitHub releases. `DECISIONS.md` has the reasons.

## 2.1.2

### Security

- Tool results, names and logs no longer contain feed URLs, only their scheme and host.
- Feeds are limited in size (`ICAL_MAX_FEED_BYTES`), events (`ICAL_MAX_FEED_EVENTS`) and cost in memory
  (`ICAL_MAX_FEED_COST`, `ICAL_MAX_TOTAL_COST`). A refused feed keeps its last good data.
- Recurrence rules and custom time zones that are expensive to expand are left out. Queries are limited
  in range, occurrences, time and size.
- Only values that are checked and written again reach the calendar libraries. A feed that they do not
  read exactly as it was written is refused. This closes four gaps: line separators in the name of a
  time zone, line breaks in addresses, second 60 in `UNTIL`, and repeated recurrence IDs.

### Changed

- `ICAL_MAX_RESULT_CHARS` defaults to 300,000 and counts JSON in ASCII, where any other character
  takes 6 bytes and an emoji 12. So a result holds fewer events in other scripts: in samples 249 in
  Russian and 370 in Japanese, against 567 and more in English. Recurring events are read last, so
  they are the ones left out. Ask for shorter ranges, or for one feed, if results are truncated, or
  raise the limit if your client accepts events over 1 MiB.
- Every tool result is also measured before it is sent, and shortened above 1,000,000 bytes: the MCP
  client for Python aborts at 1 MiB when a call takes more than 15 seconds.
- python-dateutil has to be older than version 5: the check of custom time zones depends on it.
- An event that cannot be read is left out with a warning. The query returns all others.
- The image sets `MALLOC_ARENA_MAX=2`, so memory no longer grows when large calendars change at every
  refresh (`docs/configuration.md`).
