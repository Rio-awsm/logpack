"""Drain3 clustering: strip the timestamp, mask variable parts, mine templates with persisted state.

Level and [service] are kept in the mined text on purpose: Drain3 routes by the first
tokens, so `ERROR [api-gateway] ... 503` never merges with `INFO [api-gateway] ... 200`.
"""
import re
import sys
from typing import Iterator

from drain3 import TemplateMiner
from drain3.file_persistence import FilePersistence
from drain3.masking import MaskingInstruction
from drain3.template_miner_config import TemplateMinerConfig

from logpack import config

# Leading ISO-8601 timestamp; lines without one (docker, plain text) pass through untouched
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}[T ][\d:.,]+(?:Z|[+-]\d{2}:?\d{2})?\s+")

_L = r"((?<=[^A-Za-z0-9])|^)"  # token start
_R = r"((?=[^A-Za-z0-9])|$)"   # token end

# Applied in order: specific shapes first, plain integers last
MASKS = [
    (_L + r"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})" + _R, "UUID"),
    (_L + r"(\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3})" + _R, "IP"),
    (_L + r"(\d+(?:\.\d+)?(?:ms|s))" + _R, "DUR"),
    (_L + r"([0-9a-f]{8,})" + _R, "HEX"),
    (_L + r"(\d+\.\d+)" + _R, "FLOAT"),
    # Integers, except an HTTP status code (the number right before a duration) so 503 stays
    # readable, and except digits after a dot so versions like v1.2 stay intact
    (_L + r"(?<!\.)([\-\+]?\d+)" + _R + r"(?! <DUR>)", "NUM"),
]


def split_header(line: str) -> tuple[str | None, str]:
    """Return (timestamp or None, rest of the line)."""
    line = line.rstrip("\r\n")
    m = TIMESTAMP.match(line)
    return (m.group(0).strip(), line[m.end():]) if m else (None, line)


def strip_header(line: str) -> str:
    return split_header(line)[1]


def build_miner(reset: bool = False) -> TemplateMiner:
    if reset:
        config.DRAIN_STATE_PATH.unlink(missing_ok=True)
    cfg = TemplateMinerConfig()
    cfg.drain_sim_th = 0.4
    cfg.drain_depth = 4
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
