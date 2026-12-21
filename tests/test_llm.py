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


@pytest.mark.parametrize("quirk, mode, works", [
    ({"auto_cache": True}, "plain", True),
    ({"explicit_cache": True}, "ttl", True),
    ({"explicit_cache": True, "rejects": {"ttl": "cache_control.ttl: extra field"}}, "ephemeral", True),
    ({}, "plain", False),
    ({"rejects": {"cache_control": "unknown field cache_control"}}, "plain", False),
])
def test_probe_finds_the_cache_that_works(endpoint, monkeypatch, quirk, mode, works):
    monkeypatch.setattr(llm, "is_local", lambda url: False)  # the fake runs on localhost
    for k, v in quirk.items():
        setattr(endpoint, k, v)
    c = llm.Client(endpoint.settings())
    result = c.probe()
    assert len(result.verdicts) == 2 and c.profile.probed
    assert (c.profile.cache_mode, c.profile.cache_works) == (mode, works)
    assert c.profile.json_mode == "json_schema", "cache trouble must not cost the JSON mode"
    assert c.profile.chars_per_token == pytest.approx(4, rel=0.1)
    assert len(endpoint.requests) <= 12


def test_cache_off_and_local_endpoints_never_send_cache_control(endpoint):
    llm.Client(endpoint.settings()).probe()
    assert "cache_control" not in json.dumps(endpoint.requests)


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
    assert c.models() == ["fake-large", "fake-small"]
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
