"""The terminal dashboard (Textual). A viewer only: it polls a feed and never touches the logs itself.

    logpack dash                        # attach to a running server, from any machine
    logpack replay app.log --rate 3000  # play a file through a private in-process engine

It answers, from top to bottom: is something wrong, what is it, and what does it mean? Everything about
tokens, caching and cost is one key away (a), and so are the inputs (i) and an explanation of the words (?).

A feed is anything with state(since) -> dict and mark(cid, action): client.RemoteFeed over HTTP, or an
engine.Engine directly. Polling runs in a thread worker and hands each state to the UI thread.

Colours were validated with the dataviz palette checker (CVD + normal-vision separation and contrast) on
dark terminal surfaces, and always come with an icon and a word, never colour alone.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime

from rich.table import Table
from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.theme import Theme
from textual.widgets import DataTable, Footer, Input, RichLog, Static
from textual.worker import get_current_worker

from logpack.client import ServerError
from logpack.cluster import moment
from logpack.metrics import Metrics, ratio
from logpack.sources import ReplaySource

POLL_SECONDS = 0.5
RETRY_SECONDS = 2.0
ACTIVE_SECONDS = 120  # a problem not seen for this long no longer counts as happening now
RECENT_SECONDS = 3600  # but it is still worth a sentence for this long
SILENT_SECONDS = 300  # a service that sent nothing for this long is worth pointing out

BRAND_A, BRAND_B = (139, 123, 255), (56, 217, 245)  # violet -> cyan
RED, ORANGE, YELLOW, BLUE, GREEN = "#ef2f6e", "#ff7f11", "#f2cc0c", "#4f9cf9", "#3ccf91"

SEVERITY = {"critical": ("▲", "CRIT", RED, 3), "high": ("●", "HIGH", ORANGE, 2),  # name: (icon, label, colour, rank)
            "medium": ("◐", "MED", YELLOW, 1), "low": ("○", "LOW", BLUE, 0)}
ACTION = {"alert": ("⚠", "ALERT"), "watch": ("◉", "watch"), "ignore": ("·", "ignore")}

# what the rest of the dashboard calls them: kind -> (icon, word, colour, order in the list)
KIND = {"problem": ("▲", "PROBLEM", RED, 0), "watch": ("◉", "WATCH", YELLOW, 1), "over": ("△", "EARLIER", ORANGE, 2),
        "new": ("…", "NEW", BLUE, 3), "normal": ("·", "normal", "", 4)}
VIEWS = ["Problems & watch", "Normal", "Everything"]
DARK_THEMES = ["logpack", "tokyo-night", "catppuccin-mocha", "dracula", "nord", "gruvbox", "rose-pine"]

LOGPACK_THEME = Theme(
    name="logpack", primary="#8b7bff", secondary="#38d9f5", accent="#38d9f5", foreground="#e6e8ef",
    background="#0e1016", surface="#151821", panel="#1c2030", success=GREEN, warning=YELLOW, error=RED, dark=True,
)

HELP = """\
[b]What you are looking at[/b]
logpack reads every log line, puts lines that say the same thing together, and asks an AI once per kind of
message whether it matters. So one row here can stand for thousands of log lines.

[b]The words[/b]
[b {red}]▲ PROBLEM[/]         someone should look at this now
[b {orange}]△ EARLIER[/]         a problem that has not shown up for 2 minutes
[b {yellow}]◉ WATCH[/]           fine as it is, bad if it grows
[b {blue}]… NEW[/]             the AI has not looked at it yet, usually a few seconds
· normal          routine messages

[b]Keys[/b]
[b]1 2 3[/b]    problems and watch, normal, everything   [b]f[/b]   go through them
[b]↑ ↓[/b]      choose a row, its meaning is shown next to the list
[b]m[/b]        disagree with the AI: mark the row as a problem, something to watch, or normal
[b]/[/b]        search      [b]s[/b]  only one service      [b]esc[/b]  show all again
[b]i[/b]        where the logs come from, and what went silent
[b]a[/b]        the AI: is it working, what it costs, what was saved
[b]p[/b]        freeze the screen (logpack keeps reading)      [b]t[/b]  colours      [b]q[/b]  quit

Quitting only closes this view. The server keeps running.""".format(red=RED, orange=ORANGE, yellow=YELLOW, blue=BLUE)


def gradient(text: str, a=BRAND_A, b=BRAND_B) -> Text:
    out = Text()
    for i, ch in enumerate(text):
        t = i / max(len(text) - 1, 1)
        out.append(ch, style="bold rgb({},{},{})".format(*(round(a[k] + (b[k] - a[k]) * t) for k in range(3))))
    return out


def clock(ts: str | None, day: bool = False) -> str | None:
    """HH:MM:SS out of any header/timestamp format, or None. In local time if the log names its time zone."""
    if at := moment(ts):
        return f"{at:%d %b %H:%M:%S}" if day and at.date() != datetime.now().date() else f"{at:%H:%M:%S}"
    m = re.search(r"(?<!\d)\d{2}:\d{2}:\d{2}", ts or "")  # (?<!\d): never start inside a year like 2026:14
    return m.group(0) if m else None


def human(n: float) -> str:
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if abs(n) >= div:
            return f"{n / div:.1f}{unit}".replace(".0", "")
    return f"{n:,.0f}"


def span(seconds: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds >= size:
            return f"{int(seconds // size)}{unit}"
    return f"{int(seconds)}s"


def age(seconds: float) -> str:
    return "now" if seconds < 10 else f"{span(seconds)} ago"


def count(n: int, one: str, many: str = "") -> str:
    return f"{n:,} {one if n == 1 else many or one + 's'}"


def sev_badge(sev: str | None) -> Text:
    if sev not in SEVERITY:
        return Text("⟳ …", style="dim italic")
    icon, label, colour, _ = SEVERITY[sev]
    return Text(f"{icon} {label}", style=f"bold {colour}")


def action_badge(action: str | None) -> Text:
    if action not in ACTION:
        return Text("")
    icon, label = ACTION[action]
    return Text(f"{icon} {label}", style={"alert": f"bold {RED}", "watch": "", "ignore": "dim"}[action])


# ------------------------------------------------------------------ feed -> UI data
@dataclass(frozen=True)
class Row:
    """One line of the list: every pattern the AI gave the same name and verdict."""
    cids: tuple[int, ...]
    count: int
    templates: tuple[str, ...]  # most frequent first
    name: str | None
    severity: str | None
    action: str | None
    reason: str | None
    first_ts: str  # log time
    last_ts: str
    last_wall: float  # when the latest line arrived, server clock
    sources: dict[str, int]

    @property
    def cid(self) -> int:
        return self.cids[0]

    @classmethod
    def group(cls, patterns: list[dict]) -> list["Row"]:
        groups: dict[tuple, list[dict]] = {}
        for p in patterns:
            groups.setdefault((p["name"], p["action"]) if p["name"] else (p["cid"],), []).append(p)
        rows = []
        for members in groups.values():
            members.sort(key=lambda p: -p["count"])
            sources: dict[str, int] = {}
            for p in members:
                for name, n in p["sources"].items():
                    sources[name] = sources.get(name, 0) + n
            worst = max(members, key=lambda p: SEVERITY[p["severity"]][3] if p["severity"] in SEVERITY else -1)
            latest = max(members, key=lambda p: p["last_wall"])
            rows.append(cls(tuple(sorted(p["cid"] for p in members)), sum(p["count"] for p in members),
                            tuple(p["template"] for p in members), members[0]["name"], worst["severity"], members[0]["action"],
                            worst["reason"], min(members, key=lambda p: p["cid"])["first_ts"], latest["last_ts"],
                            latest["last_wall"], sources))
        return rows

    def kind(self, now: float) -> str:
        if self.action == "alert":
            return "problem" if now - self.last_wall <= ACTIVE_SECONDS else "over"
        return {"watch": "watch", "ignore": "normal"}.get(self.action, "new")


# ------------------------------------------------------------------ windows
class Window(ModalScreen):
    """A box over the dashboard; esc, enter or its own key closes it."""
    CSS = """
    Window { align: center middle; background: $background 60%; }
    #window { width: 96%; max-width: 116; height: auto; max-height: 94%; border: round $primary; background: $surface;
              padding: 1 2; border-title-style: bold; }
    #window Static { height: auto; }
    """
    BINDINGS = [Binding("escape,enter,q,question_mark,a,i", "close", "close")]

    def __init__(self, title: str, content):
        super().__init__()
        self.heading, self.content = title, content  # content() is called again with every new state

    def compose(self) -> ComposeResult:
        with VerticalScroll(id="window") as box:
            box.border_title, box.border_subtitle = self.heading, "esc to close"
            yield Static(self.content(), id="window-text")

    def refresh_content(self) -> None:
        self.query_one("#window-text", Static).update(self.content())

    def action_close(self) -> None:
        self.dismiss()


class MarkWindow(ModalScreen[str]):
    CSS = """
    MarkWindow { align: center middle; background: $background 60%; }
    #mark { width: 74; max-width: 96%; height: auto; border: round $primary; background: $surface; padding: 1 2; border-title-style: bold; }
    """
    BINDINGS = [Binding("p", "pick('alert')", "problem"), Binding("w", "pick('watch')", "watch"),
                Binding("n", "pick('ignore')", "normal"), Binding("escape,q", "pick('')", "cancel")]

    def __init__(self, row: Row):
        super().__init__()
        self.row = row

    def compose(self) -> ComposeResult:
        text = Text.assemble((self.row.name or self.row.templates[0][:200], "bold"), "\n\n")
        for key, icon, colour, word, meaning in (("p", "▲", RED, "Problem", "tell me when this happens"),
                                                 ("w", "◉", YELLOW, "Watch", "fine as it is, bad if it grows"),
                                                 ("n", "·", "", "Normal", "never mention it again")):
            text.append_text(Text.assemble((f" {key} ", "bold reverse"), "  ", (f"{icon} {word:<9}", f"bold {colour}"), (meaning, "dim"), "\n"))
        text.append("\nlogpack remembers it, and shows it to the AI as an example for similar messages.", style="dim")
        box = Static(text, id="mark")
        box.border_title, box.border_subtitle = "What is this, really?", "esc to cancel"
        yield box

    def action_pick(self, action: str) -> None:
        self.dismiss(action)


# ------------------------------------------------------------------ the dashboard
class LogpackApp(App):
    TITLE = "logpack"
    CSS = """
    Screen { background: $background; }
    #top { height: 1; padding: 0 2; background: $surface; }
    #where { width: 1fr; }
    #status { width: auto; }
    #verdict { height: auto; min-height: 4; margin: 0 1; padding: 0 2; border: round $panel-lighten-2; }
    #verdict.bad { border: round $error; }
    #verdict.warn { border: round $warning; }
    #verdict.good { border: round $success; }
    #views { height: 1; margin: 0 3; }
    #main { width: 100%; height: 1fr; padding: 0 1; }
    #left { width: 1fr; height: 1fr; border: round $panel-lighten-2; }
    #left:focus-within { border: round $primary; }
    #search { dock: top; display: none; border: tall $primary; }
    #search.visible { display: block; }
    DataTable { height: 1fr; background: $background; overflow-x: hidden; scrollbar-size-vertical: 1; }
    #empty { display: none; height: 1fr; padding: 1 2; color: $text-muted; }
    #right { width: 36%; min-width: 40; }
    #detail-box { height: 3fr; border: round $panel-lighten-2; border-title-style: bold; border-title-color: $text-muted; padding: 0 1;
                  scrollbar-size-vertical: 1; }
    #detail { height: auto; }
    #events { height: 2fr; border: round $panel-lighten-2; border-title-style: bold; border-title-color: $text-muted; padding: 0 1;
              overflow-x: hidden; overflow-y: auto; scrollbar-size-vertical: 1; background: $background; }
    /* small windows: list above, meaning below */
    .-narrow #main { layout: vertical; }
    .-narrow #left, .-narrow #right { width: 100%; }
    .-narrow #right { height: 40%; min-height: 8; }
    .-narrow #detail-box { height: 1fr; }
    .-narrow #events { display: none; }
    """
    HORIZONTAL_BREAKPOINTS = [(0, "-narrow"), (120, "-wide")]

    BINDINGS = [
        Binding("1", "view(0)", "attention", show=False),  # the tabs above the list show their numbers
        Binding("2", "view(1)", "normal", show=False),
        Binding("3", "view(2)", "everything", show=False),
        Binding("m", "mark", "mark"),
        Binding("slash", "search", "search", key_display="/"),
        Binding("s", "cycle_source", "service"),
        Binding("i", "inputs", "inputs"),
        Binding("a", "ai", "AI & cost"),
        Binding("question_mark", "help", "help", key_display="?"),
        Binding("q", "quit", "quit"),
        Binding("plus,equals_sign", "speed(2)", "faster", key_display="+"),
        Binding("minus", "speed(0.5)", "slower", key_display="-"),
        Binding("f", "cycle_view", "next view", show=False),
        Binding("p", "pause", "freeze", show=False),
        Binding("escape", "clear", "show all", show=False),
        Binding("t", "cycle_theme", "colours", show=False),
    ]

    def __init__(self, feed, where: str, replay: ReplaySource | None = None):
        super().__init__()
        self.feed, self.where, self.replay = feed, where, replay
        self.paused = False
        self.view = 0
        self.source = ""  # "" = all
        self.search = ""
        self.state: dict | None = None
        self.rows: list[Row] = []
        self.calls: list[dict] = []
        self.order: list[int] = []
        self.selected: int | None = None
        self.columns: tuple = ()
        self.events: list[dict] = []
        self._chosen = False  # the user picked a row; until then the top one stays selected

    def check_action(self, action: str, parameters: tuple) -> bool | None:
        return self.replay is not None if action == "speed" else True

    def widget(self, selector: str, kind: type = Static):
        """A widget of the dashboard itself, also while a window is open over it (query_one looks in the window)."""
        return self.screen_stack[0].query_one(selector, kind)

    # ---------------------------------------------------------- layout
    def compose(self) -> ComposeResult:
        with Horizontal(id="top"):
            yield Static(id="where")
            yield Static(id="status")
        yield Static(id="verdict")
        yield Static(id="views")
        with Horizontal(id="main"):
            with Vertical(id="left"):
                yield Input(placeholder="search…  (enter to keep, esc to clear)", id="search")
                yield DataTable(id="table", cursor_type="row")
                yield Static(id="empty")
            with Vertical(id="right"):
                with VerticalScroll(id="detail-box", can_focus=False):
                    yield Static(id="detail")
                yield RichLog(id="events", wrap=True, auto_scroll=False, min_width=20)
        yield Footer(show_command_palette=False)

    def on_mount(self) -> None:
        self.register_theme(LOGPACK_THEME)
        self.theme = "logpack"
        self.widget("#detail-box", VerticalScroll).border_title = "WHAT THIS MEANS"
        self.widget("#events", RichLog).border_title = "WHAT HAPPENED WHEN"
        self.widget("#where", Static).update(Text.assemble(gradient("logpack"), ("  " + self.where, "dim")))
        self._verdict("", "Connecting…", "")
        self._clear_events()
        self._set_columns()
        self.widget("#table", DataTable).focus()
        self.poll()

    def on_resize(self) -> None:
        self.call_after_refresh(self._set_columns)

    def _set_columns(self) -> None:
        """What happened gets the room; the rest only what it needs."""
        table = self.widget("#table", DataTable)
        wide = self.size.width >= 120
        listed = (self.size.width - 2) * (0.64 if wide else 1) - 3  # borders and scrollbar
        names = max((len(name) for name in self.state["sources"]), default=16) if self.state else 16
        where = min(max(names, 7), 16) if self.size.width >= 100 else 0
        what = max(18, int(listed) - 9 - 7 - 7 - where - 2 * (5 if where else 4))
        columns = (("kind", "", 9), ("what", "WHAT HAPPENED", what), *((("where", "SERVICE", where),) if where else ()),
                   ("count", "TIMES", 7), ("seen", "SEEN", 7))
        if columns != self.columns:
            self.columns, self.order = columns, []
            table.clear(columns=True)
            for key, label, width in columns:
                table.add_column(Text(label, justify="right" if key == "count" else "left"), key=key, width=width)
            self._refresh_table()

    def _clear_events(self) -> None:
        self.events = []
        log = self.widget("#events", RichLog)
        log.clear()
        log.write(Text("Problems and things to watch are listed here as they first appear.", style="dim italic"))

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
    def apply(self, s: dict, fresh: bool = False) -> None:
        """Show a new state. fresh: first state from this server run, so the feeds start over."""
        if fresh:
            self._clear_events()
            self.calls = []
        self.state = s
        self.rows = Row.group(s["rows"])
        self.calls = (self.calls + s["calls"])[-100:]
        self._update_status(s)
        self._update_verdict(s)
        if s["events"]:
            # patterns with the same name that came up together are one event
            news = {(e["name"], e["kind"], e["action"]): {**e, "at": at.timestamp() if (at := moment(e["ts"])) else s["now"]}
                    for e in reversed(s["events"])}
            # the latest on top; a verdict can come after that of a later message, so the order can change
            self.events = sorted([*news.values(), *self.events], key=lambda e: e["at"], reverse=True)[:300]
            log = self.widget("#events", RichLog)
            log.clear()
            for e in self.events:
                log.write(self._event_text(e))
        self._set_columns()
        self._refresh_table()
        for screen in self.screen_stack:
            if isinstance(screen, Window) and screen.is_mounted:
                screen.refresh_content()

    def show_disconnected(self, why: str) -> None:
        self.widget("#status", Static).update(Text("✗ disconnected", style=f"bold {RED}"))
        self._verdict("bad", "✗ No connection to the logpack server", f"{why}. Trying again… Is `logpack serve` running there?")

    def _verdict(self, mood: str, headline: str, below: str | Text) -> None:
        box = self.widget("#verdict", Static)
        box.set_classes(mood)
        colour = {"bad": RED, "warn": YELLOW, "good": GREEN}.get(mood, "")
        box.update(Text.assemble((headline, f"bold {colour}"), "\n", below if isinstance(below, Text) else (below, "dim")))

    def _update_status(self, s: dict) -> None:
        if self.paused:
            word, colour = "❚❚ frozen (p to go on)", YELLOW
        else:
            word, colour = {"live": ("● live", GREEN), "finishing": ("⟳ finishing", BLUE), "done": ("✓ file finished", GREEN),
                            "error": ("✗ stopped", RED)}[s["status"]]
        parts = [f"{human(s['rate'])} lines/s", f"up {span(s['now'] - s['started'])}"]
        if self.replay:
            parts = [f"speed {f'{self.replay.rate:,.0f}/s' if self.replay.rate else 'max'}"]
        self.widget("#status", Static).update(Text.assemble((word, f"bold {colour}"), ("   " + "   ".join(parts), "dim")))

    def _update_verdict(self, s: dict) -> None:
        """The one sentence everything else is an explanation of."""
        now, kinds = s["now"], {k: [] for k in KIND}
        for r in self.rows:
            kinds[r.kind(now)].append(r)
        lines, broken = s["metrics"]["lines"], [c for c in s["connectors"] if c["state"] == "error"]
        ai, detail = s["llm"]["state"], s["llm"]["detail"]

        total = len(self.rows) + s["hidden_rows"]
        start = f"{count(lines, 'log line')} from {count(len(s['sources']), 'service')} → {count(total, 'kind')} of message:  "
        summary = Text()
        for kind, word in (("problem", "problem"), ("over", "earlier problem"), ("watch", "to watch"), ("new", "not judged yet"), ("normal", "normal")):
            n = total - sum(len(v) for k, v in kinds.items() if k != "normal") if kind == "normal" else len(kinds[kind])
            if n:
                summary.append(f"{KIND[kind][0]} {n} {word}{'s' * (n != 1 and kind in ('problem', 'over'))}   ", style=KIND[kind][2] or "dim")
        if self.size.width < 100:
            start = f"{human(lines)} lines → "
        summary.rstrip()
        own_line = len(start) + len(summary) > self.size.width - 8  # rather two whole lines than one broken anywhere
        summary = Text.assemble((start.rstrip() + "\n" if own_line else start, "dim"), summary)
        notes = []  # things that make the picture incomplete
        if ai == "off":
            notes.append("No AI is connected, so messages are grouped but not judged. Run `logpack init` to connect one.")
        elif ai == "error":
            notes.append(f"The AI cannot be reached, so new messages are not judged: {detail}")
        elif ai == "limited":
            notes.append(f"New messages wait: {detail}")
        notes += [f"Connector {c['name']} is failing: {c['detail']}" for c in broken]
        below = summary if lines else Text("Follow a file, a container or a syslog port: see `logpack serve --help`, or press i.", style="dim")
        for note in notes:
            below.append(f"\n! {note}", style=YELLOW)

        problems = sorted(kinds["problem"], key=lambda r: (-SEVERITY.get(r.severity, (0, 0, 0, 0))[3], -r.count))
        recent = [r for r in kinds["over"] if now - r.last_wall <= RECENT_SECONDS]
        if s["status"] == "error":
            self._verdict("bad", "✗ logpack itself has stopped", detail)
        elif not lines:
            self._verdict("warn" if notes else "", "Waiting for the first log line", below)
        elif problems:
            more = f" and {len(problems) - 1} more" if len(problems) > 1 else ""
            self._verdict("bad", f"▲ {count(len(problems), 'problem')} right now: {problems[0].name}{more}", below)
        elif ai == "off":
            self._verdict("warn", "Grouping messages, without judging them", below)
        elif len(kinds["new"]) and ai != "error":
            self._verdict("", f"… Looking at {count(len(kinds['new']), 'new kind')} of message", below)
        elif notes:
            self._verdict("warn", "No known problem, but logpack cannot see everything", below)
        elif recent:
            last = max(recent, key=lambda r: r.last_wall)
            self._verdict("warn", f"△ No problem right now. The last one: {last.name}, {age(now - last.last_wall)}", below)
        else:
            self._verdict("good", "✓ Nothing needs your attention", below)

    def _event_text(self, e: dict) -> Text:
        icon, _, colour, _ = KIND["problem" if e["action"] == "alert" else "watch"]
        return Text.assemble((f"{clock(e['ts']) or '':<9}", "dim"), (f"{icon} ", f"bold {colour}"), (e["name"], "bold"),
                             (" is back" if e["kind"] == "back" else "", "italic"), (f"  {', '.join(e['sources'][:3])}", "dim"),
                             no_wrap=True, overflow="ellipsis")

    # ---------------------------------------------------------- list
    def _count(self, r: Row) -> int:
        return r.sources.get(self.source, 0) if self.source else r.count

    def _matches(self, r: Row, view: int) -> bool:
        kind = r.kind(self.state["now"])
        return (view == 2 or (kind in ("problem", "over", "watch") if view == 0 else kind == "normal")) \
            and (not self.source or self.source in r.sources) \
            and (not self.search or self.search in f"{' '.join(r.templates)} {r.name or ''}".lower())

    def _visible(self) -> list[Row]:
        now = self.state["now"]
        severity = lambda r: SEVERITY[r.severity][3] if r.severity in SEVERITY else -1
        return sorted((r for r in self.rows if self._matches(r, self.view)),
                      key=lambda r: (KIND[r.kind(now)][3], -severity(r), -self._count(r)))

    def _refresh_table(self) -> None:
        if self.state is None or not self.columns:
            return
        table = self.widget("#table", DataTable)
        rows = self._visible()
        cells = {r.cid: self._cells(r) for r in rows}
        order = [r.cid for r in rows]
        if order != self.order:  # membership or ranking changed: rebuild, keep the selection
            self.order = order
            table.clear()
            for cid in order:
                table.add_row(*cells[cid], key=str(cid))
            if self._chosen and self.selected in order:
                table.move_cursor(row=order.index(self.selected), animate=False)
            elif order:
                self.selected = order[0]
        else:
            for cid in order:
                for (key, _, _), value in zip(self.columns, cells[cid]):
                    table.update_cell(str(cid), key, value)
        table.display = bool(rows)
        if rows and self.screen_stack[0].focused is None:  # hiding the table took the focus away
            self.screen_stack[0].set_focus(table)
        empty = self.widget("#empty", Static)
        empty.display = not rows
        if not rows:
            empty.update(self._why_empty())

        views = Text()
        for i, label in enumerate(VIEWS):
            n = sum(self._matches(r, i) for r in self.rows)
            views.append(f" {i + 1} {label} ({n}) ", style="bold reverse" if i == self.view else "dim")
            views.append(" ")
        for word, value in (("service", self.source), ("search", self.search)):
            if value:
                views.append(f"  only {word}: {value}", style=f"bold {YELLOW}")
        if self.source or self.search:
            views.append("  (esc shows all)", style="dim")
        elif self.state["hidden_rows"]:
            views.append(f"  {self.state['hidden_rows']} quieter kinds not listed", style="dim")
        self.widget("#views", Static).update(views)
        self._show_detail()

    def _why_empty(self) -> str:
        if self.source or self.search:
            return "Nothing matches. Press esc to show all again."
        if not self.state["metrics"]["lines"]:
            return "No log line has arrived yet."
        return ("Nothing here, and that is good.\n\nPress 3 to see everything logpack has read." if self.view == 0
                else "Nothing here yet. Press 3 to see everything.")

    def _cells(self, r: Row) -> list[Text]:
        kind = r.kind(self.state["now"])
        icon, word, colour, _ = KIND[kind]
        style = f"bold {colour}" if kind in ("problem", "watch", "over") else colour or "dim"
        names = sorted(r.sources, key=lambda n: -r.sources[n])
        n = self._count(r)
        cells = {"kind": Text(f"{icon} {word}", style=style),
                 "what": Text(r.name or r.templates[0][:300], style={"problem": "bold", "normal": "dim", "new": "italic"}.get(kind, ""),
                              no_wrap=True, overflow="ellipsis"),
                 "where": Text(names[0] + (f" +{len(names) - 1}" if len(names) > 1 else "") if names else "", style="dim",
                               no_wrap=True, overflow="ellipsis"),
                 "count": Text(f"{n:,}" if n < 1e6 else human(n), justify="right"),
                 "seen": Text(age(self.state["now"] - r.last_wall), style="dim")}
        return [cells[key] for key, _, _ in self.columns]

    def on_key(self, event) -> None:
        if event.key in ("up", "down", "pageup", "pagedown", "home", "end"):
            self._chosen = True

    def on_click(self, event) -> None:
        self._chosen = self._chosen or isinstance(event.widget, DataTable)

    def on_data_table_row_highlighted(self, event: DataTable.RowHighlighted) -> None:
        if event.cursor_row != self.widget("#table", DataTable).cursor_row:
            return  # stale event from a table rebuild; the cursor has already moved on
        if event.row_key and event.row_key.value is not None and int(event.row_key.value) in self.order:
            self.selected = int(event.row_key.value)
            self._show_detail()

    def _show_detail(self) -> None:
        row = next((r for r in self.rows if r.cid == self.selected and r.cid in self.order), None)
        detail = self.widget("#detail", Static)
        if row is None:
            detail.update(Text("Choose a row to see what it means.", style="dim"))
            return
        now, all_lines = self.state["now"], max(self.state["metrics"]["lines"], 1)
        kind = row.kind(now)
        icon, word, colour, _ = KIND[kind]
        share = row.count / all_lines
        text = Text.assemble((row.name or "Not judged yet", "bold"), "\n", (f"{icon} {word}", f"bold {colour}"),
                             (f"   severity {row.severity}" if row.severity else "", "dim"), "\n\n")
        text.append((row.reason or {"off": "No AI is connected.", "error": "Waiting for the AI to be reachable again."}.get(
            self.state["llm"]["state"], "The AI is about to look at it.")) + "\n\n")
        busiest = sorted(row.sources.items(), key=lambda kv: -kv[1])
        where = ", ".join(f"{name} ({n:,})" for name, n in busiest[:4]) + (f" and {len(busiest) - 4} more" if len(busiest) > 4 else "")
        facts = [("Happened", count(row.count, "time") + (f", {share:.0%} of all lines" if share >= 0.01 else "")),
                 ("Service", where),
                 ("First", clock(row.first_ts, day=True) or row.first_ts),
                 ("Last", f"{clock(row.last_ts, day=True) or row.last_ts} ({age(now - row.last_wall)})")]
        for label, value in facts:
            text.append(f"{label:<10}", style="dim")
            text.append(value + "\n")
        text.append("\nThe log lines look like this, <…> is the part that changes:\n", style="dim")
        text.append("\n".join(("• " if len(row.templates) > 1 else "") + t for t in row.templates[:5]))
        if len(row.templates) > 5:
            text.append(f"\nand {len(row.templates) - 5} more forms", style="dim")
        text.append("\n\nNot right? Press m.", style="dim italic")
        detail.update(text)

    # ---------------------------------------------------------- windows
    def _ai_text(self):
        s = self.state
        if s is None:
            return "Not connected yet."
        m, grid = Metrics(**s["metrics"]), Table.grid(padding=(0, 2))
        grid.add_column(style="dim", no_wrap=True)
        grid.add_column()
        state = {"off": ("not connected", YELLOW), "error": ("cannot be reached", RED), "limited": ("waiting", YELLOW),
                 "busy": ("working", GREEN), "ok": ("working", GREEN)}[s["llm"]["state"]]
        grid.add_row("Model", Text.assemble((s["model"] or "none", "bold"), "   ", (state[0], f"bold {state[1]}"),
                                            (f"   {s['llm']['detail']}" if s["llm"]["detail"] else "", "dim")))
        grid.add_row("Asked", f"{count(m.calls, 'time')} so far: once per new kind of message, not once per line. "
                              f"At most {s['budget']} times an hour." if s["model"] else "never")
        about = "about" if m.calibrated else "very roughly"
        saved = f": {ratio(m.token_reduction)} less" if m.prompt else ""
        grid.add_row("Text sent", f"{human(m.prompt)} tokens. All log lines would be {about} {human(m.raw_tokens)}{saved}.")
        if m.priced:
            grid.add_row("Cost", Text.assemble((f"${m.cost:.4f}", "bold"), f" so far. All log lines would be {about} ${m.cost_raw:.2f}."))
        else:
            grid.add_row("Cost", Text("unknown: set the model's prices with `logpack init` or in config.toml", style="dim"))
        grid.add_row("", "")
        grid.add_row("Prompt cache", s["caching"] or ("not tested yet" if s["model"] else ""))
        if m.calls:
            grid.add_row("", f"{m.hit_rate:.0%} of the text sent was read from the provider's cache, which is cheaper"
                             + (f"; {human(m.written)} tokens were stored in it." if m.written else "."))
            if not m.cached and "works" in s["caching"]:
                grid.add_row("", Text("It starts once the prompt is long enough for the provider (512 to 4,096 tokens); it grows as logpack learns.", style="dim"))
        if m.served_from_store:
            grid.add_row("Remembered", f"{count(m.served_from_store, 'verdict')} from earlier, no request needed")
        if self.calls:
            grid.add_row("", "")
            for i, c in enumerate(reversed(self.calls[-8:])):
                hit = c["cached"] / c["prompt"] if c["prompt"] else 0
                grid.add_row("Latest requests" if i == 0 else "", f"#{c['n']}  {c['batch']} new kinds, {c['prompt']:,} tokens, {hit:.0%} from cache, {c['secs']:.1f}s")
        return grid

    def _inputs_text(self):
        s = self.state
        if s is None:
            return "Not connected yet."
        table = Table(box=None, padding=(0, 3, 0, 0), header_style="dim")
        for name in ("SERVICE", "LINES", "LAST LINE"):
            table.add_column(name, justify="right" if name == "LINES" else "left")
        for name, n in s["sources"].items():
            quiet = s["now"] - s["heard"].get(name, 0)
            table.add_row(Text(name, style="bold"), f"{n:,}",
                          Text(age(quiet) + ("   silent, is it still running?" if quiet > SILENT_SECONDS else ""),
                               style=YELLOW if quiet > SILENT_SECONDS else ""))
        if not s["sources"]:
            table.add_row(Text("nothing yet", style="dim"), "", "")
        grid = Table.grid()
        grid.add_row(table)
        if s["connectors"]:
            mine = Table(box=None, padding=(0, 3, 0, 0), header_style="dim")
            for name in ("YOUR CONNECTORS", "STATE"):
                mine.add_column(name)
            for c in s["connectors"]:
                word, colour = {"ok": ("working", GREEN), "error": ("failing", RED), "starting": ("no line yet", YELLOW)}[c["state"]]
                mine.add_row(Text(c["name"], style="bold"), Text.assemble((word, f"bold {colour}"), f"  {c['detail']}"))
            grid.add_row("")
            grid.add_row(mine)
        grid.add_row(Text(
            "\nTo add more, restart the server with for example\n"
            "  logpack serve --file \"/var/log/nginx/*.log\"      a file\n"
            "  logpack serve --docker api                       a container\n"
            "  logpack serve --command \"k8s=kubectl logs -f deploy/api\"\n"
            "  logpack connector new my-system                  anything else, in Python\n"
            "or keep them for good with `logpack init`.", style="dim"))
        return grid

    # ---------------------------------------------------------- actions
    def action_help(self) -> None:
        self.push_screen(Window("Help", lambda: HELP))

    def action_ai(self) -> None:
        self.push_screen(Window("The AI, and what it costs", self._ai_text))

    def action_inputs(self) -> None:
        self.push_screen(Window("Where the logs come from", self._inputs_text))

    def action_mark(self) -> None:
        row = next((r for r in self.rows if r.cid == self.selected and r.cid in self.order), None)
        if row is None:
            self.notify("choose a row first", timeout=2)
            return
        self.push_screen(MarkWindow(row), lambda action: self._send_mark(row, action) if action else None)

    @work(thread=True, group="mark")
    def _send_mark(self, row: Row, action: str) -> None:
        try:
            for cid in row.cids:
                self.feed.mark(cid, action)
            word = {"alert": "a problem", "watch": "something to watch", "ignore": "normal"}[action]
            self._to_ui(lambda: self.notify(f"{(row.name or 'This').strip()} is now {word}", timeout=3))
        except ServerError as e:
            message = str(e)
            self._to_ui(lambda: self.notify(message, severity="error"))

    def action_view(self, index: int) -> None:
        self.view = index
        self._refresh_table()

    def action_cycle_view(self) -> None:
        self.action_view((self.view + 1) % len(VIEWS))

    def action_pause(self) -> None:
        self.paused = not self.paused
        if self.replay:
            (self.replay.paused.set if self.paused else self.replay.paused.clear)()
        if self.state:
            self._update_status(self.state)

    def action_cycle_source(self) -> None:
        names = ["", *(self.state["sources"] if self.state else ())]
        self.source = names[(names.index(self.source) + 1) % len(names)] if self.source in names else ""
        self._refresh_table()

    def action_search(self) -> None:
        box = self.widget("#search", Input)
        box.add_class("visible")
        box.focus()

    def action_clear(self) -> None:
        box = self.widget("#search", Input)
        box.value = self.source = ""
        box.remove_class("visible")
        self.widget("#table", DataTable).focus()
        self._refresh_table()

    def on_input_changed(self, event: Input.Changed) -> None:
        self.search = event.value.strip().lower()
        self._refresh_table()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        self.widget("#table", DataTable).focus()

    def action_speed(self, factor: float) -> None:
        rate = self.replay.rate
        rate = 250 if not rate and factor < 1 else rate * factor
        self.replay.rate = min(rate, 200_000)
        self.notify(f"speed: {f'{self.replay.rate:,.0f} lines/s' if self.replay.rate else 'max'}", timeout=1.5)

    def action_cycle_theme(self) -> None:
        i = DARK_THEMES.index(self.theme) if self.theme in DARK_THEMES else -1
        self.theme = DARK_THEMES[(i + 1) % len(DARK_THEMES)]
