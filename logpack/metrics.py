"""Token, cost and cache metrics: what logpack actually spent vs sending the raw log.

Cost model (USD, prices in config):
- uncached input   (prompt - cached) x PRICE_INPUT
- cached input     cached x PRICE_CACHED
- output           output x PRICE_OUTPUT
- cache creation   conservative: the first call on each new system block pays PRICE_INPUT instead of
                   PRICE_CACHED for its cached tokens (Google doesn't publish a separate creation rate)
- cache storage    cached block tokens x TTL hours x PRICE_CACHE_STORAGE_PER_HOUR, per cache created

Raw baseline: every raw line sent as input once = raw_chars / chars_per_token, priced at PRICE_INPUT.
chars_per_token is calibrated against the real tokenizer with `python -m logpack.metrics --calibrate`.
"""
import argparse
import json
from dataclasses import asdict, dataclass
from datetime import datetime, timezone

from logpack import config

CALIBRATION_PATH = config.DATA_DIR / "calibration.json"
LEDGER_PATH = config.DATA_DIR / "cost_ledger.jsonl"  # every run, appended; never reset
DEFAULT_CHARS_PER_TOKEN = 3.5  # used until calibrated
CONTEXT_WINDOW = 1_048_576  # gemini-2.5-flash-lite input limit


def _ttl_hours(ttl: str) -> float:
    return float(ttl.rstrip("s")) / 3600


def load_chars_per_token() -> tuple[float, bool]:
    """(chars per token, calibrated?) for the configured model."""
    try:
        data = json.loads(CALIBRATION_PATH.read_text())
        return data[config.MODEL]["chars_per_token"], True
    except (OSError, KeyError, ValueError):
        return DEFAULT_CHARS_PER_TOKEN, False


def calibrate(src: str, n: int = 300) -> float:
    """Measure chars/token on n lines spread across src: (prompt_tokens with lines - without) / chars."""
    from logpack.llm import client

    lines = open(src, encoding="utf-8", errors="replace").readlines()
    sample = "".join(lines[:: max(1, len(lines) // n)][:n])

    def prompt_tokens(text: str) -> int:
        r = client.chat.completions.create(model=config.MODEL, max_tokens=1, temperature=0,
                                           messages=[{"role": "user", "content": "Reply OK.\n" + text}])
        return r.usage.prompt_tokens

    tokens = prompt_tokens(sample) - prompt_tokens("")
    cpt = len(sample) / tokens
    data = json.loads(CALIBRATION_PATH.read_text()) if CALIBRATION_PATH.exists() else {}
    data[config.MODEL] = {"chars_per_token": round(cpt, 3), "sample_chars": len(sample),
                          "sample_tokens": tokens, "source": src}
    CALIBRATION_PATH.write_text(json.dumps(data, indent=2))
    return cpt


@dataclass
class Metrics:
    lines: int
    patterns: int
    raw_chars: int
    raw_tokens: int
    calibrated: bool
    calls: int
    caches_created: int
    prompt: int
    cached: int
    output: int
    cost_uncached: float
    cost_cached: float
    cost_output: float
    cost_creation: float
    cost_storage: float
    served_from_store: int
    ttl: str

    @property
    def hit_rate(self) -> float:
        return self.cached / self.prompt if self.prompt else 0.0

    @property
    def cost(self) -> float:
        return self.cost_uncached + self.cost_cached + self.cost_output + self.cost_creation + self.cost_storage

    @property
    def cost_raw(self) -> float:
        return self.raw_tokens * config.PRICE_INPUT / 1e6

    @property
    def token_reduction(self) -> float:
        return self.raw_tokens / self.prompt if self.prompt else 0.0

    @property
    def cost_reduction(self) -> float:
        return self.cost_raw / self.cost if self.cost else 0.0

    @classmethod
    def from_pipeline(cls, p) -> "Metrics":
        cpt, calibrated = load_chars_per_token()
        prompt = sum(c.usage.prompt for c in p.calls)
        cached = sum(c.usage.cached for c in p.calls)
        output = sum(c.usage.output for c in p.calls)

        # first call on each distinct system block created that cache
        first_calls, seen = [], set()
        for c in p.calls:
            if c.usage.cached and c.system_hash not in seen:
                seen.add(c.system_hash)
                first_calls.append(c)
        creation_tokens = sum(c.usage.cached for c in first_calls)

        return cls(
            lines=p.clusterer.lines,
            patterns=len(p.clusterer.clusters()),
            raw_chars=p.raw_chars,
            raw_tokens=round(p.raw_chars / cpt),
            calibrated=calibrated,
            calls=len(p.calls),
            caches_created=len(first_calls),
            prompt=prompt,
            cached=cached,
            output=output,
            cost_uncached=(prompt - cached) * config.PRICE_INPUT / 1e6,
            cost_cached=cached * config.PRICE_CACHED / 1e6,
            cost_output=output * config.PRICE_OUTPUT / 1e6,
            cost_creation=creation_tokens * (config.PRICE_INPUT - config.PRICE_CACHED) / 1e6,
            cost_storage=creation_tokens * _ttl_hours(p.ttl) * config.PRICE_CACHE_STORAGE_PER_HOUR / 1e6,
            served_from_store=p.stats["served_from_store"],
            ttl=p.ttl,
        )

    def headline(self) -> list[str]:
        est = "" if self.calibrated else " (uncalibrated)"
        fit = " - exceeds the 1M context window" if self.raw_tokens > CONTEXT_WINDOW else ""
        compression = f"lines -> patterns : {self.lines:,} -> {self.patterns:,}  ({self.lines / max(self.patterns, 1):,.0f}x)"
        if not self.calls:
            return [compression,
                    f"tokens sent       : 0 vs ~{self.raw_tokens:,} raw est.{est}  "
                    f"(no LLM calls: every pattern already known, {self.served_from_store} served from store){fit}",
                    f"cost              : $0 vs ${self.cost_raw:.6f} raw"]
        return [
            compression,
            f"tokens sent       : {self.prompt:,} vs ~{self.raw_tokens:,} raw est.{est}  "
            f"({self.token_reduction:,.0f}x fewer){fit}",
            f"cache hit rate    : {self.hit_rate:.0%}  ({self.cached:,} of {self.prompt:,} prompt tokens, "
            f"{self.calls} call{'s' * (self.calls != 1)}, {self.caches_created} cache{'s' * (self.caches_created != 1)} created)",
            f"cost              : ${self.cost:.6f} vs ${self.cost_raw:.6f} raw  ({self.cost_reduction:,.0f}x cheaper)",
        ]

    def breakdown(self) -> list[str]:
        row = lambda label, detail, usd: f"  {label:<15} {detail:<38} ${usd:.6f}"
        return [
            row("uncached input", f"{self.prompt - self.cached:>9,} tok x ${config.PRICE_INPUT:.2f}/M", self.cost_uncached),
            row("cached input", f"{self.cached:>9,} tok x ${config.PRICE_CACHED:.2f}/M", self.cost_cached),
            row("output", f"{self.output:>9,} tok x ${config.PRICE_OUTPUT:.2f}/M", self.cost_output),
            row("cache creation", f"{self.caches_created:>9} new, at input price (conserv.)", self.cost_creation),
            row("cache storage", f"{self.ttl:>9} TTL x ${config.PRICE_CACHE_STORAGE_PER_HOUR:.2f}/M/hour", self.cost_storage),
            row("total", "", self.cost),
            row("raw baseline", f"{self.raw_tokens:>9,} tok x ${config.PRICE_INPUT:.2f}/M", self.cost_raw)
            + f"  ({self.raw_chars:,} chars / {self.raw_chars / max(self.raw_tokens, 1):.3f} per token)",
        ]


    def record(self, label: str) -> None:
        """Append this run to the cost ledger."""
        row = {"at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "label": label,
               "model": config.MODEL, **asdict(self), "cost": self.cost, "cost_raw": self.cost_raw}
        with open(LEDGER_PATH, "a", encoding="utf-8") as f:
            f.write(json.dumps(row) + "\n")


def ledger_totals() -> dict:
    rows = [json.loads(l) for l in open(LEDGER_PATH, encoding="utf-8")] if LEDGER_PATH.exists() else []
    return {"runs": len(rows), "calls": sum(r["calls"] for r in rows), "prompt": sum(r["prompt"] for r in rows),
            "cached": sum(r["cached"] for r in rows), "output": sum(r["output"] for r in rows),
            "cost": sum(r["cost"] for r in rows), "cost_raw": sum(r["cost_raw"] for r in rows)}


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="python -m logpack.metrics")
    ap.add_argument("--calibrate", metavar="LOGFILE", help="measure chars/token against the real tokenizer")
    ap.add_argument("--ledger", action="store_true", help="total cost of every recorded run")
    args = ap.parse_args()
    if args.ledger:
        t = ledger_totals()
        print(f"{t['runs']} runs | {t['calls']} LLM calls | prompt {t['prompt']:,} (cached {t['cached']:,}) | "
              f"output {t['output']:,} | logpack cost ${t['cost']:.6f} vs raw ${t['cost_raw']:.4f}")
    elif args.calibrate:
        print(f"{config.MODEL}: {calibrate(args.calibrate):.3f} chars per token -> {CALIBRATION_PATH}")
    else:
        cpt, ok = load_chars_per_token()
        print(f"{config.MODEL}: {cpt} chars per token ({'calibrated' if ok else 'default, not calibrated'})")
