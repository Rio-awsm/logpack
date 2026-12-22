"""A small online shop to try logpack on. It logs like a real service, makes its own customers, and can break.

    http://localhost:8088/          the shop, with buttons to break and to repair it
    http://localhost:8088/break     the database goes away: orders fail, nginx answers 500
    http://localhost:8088/fix       and comes back
    http://localhost:8088/audit?after=0    its audit log, a "logging system" only a custom connector can read

Only the standard library, so it also runs without Docker: python demo/shop.py
"""
import json
import os
import random
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

PORT = int(os.environ.get("PORT", 8088))
FRONT = os.environ.get("FRONT", f"http://127.0.0.1:{PORT}")  # where the customers knock: nginx in the compose file
broken = threading.Event()
audit: deque[dict] = deque(maxlen=5000)
lock = threading.Lock()

PAGE = """<!doctype html><meta name=viewport content="width=device-width"><title>demo shop</title>
<body style="font:18px system-ui;max-width:32em;margin:3em auto;padding:0 1em">
<h1>Demo shop</h1><p>The database is <b>%s</b>.</p>
<p><a href=/break>Break the database</a> &nbsp; <a href=/fix>Repair it</a></p>
<p>Customers are ordering all the time. Watch the logpack dashboard.</p>"""


def log(level: str, part: str, message: str) -> None:
    now = time.time()
    print(f"{time.strftime('%Y-%m-%dT%H:%M:%S', time.gmtime(now))}.{int(now % 1 * 1000):03d}Z {level} [{part}] {message}", flush=True)


def record(event: str, **details) -> None:
    with lock:
        audit.append({"id": audit[-1]["id"] + 1 if audit else int(time.time()) * 100, "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "event": event, **details})


class Shop(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, status: int, body: str, kind: str = "application/json") -> None:
        data = body.encode()
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/break", "/fix"):
            if url.path == "/break" and not broken.is_set():
                broken.set()
                record("maintenance", user="admin", text="ERROR database server stopped by admin")
            elif url.path == "/fix" and broken.is_set():
                broken.clear()
                log("INFO", "db", "connection to 10.0.3.7:5432 restored after 3 attempts")
                record("maintenance", user="admin", text="database server started by admin")
            self.send_response(303)
            self.send_header("Location", "/")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif url.path == "/":
            self.answer(200, PAGE % ("DOWN" if broken.is_set() else "up"), "text/html; charset=utf-8")
        elif url.path == "/health":
            self.answer(200, '{"ok": true}')
        elif url.path == "/audit":
            after = int(parse_qs(url.query).get("after", ["0"])[0])
            with lock:
                self.answer(200, json.dumps([e for e in audit if e["id"] > after][:500]))
        elif url.path.startswith("/api/orders/"):
            self.order(url.path.rsplit("/", 1)[1])
        elif url.path.startswith("/api/products/"):
            took = random.randint(2, 40)
            log("DEBUG", "cache", f"{random.choice(['hit', 'miss'])} key=product:{url.path.rsplit('/', 1)[1]} in {took}ms")
            self.answer(200, '{"product": "ok"}')
        else:
            self.answer(404, '{"error": "not found"}')

    def order(self, number: str) -> None:
        user, amount, took = random.randint(1000, 9999), random.randint(500, 20000) / 100, random.randint(20, 400)
        log("INFO", "checkout", f"order {number} received from user {user} amount={amount:.2f}")
        if broken.is_set():
            log("ERROR", "db", f"connection refused to 10.0.3.7:5432 after {took}ms")
            log("ERROR", "checkout", f"order {number} could not be saved: database unavailable")
            return self.answer(500, '{"error": "try again later"}')
        if random.random() < 0.06:
            log("WARN", "payments", f"card declined for user {user} reason={random.choice(['insufficient_funds', 'expired_card', 'fraud_check'])}")
            return self.answer(402, '{"error": "card declined"}')
        log("INFO", "checkout", f"order {number} paid and saved in {took}ms")
        record("order", user=user, text=f"order {number} saved for user {user}")
        self.answer(200, '{"order": "ok"}')


def customers() -> None:
    number = 48211
    while True:
        time.sleep(random.uniform(0.05, 0.35))
        dice = random.random()
        if dice < 0.45:
            number += 1
            path = f"/api/orders/{number}"
        elif dice < 0.97:
            path = f"/api/products/{random.randint(1, 400)}"
        else:
            path = random.choice(["/wp-login.php", "/old-catalog", "/favicon.ico"])
        try:
            urllib.request.urlopen(FRONT + path, timeout=5).read()
        except (urllib.error.URLError, OSError):
            pass


if __name__ == "__main__":
    log("INFO", "main", f"shop listening on port {PORT}")
    threading.Thread(target=customers, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", PORT), Shop).serve_forever()
