# Configuration

The Calendar MCP server is configured primarily via environment variables.

## Core Settings

- `ICAL_FEED_CONFIGS` (required) – JSON array of calendar feeds:

  ```json
  [
    {
      "name": "Work",
      "url": "https://calendar.google.com/calendar/ical/YOUR_ID/basic.ics"
    },
    {
      "name": "Personal",
      "url": "https://outlook.office365.com/owa/calendar/YOUR_ID/calendar.ics"
    }
  ]
  ```

- `TIMEZONE` – IANA timezone name (default: `UTC`)
- `REFRESH_INTERVAL` – Minutes between refreshes (default: `60`)
- `DEBUG` – Enable debug logging (`true` / `false`, default: `false`)

## Limits

A feed is remote input, so its size and what it expands to are bounded. Each setting is a
positive integer; anything else is ignored with a warning and the default applies.

| Name                             | Default    | Limit                                                    |
|----------------------------------|------------|----------------------------------------------------------|
| `ICAL_MAX_FEED_BYTES`            | `10485760` | Size of one feed after decompression (10 MiB)            |
| `ICAL_MAX_FEED_EVENTS`           | `50000`    | Events in one feed                                       |
| `ICAL_MAX_FEED_COST`             | `250000`   | Cost of one feed, see Memory below                       |
| `ICAL_MAX_TOTAL_COST`            | `600000`   | Cost of all loaded calendars together, see Memory below  |
| `ICAL_FETCH_TIMEOUT_SECONDS`     | `90`       | Total time to download one feed, redirects included      |
| `ICAL_MAX_QUERY_DAYS`            | `366`      | Date range of one query                                  |
| `ICAL_MAX_OCCURRENCES_PER_EVENT` | `2000`     | Occurrences returned for each recurring event, per query |
| `ICAL_MAX_OCCURRENCES_PER_FEED`  | `10000`    | Events returned from each feed, per query or search      |
| `ICAL_MAX_RESULT_CHARS`          | `300000`   | Size of the events in one result, in bytes of JSON with all but ASCII escaped |

**Feed downloads.** At most 5 redirects are followed. A feed that is too large, holds too many
events, costs too much memory, is too slow or redirects too often is reported as an error and keeps its last good data;
after a restart it has none until a refresh succeeds.

**Memory.** What a feed takes in memory depends on what it holds, not on its size, so each feed has a
cost. It is counted before the feed is parsed, from the lines that will be parsed, all of which the
server writes itself (see Feed content below). Each kind of line has a measured weight, such that 1
unit stands for at most 500 bytes at the peak of a load. On top of that come the downloaded text and a
few times the longest line in it.

| Item                                                                      | Cost                      |
|---------------------------------------------------------------------------|---------------------------|
| Calendar                                                                  | 15                        |
| Event                                                                     | 2                         |
| Property, each `ATTENDEE` too                                             | 1, `SEQUENCE` 2           |
| `DTSTART`, `DTEND`, `RECURRENCE-ID`, and each line of `RDATE` or `EXDATE` | 2, with a time zone 3     |
| Each value of `RDATE` or `EXDATE`                                         | 1, a date or a period 2   |
| Each value of `CATEGORIES`                                                | 1                         |
| Part of a recurrence rule, and each further value such as `TU` in `BYDAY=MO,TU` | 2                   |
| `STANDARD` or `DAYLIGHT` of a custom time zone                            | 25, with a rule 29 and its parts, and 2 per `RDATE` value |
| Changes of offset that the rules of a custom time zone make               | 1 per 10                  |
| Text, these lines included                                                | 1 per 100 bytes in memory |

Text takes 1 byte per character, but 2 or 4 in all of the feed once it holds one character outside
Latin-1 or one emoji. As an example, an event with 10 properties, two attendees and a description of
200 characters costs about 26, or 44 in a feed with emoji.

`ICAL_MAX_TOTAL_COST` covers every calendar in the process. A refresh holds the old and the new
calendar of a feed, and feeds are refreshed one at a time. So a feed is accepted only if the sum of all
loaded feeds plus the largest one once more stays within the limit. Every loaded feed then has room to
refresh, unless it has grown. The old calendar is freed, and its cost given back, as soon as the new
one replaces it. Feeds load in the order of the configuration: put the important ones first. A feed
that grows is checked again at each refresh, and keeps its old data if it no longer fits. The defaults admit:

| Feeds of equal size | Cost of each | Events as above, each feed | Together | With emoji, together |
| ------------------- | ------------ | -------------------------- | -------- | -------------------- |
| 1                   | 250,000      | 9,600                      | 9,600    | 5,700                |
| 2                   | 200,000      | 7,700                      | 15,400   | 9,100                |
| 5                   | 100,000      | 3,850                      | 19,200   | 11,400               |
| 10                  | 54,500       | 2,100                      | 21,000   | 12,400               |

One feed of 250,000 leaves 100,000 for all others. With a higher `ICAL_MAX_FEED_COST`, set the total to
at least twice that value.

`get_calendar_feeds` returns the `cost` and `error` of each feed, the total and both limits. The log
has one line per load with the feed ID, its cost and the total. The error of a refused feed says
which limit it exceeds and by how much. To admit it, raise that limit and the container's memory: at
most 0.5 MB per 1,000 units.

As a second line of defence, each load is measured, and what was parsed is compared with what was
written for the parser: a value that the calendar library could not read, a line too many, or a custom
time zone with other rules than were accepted refuses the feed. A refused feed keeps its last good
data and reports `used more memory than its cost ... allows` or `was not read as it was written`. Both
point to an error in this server, not to a limit to raise: please report it. They are known only after
the parse, so they keep a bad feed from staying, not its parse from taking memory.

Measured on macOS at the default limits, with feeds of many shapes that use the whole budget, refused
hostile feeds included: loads and refreshes peak at 360 MB resident, and with queries at 460 MB. A
response takes several times `ICAL_MAX_RESULT_CHARS` while it is encoded. On Linux, in the image of
this repository with 1 GiB and a quarter of a CPU, three ordinary feeds of 401,000 together peaked at
330 MB for the loads, 375 MB with refreshes and queries and 410 MB with 20 searches at once during a
refresh. That was measured with slightly lower weights than these; the hostile shapes were not repeated
there.

**The image sets `MALLOC_ARENA_MAX=2`; keep it if you build your own.** Without it, resident memory
grows when large calendars change at every refresh, because glibc keeps freed memory apart for each
thread. In the same container, three feeds of about 365,000 together, with new content at each refresh
and 40 queries beside each, went from 473 MB after 10 rounds to 752 MB after 80 and was still rising.
With the setting the same run stayed between 274 and 324 MB (peak 340 MB of 1,024) for 80 rounds, at
the same query times. Longer runs than that were not measured, so watch the memory of the container if
your feeds are large.

**Credentials.** `https://user:password@host/...` sends Basic credentials to that scheme, host and
port only. A redirect to any other, including from `http` to `https` on the same host, is followed
without them: configure the final URL. A redirect whose `Location` is empty or holds credentials, a
backslash, control characters or a scheme other than `http` and `https` is an error.

**Feed content.** Only the events, time zones and properties that the tools use are read from a
feed, and each value is checked and written again before the calendar library sees it:

- Of the parameters only the time zone (`TZID`) and `RANGE=THISANDFUTURE` are used. A date, a date and
  time or a period is told by its form, whatever `VALUE` says; only `VALUE=DATE` cuts a date and time
  to its date.
- A value that is not valid is left out, and the event stays. An event whose `DTSTART` or
  `RECURRENCE-ID` is missing or not valid is left out as a whole.
- An address of an attendee or organizer with a line break in it is not valid. Line breaks around it
  are removed.
- Second 60 is read as 59, also in the `UNTIL` of a rule.
- The name of a time zone has at most 255 letters, digits, spaces, punctuation marks and symbols, of
  any script, but no quotation mark or `^`. A custom time zone with another name is ignored, and a
  date and time that refers to it is not valid.
- `DURATION` is at most 100 years, `SEQUENCE` has at most 9 digits.
- `RECURRENCE-ID;RANGE=THISANDFUTURE` changes the occurrence it names and all that follow. With any
  other `RANGE`, such as the deprecated `THISANDPRIOR`, only the one it names is changed, and the
  warnings of a query say so.
- Names and roles of attendees and organizers are parameters, so only their addresses are shown.

Values and events that are left out are counted in the warnings of a query; parameters, and properties
that no tool uses, are not.

Long texts are cut at 8,192 characters and end with `... [truncated]`; search does not see the rest. At most 500 attendees and categories per event are kept. No more than 100,000 characters of any
one property are read.

**Recurrence rules.** A rule is accepted when its cost is bounded whatever its values:

- `DAILY` to `YEARLY`, with lists no longer than is useful: one `BYSETPOS` value for `DAILY`, 7 for
  `WEEKLY` and 31 otherwise, 100 `BYYEARDAY` values, 1,440 times of day. `BYWEEKNO` and `BYYEARDAY`
  are for `YEARLY` rules only, as in RFC 5545.
- `HOURLY`, `MINUTELY` and `SECONDLY` only without any `BYxxx` part.
- At most 10 rules and 2,000 `RDATE` and `EXDATE` values per event.
- In a custom time zone (`VTIMEZONE`), `YEARLY` rules only.

An event with any other rule keeps its first occurrence and loses its recurrence. A custom time zone
with any other rule is ignored, as if it were not defined: the times of its events are read as UTC
unless the zone's name is a known one. Both are in the warnings of a query.

**Queries.** A range over `ICAL_MAX_QUERY_DAYS` is an error. Any other limit returns what fits, with
`"truncated": true` and `warnings` naming the limit (`get_today_events` and `get_upcoming_events`
return a list, so there the last item is that notice). Every tool that returns events or conflicts does
the same when a feed it reads is not loaded, was not refreshed since its last failure, or had
something left out when it was loaded, whether or not that concerns the question asked. Results come
from the [cache](#cache-optional), if there is one, with the warnings they had when they were made.

Fixed limits also apply to each feed and
query: a recurrence rule that needs more than 500,000 steps from its start to the end of the range
(about a year of a per-minute rule), or that has no occurrence within 400 years, is omitted; and
reading events stops after 3 seconds of CPU time. Single events are read before recurring ones, so
that limit cuts recurring events first. Conflict detection checks at most 10,000 overlapping pairs.

`ICAL_MAX_RESULT_CHARS` holds about 420 of the events described above, and fewer if their text is not
ASCII: a character counts 6 bytes, an emoji 12. Calendars in other scripts lose the most, because
there it is every letter. In samples of ordinary calendars a full result held 567 to 751 events in
English, 595 with emoji in the titles, 477 in French, 370 in Japanese and 249 in Russian.

Each feed has an equal share of the limit, and what small feeds leave goes to larger ones. Reading a
feed stops at the first event that does not fit in its share, and recurring events are read last, so
they are the ones left out. Ask for a shorter range, or for one feed. If your client accepts larger
events than 1 MiB (below), raise `ICAL_MAX_RESULT_CHARS`. The conflict tools see only the events that
fit.

The response itself is two to three times as large, because MCP sends the result as
text and as structured data. The MCP client for Python gives up on a server-sent event over 1 MiB
(`Server-sent event exceeded the 1048576 byte limit`). Current clients get one when a call takes more
than 15 seconds, which happens on a busy server; otherwise they get plain JSON without that limit.

Every finished tool result is therefore measured as it would be sent in such an event. One over
1,000,000 bytes is shortened, with `truncated` and a warning. Its lists are not complete then; totals,
such as `total_conflicts`, include what was left out. The largest event in the tests, full
results of each tool with the worst text, has 878,505 bytes. A higher `ICAL_MAX_RESULT_CHARS` raises
this second limit too, to ten thirds of it, so raise it only for clients that accept more.

An event that cannot be expanded or shown is left out and counted in the warnings; all others are
returned.

## HTTP Mode

Used by `src/server_remote.py` (run as `python -m src.server_remote`) for remote access:

- `MCP_API_KEY` – API key for path authentication; required unless `HOST` is a loopback address
- `MD5_SALT` – Salt prepended to the key before SHA-256 hashing (optional, recommended; the name
  is historical, no MD5 is involved)
- `HOST` – Bind address (default: `0.0.0.0`; empty or whitespace-only counts as unset). Surrounding
  whitespace, case and one pair of enclosing brackets are ignored (`[::1]`, `[localhost]`)
- `PORT` – Listen port (default: `8080`)

The HTTP MCP endpoint has the form:

```text
https://your-domain.com/app/<MCP_API_KEY>/<API_KEY_HASH>/mcp
```

where `API_KEY_HASH` is the hex SHA-256 of:

- `MD5_SALT + MCP_API_KEY` when `MD5_SALT` is set, or
- `MCP_API_KEY` alone when it is not.

```bash
printf '%s' "$MD5_SALT$MCP_API_KEY" | shasum -a 256   # first field is <API_KEY_HASH>
```

`python scripts/verify_auth.py --domain your-domain.com` with `MCP_API_KEY` and `MD5_SALT` in the environment (the `--api-key`/`--md5-salt` options work too, but arguments show up in `ps` and shell history); `scripts/get_mcp_url.sh your-domain.com` prints only the URL, which is the secret
prints the same URL.

Rules enforced at startup:

- **Key format:** ASCII letters, digits, `-` and `_` only, with at least one letter or digit.
  Anything else (non-ASCII letters or digits, a trailing newline, `+`, `/`, `=`) stops the server;
  the error never repeats the key. Generate one with `openssl rand -hex 32`.
- **No key, loopback only:** with `MCP_API_KEY` unset or empty the server is unauthenticated at
  `/mcp` and starts only if `HOST` is `localhost`, in `127.0.0.0/8` or `::1` (no zone id, no
  IPv4-mapped form); every request, `/app/health` and 404s included, then gets 421 if its
  `Host` header is not `127.0.0.1`, `localhost`, `::1` or the bound address, and 403 if it
  has an `Origin` that is neither loopback nor its own origin (DNS-rebinding protection). Any other `HOST`, including the default `0.0.0.0`, exits with status 1 and a
  message saying to set `MCP_API_KEY` or `HOST=127.0.0.1`; so does a `HOST`/`PORT` that
  cannot be bound on every address it resolves to.

Only the `src.server_remote` entry point applies these key, hash and bind checks.
`python -m src.server` is stdio only, whatever `FASTMCP_TRANSPORT` says. Serving
`src.server:mcp` over HTTP any other way (for example
`uvicorn --factory src.server:mcp.http_app`) is unauthenticated; do not deploy it.

## Cache (Optional)

- `DATABASE_URL` – PostgreSQL URL for the response cache
- `CACHE_BACKEND` – `memory` for a process-local cache (local development)

The cache is optional. `CACHE_BACKEND=memory` selects a process-local cache; otherwise a set
`DATABASE_URL` selects PostgreSQL; with neither, every request parses the calendar feeds directly.

```env
DATABASE_URL=postgresql://user:password@host:5432/calendar_mcp?sslmode=require&application_name=calendar-mcp
```

The PostgreSQL backend:

- connects lazily on first use (startup never waits for the database);
- creates its table, `cache_entries` (an `UNLOGGED` table: a database crash may empty it), on first
  connect. The database user needs `CREATE` on schema `public`; if it lacks it, the server logs a
  warning naming the fix (`GRANT ALL ON SCHEMA public TO <user>`, run as `postgres`);
- never fails a request: after any database error it logs (at most once a minute per operation),
  serves misses and reads the calendar feeds directly for 30 seconds, then retries.

`clear_cache` takes a glob: `*` matches any run of characters and `?` one character; character
classes (`[abc]`) are not supported. `get_cache_info` reports the database host and name, never
credentials.

### Cache TTLs

Override with `CACHE_TTL_<NAME>` (seconds):

| Name              | Default | Data                                                  |
|-------------------|---------|-------------------------------------------------------|
| `CALENDAR_EVENTS` | `900`   | Event queries and search results (`ical:events:*`, `ical:search:*`) |
| `CALENDAR_INFO`   | `1800`  | Calendar feed information (`ical:info:*`)             |
