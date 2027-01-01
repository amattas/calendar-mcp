# MCP Tools

The Calendar MCP server exposes a set of MCP tools for working with calendar data and cache management.

High-level categories include:

- **Calendar queries** – Get events for today, upcoming events, and date/range-based queries
- **Service status** – Inspect server and calendar service status
- **Configuration** – View non-sensitive configuration values
- **Cache management** – Inspect and manage the optional PostgreSQL (or in-memory) cache

Refer to:

- `src/server.py` for server-level tools such as:
  - `get_current_datetime`
  - `get_server_status`
  - `get_server_config`
  - `get_cache_stats`
  - `clear_cache`
  - `get_cache_info` – returns `connected`, `backend` (`postgres` or `memory`), `database`
    (PostgreSQL host and database name, never credentials), `server_version`, `entries` and
    `table_bytes`
  - `reset_cache_stats`
- `src/services/ical.py` for calendar-specific operations implemented by `MultiCalendarService`

Feed URLs hold a secret token, so tools return only their scheme and host (`feed_url`, `url`,
`source_feed`); filter by feed name or ID. Errors give the HTTP status or the kind of failure, never
the URL. A result that is cut by a limit, or that reads a feed which did not load, did not refresh or
had something left out, carries `truncated` and `warnings`, see [Limits](configuration.md#limits).

For detailed design notes intended for AI agents and contributors, see `AGENTS.md` in the repository root.
