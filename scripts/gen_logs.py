"""Generate a noisy, realistic sample log with a planted incident.

Line format (header is stripped before Drain3 mining in step 2):
    2026-10-10T09:00:00.000Z LEVEL [service] message

Usage:
    python scripts/gen_logs.py [--lines 50000] [--out sample.log] [--seed 42] [--incident-at 35000]
"""
import argparse
import random
import uuid
from datetime import datetime, timedelta, timezone

# ---- variable generators -------------------------------------------------
R = random.Random()


def ip():
    return f"10.0.{R.randint(0, 9)}.{R.randint(2, 254)}"


def uid():
    return str(uuid.UUID(int=R.getrandbits(128), version=4))


def hexid(n=12):
    return f"{R.getrandbits(n * 4):0{n}x}"


def ms(lo=1, hi=900):
    return f"{R.randint(lo, hi)}ms"


def user():
    return R.randint(1000, 99999)


def path():
    return R.choice(["/api/v1/orders", "/api/v1/cart", "/api/v1/users/me", "/api/v1/products",
                     "/api/v1/search", "/healthz", "/api/v1/checkout"])


# ---- normal traffic: (weight, level, service, message-factory) -----------
NORMAL = [
    (180, "INFO", "api-gateway", lambda: f"GET {path()} 200 {ms(3, 250)} client={ip()}"),
    (60, "INFO", "api-gateway", lambda: f"POST {path()} 201 {ms(10, 400)} client={ip()}"),
    (8, "WARN", "api-gateway", lambda: f"GET {path()} 404 {ms(1, 20)} client={ip()}"),
    (40, "DEBUG", "api-gateway", lambda: f"Forwarding request {hexid()} to upstream {ip()}:8080"),
    (70, "INFO", "auth", lambda: f"User {user()} logged in from {ip()}"),
    (20, "INFO", "auth", lambda: f"Token refreshed for user {user()} expires in {R.randint(300, 3600)}s"),
    (6, "WARN", "auth", lambda: f"Invalid password attempt for user {user()} from {ip()}"),
    (2, "WARN", "auth", lambda: f"Account {user()} locked after {R.randint(5, 10)} failed attempts"),
    (50, "INFO", "orders", lambda: f"Order {uid()} created for user {user()} total={R.randint(5, 900)}.{R.randint(0, 99):02d} USD"),
    (25, "INFO", "orders", lambda: f"Order {uid()} status changed to {R.choice(['PAID', 'SHIPPED', 'DELIVERED'])}"),
    (3, "WARN", "orders", lambda: f"Order {uid()} inventory reservation retry {R.randint(1, 3)}/3"),
    (35, "INFO", "payments", lambda: f"Payment {hexid(16)} authorized amount={R.randint(5, 900)}.{R.randint(0, 99):02d} provider={R.choice(['stripe', 'adyen'])}"),
    (4, "WARN", "payments", lambda: f"Payment {hexid(16)} declined reason={R.choice(['insufficient_funds', 'card_expired', 'do_not_honor'])}"),
    (45, "DEBUG", "db-pool", lambda: f"Acquired connection {R.randint(1, 50)} from pool in {ms(1, 15)}"),
    (45, "DEBUG", "db-pool", lambda: f"Released connection {R.randint(1, 50)} to pool"),
    (15, "INFO", "db-pool", lambda: f"Pool stats active={R.randint(3, 20)} idle={R.randint(10, 40)} max=50"),
    (60, "DEBUG", "cache", lambda: f"Cache hit key=product:{R.randint(1, 20000)} ttl={R.randint(10, 600)}s"),
    (25, "DEBUG", "cache", lambda: f"Cache miss key=product:{R.randint(1, 20000)} loading from db"),
    (5, "INFO", "cache", lambda: f"Evicted {R.randint(10, 500)} keys memory={R.randint(40, 85)}%"),
    (40, "INFO", "worker", lambda: f"Worker {R.randint(1, 16)} processed batch {hexid(8)} with {R.randint(1, 200)} items in {ms(20, 2000)}"),
    (10, "INFO", "worker", lambda: f"Job {uid()} enqueued on queue {R.choice(['emails', 'invoices', 'thumbnails'])}"),
    (2, "WARN", "worker", lambda: f"Job {uid()} retrying attempt {R.randint(1, 5)} after {ms(100, 5000)}"),
    (8, "INFO", "scheduler", lambda: f"Cron task {R.choice(['cleanup_sessions', 'sync_inventory', 'send_digest'])} completed in {ms(50, 9000)}"),
    (12, "INFO", "k8s", lambda: f"Liveness probe passed for pod {R.choice(['api', 'orders', 'payments'])}-{hexid(5)}"),
    (3, "INFO", "search", lambda: f"Reindexed {R.randint(100, 5000)} documents into shard {R.randint(0, 7)} in {ms(200, 8000)}"),
]

# ---- rare one-offs (new patterns that show up late) -----------------------
RARE = [
    (0.0004, "WARN", "api-gateway", lambda: f"TLS certificate for api.example.com expires in {R.randint(5, 14)} days"),
    (0.0003, "WARN", "orders", lambda: "Deprecated field 'shipping_code' used by client SDK v1.2"),
    (0.0003, "ERROR", "worker", lambda: f"Job {uid()} failed permanently: template invoice_v2 not found"),
    (0.0002, "WARN", "k8s", lambda: f"Pod {R.choice(['api', 'orders'])}-{hexid(5)} memory usage {R.randint(85, 97)}% of limit"),
]

# ---- planted incident: DB outage -> pool exhaustion -> 5xx + payment timeouts
DB_HOST = "10.0.3.12:5432"
INCIDENT = [
    (30, "ERROR", "db-pool", lambda: f"Connection refused to db {DB_HOST} after {ms(1000, 5000)}"),
    (20, "ERROR", "db-pool", lambda: f"Pool exhausted: {R.randint(48, 50)}/50 connections in use, {R.randint(10, 300)} waiters"),
    (40, "ERROR", "api-gateway", lambda: f"{R.choice(['GET', 'POST'])} {path()} 503 {ms(5000, 30000)} client={ip()}"),
    (15, "ERROR", "payments", lambda: f"Payment {hexid(16)} timed out waiting for db after {ms(10000, 30000)}"),
    (12, "ERROR", "orders", lambda: f"Order {uid()} failed to persist: connection pool timeout"),
    (8, "WARN", "worker", lambda: f"Job {uid()} retrying attempt {R.randint(1, 5)} after {ms(100, 5000)}"),
    (25, "INFO", "api-gateway", lambda: f"GET {path()} 200 {ms(3, 250)} client={ip()}"),  # some traffic survives
]
RECOVERY = [
    lambda: f"Connection to db {DB_HOST} restored after {R.randint(90, 160)}s",
    lambda: "Circuit breaker for db-primary closed, resuming normal operation",
]


def pick(table):
    return R.choices(table, weights=[t[0] for t in table])[0]


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--lines", type=int, default=50_000)
    ap.add_argument("--out", default="sample.log")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--incident-at", type=int, default=35_000)
    ap.add_argument("--incident-len", type=int, default=2_000)
    args = ap.parse_args()

    R.seed(args.seed)
    t = datetime(2026, 10, 10, 9, 0, 0, tzinfo=timezone.utc)
    inc_start, inc_end = args.incident_at, args.incident_at + args.incident_len

    with open(args.out, "w", encoding="utf-8", newline="\n") as f:
        for i in range(args.lines):
            t += timedelta(milliseconds=R.randint(5, 90))
            if inc_start <= i < inc_end:
                _, level, svc, msg = pick(INCIDENT)
            elif i in (inc_end, inc_end + 1):
                level, svc, msg = "INFO", "db-pool", RECOVERY[i - inc_end]
            else:
                rare = next((r for r in RARE if R.random() < r[0]), None)
                _, level, svc, msg = rare or pick(NORMAL)
            f.write(f"{t.isoformat(timespec='milliseconds').replace('+00:00', 'Z')} {level:<5} [{svc}] {msg()}\n")

    print(f"wrote {args.lines:,} lines to {args.out}")
    print(f"incident: lines {inc_start + 1:,}-{inc_end:,} (db {DB_HOST} outage), recovery at {inc_end + 1:,}")


if __name__ == "__main__":
    main()
