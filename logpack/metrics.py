"""Token, cost and cache totals: what logpack spent, against sending the raw log instead.

Cost model (USD, prices per 1M tokens from the settings):
- uncached input   (prompt - cached) x price_input
- cached input     cached x price_cached (price_input when no cached price is set)
- output           output x price_output
- cache writes     where the endpoint reports them (Claude, GPT-5.6 and later, Qwen): a premium on top of the
                   input price, 25%, or 100% for Claude's one hour cache
- Gemini behind LiteLLM (cache mode "seconds") reports no writes. Conservative: the first call on each new
                   cache pays the full input price for its cached tokens, and storage is
                   cached tokens x lifetime x price_cache_storage_hour

Raw baseline: every raw line sent as input once = raw_chars / chars_per_token, at price_input.
"""
from dataclasses import dataclass, fields

from logpack.config import LLMSettings


@dataclass
class Totals:
    """Lifetime counters, saved with the patterns so they survive a restart."""
    since: str = ""
    lines: int = 0
    raw_chars: int = 0
    calls: int = 0
    prompt: int = 0
    cached: int = 0
    output: int = 0
    written: int = 0
    write_premium: float = 0.0
    caches_created: int = 0
    creation_tokens: int = 0
    storage_token_hours: float = 0.0
    served_from_store: int = 0
    classified: int = 0
    reclassified: int = 0

    @classmethod
    def load(cls, data: dict) -> "Totals":
        known = {f.name for f in fields(cls)}
        return cls(**{k: v for k, v in data.items() if k in known})


@dataclass(frozen=True)
class Metrics:
    lines: int
    patterns: int
    raw_tokens: int
    calibrated: bool
    calls: int
    caches_created: int
    prompt: int
    cached: int
    written: int
    output: int
    served_from_store: int
    priced: bool
    cost: float
    cost_raw: float

    @property
    def hit_rate(self) -> float:
        return self.cached / self.prompt if self.prompt else 0.0

    @property
    def token_reduction(self) -> float:
        return self.raw_tokens / self.prompt if self.prompt else 0.0

    @property
    def cost_reduction(self) -> float:
        return self.cost_raw / self.cost if self.cost else 0.0

    @classmethod
    def build(cls, t: Totals, patterns: int, llm: LLMSettings, chars_per_token: tuple[float, bool]) -> "Metrics":
        cpt, calibrated = chars_per_token
        raw_tokens = round(t.raw_chars / cpt)
        price_in, price_out = llm.price_input or 0.0, llm.price_output or 0.0
        price_cached = price_in if llm.price_cached is None else llm.price_cached
        cost = ((t.prompt - t.cached) * price_in + t.cached * price_cached + t.output * price_out
                + t.write_premium * price_in + t.creation_tokens * max(price_in - price_cached, 0.0)
                + t.storage_token_hours * llm.price_cache_storage_hour) / 1e6
        return cls(lines=t.lines, patterns=patterns, raw_tokens=raw_tokens, calibrated=calibrated, calls=t.calls,
                   caches_created=t.caches_created, prompt=t.prompt, cached=t.cached, written=t.written, output=t.output,
                   served_from_store=t.served_from_store, priced=llm.priced, cost=cost,
                   cost_raw=raw_tokens * price_in / 1e6)

    def headline(self) -> list[str]:
        est = "" if self.calibrated else " (rough estimate)"
        out = [f"lines -> patterns : {self.lines:,} -> {self.patterns:,}  ({self.lines / max(self.patterns, 1):,.0f}x)"]
        if not self.calls:
            out.append(f"tokens sent       : 0 vs ~{self.raw_tokens:,} raw{est}  "
                       f"(no LLM calls, {self.served_from_store} verdicts reused)")
            return out
        out.append(f"tokens sent       : {self.prompt:,} vs ~{self.raw_tokens:,} raw{est}  ({ratio(self.token_reduction)} fewer)")
        out.append(f"cache hit rate    : {self.hit_rate:.0%}  ({self.cached:,} of {self.prompt:,} prompt tokens, "
                   f"{self.calls} call{'s' * (self.calls != 1)})")
        if self.priced:
            out.append(f"cost              : ${self.cost:.6f} vs ${self.cost_raw:.6f} raw  ({ratio(self.cost_reduction)} cheaper)")
        return out


def ratio(x: float) -> str:
    """'194x', or '0.4x' when logpack is the more expensive side: never rounded to a flattering or bogus 0x."""
    return f"{x:,.0f}x" if x >= 10 else f"{x:.1f}x"
