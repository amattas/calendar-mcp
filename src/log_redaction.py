"""Process-wide redaction of registered secrets from log records.

Secrets (the MCP API key and its path hash, calendar feed URLs and their tokens, the
cache database password) are registered with ``register_secrets()``. From the first
registration on, every record a ``logging.Logger`` creates in this process is
redacted as it is created, whichever logger or handler later emits it.

Coverage, stated precisely: the message, its arguments, exception text and stack
info of records created through ``logging``. Not covered: ``extra`` fields (set after
the record factory runs), text written to stdout/stderr without ``logging``, and
partial values (a secret split across a word boundary or truncated is not matched;
uvicorn's request lines are the exception, see ``_REQUEST_LINE_TARGET``).

Records of the HTTP client libraries (``_HTTP_CLIENT_LOGGERS``) are different: they
quote request URLs, whose tokens may be too short to register or may come from a
redirect. Their text arguments are never printed, whatever is registered.

Values shorter than ``MIN_REDACTED_LENGTH`` are never registered: masking a short
string everywhere would mangle every log line that happens to contain it.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
from collections.abc import Mapping
from typing import Any

# 8 characters: long enough that ordinary words and numbers in log lines are not
# masked by accident, short enough to cover realistic passwords. A key shorter than
# this is rejected as weak by the server's warning anyway.
MIN_REDACTED_LENGTH = 8
# URL path segments and query values are registered only from this length: tokens
# in calendar URLs are long, while short parts ("ical", "basic.ics", "en") are not
# secret and would mask ordinary words.
MIN_URL_TOKEN_LENGTH = 16

HEALTH_PATH = "/app/health"
_REDACTED = "[REDACTED]"
_DROPPED = "[log record dropped: redaction failed]"
# The only request target uvicorn's loggers may print, compared byte for byte with
# the raw target (no query, no suffix, no encoding).
_PUBLIC_TARGETS = frozenset({HEALTH_PATH})
# uvicorn's (0.54-0.56) request-line formats -> index of the request-target argument:
# the access line (h11/httptools) and the websocket lines on uvicorn.error.
_REQUEST_LINE_TARGET = {
    '%s - "%s %s HTTP/%s" %d': 2,
    '%s - "WebSocket %s" [accepted]': 1,
    '%s - "WebSocket %s" 403': 1,
    '%s - "WebSocket %s" %d': 1,
}
# The libraries that fetch feeds: no URL, path or header they log may be printed.
_HTTP_CLIENT_LOGGERS = re.compile(r"(urllib3|requests)(\.|$)")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://\S+", re.IGNORECASE)
# An ASGI scope (logged by uvicorn.asgi at trace level): its path keys follow the
# allowlist, its query string, root path and headers are always replaced.
_ASGI_SCOPE_TYPES = ("http", "websocket")
_SCOPE_PATH_KEYS = frozenset({"path", "raw_path"})
_SCOPE_HIDDEN_KEYS = frozenset({"query_string", "root_path", "headers"})
_MAX_DECODES = 3
_MAX_DEPTH = 4
_CONTAINER_TYPES = (list, tuple, set, frozenset)


def _escaped_forms(secret: str) -> set[str]:
    """The secret, and how repr() and JSON print it inside a larger rendering.

    repr() escapes "'" only when the whole string also holds '"', so a secret
    without '"' has two repr spellings: as repr(secret) prints it, and as it
    prints inside a string that holds '"' (the second form below).
    """
    return {
        secret,
        repr(secret)[1:-1],
        repr('"' + secret)[2:-1],
        repr(secret.encode("utf-8", "replace"))[2:-1],
        json.dumps(secret)[1:-1],
    }


def _safe_str(value: object) -> str:
    """str(value), or a placeholder naming its type when __str__ raises."""
    try:
        return str(value)
    except Exception:
        return f"<unprintable {type(value).__name__}>"


def _is_public_target(value: object) -> bool:
    if isinstance(value, bytes):
        return value.decode("latin-1") in _PUBLIC_TARGETS
    return isinstance(value, str) and value in _PUBLIC_TARGETS


def _redacted_like(value: object) -> object:
    return b"[REDACTED]" if isinstance(value, bytes) else _REDACTED


def _is_asgi_scope(mapping: Mapping[Any, object]) -> bool:
    kind = mapping.get("type")
    return isinstance(kind, str) and kind in _ASGI_SCOPE_TYPES and "path" in mapping


def _hide_client_arguments(record: logging.LogRecord) -> None:
    """Keep what an HTTP client library says and its numbers; drop all it quotes."""
    args = record.args if isinstance(record.args, tuple) else (record.args,)
    hidden = tuple(a if isinstance(a, int | float) else _REDACTED for a in args)
    try:
        message = record.msg % hidden if record.args else record.msg
    except TypeError, ValueError:
        message = _DROPPED
    record.msg, record.args = _URL.sub(_REDACTED, message), ()
    # Exceptions quote URLs, and header errors quote what the server sent.
    record.exc_info = record.exc_text = record.stack_info = None


class _SecretRedactingFilter(logging.Filter):
    """Masks the registered secrets in a record; total over argument types.

    Free text (messages, arguments of any type by their rendered string, exception
    text, stack info) has the exact secrets masked, case-insensitively and after up
    to three percent-decodes. If one survives in the formatted message (split across
    arguments, or produced by a ``%r`` repr) the record is flattened to its masked
    message.

    Request targets are allowlisted, not matched: in uvicorn's request lines and in a
    logged ASGI scope the target is printed only if it is exactly ``/app/health``, so
    a near-miss guess at the key (truncated, re-cased, encoded) never reaches the
    logs either. Other mappings are masked by content, never by key name.
    """

    def __init__(self) -> None:
        super().__init__()
        self._secrets: set[str] = set()
        self._pattern = re.compile(r"(?!)")  # matches nothing until add()

    def add(self, *values: str) -> list[str]:
        """Register values of at least MIN_REDACTED_LENGTH; returns those skipped."""
        skipped = [v for v in values if v and len(v) < MIN_REDACTED_LENGTH]
        for value in values:
            if value and len(value) >= MIN_REDACTED_LENGTH:
                # Also as repr() and JSON escape it: a container renders its items
                # with repr(), so a quote or backslash in a secret is escaped there.
                self._secrets.update(_escaped_forms(value))
        if self._secrets:
            alternatives = sorted(self._secrets, key=len, reverse=True)
            self._pattern = re.compile(
                "|".join(re.escape(value) for value in alternatives), re.IGNORECASE
            )
        return skipped

    def _leaks(self, text: str) -> bool:
        for _ in range(_MAX_DECODES + 1):
            if self._pattern.search(text):
                return True
            decoded = urllib.parse.unquote(text)
            if decoded == text:
                return False
            text = decoded
        return False

    def _mask(self, text: str) -> str:
        masked = self._pattern.sub(_REDACTED, text)
        for _ in range(_MAX_DECODES):  # only an encoded secret is left: decode it
            if not self._leaks(masked):
                break
            masked = self._pattern.sub(_REDACTED, urllib.parse.unquote(masked))
        return masked

    def _redact_mapping(
        self, mapping: Mapping[Any, object], depth: int
    ) -> dict[Any, object]:
        scope = _is_asgi_scope(mapping)
        redacted: dict[Any, object] = {}
        for key, item in mapping.items():
            if not scope:
                redacted[self._redact_arg(key, depth + 1)] = self._redact_arg(
                    item, depth + 1
                )
            elif key in _SCOPE_PATH_KEYS:
                redacted[key] = (
                    item if _is_public_target(item) else _redacted_like(item)
                )
            elif key in _SCOPE_HIDDEN_KEYS:
                redacted[key] = _redacted_like(item)
            else:
                redacted[key] = self._redact_arg(item, depth + 1)
        return redacted

    def _redact_arg(self, value: object, depth: int = 0) -> object:
        if isinstance(value, str):
            return self._mask(value)
        if isinstance(value, bytes):
            text = value.decode("latin-1")
            masked = self._mask(text)
            return value if masked == text else masked.encode("utf-8", "replace")
        # Numbers stay numbers so %d/%f keep working; filter()'s final check applies.
        if value is None or isinstance(value, (bool, int, float)):
            return value
        if isinstance(value, Mapping) and depth < _MAX_DEPTH:
            return self._redact_mapping(value, depth)
        if type(value) in _CONTAINER_TYPES and depth < _MAX_DEPTH:
            # Each item by its own value, not by the container's repr (which escapes
            # quotes and backslashes); unchanged containers are passed through.
            container: Any = value
            items = [self._redact_arg(item, depth + 1) for item in container]
            if all(new is old for new, old in zip(items, container, strict=True)):
                return value
            return type(container)(items)
        text = _safe_str(value)
        masked = self._mask(text)
        # Unchanged objects keep their type (and their own formatting); a value whose
        # rendering carried a secret, or cannot be rendered, becomes its masked text.
        return (
            value if masked == text and not text.startswith("<unprintable ") else masked
        )

    def filter(self, record: logging.LogRecord) -> bool:
        if not isinstance(record.msg, str):
            # A message object is rendered once, here, so a raising __str__ cannot
            # break the record (or a handler) later.
            record.msg = _safe_str(record.msg)
        if _HTTP_CLIENT_LOGGERS.match(record.name):
            _hide_client_arguments(record)
        if not self._secrets:
            return True
        msg, args = record.msg, record.args
        if isinstance(args, tuple):
            redacted = [self._redact_arg(arg) for arg in args]
            target = _REQUEST_LINE_TARGET.get(msg)
            if target is not None and target < len(args):
                original = args[target]
                if isinstance(original, (str, bytes)):
                    redacted[target] = (
                        original
                        if _is_public_target(original)
                        else _redacted_like(original)
                    )
            record.args = tuple(redacted)
        elif isinstance(args, Mapping):
            record.args = self._redact_mapping(args, 0)
        # The format string is never percent-decoded: "%de" is a placeholder.
        record.msg = self._pattern.sub(_REDACTED, msg)
        try:
            message: str | None = record.getMessage()
        except Exception:  # a redacted arg no longer fits its placeholder
            message = None
        if message is None or self._leaks(message):
            record.msg = self._mask(record.msg if message is None else message)
            record.args = ()
        if record.exc_info:
            text = record.exc_text or logging.Formatter().formatException(
                record.exc_info
            )
            masked = self._mask(text)
            if masked != text:
                record.exc_text, record.exc_info = masked, None
        if record.stack_info:
            record.stack_info = self._mask(record.stack_info)
        return True


_redacting_filter = _SecretRedactingFilter()


class _RedactingRecordFactory:
    """LogRecord factory that redacts every record as it is created.

    Logger and handler filters cannot cover every path: a logger's filters skip
    records propagated from its children, some loggers do not propagate to the root
    (fastmcp's, uvicorn's) and bring their own handlers, and handlers can be replaced
    after startup (fastmcp's configure_logging, uvicorn's dictConfig). Every record a
    ``Logger`` creates passes through the record factory, so redacting here covers
    all loggers and handlers, present and future, in this process.
    """

    def __init__(self, base: Any) -> None:
        self._base = base

    def __call__(self, *args: Any, **kwargs: Any) -> logging.LogRecord:
        record: logging.LogRecord = self._base(*args, **kwargs)
        try:
            # Looked up per call, so tests can swap in a fresh filter.
            _redacting_filter.filter(record)
        except Exception:  # last resort, fail closed: never emit an unredacted record
            record.msg, record.args = _DROPPED, ()
            record.exc_info = None
            record.exc_text = record.stack_info = None
        return record


def register_secrets(*secrets: str | None) -> list[str]:
    """Redact these values from every log record from now on.

    Values shorter than MIN_REDACTED_LENGTH are not registered; they are returned so
    the caller can warn. Empty values are ignored.
    """
    skipped = _redacting_filter.add(*(s for s in secrets if s))
    if not isinstance(logging.getLogRecordFactory(), _RedactingRecordFactory):
        logging.setLogRecordFactory(
            _RedactingRecordFactory(logging.getLogRecordFactory())
        )
    return skipped


def url_secrets(url: str | None) -> list[str]:
    """The parts of a URL worth redacting: the whole URL, its password, long tokens.

    Long path segments and query values (MIN_URL_TOKEN_LENGTH) are included raw and
    percent-decoded; scheme, host and short parts are not, so logs stay readable.
    """
    if not url:
        return []
    values = [url]
    try:
        parts = urllib.parse.urlsplit(url)
        if "@" in parts.netloc:  # also as it is requested, without the userinfo
            host = parts.netloc.rpartition("@")[2]
            values.append(parts._replace(netloc=host).geturl())
        password = parts.password
    except ValueError:
        return values
    if password:
        values += [password, urllib.parse.unquote(password)]
    tokens = [segment for segment in parts.path.split("/")]
    tokens += [value for _, value in urllib.parse.parse_qsl(parts.query)]
    for token in tokens:
        for form in (token, urllib.parse.unquote(token)):
            if len(form) >= MIN_URL_TOKEN_LENGTH:
                values.append(form)
    return values


def safe_url(url: str | None) -> str:
    """``scheme://host[:port]`` of a URL: no userinfo, path, query or fragment."""
    try:
        parts = urllib.parse.urlsplit(url or "")
        host = parts.hostname or ""
        port = parts.port
    except ValueError:
        return "<invalid url>"
    if not parts.scheme or not host:
        return "<invalid url>"
    if ":" in host:
        host = f"[{host}]"
    return f"{parts.scheme}://{host}" + (f":{port}" if port else "")
