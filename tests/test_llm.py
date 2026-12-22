import json

import pytest
from conftest import verdict
from openai import AuthenticationError, BadRequestError

from logpack import llm
from logpack.prompt import PromptBuilder

ITEMS = [(1, "ERROR [db] refused"), (2, "INFO [web] ok")]


def ask(client):
    return client.classify(ITEMS, PromptBuilder([]).messages(ITEMS))


def test_plain_endpoint_keeps_the_richest_request(endpoint):
    c = llm.Client(endpoint.settings())
    verdicts, usage = ask(c)
    assert [(v.id, v.severity, v.action) for v in verdicts] == [(1, "critical", "alert"), (2, "low", "ignore")]
    assert usage.prompt > 1000 and len(endpoint.requests) == 1
    assert endpoint.requests[0]["response_format"]["type"] == "json_schema"


@pytest.mark.parametrize("rejects, expect", [
    ({"max_tokens": "Unsupported parameter: 'max_tokens'. Use 'max_completion_tokens' instead."}, {"token_param": "max_completion_tokens"}),
    ({"temperature": "temperature does not support 0 with this model"}, {"temperature": False}),
    ({"json_schema": "response_format json_schema is not supported"}, {"json_mode": "json_object"}),
    ({"response_format": "unknown field response_format"}, {"json_mode": "none"}),
    ({"response_format": "Invalid request"}, {"json_mode": "none"}),  # an error that names nothing
    ({"max_tokens": "bad", "temperature": "bad", "response_format": "bad"},
     {"token_param": "max_completion_tokens", "temperature": False, "json_mode": "none"}),
])
def test_rejected_features_are_dropped_and_remembered(endpoint, tmp_path, rejects, expect):
    endpoint.rejects = rejects
    path = tmp_path / "p.json"
    c = llm.Client(endpoint.settings(), path)
    assert len(ask(c)[0]) == 2
    assert {k: getattr(c.profile, k) for k in expect} == expect
    before = len(endpoint.requests)
    assert len(ask(llm.Client(endpoint.settings(), path))[0]) == 2
    assert len(endpoint.requests) == before + 1, "a new client should reuse the saved profile"


def test_hopeless_400_reports_the_first_error_and_keeps_the_profile(endpoint):
    endpoint.rejects = {"model": "model fake-small is retired"}
    c = llm.Client(endpoint.settings())
    with pytest.raises(BadRequestError, match="retired"):
        ask(c)
    assert c.profile == llm.Profile()


def test_wrong_key_is_not_negotiated(endpoint):
    endpoint.key = "right"
    with pytest.raises(AuthenticationError):
        ask(llm.Client(endpoint.settings(api_key="wrong")))


@pytest.mark.parametrize("model, quirk, mode, works", [
    ("some-model", {"auto_cache": True}, "plain", True),
    ("alias", {"explicit_cache": "cache_control"}, "ephemeral", True),
    ("alias", {"explicit_cache": "prompt_cache_breakpoint"}, "breakpoint", True),
    ("gpt-5.6", {"explicit_cache": "prompt_cache_breakpoint"}, "breakpoint", True),
    ("anthropic/claude-sonnet-5.6", {"explicit_cache": "cache_control"}, "ephemeral", True),
    ("anthropic/claude-haiku-4.5", {}, "ephemeral", False),  # accepted: keep asking, the prompt may just be too short
    ("gemini-via-litellm", {"explicit_cache": "cache_control"}, "seconds", True),
    ("gemini-via-litellm", {"explicit_cache": "cache_control", "rejects": {"ttl": "cache_control.ttl: extra field"}}, "plain", False),
    ("alias", {}, "plain", False),
    ("alias", {"rejects": {"cache_control": "unknown field cache_control"}}, "plain", False),
    ("alias", {"auto_cache": True, "rejects": {"prompt_cache_key": 'Unknown name "prompt_cache_key": Cannot find field.'}}, "plain", True),
])
def test_probe_finds_the_cache_that_works(endpoint, monkeypatch, model, quirk, mode, works):
    monkeypatch.setattr(llm, "is_local", lambda url: False)  # the fake runs on localhost
    for k, v in quirk.items():
        setattr(endpoint, k, v)
    c = llm.Client(endpoint.settings(model=model))
    result = c.probe()
    assert len(result.verdicts) == 2 and c.profile.probed
    assert (c.profile.cache_mode, c.profile.cache_works) == (mode, works)
    assert c.profile.json_mode == "json_schema", "cache trouble must not cost the JSON mode"
    assert c.profile.chars_per_token == pytest.approx(4, rel=0.1)
    assert len(endpoint.requests) <= 12


def test_cache_off_and_local_endpoints_never_send_cache_control(endpoint, monkeypatch):
    llm.Client(endpoint.settings()).probe()
    assert "cache_control" not in json.dumps(endpoint.requests)
    c = llm.Client(endpoint.settings(cache="off", model="claude-x"))
    monkeypatch.setattr(llm, "is_local", lambda url: False)
    endpoint.requests.clear()
    c.probe()
    assert "cache" not in {k.partition("_")[2][:5] for r in endpoint.requests for k in r} and "cache_control" not in json.dumps(endpoint.requests)
    assert "switched off" in c.cache_summary()


def test_probe_is_not_fooled_by_a_cache_that_only_repeats_identical_requests(endpoint, monkeypatch):
    """GPT-5.6 and later: the automatic cache ends after the newest message, which differs in every call."""
    monkeypatch.setattr(llm, "is_local", lambda url: False)
    endpoint.auto_cache = "whole request"
    c = llm.Client(endpoint.settings(model="gpt-5.6"))
    c.probe()
    assert not c.profile.cache_works and "no prompt caching" in c.cache_summary()


def test_probe_prompt_is_above_every_minimum(endpoint):
    c = llm.Client(endpoint.settings())
    c.probe()
    assert len(endpoint.requests[0]["messages"][0]["content"]) > 4096 * 4.2  # characters; log text has fewer per token


@pytest.mark.parametrize("model, gap, marker", [
    ("claude-x", None, {"type": "ephemeral"}), ("claude-x", 60, {"type": "ephemeral"}),
    ("claude-x", 1200, {"type": "ephemeral", "ttl": "1h"}), ("claude-x", 7200, {"type": "ephemeral"}),
    ("qwen-x", 1200, {"type": "ephemeral"}),
])
def test_claude_gets_the_long_cache_only_when_it_pays(endpoint, model, gap, marker):
    c = llm.Client(endpoint.settings(model=model))
    c.profile.cache_mode = "ephemeral"
    c.classify(ITEMS, PromptBuilder([]).messages(ITEMS), gap=gap)
    system = endpoint.requests[-1]["messages"][0]["content"]
    assert system[0]["cache_control"] == marker


def test_long_cache_rejected_falls_back_to_the_short_one(endpoint):
    endpoint.rejects = {"ttl": "cache_control.ttl is not supported for this model"}
    c = llm.Client(endpoint.settings(model="claude-x"))
    c.profile.cache_mode = "ephemeral"
    c.classify(ITEMS, PromptBuilder([]).messages(ITEMS), gap=1200)
    assert c.profile.cache_mode == "ephemeral" and not c.profile.long_cache


@pytest.mark.parametrize("extra, cached, written", [
    ({"prompt_tokens_details": {"cached_tokens": 3000}}, 3000, 0),  # OpenAI, Gemini, Groq, Mistral, xAI
    ({"prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 2000}}, 0, 2000),  # OpenRouter, GPT-5.6
    ({"prompt_tokens_details": {"cached_tokens": 5, "cache_creation_input_tokens": 9}}, 5, 9),
    ({"cached_tokens": 3000}, 3000, 0),  # Together, Kimi
    ({"prompt_cache_hit_tokens": 3000, "prompt_cache_miss_tokens": 1000}, 3000, 0),  # DeepSeek
    ({"cache_read_input_tokens": 1000, "cache_creation_input_tokens": 2000, "prompt_tokens_details": None}, 1000, 2000),  # LiteLLM
    ({"prompt_tokens_details": {"cached_tokens": None}}, 0, 0),
    ({}, 0, 0),
])
def test_every_way_to_report_cached_tokens(endpoint, extra, cached, written):
    endpoint.usage = {"prompt_tokens": 4000, "completion_tokens": 10, "total_tokens": 4010, **extra}
    _, usage = ask(llm.Client(endpoint.settings()))
    assert (usage.prompt, usage.cached, usage.written) == (4000, cached, written)
    assert usage.premium == written * 0.25


# ------------------------------------------------------------------ Anthropic's own API
def claude(endpoint, **kw):
    c = llm.connect(endpoint.settings(api="anthropic", model="claude-x", **kw))
    assert isinstance(c, llm.AnthropicClient)
    return c


def test_claude_is_called_through_its_own_api(endpoint):
    endpoint.key = "sk-test"
    c = claude(endpoint)
    verdicts, first = ask(c)
    _, second = ask(c)
    body = endpoint.requests[0]
    assert len(verdicts) == 2 and len(endpoint.requests) == 2
    assert body["system"][0]["cache_control"] == {"type": "ephemeral"} and body["messages"][0]["role"] == "user"
    assert body["output_config"]["effort"] == "low" and body["output_config"]["format"]["type"] == "json_schema"
    assert not {"temperature", "prompt_cache_key", "response_format"} & set(body)
    # input_tokens leaves the cached part out, prompt must not
    assert first.written > 1000 and first.prompt > first.written and first.premium == first.written * 0.25
    assert second.cached == first.written and second.prompt == first.prompt and not second.written


def test_claude_probe_models_and_older_models(endpoint, tmp_path):
    endpoint.rejects = {"effort": "This model does not support the effort parameter."}
    c = llm.connect(endpoint.settings(api="anthropic", model="claude-x"), tmp_path / "p.json")
    c.probe()
    assert c.profile.cache_works and not c.profile.effort and c.profile.json_mode == "json_schema"
    assert c.profile.chars_per_token == pytest.approx(4, rel=0.1)
    assert c.models() == ["fake-large", "fake-small"]


def test_claude_refusal_and_cut_replies(endpoint):
    endpoint.stop_reason = "refusal"
    with pytest.raises(llm.BadReply, match="declined"):
        ask(claude(endpoint))
    endpoint.stop_reason = "schema_enforcement_failed"
    endpoint.reply = lambda items: ""
    endpoint.requests.clear()
    with pytest.raises(llm.BadReply):
        ask(claude(endpoint))
    assert [r["max_tokens"] for r in endpoint.requests] == [4096, 16384]


@pytest.mark.parametrize("url, api, want", [
    ("https://api.anthropic.com", "auto", True), ("https://api.anthropic.com/v1/", "auto", True),
    ("https://api.anthropic.com/v1/messages", "auto", True), ("https://api.deepseek.com/anthropic", "auto", True),
    ("https://api.openai.com/v1", "auto", False), ("https://openrouter.ai/api/v1", "auto", False),
    ("http://litellm:4000", "anthropic", True), ("https://api.anthropic.com", "openai", False),
])
def test_which_api(url, api, want):
    from logpack.config import LLMSettings
    assert llm.speaks_anthropic(LLMSettings(base_url=url, api=api)) is want


def test_missing_usage_is_estimated(endpoint):
    endpoint.usage = False
    assert ask(llm.Client(endpoint.settings()))[1].prompt > 1000


def test_reply_retry_and_failure(endpoint):
    replies = iter(["sorry, no", json.dumps({"results": [verdict(*i) for i in ITEMS]})])
    endpoint.reply = lambda items: next(replies)
    assert len(ask(llm.Client(endpoint.settings()))[0]) == 2
    endpoint.reply = lambda items: "still no"
    with pytest.raises(llm.BadReply) as e:
        ask(llm.Client(endpoint.settings()))
    assert e.value.usage.prompt > 0, "failed calls cost tokens too"


ROW = '{"id": 1, "name": "A", "severity": "High", "action": "ALERT", "reason": "r"}'


@pytest.mark.parametrize("text", [
    '{"results": [%s]}' % ROW, "```json\n{\"results\": [%s]}\n```" % ROW, "[%s]" % ROW, ROW,
    '<think>maybe {"results": []}</think>Here [1] is the answer: {"results": [%s]} Done.' % ROW,
    '{"results": [{"id": "x"}, %s]}' % ROW,
])
def test_parse_tolerates(text):
    assert [(v.id, v.severity, v.action) for v in llm.parse_verdicts(text)] == [(1, "high", "alert")]


@pytest.mark.parametrize("text", [None, "", "no json", '{"results": []}', '{"results": [{"id": 1}]}', "{broken"])
def test_parse_rejects(text):
    with pytest.raises(ValueError):
        llm.parse_verdicts(text)


def test_models_adds_missing_v1(endpoint):
    c = llm.Client(endpoint.settings(base_url=endpoint.url.removesuffix("/v1")))
    assert c.models() == ["fake-large", "fake-small"], "without Gemini's models/ in front"
    assert c.base_url == c.settings.base_url == endpoint.url


@pytest.mark.parametrize("given, want", [
    ("https://x.io/v1/", "https://x.io/v1"), ("x.io/v1", "https://x.io/v1"), ("localhost:11434/v1", "http://localhost:11434/v1"),
    ("https://x.io/v1/chat/completions", "https://x.io/v1"),
])
def test_normalise_base_url(given, want):
    assert llm.normalise_base_url(given) == want


def test_catalog_is_capped():
    p = PromptBuilder([(i, f"t{i}", "n", "low", "ignore") for i in range(1000)])
    assert "\n999 | " in p.system_text and "\n5 | low" not in p.system_text
