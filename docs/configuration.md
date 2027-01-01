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
| `ICAL_MAX_RESULT_CHARS`          | `10000000` | Characters of event text in one result                   |

**Feed downloads.** At most 5 redirects are followed. A feed that is too large, holds too many
events, costs too much memory, is too slow or redirects too often is reported as an error and keeps its last good data;
after a restart it has none until a refresh succeeds.

**Memory.** What a feed takes in memory depends on what it holds, not on its size, so each feed has a
cost: 1 unit is at most 0.5 KB while the feed loads. The cost is counted before the feed is parsed:

| Item                                                              | Cost                      |
|-------------------------------------------------------------------|---------------------------|
| Event                                                             | 2                         |
| Property, each `ATTENDEE` too                                     | 1                         |
| Date property, in addition                                        | 1, and 1 per parameter    |
| Part of a recurrence rule                                         | 2                         |
| Each further value of a part, such as `TU` in `BYDAY=MO,TU`       | 2                         |
| Value of `RDATE`, `EXDATE` or `CATEGORIES`                        | 1, a period 2             |
| Custom time zone                                                  | 30 per `STANDARD` or `DAYLIGHT`, and 1 per 10 changes of offset |
| Text                                                              | 1 per 100 bytes in memory |

Text takes 1 byte per character, but 2 or 4 in all of the feed once it holds one character outside
Latin-1 or one emoji. As an example, an event with 12 properties, two attendees and a description of
200 characters costs about 24, or 41 in a feed with emoji. The defaults then admit 10,500 such events
in one feed and 25,000 in total (6,100 and 14,700 with emoji).

`ICAL_MAX_TOTAL_COST` covers every calendar in the process. During a refresh that is the old and the
new calendar of a feed, so a refresh needs as much free budget as the feed costs: keep the sum of all
feeds plus the largest one under the limit. Otherwise feeds load at the start but are refused at each
refresh, and keep their old data with an error. Two feeds of 200,000 use the default total in full.

`get_calendar_feeds` returns the `cost` and `error` of each feed, the total and both limits. The log
has one line per load with the feed ID, its cost and the total. The error of a refused feed says
which limit it exceeds and by how much. To admit it, raise that limit and the container's memory: at
most 0.5 MB per 1,000 units.

Measured on macOS at the default limits, with feeds of many shapes that use the whole budget: loads
and refreshes peak at 530 MB resident, with refused hostile feeds included. Queries add several times
the size of their result while the response is encoded. Memory in use then peaked at 580 MB in the
worst mix of feeds and queries. Resident memory went higher, up to 1,370 MB in a series of queries
with results of 10 million emoji, because macOS counts freed blocks until it needs them. Linux was not
measured. If memory is tight, lower `ICAL_MAX_RESULT_CHARS` first.

**Credentials.** `https://user:password@host/...` sends Basic credentials to that scheme, host and
port only. A redirect to any other, including from `http` to `https` on the same host, is followed
without them: configure the final URL. A redirect whose `Location` is empty or holds credentials, a
backslash, control characters or a scheme other than `http` and `https` is an error.

**Feed content.** Only the events, time zones and properties that the tools use are read from a
feed. Long texts are cut at 8,192 characters and end with `... [truncated]`; search does not see the
rest. At most 500 attendees and categories per event are kept. No more than 100,000 characters of any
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
unless the zone's name is a known one. Every query that includes the feed then carries a warning.

**Queries.** A range over `ICAL_MAX_QUERY_DAYS` is an error. Any other limit returns what fits, with
`"truncated": true` and `warnings` naming the limit (`get_today_events` and `get_upcoming_events`
return a list, so there the last item is that notice). Fixed limits also apply to each feed and
query: a recurrence rule that needs more than 500,000 steps from its start to the end of the range
(about a year of a per-minute rule), or that has no occurrence within 400 years, is omitted; and
reading events stops after 3 seconds of CPU time. Single events are read before recurring ones, so
that limit cuts recurring events first. Conflict detection checks at most 10,000 overlapping pairs.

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
