import json
import sqlite3
import sys
import threading
import time
from pathlib import Path

import pytest
from conftest import wait_for

from logpack import cli, config, connectors
from logpack.config import ConfigError, ConnectorSettings
from logpack.connectors import ConnectorSource
from logpack.engine import Engine
from logpack.pipeline import Pipeline

EXAMPLES = Path(__file__).parent.parent / "examples" / "connectors"
PY = f'"{sys.executable}"'


class Running:
    def __init__(self, source):
        self.source, self.batches, self.stop = source, [], threading.Event()
        self.thread = threading.Thread(target=source.run, args=(self.submit, self.stop), daemon=True)
        self.thread.start()

    def submit(self, batch):
        self.batches.append(batch)
        return True

    @property
    def lines(self):
        return [line for b in self.batches for line in b.lines]

    def close(self):
        self.stop.set()
        self.thread.join(10)
        assert not self.thread.is_alive()
        return dict(b.position for b in self.batches if b.position)


@pytest.fixture
def run(monkeypatch):
    monkeypatch.setattr(connectors, "BACKOFF_FIRST", 0.05)
    monkeypatch.setattr(connectors, "FLUSH_SECONDS", 0.02)
    running = []

    def go(positions=None, every=0.02, **settings):
        running.append(Running(ConnectorSource(ConnectorSettings("mine", every=every, **settings), positions or {})))
        return running[-1]
    yield go
    for r in running:
        r.close()


def write(tmp_path, code):
    path = tmp_path / "conn.py"
    path.write_text("import logpack\n\ndef read(ctx):\n" + "".join(f"    {line}\n" for line in code.splitlines()), encoding="utf-8")
    return str(path)


def test_records_of_every_kind(run, tmp_path):
    r = run(python=write(tmp_path, '''if ctx.position: return
yield "plain ünïcode"
yield b"bytes"
yield {"level": "error", "msg": "boom"}
yield logpack.Record("two\\n  lines", source="web", time="2026-01-02T03:04:05Z", position=[1, "x"])
yield "after"'''))
    wait_for(lambda: len(r.lines) == 6)
    by_source = {b.source: b for b in r.batches}
    assert by_source["mine"].lines == ["plain ünïcode", "bytes", '{"level": "error", "msg": "boom"}', "after"]
    assert by_source["web"].lines == ["two", "  lines"] and by_source["web"].ts == ["2026-01-02T03:04:05Z"] * 2
    assert r.close()["connector:mine"]["position"] == [1, "x"]


def test_polls_again_and_continues_after_a_restart(run, tmp_path):
    path = write(tmp_path, '''start = ctx.position or 0
for i in range(start + 1, min(start + 3, int(ctx.options["last"]) + 1)):
    yield logpack.Record(f"n{i}", position=i)''')
    r = run(python=path, options={"last": 5})
    wait_for(lambda: len(r.lines) == 5)
    time.sleep(0.1)
    assert r.lines == ["n1", "n2", "n3", "n4", "n5"] and r.source.health["state"] == "ok"
    positions = json.loads(json.dumps(r.close()))  # as the database keeps it
    again = run(positions, python=path, options={"last": 7})
    wait_for(lambda: len(again.lines) == 2)
    assert again.lines == ["n6", "n7"]


def test_failure_is_reported_and_retried_without_losing_lines(run, tmp_path):
    flag = tmp_path / "fixed"
    r = run(python=write(tmp_path, f'''import pathlib
yield logpack.Record("before", position=1)
if not pathlib.Path(r"{flag}").exists(): raise RuntimeError("password expired")
yield "recovered"'''))
    health = wait_for(lambda: r.source.health["state"] == "error" and r.source.health)
    assert "RuntimeError: password expired (conn.py:6)" in health["detail"] and r.lines[0] == "before"
    flag.touch()
    wait_for(lambda: "recovered" in r.lines)
    wait_for(lambda: r.source.health["state"] == "ok")


def test_lines_are_not_held_back_by_a_blocking_connector(run, tmp_path):
    r = run(python=write(tmp_path, 'yield "now"\nctx.sleep(60)'))
    wait_for(lambda: r.lines == ["now"], 3)
    t0 = time.monotonic()
    r.close()
    assert time.monotonic() - t0 < 2, "ctx.sleep ends when logpack stops"


@pytest.mark.parametrize("code, message", [
    ("return 'text'", "returned str"), ("yield 5", "not int"), ("yield logpack.Record('x', position=object())", "not JSON serializable"),
])
def test_wrong_use_is_explained(run, tmp_path, code, message):
    r = run(python=write(tmp_path, code))
    wait_for(lambda: message in r.source.health["detail"])


@pytest.mark.parametrize("content, spec, message", [
    (None, "missing.py", "no connector file"), ("def other(ctx): pass", "x.py", "no function read"),
    ("import nothing_like_this", "x.py", r"cannot be loaded: ModuleNotFoundError.*x.py:1"), ("def read(:", "x.py", "SyntaxError"),
    ("raise SystemExit(3)", "x.py", "SystemExit"), (None, "json:nope", "no function nope"),
])
def test_loading_mistakes_are_explained(tmp_path, monkeypatch, content, spec, message):
    monkeypatch.chdir(tmp_path)
    if content:
        Path("x.py").write_text(content)
    with pytest.raises(ConfigError, match=message):
        ConnectorSource(ConnectorSettings("c", python=spec), {})


def test_function_by_name_and_module(tmp_path):
    path = tmp_path / "x.py"
    path.write_text("def tail(ctx): yield 'x'\nread = None")
    assert connectors.load_reader(f"{path}:tail").__name__ == "tail"
    assert connectors.load_reader("json:dumps") is json.dumps


def test_command(run, monkeypatch):
    monkeypatch.setenv("LOGPACK_API_KEY", "sk-secret")
    code = "import os,sys;print('ERROR one');print(os.environ['LOGPACK_SINCE'][:2], os.environ['LOGPACK_OPT_MY_ID'], os.environ.get('LOGPACK_API_KEY'))"
    r = run(command=f'{PY} -c "{code}"', every=60, options={"my-id": 7})
    wait_for(lambda: len(r.lines) == 2)
    assert r.lines == ["ERROR one", "20 7 None"]
    assert r.close()["connector:mine"]["since"].startswith("20")


def test_failing_command_says_why(run):
    code = "import sys;print('x');sys.exit('no such cluster')"
    r = run(command=f'{PY} -c "{code}"', every=60)
    health = wait_for(lambda: r.source.health["state"] == "error" and r.source.health)
    assert "status 1" in health["detail"] and "no such cluster" in health["detail"] and "x" in r.lines


def test_command_ends_with_logpack(run, tmp_path):
    beat = tmp_path / "beat"
    script = tmp_path / "beat.py"
    script.write_text(f"import time\nprint('up', flush=True)\nwhile True:\n    open(r'{beat}', 'a').write('.')\n    time.sleep(0.05)\n")
    r = run(command=f'{PY} "{script}"')
    wait_for(lambda: r.lines == ["up"] and beat.exists())
    r.close()
    time.sleep(0.3)
    size = beat.stat().st_size
    time.sleep(0.4)
    assert beat.stat().st_size == size, "the program is still running"


def test_in_the_engine_with_restart(tmp_path):
    db = sqlite3.connect(tmp_path / "app.db")
    db.execute("CREATE TABLE logs (id INTEGER PRIMARY KEY, time TEXT, level TEXT, message TEXT)")

    def add(n):
        with db:
            db.executemany("INSERT INTO logs (time, level, message) VALUES ('2026-01-01T00:00:00Z', 'ERROR', ?)", [("disk is full",)] * n)

    def session(lines):
        p = Pipeline(tmp_path / "data")
        c = ConnectorSettings("db", python=str(EXAMPLES / "database_table.py"), every=0.05, options={"file": (tmp_path / "app.db").as_posix()})
        e = Engine(p, [ConnectorSource(c, p.offsets)]).start()
        state = wait_for(lambda: (s := e.state())["metrics"]["lines"] >= lines and s)
        e.stop()
        assert e.failed is None and state["connectors"][0]["state"] == "ok"
        return state

    add(3)
    assert session(3)["sources"] == {"logs": 3}
    add(2)
    state = session(5)
    assert state["metrics"]["lines"] == 5 and state["rows"][0]["count"] == 5, "nothing lost, nothing twice"
    db.close()


def test_config_round_trip(tmp_path, monkeypatch):
    s = config.Settings()
    s.connectors = [ConnectorSettings("a", python="C:\\x\\a.py:tail", options={"url": "http://x", "n": 3, "deep": {"k v": [1, "ü"]}, "on": True}),
                    ConnectorSettings("b", command='kubectl logs -f "deploy/api" | grep -v health', every=2.5)]
    config.save(s)
    assert config.load().connectors == s.connectors
    monkeypatch.setenv("LOGPACK_CONNECTORS", "/connectors/my poller.py, x=/c/y.py:go")
    assert [(c.name, c.python) for c in config.load().connectors[2:]] == [("my-poller", "/connectors/my poller.py"), ("x", "/c/y.py:go")]
    assert len(config.load(env=False).connectors) == 2


@pytest.mark.parametrize("text, message", [
    ("[connectors]\nname = 'x'", "two brackets"), ("[[connectors]]\npython = 'x'", "needs a name"),
    ("[[connectors]]\nname = 'x'", "either python or command"), ("[[connectors]]\nname = 'x'\npython = 'a'\ncommand = 'b'", "either"),
    ("[[connectors]]\nname = 'x'\npython = 'a'\nurl = 'b'", "connectors.options"),
    ("[[connectors]]\nname = 'x'\npython = 'a'\nevery = 'b'", "number of seconds"),
    ("[[connectors]]\nname = 'x'\npython = 'a'\n[[connectors]]\nname = 'x'\ncommand = 'a'", "two connectors"),
])
def test_config_mistakes(tmp_path, text, message):
    path = tmp_path / "c.toml"
    path.write_text(text)
    with pytest.raises(ConfigError, match=message):
        config.load(path)


def test_command_line(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LOGPACK_API_KEY", "sk-from-env")
    assert cli.main(["connector", "new", "shop"]) == 0
    assert cli.main(["connector", "test", "shop.py"]) == 0
    assert "INFO example message number 3" in capsys.readouterr().out
    assert cli.main(["connector", "add", "shop", "--python", "shop.py", "--option", "k=${MISSING}"]) == 2
    assert "MISSING is not set" in capsys.readouterr().err
    monkeypatch.setenv("PRESENT", "1")
    assert cli.main(["connector", "add", "shop", "--python", "shop.py", "--option", "k=${PRESENT}"]) == 0
    saved = config.config_path().read_text(encoding="utf-8")
    assert "${PRESENT}" in saved and "sk-from-env" not in saved, "secrets of the environment stay there"
    assert Path(config.load().connectors[0].python).is_absolute()
    assert cli.main(["connector", "test", "shop"]) == 0
    assert cli.main(["connector", "test", "--command", f'{PY} -c "import sys; sys.exit(4)"']) == 1
    assert cli.main(["connector", "remove", "shop"]) == 0 and not config.load().connectors
