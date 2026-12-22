"""A custom connector: reads the demo shop's audit log, which only exists behind the shop's own HTTP API.

    logpack connector test demo/audit_connector.py --option url=http://localhost:8088
"""
import json
import urllib.request

import logpack


def read(ctx):
    after = ctx.position or 0  # the last id we have; logpack keeps it, also over a restart
    with urllib.request.urlopen(f"{ctx.options['url']}/audit?after={after}", timeout=10) as reply:
        for entry in json.load(reply):
            yield logpack.Record(entry["text"], source="audit", time=entry["at"], position=entry["id"])
