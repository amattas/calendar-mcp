<p align="center">
  <img src="docs/logo.svg" width="120" alt="Calendar MCP logo">
</p>

# Calendar MCP Server

A Model Context Protocol (MCP) server for iCalendar feed management and event queries. This server enables Claude Desktop and other MCP clients to interact with multiple calendar feeds for event tracking, conflict detection, and schedule management.

## Features

- **Multi-Calendar Support**: Monitor multiple iCalendar feeds (.ics URLs)
- **Smart Event Queries**: Search events by date, range, or keywords
- **Conflict Detection**: Advanced conflict analysis with severity levels
- **Dynamic Feed Management**: Add/remove calendar feeds on the fly
- **Automatic Refresh**: Configurable refresh intervals for feed updates
- **Timezone Support**: Proper timezone normalization and handling
- **Caching**: Optional PostgreSQL-backed (or in-memory) response cache
- **HTTP API**: Remote access via HTTP with path-secret authentication

## Quick Start

### Docker Deployment

For production HTTP access:

```bash
# 1. Configure environment
cp .env.example .env.local
# Edit .env.local: set ICAL_FEED_CONFIGS and MCP_API_KEY

# 2. Run with Docker Compose
docker-compose up --build

# 3. Calculate your endpoint URLs (MCP_API_KEY and MD5_SALT in the environment)
python scripts/verify_auth.py --domain localhost:8080 --no-https

# 4. Access endpoints
# Health (public): http://localhost:8080/app/health
# MCP: http://localhost:8080/app/{API_KEY}/{API_KEY_HASH}/mcp
```

## Configuration

### Environment Variables

**Required:**
- `ICAL_FEED_CONFIGS` - JSON array of calendar feeds

**Optional:**
- `TIMEZONE` - IANA timezone name (default: `UTC`)
- `REFRESH_INTERVAL` - Minutes between refreshes (default: `60`)
- `DEBUG` - Enable debug logging (default: `false`)

**Limits (Optional):** positive integers; what a feed or a query may cost, see [Limits](docs/configuration.md#limits)
- `ICAL_MAX_FEED_BYTES` - Largest feed accepted, decompressed (default: `10485760`, 10 MiB)
- `ICAL_MAX_FEED_EVENTS` - Most events accepted in one feed (default: `50000`)
- `ICAL_MAX_FEED_COST` - Largest memory cost accepted for one feed (default: `250000`; how to read a cost: [docs/configuration.md](docs/configuration.md))
- `ICAL_MAX_TOTAL_COST` - Largest memory cost of all loaded calendars plus a second copy of the largest, for its refresh (default: `600000`)
- `ICAL_FETCH_TIMEOUT_SECONDS` - Total time for one feed download (default: `90`)
- `ICAL_MAX_QUERY_DAYS` - Longest date range of one query (default: `366`)
- `ICAL_MAX_OCCURRENCES_PER_EVENT` - Occurrences returned per recurring event and query (default: `2000`)
- `ICAL_MAX_OCCURRENCES_PER_FEED` - Events returned per feed and query (default: `10000`)
- `ICAL_MAX_RESULT_CHARS` - Size of the events in one result, in bytes of JSON with all but ASCII escaped (default: `300000`)

**HTTP Mode:**
- `MCP_API_KEY` - API key for path authentication; required unless `HOST` is a loopback address (see [Authentication](#authentication))
- `MD5_SALT` - Salt prepended to the key before SHA-256 hashing (optional, recommended; the name is historical, no MD5 is involved)
- `HOST` - Bind address (default: `0.0.0.0`)
- `PORT` - Listen port (default: `8080`)

**Cache (Optional):**
- `DATABASE_URL` - PostgreSQL URL for the response cache (e.g. `postgresql://user:pw@host:5432/calendar_mcp?sslmode=require`). Unset: no cache
- `CACHE_BACKEND` - Set to `memory` for a process-local cache (local development); takes precedence over `DATABASE_URL`
- `CACHE_TTL_<NAME>` - Override a cache TTL in seconds (`CALENDAR_EVENTS`, default `900`; `CALENDAR_INFO`, default `1800`); see `docs/configuration.md`

### Calendar Feed Format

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

### Getting Calendar Feed URLs

**Google Calendar:**
1. Open Google Calendar settings
2. Select the calendar → "Integrate calendar"
3. Copy "Secret address in iCal format"

**Outlook Calendar:**
1. Calendar settings → "Shared calendars"
2. Publish a calendar
3. Copy the ICS link

**Apple Calendar:**
1. Right-click calendar → "Share Calendar"
2. Make public and copy URL (change `webcal://` to `https://`)

## Deployment

### Docker with HTTP API

```bash
docker-compose up --build
```

**Entry point:** `python -m src.server_remote`
**Port:** 8080
**Authentication:** Path secret (API key + SHA-256 hash derived from it)

## Authentication

The server uses **path-secret authentication**: the MCP endpoint path contains the API key and a SHA-256 hash derived from it. The hash is not a second factor; anyone who has the key and the salt can compute it, so the URL as a whole is the secret:

```
https://your-domain.com/app/<MCP_API_KEY>/<API_KEY_HASH>/mcp
```

The hash is the hex SHA-256 of `MD5_SALT` followed by the key (`SHA-256(MD5_SALT + MCP_API_KEY)`), or of the key alone when no salt is set. `MD5_SALT` is a historical name; no MD5 is involved.

Only `python -m src.server_remote` (the Docker image's command) applies the key, hash and bind checks. `python -m src.server` serves stdio only, whatever `FASTMCP_TRANSPORT` says. Serving `src.server:mcp` over HTTP any other way (for example `uvicorn --factory src.server:mcp.http_app`) bypasses every check and is unauthenticated; do not deploy it.

**Key format:** ASCII letters, digits, `-` and `_` only, with at least one letter or digit; anything else (including non-ASCII letters or a trailing newline) stops the server at startup, and the error never repeats the key. A key under 8 characters is accepted with a warning but is not redacted from logs (masking so short a string would mangle ordinary log text). Use at least 32 random characters, e.g. `openssl rand -hex 32` (`openssl rand -base64` output is rejected: it contains `+`, `/` and `=`).

**No key:** with `MCP_API_KEY` unset or empty the server is unauthenticated at `/mcp` and starts only if `HOST` is a loopback address (`localhost`, `127.0.0.0/8`, `::1`; surrounding whitespace, case and one pair of enclosing brackets are ignored, so `LOCALHOST`, `[::1]` and `[localhost]` work; a `HOST` that is empty or only whitespace counts as unset, i.e. the default `0.0.0.0`); it then answers every request, `/app/health` and 404s included, with 421 if its `Host` header (port aside) is not `127.0.0.1`, `localhost`, `::1` or the bound address, and 403 if it has an `Origin` header that is neither a loopback origin nor the request's own origin (DNS-rebinding protection; FastMCP's `HostOriginGuardMiddleware` in strict mode around the whole app). Any other `HOST`, including the default `0.0.0.0`, makes it exit with status 1 and a message saying to set `MCP_API_KEY` or `HOST=127.0.0.1`. So do IPv4-mapped addresses (`::ffff:127.0.0.1`), zone-scoped ones (`::1%lo0`), doubled brackets (`[[::1]]`), shorthand such as `127.1`, and a `HOST`/`PORT` that cannot be bound (for example a 127.x address the OS has not configured, a port in use on any address the name resolves to, or an invalid host name).

### Generating Endpoint URLs

**Python script (recommended):**
```bash
# MCP_API_KEY and MD5_SALT exported from your secret manager, never as arguments
python scripts/verify_auth.py --domain your-domain.com
```

`--api-key`/`--md5-salt` still work but put the secrets in `ps` output and shell history.

**POSIX shell wrapper** (reads the same variables; prints only the URL, which is the secret):
```bash
scripts/get_mcp_url.sh your-domain.com
scripts/get_mcp_url.sh --no-https localhost:8080
```

**Shell:**
```bash
printf '%s' "$MD5_SALT$MCP_API_KEY" | shasum -a 256   # first field is <API_KEY_HASH>
```

Use `printf '%s'`, not `echo`, so no newline is hashed (`sha256sum` works in place of `shasum -a 256`).

### Security Features

**Anti-Brute-Force Protection:**
- Invalid authentication paths trigger a 30-second delay before returning 404
- This makes brute-force attacks impractical (e.g., testing 1000 keys would take 8+ hours)
- Health check endpoint (`/app/health`) is exempt from delays
- Failed attempts are logged with source IP for monitoring (never the attempted path)
- No redirects: a trailing slash gets a 404, never a `Location` header that would repeat the path

**Log redaction:** the key and hash, calendar feed URLs (and their long path and query tokens) and the `DATABASE_URL` password are replaced with `[REDACTED]` in the message, arguments, traceback and stack info of every record created through Python `logging` in the process, FastMCP's and uvicorn's loggers included. Not covered: `extra` fields, text printed without `logging`, partial or split values, and secrets under 8 characters (URL tokens under 16). The feed services log only `scheme://host` of a feed URL. The startup log prints the endpoint as `/app/[REDACTED]/[REDACTED]/mcp`.

**Best Practices:**
- Use strong API keys (32+ characters, generated with `openssl rand -hex 32`)
- Configure `MD5_SALT` for additional security layer
- Monitor logs for repeated failed authentication attempts
- Consider IP-based rate limiting at your reverse proxy
- Always use HTTPS in production to prevent credential interception

### Available Endpoints

- **Health** (`/app/health`): Health check (public, no auth required); returns `{"status": "healthy", "server": "CalendarMCP", "version": ...}` and never initializes the services
- **MCP** (`/app/<MCP_API_KEY>/<API_KEY_HASH>/mcp`): MCP protocol endpoint (authenticated)

### Security Benefits

1. **Path secret**: The key and its salted hash must both be in the path; with a salt, the key alone does not give the URL
2. **Hash Not Stored**: Hash calculated at runtime
3. **Tarpit**: Wrong guesses under `/app/` wait 30 seconds before the 404
4. **No Token Exchange**: Stateless authentication

## Available MCP Tools

### Event Queries
- `get_events_today` - Get all events for today
- `get_tomorrow_events` - Get tomorrow's events
- `get_week_events` - Get this week's events
- `get_month_events` - Get this month's events
- `get_upcoming_events` - Get upcoming events (next 7 days)
- `get_events_on_date` - Get events for a specific date
- `get_events_between_dates` - Get events within a date range
- `get_events_after_date` - Get events after a specific date
- `search_calendar_events` - Search events by keyword

### Conflict Detection
- `get_calendar_conflicts` - Detect scheduling conflicts across calendars

### Feed Management
- `refresh_calendar_feeds` - Manually refresh all feeds
- `get_calendar_info` - Get information about configured feeds
- `get_calendar_feeds` - List all configured feeds

> **Note:** Calendar feeds are configured via the `ICAL_FEED_CONFIGS` environment variable. To add or remove feeds, update the configuration and restart the server.

> **Feed URLs are never returned.** They hold a secret token, so `feed_url`, `url` and `source_feed` carry only the scheme and host (`https://calendar.google.com`). Use the feed name or ID to tell feeds apart and to filter. A feed configured without a name is called `<host>-<feed ID>`.

> **Incomplete results are marked.** When a [limit](docs/configuration.md#limits) cuts a result, or a feed holds a recurrence rule that is refused as invalid or too expensive, it carries `"truncated": true` and `warnings` saying what is missing. Texts over 8,192 characters end with `... [truncated]`.

### Server Management
- `get_current_datetime` - Get current date/time in configured timezone
- `get_server_status` - Check server health
- `get_server_config` - View server configuration

### Cache Management (if a cache is configured)
- `get_cache_stats` - View cache performance metrics
- `get_cache_info` - View cache backend, database and size
- `clear_cache` - Clear cached data
- `reset_cache_stats` - Reset cache statistics

## Security

### Best Practices

**1. Generate Strong API Keys:**
```bash
openssl rand -hex 32  # 64 characters, all valid in the URL path
```

**2. Use HTTPS in Production:**
- Configure TLS/SSL certificates
- Enable SSL redirect in ingress
- Use cert-manager for automatic renewal

**3. Secure Storage:**
- ✅ Store in environment variables or Docker secrets
- ✅ Use external secret management (Vault, AWS Secrets Manager)
- ✅ Encrypt secrets at rest
- ❌ Never commit to version control
- ❌ Never log API keys

**4. Network Security:**
- Use firewall rules to restrict access
- Consider reverse proxy with additional authentication
- Enable HTTPS with valid SSL certificates

**5. Rate Limiting:**
- Configure rate limiting at reverse proxy level
- Use tools like nginx rate limiting or fail2ban

### Security Headers

The server automatically adds security headers:
- `X-Content-Type-Options: nosniff`
- `X-Frame-Options: DENY`
- `X-XSS-Protection: 1; mode=block`
- `Referrer-Policy: no-referrer`
- `Cache-Control: no-store, no-cache, must-revalidate, private`
- `Content-Security-Policy: default-src 'none'`

Access logs are disabled and the remaining logs are redacted as described under Log redaction above.

### Key Rotation

If API key is compromised:

```bash
# 1. Generate new key and salt
NEW_KEY=$(openssl rand -hex 32)
NEW_SALT=$(openssl rand -hex 32)

# 2. Update .env.local file
echo "MCP_API_KEY=$NEW_KEY" >> .env.local
echo "MD5_SALT=$NEW_SALT" >> .env.local

# 3. Restart the Docker container
docker-compose down
docker-compose up -d

# 4. Get new endpoint URLs
MCP_API_KEY="$NEW_KEY" MD5_SALT="$NEW_SALT" python scripts/verify_auth.py --domain your-domain.com

# 5. Update MCP clients with new URLs
```

## Production Checklist

- [ ] Strong MCP_API_KEY generated (32+ bytes)
- [ ] MD5_SALT configured for enhanced security
- [ ] HTTPS/TLS configured with valid certificates
- [ ] SSL redirect enabled at reverse proxy
- [ ] Certificate auto-renewal configured
- [ ] Firewall rules configured
- [ ] Rate limiting configured at reverse proxy
- [ ] Environment variables secured
- [ ] Monitoring and alerting configured
- [ ] Key rotation schedule established
- [ ] Backup and recovery tested
- [ ] Security scanning enabled
- [ ] Access logs reviewed regularly

## Testing

### Running the tests

```bash
pip install -e ".[dev]"
pytest -q
```

The PostgreSQL cache tests run only when `TEST_DATABASE_URL` points at a scratch database
(the tests delete every cache entry in it):

```bash
docker run -d --rm --name pgtest -e POSTGRES_PASSWORD=pw -p 55432:5432 postgres:18
TEST_DATABASE_URL=postgresql://postgres:pw@localhost:55432/postgres pytest -q
docker stop pgtest
```

### Test with Claude Desktop

> "What's the status of my calendar server?"
> "What events do I have today?"
> "Show me my schedule for next week"
> "Do I have any scheduling conflicts this month?"

### Test HTTP Endpoints

```bash
# Calculate endpoint URLs (MCP_API_KEY and MD5_SALT exported in the environment)
python scripts/verify_auth.py --domain localhost:8080 --no-https

# Test health check (public endpoint)
curl http://localhost:8080/app/health
```

## Troubleshooting

### "No iCalendar feeds configured"
Ensure `ICAL_FEED_CONFIGS` is set correctly with valid JSON.

### Feed Not Updating
- Check feed URL is publicly accessible
- Verify URL returns valid iCalendar data
- Try manual refresh: `refresh_calendar_feeds` tool
- Check `REFRESH_INTERVAL` setting

### Timezone Issues
- Ensure calendar feeds include timezone information
- Server normalizes timezones to UTC
- Set `TIMEZONE` environment variable

### JSON Parse Error
- Validate JSON format in `ICAL_FEED_CONFIGS`
- Use single quotes around JSON in environment variables
- Escape double quotes properly

### Container Won't Start
```bash
# Check container logs
docker logs calendar-mcp

# Common causes:
# - Missing ICAL_FEED_CONFIGS
# - Invalid JSON in ICAL_FEED_CONFIGS
# - Missing MCP_API_KEY with a non-loopback HOST ("Refusing to start", exit 1)
# - MCP_API_KEY with characters outside A-Z a-z 0-9 - _
```

## Architecture

```
MCP Client
     ↓ (HTTP)
Docker Container
     ↓
MCP Server (FastMCP)
     └─ src/server_remote.py (HTTP API, `python -m src.server_remote`)
          ↓
Calendar Service (services/ical.py)
     ├─ Feed Parser (icalendar)
     ├─ Recurring Events (recurring-ical-events)
     └─ Auto-Refresh Timer
          ↓
     Optional Cache (services/cache.py: PostgreSQL or in-memory)
          ↓
iCalendar Feed URLs
```

## Performance

- **Automatic Caching**: Parsed events cached to reduce processing
- **Background Refresh**: Feeds refresh without blocking
- **Shared Cache**: Optional PostgreSQL cache shared by every replica; cache errors never fail a request (30 s backoff, then retry)
- **Efficient Parsing**: Only parses when feeds change

## Development

See [AGENTS.md](AGENTS.md) for detailed development documentation including:
- Architecture details
- Service patterns
- Testing guide
- Adding new features
- Common gotchas

## License

Released under the Apache License 2.0; see [LICENSE](LICENSE).

## Support

- **Issues**: Open a GitHub issue
- **Security**: Report vulnerabilities privately
- **iCalendar Spec**: https://icalendar.org/
