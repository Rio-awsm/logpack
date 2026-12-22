"""Custom connectors: read any system logpack does not know, with a few lines of Python or one command.

A Python connector is a function that yields log lines:

    import logpack

    def read(ctx):
        for row in ask_my_system(ctx.options["url"], after=ctx.position or 0):
            yield logpack.Record(row["message"], source=row["service"], time=row["time"], position=row["id"])

It may run forever or return; when it returns it is called again `every` seconds later. It may yield plain
strings, dicts (treated like a JSON log line) or Records. The last `position` yielded is saved together with
the pattern counts and comes back as `ctx.position`, also after a restart. If the function raises, logpack
shows the error on the dashboard and calls it again, waiting longer each time.

A command connector is any command that prints log lines, for example `kubectl logs -f deploy/api`. It gets
the time of the last line read in $LOGPACK_SINCE, for commands that take a --since.

logpack runs what the config file names, with its own rights: only add connectors you trust.
"""
import importlib
import importlib.util
import json
import logging
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Iterator

from logpack.config import ConfigError, ConnectorSettings
from logpack.sources import CHUNK, Batch, Submit

log = logging.getLogger("logpack")

BACKOFF_FIRST, BACKOFF_MAX = 5.0, 300.0
FLUSH_SECONDS = 0.25
MAX_BATCH = 1000


@dataclass
class Record:
    """One log message. Only the text is needed."""
    text: str | dict
    source: str = ""  # the service it comes from; the connector's name if empty
    time: str | datetime | None = None
    position: object = None  # anything JSON can hold; where to continue after this record


@dataclass
class Context:
    """What a connector function is given."""
    name: str
    options: dict
    position: object  # the last position it yielded, None the first time
    stop: threading.Event = field(default_factory=threading.Event)

    def sleep(self, seconds: float) -> bool:
        """Wait, but not longer than logpack runs. False when it is time to return."""
        return not self.stop.wait(seconds)


Reader = Callable[[Context], Iterator]


def expand(options: dict) -> dict:
    """Replace ${NAME} in option values by the environment variable, so secrets can stay out of the file."""
    def one(value):
        if isinstance(value, dict):
            return {k: one(v) for k, v in value.items()}
        if isinstance(value, list):
            return [one(v) for v in value]
        if not isinstance(value, str):
            return value

        def lookup(m: re.Match) -> str:
            if m[1] not in os.environ:
                raise ConfigError(f"the environment variable {m[1]} is not set")
            return os.environ[m[1]]
        return re.sub(r"\$\{(\w+)\}", lookup, value)
    return one(options)


def load_reader(spec: str) -> Reader:
    """The function in "file.py", "file.py:function" or "package.module:function". The default name is read."""
    target, _, name = spec.rpartition(":")
    if not target or not name.isidentifier():  # no function named (or only the colon of C:\\)
        target, name = spec, "read"
    try:
        if target.endswith(".py"):
            path = Path(target).expanduser().resolve()
            if not path.is_file():
                raise ConfigError(f"there is no connector file {path}")
            if str(path.parent) not in sys.path:
                sys.path.append(str(path.parent))  # so it can import a helper next to it
            found = importlib.util.spec_from_file_location(f"logpack_connector_{path.stem}", path)
            module = importlib.util.module_from_spec(found)
            sys.modules[found.name] = module  # dataclasses and pickle look it up there
            found.loader.exec_module(module)
        else:
            module = importlib.import_module(target)
    except ConfigError:
        raise
    except BaseException as e:  # whatever a user's file does, including SystemExit
        where = traceback.extract_tb(e.__traceback__)[-1]
        raise ConfigError(f"connector {spec} cannot be loaded: {type(e).__name__}: {e} ({where.filename}:{where.lineno})") from None
    reader = getattr(module, name, None)
    if not callable(reader):
        raise ConfigError(f"{target} has no function {name}(ctx)")
    return reader


def _iso(value) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value) if value else ""


class ConnectorSource:
    """Runs one connector for as long as logpack runs."""
    finite = False

    def __init__(self, settings: ConnectorSettings, positions: dict[str, dict]):
        self.settings, self.name = settings, settings.name
        self.key = f"connector:{settings.name}"
        saved = positions.get(self.key, {})
        self.position, self.since = saved.get("position"), saved.get("since", "")
        try:
            self.options = expand(settings.options)
            self.reader = load_reader(settings.python) if settings.python else self._run_command
        except ConfigError as e:
            raise ConfigError(f"connector {self.name!r}: {e}") from None
        self.read = 0  # records so far
        self.passes = 0  # times it ran to its end
        self.state, self.detail = "starting", ""

    @property
    def health(self) -> dict:
        kind = "python" if self.settings.python else "command"
        return {"name": self.name, "kind": kind, "state": self.state, "detail": self.detail, "lines": self.read}

    # ------------------------------------------------------------ running it
    def run(self, submit: Submit, stop: threading.Event) -> None:
        backoff = BACKOFF_FIRST
        while not stop.is_set():
            before = self.read
            error = self._once(submit, stop)
            if stop.is_set():
                return
            self.passes += 1
            if self.read > before:
                backoff = BACKOFF_FIRST  # it did work for a while
            if error:
                wait, self.state, self.detail = backoff, "error", error
                backoff = min(backoff * 2, BACKOFF_MAX)
                log.warning("connector %s failed, again in %.0fs: %s", self.name, wait, error)
            else:
                wait, self.state, self.detail, backoff = self.settings.every, "ok", "", BACKOFF_FIRST
            stop.wait(wait)

    def _once(self, submit: Submit, stop: threading.Event) -> str:
        """Run the connector until it returns. The error it ended with, or ""."""
        records: queue.Queue = queue.Queue(maxsize=MAX_BATCH * 2)
        done = object()
        error: list[str] = []

        def put(item) -> bool:
            while not stop.is_set():
                try:
                    records.put(item, timeout=0.2)
                    return True
                except queue.Full:
                    continue
            return False

        def produce() -> None:
            found = None
            try:
                found = self.reader(Context(self.name, dict(self.options), self.position, stop))
                if isinstance(found, (str, bytes, dict, Record)) or not hasattr(found, "__iter__") and found is not None:
                    raise TypeError(f"the function returned {type(found).__name__}; it should yield lines")
                for item in found or ():
                    if not put(self._record(item)):
                        break
            except Exception as e:
                frames = [f for f in traceback.extract_tb(e.__traceback__) if f.filename != __file__]
                where = f" ({Path(frames[0].filename).name}:{frames[0].lineno})" if frames else ""
                error.append(f"{type(e).__name__}: {' '.join(str(e).split())[:300]}{where}" if not isinstance(e, CommandFailed) else str(e))
            finally:
                if hasattr(found, "close"):
                    found.close()  # ends a command
                put(done)

        # its own thread: a connector may block for minutes, and what it has yielded so far must not wait for that
        producer = threading.Thread(target=produce, daemon=True, name=f"connector-{self.name}")
        producer.start()
        waiting: list[Record] = []
        flush_at = time.monotonic() + FLUSH_SECONDS
        while True:
            if stop.is_set():
                producer.join(3)  # a command must not outlive logpack
                return ""
            try:
                item = records.get(timeout=FLUSH_SECONDS)
            except queue.Empty:
                item = None
            if item is not None and item is not done:
                waiting.append(item)
            if waiting and (item is done or len(waiting) >= MAX_BATCH or time.monotonic() >= flush_at):
                if not self._send(waiting, submit, stop):
                    continue  # stopping
                self.state, self.detail = "ok", ""
                waiting, flush_at = [], time.monotonic() + FLUSH_SECONDS
            if item is done:
                return error[0] if error else ""

    @staticmethod
    def _record(item) -> Record:
        record = item if isinstance(item, Record) else Record(item)
        if isinstance(record.text, bytes):
            record.text = record.text.decode("utf-8", "replace")
        elif isinstance(record.text, dict):
            record.text = json.dumps(record.text, ensure_ascii=False, default=str)
        elif not isinstance(record.text, str):
            raise TypeError(f"yield text, a dict or a logpack.Record, not {type(record.text).__name__}")
        json.dumps(record.position)  # say it here, where the connector is named, not when saving
        return record

    def _send(self, records: list[Record], submit: Submit, stop: threading.Event) -> bool:
        batches: dict[str, Batch] = {}
        position = self.position
        for r in records:
            source = str(r.source or self.name)
            batch = batches.setdefault(source, Batch(source, [], []))
            for line in r.text.splitlines():
                batch.lines.append(line)
                batch.ts.append(_iso(r.time))
            position = r.position if r.position is not None else position
        since = datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        for i, batch in enumerate(batches.values(), 1):
            if i == len(batches):  # reached only once every source's lines are in
                batch.position = (self.key, {"position": position, "since": since})
            while not submit(batch):
                if stop.is_set():
                    return False
        self.position, self.since = position, since
        self.read += len(records)
        return True

    # ------------------------------------------------------------ commands
    def _run_command(self, ctx: Context) -> Iterator[str]:
        since = self.since or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
        env = {**os.environ, "LOGPACK_SINCE": since,
               **{f"LOGPACK_OPT_{re.sub(r'[^A-Za-z0-9]', '_', k).upper()}": str(v) for k, v in self.options.items()}}
        for secret in ("LOGPACK_API_KEY", "LOGPACK_TOKEN"):
            env.pop(secret, None)
        # a shell, so pipes and quotes work; its own process group, so the whole pipeline can be ended
        proc = subprocess.Popen(self.settings.command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                stdin=subprocess.DEVNULL, env=env, start_new_session=os.name == "posix")
        errors: deque[str] = deque(maxlen=5)
        listener = threading.Thread(target=lambda: errors.extend(
            line.decode("utf-8", "replace").strip() for line in proc.stderr), daemon=True)
        listener.start()
        finished = threading.Event()

        def end_with_logpack() -> None:
            while not finished.wait(0.2):
                if ctx.stop.is_set():
                    _end(proc)
                    return
        threading.Thread(target=end_with_logpack, daemon=True).start()
        try:
            while line := proc.stdout.readline(CHUNK):
                yield line.decode("utf-8", "replace").rstrip("\r\n")
            code = proc.wait()
            listener.join(1)
            if code and not ctx.stop.is_set():
                raise CommandFailed(f"the command ended with status {code}: {' '.join(filter(None, errors))[-300:] or 'it printed no error'}")
        finally:
            finished.set()
            _end(proc)


class CommandFailed(Exception):
    pass


def _end(proc: subprocess.Popen) -> None:
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)  # also what the shell started
        except (ProcessLookupError, PermissionError):
            pass
    elif proc.poll() is None:
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    try:
        proc.wait(5)
    except subprocess.TimeoutExpired:
        proc.kill()


TEMPLATE = '''"""logpack connector: {name}

Try it:   logpack connector test {file}
Use it:   logpack connector add {name} --python {file}
"""
import logpack


def read(ctx):
    """Yield log messages. Return when there is nothing new; logpack calls this again a few seconds later.

    ctx.options   your settings: --option url=https://... or [connectors.options] in config.toml
    ctx.position  the last position you yielded, None the first time. Survives restarts.
    ctx.sleep(5)  waits; False means logpack is stopping, so return
    """
    # Replace this example with a request to your logging system.
    start = ctx.position or 0
    for i in range(start + 1, start + 4):
        yield logpack.Record(f"INFO example message number {{i}}", source="{name}", position=i)
'''
