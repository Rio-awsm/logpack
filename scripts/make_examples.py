"""Create realistic example logs in examples/ (each hides one incident).

    python scripts/make_examples.py

examples/nginx_access.log  web server: normal traffic, then the upstream dies -> 502/504 spike
examples/payments_app.log  JSON app logs: the payment provider times out, circuit breaker opens
examples/auth.log          Linux sshd/syslog: normal logins, then an SSH brute-force attack
"""
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "examples"
R = random.Random(7)
START = datetime(2026, 10, 10, 14, 0, 0, tzinfo=timezone.utc)


def nginx(n=4000):
    paths = ["/", "/products/{}", "/api/cart", "/api/checkout", "/api/products/{}/reviews", "/static/app.{}.js",
             "/images/{}.webp", "/login", "/healthz"]
    agents = ['"Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/129.0"', '"Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)"',
              '"curl/8.9.1"', '"kube-probe/1.31"']
    t = START
    with open(OUT / "nginx_access.log", "w", encoding="utf-8", newline="\n") as f:
        for i in range(n):
            t += timedelta(milliseconds=R.randint(50, 600))
            outage = 2600 <= i < 2950
            if outage:
                status = R.choice([502, 502, 504, 200])
            else:
                status = R.choices([200, 304, 301, 404, 499], [86, 6, 2, 5, 1])[0]
            path = R.choice(paths).format(R.randint(1, 9999))
            method = "POST" if path in ("/api/cart", "/api/checkout", "/login") else "GET"
            size = 0 if status in (304, 502, 504) else R.randint(200, 90000)
            f.write(f'10.{R.randint(0, 3)}.{R.randint(0, 255)}.{R.randint(1, 254)} - - '
                    f'[{t.strftime("%d/%b/%Y:%H:%M:%S")} +0000] "{method} {path} HTTP/1.1" {status} {size} '
                    f'"-" {R.choice(agents)}\n')


def payments(n=3000):
    t = START
    with open(OUT / "payments_app.log", "w", encoding="utf-8", newline="\n") as f:
        for i in range(n):
            t += timedelta(milliseconds=R.randint(100, 900))
            ts = t.isoformat(timespec="milliseconds").replace("+00:00", "Z")
            order = f"ord_{R.getrandbits(40):010x}"
            if 1800 <= i < 2100 and R.random() < 0.6:
                rec = R.choice([
                    {"level": "error", "msg": "payment provider timeout", "provider": "stripe", "order": order,
                     "timeout_ms": 10000},
                    {"level": "error", "msg": "charge failed after retries", "order": order, "attempts": 3},
                    {"level": "warn", "msg": "circuit breaker open", "dependency": "stripe", "failures": R.randint(20, 90)},
                ])
            elif i == 2100:
                rec = {"level": "info", "msg": "circuit breaker closed", "dependency": "stripe"}
            else:
                rec = R.choices([
                    {"level": "info", "msg": "checkout started", "order": order, "items": R.randint(1, 6)},
                    {"level": "info", "msg": "payment authorized", "order": order, "amount": round(R.uniform(5, 400), 2),
                     "currency": "USD"},
                    {"level": "debug", "msg": "fraud score computed", "order": order, "score": round(R.random(), 3)},
                    {"level": "info", "msg": "receipt email queued", "order": order},
                    {"level": "warn", "msg": "card declined", "order": order,
                     "reason": R.choice(["insufficient_funds", "expired_card"])},
                ], [30, 28, 25, 14, 3])[0]
            f.write(json.dumps({"ts": ts, "service": "payments", **rec}) + "\n")


def auth(n=2000):
    users = ["deploy", "alice", "bob", "ci-runner"]
    bad_users = ["admin", "root", "test", "oracle", "ubuntu", "postgres", "guest", "support"]
    attacker = "185.220.101.47"
    t = START
    with open(OUT / "auth.log", "w", encoding="utf-8", newline="\n") as f:
        def w(msg):
            f.write(f"{t.strftime('%b %d %H:%M:%S')} web-01 {msg}\n")
        for i in range(n):
            t += timedelta(seconds=R.randint(1, 4))
            pid = R.randint(10000, 60000)
            if 1200 <= i < 1600:  # brute force from one address
                u = R.choice(bad_users)
                w(R.choice([
                    f"sshd[{pid}]: Failed password for invalid user {u} from {attacker} port {R.randint(30000, 65000)} ssh2",
                    f"sshd[{pid}]: Invalid user {u} from {attacker} port {R.randint(30000, 65000)}",
                    f"sshd[{pid}]: Failed password for root from {attacker} port {R.randint(30000, 65000)} ssh2",
                    f"sshd[{pid}]: Disconnecting invalid user {u} {attacker} port {R.randint(30000, 65000)}: "
                    f"Too many authentication failures [preauth]",
                ]))
            else:
                u = R.choice(users)
                ip = f"10.0.{R.randint(0, 3)}.{R.randint(2, 254)}"
                w(R.choices([
                    f"sshd[{pid}]: Accepted publickey for {u} from {ip} port {R.randint(30000, 65000)} ssh2",
                    f"sshd[{pid}]: pam_unix(sshd:session): session opened for user {u}(uid={R.randint(1000, 1004)}) by (uid=0)",
                    f"sshd[{pid}]: pam_unix(sshd:session): session closed for user {u}",
                    f"CRON[{pid}]: pam_unix(cron:session): session opened for user root(uid=0) by (uid=0)",
                    f"sudo[{pid}]: {u} : TTY=pts/0 ; PWD=/home/{u} ; USER=root ; COMMAND=/usr/bin/systemctl status nginx",
                    f"sshd[{pid}]: Failed password for {u} from {ip} port {R.randint(30000, 65000)} ssh2",
                ], [20, 20, 20, 25, 10, 2])[0])


if __name__ == "__main__":
    OUT.mkdir(exist_ok=True)
    nginx(); payments(); auth()
    for p in sorted(OUT.glob("*.log")):
        print(f"{p.relative_to(OUT.parent)}  {sum(1 for _ in open(p, encoding='utf-8')):,} lines")
