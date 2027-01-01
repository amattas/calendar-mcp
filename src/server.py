#!/usr/bin/env python3
"""
Calendar MCP Server
A specialized MCP server for iCalendar feed management and event queries
"""

import json
import logging
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dotenv import dotenv_values
from fastmcp import FastMCP

from ._version import __version__
from .log_redaction import register_secrets, url_secrets
from .services.cache import Cache, describe_database_url

# Import our service modules
from .services.ical import MultiCalendarService
from .services.response_limit import ResponseLimit

# Load environment variables with correct precedence
config: dict[str, str | None] = {}

# Load from project directory if available
for filename in (".env", ".env.local"):
    path = Path(filename)
    if path.exists():
        config.update(dotenv_values(path))

# Also check the script's directory (supports running from elsewhere)
script_dir = Path(__file__).parent
for filename in (".env", ".env.local"):
    path = script_dir / filename
    if path.exists():
        config.update(dotenv_values(path))

# Apply loaded values without overriding existing environment vars
# (dotenv_values maps a bare `KEY` line to None; skip those.)
for key, value in config.items():
    if value is not None:
        os.environ.setdefault(key, value)

# Configure logging
logging.basicConfig(
    level=(
        logging.DEBUG if os.getenv("DEBUG", "false").lower() == "true" else logging.INFO
    ),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# Initialize MCP server
mcp = FastMCP(name="CalendarMCP", version=__version__)
# Also for the tools below, which answer without a calendar service. The service replaces
# it with one that follows its settings.
mcp.add_middleware(ResponseLimit())

# Service instances (will be initialized on first use)
_ical_service: MultiCalendarService | None = None
_ical_service_config: str | None = None  # Track the config used to create the service
_cache_service: Cache | None = None
_cache_initialized = False


# One feed of a delimited config: ``Name=URL`` or a bare URL. A bare URL may hold "="
# itself (``https://host/feed?x=1``), so the name ends before the scheme.
_DELIMITED_FEED = re.compile(
    r"(?:(?P<name>[^=]*)=)?\s*(?P<url>[a-z][a-z0-9+.-]*://.*)", re.IGNORECASE
)


def _parse_delimited_feeds(text: str, delimiter: str) -> list[dict[str, str]]:
    """The feeds of a ``Name=URL;Name=URL`` config."""
    feeds: list[dict[str, str]] = []
    skipped = 0
    for part in filter(None, map(str.strip, text.split(delimiter))):
        match = _DELIMITED_FEED.fullmatch(part)
        if match and "://" not in (match["name"] or ""):
            feeds.append({"name": (match["name"] or "").strip(), "url": match["url"]})
        else:  # perhaps the rest of a URL: a name made from it could expose a token
            skipped += 1
    if skipped:
        logger.warning(
            "Ignored %d part(s) of ICAL_FEED_CONFIGS without a URL. Use the JSON "
            "format for URLs that contain '%s'",
            skipped,
            delimiter,
        )
    return feeds


def get_ical_service() -> MultiCalendarService | None:
    """Get or initialize the iCalendar service"""
    global _ical_service, _ical_service_config

    # Get current configuration
    current_config = os.getenv("ICAL_FEED_CONFIGS", "")

    # Check if configuration has changed or service doesn't exist
    if _ical_service is None or _ical_service_config != current_config:
        # Clean up old service if it exists
        if _ical_service is not None:
            logger.info("Configuration changed, reinitializing calendar service")
            _ical_service.close()  # Before the next one loads its calendars
            _ical_service = None

        # Parse calendar configurations
        feed_configs = []
        configs_str = os.getenv("ICAL_FEED_CONFIGS")
        if not configs_str:
            logger.warning("No iCalendar feeds configured")
            return None

        # Check if this is a Name="[JSON]" format (malformed but common)
        if "=" in configs_str and ('"[' in configs_str or "'[" in configs_str):
            # Extract the JSON part after the equals sign
            try:
                json_part = configs_str.split("=", 1)[1].strip()
                # Remove surrounding quotes if present
                if (json_part.startswith('"') and json_part.endswith('"')) or (
                    json_part.startswith("'") and json_part.endswith("'")
                ):
                    json_part = json_part[1:-1]
                # Try to parse the JSON part
                feed_configs = json.loads(json_part)
                if isinstance(feed_configs, dict):
                    feed_configs = [feed_configs]
                logger.info(f"Parsed {len(feed_configs)} feeds from Name=JSON format")
            except (json.JSONDecodeError, IndexError) as e:
                # Position only: the config holds secret feed URLs.
                logger.error("Failed to parse Name=JSON format (%s)", _json_error(e))
                # Continue to fallback methods below

        # If not parsed yet, try standard JSON format
        if not feed_configs:
            # First, try to clean up Azure's escaped JSON
            cleaned_str = configs_str

            # Handle Azure's common escaping patterns
            if configs_str.startswith('"') and configs_str.endswith('"'):
                # Remove outer quotes that Azure might add
                cleaned_str = configs_str[1:-1]

            # Replace escaped quotes
            if "\\" in cleaned_str:
                cleaned_str = cleaned_str.replace('\\"', '"').replace("\\\\", "\\")

            try:
                feed_configs = json.loads(cleaned_str)
                if isinstance(feed_configs, dict):
                    # Allow single dict
                    feed_configs = [feed_configs]
                logger.info(f"Parsed {len(feed_configs)} feeds from JSON config")
            except json.JSONDecodeError as e:
                # Only fall back to delimiter format if it's clearly not JSON
                # Check if it looks like JSON array/object
                if configs_str.strip().startswith(
                    "["
                ) or configs_str.strip().startswith("{"):
                    # Never the config string: it holds secret feed URLs.
                    logger.error(
                        "Failed to parse ICAL_FEED_CONFIGS JSON (%s)", _json_error(e)
                    )
                    return None

                # Fall back to delimiter separated format only for simple formats
                delimiter = ";" if ";" in configs_str else ","
                # Only split if we don't see JSON structures
                if '"url"' not in configs_str and '"name"' not in configs_str:
                    feed_configs = _parse_delimited_feeds(configs_str, delimiter)
                    if feed_configs:
                        logger.info(
                            f"Parsed {len(feed_configs)} feeds from delimited config"
                        )
                else:
                    logger.error(
                        "Config appears to be malformed JSON, not attempting delimiter split"
                    )
                    return None

        if not feed_configs:
            logger.warning("No iCalendar feeds configured")
            return None

        refresh_interval = int(os.getenv("REFRESH_INTERVAL", "60"))
        try:
            # Get cache service if available
            cache = get_cache_service()
            _ical_service = MultiCalendarService(
                feed_configs=feed_configs,
                refresh_interval_minutes=refresh_interval,
                mcp=mcp,  # Pass MCP instance to service
                cache=cache,  # Pass cache instance to service
            )
            _ical_service_config = current_config  # Save the config that was used
            logger.info(
                f"Initialized iCalendar service with {len(feed_configs)} feeds"
                + (" with caching" if cache else "")
            )
        except Exception as e:
            # Type only: the exception text can carry a feed URL.
            logger.error(
                "Failed to initialize iCalendar service (%s)", type(e).__name__
            )
            return None

    return _ical_service


def get_cache_service() -> Cache | None:
    """Get or initialize the cache service (None when no cache is configured)"""
    global _cache_service, _cache_initialized

    if _cache_service is None and not _cache_initialized:
        _cache_initialized = True
        # The database password (and URL) never reach the logs, whoever logs them.
        register_secrets(*url_secrets(os.getenv("DATABASE_URL")))
        try:
            _cache_service = Cache.from_env()
        except Exception as e:
            logger.error(f"Failed to initialize cache: {type(e).__name__}")
            _cache_service = None
        if _cache_service is None:
            logger.info("Cache disabled (set DATABASE_URL or CACHE_BACKEND=memory)")
        else:
            logger.info("Cache enabled")

    return _cache_service


def get_current_datetime() -> dict[str, Any]:
    """Get the current date and time in the configured timezone"""
    # Get timezone from environment variable, default to UTC
    timezone_str = os.getenv("TIMEZONE", "UTC")

    try:
        tz = ZoneInfo(timezone_str)
    except Exception as e:
        logger.warning(f"Invalid timezone '{timezone_str}': {e}. Falling back to UTC.")
        tz = ZoneInfo("UTC")
        timezone_str = "UTC"

    # Get current datetime in the configured timezone
    now = datetime.now(tz)

    return {
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "datetime": now.isoformat(),
        "timezone": timezone_str,
        "utc_offset": now.strftime("%z"),
        "timezone_abbr": now.strftime("%Z"),
        "day_of_week": now.strftime("%A"),
        "timestamp": int(now.timestamp()),
    }


# Register additional server-level tools
@mcp.tool(
    name="get_current_datetime",
    description="""Get the current date and time in the configured timezone.

## Returns
• Current date (YYYY-MM-DD format)
• Current time (HH:MM:SS format)
• Current datetime (ISO 8601 format)
• Configured timezone name
• UTC offset

## Use Cases
• Reference current date/time for calendar queries
• Understand timezone context for events
• Schedule relative to current time

## Related Tools
• Use `get_events_today` for today's calendar events
• Use `get_upcoming_events` for future events

⚠️ **Note**: The timezone is configured via the TIMEZONE environment variable (default: UTC)""",
    title="Current Date & Time",
    annotations={"title": "Current Date & Time"},
)
def get_current_datetime_tool() -> dict[str, Any]:
    """MCP tool wrapper for get_current_datetime."""
    return get_current_datetime()


@mcp.tool(
    name="get_server_status",
    description="""Get the current status of the calendar service.

## Returns
• Service status for iCalendar integration
• Active feeds and refresh interval
• Overall server version

## Use Cases
• Health check
• Service monitoring
• Troubleshooting connections

## Related Tools
• Use `get_server_config` for configuration details""",
    title="Server Status",
    annotations={"title": "Server Status"},
)
def get_server_status() -> dict[str, Any]:
    """Get the status of the calendar service"""
    status: dict[str, Any] = {
        "server": "CalendarMCP",
        "version": __version__,
        "services": {},
    }

    # Check iCalendar service
    ical_service = get_ical_service()
    if ical_service:
        info = ical_service.get_calendar_info()
        status["services"]["icalendar"] = {
            "status": "active",
            "feeds": info.get("total_feeds", 0),
            "refresh_interval": info.get("refresh_interval_minutes", 60),
        }
    else:
        status["services"]["icalendar"] = {"status": "not_configured"}

    return status


@mcp.tool(
    name="get_server_config",
    description="""Get the current server configuration (non-sensitive values only).

## Returns
• Debug mode status
• Refresh interval settings
• Service configuration status

## Use Cases
• Check configuration
• Verify settings
• Debug issues

## Related Tools
• Use `get_server_status` for service health

⚠️ **Note**: Sensitive values like API keys are not exposed""",
    title="Server Configuration",
    annotations={"title": "Server Configuration"},
)
def get_server_config() -> dict[str, Any]:
    """Get the current server configuration (non-sensitive)"""
    return {
        "debug_mode": os.getenv("DEBUG", "false").lower() == "true",
        "refresh_interval": int(os.getenv("REFRESH_INTERVAL", "60")),
        "ical_feeds_configured": bool(os.getenv("ICAL_FEED_CONFIGS")),
    }


# ==================== Cache Management Tools ====================


@mcp.tool(
    name="get_cache_stats",
    description="""Get cache statistics and performance metrics for this server process.

## Returns
• Hit/miss rates
• Average response times
• Error counts (cache errors never fail a request; they count as misses)
• Total requests
• Uptime

## Use Cases
• Monitor cache performance
• Debug caching issues
• Tune CACHE_TTL_* settings

## Related Tools
• Use `clear_cache` to clear cache entries
• Use `get_cache_info` for cache backend and storage details""",
    title="Cache Statistics",
    annotations={"title": "Cache Statistics"},
)
def get_cache_stats() -> dict[str, Any]:
    """Get cache statistics"""
    cache = get_cache_service()
    if not cache:
        return {"error": "Cache service not available"}

    stats = cache.get_stats()
    return stats.to_dict()


@mcp.tool(
    name="clear_cache",
    description="""Clear cache entries by key pattern, or all cached data.

## Parameters
• pattern: Glob matched against cache keys: `*` matches any run of characters,
  `?` one character (e.g., "ical:*", "ical:events:*"). If not provided, clears ALL entries.

## Returns
• connected: False while the cache backs off after a database error (nothing was
  cleared; keys_deleted is 0)

## Use Cases
• Clear stale data
• Force refresh of cached calendar data
• Debug caching issues

## Related Tools
• Use `get_cache_stats` to view cache metrics
• Use `get_cache_info` for cache backend and storage details

⚠️ **Warning**: Clearing all cache may impact performance temporarily""",
    title="Clear Cache",
    annotations={"title": "Clear Cache"},
)
def clear_cache(pattern: str | None = None) -> dict[str, Any]:
    """Clear cache entries"""
    cache = get_cache_service()
    if not cache:
        return {"error": "Cache service not available"}

    if pattern:
        # Clear by pattern
        deleted = cache.delete_pattern(pattern)
        return {
            "status": "success",
            "pattern": pattern,
            "keys_deleted": deleted,
            "connected": cache.is_connected(),
        }
    else:
        # Clear all cache
        if cache.flush_all():
            return {
                "status": "success",
                "message": "All cache cleared",
                "connected": cache.is_connected(),
            }
        else:
            return {
                "status": "error",
                "message": "Failed to clear cache",
                "connected": cache.is_connected(),
            }


@mcp.tool(
    name="get_cache_info",
    description="""Get cache backend health and storage information.

## Returns
• connected: False while the cache backs off after a database error
• backend: "postgres" or "memory"
• database: PostgreSQL host and database name (no credentials)
• server_version: PostgreSQL version string
• entries: Number of stored entries (including expired ones not yet swept)
• table_bytes: Size of the cache table on disk

## Use Cases
• Monitor cache health
• Check which database the cache uses
• Check cache size

## Related Tools
• Use `get_cache_stats` for performance metrics
• Use `clear_cache` to clear cache entries""",
    title="Cache Information",
    annotations={"title": "Cache Information"},
)
def get_cache_info() -> dict[str, Any]:
    """Get cache backend information"""
    cache = get_cache_service()
    if not cache:
        return {"error": "Cache service not available"}

    info = cache.info()
    database_url = os.getenv("DATABASE_URL")
    database = (
        describe_database_url(database_url)
        if info.get("backend") == "postgres" and database_url
        else None
    )
    return {
        "connected": cache.is_connected(),
        "backend": info.get("backend"),
        "database": database,
        "server_version": info.get("server_version"),
        "entries": info.get("entries"),
        "table_bytes": info.get("table_bytes"),
    }


@mcp.tool(
    name="reset_cache_stats",
    description="""Reset cache performance statistics.

## Use Cases
• Start fresh monitoring period
• Clear old statistics
• Begin new performance measurement

## Related Tools
• Use `get_cache_stats` to view current statistics""",
    title="Reset Cache Statistics",
    annotations={"title": "Reset Cache Statistics"},
)
def reset_cache_stats() -> dict[str, Any]:
    """Reset cache statistics"""
    cache = get_cache_service()
    if not cache:
        return {"error": "Cache service not available"}

    cache.reset_stats()
    return {"status": "success", "message": "Cache statistics reset"}


# Initialize services on startup
def initialize_services() -> None:
    """Initialize all configured services"""
    logger.info("Initializing calendar service...")

    # Initialize iCalendar service
    ical = get_ical_service()
    if ical:
        logger.info("✓ iCalendar service initialized")


def _json_error(exc: Exception) -> str:
    """Where a JSON config failed to parse, without echoing any of its content."""
    if isinstance(exc, json.JSONDecodeError):
        return f"{exc.msg} at line {exc.lineno} column {exc.colno}"
    return type(exc).__name__


def main() -> None:
    """Run the MCP server over stdio (``python -m src.server``)."""
    logger.info("Starting CalendarMCP server...")

    # Initialize services
    initialize_services()

    # Check configuration
    if not os.getenv("ICAL_FEED_CONFIGS"):
        logger.warning(
            "No iCalendar feeds configured. Set ICAL_FEED_CONFIGS in .env.local or .env"
        )

    # stdio, explicitly: with no transport FastMCP reads FASTMCP_TRANSPORT (which a
    # .env file loaded above can set) and would serve unauthenticated HTTP. HTTP
    # goes through src.server_remote, which applies the key and bind checks.
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
