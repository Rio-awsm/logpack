"""LLM client for any OpenAI-compatible endpoint.

"Compatible" endpoints disagree on the details: some reject `max_tokens`, some reject `temperature`,
some have no JSON schema mode, and prompt caching is automatic, opt-in or absent. Instead of a table of
providers, the client starts with the richest request and drops whatever the endpoint rejects. What it
learns is saved as a profile per endpoint and model, so the negotiation happens once.
"""
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urlsplit

from openai import BadRequestError, NotFoundError, OpenAI, RateLimitError, UnprocessableEntityError
from pydantic import BaseModel, ValidationError, field_validator

from logpack import config

Severity = Literal["low", "medium", "high", "critical"]
Action = Literal["ignore", "watch", "alert"]

MAX_TEMPLATE_CHARS = 500  # safety net; giant tokens are already masked as <LONG>
MAX_OUTPUT_TOKENS = 4096
DEFAULT_CHARS_PER_TOKEN = 3.5  # until measured; log text usually has fewer chars per token than prose


class BadReply(Exception):
    """The endpoint answered, but not with usable verdicts."""

    def __init__(self, message: str, usage: "Usage"):
        super().__init__(message)
        self.usage = usage


class Verdict(BaseModel):
    id: int
    name: str
    severity: Severity
    action: Action
    reason: str = ""

    @field_validator("severity", "action", mode="before")
    @classmethod
    def _lower(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("name", "reason")
    @classmethod
    def _one_line(cls, v: str, info) -> str:
        return " ".join(v.split())[: 80 if info.field_name == "name" else 400]


JSON_SCHEMA = {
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
        "additionalProperties": False,
    }}},
    "required": ["results"],
    "additionalProperties": False,
}
RESPONSE_FORMATS = {
    "json_schema": {"type": "json_schema",
                    "json_schema": {"name": "verdicts", "strict": True, "schema": JSON_SCHEMA}},
    "json_object": {"type": "json_object"},
}


@dataclass
class Usage:
    prompt: int = 0
    cached: int = 0
    output: int = 0

    def __add__(self, o: "Usage") -> "Usage":
        return Usage(self.prompt + o.prompt, self.cached + o.cached, self.output + o.output)


@dataclass
class Profile:
    """What one endpoint + model accepts."""
    json_mode: str = "json_schema"  # json_schema | json_object | none
    cache_mode: str = "plain"  # plain: automatic or none | ttl | ephemeral: explicit cache_control
    token_param: str = "max_tokens"  # max_tokens | max_completion_tokens | none
    temperature: bool = True
    cache_works: bool = False
    chars_per_token: float | None = None
    probed: bool = False


@dataclass
class ProbeResult:
    verdicts: list[Verdict]
    usage: Usage
    secs: float


def format_items(items: list[tuple[int, str]]) -> str:
    return "\n".join(f"{i} | {tpl[:MAX_TEMPLATE_CHARS]}" for i, tpl in items)


def parse_verdicts(text: str | None) -> list[Verdict]:
    """Pull verdicts out of a reply, tolerating code fences, reasoning text and a bare list."""
    text = re.sub(r"<think>.*?</think>", "", text or "", flags=re.DOTALL)
    for start in re.finditer(r"[{\[]", text):  # the first JSON value that holds results
        try:
            data, _ = json.JSONDecoder().raw_decode(text, start.start())
        except ValueError:
            continue
        rows = data.get("results", [data]) if isinstance(data, dict) else data
        out = []
        for row in rows if isinstance(rows, list) else []:
            try:
                out.append(Verdict.model_validate(row))
            except ValidationError:
                continue  # one bad row must not lose the rest; its template is asked about again
        if out:
            return out
    raise ValueError("no results in the expected JSON format")


def normalise_base_url(url: str) -> str:
    url = url.strip().rstrip("/")
    if url and "://" not in url:
        url = ("http://" if url.startswith(("localhost", "127.")) else "https://") + url
    return url.removesuffix("/chat/completions").rstrip("/")


class Client:
    PROBE_PAUSE = 1.0  # a cache may take a moment to become readable

    def __init__(self, settings: config.LLMSettings, profile_path: Path | None = None, max_retries: int = 2):
        self.settings = settings
        self.base_url = normalise_base_url(settings.base_url)
        self.model = settings.model
        # Local servers need no key, but the SDK insists on a non-empty one
        self.api = OpenAI(base_url=self.base_url, api_key=settings.api_key or "none",
                          timeout=settings.timeout, max_retries=max_retries)
        self.profile_path = profile_path
        self.profile = self._load_profile()

    # ------------------------------------------------------------ profile
    @property
    def _key(self) -> str:
        return f"{self.base_url} {self.model}"

    def _load_all(self) -> dict:
        try:
            data = json.loads(self.profile_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def _load_profile(self) -> Profile:
        saved = self._load_all().get(self._key, {})
        try:
            p = Profile(**saved)
        except TypeError:
            p = Profile()  # written by another version
        if self.settings.cache == "off":
            p.cache_mode = "plain"
        return p

    def save_profile(self) -> None:
        if self.profile_path is None:
            return
        data = self._load_all()
        data[self._key] = vars(self.profile)
        self.profile_path.parent.mkdir(parents=True, exist_ok=True)
        self.profile_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    @property
    def explicit_cache(self) -> bool:
        return self.profile.cache_mode != "plain"

    def chars_per_token(self) -> tuple[float, bool]:
        cpt = self.profile.chars_per_token
        return (cpt, True) if cpt else (DEFAULT_CHARS_PER_TOKEN, False)

    # ------------------------------------------------------------ requests
    def _messages(self, messages: list[dict], p: Profile, ttl: str) -> list[dict]:
        if p.cache_mode == "plain":
            return messages
        control = {"type": "ephemeral", **({"ttl": ttl} if p.cache_mode == "ttl" else {})}
        return [{"role": m["role"], "content": [{"type": "text", "text": m["content"], "cache_control": control}]}
                if m["role"] == "system" else m for m in messages]

    def _create(self, messages: list[dict], max_tokens: int, ttl: str, want_json: bool = True):
        """One request, renegotiating its shape while the endpoint answers 400/422."""
        p, first_error = Profile(**vars(self.profile)), None
        while True:
            kwargs: dict = {"model": self.model, "messages": self._messages(messages, p, ttl)}
            if p.token_param != "none":
                kwargs[p.token_param] = max_tokens
            if p.temperature:
                kwargs["temperature"] = 0
            if want_json and p.json_mode != "none":
                kwargs["response_format"] = RESPONSE_FORMATS[p.json_mode]
            try:
                resp = self.api.chat.completions.create(**kwargs)
            except (BadRequestError, UnprocessableEntityError) as e:
                first_error = first_error or e
                if not _downgrade(p, str(e), want_json):
                    raise first_error  # nothing left to drop: the request itself is wrong, keep the profile
                continue
            if p != self.profile:
                self.profile = p
                self.save_profile()
            if not resp.choices:
                raise BadReply("the endpoint returned no choices", self._usage(resp, messages))
            return resp

    def _usage(self, resp, messages: list[dict]) -> Usage:
        u = getattr(resp, "usage", None)
        if u is None or not u.prompt_tokens:  # some servers leave usage out: estimate rather than show 0
            text = resp.choices[0].message.content if resp.choices else ""
            return Usage(sum(len(m["content"]) for m in messages) // 4, 0, len(text or "") // 4)
        details = getattr(u, "prompt_tokens_details", None)
        return Usage(u.prompt_tokens, getattr(details, "cached_tokens", None) or 0, u.completion_tokens or 0)

    def classify(self, items: list[tuple[int, str]], messages: list[dict],
                 ttl: str = config.CACHE_TTL_STREAM) -> tuple[list[Verdict], Usage]:
        """Classify (id, template) pairs. Returns only verdicts for ids that were asked about."""
        usage, max_tokens = Usage(), MAX_OUTPUT_TOKENS
        for attempt in (1, 2):
            resp = self._create(messages, max_tokens, ttl)
            usage += self._usage(resp, messages)
            try:
                found = parse_verdicts(resp.choices[0].message.content)
                break
            except ValueError as e:
                if attempt == 2:
                    raise BadReply(f"unusable reply from {self.model}: {e}", usage) from None
                if resp.choices[0].finish_reason == "length":  # e.g. a reasoning model ran out of room
                    max_tokens *= 4
        asked = {i for i, _ in items}
        return [v for v in found if v.id in asked], usage

    # ------------------------------------------------------------ setup
    def models(self) -> list[str]:
        """Model ids the endpoint lists. Appends /v1 to the URL if that turns out to be missing."""
        try:
            return sorted(m.id for m in self.api.models.list())
        except NotFoundError:
            if self.base_url.endswith("/v1"):
                raise
            retry = OpenAI(base_url=self.base_url + "/v1", api_key=self.settings.api_key or "none",
                           timeout=self.settings.timeout, max_retries=0)
            found = sorted(m.id for m in retry.models.list())
            self.base_url += "/v1"
            self.settings.base_url, self.api = self.base_url, retry
            return found

    def probe(self, report: Callable[[str], None] = lambda _: None) -> ProbeResult:
        """Learn what the endpoint accepts: JSON mode, prompt caching and tokens per character.

        Sends at most 8 small requests (about 15k prompt tokens), once per endpoint and model.
        """
        from logpack.prompt import PromptBuilder

        items = [(1, "ERROR [db-pool] Connection refused to db <IP>:<NUM> after <DUR>"),
                 (2, "DEBUG [cache] Cache hit key=<*> ttl=<DUR>")]
        messages = PromptBuilder([]).messages(items)
        self.profile = Profile()
        t0 = time.perf_counter()
        verdicts, total = self.classify(items, messages)
        secs = time.perf_counter() - t0
        if not verdicts:
            raise BadReply(f"{self.model} answered without classifying the test patterns", total)
        report(f"classification works ({self.profile.json_mode} mode, {secs:.1f}s)")

        # Automatic caching first: it costs nothing extra. Explicit caches only if it gives no hits.
        modes = ["plain"] if self.settings.cache == "off" or is_local(self.base_url) else ["plain", "ttl", "ephemeral"]
        for mode in modes:
            self.profile.cache_mode = mode
            outcome = self._try_cache(mode, items, messages)
            total += outcome[1]
            if outcome[0] == "hit":
                self.profile.cache_works = True
                break
            self.profile.cache_mode = "plain"
            if outcome[0] == "limited":
                report("rate limited while testing prompt caching; run `logpack doctor` later to test it again")
                break
        kind = {"plain": "automatic", "ttl": "explicit", "ephemeral": "explicit"}[self.profile.cache_mode]
        report(f"prompt caching works ({kind})" if self.profile.cache_works else "no prompt caching on this endpoint")

        try:
            sample = _sample_log()
            with_log = self._prompt_tokens(sample)
            tokens = with_log - self._prompt_tokens("")
            if tokens > 0:
                self.profile.chars_per_token = round(len(sample) / tokens, 3)
                report(f"log text runs at {self.profile.chars_per_token:.2f} characters per token")
        except Exception:  # only affects the "vs raw" estimate, which then uses the default
            pass
        self.profile.probed = True
        self.save_profile()
        return ProbeResult(verdicts, total, secs)

    def _try_cache(self, mode: str, items, messages) -> tuple[str, Usage]:
        """Repeat an identical request and look for cached tokens: "hit", "miss" or "limited"."""
        total = Usage()
        for _ in range(1 if mode == "plain" else 2):  # "plain" already had its first call in probe()
            time.sleep(self.PROBE_PAUSE)
            try:
                _, usage = self.classify(items, messages)
            except (BadReply, BadRequestError, UnprocessableEntityError):
                return "miss", total
            except RateLimitError:
                return "limited", total
            total += usage
            if self.profile.cache_mode != mode:
                return "miss", total  # the endpoint rejected this kind of cache
            if usage.cached:
                return "hit", total
        return "miss", total

    def _prompt_tokens(self, text: str) -> int:
        messages = [{"role": "user", "content": "Reply with OK.\n" + text}]
        resp = self._create(messages, 64, config.CACHE_TTL_FILE, want_json=False)
        return resp.usage.prompt_tokens


def _downgrade(p: Profile, message: str, want_json: bool) -> bool:
    """Drop one feature from the request, the one the error names if it names one. False if none is left."""
    msg = message.lower()
    if "api key" in msg or "api_key" in msg:
        return False

    def tokens() -> bool:
        if p.token_param == "none":
            return False
        p.token_param = "max_completion_tokens" if p.token_param == "max_tokens" else "none"
        return True

    def temperature() -> bool:
        had, p.temperature = p.temperature, False
        return had

    def cache() -> bool:
        if p.cache_mode == "plain":
            return False
        p.cache_mode = "ephemeral" if p.cache_mode == "ttl" and "too small" not in msg else "plain"
        return True

    def json_mode() -> bool:
        if not want_json or p.json_mode == "none":
            return False
        p.json_mode = "json_object" if p.json_mode == "json_schema" else "none"
        return True

    named = [(("max_tokens", "max_completion_tokens"), tokens), (("temperature",), temperature),
             (("cache", "ttl"), cache), (("response_format", "json_schema", "json_object", "schema"), json_mode)]
    for words, drop in named:
        if any(w in msg for w in words) and drop():
            return True
    return cache() or json_mode() or temperature() or tokens()


def is_local(base_url: str) -> bool:
    host = urlsplit(base_url).hostname or ""
    return host in ("localhost", "::1", "host.docker.internal") or host.startswith("127.")


def _sample_log(lines: int = 60) -> str:
    """Synthetic log text with the usual timestamps, ids and addresses, to measure chars per token."""
    out = []
    for i in range(lines):
        h = f"{(i + 1) * 0x9E3779B97F4A7C15 % 2**64:016x}"
        out.append(f"2026-10-10T09:{i:02d}:07.{int(h[:2], 16):03d}Z INFO  [api-gateway] GET /api/v1/orders/{h} 200 "
                   f"{int(h[2:4], 16)}ms client=10.0.{int(h[4:6], 16)}.{int(h[6:8], 16)}")
    return "\n".join(out)
