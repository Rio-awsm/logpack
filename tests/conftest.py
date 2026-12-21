"""A fake OpenAI-compatible endpoint whose quirks can be switched on, and helpers around it."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from logpack import config, llm


class FakeEndpoint:
    """rejects: words that make a request fail with 400 when its JSON body contains them."""

    def __init__(self):
        self.rejects: dict[str, str] = {}
        self.reply = None  # callable(items) -> str, to answer something odd
        self.status = 0  # answer every chat request with this error
        self.auto_cache = False
        self.explicit_cache = False
        self.usage = True
        self.key = ""
        self.prefix = "/v1"
        self.delay = 0.0
        self.requests: list[dict] = []
        self._seen: set[str] = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def answer(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def allowed(self):
                if fake.key and self.headers.get("Authorization") != f"Bearer {fake.key}":
                    self.answer(401, {"error": {"message": "bad key"}})
                    return False
                if not self.path.startswith(fake.prefix + "/"):
                    self.answer(404, {"error": {"message": "no such path"}})
                    return False
                return True

            def do_GET(self):
                if self.allowed():
                    self.answer(200, {"object": "list", "data": [
                        {"id": i, "object": "model", "created": 0, "owned_by": "x"} for i in ("fake-small", "fake-large")]})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if self.allowed():
                    self.answer(*fake.chat(json.loads(raw), raw))

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_port}/v1"
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()

    def chat(self, body, raw):
        time.sleep(self.delay)
        self.requests.append(body)
        if self.status:
            return self.status, {"error": {"message": f"forced {self.status}"}}
        for word, message in self.rejects.items():
            if f'"{word}"' in raw:
                return 400, {"error": {"message": message}}
        system = next((m["content"] for m in body["messages"] if m["role"] == "system"), "")
        text = system if isinstance(system, str) else system[0]["text"]
        marked = isinstance(system, list)
        prompt, cached = len(raw) // 4, 0
        if self.explicit_cache and marked:
            cached = len(text) // 4
        elif self.auto_cache and text in self._seen:
            cached = len(text) // 4
        self._seen.add(text)
        items = []
        user = body["messages"][-1]["content"]
        if "## Classify" in user:
            for line in user.split("## Classify")[1].splitlines()[1:]:
                cid, _, template = line.partition(" | ")
                items.append((int(cid), template))
        content = self.reply(items) if self.reply and items else json.dumps({"results": [verdict(*i) for i in items]})
        usage = {"prompt_tokens": prompt, "completion_tokens": len(content) // 4, "total_tokens": 0,
                 "prompt_tokens_details": {"cached_tokens": cached}} if self.usage else None
        return 200, {"id": "x", "object": "chat.completion", "created": 0, "model": body["model"], "usage": usage,
                     "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]}

    def settings(self, **kw):
        return config.LLMSettings(**{"base_url": self.url, "api_key": self.key, "model": "fake-small", "timeout": 10, **kw})


def verdict(cid, template):
    bad = any(w in template for w in ("ERROR", "refused", "SERVER_ERROR"))
    return {"id": cid, "name": f"Pattern {cid}", "severity": "critical" if bad else "low",
            "action": "alert" if bad else "ignore", "reason": "because"}


@pytest.fixture
def endpoint():
    fake = FakeEndpoint()
    yield fake
    fake.server.shutdown()
    fake.server.server_close()


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No real config, no LOGPACK_* leaking in, no waiting between cache probes."""
    import os
    for name in list(os.environ):
        if name.startswith("LOGPACK_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("LOGPACK_CONFIG", str(tmp_path / "config.toml"))
    monkeypatch.setenv("LOGPACK_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(llm.Client, "PROBE_PAUSE", 0.0)


def wait_for(condition, timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = condition()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("timed out waiting for a condition")
