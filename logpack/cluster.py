"""Drain3 clustering: normalise each line (ANSI, JSON, header), mask variables, mine templates.

Level and [service] are kept in the mined text on purpose: Drain3 routes by the first
tokens, so `ERROR [api-gateway] ... 503` never merges with `INFO [api-gateway] ... 200`.
"""
import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from drain3 import TemplateMiner
from drain3.persistence_handler import PersistenceHandler
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

from logpack import config

log = logging.getLogger("logpack")

# Leading headers (timestamp, host, pid...) for common formats, tried in order; the first match is
# stripped. Drain3 routes on the first tokens, so a header left in place splits one message into
# one pattern per day/host. Lines matching none pass through untouched. A group named `lvl` holds a
# level that would be lost with the header.
_ISO = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,:]\d+)?"
_TZ = r"(?: ?(?:Z|UTC|GMT|[+-]\d{2}:?\d{2}))?"
HEADERS = [re.compile("^" + p) for p in (
    rf"{_ISO}{_TZ} (?:stdout|stderr) [FP] ",                                          # Kubernetes (CRI) log files
    r"\S+\.log\S* \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \d+\s+",                    # OpenStack: file ISO pid
    r"\S+ \d{10} \d{4}\.\d{2}\.\d{2} \S+ \d{4}-\d{2}-\d{2}-\d{2}\.\d{2}\.\d{2}\.\d+ \S+\s+",  # BGL / RAS
    rf"{_ISO} [A-Z]{{3,5}} \[\d+\](?: \S+@\S+)?\s+",                                  # PostgreSQL: ISO zone [pid]
    rf"{_ISO}{_TZ}\s+",                                                               # ISO-8601 / RFC 3339
    rf"\[{_ISO}: (?P<lvl>[A-Z]+)/[^\]]+\]\s+",                                        # Celery
    rf"\[{_ISO}{_TZ}\]\s+(?:\[\d+\]\s+)?",                                           # Kafka, gunicorn, Laravel
    r"\[\d{2}/[A-Z][a-z]{2}/\d{4} \d{2}:\d{2}:\d{2}\]\s+",                           # Django runserver
    r"\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)?\s+",                             # nginx error log, Go log
    r"[A-Z][a-z]{2} +\d{1,2} \d{2}:\d{2}:\d{2} \S+\s+",                               # syslog: Jun 14 15:16:01 host
    r"\[[A-Z][a-z]{2} [A-Z][a-z]{2} +\d{1,2} \d{2}:\d{2}:\d{2}(?:\.\d+)? \d{4}\]\s+",  # Apache error log
    r"\d+:[XCSM] \d{2} [A-Z][a-z]{2} \d{4} \d{2}:\d{2}:\d{2}\.\d{3} (?P<lvl>[.*#-]) ",  # Redis, Valkey
    r"(?P<lvl>[IWEF])\d{4} \d{2}:\d{2}:\d{2}\.\d+\s+\d+ ",                            # klog: Kubernetes components
    r"\d{6} \d{6} \d+\s+",                                                            # HDFS: yymmdd hhmmss pid
    r"\d{2}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}\s+",                                        # Spark / Hadoop
    r"\[\d{2}\.\d{2} \d{2}:\d{2}:\d{2}\]\s+",                                         # Proxifier
    r"\d{8}-\d{1,2}:\d{1,2}:\d{1,2}:\d{1,3}\|",                                       # HealthApp
    r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\s+\d+\s+\d+\s+",                           # Android logcat
    r"\d{10}(?:\.\d+|\d{3})?\s+",                                                     # epoch seconds / millis
)]
SHORT_LEVELS = {"I": "INFO", "W": "WARN", "E": "ERROR", "F": "FATAL", "#": "WARN", "*": "NOTICE", "-": "INFO", ".": "DEBUG"}
# What `docker compose logs`, `kubectl logs --prefix` and `pm2 logs` put before each line
PREFIX = re.compile(r"^(?:[\w.-]+\s+\| |\d+\|[\w.-]+\s*\| |\[pod/\S+\] )")
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")  # log text must never drive the reader's terminal
# Credentials are removed before mining, so they never reach the database, the dashboard or the LLM
SECRETS = [
    (re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <SECRET>"),
    (re.compile(r"""(?i)((?:password|passwd|pwd|secret|token|api[_-]?key|access[_-]?key|authorization|cookie)["']?\s*[=:]\s*)"""
                r"""(?!<SECRET>|(?:bearer|basic) <SECRET>)("[^"]*"|'[^']*'|[^\s,;&"']+)"""), r"\1<SECRET>"),
    (re.compile(r"(\w+://[^\s:/@]+:)[^\s@/]+@"), r"\1<SECRET>@"),  # postgres://user:password@host
]
# Access logs carry no level, so the status class is put first for Drain3 to route 5xx apart from 2xx
ACCESS_STATUS = re.compile(r'"[A-Z]+ \S+ HTTP/[\d.]+" ([1-5])\d\d(?: |$)')
HAPROXY_STATUS = re.compile(r" (?:-?\d+/){4}\+?-?\d+ ([1-5])\d\d ")
ACCESS_TIME = re.compile(r"\[(\d{2}/\w{3}/\d{4}:\d{2}:\d{2}:\d{2}[^\]]*)\]")
HTTP_CLASS = {"1": "HTTP_INFO", "2": "HTTP_OK", "3": "HTTP_REDIRECT", "4": "HTTP_CLIENT_ERROR", "5": "HTTP_SERVER_ERROR"}
LEVELS = {"TRACE", "DEBUG", "INFO", "NOTICE", "WARN", "WARNING", "ERROR", "ERR", "SEVERE", "FATAL",
          "CRITICAL", "CRIT", "ALERT", "EMERG", "FAILURE", "PANIC",
          "TRC", "DBG", "INF", "WRN", "FTL", "TRCE", "DBUG", "FAIL"}  # zerolog, Serilog, .NET
URGENT = {"ERROR", "ERR", "SEVERE", "FATAL", "CRITICAL", "CRIT", "ALERT", "EMERG", "FAILURE", "PANIC", "FTL", "FAIL",
          "HTTP_SERVER_ERROR"}
EXCEPTION = re.compile(r"Traceback \(|panic: |Caused by: |Unhandled |[\w.$]+(?:Error|Exception)\b")
LEVEL_SCAN = 4
LOGFMT = re.compile(r'([\w.@-]+)=("(?:[^"\\]|\\.)*"|[^\s"]*)(?:\s+|$)')
JSON_TS = ("ts", "time", "timestamp", "@timestamp", "t", "date")
JSON_LEVEL = ("level", "severity", "lvl", "levelname", "log.level", "s")
JSON_MSG = ("msg", "message", "event", "log")
JSON_STATUS = ("status", "status_code", "statusCode", "http_status", "DownstreamStatus")
PINO_LEVELS = {10: "TRACE", 20: "DEBUG", 30: "INFO", 40: "WARN", 50: "ERROR", 60: "FATAL"}
# Added by log shippers around the original line; they say where it came from, not what happened
JSON_SHIPPER = ("source_type", "stream", "file", "container_id", "container_name", "container_image",
                "container_created_at", "image", "label", "docker", "kubernetes", "hostname", "pid", "agent", "ecs",
                "input", "log_processed", "logtag", "_p")

_L = r"((?<=[^A-Za-z0-9])|^)"  # token start
_R = r"((?=[^A-Za-z0-9])|$)"   # token end

# Applied in order: specific shapes first, plain integers last
MASKS = [
    # Giant tokens (blobs, base64, 50k-char payloads) would bloat every prompt the template is in
    (r"\S{200,}", "LONG"),
    (_L + r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})" + _R, "UUID"),
    (_L + r"([\w.+-]+@[\w-]+\.[\w.-]+\w)" + _R, "EMAIL"),
    (_L + r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})" + _R, "IP"),
    (_L + r"((?:\d+(?:\.\d+)?(?:ns|us|\u00b5s|\u03bcs|ms|s|m|h))+)" + _R, "DUR"),
    (_L + r"(0x[0-9a-fA-F]+)" + _R, "HEX"),
    (_L + r"(\d+\.\d+(?:e[+-]?\d+)?)" + _R, "FLOAT"),
    (_L + r"((?=\d*[a-f])[0-9a-f]{8,})" + _R, "HEX"),
    # Integers, except an HTTP status code (the number right before a duration) so 503 stays
    # readable, and except digits after a dot so versions like v1.2 stay intact
    (_L + r"(?<!\.)([\-\+]?\d+)" + _R + r"(?! <DUR>)", "NUM"),
]


def _epoch_to_iso(ts: str | None) -> str | None:
    """Epoch seconds or milliseconds as ISO-8601; any other timestamp unchanged."""
    try:
        n = float(ts)
        n = n / 1000 if n > 1e11 else n
        return datetime.fromtimestamp(n, timezone.utc).isoformat(timespec="milliseconds") if n > 1e8 else ts
    except (TypeError, ValueError, OverflowError, OSError):
        return ts


def _load_record(line: str) -> dict | None:
    """The fields of a JSON object or a logfmt line, or None for ordinary text."""
    if line.startswith("{"):
        try:
            rec = json.loads(line)
        except (ValueError, RecursionError):
            return None
        return rec if isinstance(rec, dict) else None
    if "level=" in line or "lvl=" in line:
        pairs, end = [], 0
        for m in LOGFMT.finditer(line):
            if m.start() != end:
                return None
            value = m[2]
            pairs.append((m[1], value[1:-1].replace('\\"', '"') if value.startswith('"') else value))
            end = m.end()
        rec = dict(pairs)
        return rec if end == len(line) and ("msg" in rec or "message" in rec) else None
    return None


def _fields(rec: dict, prefix: str = "", depth: int = 0) -> Iterator[str]:
    """`key=value` for each field, nested ones as a.b=value, so one kind of record always has the same tokens."""
    for k, v in rec.items():
        if isinstance(v, dict) and v and depth < 4:
            if not k.lower().endswith("headers"):  # HTTP headers differ per client, and carry credentials
                yield from _fields(v, f"{prefix}{k}.", depth + 1)
        else:
            yield f"{prefix}{k}={v if isinstance(v, str) else json.dumps(v, separators=(',', ':'))}"


def _flatten(rec: dict) -> tuple[str | None, str]:
    """{"ts":..,"level":"info","msg":"x","k":1} -> (ts, 'INFO x k=1')"""
    def pick(keys, accept):
        for k in keys:
            if k in rec and (value := accept(rec[k])) is not None:
                del rec[k]
                return value

    def as_ts(v):
        if isinstance(v, dict):
            v = v.get("$date")  # MongoDB
        return _epoch_to_iso(str(v)) if isinstance(v, (str, int, float)) else None

    def as_level(v):
        if isinstance(v, int):
            return PINO_LEVELS.get(v)  # pino, bunyan
        if isinstance(v, str) and v:
            return SHORT_LEVELS.get(v, v.upper()) if len(v) > 1 or v in "IWEF" else None
        return None

    ts, level = pick(JSON_TS, as_ts), pick(JSON_LEVEL, as_level)
    msg = pick(JSON_MSG, lambda v: v if isinstance(v, str) else None)
    status = next((rec[k] for k in JSON_STATUS if k in rec), None)
    if msg is not None:
        if "source_type" in rec:
            rec.pop("host", None)  # Vector: the machine it runs on
        for key in JSON_SHIPPER + (JSON_TS if ts else ()):  # Fluent Bit adds `date` next to the original `time`
            rec.pop(key, None)
        inner_ts, msg = split_header(msg)  # docker json-file: {"log": "<a whole log line>\n", ...}
        ts = inner_ts or ts  # the application's own time beats the shipper's
        if level and msg.split(" ", 1)[0].strip("[]<>:-").upper() in LEVELS | set(HTTP_CLASS.values()):
            level = None  # the message already leads with one
    kv = " ".join(_fields(rec))
    text = " ".join(p for p in (level, msg and msg.strip(), kv) if p)
    if str(status).isdigit() and 100 <= int(status) <= 599:  # structured access logs, like the text ones below
        text = f"{HTTP_CLASS[str(status)[0]]} {text}"
    return ts, " ".join(text.split("\n"))


def _level(token: str) -> str:
    """The level a token names: ERROR, [error], ERROR:, [core:error], production.ERROR: ... or ""."""
    word = token.strip("[]<>:-\t").upper()
    if word in LEVELS:
        return word
    last = re.split(r"[:.]", word)[-1]
    return last if last in LEVELS and len(word) < 40 else ""


def is_urgent(template: str) -> bool:
    """Whether a pattern calls itself an error; such patterns are classified first."""
    if EXCEPTION.match(template):
        return True
    return any(t in URGENT or _level(t) in URGENT for t in template.split(" ", 2)[:2])  # the level is up front by now


def _hoist_level(line: str) -> str:
    """Move a level word found in the first LEVEL_SCAN tokens to the front.

    Drain3 routes only on the first depth-3 tokens; everything after is compared by similarity, so
    `RAS KERNEL FATAL x` and `RAS KERNEL INFO x` would merge. Up front, the level always routes.
    """
    tokens = line.split(" ")
    for i, tok in enumerate(tokens[:LEVEL_SCAN]):
        if _level(tok):
            return line if i == 0 else " ".join([tok] + tokens[:i] + tokens[i + 1:])
    return line


def split_header(line: str) -> tuple[str | None, str]:
    """Normalise one raw line: return (header/timestamp or None, message to mine)."""
    line = CONTROL.sub(" ", ANSI.sub("", line.rstrip("\r\n")))
    line = PREFIX.sub("", line, count=1)
    ts, level = None, ""
    for _ in range(2):  # a shipper's or syslog's header may sit in front of the application's own
        m = next((m for h in HEADERS if (m := h.match(line))), None)
        if m is None:
            break
        ts, line = m.group(0).strip(), line[m.end():]
        lvl = m.groupdict().get("lvl")
        level = SHORT_LEVELS.get(lvl, lvl) if lvl else level
    rec = _load_record(line.strip())
    if rec is not None:
        inner_ts, text = _flatten(rec)
        return inner_ts or ts, text
    line = f"{level} {line}" if level else _hoist_level(line)
    status = ACCESS_STATUS.search(line) or HAPROXY_STATUS.search(line)
    if status:
        if ts is None:  # access logs keep their time in brackets mid-line: [10/Oct/2026:14:13:20 +0000]
            stamp = ACCESS_TIME.search(line)
            ts = stamp.group(1) if stamp else None
        # digit-free word: Drain3 turns any token containing a digit into <*>
        line = f"{HTTP_CLASS[status.group(1)]} {line}"
    return ts, line


ZONED = re.compile(r"\d{2}:\d{2}:\d{2}(?:[.,]\d+)? ?(?:Z|UTC|GMT|[+-]\d{2}:?\d{2})(?![\w:])")


def moment(ts: str | None) -> datetime | None:
    """The point in time a log timestamp means, in local time; None if it does not name its time zone or its day."""
    m = ZONED.search(ts or "")
    if not m:
        return None
    text = re.sub(r" ?(?:Z|UTC|GMT)$", "+0000", ts[:m.end()].strip().lstrip("[")).replace(",", ".")
    try:
        if "/" in text:
            return datetime.strptime(text, "%d/%b/%Y:%H:%M:%S %z").astimezone()
        return datetime.fromisoformat(text.replace(" +", "+").replace(" -", "-")).astimezone()
    except (ValueError, OSError, OverflowError):
        return None


def redact(message: str) -> str:
    for pattern, replacement in SECRETS:
        message = pattern.sub(replacement, message)
    return message


CONTINUATION = {"change_type": "continuation"}  # an indented line: the rest of a stack trace, SQL statement or dump


class AtomicFile(PersistenceHandler):
    """Drain3 state on disk, replaced in one step so a crash mid-write cannot corrupt it."""

    def __init__(self, path: Path):
        self.path = path

    def save_state(self, state: bytes) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_bytes(state)
        os.replace(tmp, self.path)

    def load_state(self) -> bytes | None:
        return self.path.read_bytes() if self.path.exists() else None


class Miner(TemplateMiner):
    def get_snapshot_reason(self, change_type, cluster_id):
        return None  # saved by Pipeline.checkpoint(), together with the database


def build_miner(state_path: Path | None) -> TemplateMiner:
    cfg = TemplateMinerConfig()
    cfg.drain_sim_th = config.DRAIN_SIM_TH
    cfg.drain_depth = config.DRAIN_DEPTH
    cfg.drain_max_clusters = config.MAX_PATTERNS
    cfg.parametrize_numeric_tokens = True
    cfg.masking_instructions = [MaskingInstruction(p, name) for p, name in MASKS]
    cfg.mask_prefix, cfg.mask_suffix = "<", ">"
    cfg.snapshot_compress_state = True
    return Miner(persistence_handler=AtomicFile(state_path) if state_path else None, config=cfg)


def iter_lines(src: str) -> Iterator[str]:
    """Yield raw lines from a file path, or from stdin when src is '-'."""
    if src == "-":
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        yield from sys.stdin
    else:
        with open(src, encoding="utf-8", errors="replace") as f:
            yield from f


class Clusterer:
    def __init__(self, state_path: Path | None = None, reset: bool = False):
        if reset and state_path:
            state_path.unlink(missing_ok=True)
        self.lost_state = False
        try:
            self.miner = build_miner(state_path)
        except Exception as e:  # unreadable state: starting over beats refusing to start
            log.warning("pattern state in %s is unreadable (%s); starting with no patterns", state_path, e)
            state_path.replace(state_path.with_suffix(".corrupt"))
            self.lost_state = True
            self.miner = build_miner(state_path)
        self.lines = 0

    def add(self, raw: str) -> dict | None:
        """Mine one line; the Drain3 result plus 'ts' (log timestamp, or None), or CONTINUATION."""
        ts, msg = split_header(raw[: config.MAX_LINE_CHARS])
        if not msg.strip():
            return None
        self.lines += 1
        if msg[0] in " \t":
            return CONTINUATION
        return {**self.miner.add_log_message(redact(msg)), "ts": ts}

    def clusters(self) -> list:
        return list(self.miner.drain.clusters)

    def template(self, cluster_id: int) -> str | None:
        cl = self.miner.drain.id_to_cluster.get(cluster_id)
        return cl.get_template() if cl else None

    def save(self):
        if self.miner.persistence_handler:
            self.miner.save_state("checkpoint")
