"""Where log lines come from: files, Docker containers and syslog. (HTTP input lives in server.py.)

Each source runs in its own thread and hands batches to `submit(Batch)`, which blocks while the engine is
busy. A batch carries the position reached, and the engine saves that position together with the counts,
so a restart continues where the last checkpoint left off.
"""
import fnmatch
import glob
import logging
import os
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from logpack.config import ConfigError

log = logging.getLogger("logpack")

CHUNK = 1 << 20
RESCAN_SECONDS = 5.0


@dataclass
class Batch:
    source: str
    lines: list[str]
    ts: list[str] | None = None  # one per line, used when the line itself carries no time
    position: tuple[str, dict] | None = None  # (key, position after this batch)


Submit = Callable[[Batch], bool]  # False: the engine is stopping or the queue stayed full


class Source(Protocol):
    finite: bool

    def run(self, submit: Submit, stop: threading.Event) -> None: ...


# ------------------------------------------------------------------ files
@dataclass
class _Tail:
    path: str
    source: str
    file: object
    inode: int
    offset: int
    skip_line: bool = False  # inside a line longer than CHUNK whose start was already submitted


def _open_shared(path: str):
    """Open for reading without getting in the way of the program that writes the log.

    On Windows a plain open() stops other processes from renaming the file, which would break the
    writer's log rotation, so FILE_SHARE_DELETE has to be asked for.
    """
    if sys.platform != "win32":
        return open(path, "rb")
    import ctypes
    import msvcrt
    from ctypes import wintypes

    create = ctypes.WinDLL("kernel32", use_last_error=True).CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                       wintypes.DWORD, wintypes.HANDLE]
    # GENERIC_READ, share read + write + delete, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL
    handle = create(path, 0x80000000, 0x7, None, 3, 0x80, None)
    if handle in (None, wintypes.HANDLE(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    return os.fdopen(msvcrt.open_osfhandle(handle, os.O_RDONLY), "rb")


class FileSource:
    """Follow files and globs like `tail -F`: new files, rotation and truncation are all picked up."""
    finite = False

    def __init__(self, specs: list[str], offsets: dict[str, dict], backfill_mb: float = 10.0):
        self.specs = [self._parse(s) for s in specs]
        self.offsets = dict(offsets)
        self.backfill = int(backfill_mb * 1e6)
        self.tails: dict[str, _Tail] = {}
        self._warned: set[str] = set()

    @staticmethod
    def _parse(spec: str) -> tuple[str | None, str]:
        name, eq, path = spec.partition("=")
        if eq and re.fullmatch(r"[\w.-]+", name):
            return name, os.path.expanduser(path)
        return None, os.path.expanduser(spec)

    def run(self, submit: Submit, stop: threading.Event) -> None:
        next_scan = 0.0
        while not stop.is_set():
            if time.monotonic() >= next_scan:
                next_scan = time.monotonic() + RESCAN_SECONDS
                self._scan()
            busy = False
            for tail in list(self.tails.values()):
                if stop.is_set():
                    break
                try:
                    busy |= self._read(tail, submit)
                except OSError as e:
                    self._drop(tail, e)
            if not busy:
                stop.wait(0.25)
        for tail in self.tails.values():
            tail.file.close()

    def _scan(self) -> None:
        for name, pattern in self.specs:
            paths = [p for p in glob.glob(pattern, recursive=True) if os.path.isfile(p)]
            if not paths and pattern not in self._warned:
                self._warned.add(pattern)
                log.warning("no file matches %s yet; still watching for it", pattern)
            for path in paths:
                path = os.path.abspath(path)
                if path not in self.tails and not path.endswith((".gz", ".bz2", ".xz", ".zst", ".zip")):
                    self._open(path, name or Path(path).name.removesuffix(".log"))

    def _open(self, path: str, source: str, from_start: bool = False) -> None:
        try:
            f = _open_shared(path)
        except OSError as e:
            if path not in self._warned:
                self._warned.add(path)
                log.warning("cannot read %s: %s", path, e)
            return
        self._warned.discard(path)
        st = os.fstat(f.fileno())
        saved = self.offsets.get(path)
        if from_start:
            offset = 0
        elif saved:
            # replaced or truncated while logpack was not running: everything in it is new
            offset = saved["offset"] if saved["inode"] == st.st_ino and saved["offset"] <= st.st_size else 0
        else:
            offset = max(0, st.st_size - self.backfill)
        f.seek(offset)
        if offset and not saved:
            f.readline()  # the backfill limit usually lands in the middle of a line
            offset = f.tell()
        self.tails[path] = _Tail(path, source, f, st.st_ino, offset)
        log.info("following %s as %r from byte %d", path, source, offset)

    def _drop(self, tail: _Tail, why) -> None:
        log.info("stopped following %s: %s", tail.path, why)
        tail.file.close()
        self.tails.pop(tail.path, None)

    def _read(self, tail: _Tail, submit: Submit) -> bool:
        """Submit the next chunk of complete lines. False when there is nothing new."""
        data = tail.file.read(CHUNK)
        end = data.rfind(b"\n") + 1
        if end == 0 and len(data) < CHUNK:  # nothing, or an unfinished line
            tail.file.seek(tail.offset)
            return self._check_rotation(tail)
        cut = end == 0  # a single line longer than CHUNK: keep its start, skip the rest
        used = data if cut else data[:end]
        lines = used.decode("utf-8", "replace").split("\n")
        if not cut:
            lines.pop()
        if tail.skip_line:
            lines = lines[1:]
        offset = tail.offset + len(used)
        position = (tail.path, {"inode": tail.inode, "offset": offset})
        if not submit(Batch(tail.source, lines, position=position)):
            tail.file.seek(tail.offset)
            return False
        tail.offset, tail.skip_line = offset, cut
        self.offsets[tail.path] = position[1]
        tail.file.seek(offset)
        return True

    def _check_rotation(self, tail: _Tail) -> bool:
        try:
            st = os.stat(tail.path)
        except FileNotFoundError:
            return False  # moved away; the new file usually appears a moment later
        if st.st_ino != tail.inode:
            log.info("%s was rotated", tail.path)
            tail.file.close()
            del self.tails[tail.path]
            self._open(tail.path, tail.source, from_start=True)
            return True
        if st.st_size < tail.offset:
            log.info("%s was truncated", tail.path)
            tail.offset, tail.skip_line = 0, False
            tail.file.seek(0)
            return True
        return False


class ReplaySource:
    """Read one file from start to end, optionally at a fixed speed."""
    finite = True

    def __init__(self, path: str, rate: float = 0):
        self.path, self.rate = path, rate
        self.paused = threading.Event()

    def run(self, submit: Submit, stop: threading.Event) -> None:
        name = Path(self.path).stem
        with open(self.path, encoding="utf-8", errors="replace") as f:
            while not stop.is_set():
                if self.paused.is_set():
                    stop.wait(0.1)
                    continue
                rate = self.rate
                lines = [line for _, line in zip(range(max(1, int(rate / 20)) if rate else 1000), f)]
                if not lines:
                    return
                while not submit(Batch(name, lines)):
                    if stop.is_set():
                        return
                if rate:
                    stop.wait(len(lines) / rate)


# ------------------------------------------------------------------ docker
class DockerSource:
    """Follow the output of every running container whose name matches, using the docker CLI."""
    finite = False

    def __init__(self, patterns: list[str], positions: dict[str, dict]):
        if not shutil.which("docker"):
            raise ConfigError("sources.docker is set but the `docker` command was not found")
        self.include = [p for p in patterns if not p.startswith("!")] or ["*"]
        self.exclude = [p[1:] for p in patterns if p.startswith("!")]
        self.last: dict[str, str] = {k.removeprefix("docker:"): v["ts"] for k, v in positions.items()
                                     if k.startswith("docker:")}
        self.running: dict[str, subprocess.Popen] = {}
        self._error = ""

    def run(self, submit: Submit, stop: threading.Event) -> None:
        try:
            while not stop.is_set():
                for name in self._containers():
                    if name not in self.running:
                        self._follow(name, submit, stop)
                stop.wait(RESCAN_SECONDS)
        finally:
            for proc in list(self.running.values()):
                proc.terminate()

    def _containers(self) -> list[str]:
        try:
            out = subprocess.run(["docker", "ps", "--format", "{{.ID}} {{.Names}}"], capture_output=True, text=True, timeout=20)
            error = out.stderr.strip() if out.returncode else ""
        except (OSError, subprocess.TimeoutExpired) as e:
            out, error = None, str(e)
        if error != self._error:  # say it once, not every five seconds
            self._error = error
            if error:
                log.warning("docker: %s", error[:300])
        if error or out is None:
            return []
        me = socket.gethostname()  # inside a container this is its id: never follow our own output
        found = []
        for line in out.stdout.splitlines():
            cid, _, name = line.partition(" ")
            if cid != me[:12] and any(fnmatch.fnmatch(name, p) for p in self.include) \
                    and not any(fnmatch.fnmatch(name, p) for p in self.exclude):
                found.append(name)
        return found

    def _follow(self, name: str, submit: Submit, stop: threading.Event) -> None:
        since = self.last.get(name)
        start = ["--since", since] if since else ["--tail", "1000"]
        proc = subprocess.Popen(["docker", "logs", "--follow", "--timestamps", *start, name],
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        self.running[name] = proc
        log.info("following container %s", name)
        threading.Thread(target=self._pump, args=(name, proc, submit, stop), daemon=True, name=f"docker-{name}").start()

    def _pump(self, name: str, proc: subprocess.Popen, submit: Submit, stop: threading.Event) -> None:
        rest = b""
        try:
            while data := proc.stdout.read(65536):
                *done, rest = (rest + data).split(b"\n")
                rest = rest[-CHUNK:]
                stamps, lines = [], []
                for raw in done:
                    ts, _, line = raw.rstrip(b"\r").decode("utf-8", "replace").partition(" ")
                    if ts > self.last.get(name, ""):  # --since is inclusive: skip what was already counted
                        stamps.append(ts)
                        lines.append(line)
                if not lines:
                    continue
                batch = Batch(name, lines, stamps, (f"docker:{name}", {"ts": stamps[-1]}))
                while not submit(batch):
                    if stop.is_set():
                        return
                self.last[name] = stamps[-1]
        finally:
            proc.terminate()
            proc.wait()
            self.running.pop(name, None)  # stopped or restarted: picked up again by the next scan


# ------------------------------------------------------------------ syslog
RFC5424 = re.compile(r"1 (\S+) \S+ (\S+) \S+ \S+ (?:-|(?:\[(?:[^\]\\]|\\.)*\])+) ?(.*)", re.DOTALL)
RFC3164 = re.compile(r"([A-Z][a-z]{2} [ \d]\d \d{2}:\d{2}:\d{2}) (.*)", re.DOTALL)
TAG = re.compile(r"(?:(?P<host>[^\s:\[]+) )?(?P<tag>[^\s:\[]+)(?:\[[^\]]*\])?: ?(?P<msg>.*)", re.DOTALL)


def parse_syslog(packet: str) -> tuple[str, str | None, str]:
    """(source, timestamp, message) from an RFC 5424 or RFC 3164 packet; tolerant of missing parts."""
    text = re.sub(r"^<\d{1,3}>", "", packet.strip("\r\n\0"))
    if m := RFC5424.fullmatch(text):
        ts, app, msg = m.groups()
        return ("syslog" if app == "-" else app), (None if ts == "-" else ts), msg.lstrip("\ufeff")
    ts = None
    if m := RFC3164.fullmatch(text):
        ts, text = m.groups()
    if m := TAG.fullmatch(text):
        return m["tag"], ts, m["msg"]
    return "syslog", ts, text


class SyslogSource:
    """Listen for syslog over UDP: nginx, rsyslog and Docker's syslog driver can all send it."""
    finite = False

    def __init__(self, host: str, port: int):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.sock = socket.socket(family, socket.SOCK_DGRAM)
        try:
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)  # rides out bursts
            self.sock.bind((host, port))
        except OSError as e:
            self.sock.close()
            raise ConfigError(f"cannot listen for syslog on {host}:{port}/udp: {e}") from None
        self.sock.settimeout(0.2)

    def run(self, submit: Submit, stop: threading.Event) -> None:
        waiting: dict[str, Batch] = {}
        flush_at = 0.0
        while not stop.is_set():
            try:
                packet, _ = self.sock.recvfrom(65535)
                source, ts, msg = parse_syslog(packet.decode("utf-8", "replace"))
                batch = waiting.setdefault(source, Batch(source, [], []))
                for line in msg.splitlines():
                    batch.lines.append(line)
                    batch.ts.append(ts or "")
            except TimeoutError:
                pass
            except OSError as e:  # Windows reports an earlier ICMP error on the next receive
                log.debug("syslog: %s", e)
            now = time.monotonic()
            if waiting and now >= flush_at:
                flush_at = now + 0.2
                for batch in waiting.values():
                    if not submit(batch) and not stop.is_set():
                        log.warning("too busy: dropped %d syslog lines from %s", len(batch.lines), batch.source)
                waiting = {}
        self.sock.close()
