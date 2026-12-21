import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest
from conftest import wait_for

from logpack import sources
from logpack.sources import Batch, DockerSource, FileSource, SyslogSource, parse_journal, parse_syslog, source_name, split_frames


class Running:
    """A source running in a thread, with everything it submitted."""

    def __init__(self, source):
        self.source, self.batches, self.stop = source, [], threading.Event()
        self.thread = threading.Thread(target=source.run, args=(self.submit, self.stop), daemon=True)
        self.thread.start()

    def submit(self, batch: Batch) -> bool:
        self.batches.append(batch)
        return True

    @property
    def lines(self):
        return [line for b in self.batches for line in b.lines]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.thread.join(5)
        assert not self.thread.is_alive()


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(sources, "RESCAN_SECONDS", 0.1)


def append(path, text):
    with open(path, "ab") as f:
        f.write(text.encode())


def test_follow_partial_lines_new_files_and_resume(tmp_path):
    a = tmp_path / "a.log"
    append(a, "one\r\ntw")
    offsets = {}
    with Running(FileSource([f"web={tmp_path}/*.log"], offsets)) as r:
        wait_for(lambda: r.lines == ["one\r"])
        append(a, "o\n")
        wait_for(lambda: r.lines == ["one\r", "two"])
        append(tmp_path / "b.log", "new file\n")
        wait_for(lambda: "new file" in r.lines)
        assert {b.source for b in r.batches} == {"web"}
        offsets = {b.position[0]: b.position[1] for b in r.batches}
    append(a, "three\n")
    with Running(FileSource([str(a)], offsets)) as r:
        wait_for(lambda: r.lines == ["three"])
        assert r.batches[0].source == "a"


def test_rotation_by_rename_loses_nothing(tmp_path):
    log = tmp_path / "app.log"
    append(log, "1\n")
    with Running(FileSource([str(log)], {})) as r:
        wait_for(lambda: r.lines == ["1"])
        append(log, "2\n")
        os.replace(log, tmp_path / "app.log.1")  # fails on Windows if the follower holds the file exclusively
        append(log, "3\n")
        wait_for(lambda: r.lines == ["1", "2", "3"])


def test_rotation_by_truncation(tmp_path):
    log = tmp_path / "app.log"
    append(log, "a long first line\n")
    with Running(FileSource([str(log)], {})) as r:
        wait_for(lambda: len(r.lines) == 1)
        log.write_bytes(b"")
        time.sleep(0.6)
        append(log, "short\n")
        wait_for(lambda: r.lines[-1] == "short")


def test_backfill_limit_starts_on_a_whole_line(tmp_path):
    log = tmp_path / "big.log"
    append(log, "".join(f"line {i:05d}\n" for i in range(1000)))
    with Running(FileSource([str(log)], {}, backfill_mb=0.0001)) as r:
        wait_for(lambda: r.lines)
        assert r.lines[-1] == "line 00999" and len(r.lines) < 10 and all(len(line) == 10 for line in r.lines)


def test_giant_line_is_cut_not_buffered(tmp_path, monkeypatch):
    monkeypatch.setattr(sources, "CHUNK", 100)
    log = tmp_path / "x.log"
    append(log, "y" * 1050 + "\nafter\n")
    with Running(FileSource([str(log)], {})) as r:
        wait_for(lambda: "after" in r.lines)
        assert r.lines == ["y" * 100, "after"]


@pytest.mark.parametrize("packet, want", [
    ("<190>Oct 10 14:00:01 web-01 nginx: 10.0.0.1 - - \"GET / HTTP/1.1\" 200 5 ", ("nginx", "Oct 10 14:00:01", '10.0.0.1 - - "GET / HTTP/1.1" 200 5 ')),
    ("<30>Oct  9 14:00:01 api[123]: started: ok", ("api", "Oct  9 14:00:01", "started: ok")),
    ("<34>1 2026-10-10T22:14:15.003Z host su - ID47 [x@1 a=\"b\"] failed for root", ("su", "2026-10-10T22:14:15.003Z", "failed for root")),
    ("<34>1 - - - - - - hi", ("syslog", None, "hi")),
    ("just text", ("syslog", None, "just text")),
])
def test_parse_syslog(packet, want):
    assert parse_syslog(packet) == want


def test_syslog_over_udp():
    source = SyslogSource("127.0.0.1", 0)
    port = source.port
    with Running(source) as r, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        for i in range(50):
            s.sendto(f"<190>Oct 10 14:00:01 h nginx: line {i}".encode(), ("127.0.0.1", port))
        wait_for(lambda: len(r.lines) == 50)
        assert r.batches[0].source == "nginx" and r.batches[0].ts[0] == "Oct 10 14:00:01"


def test_syslog_over_tcp():
    with Running(SyslogSource("127.0.0.1", 0)) as r:
        with socket.create_connection(("127.0.0.1", r.source.port)) as s:
            s.sendall(b"<30>Oct 10 14:00:01 h api[1]: one\n<30>Oct 10 14:00")
            wait_for(lambda: r.lines == ["one"])
            s.sendall(b":02 h api[1]: two\n<30>Oct 10 14:00:03 h api[1]: unfinished")
        wait_for(lambda: r.lines == ["one", "two", "unfinished"])


def test_split_frames():
    assert split_frames(b"9 <30>a\nb:\n4 <1>x12 <30>par") == ([b"<30>a\nb:\n"[:9], b"<1>x"], b"12 <30>par")
    assert split_frames(b"<1>a\n<2>b") == ([b"<1>a"], b"<2>b")


def test_parse_journal():
    base = {"__REALTIME_TIMESTAMP": "1791640800000000", "__CURSOR": "c1"}
    def line(**kw):
        return parse_journal(json.dumps(base | kw).encode())
    ts = "2026-10-10T14:00:00.000+00:00"
    assert line(MESSAGE="up", PRIORITY="6", _SYSTEMD_UNIT="api.service", SYSLOG_IDENTIFIER="sh") == ("api", ts, "up", "c1", "api.service")
    assert line(MESSAGE="in", _SYSTEMD_UNIT="sshd@3-10.0.0.1:22.service")[0] == "sshd"
    assert line(MESSAGE="in", _SYSTEMD_UNIT="init.scope", SYSLOG_IDENTIFIER="systemd")[0] == "systemd"
    assert line(MESSAGE="", PRIORITY="4", _TRANSPORT="kernel", SYSLOG_IDENTIFIER="Exception")[::2] == ("kernel", "", "")
    assert line(MESSAGE=[104, 105, 255], SYSLOG_IDENTIFIER="x")[2] == "hi\ufffd"
    assert line(MESSAGE="a\nb", PRIORITY="3", SYSLOG_IDENTIFIER="x")[2] == '{"level": "ERROR", "msg": "a | b"}'
    assert line(MESSAGE=None) is None and parse_journal(b"garbage") is None


@pytest.mark.parametrize("path, want", [
    ("/var/log/containers/web-5d_shop_app-" + "a" * 64 + ".log", "shop/app"),
    ("/var/log/pods/shop_web-5d_0f3c/app/0.log", "shop/app"), ("/var/log/nginx/access.log", "access"),
])
def test_source_name(path, want):
    assert source_name(path) == want


def test_docker(tmp_path, monkeypatch):
    """Against a stand-in docker command: selection, stderr, timestamps and resuming."""
    script = tmp_path / "fake_docker.py"
    script.write_text(
        "import sys\n"
        "print('2026-10-10T09:00:01.000000000Z first'); sys.stdout.flush()\n"
        "print('2026-10-10T09:00:02.000000000Z second', file=sys.stderr); sys.stderr.flush()\n"
        "print('2026-10-10T09:00:01.900000000Z overlaps', file=sys.stderr); sys.stderr.flush()\n"
        "import time; time.sleep(30)\n")
    real_popen = subprocess.Popen
    commands = []
    monkeypatch.setattr(sources.shutil, "which", lambda name: name)
    monkeypatch.setattr(sources.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(cmd, 0, "aaa web-1\nbbb web-secret\nccc db\n", ""))
    monkeypatch.setattr(sources.subprocess, "Popen", lambda cmd, **k: (commands.append(cmd), real_popen([sys.executable, str(script), *cmd[1:]], **k))[1])
    with Running(DockerSource(["web-*", "!*secret"], {"docker:web-1": {"ts": "2026-10-10T09:00:01.000000000Z"}})) as r:
        wait_for(lambda: r.lines == ["second", "overlaps"])
        assert r.batches[-1].position == ("docker:web-1", {"ts": "2026-10-10T09:00:02.000000000Z"})
        assert r.batches[0].ts[0] == "2026-10-10T09:00:02.000000000Z"
    assert [c[-1] for c in commands] == ["web-1"] and "--since" in commands[0]
