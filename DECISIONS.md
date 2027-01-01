# Decisions

Project-specific decisions for calendar-mcp. Each entry is final unless a later entry
replaces it.

## 2026-12-09: HTTP auth hardening back-ported from ita-mcp

Source: the adversarial review of ita-mcp's implementation of the shared path-secret
scheme (`/app/<MCP_API_KEY>/<sha256(MD5_SALT + MCP_API_KEY)>/mcp`, public `/app/health`,
30 s tarpit on a 404 under `/app/`). The scheme itself (path layout, hash, variable names,
tarpit duration) is unchanged. Decisions, all final:

1. **Log redaction everywhere.** Once a key is set, the key and hash are redacted from
   every log record at creation (a LogRecord factory wrapper), covering non-propagating
   loggers such as `fastmcp`, handlers added after startup, %-arguments, inline text and
   tracebacks. If redaction raises, the record is dropped (fail closed). No startup line
   prints the endpoint with the secret; it is logged as `/app/[REDACTED]/[REDACTED]/mcp`.
2. **ASCII-only key validation.** `MCP_API_KEY` must fully match ASCII `[A-Za-z0-9_-]`
   with at least one letter or digit (`str.isalnum()` accepted Unicode); a trailing
   newline is rejected; errors never echo the key.
3. **No key, loopback only.** With `MCP_API_KEY` unset or empty the server is
   unauthenticated and starts only if `HOST` is loopback (`localhost`, `127.0.0.0/8`,
   `::1`), with FastMCP's Host/Origin (DNS-rebinding) guard on; otherwise it exits with
   status 1 and a stderr message saying what to set. `HOST` still defaults to `0.0.0.0`
   and `PORT` to `8080`, so a keyless start with the defaults now fails by design.
4. **No module-level ASGI `app`.** `src/server_remote.py` exposes `create_app(...)` and
   `run()`; the image runs `python -m src.server_remote`. Nothing importable builds the
   app at import time, so `uvicorn src.server_remote:app` cannot bypass the bind check.
5. **No redirects.** `redirect_slashes=False` on the FastAPI app and on the MCP router,
   so no `Location` header ever repeats the key and hash.
6. **Docs.** The hash is SHA-256 (not MD5; `MD5_SALT` is a historical name); the keyless
   rule, the key charset and the `printf '%s' ... | shasum -a 256` recipe are documented.

## 2026-12-09: Follow-up hardening (independent verifier findings)

1. **Keyless lazy init runs after the Host/Origin guard.** Superseded by round three,
   item 3 below (fleet-standard guard placement).
2. **HEALTHCHECK follows `PORT`** (default 8080). Host changed to `localhost` in round
   three, item 5 below.
3. **One normalized HOST is checked, bound and logged.** `normalize_host` strips
   whitespace and IPv6 brackets and lowercases, so `[::1]` and `LOCALHOST` work and the
   logged URL is well formed. IPv4-mapped IPv6 (`::ffff:127.0.0.1`) is refused: Python
   calls it loopback, but binding it depends on the platform's dual-stack settings, and
   the check accepts only what it can prove binds to loopback. `127.1` and `localhost.`
   are refused too (not parsed by `ipaddress`). Before calling uvicorn, `run()` test-binds
   the address and exits 1 with a message if it cannot (unconfigured 127.x, no IPv6,
   port in use), so every refusal is exit 1 rather than uvicorn's exit 3.
4. **Feed URLs and the database password are secrets in logs.** Services log only
   `scheme://host[:port]` of a feed, plus the calendar name, HTTP status or exception
   type; never the URL, the feed config string or `{e}` of a fetch error. Feed URLs,
   their long path/query tokens and the `DATABASE_URL` password are registered for
   redaction as defence in depth.
5. **`scripts/get_mcp_url.sh`** computes `sha256(MD5_SALT + key)` from the environment
   only, prints only the endpoint URL (the URL is the secret) and the public
   `/app/health` URL on stderr, and copies nothing to the clipboard.
6. **Secrets come from the environment.** `verify_auth.py` reads `MCP_API_KEY`/`MD5_SALT`
   when the options are omitted, and the docs use that form; "dual-factor" wording is
   gone (the hash is derived from the key, not a second factor). The redaction claim
   is scoped to records created through `logging`; `extra` fields, text printed without
   `logging` and partial values are not covered.
7. **`/app/health` returns `status`, `server` and `version` only.** `initialized` leaked
   whether the server had been used; no consumer read it.
8. **Redaction is total over argument types** (unhashable values, objects whose
   `__str__` raises, mappings, stack info). Mappings are masked by content, never
   wholesale by key name, except a logged ASGI scope, whose path keys follow the
   `/app/health` allowlist. Dropping a record is the last resort only.
9. **Minimum secret lengths: 8 characters, 16 for URL tokens.** Shorter values are not
   registered for redaction, because masking them everywhere would mangle ordinary log
   text (a 4-character key would redact every word that contains it). A key under 8
   characters is accepted with a warning that says redaction is disabled for it; 8 to
   15 characters get the existing "too short" warning and stay redacted. URL path
   segments and query values are registered from 16 characters (feed tokens are long;
   `ical`, `basic.ics` and host names must stay readable).
10. **The stdio entry point stays stdio.** `python -m src.server` calls
    `mcp.run(transport="stdio")`, so `FASTMCP_TRANSPORT=http` (from the environment or a
    loaded `.env`) cannot make it serve unauthenticated HTTP. Serving `src.server:mcp`
    over HTTP any other way (e.g. `uvicorn --factory src.server:mcp.http_app`) bypasses
    every check; that is documented, not prevented.
11. **fastmcp floor raised to `>=4.2.7`** (owner decision; supersedes "no pin changes"
    for this dependency only). The keyless Host/Origin guard relies on
    fastmcp's Host/Origin guard (`http_app(host_origin_protection=...)`, and since round
    three `HostOriginGuardMiddleware(mode="strict")`), confirmed on 4.2.7 and not on the
    old `>=4.1.3` floor. fastmcp 4.2.7 needs
    `mcp>=2.3.0,<3` (via `fastmcp-slim[server]`); the project does not pin `mcp`
    directly, so no `mcp` floor was added.

## 2026-12-09: Round three (fleet-wide verifier findings)

1. **Generated feed names come from the hostname only.** The default name is the first
   label of `urlsplit(url).hostname` (no `user:password@`, no port, lowercased), plus
   the last path segment only if it is not `*.ics` and shorter than 16 characters (the
   URL-token threshold). The name is logged and returned to MCP clients
   (`list_feeds`, `source_feed_name`). The feed id stays an 8-hex-digit MD5 prefix of
   the URL (unchanged; it is not reversible to the URL).
2. **Redaction matches secrets as containers print them.** Each registered secret is
   also matched in its `repr()` spellings (with and without `'` escaped) and its JSON
   spelling; list/tuple/set/frozenset items and mapping keys and values are masked
   one by one (depth 4), so a quote or backslash in a secret cannot defeat masking.
3. **Fleet-standard keyless guard.** Without a key the whole app is wrapped in
   FastMCP's `HostOriginGuardMiddleware(mode="strict")` (health and the 404 handler
   included) and the inner MCP app runs with `host_origin_protection=False`; lazy
   initialization sits inside the mount. This replaces passing the lazy init as
   FastMCP `http_app(middleware=...)`, which depended on FastMCP's internal middleware
   order. Keyed mode is unchanged (no guard; a reverse proxy forwards the public Host).
4. **HOST is normalized exactly once** (whitespace, case, one enclosing bracket pair,
   so `[localhost]` is accepted too; empty or whitespace-only means unset) in
   `run()`; that value is checked, bound and logged, and refusals quote HOST as typed.
   `[[::1]]` and zone-scoped addresses (`::1%lo0`) are refused like any non-loopback
   HOST. Before uvicorn starts, every address the HOST resolves to is test-bound
   (IPv6 with `IPV6_V6ONLY`, as asyncio binds), and an unencodable name (a label over
   63 characters) is refused; all of these exit 1 with a message.
5. **HEALTHCHECK targets `localhost`**, still following `PORT`: Python tries
   127.0.0.1 and ::1, so it works for `HOST=::1` as well as all-interfaces binds.

## 2026-12-31: Feed URL exposure and resource limits (2.1.2)

Tool output exposes feed scheme and host only; per-feed decoded cap 10 MiB (env-overridable);
query-time recurrence expansion bounded (values below); owner decisions. The cap and the choice to
bound expansion in this release are the owner's; the other values are defaults chosen in
implementation.

1. **Tool output shows a feed's scheme and host only.** `feed_url`, `url` and `source_feed` keep
   their names but hold `safe_url()`; errors are built from the HTTP status or the exception type,
   never `str(e)` of a fetch. Cached results carry `CACHE_VERSION` in their key (now `v2`), so
   results cached by an older release, with full URLs, are not served.
2. **No part of a feed's path or query is ever a name or a log line.** A generated name is
   `<host>-<feed ID>` (replaces round three, item 1: short path segments can be tokens), a URL given
   as a name is not used, and parts of a delimited `ICAL_FEED_CONFIGS` that hold no URL are ignored.
   Records of `urllib3` and `requests` keep their message and numbers; every text argument and
   exception is dropped, at any level, because short tokens and redirect targets are not registered
   for redaction.
3. **Feed credentials go to the feed's own scheme, host and port only.** Each `Location` is parsed
   once, by urllib3's parser, which is the one that decides where the connection goes, and the next
   request is rebuilt from the parsed parts. Ambiguous or credential-bearing locations are refused,
   not repaired. An `http` to `https` upgrade drops credentials too (requests keeps them).
4. **A feed is at most 10 MiB decoded** (`ICAL_MAX_FEED_BYTES`) **and 50,000 events**
   (`ICAL_MAX_FEED_EVENTS`), and downloads within 90 s in total (`ICAL_FETCH_TIMEOUT_SECONDS`), over
   at most 5 redirects. A refused feed is not parsed and keeps its last good calendar. Two requests
   behaviors shape the code: even `allow_redirects=False` reads a redirect's whole body (to fill
   `Response.next`), so redirects are resolved by our own session class; and its timeout bounds one
   read, not the download, so the download runs in a thread the caller stops waiting for (at most
   one per feed). At the deadline the caller also shuts the connection down, which ends the thread and
   frees what it read. Only while the headers arrive can it not: such a thread lasts as long as its
   server sends, and holds 6.4 MiB at most (100 lines of 64 KiB, the limits of `http.client`).
5. **Feeds are reduced to an allow-list before a library reads them** (`feed_filter.py`): known
   components and properties, bounded counts and lengths, and only recurrence rules that are cheap by
   construction. Checks during expansion cannot be the guarantee, because a rule that produces
   nothing never reaches them. The accepted rules are in `docs/configuration.md`. Dropped on purpose:
   every sub-daily rule with a `BYxxx` part. `BYYEARDAY` is capped at 100 values rather than at every
   day of the year, because each value is compared with each day of the walk.
6. **Query-time limits are the second line**, per feed and query: 366 days (`ICAL_MAX_QUERY_DAYS`,
   an error above it), 2,000 occurrences per recurring event (`ICAL_MAX_OCCURRENCES_PER_EVENT`),
   10,000 events per feed (`ICAL_MAX_OCCURRENCES_PER_FEED`). Fixed: 500,000 steps per rule, 3 s CPU
   per feed, 1,440 times of day per rule, 10,000 overlapping pairs in conflict detection. One result
   holds at most 300,000 bytes of events as JSON in ASCII (`ICAL_MAX_RESULT_CHARS`), shared out so that
   one feed cannot crowd out the others. What is cut is reported with `truncated` and `warnings`,
   never dropped silently.

## 2027-01-01: Cost budget for feed memory (2.1.2)

Bytes and event counts do not bound memory: a feed within both took up to 1.7 GB. Owner decision: cap
properties and rule values per feed and in total, and reject feeds over the cap.

1. **Defaults:** 250,000 units per feed (`ICAL_MAX_FEED_COST`) and 600,000 for the process
   (`ICAL_MAX_TOTAL_COST`), for a container of 1 GiB. The byte and event caps stay.
2. **The filter counts the cost in its one pass, from what it emits,** so a feed is refused before it
   is parsed. A refused feed keeps its last good calendar and its error names the limit and the
   excess. Under-counting is the failure that matters, and it cannot be excluded by guessing what a
   library makes of text that is passed through (`VALUE=RECUR` on a date took 25 KB per unit, a
   malformed date 1 KB). So **nothing is passed through**: the filter reads each value by a strict
   grammar and writes it again, and `WEIGHTS` in `feed_filter.py` is the closed list of what it can
   write, by component, property and kind of value. A line without a weight cannot be written. One
   unit is at most 500 bytes at the peak of a load for every entry, **provided that the libraries read
   each line as the one value it was written as** (next section): `tests/test_feed_budget.py` measures
   each, with ordinary values and with those at the edges of its grammar. Rerun it with
   `TEST_MEMORY=1` when icalendar, dateutil or Python is upgraded.
3. **The total counts every calendar that exists.** The cost is reserved before the parse. The service
   gives it back itself when a calendar is replaced, fails to load or is closed, after making sure
   that the old one is freed; before, a reference cycle in the library could hold both for many
   refreshes. **Every loaded feed has room to refresh:** a feed is accepted only if the loaded
   calendars plus a second copy of the largest stay within the total. Refreshes run one at a time and
   exclude queries, so one copy is enough.
4. **A replaced service is closed**, not only stopped: its calendars are freed before the next service
   loads, and a refresh still in progress loads nothing.
5. **Each parse starts with an empty time zone cache.** icalendar keeps custom time zones by name for
   the whole process, so one feed's definition was used for another feed's events, and a feed with new
   names at every refresh added memory without limit.
6. **The in-memory cache holds at most 10 million characters**, oldest entries out first.
7. **The result of a query has its own limit,** `ICAL_MAX_RESULT_CHARS`, enforced while events are
   collected: occurrences are built one at a time, counted as the JSON that is sent, and reading stops
   at the first that does not fit. FastMCP converts a result to JSON and back twice and keeps it as
   text and as structured data, about 11 copies at the peak, so its memory follows this limit.
   Dropping one of the two forms would change what clients receive. The default is 300,000: the text
   is JSON within JSON, up to twice as long, so at most three times the limit is sent, and the MCP
   client for Python aborts an event of the stream at 1 MiB. **The size is counted in ASCII.** The MCP
   SDK has two encoders. A call by a current client that takes more than 15 seconds is answered with
   an event from `json.dumps`, which writes an emoji as 12 bytes instead of 4, in both forms. Counted in
   UTF-8, such a result was up to six times the limit, and failed only on a busy server.
   **The finished result of every tool is measured too** (`response_limit.py`), in that longest form,
   because the count leaves out warnings and depends on how the SDK writes: over 1,000,000 bytes its
   lists are shortened, and a result without lists becomes an error.
8. **Each load is measured**, as a second line for a kind of value whose weight is wrong: the growth of
   Python's count of allocated blocks and of the peak resident size, against what the cost allows plus
   300,000 blocks and 64 MiB. A feed over them is discarded and keeps its last good calendar. Both
   cover the whole process, hence the margins: no query runs during a load, but responses are encoded.
   This is no bound on memory. The budget counts what calendars need, not what the C library keeps after
   they are freed, and over many refreshes of large calendars that grew to 800 MB without a known
   ceiling (`docs/configuration.md`). It sees one feed at a time, so several feeds can each use the margin,
   and the peak resident size only grows, so what a feed takes below an earlier peak is not seen.
9. **Lost on purpose by writing values again:** any `RANGE` other than `THISANDFUTURE` (RFC 5545
   dropped `THISANDPRIOR`), events without a usable `DTSTART` or `RECURRENCE-ID`, single invalid
   values. All are counted in the warnings. `RANGE=THISANDFUTURE` is a fixed text, so it is written and
   has its own weight. Every query tool reports the state of the feeds it read, also if one is not
   loaded.

## 2027-01-01: Feeds must be read as they were written (2.1.2)

The weights and the limits on time zones hold only if the libraries read each written line as the
filter meant it. Four values broke that: dateutil, which gets each custom time zone as text from
icalendar, splits lines at U+2028 and U+2029 too, so the name of a zone could add a rule that changes
the offset every second (a query never ended); and icalendar makes a broken value, 600 to 1,900 bytes
per unit, of an address with a line break and of an `UNTIL` with second 60. One such value also made
queries fail for all feeds. Owner decision: fix them and fail closed.

1. **What is parsed is compared with what was written** (`feed_check.py`), before the calendar replaces
   the old one. The feed is refused if the library reports an error or a broken value anywhere, if the
   number of any component or property is not the number written, or if a custom time zone that
   dateutil built does not have exactly the observances written: offsets, dates and rules. This looks
   for no known mistake, so the next one refuses a feed instead of costing memory or failing queries.
   It reads private attributes of dateutil's zones; if they change, feeds with custom time zones are
   refused with a message that names python-dateutil, and the tests fail; its major version has an
   upper bound for that reason. It took 0.12 to 0.16 s for a feed that uses the whole limit, against
   0.2 to 0.9 s for its parse. The parse itself is not bounded by it: for that the written lines have
   to be right.
2. **No written line is more than one line for `str.splitlines()`,** the widest definition in use. This
   is checked where lines are written. In texts, U+2028 and U+2029 become ordinary line breaks, which
   are escaped; the other separators are removed.
3. **Names of time zones have an allow-list of character categories** instead of a list of forbidden
   characters. It includes the localized names of Windows.
4. **An address with a line break in it is left out, not repaired:** without the line break it would be
   another address. Line breaks around it are removed.
5. **Second 60 in `UNTIL` becomes 59,** as in every other time. Python has no leap seconds, and the
   rule stays usable.
6. **An event that fails in a query is left out on its own,** with a warning and `truncated`.
7. **A property that may occur once is written once.** `RECURRENCE-ID;RANGE=THISANDFUTURE` was taken
   for a property of its own, so an event could get two recurrence IDs, which hid its whole series.
