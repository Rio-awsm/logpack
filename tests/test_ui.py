import asyncio
from pathlib import Path

import pytest
from textual.widgets import DataTable, Static

from logpack import llm
from logpack.client import ServerError
from logpack.engine import Engine
from logpack.pipeline import Pipeline
from logpack.sources import Batch, ReplaySource
from logpack.ui import FILTERS, LogpackApp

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
        engine = Engine(Pipeline(client=llm.Client(endpoint.settings())), [replay]).start()
        app = LogpackApp(engine, "replay", replay=replay)
        async with app.run_test(size=(180, 50)) as pilot:
            await until(pilot, lambda: app.state and app.state["status"] == "done")
            assert app.state["metrics"]["lines"] == 3000 and "pending" not in app.state["severities"]
            table = app.query_one("#table", DataTable)
            everything = table.row_count
            assert everything == len(app.state["rows"]) and "DONE" in text(app, "#status")
            await pilot.press("f", "f")
            assert FILTERS[app.filter_idx] == "alert only" and 0 < table.row_count < everything
            await pilot.press("f", "f", "slash", *"declined", "enter")
            assert table.row_count == 1
            await pilot.press("escape", "s", "t", "plus", "p", "p")
            assert app.source == "payments_app"
        engine.stop()
        assert engine.failed is None
    asyncio.run(go())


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
            await until(pilot, lambda: "DISCONNECTED" in text(app, "#status"))
            for name in ("first", "second"):
                feed.engine = Engine(Pipeline(), []).start()
                feed.engine.submit(Batch(name, ["ERROR boom"]))
                await until(pilot, lambda: app.state and name in app.state["sources"])
                assert "LIVE" in text(app, "#status") and name in text(app, "#brand-sub")
                assert "no LLM configured" in text(app, "#brand-llm")
                feed.engine.stop()
                feed.engine = None
                await until(pilot, lambda: "DISCONNECTED" in text(app, "#status"))
    asyncio.run(go())


@pytest.mark.parametrize("size", [(80, 24), (220, 60)])
def test_odd_log_text_is_shown_literally(size):
    async def go():
        engine = Engine(Pipeline(), []).start()
        engine.submit(Batch("[red]src[/]", ["[bold]not markup[/] [/oops] ünïcode 日本", "x" * 5000]))
        app = LogpackApp(engine, "local")
        async with app.run_test(size=size) as pilot:
            await until(pilot, lambda: app.state and len(app.rows) == 2)
            await pilot.press("down", "up")
            assert "[bold]not markup[/]" in app.rows[0].template + app.rows[1].template
        engine.stop()
    asyncio.run(go())
