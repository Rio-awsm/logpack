import asyncio
from pathlib import Path

import pytest
from textual.widgets import DataTable, Static

from logpack import llm
from logpack.client import ServerError
from logpack.engine import Engine
from logpack.pipeline import Pipeline
from logpack.sources import Batch, ReplaySource
from logpack.ui import LogpackApp, Row

EXAMPLE = Path(__file__).parent.parent / "examples" / "payments_app.log"


async def until(pilot, condition, timeout=30):
    async with asyncio.timeout(timeout):
        while not condition():
            await pilot.pause(0.05)


def text(app, selector):
    return str(app.query_one(selector, Static).render())


def test_replay_to_the_end(endpoint):
    async def go():
        replay = ReplaySource(str(EXAMPLE))
        engine = Engine(Pipeline(client=llm.Client(endpoint.settings(price_input=1, price_output=2))), [replay]).start()
        app = LogpackApp(engine, "replay", replay=replay)
        async with app.run_test(size=(180, 50)) as pilot:
            await until(pilot, lambda: app.state and app.state["status"] == "done")
            assert app.state["metrics"]["lines"] == 3000 and "pending" not in app.state["severities"]
            table = app.query_one("#table", DataTable)
            assert "file finished" in text(app, "#status") and "right now: Pattern" in text(app, "#verdict")
            problems = table.row_count
            assert 0 < problems < len(app.rows) and {r.kind(app.state["now"]) for r in app._visible()} == {"problem"}
            await pilot.press("2")
            assert {r.kind(app.state["now"]) for r in app._visible()} == {"normal"}
            await pilot.press("3")
            assert table.row_count == len(app.rows) == problems + len([r for r in app.rows if r.action == "ignore"])
            await pilot.press("slash", *"declined", "enter")
            assert table.row_count == 1 and "declined" in text(app, "#detail")
            await pilot.press("escape", "s", "t", "plus", "p", "p")
            assert app.source == "payments_app" and table.row_count == len(app.rows)
            for key, words in (("a", ["fake-small", "from cache", "$"]), ("i", ["payments_app", "3,000"]), ("question_mark", ["EARLIER"])):
                await pilot.press(key)
                shown = await wait_text(pilot, app)
                assert all(w in shown for w in words), shown
                await pilot.press("escape")
            assert len(app.screen_stack) == 1
        engine.stop()
        assert engine.failed is None
    asyncio.run(go())


async def wait_text(pilot, app):
    from io import StringIO

    from rich.console import Console
    await until(pilot, lambda: len(app.screen_stack) == 2 and app.screen.query("#window-text"))
    out = StringIO()
    content = app.screen.content()
    Console(file=out, width=150).print(content)
    return out.getvalue()


def test_mark_a_problem_as_normal(endpoint):
    async def go():
        engine = Engine(Pipeline(client=llm.Client(endpoint.settings())), []).start()
        engine.submit(Batch("db", ["ERROR refused", "INFO fine"]))
        app = LogpackApp(engine, "local")
        async with app.run_test(size=(100, 30)) as pilot:
            await until(pilot, lambda: app.state and "1 problem right now" in text(app, "#verdict"))
            engine.submit(Batch("db", ["INFO fine"]))
            await pilot.press("a")
            await until(pilot, lambda: app.state["metrics"]["lines"] == 3)  # goes on behind the window
            await pilot.press("escape", "m", "escape", "m", "n")
            await until(pilot, lambda: "Nothing needs your attention" in text(app, "#verdict"))
            assert "that is good" in text(app, "#empty") and app.query_one("#empty").display
            await pilot.press("m")  # nothing chosen: only a notice
            assert len(app.screen_stack) == 1
        engine.stop()
    asyncio.run(go())


def pattern(cid, name, action="alert", **kw):
    return {"cid": cid, "count": 1, "template": f"t{cid}", "name": name, "severity": "high", "action": action, "reason": "r",
            "first_ts": "10:00:00", "last_ts": "11:00:00", "last_wall": 1000.0, "sources": {"api": 1}, **kw}


def test_patterns_with_one_name_are_one_row():
    rows = Row.group([pattern(1, "5xx", count=2, severity="critical", reason="worst"), pattern(2, "5xx", count=9, last_wall=2000.0, last_ts="12:00:00",
                                                                                            sources={"api": 4, "web": 5}),
                      pattern(3, "5xx", action="watch"), pattern(4, None, action=None), pattern(5, None, action=None)])
    assert [r.cids for r in rows] == [(1, 2), (3,), (4,), (5,)]
    r = rows[0]
    assert (r.count, r.sources, r.templates, r.severity, r.reason) == (11, {"api": 5, "web": 5}, ("t2", "t1"), "critical", "worst")
    assert (r.first_ts, r.last_ts) == ("10:00:00", "12:00:00")
    assert r.kind(2100) == "problem" and r.kind(2000 + 3600) == "over" and rows[2].kind(0) == "new"


def test_attached_dashboard_survives_a_server_restart():
    class Feed:
        engine = None

        def state(self, since=0):
            if self.engine is None:
                raise ServerError("cannot reach the server")
            return self.engine.state(since)

    async def go():
        feed = Feed()
        app = LogpackApp(feed, "http://somewhere")
        async with app.run_test(size=(140, 40)) as pilot:
            await until(pilot, lambda: "disconnected" in text(app, "#status"))
            for name in ("first", "second"):
                feed.engine = Engine(Pipeline(), []).start()
                feed.engine.submit(Batch(name, ["ERROR boom"]))
                await until(pilot, lambda: app.state and name in app.state["sources"] and "live" in text(app, "#status"))
                assert "No AI is connected" in text(app, "#verdict") and "without judging" in text(app, "#verdict")
                feed.engine.stop()
                feed.engine = None
                await until(pilot, lambda: "No connection" in text(app, "#verdict"))
    asyncio.run(go())


def test_failing_connector_and_silence_are_visible(tmp_path):
    from logpack.config import ConnectorSettings
    from logpack.connectors import ConnectorSource
    (tmp_path / "c.py").write_text("def read(ctx):\n    raise OSError('host is down')")

    async def go():
        engine = Engine(Pipeline(), [ConnectorSource(ConnectorSettings("shop", python=str(tmp_path / "c.py")), {})]).start()
        app = LogpackApp(engine, "local")
        async with app.run_test(size=(140, 40)) as pilot:
            await until(pilot, lambda: "Connector shop is failing: OSError: host is down" in text(app, "#verdict"))
            engine.submit(Batch("old", ["x"]))
            await until(pilot, lambda: "old" in app.state["heard"])
            engine._heard["old"] -= 3600
            await until(pilot, lambda: app.state["now"] - app.state["heard"]["old"] > 3000)
            await pilot.press("i")
            shown = await wait_text(pilot, app)
            assert "silent" in shown and "failing" in shown
        engine.stop()
    asyncio.run(go())


@pytest.mark.parametrize("size", [(80, 24), (220, 60)])
def test_odd_log_text_is_shown_literally(size):
    async def go():
        engine = Engine(Pipeline(), []).start()
        engine.submit(Batch("[red]src[/]", ["[bold]not markup[/] [/oops] ünïcode 日本", "x" * 5000]))
        app = LogpackApp(engine, "local")
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: app.state and len(app.rows) == 2)
            await pilot.press("3", "down", "up")
            assert "[bold]not markup[/]" in app.rows[0].templates[0] + app.rows[1].templates[0]
        engine.stop()
    asyncio.run(go())


def test_the_timeline_is_in_time_order_and_names_are_readable(endpoint):
    async def go():
        engine = Engine(Pipeline(client=llm.Client(endpoint.settings())), []).start()
        app = LogpackApp(engine, "local")
        async with app.run_test(size=(120, 34)) as pilot:
            engine.submit(Batch("api", ["2026-10-10T14:00:09Z ERROR queue is full"]))
            await until(pilot, lambda: len(app.events) == 1)
            engine.submit(Batch("api", ["2026-10-10T14:00:01Z ERROR disk gone away"]))  # older, but judged later
            await until(pilot, lambda: len(app.events) == 2)
            assert [e["ts"][17:19] for e in app.events] == ["09", "01"]
            table = app.query_one("#table", DataTable)
            assert sum(c.get_render_width(table) for c in table.columns.values()) <= table.content_size.width, "no column is cut off"
            assert dict((k, w) for k, _, w in app.columns)["what"] >= 28
        engine.stop()
    asyncio.run(go())
