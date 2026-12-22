"""One port for everything: the dashboard in a browser, the state API and log ingestion.

    GET  /              the terminal dashboard, in the browser (textual-serve runs one process per tab)
    GET  /api/state     what `logpack dash` polls
    POST /api/mark      a person's verdict: {"cid": 7, "action": "alert" | "watch" | "ignore"}
    GET  /metrics       for Prometheus
    GET  /healthz       for container health checks, never needs the token
    POST /ingest        lines as text, or JSON (one object per line, or an array); ?source=name
    POST /loki/api/v1/push, /v1/logs, /elasticsearch/_bulk    see ingest.py
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import shlex
import subprocess
import sys
from base64 import b64decode
from urllib.parse import urlsplit

from aiohttp import web
from textual_serve.server import Server as TextualServer

from logpack import config, ingest
from logpack.engine import Engine
from logpack.sources import Batch

log = logging.getLogger("logpack")

MAX_BODY = 64 << 20
MAX_WEB_SESSIONS = 20  # each open browser tab is a process
COOKIE = "logpack_session"


class LogpackServer(TextualServer):
    def __init__(self, engine: Engine, settings: config.Settings):
        command = [sys.executable, "-m", "logpack", "dash"]
        super().__init__(subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command),
                         host=settings.server.host, port=settings.server.port, title="logpack")
        self.engine, self.settings = engine, settings
        self.token = settings.server.token
        self.session = hashlib.sha256(f"logpack-session:{self.token}".encode()).hexdigest()
        self.web_sessions: set[asyncio.Task] = set()
        # Inherited by the dashboard processes; the token stays out of their command line
        os.environ["LOGPACK_URL"] = settings.url
        os.environ["LOGPACK_TOKEN"] = self.token

    # ------------------------------------------------------------ app
    async def _make_app(self) -> web.Application:
        app = await super()._make_app() if self.settings.server.web else web.Application()
        app._client_max_size = MAX_BODY
        app.middlewares.append(self._auth)
        app.on_shutdown.append(self._end_sessions)
        app.add_routes([
            web.get("/healthz", self._healthz), web.get("/api/state", self._state),
            web.post("/api/mark", self._mark), web.get("/metrics", self._metrics),
            web.post("/ingest", self._ingest),
            web.post("/loki/api/v1/push", self._loki),
            web.post("/v1/logs", self._otlp),
            web.get("/elasticsearch", self._elastic_info), web.get("/elasticsearch/", self._elastic_info),
            web.get("/elasticsearch/_license", self._elastic_license),
            web.route("*", "/elasticsearch/_bulk", self._elastic_bulk),
            web.route("*", "/elasticsearch/{index}/_bulk", self._elastic_bulk),
        ])
        return app

    async def on_startup(self, app: web.Application) -> None:
        pass  # the parent prints a banner

    @web.middleware
    async def _auth(self, request: web.Request, handler):
        if not self.token or request.path == "/healthz":
            return await handler(request)
        scheme, _, value = request.headers.get("Authorization", "").partition(" ")
        basic = False
        if scheme.lower() == "basic":  # what a browser sends after asking; any user name, token as password
            try:
                value, basic = b64decode(value).decode().partition(":")[2], True
            except ValueError:
                value = ""
        same = lambda a, b: hmac.compare_digest(a.encode(), b.encode())
        if same(value.strip(), self.token) or same(request.cookies.get(COOKIE, ""), self.session):
            response = await handler(request)
            if basic and not response.prepared:
                # browsers do not reliably repeat Basic credentials when opening a WebSocket
                response.set_cookie(COOKIE, self.session, httponly=True, samesite="Strict")
            return response
        return web.Response(status=401, text="token required\n", headers={"WWW-Authenticate": 'Basic realm="logpack"'})

    # ------------------------------------------------------------ dashboard in the browser
    async def handle_index(self, request: web.Request):
        # textual-serve builds absolute URLs from its bind address; use the address the browser used,
        # which also works through port mappings and reverse proxies
        proto = request.headers.get("X-Forwarded-Proto", request.scheme)
        self.public_url = f"{proto}://{request.host}"
        return await super().handle_index(request)

    async def handle_websocket(self, request: web.Request) -> web.StreamResponse:
        origin = request.headers.get("Origin")
        if origin and urlsplit(origin).netloc != request.host:
            raise web.HTTPForbidden(text="cross-origin connection refused\n")  # another site reading the logs
        if len(self.web_sessions) >= MAX_WEB_SESSIONS:
            raise web.HTTPServiceUnavailable(text="too many open dashboards\n")
        task = asyncio.current_task()
        self.web_sessions.add(task)
        try:
            return await super().handle_websocket(request)
        finally:
            self.web_sessions.discard(task)

    async def _end_sessions(self, app: web.Application) -> None:
        """Browsers never hang up by themselves, and aiohttp would wait for them."""
        for task in list(self.web_sessions):
            task.cancel()

    # ------------------------------------------------------------ API
    async def _healthz(self, request: web.Request) -> web.Response:
        if self.engine.failed:
            return web.Response(status=500, text="engine stopped\n")
        return web.Response(text="ok\n")

    async def _state(self, request: web.Request) -> web.Response:
        try:
            since = int(request.query.get("since", 0))
        except ValueError:
            raise web.HTTPBadRequest(text="since must be a number\n") from None
        return web.json_response(self.engine.state(since))

    async def _mark(self, request: web.Request) -> web.Response:
        # Another website can make a browser post text here, but not JSON: that needs a permission we never give
        if request.content_type != "application/json":
            raise web.HTTPUnsupportedMediaType(text="send JSON\n")
        try:
            body = await request.json()
            self.engine.mark(int(body["cid"]), body["action"])
        except (ValueError, KeyError, TypeError) as e:
            raise web.HTTPBadRequest(text=f"expected {{\"cid\": number, \"action\": \"alert|watch|ignore\"}}: {e}\n") from None
        return web.json_response({"ok": True})

    async def _metrics(self, request: web.Request) -> web.Response:
        return web.Response(text=prometheus(self.engine.state()), headers={"Content-Type": "text/plain; version=0.0.4; charset=utf-8"})

    # ------------------------------------------------------------ log input
    async def _submit(self, batches: list[Batch]) -> int:
        """Queue every batch. 503 when the engine is too far behind; shippers retry that."""
        accepted = 0
        for batch in batches:
            if not await asyncio.to_thread(self.engine.submit, batch):
                raise web.HTTPServiceUnavailable(text=json.dumps({"error": "busy", "accepted": accepted}),
                                                 content_type="application/json", headers={"Retry-After": "2"})
            accepted += len(batch.lines)
        return accepted

    @staticmethod
    def _parse(parser, *args):
        try:
            return parser(*args)
        except ValueError as e:
            raise web.HTTPBadRequest(text=f"{e}\n") from None

    async def _ingest(self, request: web.Request) -> web.Response:
        body = await request.read()  # aiohttp has already undone gzip, deflate and the like
        source = ingest.clean_source(request.query.get("source") or request.headers.get("X-Logpack-Source", ""))
        batches = ingest.parse_body(body.decode("utf-8", "replace"), source)
        return web.json_response({"accepted": await self._submit(batches)})

    async def _loki(self, request: web.Request) -> web.Response:
        await self._submit(self._parse(ingest.parse_loki, await request.read(), request.content_type, MAX_BODY))
        return web.Response(status=204)

    async def _otlp(self, request: web.Request) -> web.Response:
        await self._submit(self._parse(ingest.parse_otlp, await request.read(), request.content_type))
        body, content_type = ingest.otlp_reply(request.content_type)
        return web.Response(body=body, content_type=content_type)

    # Elasticsearch clients check what they talk to before they send anything
    ELASTIC = {"X-Elastic-Product": "Elasticsearch"}

    async def _elastic_info(self, request: web.Request) -> web.Response:
        return web.json_response({"name": "logpack", "cluster_name": "logpack", "cluster_uuid": "logpack", "tagline": "You Know, for Search",
                                  "version": {"number": "8.17.0", "build_flavor": "default", "lucene_version": "9.12.0",
                                              "minimum_wire_compatibility_version": "7.17.0",
                                              "minimum_index_compatibility_version": "7.0.0"}}, headers=self.ELASTIC)

    async def _elastic_license(self, request: web.Request) -> web.Response:
        return web.json_response({"license": {"uid": "logpack", "type": "basic", "status": "active"}}, headers=self.ELASTIC)

    async def _elastic_bulk(self, request: web.Request) -> web.Response:
        body = await request.read()
        batches, items = self._parse(ingest.parse_bulk, body.decode("utf-8", "replace"))
        await self._submit(batches)
        return web.json_response({"took": 0, "errors": False, "items": items}, headers=self.ELASTIC)

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> web.AppRunner:
        runner = web.AppRunner(await self._make_app(), access_log=None, shutdown_timeout=3)
        await runner.setup()
        try:
            await web.TCPSite(runner, self.host, self.port).start()
        except OSError as e:
            await runner.cleanup()
            raise config.ConfigError(f"cannot listen on {self.host}:{self.port}: {e.strerror or e}. "
                                     "Is another logpack server running?") from None
        return runner


def prometheus(state: dict) -> str:
    """The state as Prometheus text. Pattern names stay out of the labels: they are unbounded."""
    m, out = state["metrics"], []

    def metric(name: str, kind: str, help: str, samples: list[tuple[dict, float]]) -> None:
        out.extend((f"# HELP logpack_{name} {help}", f"# TYPE logpack_{name} {kind}"))
        for labels, value in samples:
            inner = ",".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in labels.items())  # same escapes
            out.append(f"logpack_{name}{{{inner}}} {value}" if inner else f"logpack_{name} {value}")

    metric("lines_total", "counter", "Log messages received per source; the indented lines that continue one are not counted.", [({"source": s}, n) for s, n in state["sources"].items()])
    severities = {s: state["severities"].get(s, 0) for s in ("critical", "high", "medium", "low", "pending")}
    metric("patterns", "gauge", "Known patterns by severity; pending ones have no verdict yet.",
           [({"severity": s}, n) for s, n in severities.items()])
    metric("pattern_lines_total", "counter", "Log lines by the severity of their pattern.",
           [({"severity": s}, n) for s, n in state["severity_lines"].items()])
    metric("llm_calls_total", "counter", "Requests sent to the model.", [({}, m["calls"])])
    metric("llm_tokens_total", "counter", "Tokens by kind; cached (read) and written are parts of prompt.",
           [({"kind": k}, m[k]) for k in ("prompt", "cached", "written", "output")])
    if state["connectors"]:
        metric("connector_up", "gauge", "0 while a custom connector is failing.",
               [({"connector": c["name"]}, 0 if c["state"] == "error" else 1) for c in state["connectors"]])
    metric("llm_up", "gauge", "0 while the model cannot be used.", [({}, 0 if state["llm"]["state"] in ("error", "off") else 1)])
    return "\n".join(out) + "\n"
