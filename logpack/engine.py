"""The always-on part: takes batches from every source, drives the pipeline and publishes its state.

One thread owns the Pipeline. Everyone else either submits batches or asks for a JSON-ready state, so any
number of dashboards can attach and detach without touching ingestion.
"""
import logging
import queue
import threading
import time
from collections import Counter, deque
from dataclasses import asdict

from logpack import config
from logpack.pipeline import Pipeline
from logpack.sources import Batch, Source
from logpack.store import template_hash

log = logging.getLogger("logpack")

STATE_SECONDS = 0.5
CHECKPOINT_SECONDS = 5.0
MAX_ROWS = 500  # patterns sent to a dashboard, worst and busiest first
QUIET_SECONDS = 600.0  # an alert pattern silent for this long is announced again when it comes back
RANK = {"critical": 3, "high": 2, "medium": 1, "low": 0}


class Engine:
    def __init__(self, pipeline: Pipeline, sources: list[Source]):
        self.p = pipeline
        self.sources = sources
        self.queue: queue.Queue[Batch] = queue.Queue(maxsize=200)
        self.stopping = threading.Event()
        self.failed: BaseException | None = None
        self._running = len(sources)
        self._source_threads: list[threading.Thread] = []
        self._running_lock = threading.Lock()
        self._finite = bool(sources) and all(s.finite for s in sources)
        self._status = "live"
        self._started = time.time()
        self._rates: deque[float] = deque([0.0] * 60, maxlen=60)
        self._rate_mark = (time.monotonic(), self.p.totals.lines)
        self._per_source: Counter = Counter()
        self._heard: dict[str, float] = {}  # source -> when its latest line arrived
        self._commands: queue.SimpleQueue = queue.SimpleQueue()
        self._events: deque[dict] = deque(maxlen=300)
        self._calls: deque[dict] = deque(maxlen=100)
        self._seq = 0
        self._announced: set[str] = set()
        self._state: dict = {}
        for p in self.p.patterns.values():
            self._per_source.update(p.sources)
            for name in p.sources:
                self._heard[name] = max(self._heard.get(name, 0.0), p.last_wall)
        self._announce_known()
        self._publish()
        self.thread = threading.Thread(target=self._run, name="logpack-engine", daemon=True)

    # ------------------------------------------------------------ any thread
    def start(self) -> "Engine":
        self.thread.start()
        for s in self.sources:
            t = threading.Thread(target=self._run_source, args=(s,), daemon=True, name=type(s).__name__)
            t.start()
            self._source_threads.append(t)
        return self

    def submit(self, batch: Batch, timeout: float = 5.0) -> bool:
        """Queue a batch; waits while the engine is behind. False if it could not be taken."""
        deadline = time.monotonic() + timeout
        while not self.stopping.is_set():
            try:
                self.queue.put(batch, timeout=0.2)
                return True
            except queue.Full:
                if time.monotonic() >= deadline:
                    break
        return False

    def state(self, since: int = 0) -> dict:
        """The latest state; events and calls only if newer than sequence number `since`."""
        s = self._state  # replaced as a whole by the engine thread, never modified
        return {**s, "events": [e for e in s["events"] if e["seq"] > since],
                "calls": [c for c in s["calls"] if c["seq"] > since]}

    def mark(self, cid: int, action: str) -> None:
        """A person's opinion of a pattern: alert, watch or ignore. Shows up in the next state."""
        if action not in ("alert", "watch", "ignore"):
            raise ValueError("action must be alert, watch or ignore")
        self._commands.put(lambda: self.p.mark(cid, action))

    def stop(self) -> None:
        """Stop reading, process what is queued, save and close."""
        self.stopping.set()
        if self.thread.is_alive():
            self.thread.join(30)
        deadline = time.monotonic() + 4
        for t in self._source_threads:  # they may have programs of their own to end
            t.join(max(0.0, deadline - time.monotonic()))

    # ------------------------------------------------------------ source threads
    def _run_source(self, source: Source) -> None:
        try:
            source.run(self.submit, self.stopping)
        except Exception:
            log.exception("%s stopped", type(source).__name__)
        finally:
            with self._running_lock:
                self._running -= 1

    # ------------------------------------------------------------ engine thread
    def _run(self) -> None:
        try:
            self._loop()
        except BaseException as e:
            log.exception("engine stopped")
            self.failed, self._status = e, "error"
            self._state = {**self._state, "status": "error", "llm": {"state": "error", "detail": f"engine stopped: {e}"}}
        finally:
            self.stopping.set()

    def _loop(self) -> None:
        next_state = next_checkpoint = 0.0
        while True:
            try:
                self._feed(self.queue.get(timeout=0.1))
            except queue.Empty:
                if self.stopping.is_set():
                    break
                if self._finite and not self._running and self._status == "live":
                    self._finish_replay()
            self._obey()
            self.p.tick()
            now = time.monotonic()
            if now >= next_state:
                next_state = now + STATE_SECONDS
                self._publish()
            if now >= next_checkpoint:
                next_checkpoint = now + CHECKPOINT_SECONDS
                self.p.checkpoint()
        self.p.close()

    def _obey(self) -> None:
        while True:
            try:
                self._commands.get_nowait()()
            except queue.Empty:
                return
            self._announce_known()
            self._publish()

    def _finish_replay(self) -> None:
        self._status = "finishing"
        while self.p.client and (self.p.pending or self.p._request) and not self.stopping.is_set():
            self._obey()
            self.p.tick(final=True)
            self._publish()
            if not self.p._request and (self.p.error or self.p.llm_state[0] == "limited"):
                break
            time.sleep(0.1)
        self._status = "done"

    def _feed(self, batch: Batch) -> None:
        fed = 0
        for i, line in enumerate(batch.lines):
            try:
                seen = self.p.feed(line, batch.source, batch.ts[i] if batch.ts else None)
            except Exception:  # one odd line must not stop everything else
                log.exception("skipped a line from %s that could not be processed", batch.source)
                continue
            if seen is None:
                continue
            fed += 1
            cid, previous = seen
            if previous and time.time() - previous > QUIET_SECONDS:
                verdict = self.p.verdict(cid)
                if verdict and verdict[2] == "alert":
                    self._event(cid, "back")
        if fed:
            self._per_source[batch.source] += fed
            self._heard[batch.source] = time.time()
        if batch.position:
            self.p.offsets[batch.position[0]] = batch.position[1]

    def _next(self) -> int:
        self._seq += 1
        return self._seq

    def _event(self, cid: int, kind: str) -> None:
        p, (name, severity, action, _) = self.p.patterns[cid], self.p.verdict(cid)
        self._events.append({"seq": self._next(), "kind": kind, "name": name, "severity": severity, "action": action,
                             "count": p.count, "ts": p.first_ts if kind == "new" else p.last_ts,
                             "sources": sorted(p.sources)})

    def _announce_known(self) -> None:
        """Add an event for every watch/alert verdict that has none yet, oldest first."""
        fresh = []
        for cid, p in self.p.patterns.items():
            h = template_hash(self.p.templates[cid])
            v = self.p.verdicts.get(h)
            if v and v[2] in ("watch", "alert") and h not in self._announced:
                self._announced.add(h)
                fresh.append((p.first_ts, cid))
        for _, cid in sorted(fresh):
            self._event(cid, "new")

    def _publish(self) -> None:
        now, lines = time.monotonic(), self.p.totals.lines
        t_last, n_last = self._rate_mark
        if now - t_last >= 1.0:
            self._rates.append((lines - n_last) / (now - t_last))
            self._rate_mark = (now, lines)
        if self.p.new_calls:
            self._calls.extend({"seq": self._next(), **asdict(c)} for c in self.p.new_calls)
            self.p.new_calls.clear()
            self._announce_known()
        elif self.p.totals.served_from_store:
            self._announce_known()  # a known template can show up without any LLM call

        rows, severities, severity_lines = [], Counter(), Counter()
        for cid, p in self.p.patterns.items():
            name, severity, action, reason = self.p.verdict(cid) or (None, None, None, None)
            severities[severity or "pending"] += 1
            severity_lines[severity or "pending"] += p.count
            rows.append({"cid": cid, "count": p.count, "template": self.p.templates[cid][:config.MAX_LINE_CHARS // 8],
                         "name": name, "severity": severity, "action": action, "reason": reason,
                         "first_ts": p.first_ts, "last_ts": p.last_ts, "last_wall": p.last_wall, "sources": dict(p.sources)})
        rows.sort(key=lambda r: (-RANK.get(r["severity"], -1), -r["count"]))
        state, detail = self.p.llm_state
        client = self.p.client
        self._state = {
            "status": self._status, "now": time.time(), "started": self._started, "since": self.p.totals.since,
            "model": client.model if client else "", "llm": {"state": state, "detail": detail},
            "rate": self._rates[-1], "rates": list(self._rates), "queued": self.queue.qsize(),
            "caching": client.cache_summary() if client and client.profile.probed else "",
            "budget": client.settings.max_calls_per_hour if client else 0,
            "sources": dict(self._per_source.most_common(50)), "heard": dict(self._heard),
            "connectors": [s.health for s in self.sources if hasattr(s, "health")], "severities": dict(severities), "severity_lines": dict(severity_lines),
            "metrics": asdict(self.p.metrics()), "rows": rows[:MAX_ROWS], "hidden_rows": max(0, len(rows) - MAX_ROWS),
            "events": list(self._events), "calls": list(self._calls), "seq": self._seq,
        }
