"""Read from a Grafana Loki that already collects your logs, instead of having every shipper send twice.

    logpack connector test examples/connectors/loki.py --option url=http://localhost:3100
    logpack connector add loki --python examples/connectors/loki.py --option url=http://localhost:3100 \\
        --option 'query={job="nginx"}' --option 'token=${LOKI_TOKEN}'

Options: url, query (default: everything with a service_name), token, tenant, minutes (how far back to start, default 5).
"""
import json
import time
import urllib.parse
import urllib.request

import logpack

PAGE = 1000


def read(ctx):
    o = ctx.options
    # Loki counts time in nanoseconds; start is inclusive, so go on one after the last line we have
    start = ctx.position + 1 if ctx.position else time.time_ns() - int(float(o.get("minutes", 5)) * 60e9)
    while True:
        query = urllib.parse.urlencode({"query": o.get("query", '{service_name=~".+"}'), "start": start,
                                        "end": time.time_ns(), "limit": PAGE, "direction": "forward"})
        request = urllib.request.Request(f"{o['url'].rstrip('/')}/loki/api/v1/query_range?{query}")
        if o.get("token"):
            request.add_header("Authorization", f"Bearer {o['token']}")
        if o.get("tenant"):
            request.add_header("X-Scope-OrgID", o["tenant"])
        with urllib.request.urlopen(request, timeout=30) as reply:
            streams = json.load(reply)["data"]["result"]
        lines = sorted(((int(ns), text, stream["stream"]) for stream in streams for ns, text, *_ in stream["values"]), key=lambda line: line[0])
        more = len(lines) >= PAGE
        if more and lines[0][0] != lines[-1][0]:  # the next page may begin with the same nanosecond: take those together
            lines = [line for line in lines if line[0] != lines[-1][0]]
        for ns, text, labels in lines:
            source = labels.get("service_name") or labels.get("container") or labels.get("job") or "loki"
            stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ns / 1e9))
            yield logpack.Record(text, source=source, time=stamp, position=ns)
            start = ns + 1
        if not more:
            return  # up to date; logpack calls again in a few seconds
