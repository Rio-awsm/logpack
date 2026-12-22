import time

import pytest

from logpack import config, llm, pipeline
from logpack.config import ConfigError
from logpack.pipeline import Pipeline

LINES = ["ERROR [db] connection refused to 10.0.0.1:5432", "INFO [web] GET /a 200 5ms", "INFO [web] user 5 logged in"]


@pytest.fixture
def client(endpoint, tmp_path):
    return llm.Client(endpoint.settings(), tmp_path / "profiles.json", max_retries=0)


def test_classify_save_and_restart(endpoint, client, tmp_path):
    p = Pipeline(tmp_path / "d", client)
    for line in LINES * 3:
        p.feed(line, "api")
    p.offsets["f"] = {"offset": 7}
    p.finish()
    assert not p.pending and p.totals.classified == 3 and p.metrics().prompt > 0
    p.close()
    calls = len(endpoint.requests)

    p = Pipeline(tmp_path / "d", client)
    assert p.offsets == {"f": {"offset": 7}} and p.totals.lines == 9
    p.feed(LINES[0], "worker")
    p.finish()
    cid = next(c for c, t in p.templates.items() if "refused" in t)
    assert p.patterns[cid].count == 4 and p.patterns[cid].sources == {"api": 3, "worker": 1}
    assert p.verdict(cid)[1:3] == ("critical", "alert")
    p.close()
    assert len(endpoint.requests) == calls, "known patterns are never sent twice"

    p = Pipeline(tmp_path / "d", client, reset=True)  # counts go, verdicts stay
    p.feed(LINES[0])
    p.finish()
    assert p.totals.lines == 1 and p.totals.served_from_store == 1 and len(endpoint.requests) == calls
    p.close()


def test_one_process_per_data_dir(tmp_path):
    p = Pipeline(tmp_path)
    with pytest.raises(ConfigError, match="already using"):
        Pipeline(tmp_path)
    p.close()
    Pipeline(tmp_path).close()


def test_ingest_never_waits_for_the_llm(endpoint, client, monkeypatch):
    monkeypatch.setattr(config, "BATCH_SECONDS", 0.0)
    endpoint.delay = 0.5
    p = Pipeline(client=client)
    p.feed(LINES[0])
    t0 = time.perf_counter()
    for _ in range(50):
        p.tick()
        p.feed(LINES[1])
    assert time.perf_counter() - t0 < 0.4
    assert p.llm_state[0] == "busy"


def test_outage_backs_off_then_recovers(endpoint, client, monkeypatch):
    monkeypatch.setattr(pipeline, "BACKOFF_FIRST", 0.05)
    endpoint.status = 503
    p = Pipeline(client=client)
    p.feed(LINES[0])
    p.finish()
    state, detail = p.llm_state
    assert state == "error" and "503" in detail and p.pending
    endpoint.status = 0
    time.sleep(0.06)
    p.finish()
    assert p.llm_state == ("ok", "") and not p.pending


def test_template_that_changes_during_the_call_is_asked_again(endpoint, client, monkeypatch):
    monkeypatch.setattr(config, "BATCH_SECONDS", 0.0)
    p = Pipeline(client=client)
    p.feed("INFO job alpha done in shard one of cluster east with result good")
    endpoint.delay = 0.05
    p.tick()
    p.feed("INFO job beta done in shard one of cluster east with result good")
    p.finish()
    assert p.totals.classified == 1 and p.totals.reclassified == 1 and not p.pending


def test_poison_template_is_isolated(endpoint, client, monkeypatch):
    from conftest import verdict
    import json
    monkeypatch.setattr(pipeline, "BACKOFF_FIRST", 0.0)
    endpoint.reply = lambda items: "no" if any("poison" in t for _, t in items) else json.dumps({"results": [verdict(*i) for i in items]})
    p = Pipeline(client=client)
    client.profile.probed = True
    words = ["alpha", "poison", "gamma", "delta", "omega"]
    for w in words:
        p.feed(f"{w} " * (words.index(w) + 2))
    deadline = time.monotonic() + 10
    while p.pending and time.monotonic() < deadline:
        p.tick(final=True)
        time.sleep(0.005)
    unclassified = [t for c, t in p.templates.items() if not p.verdict(c)]
    assert not p.pending and len(unclassified) == 1 and "poison" in unclassified[0]


def test_call_budget(endpoint, tmp_path):
    client = llm.Client(endpoint.settings(max_calls_per_hour=1))
    p = Pipeline(client=client)
    p.feed(LINES[0])
    p.finish()
    p.feed(LINES[1])
    p.finish()
    assert p.totals.calls == 1 and p.llm_state[0] == "limited" and len(p.pending) == 1


def test_eviction_keeps_everything_consistent(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "MAX_PATTERNS", 5)
    p = Pipeline(tmp_path)
    for i in range(1, 21):
        p.feed("word " * i)
    p.checkpoint()
    assert len(p.patterns) == len(p.templates) == 5
    p.close()
    p = Pipeline(tmp_path)
    assert len(p.patterns) == 5 and len(p.store.patterns()) == 5
    p.close()


def test_marking_survives_a_restart_and_teaches_the_model(endpoint, client, tmp_path):
    p = Pipeline(tmp_path / "d", client)
    p.feed(LINES[0])
    p.finish()
    cid = next(iter(p.patterns))
    p.mark(cid, "watch")
    p.mark(cid, "ignore")
    p.mark(999, "ignore")  # gone meanwhile
    assert p.verdict(cid)[3] == "You marked this as normal. The AI said: because"
    p.close()
    p = Pipeline(tmp_path / "d", client)
    assert p.verdict(cid)[1:3] == ("low", "ignore")
    p.feed(LINES[1])
    p.mark(max(p.patterns), "alert")  # before the model had a look
    p.finish()
    assert p.verdict(max(p.patterns))[1:] == ("high", "alert", "You marked this as a problem.")
    p.feed(LINES[2])
    p.finish()
    system = endpoint.requests[-1]["messages"][0]["content"]
    assert f"\n{cid} | low/ignore | " in system and f"\n{cid} | critical/alert" not in system
    p.close()


def test_call_gap_reaches_the_client(client, monkeypatch):
    gaps = []
    real = client.classify
    monkeypatch.setattr(client, "classify", lambda items, messages, ttl=0, gap=None: gaps.append(gap) or real(items, messages))
    client.profile.probed = True
    p = Pipeline(client=client)
    p.feed(LINES[0])
    p.finish()
    p._called_at -= 1200
    p.feed(LINES[1])
    p.finish()
    assert gaps[0] is None and 1200 <= gaps[1] < 1210


def test_costs():
    from logpack.metrics import Metrics, Totals
    t = Totals(lines=10, raw_chars=4_000_000, calls=2, prompt=10_000, cached=8_000, output=1_000)
    m = Metrics.build(t, 3, config.LLMSettings(price_input=1.0, price_cached=0.1, price_output=2.0), (4.0, True))
    assert m.cost_raw == pytest.approx(1.0) and m.cost == pytest.approx((2_000 + 800 + 2_000) / 1e6)
    t.write_premium = 4_000 * 0.25  # 4,000 tokens stored in a five minute cache
    assert Metrics.build(t, 3, config.LLMSettings(price_input=1.0, price_cached=0.1, price_output=2.0), (4.0, True)).cost == pytest.approx(5_800 / 1e6)
    assert not Metrics.build(t, 3, config.LLMSettings(), (4.0, True)).priced


def test_the_time_zone_of_the_source_is_used_when_the_line_names_none():
    p = Pipeline()
    times = []
    for line, given in (("2026-10-10 14:00:00 INFO up", "2026-10-10T14:00:00.1Z"), ("2026-10-10T14:00:00+02:00 INFO up", "2026-10-10T12:00:00.1Z"),
                        ("2026-10-10 14:00:00 INFO up", None), ("2026-10-10 14:00:00 INFO up", "2026-10-10 15:00:00")):
        cid, _ = p.feed(line, "api", given)
        times.append(p.patterns[cid].last_ts)
    assert times == ["2026-10-10T14:00:00.1Z", "2026-10-10T14:00:00+02:00", "2026-10-10 14:00:00", "2026-10-10 14:00:00"]
