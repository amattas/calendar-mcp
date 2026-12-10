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
