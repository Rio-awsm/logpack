"""The terminal dashboard (Textual). A viewer only: it polls a feed and never touches the logs itself.

    logpack dash                        # attach to a running server, from any machine
    logpack replay app.log --rate 3000  # play a file through a private in-process engine

A feed is anything with state(since) -> dict: client.RemoteFeed over HTTP, or an engine.Engine directly.
Polling runs in a thread worker and hands each state to the UI thread through call_from_thread.

Severity colours were validated with the dataviz palette checker (CVD + normal-vision separation and
contrast) on dark terminal surfaces, and always come with an icon + label, never colour alone.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.theme import Theme
from textual.widgets import DataTable, Digits, Footer, Input, RichLog, Sparkline, Static
from textual.worker import get_current_worker

from logpack.client import ServerError
from logpack.metrics import Metrics, ratio
from logpack.sources import ReplaySource

POLL_SECONDS = 0.5
RETRY_SECONDS = 2.0
ACTIVE_SECONDS = 900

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
FILTERS = ["all", "watch + alert", "alert only", "seen in the last 15 min"]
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


def age(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit} ago"
    return "now" if seconds < 10 else f"{int(seconds)}s ago"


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


# ------------------------------------------------------------------ feed -> UI data
@dataclass(frozen=True)
class Row:
    cid: int
    count: int
    template: str
    name: str | None
    severity: str | None
    action: str | None
    reason: str | None
    first_ts: str  # log time
    last_ts: str
    last_wall: float  # when the latest line arrived, server clock
    sources: dict[str, int]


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
    /* small windows: give the room to the patterns and the alerts */
    .-narrow #calls, .-short #calls { display: none; }
    .-narrow #detail, .-short #detail { height: 9; }
    .-narrow #left { width: 7fr; }
    .-narrow #right { width: 4fr; min-width: 30; }
    .-short #kpis, .-short .kpi { height: 6; }
    .-short .kpi-spark, .-short .kpi-meter { display: none; }
    """
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (130, "-wide")]
    VERTICAL_BREAKPOINTS = [(0, "-short"), (36, "-tall")]

    BINDINGS = [
        Binding("q", "quit", "quit"),
        Binding("p", "pause", "pause"),
        Binding("f", "cycle_filter", "filter"),
        Binding("s", "cycle_source", "source"),
        Binding("slash", "search", "search", key_display="/"),
        Binding("escape", "clear_search", "clear", show=False),
        Binding("plus,equals_sign", "speed(2)", "faster", key_display="+"),
        Binding("minus", "speed(0.5)", "slower", key_display="-"),
        Binding("t", "cycle_theme", "theme"),
    ]

    def __init__(self, feed, where: str, replay: ReplaySource | None = None):
        super().__init__()
        self.feed, self.where, self.replay = feed, where, replay
        self.paused = False
        self.bars = True
        self.filter_idx = 0
        self.source = ""  # "" = all
        self.search = ""
        self.state: dict | None = None
        self.rows: list[Row] = []
        self.order: list[int] = []
        self.selected: int | None = None
        self._has_entries: set[str] = set()

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        return self.replay is not None if action == "speed" else True

    # ---------------------------------------------------------- layout
    def compose(self) -> ComposeResult:
        with Horizontal(id="header"):
            yield Static(gradient(LOGO), id="logo")
            with Vertical(id="brand"):
                yield Static(Text(self.where, style="bold"), id="brand-name")
                yield Static(Text("connecting…", style="dim"), id="brand-sub")
                yield Static(id="brand-llm")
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
        self.bars = self.size.width >= 130  # in a small window the pattern needs the room more
        table.add_column("LINES", key="count", width=16 if self.bars else 7)
        table.add_column("SEEN", key="seen", width=8)
        table.add_column("PATTERN", key="pattern")
        self.query_one("#patterns-box").border_title = "PATTERNS"
        self.query_one("#alerts").border_title = "ALERTS & WATCH"
        self.query_one("#calls").border_title = "LLM CALLS"
        self.query_one("#detail").border_title = "DETAIL"
        self.query_one("#detail", Static).update(Text("Select a pattern to see why it got its verdict.", style="dim"))
        self._clear_logs()
        table.focus()
        self.poll()

    def _clear_logs(self) -> None:
        self._has_entries.clear()
        for log_id, hint in (("#alerts", "nothing to worry about yet"), ("#calls", "no LLM calls yet")):
            log = self.query_one(log_id, RichLog)
            log.clear()
            log.write(Text(hint, style="dim italic"))

    # ---------------------------------------------------------- polling (worker thread)
    @work(thread=True, exclusive=True, name="poll")
    def poll(self) -> None:
        worker, seq, started = get_current_worker(), 0, None
        while not worker.is_cancelled:
            wait = POLL_SECONDS
            if not self.paused or self.replay:
                try:
                    state = self.feed.state(seq)
                    if started is not None and state["started"] != started:  # the server restarted: numbering too
                        state = self.feed.state(0)
                    fresh, started, seq = state["started"] != started, state["started"], state["seq"]
                    self._to_ui(self.apply, state, fresh)
                except ServerError as e:
                    self._to_ui(self.show_disconnected, str(e))
                    wait = RETRY_SECONDS
            deadline = time.monotonic() + wait
            while time.monotonic() < deadline and not worker.is_cancelled:
                time.sleep(0.05)

    def _to_ui(self, callback, *args) -> None:
        try:
            self.call_from_thread(callback, *args)
        except RuntimeError:  # the app has already closed
            pass

    # ---------------------------------------------------------- UI update (UI thread)
    def c(self, name: str) -> str:
        """Current theme colour as a hex string (rich Text styles can't read $variables)."""
        return self.get_css_variables().get(name, "white")

    def apply(self, s: dict, fresh: bool = False) -> None:
        """Show a new state. fresh: first state from this server run, so the feeds start over."""
        if fresh:
            self._clear_logs()
        self.state = s
        self.rows = [Row(**r) for r in s["rows"]]
        m = Metrics(**s["metrics"])
        self._update_header(s)

        compress = self.query_one("#kpi-compress", KPI)
        compress.set(f"{m.lines / max(m.patterns, 1):.0f}x", "",
                     Text.assemble((f"{human(m.lines)} lines", "bold"), (" → ", "dim"), (f"{m.patterns} patterns", "bold")))
        compress.query_one(Sparkline).data = s["rates"]
        compress.border_subtitle = f"{human(s['rate'])} lines/s"

        tokens = self.query_one("#kpi-tokens", KPI)
        about = "~" if m.calibrated else "very roughly "
        if m.prompt:
            tokens.set(ratio(m.token_reduction), "fewer",
                       Text.assemble((human(m.prompt), "bold"), (" sent  vs  ", "dim"),
                                     (f"{about}{human(m.raw_tokens)}", "bold"), (" raw", "dim")))
        else:
            tokens.set("0", "sent", Text.assemble((f"{about}{human(m.raw_tokens)}", "bold"), (" raw tokens so far", "dim")))

        cache = self.query_one("#kpi-cache", KPI)
        if not m.calls:  # a 0% hit rate would read as a failure; nothing has been sent yet
            cache.set("-", "", Text.assemble(("no LLM calls yet", "dim"), (" · ", "dim"),
                                             (f"{m.served_from_store} verdicts reused", "bold")), meter(0, self.c("accent")))
        else:
            cache.set(f"{m.hit_rate * 100:.0f}", "% hit",
                      Text.assemble((human(m.cached), "bold"), (" / ", "dim"), (human(m.prompt), "bold"),
                                    (f" tokens · {m.calls} call{'s' * (m.calls != 1)}", "dim")),
                      meter(m.hit_rate, self.c("accent")))

        cost = self.query_one("#kpi-cost", KPI)
        if not m.priced:
            cost.set("-", "", Text("no prices set in config.toml", style="dim"))
        elif m.cost:
            cost.set(ratio(m.cost_reduction), "cheaper",
                     Text.assemble((f"${m.cost:.4f}", "bold"), ("  vs  ", "dim"), (f"${m.cost_raw:.3f}", "bold"), (" raw", "dim")))
        else:
            cost.set("$0", "", Text.assemble(("vs ", "dim"), (f"${m.cost_raw:.3f}", "bold"), (" if sent raw", "dim")))

        for log_id, entries, render in (("#calls", s["calls"], self._call_text), ("#alerts", s["events"], self._event_text)):
            if entries:
                log = self.query_one(log_id, RichLog)
                if log_id not in self._has_entries:  # drop the placeholder hint on the first real entry
                    self._has_entries.add(log_id)
                    log.clear()
                for e in entries:
                    log.write(render(e))
        self._refresh_table()

    def show_disconnected(self, why: str) -> None:
        self._set_status("error", "✗ DISCONNECTED", "retrying…")
        self.query_one("#brand-llm", Static).update(Text(why, style=f"bold {self.c('error')}"))

    def _set_status(self, var: str, label: str, below: str) -> None:
        self.query_one("#status", Static).update(Text.assemble(
            (f" {label} ", f"bold {self.c('background')} on {self.c(var)}"), "\n", (below, "dim")))

    def _update_header(self, s: dict) -> None:
        if self.paused:
            var, label = "warning", "❚❚ PAUSED"
        else:
            var, label = {"live": ("accent", "● LIVE"), "finishing": ("primary", "⟳ FINISHING"),
                          "done": ("success", "✓ DONE"), "error": ("error", "✗ ERROR")}[s["status"]]
        up = int(s["now"] - s["started"])
        below = f"up {up // 86400}d {up // 3600 % 24:02d}:{up // 60 % 60:02d}:{up % 60:02d}"
        if self.replay:
            below += f" · speed {f'{self.replay.rate:,.0f}/s' if self.replay.rate else 'max'}"
        self._set_status(var, label, below)

        names = list(s["sources"])
        shown = ", ".join(names[:4]) + (f" +{len(names) - 4} more" if len(names) > 4 else "")
        self.query_one("#brand-sub", Static).update(Text.assemble(
            (f"{len(names)} source{'s' * (len(names) != 1)} ", "dim"), (shown or "waiting for the first log line", ""),
            *((("  ·  model ", "dim"), (s["model"], "bold")) if s["model"] else ())))
        state, detail = s["llm"]["state"], s["llm"]["detail"]
        colour = {"error": self.c("error"), "limited": self.c("warning"), "off": self.c("warning")}.get(state)
        self.query_one("#brand-llm", Static).update(
            Text(f"LLM: {detail}", style=f"bold {colour}") if colour else Text(detail, style="dim italic"))

    def _call_text(self, c: dict) -> Text:
        hit = c["cached"] / c["prompt"] if c["prompt"] else 0
        return Text.assemble((f"#{c['n']:<3} ", "bold"), (f"{c['batch']:>2} new", ""), ("  ·  ", "dim"),
                             (f"{hit:.0%} cached", "bold"), ("  ·  ", "dim"), (f"{c['secs']:.1f}s", "dim"))

    def _event_text(self, e: dict) -> Text:
        icon, label, colour, _ = SEVERITY.get(e["severity"], ("?", "?", "white", 0))
        again = ("again: ", "bold italic") if e["kind"] == "back" else ("", "")
        return Text.assemble(((clock(e["ts"]) or "") + " ", "dim"), (f"{icon} {label:<4} ", f"bold {colour}"),
                             action_badge(e["action"]), "  ", again, (e["name"], "bold"),
                             (f"  {', '.join(e['sources'][:3])}", "dim"))

    # ---------------------------------------------------------- table
    def _count(self, r: Row) -> int:
        return r.sources.get(self.source, 0) if self.source else r.count

    def _visible(self) -> list[Row]:
        f, now = FILTERS[self.filter_idx], self.state["now"]
        rows = [r for r in self.rows
                if (f == "all" or (f == "alert only" and r.action == "alert")
                    or (f == "watch + alert" and r.action in ("alert", "watch"))
                    or (f == FILTERS[3] and now - r.last_wall <= ACTIVE_SECONDS))
                and (not self.source or self.source in r.sources)
                and (not self.search or self.search in (r.template + " " + (r.name or "")).lower())]
        rank = lambda r: SEVERITY[r.severity][3] if r.severity in SEVERITY else -1
        return sorted(rows, key=lambda r: (-rank(r), -self._count(r)))

    def _refresh_table(self) -> None:
        if self.state is None:
            return
        table = self.query_one("#table", DataTable)
        rows, now = self._visible(), self.state["now"]
        biggest = max((self._count(r) for r in rows), default=1)
        unclassified = {"off": "", "ok": "classifying… ", "busy": "classifying… "}.get(self.state["llm"]["state"], "waiting for the LLM… ")
        cells = {r.cid: (sev_badge(r.severity), action_badge(r.action), self._count_cell(self._count(r), biggest),
                         Text(age(now - r.last_wall), style="dim"), self._pattern_cell(r, unclassified)) for r in rows}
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
                for col, val in zip(("sev", "action", "count", "seen", "pattern"), cells[cid]):
                    table.update_cell(str(cid), col, val)
        counts = self.state["severities"]
        title = Text.assemble(("PATTERNS ", "bold"), (f"{sum(counts.values())}", "bold"), ("   ", ""))
        for k in ("critical", "high", "medium", "low"):
            icon, _, colour, _ = SEVERITY[k]
            title.append(f"{icon} {counts.get(k, 0)}  ", style=f"bold {colour}")
        if counts.get("pending"):
            title.append(f"⟳ {counts['pending']}", style="dim")
        box = self.query_one("#patterns-box")
        box.border_title = title
        box.border_subtitle = " · ".join(filter(None, (
            f"filter: {FILTERS[self.filter_idx]}", self.source and f"source: {self.source}",
            self.search and f"search: {self.search}",
            self.state["hidden_rows"] and f"{self.state['hidden_rows']} quieter patterns not shown")))
        self._show_detail()

    def _count_cell(self, count: int, biggest: int) -> Text:
        frac = count / max(biggest, 1)  # magnitude vs the biggest pattern, one sequential hue
        bar = "▇" * max(1, round(frac * 7)) if count else ""
        number = f"{count:,}" if count < 1e6 else human(count)
        if not self.bars:
            return Text(f"{number:>7}", style="bold")
        return Text.assemble((f"{number:>7} ", "bold"), (f"{bar:<7}", self.c("primary")))

    @staticmethod
    def _pattern_cell(r: Row, unclassified: str) -> Text:
        tpl = r.template if len(r.template) <= 140 else r.template[:139] + "…"
        if r.name:
            return Text.assemble((r.name, "bold"), ("   ", ""), (tpl, "dim"))
        return Text.assemble((unclassified, "italic dim"), (tpl, "dim"))

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row != self.query_one("#table", DataTable).cursor_row:
            return  # stale event from a table rebuild; the cursor has already moved on
        if event.row_key and event.row_key.value is not None:
            self.selected = int(event.row_key.value)
            self._show_detail()

    def _show_detail(self) -> None:
        row = next((r for r in self.rows if r.cid == self.selected), None)
        if row is None:
            return
        share = row.count / max(self.state["metrics"]["lines"], 1)
        text = Text.assemble((row.name or "not classified yet", "bold"), "\n", sev_badge(row.severity), "   ",
                             action_badge(row.action), (f"   {row.count:,} lines · {share:.1%}", "dim"), "\n")
        text.append(f"first {clock(row.first_ts) or row.first_ts} · last {clock(row.last_ts) or row.last_ts} log time\n", style="dim")
        busiest = sorted(row.sources.items(), key=lambda kv: -kv[1])
        text.append("from " + ", ".join(f"{name} {n:,}" for name, n in busiest[:3])
                    + (f" +{len(busiest) - 3} more" if len(busiest) > 3 else "") + "\n\n", style="dim")
        if row.reason:
            text.append(row.reason + "\n\n")
        text.append(row.template, style="dim")
        self.query_one("#detail", Static).update(text)

    # ---------------------------------------------------------- actions
    def action_pause(self) -> None:
        self.paused = not self.paused
        if self.replay:
            (self.replay.paused.set if self.paused else self.replay.paused.clear)()
            self.notify("replay paused" if self.paused else "resumed", timeout=1.5)
        else:
            self.notify("display frozen, the server keeps going" if self.paused else "resumed", timeout=2)
        if self.state:
            self._update_header(self.state)

    def action_cycle_filter(self) -> None:
        self.filter_idx = (self.filter_idx + 1) % len(FILTERS)
        self.notify(f"filter: {FILTERS[self.filter_idx]}", timeout=1.5)
        self._refresh_table()

    def action_cycle_source(self) -> None:
        names = ["", *(self.state["sources"] if self.state else ())]
        self.source = names[(names.index(self.source) + 1) % len(names)] if self.source in names else ""
        self.notify(f"source: {self.source or 'all'}", timeout=1.5)
        self._refresh_table()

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
        self._refresh_table()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.query_one("#table", DataTable).focus()

    def action_speed(self, factor: float) -> None:
        rate = self.replay.rate
        rate = 250 if not rate and factor < 1 else rate * factor
        self.replay.rate = min(rate, 200_000)
        self.notify(f"speed: {f'{self.replay.rate:,.0f} lines/s' if self.replay.rate else 'max'}", timeout=1.5)

    def action_cycle_theme(self) -> None:
        i = DARK_THEMES.index(self.theme) if self.theme in DARK_THEMES else -1
        self.theme = DARK_THEMES[(i + 1) % len(DARK_THEMES)]
        self.notify(f"theme: {self.theme}", timeout=1.5)
