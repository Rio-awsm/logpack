"""Lines in, classified patterns out: cluster -> track -> batch new templates -> LLM verdicts.

Not thread-safe: one thread owns a Pipeline. Only the LLM request itself runs in a helper thread, so a
slow or dead endpoint never holds up ingestion.
"""
import logging
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path

from logpack import config, llm
from logpack.cluster import CONTINUATION, Clusterer, is_urgent, moment
from logpack.metrics import Metrics, Totals
from logpack.prompt import PromptBuilder
from logpack.store import Pattern, Store, now_iso, template_hash

log = logging.getLogger("logpack")

MAX_ATTEMPTS = 3  # times a template may come back without a usable verdict before it is left alone
MAX_SOURCES = 50  # per pattern
BACKOFF_FIRST, BACKOFF_MAX = 10.0, 300.0
HUMAN = {"alert": "a problem", "watch": "something to watch", "ignore": "normal"}


@dataclass
class Call:
    """One finished LLM request, for the dashboard's call log."""
    n: int
    batch: int
    prompt: int
    cached: int
    output: int
    secs: float
    system_hash: str


class _Request(threading.Thread):
    """One classification request. A daemon thread, so quitting never waits for the network."""

    def __init__(self, client: llm.Client, items: list[tuple[int, str]], messages: list[dict], system_hash: str, ttl: int,
                 gap: float | None = None):
        super().__init__(daemon=True, name="logpack-llm")
        self.client, self.items, self.messages, self.system_hash, self.ttl, self.gap = client, items, messages, system_hash, ttl, gap
        self.verdicts: list[llm.Verdict] = []
        self.usage = llm.Usage()
        self.error: Exception | None = None
        self.secs = 0.0

    def run(self) -> None:
        try:
            if not self.client.profile.probed:
                self.client.probe(lambda msg: log.info("llm setup: %s", msg))
            t0 = time.perf_counter()
            self.verdicts, self.usage = self.client.classify(self.items, self.messages, self.ttl, self.gap)
            self.secs = time.perf_counter() - t0
        except Exception as e:  # reported by the pipeline, which decides when to retry
            self.error = e


def _error_text(body) -> str | None:
    """The message inside an error body: {"message"}, {"error": {"message"}} or a list of those."""
    while isinstance(body, list) and body:
        body = body[0]
    if isinstance(body, dict):
        inner = body.get("error")
        return _error_text(inner) if isinstance(inner, (dict, list)) else body.get("message") or inner
    return None


def describe_error(e: Exception) -> str:
    """One line a person can act on, for an LLM request that failed."""
    if status := getattr(e, "status_code", None):  # an answer with an error status, from either SDK
        hint = {401: "check the API key", 403: "the key may not use this model", 404: "check the base URL and model name",
                429: "rate limited or out of quota"}.get(status, "")
        text = " ".join(str(_error_text(e.body) or e.message).split())[:300]
        return f"HTTP {status}{f' ({hint})' if hint else ''}: {text}"
    return f"{type(e).__name__}: {' '.join(str(e).split())[:200]}"


class Pipeline:
    def __init__(self, data_dir: Path | None = None, client: llm.Client | None = None, ttl: int = config.CACHE_TTL_STREAM,
                 reset: bool = False, forget: bool = False):
        """data_dir None keeps everything in memory. client None clusters without classifying."""
        self.client, self.ttl = client, ttl
        self.store = Store(data_dir / "logpack.db" if data_dir else ":memory:", reset=reset, forget=forget)
        self.clusterer = Clusterer(data_dir / "drain3_state.bin" if data_dir else None, reset=reset or forget)

        self.templates: dict[int, str] = {}
        self.patterns: dict[int, Pattern] = {}
        for cid, (_, pattern) in self.store.patterns().items():
            tpl = self.clusterer.template(cid)
            if tpl is not None and not self.clusterer.lost_state:
                self.templates[cid], self.patterns[cid] = tpl, pattern
        self.offsets: dict[str, dict] = self.store.meta("offsets")
        self.totals = Totals.load(self.store.meta("totals"))
        self.totals.since = self.totals.since or now_iso()
        self.verdicts = self.store.verdicts()
        self.calls: deque[Call] = deque(maxlen=200)
        self.new_calls: list[Call] = []  # taken by the engine

        known = [(cid, tpl, v[0], v[1], v[2]) for cid, tpl in self.templates.items() if (v := self.verdict(cid))]
        self.prompt = PromptBuilder(known)
        self.classified_cids = {k[0] for k in known}  # a new verdict for one of these is a re-classification
        # cluster_id -> when it started waiting; leftovers from an earlier run are due at once
        self.pending = {cid: 0.0 for cid in self.templates if cid not in self.classified_cids}

        self._dirty: set[int] = set()
        self._stored = set(self.patterns)
        self._attempts: dict[int, int] = {}
        self._batch_size = config.BATCH_SIZE
        self._request: _Request | None = None
        self._cache_born: dict[str, float] = {}  # system hash -> when its explicit cache was created
        self._call_times: deque[float] = deque()
        self._called_at = 0.0
        self._backoff = 0.0
        self._retry_at = 0.0
        self.error = ""

    # ------------------------------------------------------------ ingest
    def verdict(self, cid: int) -> tuple[str, str, str, str] | None:
        return self.verdicts.get(template_hash(self.templates[cid]))

    def feed(self, raw: str, source: str = "", ts: str | None = None) -> tuple[int, float] | None:
        """Mine one line. Returns (cluster_id, when the pattern was last seen before), or None if it has no pattern."""
        r = self.clusterer.add(raw)
        if r is None:
            return None
        self.totals.lines += 1
        self.totals.raw_chars += len(raw)
        if r is CONTINUATION:  # part of the message before it; a pattern per stack frame would only cost calls
            return None
        # what the line says itself, unless only the source (Docker, journald) knows the time zone
        own = r["ts"] if r["ts"] and not (ts and moment(ts) and not moment(r["ts"])) else None
        cid, ts, wall = r["cluster_id"], own or ts or now_iso(), time.time()
        p = self.patterns.get(cid)
        if p is None:
            p = self.patterns[cid] = Pattern(0, ts, ts, 0.0)
        previous, p.count, p.last_ts, p.last_wall = p.last_wall, r["cluster_size"], ts, wall
        if source not in p.sources and len(p.sources) >= MAX_SOURCES:
            source = "(other)"  # e.g. one name per short-lived pod
        p.sources[source] = p.sources.get(source, 0) + 1
        self._dirty.add(cid)

        if r["change_type"] != "none":
            self.templates[cid] = r["template_mined"]
            self._attempts.pop(cid, None)
            if self.verdict(cid):
                self.totals.served_from_store += 1
                self.classified_cids.add(cid)
                self.pending.pop(cid, None)
            else:
                # (re)start the settle timer: Drain3 templates only ever generalise, so this always ends
                self.pending[cid] = time.monotonic()
        return cid, previous

    # ------------------------------------------------------------ classification
    @property
    def llm_state(self) -> tuple[str, str]:
        """(off | busy | error | limited | ok, detail)"""
        if self.client is None:
            return "off", "no LLM configured: patterns are grouped but not classified"
        if self._request:
            return "busy", f"classifying {len(self._request.items)}"
        if self.error:
            wait = max(0, round(self._retry_at - time.monotonic()))
            return "error", f"{self.error} (retry in {wait}s)"
        if self.pending and self._over_budget():
            return "limited", f"{self.client.settings.max_calls_per_hour} LLM calls per hour reached, new patterns wait"
        return "ok", ""

    def _over_budget(self) -> bool:
        now = time.monotonic()
        while self._call_times and now - self._call_times[0] > 3600:
            self._call_times.popleft()
        return len(self._call_times) >= self.client.settings.max_calls_per_hour

    def tick(self, final: bool = False) -> None:
        """Take in a finished request, then send the next batch of templates that have settled."""
        if self.client is None:
            return
        if self._request:
            if self._request.is_alive():
                return
            request, self._request = self._request, None
            self._finish(request)
        now = time.monotonic()
        if now < self._retry_at or not self.pending or self._over_budget():
            return
        items = []
        # errors first: right after connecting to a busy service hundreds of patterns wait at once
        for cid, since in sorted(self.pending.items(), key=lambda item: (not is_urgent(self.templates[item[0]]), item[0])):
            if not final and now - since < config.BATCH_SECONDS:
                continue
            tpl = self.clusterer.template(cid)
            if tpl is None or self.verdict(cid):
                del self.pending[cid]  # evicted, or this exact template got its verdict meanwhile
                continue
            items.append((cid, tpl))
            if len(items) >= self._batch_size:
                break
        if items:
            gap = now - self._called_at if self._called_at else None
            self._called_at = now
            self._call_times.append(now)
            self._request = _Request(self.client, items, self.prompt.messages(items), self.prompt.system_hash,
                                     self.ttl, gap)
            self._request.start()

    def finish(self, timeout: float = 600.0) -> None:
        """Classify everything still waiting; gives up on the first error."""
        deadline = time.monotonic() + timeout
        while self.client and (self.pending or self._request) and time.monotonic() < deadline:
            self.tick(final=True)
            if self._request:
                self._request.join(0.05)
            elif self.error or self._over_budget():
                return

    def _finish(self, r: _Request) -> None:
        if r.error is None or isinstance(r.error, llm.BadReply):
            self._account(r, r.error.usage if r.error else r.usage)
        if r.error is None:
            self.error, self._backoff, self._retry_at = "", 0.0, 0.0
            self._batch_size = min(config.BATCH_SIZE, self._batch_size * 2)
        else:
            bad_reply = isinstance(r.error, llm.BadReply)
            self.error = describe_error(r.error)
            self._backoff = BACKOFF_FIRST if bad_reply else min(BACKOFF_MAX, self._backoff * 2 or BACKOFF_FIRST)
            self._retry_at = time.monotonic() + self._backoff
            log.warning("LLM request failed, retry in %.0fs: %s", self._backoff, self.error)
            if not bad_reply:
                return
            self._batch_size = max(1, len(r.items) // 2)  # one template may be upsetting the model: isolate it
            if len(r.items) > 1:
                return

        templates = dict(r.items)
        for v in r.verdicts:
            tpl = templates.pop(v.id, None)
            if tpl is None or template_hash(tpl) in self.verdicts:
                continue  # a duplicate id in the reply, or a person was faster
            self.store.save_analysis(tpl, v.name, v.severity, v.action, v.reason, self.client.model)
            self.verdicts[template_hash(tpl)] = (v.name, v.severity, v.action, v.reason)
            self.prompt.add_analyzed(v.id, tpl, v.name, v.severity, v.action)
            if v.id in self.classified_cids:
                self.totals.reclassified += 1
            else:
                self.totals.classified += 1
            self.classified_cids.add(v.id)
            if self.templates.get(v.id) == tpl:  # else it changed while the request was running: ask again
                self.pending.pop(v.id, None)
        for cid in templates:  # no verdict came back
            self._attempts[cid] = self._attempts.get(cid, 0) + 1
            if self._attempts[cid] >= MAX_ATTEMPTS:
                self.pending.pop(cid, None)
                log.warning("no verdict after %d attempts, skipping: %s", MAX_ATTEMPTS, templates[cid][:200])

    def mark(self, cid: int, action: str) -> None:
        """Replace the verdict of a pattern by a person's. The model sees it from now on as a known pattern."""
        tpl = self.templates.get(cid)
        if tpl is None:
            return
        name, severity, was, reason = self.verdict(cid) or (" ".join(tpl.split())[:80], "medium", None, "")
        severity = {"ignore": "low", "watch": "medium", "alert": severity if severity in ("high", "critical") else "high"}[action]
        said = reason.partition(" The AI said: ")[2] or (f"{reason}" if was else "")
        reason = f"You marked this as {HUMAN[action]}." + (f" The AI said: {said}" if said else "")
        self.store.save_analysis(tpl, name, severity, action, reason, "you")
        self.verdicts[template_hash(tpl)] = (name, severity, action, reason)
        self.prompt.add_analyzed(cid, tpl, name, severity, action)
        self.classified_cids.add(cid)
        self.pending.pop(cid, None)

    def _account(self, r: _Request, usage: llm.Usage) -> None:
        t = self.totals
        t.calls += 1
        t.prompt += usage.prompt
        t.cached += usage.cached
        t.output += usage.output
        t.written += usage.written
        t.write_premium += usage.premium
        if usage.cached:
            self.client.profile.cache_works = True  # setup may have missed it, e.g. with a slow cache
        if self.client.cache_mode == "seconds" and usage.cached:
            ttl, now = self.ttl, time.monotonic()
            born = self._cache_born.get(r.system_hash)
            if born is None or now - born > ttl:  # new prompt, or the earlier cache has expired
                self._cache_born[r.system_hash] = now
                t.caches_created += 1
                t.creation_tokens += usage.cached
                t.storage_token_hours += usage.cached * ttl / 3600
        call = Call(t.calls, len(r.items), usage.prompt, usage.cached, usage.output, r.secs, r.system_hash)
        self.calls.append(call)
        self.new_calls.append(call)
        log.info("LLM call %d: %d patterns, %d prompt tokens (%d cached), %d output, %.1fs",
                 call.n, call.batch, call.prompt, call.cached, call.output, call.secs)

    # ------------------------------------------------------------ state
    def metrics(self) -> Metrics:
        settings = self.client.settings if self.client else config.LLMSettings()
        cpt = self.client.chars_per_token() if self.client else (llm.DEFAULT_CHARS_PER_TOKEN, False)
        return Metrics.build(self.totals, len(self.patterns), settings, cpt)

    def checkpoint(self) -> None:
        """Save everything. Drain3 state goes first: ids it knows but the database does not are harmless."""
        live = {cl.cluster_id for cl in self.clusterer.clusters()}
        for cid in [c for c in self.patterns if c not in live]:  # evicted by MAX_PATTERNS
            for table in (self.patterns, self.templates, self.pending, self._attempts):
                table.pop(cid, None)
            self.classified_cids.discard(cid)
        gone = list(self._stored - live)
        if self._dirty:
            self.clusterer.save()
        dirty = [(cid, self.templates[cid], self.patterns[cid]) for cid in self._dirty if cid in live]
        self.store.write(dirty, gone, {"totals": asdict(self.totals), "offsets": self.offsets})
        self._stored = (self._stored | {d[0] for d in dirty}) & live
        self._dirty.clear()

    def close(self) -> None:
        self.checkpoint()
        self.store.close()
