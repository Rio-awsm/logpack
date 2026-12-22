"""LLM client for any OpenAI-compatible endpoint, and for Anthropic's own API.

"Compatible" endpoints disagree on the details: some reject `max_tokens`, some reject `temperature`, some
have no JSON schema mode. The client starts with the richest request and drops whatever the endpoint
rejects. What it learns is saved as a profile per endpoint and model, so the negotiation happens once.

Prompt caching differs most. A profile's cache_mode is one of:

    plain       automatic: OpenAI before GPT-5.6, Gemini, DeepSeek, Groq, xAI, Mistral, Kimi, Together, Fireworks
    breakpoint  OpenAI GPT-5.6 and later. Their automatic cache ends after the newest message, which is
                different in every logpack call, so the end of the fixed part has to be marked
    ephemeral   cache_control markers: Claude and Qwen, directly or through OpenRouter and LiteLLM
    seconds     cache_control with a lifetime in seconds: Gemini behind LiteLLM

Anthropic's OpenAI-compatible endpoint has no prompt caching at all, so Claude is called through
Anthropic's own API (AnthropicClient). Everywhere else `prompt_cache_key` steers requests to the machine
that holds the cache.
"""
import hashlib
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal
from urllib.parse import urlsplit

from openai import BadRequestError, NotFoundError, OpenAI, OpenAIError, RateLimitError, UnprocessableEntityError
from pydantic import BaseModel, ValidationError, field_validator

from logpack import config

Severity = Literal["low", "medium", "high", "critical"]
Action = Literal["ignore", "watch", "alert"]

MAX_TEMPLATE_CHARS = 500  # safety net; giant tokens are already masked as <LONG>
MAX_OUTPUT_TOKENS = 4096
FIVE_MINUTES, ONE_HOUR = 300, 3600  # the two lifetimes Claude offers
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
    prompt: int = 0  # everything sent, cached or not
    cached: int = 0  # of those, read from a cache
    output: int = 0
    written: int = 0  # of those, stored in a cache for later calls
    premium: float = 0.0  # what storing cost on top of the normal price, in input tokens

    def __add__(self, o: "Usage") -> "Usage":
        return Usage(*(getattr(self, f) + getattr(o, f) for f in ("prompt", "cached", "output", "written", "premium")))


@dataclass
class Reply:
    text: str
    usage: Usage
    cut_short: bool = False  # ran out of output tokens
    measured: bool = True  # False: the endpoint reported no usage, so it is an estimate


@dataclass
class Profile:
    """What one endpoint + model accepts."""
    json_mode: str = "json_schema"  # json_schema | json_object | none
    cache_mode: str = "plain"  # plain | breakpoint | ephemeral | seconds, see above
    cache_key: bool = True  # accepts prompt_cache_key
    long_cache: bool = True  # accepts a one hour lifetime (Claude)
    effort: bool = False  # accepts output_config.effort (Anthropic API)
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
    return url.removesuffix("/chat/completions").removesuffix("/v1/messages").rstrip("/")


def speaks_anthropic(settings: config.LLMSettings) -> bool:
    """Anthropic itself, and the endpoints others offer in its format, such as https://api.deepseek.com/anthropic."""
    if settings.api != "auto":
        return settings.api == "anthropic"
    url = urlsplit(normalise_base_url(settings.base_url))
    return url.hostname == "api.anthropic.com" or url.path.removesuffix("/v1").endswith("/anthropic")


def connect(settings: config.LLMSettings, profile_path: Path | None = None, max_retries: int = 2) -> "Client":
    return (AnthropicClient if speaks_anthropic(settings) else Client)(settings, profile_path, max_retries)


class Client:
    PROBE_PAUSE = 1.0  # a cache may take a moment to become readable
    api_name = "openai"
    ERRORS: tuple = (OpenAIError,)  # anything the SDK raises
    REJECTED: tuple = (BadRequestError, UnprocessableEntityError)
    RATE_LIMITED: tuple = (RateLimitError,)

    def __init__(self, settings: config.LLMSettings, profile_path: Path | None = None, max_retries: int = 2):
        self.settings = settings
        self.base_url = normalise_base_url(settings.base_url)
        self.model = settings.model
        self.api = self._connect(max_retries)
        self.profile_path = profile_path
        self.profile = self._load_profile()

    def _connect(self, max_retries: int):
        # Local servers need no key, but the SDK insists on a non-empty one
        return OpenAI(base_url=self.base_url, api_key=self.settings.api_key or "none",
                      timeout=self.settings.timeout, max_retries=max_retries)

    # ------------------------------------------------------------ profile
    @property
    def _key(self) -> str:
        return f"{self.api_name} {self.base_url} {self.model}"

    def _new_profile(self) -> Profile:
        return Profile()

    def _load_all(self) -> dict:
        try:
            data = json.loads(self.profile_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError, AttributeError):
            return {}

    def _load_profile(self) -> Profile:
        saved = self._load_all().get(self._key, {})
        try:
            return Profile(**saved) if saved else self._new_profile()
        except TypeError:
            return self._new_profile()  # written by another version

    def save_profile(self) -> None:
        if self.profile_path is None:
            return
        data = self._load_all()
        data[self._key] = vars(self.profile)
        self.profile_path.parent.mkdir(parents=True, exist_ok=True)
        self.profile_path.write_text(json.dumps(data, indent=2), encoding="utf-8")

    @property
    def cache_mode(self) -> str:
        return self.profile.cache_mode if self.settings.cache != "off" else "plain"

    def chars_per_token(self) -> tuple[float, bool]:
        cpt = self.profile.chars_per_token
        return (cpt, True) if cpt else (DEFAULT_CHARS_PER_TOKEN, False)

    # ------------------------------------------------------------ requests
    def _wants_hour(self, p: Profile, gap: float | None) -> bool:
        """Claude's one hour cache costs twice as much to write, so it only pays between 5 and 60 minutes apart."""
        return p.long_cache and "claude" in self.model.lower() and gap is not None and FIVE_MINUTES < gap <= ONE_HOUR

    def _request(self, p: Profile, messages: list[dict], max_tokens: int, ttl: int, hour: bool, want_json: bool) -> Reply:
        """Send one request shaped by the profile."""
        kwargs: dict = {"model": self.model, "messages": messages}
        extra: dict = {}
        if p.token_param != "none":
            kwargs[p.token_param] = max_tokens
        if p.temperature:
            kwargs["temperature"] = 0
        if want_json and p.json_mode != "none":
            kwargs["response_format"] = RESPONSE_FORMATS[p.json_mode]
        if self.settings.cache != "off" and messages[0]["role"] == "system":
            system = messages[0]["content"]
            if p.cache_key:
                extra["prompt_cache_key"] = "logpack-" + hashlib.sha256(system.encode()).hexdigest()[:16]
            mark = {"breakpoint": {"prompt_cache_breakpoint": {"mode": "explicit"}},
                    "ephemeral": {"cache_control": {"type": "ephemeral", **({"ttl": "1h"} if hour else {})}},
                    "seconds": {"cache_control": {"type": "ephemeral", "ttl": f"{ttl}s"}}}.get(p.cache_mode)
            if mark:
                kwargs["messages"] = [{"role": "system", "content": [{"type": "text", "text": system, **mark}]}, *messages[1:]]
            if p.cache_mode == "breakpoint":
                extra["prompt_cache_options"] = {"mode": "explicit"}  # only what is marked: writing costs extra
        resp = self.api.chat.completions.create(**kwargs, extra_body=extra or None)
        choice = resp.choices[0] if resp.choices else None
        text = (choice.message.content if choice else "") or ""
        usage, measured = self._usage(getattr(resp, "usage", None), messages, text, hour)
        if not choice:
            raise BadReply("the endpoint returned no choices", usage)
        return Reply(text, usage, choice.finish_reason == "length", measured)

    @staticmethod
    def _usage(u, messages: list[dict], text: str, hour: bool) -> tuple[Usage, bool]:
        if u is None or not u.prompt_tokens:  # some servers leave usage out: estimate rather than show 0
            return Usage(sum(len(m["content"]) for m in messages) // 4, 0, len(text) // 4), False
        details = getattr(u, "prompt_tokens_details", None)

        def first(*places) -> int:
            return next((v for obj, name in places if isinstance(v := getattr(obj, name, None), int) and v), 0)

        cached = first((details, "cached_tokens"), (u, "cached_tokens"),  # Together and Kimi put it one level up
                       (u, "prompt_cache_hit_tokens"), (u, "cache_read_input_tokens"))  # DeepSeek; Claude via a gateway
        written = first((details, "cache_write_tokens"), (details, "cache_creation_input_tokens"), (u, "cache_creation_input_tokens"))
        return Usage(max(u.prompt_tokens, cached + written), cached, u.completion_tokens or 0, written, _premium(written, hour)), True

    def _create(self, messages: list[dict], max_tokens: int, ttl: int, gap: float | None = None, want_json: bool = True) -> Reply:
        """One request, renegotiating its shape while the endpoint answers 400/422."""
        p, first_error = Profile(**vars(self.profile)), None
        while True:
            hour = self._wants_hour(p, gap)
            try:
                reply = self._request(p, messages, max_tokens, ttl, hour, want_json)
            except self.REJECTED as e:
                first_error = first_error or e
                if not _downgrade(p, str(e), want_json, hour):
                    raise first_error  # nothing left to drop: the request itself is wrong, keep the profile
                continue
            if p != self.profile:
                self.profile = p
                self.save_profile()
            return reply

    def classify(self, items: list[tuple[int, str]], messages: list[dict], ttl: int = config.CACHE_TTL_STREAM,
                 gap: float | None = None) -> tuple[list[Verdict], Usage]:
        """Classify (id, template) pairs. Returns only verdicts for ids that were asked about.

        gap: seconds since the previous call, a guess at when the next one comes. ttl: lifetime for "seconds" caches.
        """
        usage, max_tokens = Usage(), MAX_OUTPUT_TOKENS
        for attempt in (1, 2):
            reply = self._create(messages, max_tokens, ttl, gap)
            usage += reply.usage
            try:
                found = parse_verdicts(reply.text)
                break
            except ValueError as e:
                if attempt == 2:
                    raise BadReply(f"unusable reply from {self.model}: {e}", usage) from None
                if reply.cut_short:  # e.g. a reasoning model ran out of room
                    max_tokens *= 4
        asked = {i for i, _ in items}
        return [v for v in found if v.id in asked], usage

    # ------------------------------------------------------------ setup
    def models(self) -> list[str]:
        """Model ids the endpoint lists. Appends /v1 to the URL if that turns out to be missing."""
        try:
            return _names(self.api.models.list())
        except NotFoundError:
            if self.base_url.endswith("/v1"):
                raise
            retry = OpenAI(base_url=self.base_url + "/v1", api_key=self.settings.api_key or "none",
                           timeout=self.settings.timeout, max_retries=0)
            found = _names(retry.models.list())
            self.base_url += "/v1"
            self.settings.base_url, self.api = self.base_url, retry
            return found

    def _cache_modes(self) -> list[str]:
        """The kinds of caching worth trying, likeliest first. Every wrong guess costs two requests, once."""
        model = self.model.lower()
        host = urlsplit(self.base_url).hostname or ""
        if self.settings.cache == "off" or is_local(self.base_url) or host.endswith(AUTOMATIC_HOSTS):
            return ["plain"]
        if "claude" in model:
            return ["ephemeral"]
        if "qwen" in model:
            return ["plain", "ephemeral", "breakpoint"]
        if "gemini" in model:
            return ["plain", "seconds"]
        if "gpt" in model or host.endswith(("openai.com", "openai.azure.com")):
            return ["plain", "breakpoint"]
        return ["plain", "ephemeral", "breakpoint"]  # an alias on a gateway can be anything

    def probe(self, report: Callable[[str], None] = lambda _: None) -> ProbeResult:
        """Learn what the endpoint accepts: JSON mode, prompt caching and tokens per character.

        Usually 4 requests and about 15k prompt tokens, at most 9 requests, once per endpoint and model.
        """
        self.profile = self._new_profile()
        modes = self._cache_modes()
        self.profile.cache_mode = modes[0]
        t0 = time.perf_counter()
        verdicts, total = self._probe_call(0)
        secs = time.perf_counter() - t0
        if not verdicts:
            raise BadReply(f"{self.model} answered without classifying the test patterns", total)
        report(f"classification works ({self.profile.json_mode} mode, {secs:.1f}s)")

        limited, accepted, call = False, [], 1
        for mode in modes:
            if mode == modes[0]:
                tries = 1  # its first call is the one above
                if self.profile.cache_mode != mode:
                    continue  # rejected there
            else:
                self.profile.cache_mode, tries = mode, 2
            for _ in range(tries):
                time.sleep(self.PROBE_PAUSE)
                try:
                    _, usage = self._probe_call(call)
                except (BadReply, *self.REJECTED):
                    break
                except self.RATE_LIMITED:
                    limited = True
                    break
                call, total = call + 1, total + usage
                if self.profile.cache_mode != mode:
                    break  # the endpoint rejected this kind
                if usage.cached:
                    self.profile.cache_works = True
                    break
            if self.profile.cache_works or limited:
                break
            if self.profile.cache_mode == mode:
                accepted.append(mode)
        if not self.profile.cache_works:  # keep the likeliest if it was at least accepted: hits may start later
            self.profile.cache_mode = modes[0] if modes[0] in accepted or limited else "plain"
        report("rate limited while testing prompt caching; `logpack doctor` tests it again later" if limited else self.cache_summary())

        try:
            sample = _sample_log()
            tokens = self._prompt_tokens(sample) - self._prompt_tokens("")
            if tokens > 0:
                self.profile.chars_per_token = round(len(sample) / tokens, 3)
                report(f"log text runs at {self.profile.chars_per_token:.2f} characters per token")
        except Exception:  # only affects the "vs raw" estimate, which then uses the default
            pass
        self.profile.probed = True
        self.save_profile()
        return ProbeResult(verdicts, total, secs)

    def cache_summary(self) -> str:
        """One line about prompt caching, for setup and the dashboard."""
        if self.settings.cache == "off":
            return "prompt caching is switched off (llm.cache)"
        if self.profile.cache_works:
            return "prompt caching works (" + {"plain": "automatic", "breakpoint": "marked with a breakpoint", "ephemeral":
                                               "cache_control", "seconds": "cache_control"}[self.profile.cache_mode] + ")"
        if is_local(self.base_url):
            return "no prompt caching reported; local servers often reuse the prompt without saying so"
        why = "Gemini caches when it sees fit, without a guarantee" if "gemini" in self.model.lower() else "each call pays the full input price"
        return f"no prompt caching seen ({why})"

    def _probe_call(self, n: int) -> tuple[list[Verdict], Usage]:
        """Two test patterns behind the prompt a busy server would have.

        The two are different in every call, as in real use: repeating one identical request would report
        caching that never happens later. The known patterns bring the prompt above 4,096 tokens, the
        largest minimum any provider asks for.
        """
        from logpack.prompt import PromptBuilder

        known = [(i, f"INFO [service-{i}] Finished step {i} of the {word} job <HEX> for tenant <NUM> in <DUR>",
                  f"Finished {word} step", "low", "ignore")
                 for i, word in enumerate((w for w in ("import", "export", "billing", "cleanup", "report") for _ in range(20)), 1000)]
        items = [(1, f"ERROR [db-pool-{n}] Connection refused to db <IP>:<NUM> after <DUR>"),
                 (2, f"DEBUG [cache-{n}] Cache hit key=<*> ttl=<DUR>")]
        return self.classify(items, PromptBuilder(known).messages(items))

    def _prompt_tokens(self, text: str) -> int:
        reply = self._create([{"role": "user", "content": "Reply with OK.\n" + text}], 64, config.CACHE_TTL_FILE, want_json=False)
        if not reply.measured:
            raise ValueError("no usage reported")
        return reply.usage.prompt


class AnthropicClient(Client):
    """Claude through Anthropic's Messages API, the only way to get its prompt cache."""
    api_name = "anthropic"

    def _connect(self, max_retries: int):
        import anthropic  # slow to import, and only needed here

        self.ERRORS = (anthropic.AnthropicError,)
        self.REJECTED = (anthropic.BadRequestError, anthropic.UnprocessableEntityError)
        self.RATE_LIMITED = (anthropic.RateLimitError,)
        self.base_url = self.base_url.removesuffix("/v1")  # the SDK adds it
        return anthropic.Anthropic(base_url=self.base_url, api_key=self.settings.api_key or "none",
                                   timeout=self.settings.timeout, max_retries=max_retries)

    def _new_profile(self) -> Profile:
        # The API takes no temperature, always needs max_tokens and has no cache key: nothing to negotiate there
        return Profile(cache_mode="ephemeral", cache_key=False, effort=True, temperature=False, token_param="none")

    def _cache_modes(self) -> list[str]:
        return ["plain"] if self.settings.cache == "off" else ["ephemeral"]

    def _request(self, p: Profile, messages: list[dict], max_tokens: int, ttl: int, hour: bool, want_json: bool) -> Reply:
        kwargs: dict = {"model": self.model, "max_tokens": max_tokens, "messages": messages}
        if messages[0]["role"] == "system":
            block: dict = {"type": "text", "text": messages[0]["content"]}
            if self.settings.cache != "off" and p.cache_mode == "ephemeral":
                block["cache_control"] = {"type": "ephemeral", **({"ttl": "1h"} if hour else {})}
            kwargs.update(system=[block], messages=messages[1:])
        output: dict = {"effort": "low"} if p.effort else {}  # sorting patterns needs little thinking
        if want_json and p.json_mode == "json_schema":
            output["format"] = {"type": "json_schema", "schema": JSON_SCHEMA}
        if output:
            kwargs["output_config"] = output
        resp = self.api.messages.create(**kwargs)
        u = resp.usage
        cached, written = u.cache_read_input_tokens or 0, u.cache_creation_input_tokens or 0
        usage = Usage(u.input_tokens + cached + written, cached, u.output_tokens, written, _premium(written, hour))
        if resp.stop_reason == "refusal":
            raise BadReply(f"{self.model} declined to look at these patterns", usage)
        text = next((b.text for b in reversed(resp.content) if b.type == "text"), "")
        return Reply(text, usage, resp.stop_reason in ("max_tokens", "schema_enforcement_failed"))

    def models(self) -> list[str]:
        return _names(self.api.models.list(limit=100))


def _names(models) -> list[str]:
    return sorted(m.id.removeprefix("models/") for m in models)  # Gemini lists them with a prefix it does not need


def _premium(written: int, hour: bool) -> float:
    """Extra cost of storing tokens. Everyone who bills for it charges 1.25x; Claude's one hour cache is 2x."""
    return written * (1.0 if hour else 0.25)


def _downgrade(p: Profile, message: str, want_json: bool, hour: bool = False) -> bool:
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
        if hour:
            p.long_cache = False
        else:
            p.cache_mode = "ephemeral" if p.cache_mode == "seconds" and "too small" not in msg else "plain"
        return True

    def key() -> bool:
        had, p.cache_key = p.cache_key, False
        return had

    def effort() -> bool:
        had, p.effort = p.effort, False
        return had

    def json_mode() -> bool:
        if not want_json or p.json_mode == "none":
            return False
        p.json_mode = "json_object" if p.json_mode == "json_schema" else "none"
        return True

    named = [(("max_tokens", "max_completion_tokens"), tokens), (("temperature",), temperature),
             (("prompt_cache_key",), key), (("effort",), effort), (("cache", "ttl"), cache), (("response_format", "json_schema", "json_object", "schema"), json_mode)]
    for words, drop in named:
        if any(w in msg for w in words) and drop():
            return True
    return key() or cache() or json_mode() or temperature() or tokens() or effort()


# Caching is automatic here and nothing can be requested, so there is nothing else to try
AUTOMATIC_HOSTS = ("googleapis.com", "deepseek.com", "groq.com", "x.ai", "mistral.ai", "moonshot.ai", "moonshot.cn", "kimi.com",
                   "together.ai", "together.xyz", "fireworks.ai")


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
