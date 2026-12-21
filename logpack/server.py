"""One port for everything: the dashboard in a browser, the state API and log ingestion.

    GET  /            the terminal dashboard, in the browser (textual-serve runs one process per tab)
    GET  /api/state   what `logpack dash` polls
    POST /ingest      lines as text, or JSON (one object per line, or an array); ?source=name
    GET  /healthz     for container health checks, never needs the token
"""
import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import shlex
import subprocess
import sys
from base64 import b64decode
from urllib.parse import urlsplit

from aiohttp import web
from textual_serve.server import Server as TextualServer

from logpack import config
from logpack.engine import Engine
from logpack.sources import Batch

log = logging.getLogger("logpack")

MAX_BODY = 64 << 20
MAX_WEB_SESSIONS = 20  # each open browser tab is a process
COOKIE = "logpack_session"


def clean_source(name: str) -> str:
    return re.sub(r"[^\w./:@-]+", "_", name.strip())[:80]


def parse_body(text: str, source: str) -> list[Batch]:
    """Split a request body into lines per source. JSON records may name their own source."""
    text = text.strip("\ufeff\r\n")
    if text.lstrip().startswith("["):
        try:
            records = json.loads(text)
        except ValueError:
            records = None  # a plain text line such as "[error] ..."
        if isinstance(records, list):
            text = "\n".join(json.dumps(r, ensure_ascii=False) if isinstance(r, dict) else str(r) for r in records)
    batches: dict[str, Batch] = {}
    for line in text.splitlines():
        name = source or _source_of(line) or "http"
        batches.setdefault(name, Batch(name, [])).lines.append(line)
    return list(batches.values())


def _source_of(line: str) -> str:
    """The container or service a shipper such as Fluent Bit or Vector recorded in the line."""
    if not line.startswith("{"):
        return ""
    try:
        rec = json.loads(line)
    except ValueError:
        return ""
    k8s = rec.get("kubernetes")
    name = (k8s.get("container_name") if isinstance(k8s, dict) else None) or rec.get("container_name") or rec.get("service")
    return clean_source(name.lstrip("/")) if isinstance(name, str) else ""


class LogpackServer(TextualServer):
    def __init__(self, engine: Engine, settings: config.Settings):
        command = [sys.executable, "-m", "logpack", "dash"]
        super().__init__(subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command),
                         host=settings.server.host, port=settings.server.port, title="logpack")
        self.engine, self.settings = engine, settings
        self.token = settings.server.token
        self.session = hashlib.sha256(f"logpack-session:{self.token}".encode()).hexdigest()
        self.web_sessions = 0
        # Inherited by the dashboard processes; the token stays out of their command line
        os.environ["LOGPACK_URL"] = settings.url
        os.environ["LOGPACK_TOKEN"] = self.token

    # ------------------------------------------------------------ app
    async def _make_app(self) -> web.Application:
        app = await super()._make_app() if self.settings.server.web else web.Application()
        app._client_max_size = MAX_BODY
        app.middlewares.append(self._auth)
        app.add_routes([web.get("/healthz", self._healthz), web.get("/api/state", self._state), web.post("/ingest", self._ingest)])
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
        if self.web_sessions >= MAX_WEB_SESSIONS:
            raise web.HTTPServiceUnavailable(text="too many open dashboards\n")
        self.web_sessions += 1
        try:
            return await super().handle_websocket(request)
        finally:
            self.web_sessions -= 1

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

    async def _ingest(self, request: web.Request) -> web.Response:
        body = await request.read()  # aiohttp has already undone gzip or deflate
        source = clean_source(request.query.get("source") or request.headers.get("X-Logpack-Source", ""))
        batches = parse_body(body.decode("utf-8", "replace"), source)
        accepted = 0
        for batch in batches:
            if not await asyncio.to_thread(self.engine.submit, batch):
                # nothing of this batch was taken; say how much was, so a client can avoid sending it twice
                return web.json_response({"error": "busy", "accepted": accepted}, status=503, headers={"Retry-After": "2"})
            accepted += len(batch.lines)
        return web.json_response({"accepted": accepted})

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> web.AppRunner:
        runner = web.AppRunner(await self._make_app(), access_log=None)
        await runner.setup()
        try:
            await web.TCPSite(runner, self.host, self.port).start()
        except OSError as e:
            await runner.cleanup()
            raise config.ConfigError(f"cannot listen on {self.host}:{self.port}: {e.strerror or e}. "
                                     "Is another logpack server running?") from None
        return runner
