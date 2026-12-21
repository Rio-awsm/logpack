"""The wire formats of common log shippers. Real shippers were run against these too; see README."""
import json

import cramjam
import pytest
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest

from logpack import ingest
from logpack.ingest import LokiPush, parse_body, parse_bulk, parse_loki, parse_otlp

DEEP = b"[" * 200_000


def lines(batches):
    return {b.source: list(zip(b.ts, b.lines)) for b in batches}


def test_loki_json():
    body = {"streams": [{"stream": {"job": "docker", "container": "web"}, "values": [["1791640800000000000", "a\nb"]]},
                        {"stream": {"filename": "/var/log/app.log"}, "values": [["0", "c", {"trace": "1"}]]}]}
    ts = "2026-10-10T14:00:00.000+00:00"
    assert lines(parse_loki(json.dumps(body).encode(), "application/json", 9999)) == {"web": [(ts, "a"), (ts, "b")], "app": [("", "c")]}


def test_loki_protobuf():
    push = LokiPush()
    stream = push.streams.add(labels=rb'{app="x", service_name="say \"hi\""}')
    entry = stream.entries.add(line="caf\u00e9".encode())
    entry.timestamp.seconds = 1791640800
    body = bytes(cramjam.snappy.compress_raw(push.SerializeToString()))
    assert [b.lines for b in parse_loki(body, ingest.PROTOBUF, 9999)] == [["caf\u00e9"]]
    with pytest.raises(ValueError):
        parse_loki(bytes(cramjam.snappy.compress_raw(b"\0" * 100_000)), ingest.PROTOBUF, 1000)  # decompression bomb


def test_otlp_json_and_protobuf():
    def attr(key, value):
        return {"key": key, "value": {"stringValue": value}}
    body = {"resourceLogs": [
        {"resource": {"attributes": [attr("service.name", "checkout")]}, "scopeLogs": [{"logRecords": [
            {"timeUnixNano": "1791640800000000000", "severityNumber": 17, "body": {"stringValue": "boom\n  at x"},
             "attributes": [attr("exception.type", "ValueError")]}]}]},
        {"resource": {"attributes": [attr("service.name", "unknown_service:python")]}, "scopeLogs": [{"logRecords": [
            {"body": {"stringValue": "plain"}, "attributes": [attr("log.file.name", "app.log")]}, {}]}]}]}
    want = {"checkout": [("2026-10-10T14:00:00.000+00:00", '{"level": "ERROR", "msg": "boom | at x ValueError"}')],
            "app.log": [("", "plain")]}
    raw = json.dumps(body).encode()
    assert lines(parse_otlp(raw, "application/json")) == want
    message = ingest._read_message(ExportLogsServiceRequest, raw, "application/json")
    assert lines(parse_otlp(message.SerializeToString(), ingest.PROTOBUF)) == want


def test_bulk():
    body = "\n".join(json.dumps(x) for x in (
        {"create": {"_index": "logs"}}, {"@timestamp": "T1", "message": "hi", "log": {"level": "warn"}, "container": {"name": "web"}, "agent": {}},
        {"index": {}}, {"event": "no message", "log.file.path": "/var/log/app.log"},
        {"delete": {"_id": "1"}}, {"update": {"_id": "2"}}, {"doc": {"message": "u"}}))
    batches, items = parse_bulk(body)
    assert {b.source: json.loads(b.lines[0]) for b in batches} == {
        "web": {"@timestamp": "T1", "level": "warn", "message": "hi"},
        "app": {"event": "no message", "log.file.path": "/var/log/app.log"}, "elastic": {"message": "u"}}
    assert [next(iter(i.items()))[0] for i in items] == ["create", "index", "delete", "update"]
    assert [next(iter(i.values()))["status"] for i in items] == [201, 201, 200, 200]


@pytest.mark.parametrize("call", [
    lambda: parse_loki(b"{}", "application/json", 99), lambda: parse_loki(b"[]", "application/json", 99),
    lambda: parse_loki(DEEP, "application/json", 99), lambda: parse_loki(b"not snappy", "application/x-protobuf", 99),
    lambda: parse_otlp(b"{", "application/json"), lambda: parse_otlp(DEEP, "application/json"),
    lambda: parse_otlp(b"\xff\xff\xff", "application/x-protobuf"),
    lambda: parse_bulk("not json"), lambda: parse_bulk('{"message": "a", "b": 1}'), lambda: parse_bulk('{"drop": {}}'),
    lambda: parse_bulk(DEEP.decode()),
])
def test_garbage_is_refused_cleanly(call):
    with pytest.raises(ValueError):
        call()


def test_deeply_nested_plain_ingest_is_kept_as_text():
    text = '{"a":' * 100_000
    assert [len(b.lines) for b in parse_body(text, "")] == [1]
