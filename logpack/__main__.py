"""CLI entry point: python -m logpack <command> ..."""
import argparse
import sys
import time
from collections import Counter

from logpack.cluster import Clusterer, iter_lines
from logpack.store import Store


def cmd_cluster(args):
    c = Clusterer(reset=args.reset)
    store = Store(reset=args.reset)
    before = {cl.cluster_id for cl in c.clusters()}
    changes = Counter()
    t0 = time.perf_counter()
    for raw in iter_lines(args.src):
        r = c.add(raw)
        if r:
            changes[r["change_type"]] += 1
            store.observe(r)
    c.save()
    store.close()
    secs = time.perf_counter() - t0

    clusters = sorted(c.clusters(), key=lambda cl: cl.size, reverse=True)
    print(f"lines this run : {c.lines:,}  ({c.lines / secs:,.0f} lines/s)")
    print(f"patterns total : {len(clusters)}  (new this run: {len({cl.cluster_id for cl in clusters} - before)})")
    print(f"compression    : {c.lines / max(len(clusters), 1):,.0f} lines per pattern")
    print(f"change types   : {dict(changes)}")
    print(f"\n{'id':>4} {'count':>8}  template")
    for cl in clusters[: args.top]:
        print(f"{cl.cluster_id:>4} {cl.size:>8,}  {cl.get_template()}")


def cmd_run(args):
    from logpack import config
    from logpack.metrics import Metrics
    from logpack.pipeline import Pipeline, iter_with_ticks

    ttl = args.ttl or (config.CACHE_TTL_STREAM if args.src == "-" else config.CACHE_TTL_FILE)
    p = Pipeline(ttl=ttl, reset=args.reset, forget=args.fresh, use_llm=not args.no_llm,
                 log=print if args.debug else (lambda *_: None))
    t0 = time.perf_counter()
    for n, raw in enumerate(iter_with_ticks(args.src)):
        if raw is not None:
            p.feed(raw)
        if raw is None or n % 500 == 0:
            p.tick()
    p.close()

    m = Metrics.from_pipeline(p)
    m.record(f"run {args.src}")
    print(f"\n{time.perf_counter() - t0:.1f}s | snapshots {p.prompt.snapshots} | cache TTL {ttl}")
    print("\n".join(m.headline()))
    s = p.stats
    print(f"drain events      : created {s['cluster_created']}, changed {s['cluster_template_changed']} | "
          f"served from store {s['served_from_store']} | LLM classified {s['classified']}, "
          f"re-classified {s['reclassified']}")
    if args.stats:
        print("\ncost breakdown (USD)")
        print("\n".join(m.breakdown()))


def cmd_ui(args):
    from logpack.ui import run

    run(args.src, follow=args.follow, rate=args.rate, reset=args.reset, fresh=args.fresh, ttl=args.ttl)


def cmd_patterns(args):
    store = Store()
    rows = store.patterns()
    if args.service:
        rows = [r for r in rows if r["service"] == args.service]
    print(f"{'id':>4} {'count':>8}  {'level':<5} {'first_seen':<24} {'last_seen':<24} {'verdict':<14} template")
    for r in rows:
        verdict = f"{r['severity']}/{r['action']}" if r["name"] else "-"
        print(f"{r['cluster_id']:>4} {r['count']:>8,}  {r['level'] or '-':<5} {r['first_seen']:<24} "
              f"{r['last_seen']:<24} {verdict:<14} {r['template']}")
    print(f"\n{len(rows)} patterns, {sum(r['count'] for r in rows):,} lines, "
          f"{len(store.unanalyzed())} waiting for analysis")


def main():
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
    ap = argparse.ArgumentParser(prog="logpack")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("cluster", help="mine patterns from a log file (or - for stdin)")
    p.add_argument("src")
    p.add_argument("--reset", action="store_true", help="forget saved Drain3 state first")
    p.add_argument("--top", type=int, default=20)
    p.set_defaults(func=cmd_cluster)

    p = sub.add_parser("run", help="cluster + classify new patterns with the cached LLM prompt")
    p.add_argument("src", help="log file, or - for stdin")
    p.add_argument("--reset", action="store_true", help="forget Drain3 state and pattern counts (keeps analyses)")
    p.add_argument("--fresh", action="store_true", help="--reset and also forget all LLM analyses")
    p.add_argument("--debug", action="store_true", help="print one line per LLM call")
    p.add_argument("--no-llm", action="store_true", help="cluster only")
    p.add_argument("--stats", action="store_true", help="print the cost breakdown")
    p.add_argument("--ttl", help="cache TTL, e.g. 300s (default: 120s for files, 600s for stdin)")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("ui", help="live dashboard (replay or follow a log file)")
    p.add_argument("src", help="log file")
    p.add_argument("--follow", action="store_true", help="keep reading as the file grows (like tail -f)")
    p.add_argument("--rate", type=float, default=0, help="replay at N lines/s (default: full speed)")
    p.add_argument("--reset", action="store_true", help="forget Drain3 state and pattern counts (keeps analyses)")
    p.add_argument("--fresh", action="store_true", help="--reset and also forget all LLM analyses")
    p.add_argument("--ttl", help="cache TTL, e.g. 300s (default: 120s for files, 600s with --follow)")
    p.set_defaults(func=cmd_ui)

    p = sub.add_parser("patterns", help="list stored patterns")
    p.add_argument("--service", help="only this service, e.g. db-pool")
    p.set_defaults(func=cmd_patterns)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
