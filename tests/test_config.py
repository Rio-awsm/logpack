import pytest

from logpack import cli, config


def test_round_trip_and_env_wins(tmp_path, monkeypatch):
    s = config.Settings()
    s.llm.base_url, s.llm.api_key, s.llm.model = "https://x/v1", 'we"ird\\key', "modèle"
    s.sources.files = ["C:\\logs\\a.log", "api=/var/log/*.log"]
    s.llm.price_input = 0.1
    path = config.save(s)
    back = config.load()
    assert (back.llm, back.server, back.sources) == (s.llm, s.server, s.sources)
    monkeypatch.setenv("LOGPACK_MODEL", "other")
    monkeypatch.setenv("LOGPACK_FILES", "a.log, b.log")
    monkeypatch.setenv("LOGPACK_PORT", "")
    s = config.load(path)
    assert s.llm.model == "other" and s.sources.files == ["a.log", "b.log"] and s.server.port == config.DEFAULT_PORT


@pytest.mark.parametrize("text, message", [
    ("[llm]\nmodle = 'x'", "unknown setting llm.modle"), ("[lm]\nx = 1", "unknown section"),
    ("oops", "not valid TOML"), ("[server]\nport = 'abc'", "port must be a int"),
])
def test_mistakes_are_explained(tmp_path, text, message):
    path = tmp_path / "config.toml"
    path.write_text(text)
    with pytest.raises(config.ConfigError, match=message):
        config.load(path)


def test_init_without_questions(endpoint, capsys):
    args = ["init", "--yes", "--base-url", endpoint.url, "--model", "fake-small", "--file", "web=/var/log/web/*.log"]
    assert cli.main(args) == 0
    s = config.load()
    assert s.llm.ready and s.sources.files == ["web=/var/log/web/*.log"]
    assert "classification works" in capsys.readouterr().out
    assert cli.main(["doctor"]) == 0


def test_init_saves_nothing_when_the_test_fails(endpoint, capsys):
    endpoint.key = "secret"
    assert cli.main(["init", "--yes", "--base-url", endpoint.url, "--model", "m", "--api-key", "nope"]) == 1
    assert not config.config_path().exists() and "check the API key" in capsys.readouterr().out


def test_wizard(endpoint, monkeypatch):
    from io import StringIO

    from rich.console import Console

    from logpack import onboard
    answers = iter([endpoint.url.removesuffix("/v1"), "", "small", "n", "fake-small", "", "y", "y", "k8s", "echo hello", "n", "n"])
    monkeypatch.setattr("rich.console.Console.input", lambda self, *a, **k: next(answers))
    monkeypatch.setattr(onboard.shutil, "which", lambda name: None)
    monkeypatch.setattr(onboard, "COMMON_LOGS", [])
    s, out = config.Settings(), StringIO()
    assert onboard.wizard(s, Console(file=out, width=200))
    assert s.llm.base_url == endpoint.url and s.llm.model == "fake-small", out.getvalue()
    assert [(c.name, c.command) for c in s.connectors] == [("k8s", "echo hello")]
    assert s.sources.syslog_port == config.DEFAULT_SYSLOG_PORT and s.sources.files == []


def test_analyze(endpoint, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LOGPACK_BASE_URL", endpoint.url)
    monkeypatch.setenv("LOGPACK_MODEL", "fake-small")
    log = tmp_path / "a.log"
    log.write_text("ERROR db refused\nINFO fine\n" * 5)
    assert cli.main(["analyze", str(log)]) == 0
    out = capsys.readouterr().out
    assert "10 -> 2" in out and "CRIT" in out
