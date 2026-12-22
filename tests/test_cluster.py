import pytest

from logpack.cluster import HTTP_CLASS, Clusterer, is_urgent, moment, redact, split_header
from logpack.prompt import PREAMBLE


@pytest.mark.parametrize("line, ts, msg", [
    ("2026/10/10 14:00:00 [error] 31#31: *7 connect() failed", "2026/10/10 14:00:00", "[error] 31#31: *7 connect() failed"),
    ('{"date": 1791640800.5, "log": "2026-10-10T09:00:00Z ERROR boom", "container_name": "/api", "stream": "stderr"}',
     "2026-10-10T09:00:00Z", "ERROR boom"),
    ('{"date":1791640800.5,"time":"2026-10-10T14:00:00.4Z","stream":"stderr","logtag":"F","file":"/x.log","log":"ERROR boom"}',
     "2026-10-10T14:00:00.4Z", "ERROR boom"),
    ('{"file":"/x.log","host":"6bacc3f9a511","message":"INFO up","source_type":"file"}', None, "INFO up"),
    ('{"date": 1791640800.5, "log": "plain"}', "2026-10-10T14:00:00.500+00:00", "plain"),
    # what popular services and tools print
    ("2026-10-10 14:00:00.123 UTC [57] ERROR:  relation \"t\" does not exist", "2026-10-10 14:00:00.123 UTC [57]", "ERROR:  relation \"t\" does not exist"),
    ("1:M 10 Oct 2026 14:00:00.123 # Out of memory", "1:M 10 Oct 2026 14:00:00.123 #", "WARN Out of memory"),
    ("[2026-10-10 14:00:00,123: ERROR/MainProcess] Task failed", "[2026-10-10 14:00:00,123: ERROR/MainProcess]", "ERROR Task failed"),
    ("E1010 14:00:00.123456       1 reflector.go:150] watch failed", "E1010 14:00:00.123456       1", "ERROR reflector.go:150] watch failed"),
    ("2026-10-10T14:00:00.1Z stderr F 2026-10-10T13:59:59Z ERROR boom", "2026-10-10T13:59:59Z", "ERROR boom"),
    ("web-1  | 2026-10-10T14:00:00Z INFO up", "2026-10-10T14:00:00Z", "INFO up"),
    ('time="2026-10-10T14:00:00Z" level=warning msg="disk is \\"low\\"" free=3', "2026-10-10T14:00:00Z", 'WARNING disk is "low" free=3'),
    ('{"t":{"$date":"2026-10-10T14:00:00Z"},"s":"E","c":"NETWORK","msg":"refused"}', "2026-10-10T14:00:00Z", "ERROR refused c=NETWORK"),
    ('{"level":50,"time":1791640800000,"pid":7,"hostname":"h","msg":"boom"}', "2026-10-10T14:00:00.000+00:00", "ERROR boom"),
    ('{"level":"info","ts":1791640800.5,"msg":"handled","status":502}', "2026-10-10T14:00:00.500+00:00", "HTTP_SERVER_ERROR INFO handled status=502"),
    ("[Sat Oct 10 14:00:00.123456 2026] [core:error] [pid 9] boom", "[Sat Oct 10 14:00:00.123456 2026]", "[core:error] [pid 9] boom"),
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


@pytest.mark.parametrize("template, want", [
    ("ERROR [db] refused", True), ("[core:error] [pid <NUM>] x", True), ("HTTP_SERVER_ERROR INFO x", True), ("FATAL: no", True),
    ("Traceback (most recent call last):", True), ("java.io.IOException: gone", True), ("ValueError: <*>", True),
    ("INFO [web] no error found", False), ("WARN disk", False), ("HTTP_OK GET", False),
])
def test_is_urgent(template, want):
    assert is_urgent(template) == want


def test_structured_access_log_is_one_pattern_per_status_class():
    c = Clusterer()
    for i in range(300):
        c.add('{"level":"info","ts":1791640800.%d,"logger":"http.log.access","msg":"handled request","request":{"remote_ip":"10.0.0.%d",'
              '"method":"GET","uri":"/p/%d","headers":{"Cookie":["a b %d"]}},"duration":%s,"size":%d,"status":%d,'
              '"resp_headers":{"Date":["Mon, 21 Dec 2026"]}}' % (i, i % 9, i, i, i * 1.7e-6 + 1e-6 * (i % 2), i, 200 if i % 3 else 502))
    assert sorted(cl.get_template().split(" ")[0] for cl in c.clusters()) == ["HTTP_OK", "HTTP_SERVER_ERROR"]
    assert "request.method=GET" in c.clusters()[0].get_template() and "Cookie" not in c.clusters()[0].get_template()


def test_a_stack_trace_is_not_a_pattern_per_frame():
    c = Clusterer()
    for line in ["2026-10-10 14:00:00 ERROR [db] query failed", "java.sql.SQLException: timeout", "\tat com.shop.Db.query(Db.java:10)",
                 "    at com.shop.Api.get(Api.java:20)", "2026-10-10T14:00:00Z stderr F   indented by the app",
                 "Caused by: java.net.ConnectException: refused", "  ERROR indented but a message of its own"]:
        c.add(line)
    assert [k.get_template() for k in c.clusters()] == [
        "ERROR [db] query failed", "java.sql.SQLException: timeout", "Caused by: java.net.ConnectException: refused",
        "ERROR indented but a message of its own"]


@pytest.mark.parametrize("text, want", [
    ("took 1m30.5s", "took <DUR>"), ("took 330.146\u00b5s", "took <DUR>"), ("took 1.7e-06", "took <FLOAT>"),
    ("id 1797894440151", "id <NUM>"), ("sha 26b251a451ce941d", "sha <HEX>"),
])
def test_masks(text, want):
    assert Clusterer().add(text)["template_mined"] == want


def test_a_hostile_line_is_only_a_line():
    c = Clusterer()
    assert c.add('{"a":' * 100_000) and c.add("=" * 100_000 + "level=")


def test_corrupt_state_starts_over(tmp_path):
    path = tmp_path / "state.bin"
    c = Clusterer(path)
    c.add("INFO hello world")
    c.save()
    assert len(Clusterer(path).clusters()) == 1
    path.write_bytes(b"garbage")
    c = Clusterer(path)
    assert c.lost_state and c.clusters() == [] and path.with_suffix(".corrupt").exists()


def test_the_prompt_explains_every_word_logpack_invents():
    assert all(word in PREAMBLE for word in HTTP_CLASS.values())


@pytest.mark.parametrize("ts", [
    "2026-10-10T14:00:00.123456789Z", "2026-10-10 14:00:00.123 UTC [57]", "[2026-10-10 19:30:00 +0530]", "2026-10-10T16:00:00+02:00 stderr F",
    "10/Oct/2026:14:00:00 +0000", "2026-10-10 14:00:00,5 GMT"])
def test_moment_with_a_time_zone(ts):
    assert int(moment(ts).timestamp()) == 1791640800


@pytest.mark.parametrize("ts", [None, "", "2026-10-10 14:00:00", "14:00:00Z", "2026-13-40T14:00:00Z", "Oct 10 14:00:00 host", "10/Oct/2026:14:00:00"])
def test_moment_unknown(ts):
    assert moment(ts) is None
