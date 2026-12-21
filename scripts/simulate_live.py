"""Pretend to be a running server: copy a log into another file a few lines at a time.

    python scripts/simulate_live.py examples/nginx_access.log live.log --rate 100

Then, in two more terminals:  logpack serve --file live.log   and   logpack dash
"""
import argparse
import time

ap = argparse.ArgumentParser()
ap.add_argument("src")
ap.add_argument("dest")
ap.add_argument("--rate", type=float, default=100, help="lines per second")
args = ap.parse_args()

open(args.dest, "w").close()  # start empty
with open(args.src, encoding="utf-8") as src, open(args.dest, "a", encoding="utf-8") as out:
    for i, line in enumerate(src, 1):
        out.write(line)
        out.flush()
        if i % 500 == 0:
            print(f"{i:,} lines written to {args.dest}")
        time.sleep(1 / args.rate)
print("done")
