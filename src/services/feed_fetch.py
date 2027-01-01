"""Bounded download of a calendar feed.

A feed is remote input: its server may send an endless or highly compressed body, a
huge redirect body, or one byte a minute. ``download_feed`` bounds the decoded size,
the number of redirects and the total time, and raises only errors whose text is safe
to show to an MCP client (never the URL, which carries a secret token).
"""

import contextlib
import re
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import unquote, urljoin

import requests
from urllib3.exceptions import LocationParseError
from urllib3.util import parse_url

DEFAULT_MAX_FEED_BYTES = 10 * 1024 * 1024
DEFAULT_FETCH_TIMEOUT_SECONDS = 90
MAX_REDIRECTS = 5
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_DEFAULT_PORTS = {"http": 80, "https": 443}
# A host in a Location: a DNS name, an IPv4 address or a bracketed IPv6 address.
_REDIRECT_HOST = re.compile(r"[A-Za-z0-9._-]+|\[[0-9A-Fa-f:.]+\]")
_CHUNK_BYTES = 64 * 1024


class FeedFetchError(Exception):
    """A feed was refused; the message holds no part of its URL."""


class FeedTimeoutError(FeedFetchError):
    """The download did not finish in time."""


@dataclass(frozen=True)
class _Target:
    """One request: where it goes, decided by a single parse of its URL.

    urllib3's parser is used because urllib3 opens the connection. Parsers disagree
    on odd URLs (``http://a\\@b/``), so a second one must never decide which host may
    see the credentials: ``url`` is rebuilt from the parsed parts and holds no
    userinfo.
    """

    url: str
    origin: tuple[str, str, int]  # scheme, host, port
    userinfo: str | None

    @classmethod
    def parse(cls, url: str) -> _Target:
        """Raises the errors requests has for a URL it cannot use, without its text."""
        try:
            parts = parse_url(url)
        except LocationParseError:
            raise requests.exceptions.InvalidURL from None
        if parts.scheme is None:
            raise requests.exceptions.MissingSchema
        if parts.scheme not in _DEFAULT_PORTS:
            raise requests.exceptions.InvalidSchema
        if not parts.host:
            raise requests.exceptions.InvalidURL
        port = _DEFAULT_PORTS[parts.scheme] if parts.port is None else parts.port
        return cls(
            url=parts._replace(auth=None, fragment=None).url,
            origin=(parts.scheme, parts.host, port),
            userinfo=parts.auth,
        )

    def credentials(self) -> tuple[str, str] | None:
        username, colon, password = (self.userinfo or "").partition(":")
        return (unquote(username), unquote(password)) if colon else None

    def redirected(self, location: str) -> _Target:
        """The target of a Location header sent in reply to this request."""
        if not location:
            raise FeedFetchError("redirect without a location")
        if "\\" in location or not location.isprintable():
            raise FeedFetchError("redirect to an invalid location")
        try:
            target = self.parse(urljoin(self.url, location))
        except requests.RequestException, ValueError:
            raise FeedFetchError("redirect to an invalid location") from None
        if target.userinfo is not None or not _REDIRECT_HOST.fullmatch(
            target.origin[1]
        ):
            raise FeedFetchError("redirect to an invalid location")
        return target


def _no_credentials(request: requests.PreparedRequest) -> requests.PreparedRequest:
    """An auth handler that adds nothing; without one, requests consults ~/.netrc."""
    return request


class _FeedSession(requests.Session):
    """A session that leaves redirects to the caller.

    ``allow_redirects=False`` is not enough: requests still resolves the next request
    for ``Response.next``, and reads the whole redirect body, unbounded, to do so.
    """

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        return None


def _location(response: requests.Response) -> str:
    """The Location header; http.client decoded its UTF-8 bytes as latin-1."""
    try:
        return response.headers.get("Location", "").encode("latin-1").decode("utf-8")
    except UnicodeError:
        raise FeedFetchError("redirect to an invalid location") from None


class _Download(threading.Thread):
    """One download in its own daemon thread, so the caller can stop waiting.

    The socket timeout bounds a single read only. A server that drips bytes, in the
    headers as well as in the body, never trips it, and requests has no total timeout.
    """

    def __init__(self, url: str, max_bytes: int, timeout: float) -> None:
        super().__init__(name="feed-download", daemon=True)
        self._url = url
        self._max_bytes = max_bytes
        self._timeout = timeout
        self._deadline = time.monotonic() + timeout
        self._response: requests.Response | None = None  # being read
        self.body: bytes | None = None
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self.body = self._fetch()
        except Exception as exc:  # re-raised in the waiting thread
            # Without the traceback, whose frames keep the partial body alive.
            self.error = exc.with_traceback(None)

    def abandon(self) -> None:
        """Called by the waiting thread after the deadline: end the read in progress.

        It may never return: a server that sends a byte now and then keeps it waiting
        for a full chunk. Before the headers are complete there is nothing to end: that
        thread holds 100 header lines of 64 KiB at most, the limits of http.client.
        """
        if self._response is not None:
            with contextlib.suppress(OSError, RuntimeError, ValueError):  # has ended
                self._response.raw.shutdown()

    def _check_deadline(self) -> None:
        if time.monotonic() >= self._deadline:  # nobody is waiting any more
            raise FeedTimeoutError

    def _fetch(self) -> bytes:
        target = _Target.parse(self._url)
        origin = target.origin
        auth: Any = target.credentials()
        with _FeedSession() as session:
            for _ in range(MAX_REDIRECTS + 1):
                with session.get(
                    target.url,
                    auth=auth,
                    stream=True,
                    allow_redirects=False,
                    timeout=self._timeout,
                ) as response:
                    self._response = response  # before the check, see abandon()
                    self._check_deadline()
                    if response.status_code not in _REDIRECT_STATUSES:
                        response.raise_for_status()
                        return self._read(response)
                    target = target.redirected(_location(response))  # closed unread
                # Once the chain leaves the feed's scheme, host and port, no later
                # request carries credentials, not even one that leads back.
                if target.origin != origin:
                    auth = _no_credentials
        raise FeedFetchError(f"more than {MAX_REDIRECTS} redirects")

    def _read(self, response: requests.Response) -> bytes:
        body = bytearray()
        for chunk in response.iter_content(_CHUNK_BYTES):  # decompressed
            body += chunk
            if len(body) > self._max_bytes:
                raise FeedFetchError(
                    f"larger than {self._max_bytes} bytes (ICAL_MAX_FEED_BYTES)"
                )
            self._check_deadline()
        self._check_deadline()  # the end can be the work of abandon()
        return bytes(body)


class FeedDownloader:
    """Downloads one feed; at most one download of it is in flight.

    A download that outlives its deadline is abandoned: its connection is shut down,
    which ends it and frees what it read. Python cannot kill a thread that is not
    reading yet, so no other download starts until the last one has ended.
    """

    def __init__(self, url: str) -> None:
        self._url = url
        self._abandoned: _Download | None = None

    def fetch(self, max_bytes: int, timeout: float) -> bytes:
        """The decoded body, at most ``max_bytes``, within ``timeout`` seconds.

        Raises FeedFetchError, or whatever requests raised (whose text may quote the
        URL: report its type only).
        """
        if self._abandoned is not None and self._abandoned.is_alive():
            raise FeedTimeoutError
        download = _Download(self._url, max_bytes, timeout)
        download.start()
        download.join(timeout)
        if download.is_alive():
            self._abandoned = download
            download.abandon()
            raise FeedTimeoutError
        self._abandoned = None
        if download.body is None:
            raise download.error or FeedFetchError("no response")
        return download.body
