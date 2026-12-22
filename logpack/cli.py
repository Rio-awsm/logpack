"""The `logpack` command."""
import argparse
import asyncio
import logging
import os
import signal
import sys
import time
from pathlib import Path

from rich.console import Console
from rich.logging import RichHandler
from rich.table import Table
from rich.text import Text

from logpack import __version__, config, llm
from logpack.client import RemoteFeed, Sender, ServerError
from logpack.onboard import PROFILE

log = logging.getLogger("logpack")


def _console() -> Console:
    return Console(highlight=False)


def _llm_client(s: config.Settings) -> llm.Client | None:
    return llm.connect(s.llm, s.data_dir / PROFILE) if s.llm.ready else None


def _remote(args, s: config.Settings) -> RemoteFeed:
    return RemoteFeed(args.url or os.environ.get("LOGPACK_URL") or s.url, args.token or s.server.token)


# ------------------------------------------------------------------ setup
def cmd_init(args) -> int:
    from logpack import onboard

    console, path = _console(), config.config_path()
    s = config.load()
    given = {("llm", "base_url"): args.base_url, ("llm", "api_key"): args.api_key, ("llm", "model"): args.model,
             ("sources", "files"): args.file, ("sources", "docker"): args.docker, ("sources", "journald"): args.journald,
             ("sources", "syslog_port"): args.syslog_port}
    for (section, key), value in given.items():
        if value is not None:
            setattr(getattr(s, section), key, value)
    if args.yes or not sys.stdin.isatty():
        if not s.llm.ready:
            raise config.ConfigError("--base-url and --model are needed when not running interactively")
        s.llm.base_url = llm.normalise_base_url(s.llm.base_url)
        if not onboard.test_connection(s, console):
            console.print("Nothing was saved.")
            return 1
    elif not onboard.wizard(s, console):
        console.print("Nothing was saved.")
        return 1
    config.save(s, path)
    console.print(f"\n[green]Saved[/] {path}", soft_wrap=True)
    console.print("\nStart it:      [bold]logpack serve[/]\n"
                  f"Watch it:      [bold]logpack dash[/]   or open {s.url} in a browser\n"
                  f"Send it logs:  [bold]your-app 2>&1 | logpack ship --source your-app[/]")
    return 0


def cmd_doctor(args) -> int:
    from logpack import onboard

    console, s = _console(), config.load()
    path = config.config_path()
    console.print(f"config    {path}{'' if path.exists() else ' (not there, using the environment only)'}", soft_wrap=True)
    console.print(f"data      {s.data_dir}", soft_wrap=True)
    console.print(f"api key   {config.mask(s.llm.api_key)}", markup=False)
    try:
        state = _remote(args, s).state()
        console.print(f"server    running at {args.url or s.url}, {state['metrics']['lines']:,} lines from {len(state['sources'])} sources")
    except ServerError as e:
        console.print(f"server    {e}", markup=False)
    if not s.llm.ready:
        console.print("[red]no LLM configured[/]: run `logpack init`")
        return 1
    return 0 if onboard.test_connection(s, console) else 1


# ------------------------------------------------------------------ server
def cmd_serve(args) -> int:
    from logpack.connectors import ConnectorSource
    from logpack.engine import Engine
    from logpack.pipeline import Pipeline
    from logpack.server import LogpackServer
    from logpack.sources import DockerSource, FileSource, JournalSource, SyslogSource

    tty = sys.stderr.isatty()
    logging.basicConfig(level=logging.INFO, format="%(message)s" if tty else "%(asctime)s %(levelname)s %(message)s",
                        handlers=[RichHandler(console=Console(stderr=True), show_path=False, log_time_format="[%X]")] if tty else None)
    for noisy in ("httpx", "httpx2", "openai", "anthropic", "drain3", "aiohttp"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    s = config.load()
    s.server.host = args.host or s.server.host
    s.server.port = args.port or s.server.port
    s.sources.files += args.file or []
    s.sources.docker += args.docker or []
    s.sources.journald += args.journald or []
    s.sources.syslog_port = args.syslog_port if args.syslog_port is not None else s.sources.syslog_port
    s.connectors += [config.parse_connector(c) for c in args.connector or []]
    s.connectors += [config.parse_connector(c, command=True) for c in args.command or []]
    config.check_names(s.connectors)
    if not s.llm.ready:
        log.warning("no LLM configured (run `logpack init`): patterns will be grouped but not classified")
    if s.server.host not in ("127.0.0.1", "localhost", "::1") and not s.server.token:
        log.warning("listening on %s without a token: anyone who can reach this port can read your logs. "
                    "Set LOGPACK_TOKEN.", s.server.host)

    async def main() -> int:
        pipeline = Pipeline(s.data_dir, _llm_client(s))
        sources = []
        if s.sources.files:
            sources.append(FileSource(s.sources.files, pipeline.offsets, s.sources.backfill_mb))
        if s.sources.docker:
            sources.append(DockerSource(s.sources.docker, pipeline.offsets))
        if s.sources.journald:
            sources.append(JournalSource(s.sources.journald, pipeline.offsets))
        if s.sources.syslog_port:
            sources.append(SyslogSource(s.server.host, s.sources.syslog_port))
        sources += [ConnectorSource(c, pipeline.offsets) for c in s.connectors]
        engine = Engine(pipeline, sources)
        runner = await LogpackServer(engine, s).start()  # the port check, before any log is read
        engine.start()
        log.info("dashboard   %s   or: logpack dash", s.url if s.server.web else "logpack dash (browser view is off)")
        log.info("send logs   %s/ingest?source=NAME, or point Loki, OTLP or Elasticsearch clients here", s.url)
        if s.sources.syslog_port:
            log.info("syslog      %s:%d, UDP and TCP", s.server.host, s.sources.syslog_port)
        stop = asyncio.Event()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                asyncio.get_running_loop().add_signal_handler(sig, stop.set)
            except NotImplementedError:  # Windows: Ctrl+C arrives as KeyboardInterrupt instead
                pass
        try:
            while not stop.is_set() and engine.thread.is_alive():
                try:
                    await asyncio.wait_for(stop.wait(), 1)
                except TimeoutError:
                    pass
        finally:
            log.info("saving and stopping")
            await asyncio.to_thread(engine.stop)
            await runner.cleanup()
        return 1 if engine.failed else 0

    try:
        return asyncio.run(main())
    except KeyboardInterrupt:
        return 0


# ------------------------------------------------------------------ custom connectors
def _options(pairs: list[str] | None) -> dict:
    out = {}
    for pair in pairs or []:
        key, eq, value = pair.partition("=")
        if not eq or not key:
            raise config.ConfigError(f"--option takes KEY=VALUE, got {pair!r}")
        out[key] = value
    return out


def cmd_connector_new(args) -> int:
    from logpack.connectors import TEMPLATE

    path = Path(args.name if args.name.endswith(".py") else args.name + ".py")
    if path.exists():
        raise config.ConfigError(f"{path} already exists")
    path.write_text(TEMPLATE.format(name=path.stem, file=path), encoding="utf-8")
    print(f"Wrote {path}. It already works; try it with:  logpack connector test {path}")
    return 0


def cmd_connector_test(args) -> int:
    """Run a connector for a moment and show what logpack would get. Nothing is saved."""
    import threading

    from logpack.connectors import ConnectorSource

    log.setLevel(logging.ERROR)  # failures are printed below
    known = {c.name: c for c in config.load().connectors}
    if args.command:
        c = config.ConnectorSettings(args.target or "test", command=args.command)
    elif args.target in known:
        c = known[args.target]
    elif args.target:
        c = config.parse_connector(args.target)
    else:
        raise config.ConfigError("name a connector, a .py file or --command")
    c.options = {**c.options, **_options(args.option)}
    source, stop, shown = ConnectorSource(c, {}), threading.Event(), []

    def show(batch) -> bool:
        for ts, line in zip(batch.ts, batch.lines):
            if len(shown) < args.max:
                shown.append(line)
                print(f"{batch.source} | {ts + ' | ' if ts else ''}{line[:300]}", flush=True)
        if len(shown) >= args.max:
            stop.set()
        return True

    thread = threading.Thread(target=source.run, args=(show, stop), daemon=True)
    thread.start()
    deadline = time.monotonic() + args.seconds
    while time.monotonic() < deadline and not stop.is_set() and source.state != "error" and not (source.passes and shown):
        time.sleep(0.05)
    failed, detail = source.state == "error", source.detail
    stop.set()
    thread.join(6)
    if failed:
        print(f"\n{c.name} failed: {detail}", file=sys.stderr)
        return 1
    if not shown:
        print(f"\n{c.name} runs, but gave no line in {args.seconds:g} seconds.", file=sys.stderr)
        return 1
    print(f"\n{c.name} works: {len(shown)} lines shown." + (f" Last position: {source.position!r}" if source.position is not None else ""))
    return 0


def cmd_connector_add(args) -> int:
    from logpack.connectors import ConnectorSource
    from logpack.onboard import absolute

    s = config.load(env=False)
    if bool(args.python) == bool(args.command):
        raise config.ConfigError("give either --python FILE or --command COMMAND")
    c = config.parse_connector(f"{args.name}={args.python or args.command}", command=bool(args.command))
    c.every, c.options = args.every, _options(args.option)
    if c.python:
        c.python = absolute(c.python)
    s.connectors = [old for old in s.connectors if old.name != c.name] + [c]
    ConnectorSource(c, {})  # loads the file and looks up the options
    print(f"Saved {c.name} in {config.save(s)}. Restart `logpack serve` to use it.")
    return 0


def cmd_connector_remove(args) -> int:
    s = config.load(env=False)
    kept = [c for c in s.connectors if c.name != args.name]
    if len(kept) == len(s.connectors):
        raise config.ConfigError(f"there is no connector {args.name!r} in {config.config_path()}")
    s.connectors = kept
    print(f"Removed {args.name} from {config.save(s)}. Restart `logpack serve`.")
    return 0


def cmd_connector_list(args) -> int:
    connectors = config.load().connectors
    for c in connectors:
        print(f"{c.name:<20} {c.python or c.command}")
    if not connectors:
        print("No connectors yet. Start one with: logpack connector new my-system")
    return 0


def cmd_reset(args) -> int:
    from logpack.pipeline import Pipeline

    s = config.load()
    Pipeline(s.data_dir, reset=True, forget=args.verdicts).close()
    print("Patterns, counts and read positions are gone" + (", LLM verdicts too." if args.verdicts else "; LLM verdicts were kept."))
    return 0


# ------------------------------------------------------------------ clients
def cmd_dash(args) -> int:
    from logpack.ui import LogpackApp

    feed = _remote(args, config.load())
    LogpackApp(feed, feed.url).run()
    return 0


def cmd_status(args) -> int:
    from logpack.metrics import Metrics

    console = _console()
    state = _remote(args, config.load()).state()
    print("\n".join(Metrics(**state["metrics"]).headline()))
    if state["llm"]["detail"]:
        print(f"llm               : {state['llm']['detail']}")
    print("sources           : " + (", ".join(f"{k} {v:,}" for k, v in state["sources"].items()) or "none yet"))
    _print_rows(state["rows"][: args.top], console)
    return 0


def _print_rows(rows: list[dict], console: Console) -> None:
    from logpack.ui import action_badge, sev_badge
    table = Table(box=None, padding=(0, 2, 0, 0))
    for name in ("SEV", "ACTION", "LINES", "NAME", "PATTERN"):
        table.add_column(name, justify="right" if name == "LINES" else "left", no_wrap=True)
    names = [(r["name"] or "-")[:40] for r in rows]
    # cut the patterns to what fits, otherwise the table squeezes the columns that matter
    room = max(20, console.width - 38 - max(map(len, names), default=0)) if console.is_terminal else 300
    if not console.is_terminal:
        console.width = 400
    for r, name in zip(rows, names):
        table.add_row(sev_badge(r["severity"]), action_badge(r["action"]), f"{r['count']:,}", Text(name),
                      Text(r["template"][:room], style="dim"))
    print()
    console.print(table)


def cmd_ship(args) -> int:
    """stdin or a file -> server. Echoes stdin so it can sit in the middle of a pipe."""
    s = config.load()
    source = args.source or ("stdin" if args.file == "-" else Path(args.file).stem)
    sender = Sender(args.url or os.environ.get("LOGPACK_URL") or s.url, source, args.token or s.server.token)
    sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    lines = sys.stdin if args.file == "-" else open(args.file, encoding="utf-8", errors="replace")
    try:
        for line in lines:
            if args.file == "-":
                if not args.quiet:
                    sys.stdout.write(line)
                    sys.stdout.flush()
            else:  # a file can wait for the server; a live program must not
                while sender.waiting >= sender.max_buffer:
                    time.sleep(0.05)
            sender.send(line.rstrip("\r\n"))
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    sender.close(timeout=10)
    lost = sender.dropped + sender.waiting
    if lost:
        print(f"logpack ship: {lost:,} lines were not delivered ({sender.last_error or 'server too slow'})", file=sys.stderr)
    return 1 if lost else 0


# ------------------------------------------------------------------ one-off files
def cmd_analyze(args) -> int:
    from logpack.cluster import iter_lines
    from logpack.engine import RANK
    from logpack.pipeline import Pipeline

    s, console = config.load(), _console()
    p = Pipeline(s.data_dir / "oneoff", None if args.no_llm else _llm_client(s), ttl=config.CACHE_TTL_FILE, reset=True)
    t0 = time.perf_counter()
    name = "stdin" if args.file == "-" else Path(args.file).stem
    for line in iter_lines(args.file):
        p.feed(line, name)
    secs = time.perf_counter() - t0
    if p.client:
        with console.status(f"Classifying {len(p.pending)} new patterns..."):
            p.finish()
    print("\n".join(p.metrics().headline()))
    print(f"speed             : {p.totals.lines / max(secs, 1e-9):,.0f} lines/s")
    if p.error or p.pending and p.client:
        print(f"not classified    : {len(p.pending)} patterns. {p.error or p.llm_state[1]}", file=sys.stderr)
    rows = []
    for cid, pattern in p.patterns.items():
        name, severity, action, _ = p.verdict(cid) or (None,) * 4
        rows.append({"severity": severity, "action": action, "count": pattern.count, "name": name, "template": p.templates[cid]})
    rows.sort(key=lambda r: (-RANK.get(r["severity"], -1), -r["count"]))
    _print_rows(rows[: args.top], console)
    failed = bool(p.error)
    p.close()
    return 1 if failed else 0


def cmd_replay(args) -> int:
    from logpack.engine import Engine
    from logpack.pipeline import Pipeline
    from logpack.sources import ReplaySource
    from logpack.ui import LogpackApp

    s = config.load()
    if not Path(args.file).is_file():
        raise config.ConfigError(f"no such file: {args.file}")
    replay = ReplaySource(args.file, args.rate)
    pipeline = Pipeline(s.data_dir / "oneoff", _llm_client(s), ttl=config.CACHE_TTL_FILE, reset=True, forget=args.fresh)
    engine = Engine(pipeline, [replay]).start()
    LogpackApp(engine, f"replay of {Path(args.file).name}", replay=replay).run()
    engine.stop()
    return 0


# ------------------------------------------------------------------ entry point
def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")  # Windows consoles default to cp1252
    ap = argparse.ArgumentParser(prog="logpack", description="Plug in your logs, see what matters.")
    ap.add_argument("--version", action="version", version=f"logpack {__version__}")
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")

    def command(name, func, help):
        p = sub.add_parser(name, help=help, description=help)
        p.set_defaults(func=func)
        return p

    def remote(p):
        p.add_argument("--url", help="server address (default: LOGPACK_URL, then the local server)")
        p.add_argument("--token", help="server token (default: LOGPACK_TOKEN, then config.toml)")

    def sources(p):
        p.add_argument("--file", action="append", metavar="PATH", help="log file or glob, optionally name=path; repeatable")
        p.add_argument("--docker", action="append", metavar="NAME", help="container name or glob, * for all; repeatable")
        p.add_argument("--journald", action="append", metavar="UNIT", help="systemd unit, * for the whole journal; repeatable")
        p.add_argument("--syslog-port", type=int, metavar="PORT", help="accept syslog on this port, UDP and TCP")

    p = command("init", cmd_init, "connect an AI endpoint and choose log sources")
    p.add_argument("--base-url", help="OpenAI-compatible endpoint, e.g. https://api.openai.com/v1")
    p.add_argument("--api-key", help="prefer LOGPACK_API_KEY: arguments end up in the shell history")
    p.add_argument("--model")
    sources(p)
    p.add_argument("--yes", action="store_true", help="ask nothing, use the given values")

    p = command("serve", cmd_serve, "run the server: follow the logs, host the dashboard")
    p.add_argument("--host", help="address to listen on (default 127.0.0.1)")
    p.add_argument("--port", type=int, help=f"port (default {config.DEFAULT_PORT})")
    sources(p)

    p.add_argument("--connector", action="append", metavar="[NAME=]FILE.py", help="your own connector; repeatable")
    p.add_argument("--command", action="append", metavar="NAME=COMMAND", help="read the output of a command; repeatable")

    group = sub.add_parser("connector", help="read from any other system, with a command or your own Python").add_subparsers(
        dest="action", metavar="ACTION", required=True)

    def connector(name, func, help):
        p = group.add_parser(name, help=help, description=help)
        p.set_defaults(func=func)
        return p

    connector("new", cmd_connector_new, "write a working example to start from").add_argument("name")
    p = connector("test", cmd_connector_test, "run one for a moment and show what it reads; saves nothing")
    p.add_argument("target", nargs="?", default="", help="a .py file, or the name of a saved connector")
    p.add_argument("--command", help="test a command instead")
    p.add_argument("--option", action="append", metavar="KEY=VALUE")
    p.add_argument("--seconds", type=float, default=15)
    p.add_argument("--max", type=int, default=20, help="stop after this many lines")
    p = connector("add", cmd_connector_add, "save one in config.toml, replacing one with the same name")
    p.add_argument("name")
    p.add_argument("--python", metavar="FILE.py")
    p.add_argument("--command")
    p.add_argument("--option", action="append", metavar="KEY=VALUE", help="use ${NAME} as the value to read a secret from the environment")
    p.add_argument("--every", type=float, default=10.0, help="seconds until it runs again after it has finished (default 10)")
    connector("remove", cmd_connector_remove, "take one out of config.toml").add_argument("name")
    connector("list", cmd_connector_list, "show the saved ones")

    remote(command("dash", cmd_dash, "attach the live dashboard to a running server"))
    p = command("status", cmd_status, "print the numbers and top patterns once")
    remote(p)
    p.add_argument("--top", type=int, default=20)

    p = command("ship", cmd_ship, "send stdin or a file to a server")
    p.add_argument("file", nargs="?", default="-")
    p.add_argument("--source", help="name shown in the dashboard")
    p.add_argument("--quiet", action="store_true", help="do not echo stdin")
    remote(p)

    p = command("analyze", cmd_analyze, "one-off report on a file, no server needed")
    p.add_argument("file", help="log file, or - for stdin")
    p.add_argument("--top", type=int, default=30)
    p.add_argument("--no-llm", action="store_true", help="only group the lines")

    p = command("replay", cmd_replay, "play a file through the dashboard, no server needed")
    p.add_argument("file")
    p.add_argument("--rate", type=float, default=0, help="lines per second (default: full speed)")
    p.add_argument("--fresh", action="store_true", help="forget verdicts from earlier replays")

    remote(command("doctor", cmd_doctor, "check the configuration, the server and the AI endpoint"))
    p = command("reset", cmd_reset, "forget all patterns and counts (stop the server first)")
    p.add_argument("--verdicts", action="store_true", help="forget the LLM verdicts too")

    args = ap.parse_args(argv)
    if not args.cmd:
        ap.print_help()
        if not config.config_path().exists():
            print("\nNew here? Start with: logpack init")
        return 0
    try:
        return args.func(args)
    except (config.ConfigError, ServerError, FileNotFoundError) as e:
        print(f"logpack: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
