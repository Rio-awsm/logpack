import pytest

from logpack.cluster import Clusterer, redact, split_header


@pytest.mark.parametrize("line, ts, msg", [
    ("2026/10/10 14:00:00 [error] 31#31: *7 connect() failed", "2026/10/10 14:00:00", "[error] 31#31: *7 connect() failed"),
    ('{"date": 1791640800.5, "log": "2026-10-10T09:00:00Z ERROR boom", "container_name": "/api", "stream": "stderr"}',
     "2026-10-10T09:00:00Z", "ERROR boom"),
    ('{"date": 1791640800.5, "log": "plain"}', "2026-10-10T14:00:00.500+00:00", "plain"),
    ("evil \x1b]0;title\x07 text\x00", None, "evil  ]0;title  text "),
])
def test_split_header(line, ts, msg):
    assert split_header(line) == (ts, msg)


@pytest.mark.parametrize("text, secret", [
    ("login password=hunter22 ok", "hunter22"), ('{"api_key": "abc123xyz"}', "abc123xyz"),
    ("Authorization: Bearer eyJhbGciOi.abc.def", "eyJhbGciOi"), ("connect postgres://app:s3cr3t@db/x", "s3cr3t"),
    ("GET /cb?access_token=zzz999&x=1", "zzz999"), ("auth_token: 'a b c'", "a b c"),
])
def test_secrets_are_redacted(text, secret):
    out = redact(text)
    assert secret not in out and "<SECRET>" in out


@pytest.mark.parametrize("text", ["Token refreshed for user 5", "used max_tokens=500", "basic auth is on", "password changed"])
def test_harmless_text_is_kept(text):
    assert redact(text) == text


def test_corrupt_state_starts_over(tmp_path):
    path = tmp_path / "state.bin"
    c = Clusterer(path)
    c.add("INFO hello world")
    c.save()
    assert len(Clusterer(path).clusters()) == 1
    path.write_bytes(b"garbage")
    c = Clusterer(path)
    assert c.lost_state and c.clusters() == [] and path.with_suffix(".corrupt").exists()
