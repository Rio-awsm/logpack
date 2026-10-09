"""CLI entry point: python -m logpack <command> ..."""
import argparse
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
    from logpack.llm import Usage
    from logpack.pipeline import Pipeline, iter_with_ticks

    p = Pipeline(reset=args.reset, forget=args.fresh, use_llm=not args.no_llm, log=print if args.debug else (lambda *_: None))
    t0 = time.perf_counter()
    for n, raw in enumerate(iter_with_ticks(args.src)):
        if raw is not None:
            p.feed(raw)
        if raw is None or n % 500 == 0:
            p.tick()
    p.close()

    total = sum((c.usage for c in p.calls), Usage())
    hit = total.cached / total.prompt if total.prompt else 0
    print(f"\nlines {p.clusterer.lines:,} -> patterns {len(p.clusterer.clusters())} | "
          f"LLM calls {len(p.calls)} | snapshots {p.prompt.snapshots} | {time.perf_counter() - t0:.1f}s")
    print(f"tokens prompt {total.prompt:,} | cached {total.cached:,} ({hit:.0%}) | output {total.output:,}")
    s = p.stats
    print(f"drain events: created {s['cluster_created']}, changed {s['cluster_template_changed']} | "
          f"served from store {s['served_from_store']} | LLM classified {s['classified']}, "
          f"re-classified {s['reclassified']}")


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
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("patterns", help="list stored patterns")
    p.add_argument("--service", help="only this service, e.g. db-pool")
    p.set_defaults(func=cmd_patterns)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
