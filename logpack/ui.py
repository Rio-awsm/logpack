"""logpack live dashboard (Textual).

    python -m logpack ui sample.log --fresh --rate 3000   # replay a file at 3,000 lines/s (demo)
    python -m logpack ui app.log --follow                  # tail a growing log, like tail -f

The pipeline runs in a thread worker and owns its SQLite connection; every 0.25 s it hands the UI an
immutable Snapshot through call_from_thread, so widgets are only touched on the UI thread.

Severity colours were validated with the dataviz palette checker (CVD + normal-vision separation and
contrast) on dark terminal surfaces, and always come with an icon + label, never colour alone.
"""
from __future__ import annotations

import re
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.theme import Theme
from textual.widgets import DataTable, Digits, Footer, Input, RichLog, Sparkline, Static

from logpack import config
from logpack.metrics import Metrics
from logpack.pipeline import Pipeline
from logpack.store import template_hash

# ------------------------------------------------------------------ brand + encodings
LOGO = ["╻  ┏━┓┏━╸┏━┓┏━┓┏━╸╻┏ ",
        "┃  ┃ ┃┃╺┓┣━┛┣━┫┃  ┣┻┓",
        "┗━╸┗━┛┗━┛╹  ╹ ╹┗━╸╹ ╹"]
BRAND_A, BRAND_B = (139, 123, 255), (56, 217, 245)  # violet -> cyan

SEVERITY = {  # name: (icon, label, colour, rank)
    "critical": ("▲", "CRIT", "#ef2f6e", 3),
    "high": ("●", "HIGH", "#ff7f11", 2),
    "medium": ("◐", "MED", "#f2cc0c", 1),
    "low": ("○", "LOW", "#4f9cf9", 0),
}
ACTION = {"alert": ("⚠", "ALERT"), "watch": ("◉", "watch"), "ignore": ("·", "ignore")}
FILTERS = ["all", "watch + alert", "alert only"]
DARK_THEMES = ["logpack", "tokyo-night", "catppuccin-mocha", "dracula", "nord", "gruvbox", "rose-pine"]

LOGPACK_THEME = Theme(
    name="logpack", primary="#8b7bff", secondary="#38d9f5", accent="#38d9f5", foreground="#e6e8ef",
    background="#0e1016", surface="#151821", panel="#1c2030", success="#3ccf91", warning="#f2cc0c",
    error="#ef2f6e", dark=True,
)


def gradient(lines: list[str], a=BRAND_A, b=BRAND_B) -> Text:
    width = max(len(l) for l in lines)
    out = Text()
    for row in lines:
        for i, ch in enumerate(row):
            t = i / max(width - 1, 1)
            r, g, bl = (round(a[k] + (b[k] - a[k]) * t) for k in range(3))
            out.append(ch, style=f"bold rgb({r},{g},{bl})")
        out.append("\n")
    out.rstrip()
    return out


def clock(ts: str | None) -> str | None:
    """HH:MM:SS out of any header/timestamp format, or None."""
    m = re.search(r"(?<!\d)\d{2}:\d{2}:\d{2}", ts or "")  # (?<!\d): never start inside a year like 2026:14
    return m.group(0) if m else None


def human(n: float) -> str:
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}".replace(".0", "")
    return f"{n:,.0f}"


def sev_badge(sev: str | None) -> Text:
    if sev not in SEVERITY:
        return Text("⟳ …", style="dim italic")
    icon, label, colour, _ = SEVERITY[sev]
    return Text(f"{icon} {label}", style=f"bold {colour}")


def action_badge(action: str | None) -> Text:
    if action not in ACTION:
        return Text("")
    icon, label = ACTION[action]
    style = {"alert": f"bold {SEVERITY['critical'][2]}", "watch": "", "ignore": "dim"}[action]
    return Text(f"{icon} {label}", style=style)


# ------------------------------------------------------------------ worker -> UI data
@dataclass(frozen=True)
class Row:
    cid: int
    count: int
    template: str
    name: str | None
    severity: str | None
    action: str | None
    reason: str | None
    first_ts: str | None = None  # log timestamp of the first line
    last_ts: str | None = None


@dataclass(frozen=True)
class Snapshot:
    status: str
    lines: int
    rows: tuple[Row, ...]
    metrics: Metrics
    rate: float
    rate_hist: tuple[float, ...]
    calls: tuple[str, ...]  # new LLM call lines since the last snapshot
    alerts: tuple[Row, ...]  # patterns that newly got a watch/alert verdict
    elapsed: float


# ------------------------------------------------------------------ widgets
class KPI(Vertical):
    """Stat tile: title in the border, a big number, one exact sub-line."""

    def __init__(self, title: str, tile_id: str, sparkline: bool = False):
        super().__init__(id=tile_id, classes="kpi")
        self.border_title = title
        self.sparkline = sparkline

    def compose(self) -> ComposeResult:
        with Horizontal(classes="kpi-hero"):
            yield Digits("0", classes="kpi-value")
            yield Static("", classes="kpi-unit")
        yield Static("", classes="kpi-sub")
        if self.sparkline:
            yield Sparkline([0], summary_function=max, classes="kpi-spark")
        else:
            yield Static("", classes="kpi-meter")

    def set(self, value: str, unit: str, sub: str | Text, meter: Text | None = None) -> None:
        self.query_one(".kpi-value", Digits).update(value)
        self.query_one(".kpi-unit", Static).update(unit)
        self.query_one(".kpi-sub", Static).update(sub)
        if meter is not None and not self.sparkline:
            self.query_one(".kpi-meter", Static).update(meter)


def meter(frac: float, colour: str, width: int = 24) -> Text:
    full = round(max(0.0, min(1.0, frac)) * width)
    return Text("█" * full, style=colour) + Text("░" * (width - full), style="dim")


class LogpackApp(App):
    TITLE = "logpack"
    CSS = """
    Screen { background: $background; }
    #header { height: 5; padding: 1 2 0 2; background: $surface; }
    #logo { width: 23; }
    #brand { width: 1fr; padding-left: 2; }
    #brand-name { text-style: bold; }
    #brand-sub { color: $text-muted; }
    #status { width: auto; min-width: 22; content-align: right middle; text-align: right; }
    #kpis { height: 8; padding: 0 1; }
    .kpi { width: 1fr; height: 8; border: round $panel-lighten-2; border-title-color: $text-muted;
           border-title-style: bold; padding: 0 1; margin: 0 1 0 0; }
    .kpi-hero { height: 3; }
    .kpi-value { width: auto; color: $text; }
    .kpi-unit { width: 1fr; height: 3; content-align: left bottom; padding-left: 1; color: $text-muted; }
    .kpi-sub { height: 1; color: $text-muted; }
    .kpi-spark { height: 1; margin-top: 0; }
    .kpi-spark > .sparkline--max-color { color: $accent; }
    .kpi-spark > .sparkline--min-color { color: $primary 40%; }
    .kpi-meter { height: 1; }
    #main { height: 1fr; padding: 0 1; }
    #left { width: 2fr; margin-right: 1; }
    #patterns-box { height: 1fr; border: round $panel-lighten-2; border-title-style: bold; }
    #patterns-box:focus-within { border: round $primary; }
    #search { dock: top; display: none; margin: 0 1; border: tall $primary; }
    #search.visible { display: block; }
    DataTable { height: 1fr; background: $surface; }
    #right { width: 1fr; min-width: 38; }
    #alerts, #calls, #detail { border: round $panel-lighten-2; border-title-style: bold;
                               background: $surface; padding: 0 1; }
    #alerts { height: 1fr; }
    #calls { height: 8; }
    #detail { height: 12; }
    """

    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("p", "pause", "pause/resume"),
        Binding("f", "cycle_filter", "filter"),
        Binding("slash", "search", "search", key_display="/"),
        Binding("escape", "clear_search", "clear", show=False),
        Binding("plus,equals_sign", "speed(2)", "faster", key_display="+"),
        Binding("minus", "speed(0.5)", "slower", key_display="-"),
        Binding("t", "cycle_theme", "theme"),
    ]

    def __init__(self, src: str, follow: bool = False, rate: float = 0, reset: bool = False,
                 fresh: bool = False, ttl: str | None = None):
        super().__init__()
        self.src, self.follow, self.rate = src, follow, rate
        self.reset_state, self.fresh = reset, fresh
        self.ttl = ttl or (config.CACHE_TTL_STREAM if follow else config.CACHE_TTL_FILE)
        self.paused = threading.Event()
        self.stopping = threading.Event()
        self.filter_idx = 0
        self.search = ""
        self.snapshot: Snapshot | None = None
        self.order: list[int] = []
        self.selected: int | None = None
        self._started: set[str] = set()

    # ---------------------------------------------------------- layout
    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Static(gradient(LOGO), id="logo")
            with Vertical(id="brand"):
                yield Static(Text.assemble(("logs in", "bold"), ("  →  ", "dim"), ("patterns out", "bold"),
                                           ("  →  ", "dim"), ("verdicts by Gemini", "bold")), id="brand-name")
                yield Static(id="brand-sub")
            yield Static(id="status")
        with Horizontal(id="kpis"):
            yield KPI("COMPRESSION", "kpi-compress", sparkline=True)
            yield KPI("TOKENS SENT", "kpi-tokens")
            yield KPI("CACHE HIT", "kpi-cache")
            yield KPI("COST", "kpi-cost")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                with Vertical(id="patterns-box"):
                    yield Input(placeholder="search patterns…  (enter to keep, esc to clear)", id="search")
                    yield DataTable(id="table", cursor_type="row", zebra_stripes=True)
            with Vertical(id="right"):
                yield RichLog(id="alerts", wrap=True, max_lines=300, min_width=20)
                yield RichLog(id="calls", wrap=True, max_lines=200, min_width=20)
                yield Static(id="detail")
        yield Footer()

    def on_mount(self) -> None:
        self.register_theme(LOGPACK_THEME)
        self.theme = "logpack"
        table = self.query_one("#table", DataTable)
        table.add_column("SEV", key="sev", width=7)
        table.add_column("ACTION", key="action", width=9)
        table.add_column("LINES", key="count", width=16)
        table.add_column("PATTERN", key="pattern")
        self.query_one("#patterns-box").border_title = "PATTERNS"
        self.query_one("#alerts").border_title = "ALERTS & WATCH"
        self.query_one("#calls").border_title = "LLM CALLS"
        self.query_one("#detail").border_title = "DETAIL"
        self.query_one("#detail", Static).update(Text("Select a pattern to see why it got its verdict.", style="dim"))
        mode = "following" if self.follow else (f"replay {self.rate:,.0f} lines/s" if self.rate else "full speed")
        self.query_one("#brand-sub", Static).update(
            Text.assemble(("source ", "dim"), (Path(self.src).name, "bold"), ("  ·  ", "dim"), (mode, ""),
                          ("  ·  model ", "dim"), (config.MODEL, "bold"), ("  ·  cache TTL ", "dim"), (self.ttl, "")))
        hint = Text("waiting for verdicts… new patterns are classified once they settle (~3s)", style="dim italic")
        self.query_one("#alerts", RichLog).write(hint)
        self.query_one("#calls", RichLog).write(Text("no LLM calls yet", style="dim italic"))
        table.focus()
        self.ingest()

    # ---------------------------------------------------------- worker
    @work(thread=True, exclusive=True, name="ingest")
    def ingest(self) -> None:
        call_lines: deque[str] = deque()
        status = {"text": "starting"}
        p = Pipeline(reset=self.reset_state, forget=self.fresh, ttl=self.ttl, log=call_lines.append)
        p.on_classify = lambda n: (status.__setitem__("text", f"classifying {n}"), self._push(p, status, call_lines))
        self._t0 = time.monotonic()
        self._hist: deque[float] = deque([0.0] * 60, maxlen=60)
        self._last = (time.monotonic(), 0)
        self._alerted: set[str] = set()
        self._fed = 0
        next_push = next_tick = 0.0
        error_backoff_until = 0.0
        try:
            with open(self.src, encoding="utf-8", errors="replace") as f:
                status["text"] = "live"
                while not self.stopping.is_set():
                    if self.paused.is_set():
                        status["text"] = "paused"
                        time.sleep(0.1)
                    else:
                        status["text"] = "live"
                        n = self._feed_some(p, f)
                        if n == 0:  # end of file
                            if not self.follow:
                                break
                            status["text"] = "following"
                            time.sleep(0.2)
                    now = time.monotonic()
                    if now >= next_tick and now >= error_backoff_until:
                        next_tick = now + 0.5
                        try:
                            p.tick()
                        except Exception as e:  # network/API trouble: show it, keep ingesting, retry later
                            call_lines.append(f"✗ {type(e).__name__}: {str(e)[:80]} (retry in 10s)")
                            error_backoff_until = now + 10
                        if status["text"].startswith("classifying"):
                            status["text"] = "live"
                    if now >= next_push:
                        next_push = now + 0.25
                        self._push(p, status, call_lines)
            if not self.stopping.is_set():
                status["text"] = "finishing"
                self._push(p, status, call_lines)
                p.close(final=True)
                status["text"] = "done"
                self._push(p, status, call_lines)
            else:
                p.close(final=False)
        except Exception as e:
            call_lines.append(f"✗ {type(e).__name__}: {e}")
            status["text"] = "error"
            self._push(p, status, call_lines)

    def _feed_some(self, p: Pipeline, f) -> int:
        """Feed up to one slice of lines; honours the replay rate. Returns lines read (0 at EOF)."""
        rate = self.rate
        budget = max(1, int(rate / 20)) if rate else 2000
        n = 0
        for _ in range(budget):
            line = f.readline()
            if not line:
                break
            p.feed(line)
            n += 1
        self._fed += n
        if rate and n:
            time.sleep(n / rate)
        return n

    def _push(self, p: Pipeline, status: dict, call_lines: deque) -> None:
        now = time.monotonic()
        t_last, n_last = self._last
        lines = p.clusterer.lines
        rate = (lines - n_last) / max(now - t_last, 1e-6)
        if now - t_last >= 0.2:
            self._last = (now, lines)
            self._hist.append(rate)
        rows, alerts = [], []
        for cl in p.clusterer.clusters():
            tpl = cl.get_template()
            h = template_hash(tpl)
            v = p.verdicts.get(h)
            row = Row(cl.cluster_id, cl.size, tpl, *(v if v else (None, None, None, None)),
                      first_ts=p.first_ts.get(cl.cluster_id), last_ts=p.last_ts.get(cl.cluster_id))
            rows.append(row)
            if v and v[2] in ("alert", "watch") and h not in self._alerted:
                self._alerted.add(h)
                alerts.append(row)
        calls = []
        while call_lines:
            calls.append(call_lines.popleft())
        snap = Snapshot(status["text"], lines, tuple(rows), Metrics.from_pipeline(p), rate, tuple(self._hist),
                        tuple(calls), tuple(alerts), now - self._t0)
        try:
            self.call_from_thread(self.apply, snap)
        except RuntimeError:  # app already closed
            pass

    # ---------------------------------------------------------- UI update (UI thread)
    def c(self, name: str) -> str:
        """Current theme colour as a hex string (rich Text styles can't read $variables)."""
        return self.get_css_variables().get(name, "white")

    def apply(self, s: Snapshot) -> None:
        self.snapshot = s
        m = s.metrics
        self._update_status(s)

        compress = self.query_one("#kpi-compress", KPI)
        compress.set(f"{m.lines / max(m.patterns, 1):.0f}x", "",
                     Text.assemble((f"{human(m.lines)} lines", "bold"), (" → ", "dim"), (f"{m.patterns} patterns", "bold")))
        compress.query_one(Sparkline).data = list(s.rate_hist)
        compress.border_subtitle = f"{human(s.rate)} lines/s"

        tokens = self.query_one("#kpi-tokens", KPI)
        if m.prompt:
            tokens.set(f"{m.token_reduction:.0f}x", "fewer",
                       Text.assemble((human(m.prompt), "bold"), (" sent  vs  ", "dim"), (f"~{human(m.raw_tokens)}", "bold"),
                                     (" raw", "dim")),
                       Text("raw would not fit a 1M context", style="dim") if m.raw_tokens > 1_048_576 else Text(""))
        else:
            tokens.set("0", "sent", Text.assemble((f"~{human(m.raw_tokens)}", "bold"), (" raw tokens so far", "dim")))

        cache = self.query_one("#kpi-cache", KPI)
        if not m.calls:  # a 0% hit rate would read as a failure; nothing has been sent yet
            cache.set("-", "", Text.assemble(("no LLM calls yet", "dim"), (" · ", "dim"),
                                             (f"{m.served_from_store} verdicts from store", "bold")), meter(0, self.c("accent")))
        else:
            cache.set(f"{m.hit_rate * 100:.0f}", "% hit",
                      Text.assemble((human(m.cached), "bold"), (" / ", "dim"), (human(m.prompt), "bold"),
                                    (f" tokens · {m.calls} call{'s' * (m.calls != 1)}", "dim")),
                      meter(m.hit_rate, self.c("accent")))

        cost = self.query_one("#kpi-cost", KPI)
        if m.cost:
            cost.set(f"{m.cost_reduction:.0f}x", "cheaper",
                     Text.assemble((f"${m.cost:.4f}", "bold"), ("  vs  ", "dim"), (f"${m.cost_raw:.3f}", "bold"), (" raw", "dim")))
        else:
            cost.set("$0", "", Text.assemble(("vs ", "dim"), (f"${m.cost_raw:.3f}", "bold"), (" if sent raw", "dim")))

        for log_id, entries, render in (("#calls", s.calls, self._call_text), ("#alerts", s.alerts, self._alert_text)):
            if entries:
                log = self.query_one(log_id, RichLog)
                if log_id not in self._started:  # drop the placeholder hint on the first real entry
                    self._started.add(log_id)
                    log.clear()
                for e in entries:
                    log.write(render(e))
        self._refresh_table(s)

    def _update_status(self, s: Snapshot) -> None:
        st = s.status
        var, label = {
            "live": ("accent", " ● LIVE "), "paused": ("warning", " ❚❚ PAUSED "), "done": ("success", " ✓ DONE "),
            "following": ("accent", " ● FOLLOWING "), "error": ("error", " ✗ ERROR "),
            "finishing": ("primary", " ⟳ FINISHING "),
        }.get(st, ("primary", f" ⟳ {st.upper()} "))
        mins, secs = divmod(int(s.elapsed), 60)
        speed = "max" if not self.rate else f"{self.rate:,.0f}/s"
        self.query_one("#status", Static).update(Text.assemble(
            (label, f"bold {self.c('background')} on {self.c(var)}"), "\n",
            (f"{mins:02d}:{secs:02d} elapsed · speed {speed}", "dim")))

    def _call_text(self, line: str) -> Text:
        if line.startswith("✗"):
            return Text(line, style=f"bold {SEVERITY['critical'][2]}")
        parts = [p.strip() for p in line.split("|")]
        try:
            n = parts[0].split()[1]
            batch = parts[2].split()[1]
            hit = parts[4].split("(")[1].rstrip(")").strip()
            secs = parts[6]
        except IndexError:
            return Text(line)
        return Text.assemble((f"#{n:<3}", "bold"), (f"{batch:>2} new", ""), ("  ·  ", "dim"),
                             (f"{hit} cached", "bold"), ("  ·  ", "dim"), (secs, "dim"))

    def _alert_text(self, r: Row) -> Text:
        icon, label, colour, _ = SEVERITY.get(r.severity, ("?", "?", "white", 0))
        ts = clock(r.first_ts) or time.strftime("%H:%M:%S")  # when it started, in log time
        return Text.assemble((ts + " ", "dim"), (f"{icon} {label:<4} ", f"bold {colour}"),
                             action_badge(r.action), (f" ×{r.count:<6,}", "dim"), (r.name or "", "bold"))

    # ---------------------------------------------------------- table
    def _visible(self, s: Snapshot) -> list[Row]:
        f = FILTERS[self.filter_idx]
        rows = [r for r in s.rows
                if (f == "all" or (f == "alert only" and r.action == "alert")
                    or (f == "watch + alert" and r.action in ("alert", "watch")))
                and (not self.search or self.search in (r.template + " " + (r.name or "")).lower())]
        rank = lambda r: SEVERITY[r.severity][3] if r.severity in SEVERITY else -1
        return sorted(rows, key=lambda r: (-rank(r), -r.count))

    def _refresh_table(self, s: Snapshot) -> None:
        table = self.query_one("#table", DataTable)
        rows = self._visible(s)
        biggest = max((r.count for r in s.rows), default=1)
        cells = {r.cid: (sev_badge(r.severity), action_badge(r.action), self._count_cell(r.count, biggest),
                         self._pattern_cell(r)) for r in rows}
        order = [r.cid for r in rows]
        if order != self.order:  # membership or ranking changed: rebuild, keep the selection
            table.clear()
            for cid in order:
                table.add_row(*cells[cid], key=str(cid))
            self.order = order
            if self.selected in order:
                table.move_cursor(row=order.index(self.selected), animate=False)
        else:
            for cid in order:
                for col, val in zip(("sev", "action", "count", "pattern"), cells[cid]):
                    table.update_cell(str(cid), col, val)
        counts = {k: sum(1 for r in s.rows if r.severity == k) for k in SEVERITY}
        pending = sum(1 for r in s.rows if r.severity is None)
        title = Text.assemble(("PATTERNS ", "bold"), (f"{len(s.rows)}", "bold"), ("   ", ""))
        for k in ("critical", "high", "medium", "low"):
            icon, _, colour, _ = SEVERITY[k]
            title.append(f"{icon} {counts[k]}  ", style=f"bold {colour}")
        if pending:
            title.append(f"⟳ {pending}", style="dim")
        box = self.query_one("#patterns-box")
        box.border_title = title
        box.border_subtitle = f"filter: {FILTERS[self.filter_idx]}" + (f" · search: {self.search}" if self.search else "")
        self._show_detail()

    def _count_cell(self, count: int, biggest: int) -> Text:
        frac = count / max(biggest, 1)  # magnitude vs the biggest pattern, one sequential hue
        bar = "▇" * max(1, round(frac * 7)) if count else ""
        return Text.assemble((f"{count:>7,} ", "bold"), (f"{bar:<7}", self.c("primary")))

    @staticmethod
    def _pattern_cell(r: Row) -> Text:
        tpl = r.template if len(r.template) <= 140 else r.template[:139] + "…"
        if r.name:
            return Text.assemble((r.name, "bold"), ("   ", ""), (tpl, "dim"))
        return Text.assemble(("classifying… ", "italic dim"), (tpl, "dim"))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row != self.query_one("#table", DataTable).cursor_row:
            return  # stale event from a table rebuild; the cursor has already moved on
        if event.row_key and event.row_key.value is not None:
            self.selected = int(event.row_key.value)
            self._show_detail()

    def _show_detail(self) -> None:
        s = self.snapshot
        row = next((r for r in s.rows if r.cid == self.selected), None) if s else None
        if row is None:
            return
        share = row.count / max(s.lines, 1)
        text = Text.assemble((row.name or "classifying…", "bold"), "\n", sev_badge(row.severity), "   ",
                             action_badge(row.action), (f"   {row.count:,} lines · {share:.1%}", "dim"), "\n")
        if row.first_ts:
            text.append(f"first seen {clock(row.first_ts)} · last seen {clock(row.last_ts)}\n", style="dim")
        text.append("\n")
        if row.reason:
            text.append(row.reason + "\n\n")
        text.append(row.template, style="dim")
        self.query_one("#detail", Static).update(text)

    # ---------------------------------------------------------- actions
    def action_pause(self) -> None:
        if self.paused.is_set():
            self.paused.clear()
            self.notify("resumed", timeout=1.5)
        else:
            self.paused.set()
            self.notify("paused: ingest stopped, dashboard still live", timeout=2)

    def action_cycle_filter(self) -> None:
        self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
        self.notify(f"filter: {FILTERS[self.filter_idx]}", timeout=1.5)
        if self.snapshot:
            self._refresh_table(self.snapshot)

    def action_search(self) -> None:
        box = self.query_one("#search", Input)
        box.add_class("visible")
        box.focus()

    def action_clear_search(self) -> None:
        box = self.query_one("#search", Input)
        box.value = ""
        box.remove_class("visible")
        self.query_one("#table", DataTable).focus()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.search = event.value.strip().lower()
        if self.snapshot:
            self._refresh_table(self.snapshot)

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#table", DataTable).focus()

    def action_speed(self, factor: float) -> None:
        if self.follow:
            self.notify("speed applies to replay mode (--rate)", timeout=2)
            return
        self.rate = 250 if not self.rate and factor < 1 else (self.rate * factor if self.rate else 0)
        self.rate = min(max(self.rate, 0), 200_000)
        self.notify(f"speed: {'max' if not self.rate else f'{self.rate:,.0f} lines/s'}", timeout=1.5)

    def action_cycle_theme(self) -> None:
        i = DARK_THEMES.index(self.theme) if self.theme in DARK_THEMES else -1
        self.theme = DARK_THEMES[(i + 1) % len(DARK_THEMES)]
        self.notify(f"theme: {self.theme}", timeout=1.5)

    async def action_quit(self) -> None:
        self.stopping.set()
        self.exit()


def run(src: str, **kwargs) -> None:
    LogpackApp(src, **kwargs).run()
