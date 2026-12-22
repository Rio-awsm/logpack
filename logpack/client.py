"""Everything that talks to a running logpack server: the dashboard's feed, log shipping and the
logging handler for Python services. Standard library only, so importing it costs a service nothing.

    import logging, logpack
    logging.getLogger().addHandler(logpack.LogpackHandler(source="checkout-api"))
"""
import atexit
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from urllib.parse import quote

DEFAULT_URL = "http://127.0.0.1:7575"
MAX_LINE = 16_000


class ServerError(Exception):
    """The server could not be reached or refused the request; the message is shown to the user."""


def request(url: str, token: str = "", data: bytes | None = None, timeout: float = 10.0,
            kind: str = "text/plain; charset=utf-8") -> dict:
    req = urllib.request.Request(url, data=data)
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    if data is not None:
        req.add_header("Content-Type", kind)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise ServerError("the server wants a token: set LOGPACK_TOKEN or pass --token") from None
        raise ServerError(f"the server answered HTTP {e.code}") from None
    except urllib.error.URLError as e:
        raise ServerError(f"cannot reach {url.split('/api')[0].split('/ingest')[0]}: {e.reason}") from None
    except (OSError, ValueError) as e:
        raise ServerError(f"bad answer from the server: {e}") from None


class RemoteFeed:
    """State of a logpack server, for the dashboard."""

    def __init__(self, url: str, token: str = ""):
        self.url, self.token = url.rstrip("/"), token

    def state(self, since: int = 0) -> dict:
        return request(f"{self.url}/api/state?since={since}", self.token)

    def mark(self, cid: int, action: str) -> None:
        request(f"{self.url}/api/mark", self.token, json.dumps({"cid": cid, "action": action}).encode(), kind="application/json")


class Sender:
    """Ships lines in the background. Never blocks or raises into the caller; drops the oldest lines
    when the server stays away and the buffer is full."""

    def __init__(self, url: str = "", source: str = "", token: str = "", max_buffer: int = 10_000, batch: int = 500):
        url = (url or os.environ.get("LOGPACK_URL") or DEFAULT_URL).rstrip("/")
        self.endpoint = f"{url}/ingest?source={quote(source)}"
        self.token = token or os.environ.get("LOGPACK_TOKEN", "")
        self.max_buffer, self.batch = max_buffer, batch
        self.dropped = 0
        self.last_error = ""
        self._closing = False
        self._deadline = 0.0
        self._start()
        atexit.register(self.close)

    def _start(self) -> None:
        self._pid = os.getpid()
        self._lines: deque[str] = deque()
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._run, name="logpack-sender", daemon=True)
        self._thread.start()

    def send(self, line: str) -> None:
        if self._pid != os.getpid():  # threads do not survive a fork (gunicorn --preload, multiprocessing)
            self._start()
        line = line[:MAX_LINE]
        with self._lock:
            if len(self._lines) >= self.max_buffer:
                self._lines.popleft()
                self.dropped += 1
            self._lines.append(line)
            full = len(self._lines) >= self.batch
        if full:
            self._wake.set()

    @property
    def waiting(self) -> int:
        return len(self._lines)

    def _run(self) -> None:
        delay = 0.5
        while True:
            self._wake.wait(delay)
            self._wake.clear()
            while self._lines:
                with self._lock:
                    batch = [self._lines.popleft() for _ in range(min(self.batch, len(self._lines)))]
                try:
                    request(self.endpoint, self.token, "\n".join(batch).encode("utf-8", "replace"))
                    delay, self.last_error = 0.5, ""
                except ServerError as e:
                    self.last_error = str(e)
                    delay = min(delay * 2, 15.0)
                    with self._lock:
                        room = max(0, self.max_buffer - len(self._lines))
                        keep = batch[-room:] if room else []
                        self._lines.extendleft(reversed(keep))
                        self.dropped += len(batch) - len(keep)
                    break
            if self._closing:
                if not self._lines or time.monotonic() >= self._deadline:
                    return
                delay = 0.5

    def close(self, timeout: float = 3.0) -> None:
        """Send what is left, waiting at most `timeout` seconds."""
        if not self._closing:
            self._deadline = time.monotonic() + timeout
            self._closing = True
            atexit.unregister(self.close)
        self._wake.set()
        self._thread.join(timeout)


class LogpackHandler(logging.Handler):
    """Send a Python service's log records to a logpack server."""

    def __init__(self, url: str = "", source: str = "python", token: str = "", level: int = logging.NOTSET):
        super().__init__(level)
        self.setFormatter(logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s"))
        self.sender = Sender(url, source, token)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            # one record is one line, so a traceback becomes one pattern instead of twenty
            self.sender.send(" | ".join(part.strip() for part in self.format(record).splitlines() if part.strip()))
        except Exception:
            self.handleError(record)

    def close(self) -> None:
        self.sender.close()
        super().close()
