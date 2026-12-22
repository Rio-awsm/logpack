"""The whole server in one process: real HTTP, real WebSocket, real dashboard subprocess."""
import asyncio
import base64
import gzip
import logging
import socket
import threading
import time

import aiohttp
import pytest
from conftest import wait_for

import logpack
from logpack import config, llm
from logpack.client import RemoteFeed, Sender, ServerError, request
from logpack.engine import Engine
from logpack.pipeline import Pipeline
from logpack.ingest import parse_body
from logpack.server import LogpackServer


class Running:
    def __init__(self, tmp_path, client=None, token=""):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            port = s.getsockname()[1]
        self.settings = config.Settings(server=config.ServerSettings(port=port, token=token))
        self.url, self.token = self.settings.url, token
        self.engine = Engine(Pipeline(tmp_path / "srv", client), [])
        self.loop = asyncio.new_event_loop()
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        self.server = LogpackServer(self.engine, self.settings)
        self.runner = self.call(self.server.start())
        self.engine.start()

    def call(self, coro, timeout=60):
        return asyncio.run_coroutine_threadsafe(coro, self.loop).result(timeout)

    def state(self):
        return RemoteFeed(self.url, self.token).state()

    def stop(self):
        self.engine.stop()
        self.call(self.runner.cleanup())
        self.loop.call_soon_threadsafe(self.loop.stop)


@pytest.fixture
def start(tmp_path, monkeypatch):
    # the server exports these for its dashboard processes; monkeypatch puts them back afterwards
    monkeypatch.setenv("LOGPACK_URL", "")
    monkeypatch.setenv("LOGPACK_TOKEN", "")
    running = []

    def _start(**kw):
        running.append(Running(tmp_path, **kw))
        return running[-1]
    yield _start
    for r in running:
        r.stop()


def browser_login(password):
    return {"Authorization": "Basic " + base64.b64encode(f"me:{password}".encode()).decode()}


def post(url, data, headers=None):
    async def go():
        async with aiohttp.ClientSession() as s, s.post(url, data=data, headers=headers) as r:
            return r.status, await r.json()
    return asyncio.run(go())


def test_ingest_classify_and_alert(start, endpoint):
    srv = start(client=llm.Client(endpoint.settings()))
    assert post(f"{srv.url}/ingest?source=api", b"ERROR [db] refused\nINFO [web] fine\n") == (200, {"accepted": 2})
    assert post(f"{srv.url}/ingest?source=api", gzip.compress(b"INFO [web] fine\n" * 3), {"Content-Encoding": "gzip"})[1] == {"accepted": 3}
    state = wait_for(lambda: (s := srv.state())["severities"].get("critical") and s)
    assert state["sources"] == {"api": 5} and state["metrics"]["lines"] == 5
    assert [(e["kind"], e["severity"], e["sources"]) for e in state["events"]] == [("new", "critical", ["api"])]
    assert RemoteFeed(srv.url).state(state["seq"])["events"] == [], "only news since the last poll"
    assert request(f"{srv.url}/api/state?since=0")["rows"][0]["severity"] == "critical"


def test_a_person_overrules_the_model(start, endpoint):
    srv = start(client=llm.Client(endpoint.settings()), token="s3cret")
    feed = RemoteFeed(srv.url, "s3cret")
    post(f"{srv.url}/ingest?source=api", b"ERROR [db] refused\n", {"Authorization": "Bearer s3cret"})
    row = wait_for(lambda: (rows := feed.state()["rows"]) and rows[0]["severity"] and rows[0])
    assert row["action"] == "alert"
    feed.mark(row["cid"], "ignore")
    row = wait_for(lambda: (r := feed.state()["rows"][0])["action"] == "ignore" and r)
    assert row["severity"] == "low" and row["reason"] == "You marked this as normal. The AI said: because"
    for data, kind, status in ((b'{"cid": 1, "action": "ignore"}', "text/plain", 415), (b'{"cid": 1, "action": "x"}', "application/json", 400),
                               (b"[]", "application/json", 400)):
        async def go():
            async with aiohttp.ClientSession(headers={"Authorization": "Bearer s3cret", "Content-Type": kind}) as s, \
                    s.post(f"{srv.url}/api/mark", data=data) as r:
                return r.status
        assert asyncio.run(go()) == status
    with pytest.raises(ServerError, match="token"):
        RemoteFeed(srv.url).mark(1, "ignore")


def test_alert_that_returns_after_silence_is_announced_again(start, endpoint):
    srv = start(client=llm.Client(endpoint.settings()))
    post(f"{srv.url}/ingest?source=api", b"ERROR [db] refused\n")
    wait_for(lambda: srv.state()["events"])
    for p in srv.engine.p.patterns.values():
        p.last_wall -= 3600
    post(f"{srv.url}/ingest?source=api", b"ERROR [db] refused\nERROR [db] refused\n")
    events = wait_for(lambda: len(found := srv.state()["events"]) > 1 and found)
    assert [e["kind"] for e in events] == ["new", "back"]


@pytest.mark.parametrize("body, source, want", [
    ("a\nb\n", "", {"http": ["a", "b"]}), ("[error] not json", "x", {"x": ["[error] not json"]}),
    ('{"log":"a","container_name":"/web"}\n{"log":"b","kubernetes":{"container_name":"api"}}', "", {
        "web": ['{"log":"a","container_name":"/web"}'], "api": ['{"log":"b","kubernetes":{"container_name":"api"}}']}),
    ('[{"message": "a"}, "b"]', "s", {"s": ['{"message": "a"}', "b"]}), ("", "s", {}),
])
def test_parse_body(body, source, want):
    assert {b.source: b.lines for b in parse_body(body, source)} == want


def test_shipper_endpoints_and_metrics(start):
    srv = start(token="s3cret")
    auth = {"Authorization": "Bearer s3cret"}

    async def go():
        async with aiohttp.ClientSession(headers=auth) as s:
            async def call(method, path, **kw):
                async with s.request(method, srv.url + path, **kw) as r:
                    return r.status, await r.text(), r.headers
            loki = {"streams": [{"stream": {"app": "a"}, "values": [["1", "ERROR x"]]}]}
            otlp = {"resourceLogs": [{"scopeLogs": [{"logRecords": [{"body": {"stringValue": "y"}}]}]}]}
            bulk = b'{"index":{}}\n{"message":"z"}\n'
            return [await call("POST", "/loki/api/v1/push", json=loki), await call("POST", "/v1/logs", json=otlp),
                    await call("GET", "/elasticsearch/"), await call("POST", "/elasticsearch/_bulk", data=bulk),
                    await call("POST", "/elasticsearch/logs-x/_bulk", data=bulk),
                    await call("POST", "/loki/api/v1/push", data=b"junk"), await call("POST", "/v1/logs", data=b"\xff"),
                    await call("POST", "/elasticsearch/_bulk", data=b"junk")]
    replies = asyncio.run(go())
    assert [r[0] for r in replies] == [204, 200, 200, 200, 200, 400, 400, 400]
    assert replies[1][1] == "{}" and replies[2][2]["X-Elastic-Product"] == "Elasticsearch" and '"errors": false' in replies[3][1]
    wait_for(lambda: srv.state()["sources"] == {"a": 1, "otlp": 1, "elastic": 2})

    async def scrape(headers):
        async with aiohttp.ClientSession() as s, s.get(srv.url + "/metrics", headers=headers) as r:
            return r.status, await r.text()
    status, text = asyncio.run(scrape(auth))
    assert status == 200 and "4" in text and asyncio.run(scrape({}))[0] == 401


def test_token_guards_everything_but_health(start):
    srv = start(token="s3cret")
    with pytest.raises(ServerError, match="token"):
        RemoteFeed(srv.url, "wrong").state()
    assert RemoteFeed(srv.url, "s3cret").state()["status"] == "live"

    async def go():
        async with aiohttp.ClientSession() as s:
            codes = []
            for path in ("/", "/api/state", "/ws", "/static/css/xterm.css", "/healthz"):
                async with s.get(srv.url + path) as r:
                    codes.append(r.status)
            async with s.post(srv.url + "/ingest", data=b"x") as r:
                codes.append(r.status)
            async with s.get(srv.url, headers=browser_login("s3cret")) as r:
                codes.append((r.status, "logpack_session" in r.cookies))
        return codes
    assert asyncio.run(go()) == [401, 401, 401, 401, 200, 401, (200, True)]


def test_dashboard_in_the_browser(start):
    """Open the page like a browser does, then read real terminal output from the WebSocket."""
    srv = start(token="s3cret")
    post(f"{srv.url}/ingest?source=checkout-api", b"INFO hello world\n", {"Authorization": "Bearer s3cret"})

    async def go():
        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as s:
            async with s.get(srv.url, headers=browser_login("s3cret")) as r:
                page = await r.text()
            with pytest.raises(aiohttp.WSServerHandshakeError) as refused:
                await s.ws_connect(srv.url + "/ws", headers={"Origin": "https://evil.example"})
            screen = b""
            async with s.ws_connect(srv.url + "/ws?width=200&height=50", headers={"Origin": srv.url}) as ws:
                async with asyncio.timeout(40):
                    async for msg in ws:
                        screen += msg.data if msg.type == aiohttp.WSMsgType.BINARY else b""
                        if b"1 log line from" in screen and b"live" in screen:
                            break
            return page, refused.value.status
    page, refused = asyncio.run(go())
    assert f"ws://127.0.0.1:{srv.settings.server.port}/ws" in page and refused == 403


def test_stopping_does_not_wait_for_open_dashboards(start):
    srv = start()

    async def go():
        async with aiohttp.ClientSession() as s, s.ws_connect(srv.url + "/ws?width=100&height=30") as ws:
            screen = b""
            async with asyncio.timeout(40):
                while b"live" not in screen:
                    screen += (await ws.receive()).data or b""
            t0 = time.monotonic()
            await asyncio.gather(asyncio.to_thread(srv.call, srv.runner.cleanup()), drain(ws))
            return time.monotonic() - t0

    async def drain(ws):
        async for _ in ws:
            pass
    assert asyncio.run(go()) < 9


def test_python_handler(start):
    srv = start()
    handler = logpack.LogpackHandler(srv.url, source="billing")
    logger = logging.getLogger("billing.jobs")
    logger.propagate = False
    logger.addHandler(handler)
    try:
        1 / 0
    except ZeroDivisionError:
        logger.exception("job failed")
    logger.removeHandler(handler)
    handler.close()
    rows = wait_for(lambda: srv.state()["rows"])
    assert len(rows) == 1 and rows[0]["sources"] == {"billing": 1}
    assert rows[0]["template"].startswith("ERROR [billing.jobs] job failed") and "ZeroDivisionError" in rows[0]["template"]


def test_sender_survives_an_absent_server(start):
    sender = Sender("http://127.0.0.1:9", "x", max_buffer=5)
    for i in range(20):
        sender.send(str(i))
    wait_for(lambda: sender.last_error)
    srv = start()
    sender.endpoint = f"{srv.url}/ingest?source=x"
    sender.close(timeout=10)
    assert sender.dropped == 15 and wait_for(lambda: srv.state()["sources"]) == {"x": 5}


def test_port_in_use_is_explained(start):
    srv = start()
    with pytest.raises(config.ConfigError, match="cannot listen"):
        asyncio.run(LogpackServer(srv.engine, srv.settings).start())


def test_health_reports_a_dead_engine(start):
    srv = start()
    srv.engine.p.tick = lambda *a: 1 / 0
    wait_for(lambda: srv.engine.failed)

    async def go():
        async with aiohttp.ClientSession() as s, s.get(srv.url + "/healthz") as r:
            return r.status
    assert asyncio.run(go()) == 500 and srv.state()["status"] == "error"
