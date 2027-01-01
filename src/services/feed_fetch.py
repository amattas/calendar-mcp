"""Bounded download of a calendar feed.

A feed is remote input: its server may send an endless or highly compressed body, a
huge redirect body, or one byte a minute. ``download_feed`` bounds the decoded size,
the number of redirects and the total time, and raises only errors whose text is safe
to show to an MCP client (never the URL, which carries a secret token).
"""

import logging
import threading
import time
from urllib.parse import urljoin

import requests
from requests.utils import get_auth_from_url

# At DEBUG, urllib3 prints each request's path and query, where a feed's token is;
# log redaction does not mask tokens shorter than MIN_URL_TOKEN_LENGTH.
logging.getLogger("urllib3").setLevel(logging.INFO)

DEFAULT_MAX_FEED_BYTES = 10 * 1024 * 1024
DEFAULT_FETCH_TIMEOUT_SECONDS = 90
MAX_REDIRECTS = 5
_CHUNK_BYTES = 64 * 1024


class FeedFetchError(Exception):
    """A feed was refused; the message holds no part of its URL."""


class FeedTimeoutError(FeedFetchError):
    """The download did not finish in time."""


class _FeedSession(requests.Session):
    """A session that leaves redirects to the caller.

    ``allow_redirects=False`` is not enough: requests still resolves the next request
    for ``Response.next``, and reads the whole redirect body, unbounded, to do so.
    """

    def get_redirect_target(self, resp: requests.Response) -> str | None:
        return None

    def redirect_target(self, resp: requests.Response) -> str | None:
        return super().get_redirect_target(resp)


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
        self.body: bytes | None = None
        self.error: Exception | None = None

    def run(self) -> None:
        try:
            self.body = self._fetch()
        except Exception as exc:  # re-raised in the waiting thread
            self.error = exc

    def _fetch(self) -> bytes:
        url, auth = self._url, None
        with _FeedSession() as session:
            for _ in range(MAX_REDIRECTS + 1):
                with session.get(
                    url,
                    auth=auth,
                    stream=True,
                    allow_redirects=False,
                    timeout=self._timeout,
                ) as response:
                    location = session.redirect_target(response)
                    if location is None:
                        response.raise_for_status()
                        return self._read(response)
                    # Closed unread. Credentials follow as requests forwards them:
                    # to the same origin (or its https upgrade) only.
                    target = urljoin(url, location)
                    username, password = get_auth_from_url(url)
                    if username or password:
                        auth = (username, password)
                    if session.should_strip_auth(url, target):  # type: ignore[no-untyped-call]
                        auth = None
                    url = target
        raise FeedFetchError(f"more than {MAX_REDIRECTS} redirects")

    def _read(self, response: requests.Response) -> bytes:
        body = bytearray()
        for chunk in response.iter_content(_CHUNK_BYTES):  # decompressed
            body += chunk
            if len(body) > self._max_bytes:
                raise FeedFetchError(
                    f"larger than {self._max_bytes} bytes (ICAL_MAX_FEED_BYTES)"
                )
            if time.monotonic() > self._deadline:  # nobody is waiting any more
                raise FeedTimeoutError
        return bytes(body)


class FeedDownloader:
    """Downloads one feed; at most one download of it is in flight.

    A download that outlives its deadline is abandoned, not killed (Python cannot).
    Refusing to start another until it ends keeps a stalling server to one thread.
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
            raise FeedTimeoutError
        self._abandoned = None
        if download.body is None:
            raise download.error or FeedFetchError("no response")
        return download.body
