"""Drain3 clustering: normalise each line (ANSI, JSON, header), mask variables, mine templates.

Level and [service] are kept in the mined text on purpose: Drain3 routes by the first
tokens, so `ERROR [api-gateway] ... 503` never merges with `INFO [api-gateway] ... 200`.
"""
import json
import re
import sys
from typing import Iterator

from drain3 import TemplateMiner
from drain3.file_persistence import FilePersistence
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

from logpack import config

# Leading headers (timestamp, host, pid...) for common formats, tried in order; the first match is
# stripped. Drain3 routes on the first tokens, so a header left in place splits one message into
# one pattern per day/host. Lines matching none pass through untouched.
HEADERS = [re.compile("^" + p) for p in (
    r"\S+\.log\S* \d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d+ \d+\s+",                    # OpenStack: file ISO pid
    r"\S+ \d{10} \d{4}\.\d{2}\.\d{2} \S+ \d{4}-\d{2}-\d{2}-\d{2}\.\d{2}\.\d{2}\.\d+ \S+\s+",  # BGL / RAS
    r"\d{4}-\d{2}-\d{2}[T ][\d:.,]+(?:Z|[+-]\d{2}:?\d{2})?\s+",                       # ISO-8601 / RFC 3339
    r"[A-Z][a-z]{2} +\d{1,2} \d{2}:\d{2}:\d{2} \S+\s+",                               # syslog: Jun 14 15:16:01 host
    r"\[[A-Z][a-z]{2} [A-Z][a-z]{2} +\d{1,2} \d{2}:\d{2}:\d{2}(?:\.\d+)? \d{4}\]\s+",  # Apache error log
    r"\d{6} \d{6} \d+\s+",                                                            # HDFS: yymmdd hhmmss pid
    r"\d{2}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}\s+",                                        # Spark / Hadoop
    r"\[\d{2}\.\d{2} \d{2}:\d{2}:\d{2}\]\s+",                                         # Proxifier
    r"\d{8}-\d{1,2}:\d{1,2}:\d{1,2}:\d{1,3}\|",                                       # HealthApp
    r"\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3}\s+\d+\s+\d+\s+",                           # Android logcat
    r"\d{10}(?:\.\d+|\d{3})?\s+",                                                     # epoch seconds / millis
)]
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Access logs carry no level, so the status class is put first for Drain3 to route 5xx apart from 2xx
ACCESS_STATUS = re.compile(r'"[A-Z]+ \S+ HTTP/[\d.]+" ([1-5])\d\d ')
ACCESS_TIME = re.compile(r"\[(\d{2}/\w{3}/\d{4}:\d{2}:\d{2}:\d{2} [+-]\d{4})\]")
HTTP_CLASS = {"1": "HTTP_INFO", "2": "HTTP_OK", "3": "HTTP_REDIRECT", "4": "HTTP_CLIENT_ERROR", "5": "HTTP_SERVER_ERROR"}
LEVELS = {"TRACE", "DEBUG", "INFO", "NOTICE", "WARN", "WARNING", "ERROR", "ERR", "SEVERE", "FATAL",
          "CRITICAL", "CRIT", "ALERT", "EMERG", "FAILURE"}
LEVEL_SCAN = 4
JSON_TS = ("ts", "time", "timestamp", "@timestamp", "t")
JSON_LEVEL = ("level", "severity", "lvl", "levelname", "log.level")
JSON_MSG = ("msg", "message", "event", "log")

_L = r"((?<=[^A-Za-z0-9])|^)"  # token start
_R = r"((?=[^A-Za-z0-9])|$)"   # token end

# Applied in order: specific shapes first, plain integers last
MASKS = [
    # Giant tokens (blobs, base64, 50k-char payloads) would bloat every prompt the template is in
    (r"\S{200,}", "LONG"),
    (_L + r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})" + _R, "UUID"),
    (_L + r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})" + _R, "IP"),
    (_L + r"(\d+(?:\.\d+)?(?:ms|s))" + _R, "DUR"),
    (_L + r"(0x[0-9a-fA-F]+)" + _R, "HEX"),
    (_L + r"([0-9a-f]{8,})" + _R, "HEX"),
    (_L + r"(\d+\.\d+)" + _R, "FLOAT"),
    # Integers, except an HTTP status code (the number right before a duration) so 503 stays
    # readable, and except digits after a dot so versions like v1.2 stay intact
    (_L + r"(?<!\.)([\-\+]?\d+)" + _R + r"(?! <DUR>)", "NUM"),
]


def _flatten_json(line: str) -> tuple[str | None, str] | None:
    """{"ts":..,"level":"info","msg":"x","k":1} -> (ts, 'INFO x k=1'); None if not a JSON object."""
    try:
        rec = json.loads(line)
    except ValueError:
        return None
    if not isinstance(rec, dict):
        return None
    pick = lambda keys: next((str(rec.pop(k)) for k in keys if k in rec), None)
    ts, level, msg = pick(JSON_TS), pick(JSON_LEVEL), pick(JSON_MSG)
    if msg is not None and "\n" not in msg.strip() and msg.lstrip()[:1] != "{":
        inner_ts, msg = split_header(msg)  # docker json-file: {"log": "<a whole log line>\n", ...}
        ts = ts or inner_ts
    kv = " ".join(f"{k}={v if isinstance(v, str) else json.dumps(v, separators=(',', ':'))}" for k, v in rec.items())
    return ts, " ".join(p for p in (level and level.upper(), msg and msg.strip(), kv) if p)


def _hoist_level(line: str) -> str:
    """Move a level word found in the first LEVEL_SCAN tokens to the front.

    Drain3 routes only on the first depth-3 tokens; everything after is compared by similarity, so
    `RAS KERNEL FATAL x` and `RAS KERNEL INFO x` would merge. Up front, the level always routes.
    """
    tokens = line.split(" ")
    for i, tok in enumerate(tokens[:LEVEL_SCAN]):
        if tok.strip("[]<>:-").upper() in LEVELS:
            return line if i == 0 else " ".join([tok] + tokens[:i] + tokens[i + 1:])
    return line


def split_header(line: str) -> tuple[str | None, str]:
    """Normalise one raw line: return (header/timestamp or None, message to mine)."""
    line = ANSI.sub("", line.rstrip("\r\n"))
    if line.lstrip().startswith("{"):
        flat = _flatten_json(line.strip())
        if flat:
            return flat
    ts = None
    for h in HEADERS:
        m = h.match(line)
        if m:
            ts, line = m.group(0).strip(), line[m.end():]
            break
    line = _hoist_level(line)
    status = ACCESS_STATUS.search(line)
    if status and ts is None:  # access logs keep their time in brackets mid-line: [10/Oct/2026:14:13:20 +0000]
        stamp = ACCESS_TIME.search(line)
        ts = stamp.group(1) if stamp else None
    if status:  # digit-free word: Drain3 turns any token containing a digit into <*>
        line = f"{HTTP_CLASS[status.group(1)]} {line}"
    return ts, line


def strip_header(line: str) -> str:
    return split_header(line)[1]


def build_miner(reset: bool = False) -> TemplateMiner:
    if reset:
        config.DRAIN_STATE_PATH.unlink(missing_ok=True)
    cfg = TemplateMinerConfig()
    cfg.drain_sim_th = config.DRAIN_SIM_TH
    cfg.drain_depth = config.DRAIN_DEPTH
    cfg.parametrize_numeric_tokens = True
    cfg.masking_instructions = [MaskingInstruction(p, name) for p, name in MASKS]
    cfg.mask_prefix, cfg.mask_suffix = "<", ">"
    cfg.snapshot_interval_minutes = 1
    cfg.snapshot_compress_state = True
    return TemplateMiner(persistence_handler=FilePersistence(str(config.DRAIN_STATE_PATH)), config=cfg)


def iter_lines(src: str) -> Iterator[str]:
    """Yield raw lines from a file path, or from stdin when src is '-'."""
    if src == "-":
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
        yield from sys.stdin
    else:
        with open(src, encoding="utf-8", errors="replace") as f:
            yield from f


class Clusterer:
    def __init__(self, reset: bool = False):
        self.miner = build_miner(reset)
        self.lines = 0

    def add(self, raw: str) -> dict | None:
        """Mine one line; the Drain3 result plus 'ts' (log timestamp, or None)."""
        ts, msg = split_header(raw)
        if not msg.strip():
            return None
        self.lines += 1
        return {**self.miner.add_log_message(msg), "ts": ts}

    def clusters(self):
        return self.miner.drain.clusters

    def template(self, cluster_id: int) -> str | None:
        cl = self.miner.drain.id_to_cluster.get(cluster_id)
        return cl.get_template() if cl else None

    def save(self):
        self.miner.save_state("end_of_run")
