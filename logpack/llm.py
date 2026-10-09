"""LLM client: Gemini Flash-Lite through the LiteLLM gateway (OpenAI-compatible).

Structured output uses Gemini's native response_schema (passed through by LiteLLM);
the reply is validated locally with Pydantic so a bad answer fails loudly.
"""
import argparse
import json
from dataclasses import dataclass
from typing import Literal

from openai import BadRequestError, OpenAI
from pydantic import BaseModel, ValidationError

from logpack import config

client = OpenAI(base_url=config.BASE_URL, api_key=config.API_KEY, timeout=60.0, max_retries=2)

Severity = Literal["low", "medium", "high", "critical"]
Action = Literal["ignore", "watch", "alert"]


class Verdict(BaseModel):
    id: int
    name: str
    severity: Severity
    action: Action
    reason: str


class Verdicts(BaseModel):
    results: list[Verdict]


# Gemini responseSchema (OpenAPI subset): no $defs / titles / additionalProperties
RESPONSE_SCHEMA = {
    "type": "object",
    "properties": {"results": {"type": "array", "items": {
        "type": "object",
        "properties": {
            "id": {"type": "integer"},
            "name": {"type": "string"},
            "severity": {"type": "string", "enum": list(Severity.__args__)},
            "action": {"type": "string", "enum": list(Action.__args__)},
            "reason": {"type": "string"},
        },
        "required": ["id", "name", "severity", "action", "reason"],
    }}},
    "required": ["results"],
}

BASIC_SYSTEM = """You classify log templates produced by the Drain algorithm.
Variable parts are masked: <IP>, <NUM>, <DUR>, <UUID>, <HEX>, <FLOAT>, and <*> for anything else.
Each template starts with its log level and [service].

For every template return:
- name: a short human label, max 6 words
- severity: low | medium | high | critical
- action: ignore (routine noise) | watch (unusual, track the trend) | alert (needs a human now)
- reason: one short sentence
Return one result per input id."""


@dataclass
class Usage:
    prompt: int = 0
    cached: int = 0
    output: int = 0

    def __add__(self, o: "Usage") -> "Usage":
        return Usage(self.prompt + o.prompt, self.cached + o.cached, self.output + o.output)


def _usage(resp) -> Usage:
    u = resp.usage
    details = getattr(u, "prompt_tokens_details", None)
    return Usage(u.prompt_tokens or 0, (details and details.cached_tokens) or 0, u.completion_tokens or 0)


MAX_TEMPLATE_CHARS = 500  # safety net; giant tokens are already masked as <LONG>


def format_items(items: list[tuple[int, str]]) -> str:
    return "\n".join(f"{i} | {tpl[:MAX_TEMPLATE_CHARS]}" for i, tpl in items)


def basic_messages(items: list[tuple[int, str]]) -> list[dict]:
    return [{"role": "system", "content": BASIC_SYSTEM},
            {"role": "user", "content": "Classify these templates (id | template):\n" + format_items(items)}]


def without_cache_control(messages: list[dict]) -> list[dict]:
    return [{**m, "content": [{k: v for k, v in part.items() if k != "cache_control"} for part in m["content"]]}
            if isinstance(m["content"], list) else m for m in messages]


def _create(messages: list[dict], max_tokens: int):
    kwargs = dict(model=config.MODEL, temperature=0, max_tokens=max_tokens,
                  response_format={"type": "json_object", "response_schema": RESPONSE_SCHEMA})
    try:
        return client.chat.completions.create(messages=messages, **kwargs)
    except BadRequestError as e:
        if "Cached content is too small" not in str(e):
            raise
        return client.chat.completions.create(messages=without_cache_control(messages), **kwargs)


def complete(messages: list[dict], max_tokens: int = 2048) -> tuple[Verdicts, Usage]:
    """One gateway call returning validated verdicts; retries once if the JSON doesn't validate."""
    usage = Usage()
    for attempt in (1, 2):
        resp = _create(messages, max_tokens)
        usage += _usage(resp)
        try:
            return Verdicts.model_validate_json(resp.choices[0].message.content), usage
        except ValidationError:
            if attempt == 2:
                raise


def classify(items: list[tuple[int, str]], messages: list[dict] | None = None) -> tuple[list[Verdict], Usage]:
    """Classify (id, template) pairs. Only verdicts for ids that were asked about are returned."""
    verdicts, usage = complete(messages or basic_messages(items))
    asked = {i for i, _ in items}
    return [v for v in verdicts.results if v.id in asked], usage


if __name__ == "__main__":
    ap = argparse.ArgumentParser(prog="python -m logpack.llm")
    ap.add_argument("--test", nargs="+", metavar="TEMPLATE", help="classify these templates")
    ap.add_argument("--db", type=int, metavar="N", help="classify the first N stored patterns (not saved)")
    args = ap.parse_args()

    if args.db:
        from logpack.store import Store
        items = [(r["cluster_id"], r["template"]) for r in Store().patterns()[: args.db]]
    else:
        items = list(enumerate(args.test or ["ERROR [db-pool] Connection refused to db <IP>:<NUM>"], 1))

    verdicts, usage = classify(items)
    by_id = {v.id: v for v in verdicts}
    for i, tpl in items:
        v = by_id.get(i)
        print(f"\n[{i}] {tpl}")
        print("   " + (json.dumps(v.model_dump(exclude={"id"})) if v else "!! no verdict returned"))
    print(f"\nmodel={config.MODEL} returned={len(verdicts)}/{len(items)} "
          f"tokens prompt={usage.prompt} cached={usage.cached} output={usage.output}")
