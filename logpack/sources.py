"""Where log lines come from: files, Docker containers, journald and syslog. (HTTP input: ingest.py.)

Each source runs in its own thread and hands batches to `submit(Batch)`, which blocks while the engine is
busy. A batch carries the position reached, and the engine saves that position together with the counts,
so a restart continues where the last checkpoint left off.
"""
import fnmatch
import glob
import json
import logging
import os
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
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


K8S_LINK = re.compile(r"[^_/]+_(?P<ns>[^_/]+)_(?P<c>[^/]+)-[0-9a-f]{64}\.log$")  # /var/log/containers
K8S_POD = re.compile(r"[/\\](?P<ns>[^_/\\]+)_[^_/\\]+_[^/\\]+[/\\](?P<c>[^/\\]+)[/\\]\d+\.log$")  # /var/log/pods


def source_name(path: str) -> str:
    """The file's name, or namespace/container for a Kubernetes node's log files."""
    m = K8S_LINK.search(path) or K8S_POD.search(path)
    return f"{m['ns']}/{m['c']}" if m else Path(path).name.removesuffix(".log")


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
                    self._open(path, name or source_name(path))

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
        resumed = self.last.get(name, "")  # --since is inclusive: up to here was already counted
        try:
            while data := proc.stdout.read(65536):
                *done, rest = (rest + data).split(b"\n")
                rest = rest[-CHUNK:]
                stamps, lines = [], []
                for raw in done:
                    ts, _, line = raw.rstrip(b"\r").decode("utf-8", "replace").partition(" ")
                    if ts > resumed:  # not "later than the previous line": stdout, stderr and clocks can overlap
                        stamps.append(ts)
                        lines.append(line)
                if not lines:
                    continue
                latest = max(self.last.get(name, ""), *stamps)
                batch = Batch(name, lines, stamps, (f"docker:{name}", {"ts": latest}))
                while not submit(batch):
                    if stop.is_set():
                        return
                self.last[name] = latest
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


FRAME = re.compile(rb"(\d{1,7}) (?=<)")
MAX_CONNECTIONS = 256


def split_frames(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Complete syslog messages in a TCP stream, and the unfinished rest (RFC 6587: counted or by line)."""
    frames = []
    while buffer:
        if m := FRAME.match(buffer):
            end = m.end() + int(m[1])
            if len(buffer) < end:
                break
            frames.append(buffer[m.end():end])
            buffer = buffer[end:].lstrip(b"\n")
        else:
            line, newline, rest = buffer.partition(b"\n")
            if not newline:
                break
            frames.append(line)
            buffer = rest
    return frames, buffer


class SyslogSource:
    """Listen for syslog on one port, UDP and TCP: nginx, HAProxy, rsyslog, Docker's syslog driver..."""
    finite = False

    def __init__(self, host: str, port: int):
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        self.sock = socket.socket(family, socket.SOCK_DGRAM)
        source = self

        class Connection(socketserver.BaseRequestHandler):
            def handle(self):
                source._connection(self.request)

        class Listener(socketserver.ThreadingTCPServer):
            address_family = family
            allow_reuse_address = os.name == "posix"  # on Windows it would let two servers share the port
            daemon_threads = True
            block_on_close = False

        try:
            self.tcp = Listener((host, port), Connection)
            port = self.tcp.server_address[1]
            self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 << 20)  # rides out bursts
            self.sock.bind((host, port))
        except OSError as e:
            self.sock.close()
            if hasattr(self, "tcp"):
                self.tcp.server_close()
            raise ConfigError(f"cannot listen for syslog on {host}:{port}: {e}") from None
        self.port = port
        self.sock.settimeout(0.2)
        self.connections = 0
        self.submit: Submit = lambda batch: False
        self.stop = threading.Event()

    def _send(self, packets: list[bytes]) -> None:
        batches: dict[str, Batch] = {}
        for packet in packets:
            source, ts, msg = parse_syslog(packet.decode("utf-8", "replace"))
            batch = batches.setdefault(source, Batch(source, [], []))
            for line in msg.splitlines():
                batch.lines.append(line)
                batch.ts.append(ts or "")
        for batch in batches.values():
            if batch.lines and not self.submit(batch) and not self.stop.is_set():
                log.warning("too busy: dropped %d syslog lines from %s", len(batch.lines), batch.source)

    def _connection(self, conn: socket.socket) -> None:
        if self.connections >= MAX_CONNECTIONS:
            log.warning("refused a syslog connection: %d are open", self.connections)
            return
        self.connections += 1
        rest = b""
        try:
            conn.settimeout(1)
            while not self.stop.is_set():
                try:
                    data = conn.recv(65536)
                except TimeoutError:
                    continue
                if not data:
                    break
                frames, rest = split_frames(rest + data)
                self._send(frames)
                if len(rest) > CHUNK:  # not syslog, or a runaway message
                    log.warning("closed a syslog connection: message longer than %d bytes", CHUNK)
                    return
            if rest:
                self._send([rest])
        except OSError as e:
            log.debug("syslog connection: %s", e)
        finally:
            self.connections -= 1

    def run(self, submit: Submit, stop: threading.Event) -> None:
        self.submit, self.stop = submit, stop
        threading.Thread(target=self.tcp.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True, name="syslog-tcp").start()
        waiting: list[bytes] = []
        flush_at = 0.0
        while not stop.is_set():
            try:
                waiting.append(self.sock.recvfrom(65535)[0])
            except TimeoutError:
                pass
            except OSError as e:  # Windows reports an earlier ICMP error on the next receive
                log.debug("syslog: %s", e)
            now = time.monotonic()
            if waiting and now >= flush_at:
                flush_at = now + 0.2
                self._send(waiting)
                waiting = []
        self.tcp.shutdown()
        self.tcp.server_close()
        self.sock.close()


# ------------------------------------------------------------------ journald
JOURNAL_LEVELS = {"0": "EMERG", "1": "ALERT", "2": "CRITICAL", "3": "ERROR", "4": "WARN"}  # 5-7 say nothing


def _own_unit() -> str:
    """The systemd service this process runs in, or ""."""
    try:
        m = re.search(r"/([^/\n]+\.service)$", Path("/proc/self/cgroup").read_text(), re.MULTILINE)
        return m[1] if m else ""
    except OSError:
        return ""


def _journal_source(r: dict) -> str:
    """The service, or for anything outside one the name it logs under. (Services log as `sh`, `python`, `node`...)"""
    if r.get("_TRANSPORT") == "kernel":
        return "kernel"
    unit = str(r.get("_SYSTEMD_UNIT", ""))
    if unit.endswith(".service"):
        return unit.removesuffix(".service").partition("@")[0]  # sshd@7-10.0.0.1:22-...: one source, not one each
    return str(r.get("SYSLOG_IDENTIFIER") or "journal")


def parse_journal(raw: bytes) -> tuple[str, str, str, str, str] | None:
    """(source, timestamp, line, cursor, unit) from one line of `journalctl -o json`."""
    try:
        r = json.loads(raw)
        message = r.get("MESSAGE")
        if isinstance(message, list):  # journald's way to pass bytes that are not UTF-8
            message = bytes(message).decode("utf-8", "replace")
        if not isinstance(message, str):
            return None
        ts = datetime.fromtimestamp(int(r["__REALTIME_TIMESTAMP"]) / 1e6, timezone.utc).isoformat(timespec="milliseconds")
        line = " | ".join(part.strip() for part in message.splitlines() if part.strip())
        if line and (level := JOURNAL_LEVELS.get(str(r.get("PRIORITY")))):
            line = json.dumps({"level": level, "msg": line}, ensure_ascii=False)
        return _journal_source(r), ts, line, r["__CURSOR"], str(r.get("_SYSTEMD_UNIT", ""))
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


class JournalSource:
    """Follow the systemd journal, whole or only some units, using journalctl."""
    finite = False

    def __init__(self, units: list[str], positions: dict[str, dict]):
        if not shutil.which("journalctl"):
            raise ConfigError("sources.journald is set but the `journalctl` command was not found")
        self.units = [u for u in units if u != "*"]
        self.cursor = positions.get("journald", {}).get("cursor", "")
        self.own_unit = _own_unit()

    def run(self, submit: Submit, stop: threading.Event) -> None:
        while not stop.is_set():
            start = [f"--after-cursor={self.cursor}"] if self.cursor else ["--lines=1000"]
            command = ["journalctl", "--follow", "--output=json", *start, *(f"--unit={u}" for u in self.units)]
            proc = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, bufsize=0)
            threading.Thread(target=lambda p=proc: (stop.wait(), p.terminate()), daemon=True).start()
            log.info("following the systemd journal%s", f" ({', '.join(self.units)})" if self.units else "")
            rest = b""
            while data := proc.stdout.read(65536):
                *done, rest = (rest + data).split(b"\n")
                self._send(done, submit, stop)
            error = proc.stderr.read().decode("utf-8", "replace").strip()
            proc.wait()
            if not stop.is_set():
                log.warning("journalctl ended: %s", error[:300] or "no reason given")
                stop.wait(RESCAN_SECONDS)

    def _send(self, raws: list[bytes], submit: Submit, stop: threading.Event) -> None:
        batches: dict[str, Batch] = {}
        cursor = ""
        for raw in raws:
            entry = parse_journal(raw)
            if entry is None:
                continue
            source, ts, line, cursor, unit = entry
            if line and not (unit and unit == self.own_unit):  # as a service, our own output lands in the journal too
                batch = batches.setdefault(source, Batch(source, [], []))
                batch.lines.append(line)
                batch.ts.append(ts)
        if not cursor:
            return
        batches = batches or {"": Batch("", [])}
        for i, batch in enumerate(batches.values(), 1):
            if i == len(batches):  # the position is only reached once every source's lines are in
                batch.position = ("journald", {"cursor": cursor})
            while not submit(batch):
                if stop.is_set():
                    return
        self.cursor = cursor
