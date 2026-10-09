"""Ingest -> cluster -> store -> batch new templates -> cached LLM classification."""
import queue
import threading
import time
from collections import Counter
from dataclasses import dataclass
from typing import Iterator

from logpack import config, llm
from logpack.cluster import Clusterer, iter_lines


def iter_with_ticks(src: str, idle: float = 0.5) -> Iterator[str | None]:
    """Yield lines; for stdin also yield None after `idle` seconds of silence so batches still flush."""
    if src != "-":
        yield from iter_lines(src)
        return
    q: queue.Queue = queue.Queue(maxsize=10_000)
    done = object()

    def reader():
        for line in iter_lines(src):
            q.put(line)
        q.put(done)

    threading.Thread(target=reader, daemon=True).start()
    while True:
        try:
            item = q.get(timeout=idle)
        except queue.Empty:
            yield None
            continue
        if item is done:
            return
        yield item
from logpack.prompt import PromptBuilder
from logpack.store import Store, template_hash


@dataclass
class Call:
    system_hash: str
    batch: int
    usage: llm.Usage
    secs: float


class Pipeline:
    def __init__(self, reset: bool = False, forget: bool = False, use_llm: bool = True, log=print,
                 ttl: str = config.CACHE_TTL):
        self.ttl = ttl
        self.clusterer = Clusterer(reset=reset or forget)
        self.store = Store(reset=reset, forget=forget)
        self.use_llm = use_llm
        self.log = log
        self.calls: list[Call] = []
        self.stats: Counter = Counter()
        self.raw_chars = 0
        self.first_ts: dict[int, str] = {}  # cluster_id -> header/timestamp of its first line
        self.last_ts: dict[int, str] = {}  # cluster_id -> header/timestamp of its latest line
        # template_hash -> (name, severity, action, reason); kept in memory so other threads (the UI)
        # can read verdicts without touching this thread's SQLite connection
        self.verdicts: dict[str, tuple[str, str, str, str]] = {
            r[0]: tuple(r[1:]) for r in self.store.db.execute(
                "SELECT template_hash, name, severity, action, reason FROM analyses")}
        self.analyzed = self.verdicts  # membership checks read as "already analysed"
        self.on_classify = None  # optional callback(batch_size) fired before each LLM call
        known = [r for r in self.store.patterns() if r["name"]]
        self.prompt = PromptBuilder([(r["cluster_id"], r["template"], r["name"], r["severity"], r["action"])
                                     for r in known], ttl=ttl)
        # clusters that already have a verdict: a new verdict for them counts as a re-classification
        self.classified_cids: set[int] = {r["cluster_id"] for r in known}
        # cluster_id -> wall time it became pending; leftovers from earlier runs are due immediately
        self.pending: dict[int, float] = {r["cluster_id"]: 0.0 for r in self.store.unanalyzed()}

    def feed(self, raw: str) -> dict | None:
        self.raw_chars += len(raw)
        r = self.clusterer.add(raw)
        if r is None:
            return None
        self.store.observe(r)
        if r["ts"]:
            self.first_ts.setdefault(r["cluster_id"], r["ts"])
            self.last_ts[r["cluster_id"]] = r["ts"]
        change = r["change_type"]
        if change != "none":
            self.stats[change] += 1
            if template_hash(r["template_mined"]) in self.analyzed:
                self.stats["served_from_store"] += 1
                self.pending.pop(r["cluster_id"], None)
            else:
                # (re)start the settle timer: Drain3 templates only ever generalise, so this always ends
                self.pending[r["cluster_id"]] = time.monotonic()
        return r

    def tick(self, final: bool = False) -> None:
        """Classify pending templates that have settled for BATCH_SECONDS (all of them when final)."""
        if not self.use_llm:
            return
        now = time.monotonic()
        due = sorted(cid for cid, t in self.pending.items() if final or now - t >= config.BATCH_SECONDS)
        for i in range(0, len(due), config.BATCH_SIZE):
            self._classify(due[i:i + config.BATCH_SIZE])

    def _classify(self, cids: list[int]) -> None:
        items = []
        for cid in cids:
            tpl = self.clusterer.template(cid)
            if tpl is None or template_hash(tpl) in self.analyzed:
                self.pending.pop(cid, None)  # gone, or this exact template was analysed already
            else:
                items.append((cid, tpl))
        if not items:
            return

        if self.on_classify:
            self.on_classify(len(items))
        system_hash = self.prompt.system_hash
        t0 = time.perf_counter()
        verdicts, usage = llm.classify(items, self.prompt.messages(items))
        self.calls.append(Call(system_hash, len(items), usage, time.perf_counter() - t0))

        templates = dict(items)
        for v in verdicts:
            tpl = templates[v.id]
            if template_hash(tpl) in self.analyzed:
                continue  # duplicate id in the reply
            self.store.save_analysis(tpl, v.name, v.severity, v.action, v.reason)
            self.verdicts[template_hash(tpl)] = (v.name, v.severity, v.action, v.reason)
            self.prompt.add_analyzed(v.id, tpl, v.name, v.severity, v.action)
            self.pending.pop(v.id, None)
            self.stats["reclassified" if v.id in self.classified_cids else "classified"] += 1
            self.classified_cids.add(v.id)

        missing = len(items) - len(verdicts)
        hit = usage.cached / usage.prompt if usage.prompt else 0
        self.log(f"call {len(self.calls):>2} | sys {system_hash} | batch {len(items):>2} | prompt {usage.prompt:>5} "
                 f"| cached {usage.cached:>5} ({hit:4.0%}) | out {usage.output:>5} | {self.calls[-1].secs:4.1f}s"
                 + (f" | {missing} missing, retry next tick" if missing else ""))

    def close(self, final: bool = True) -> None:
        """final=False (e.g. quitting the UI) skips the last LLM pass; pending patterns are picked up next run."""
        if final:
            self.tick(final=True)
            if self.pending:  # one retry pass for verdicts the model skipped
                self.tick(final=True)
        self.clusterer.save()
        self.store.close()
