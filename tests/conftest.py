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
        self.auto_cache = False  # True: any prompt with a known system part | "whole request"
        self.explicit_cache = ""  # the marker it understands: cache_control | prompt_cache_breakpoint
        self.usage = True  # False: leave it out | a dict to send instead
        self.stop_reason = "end_turn"  # Anthropic format only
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
                if fake.key and fake.key not in (self.headers.get("x-api-key"), self.headers.get("Authorization", "").removeprefix("Bearer ")):
                    self.answer(401, {"error": {"message": "bad key"}})
                    return False
                if not self.path.startswith(fake.prefix + "/"):
                    self.answer(404, {"error": {"message": "no such path"}})
                    return False
                return True

            def do_GET(self):
                if self.allowed():
                    self.answer(200, {"object": "list", "data": [
                        {"id": i, "object": "model", "created": 0, "owned_by": "x"} for i in ("fake-small", "models/fake-large")]})

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
                if self.allowed():
                    answer = fake.messages if self.path.endswith("/messages") else fake.chat
                    self.answer(*answer(json.loads(raw), raw))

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
        prompt, cached = len(raw) // 4, 0
        key = raw if self.auto_cache == "whole request" else text
        if (self.auto_cache or self.explicit_cache and isinstance(system, list) and self.explicit_cache in system[0]) and key in self._seen:
            cached = len(text) // 4
        self._seen.add(key)
        content = self.answer_to(body["messages"][-1]["content"])
        usage = {"prompt_tokens": prompt, "completion_tokens": len(content) // 4, "total_tokens": 0,
                 "prompt_tokens_details": {"cached_tokens": cached}} if self.usage is True else self.usage or None
        return 200, {"id": "x", "object": "chat.completion", "created": 0, "model": body["model"], "usage": usage,
                     "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}]}

    def messages(self, body, raw):
        """Anthropic's format."""
        self.requests.append(body)
        for word, message in self.rejects.items():
            if f'"{word}"' in raw:
                return 400, {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
        text = body["system"][0]["text"] if "system" in body else ""
        total, read, written = len(raw) // 4, 0, 0
        if text and "cache_control" in body["system"][0]:
            read, written = (len(text) // 4, 0) if text in self._seen else (0, len(text) // 4)
            self._seen.add(text)
        content = self.answer_to(body["messages"][-1]["content"])
        return 200, {"id": "msg_x", "type": "message", "role": "assistant", "model": body["model"], "stop_reason": self.stop_reason,
                     "stop_sequence": None, "content": [{"type": "thinking", "thinking": "", "signature": "s"}, {"type": "text", "text": content}],
                     "usage": {"input_tokens": total - read - written, "cache_read_input_tokens": read,
                               "cache_creation_input_tokens": written, "output_tokens": 5}}

    def answer_to(self, user):
        items = []
        if "## Classify" in user:
            for line in user.split("## Classify")[1].splitlines()[1:]:
                cid, _, template = line.partition(" | ")
                items.append((int(cid), template))
        return self.reply(items) if self.reply and items else json.dumps({"results": [verdict(*i) for i in items]})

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
