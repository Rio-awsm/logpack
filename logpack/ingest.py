"""Wire formats of the log shippers people already run, turned into batches of lines per source.

    /ingest               plain text, JSON lines or a JSON array: curl, Fluent Bit, Vector, webhooks
    /loki/api/v1/push     Grafana Alloy, Promtail, Docker's Loki driver, any Loki client
    /v1/logs              OpenTelemetry: the Collector and every OTLP/HTTP SDK exporter
    /elasticsearch/_bulk  Filebeat, Logstash, Fluentd and other Elasticsearch outputs

Every function raises ValueError for a body it cannot read.
"""
import json
import re
from collections.abc import Iterable
from datetime import datetime, timezone

import cramjam
from google.protobuf import descriptor_pb2, descriptor_pool, json_format, message_factory
from google.protobuf.message import DecodeError, Message
from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest, ExportLogsServiceResponse

from logpack.sources import Batch, source_name

PROTOBUF = "application/x-protobuf"


def clean_source(name: str) -> str:
    return re.sub(r"[^\w./:@-]+", "_", name.strip().lstrip("/"))[:80]


def load_json(text: str | bytes):
    try:
        return json.loads(text)
    except RecursionError:
        raise ValueError("JSON is nested too deeply") from None


def group(lines: Iterable[tuple[str, str, str]]) -> list[Batch]:
    """(source, timestamp, text) rows -> one batch per source; a multi-line text becomes several lines."""
    batches: dict[str, Batch] = {}
    for source, ts, text in lines:
        batch = batches.setdefault(source, Batch(source, [], []))
        for line in text.splitlines():
            batch.lines.append(line)
            batch.ts.append(ts)
    return [b for b in batches.values() if b.lines]


def iso(ns: int) -> str:
    """Epoch nanoseconds as ISO-8601, or "" when missing or absurd."""
    try:
        return datetime.fromtimestamp(ns / 1e9, timezone.utc).isoformat(timespec="milliseconds") if ns > 0 else ""
    except (OverflowError, OSError, ValueError):
        return ""


# ------------------------------------------------------------------ records with metadata
def _path(record: dict, dotted: str):
    """record["a"]["b"] or record["a.b"]: both spellings of a nested field are in use."""
    if dotted in record:
        return record[dotted]
    node = record
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


SOURCE_FIELDS = ("kubernetes.container_name", "kubernetes.container.name", "container_name", "container.name",
                 "service.name", "service", "SYSLOG_IDENTIFIER", "app", "log.file.path", "file")


def source_of(record: dict) -> str:
    """The service a record came from, by the names common shippers use for it."""
    for field in SOURCE_FIELDS:
        name = _path(record, field)
        if isinstance(name, str) and name.strip("/ "):
            if field in ("log.file.path", "file"):
                name = source_name(name)
            return clean_source(name)
    return ""


# ------------------------------------------------------------------ /ingest
def parse_body(text: str, source: str) -> list[Batch]:
    text = text.strip("\ufeff\r\n")
    if text.lstrip().startswith("["):
        try:
            records = load_json(text)
        except ValueError:
            records = None  # a plain text line such as "[error] ..."
        if isinstance(records, list):
            text = "\n".join(json.dumps(r, ensure_ascii=False) if isinstance(r, dict) else str(r) for r in records)

    def rows():
        for line in text.splitlines():
            name = source
            if not name and line.startswith("{"):
                try:
                    record = load_json(line)
                    name = source_of(record) if isinstance(record, dict) else ""
                except ValueError:
                    pass
            yield name or "http", "", line
    return group(rows())


# ------------------------------------------------------------------ Loki
def _loki_message():
    """logproto.PushRequest, the fields used here (github.com/grafana/loki/blob/main/pkg/push/push.proto)."""
    F = descriptor_pb2.FieldDescriptorProto
    file = descriptor_pb2.FileDescriptorProto(name="logpack_loki.proto", package="logpack_loki", syntax="proto3")
    for name, fields in {
        "Timestamp": [("seconds", 1, F.TYPE_INT64, ""), ("nanos", 2, F.TYPE_INT32, "")],
        "Entry": [("timestamp", 1, F.TYPE_MESSAGE, "Timestamp"), ("line", 2, F.TYPE_BYTES, "")],
        "Stream": [("labels", 1, F.TYPE_BYTES, ""), ("entries", 2, F.TYPE_MESSAGE, "*Entry")],
        "PushRequest": [("streams", 1, F.TYPE_MESSAGE, "*Stream")],
    }.items():
        message = file.message_type.add(name=name)
        for field, number, kind, target in fields:
            message.field.add(name=field, number=number, type=kind,
                              label=F.LABEL_REPEATED if target.startswith("*") else F.LABEL_OPTIONAL,
                              type_name=f".logpack_loki.{target.lstrip('*')}" if target else None)
    pool = descriptor_pool.DescriptorPool()
    pool.Add(file)
    return message_factory.GetMessageClass(pool.FindMessageTypeByName("logpack_loki.PushRequest"))


LokiPush = _loki_message()
LOKI_LABEL = re.compile(r'([\w.]+)\s*=\s*"((?:[^"\\]|\\.)*)"')
LOKI_SOURCE = ("service_name", "container", "container_name", "compose_service", "app", "service", "job", "filename", "unit")


def _loki_source(labels: dict) -> str:
    for key in LOKI_SOURCE:
        if labels.get(key):
            name = str(labels[key])
            return clean_source(source_name(name) if key == "filename" else name)
    return "loki"


def parse_loki(body: bytes, content_type: str, limit: int) -> list[Batch]:
    rows = []
    if "json" in content_type:
        data = load_json(body)
        try:
            for stream in data["streams"]:
                source = _loki_source(stream.get("stream") or {})
                rows += [(source, iso(int(v[0])), str(v[1])) for v in stream.get("values") or []]
        except (KeyError, TypeError, IndexError, AttributeError) as e:
            raise ValueError(f"not a Loki push: {e!r}") from None
    else:
        try:
            raw = bytes(cramjam.snappy.decompress_raw(body, max_output_size=limit))
            push = LokiPush.FromString(raw)
        except (cramjam.DecompressionError, DecodeError) as e:
            raise ValueError(f"not a Loki push: {e}") from None
        for stream in push.streams:
            source = _loki_source(dict(LOKI_LABEL.findall(stream.labels.decode("utf-8", "replace"))))
            rows += [(source, iso(e.timestamp.seconds * 10**9 + e.timestamp.nanos), e.line.decode("utf-8", "replace"))
                     for e in stream.entries]
    return group(rows)


# ------------------------------------------------------------------ OpenTelemetry
OTLP_LEVELS = ("TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL")  # severity numbers 1-4, 5-8, ... 21-24
OTLP_SOURCE = ("service.name", "k8s.container.name", "container.name", "log.file.name")


def _any_value(v):
    kind = v.WhichOneof("value")
    if kind == "kvlist_value":
        return {kv.key: _any_value(kv.value) for kv in v.kvlist_value.values}
    if kind == "array_value":
        return [_any_value(item) for item in v.array_value.values]
    if kind == "bytes_value":
        return v.bytes_value.decode("utf-8", "replace")
    return getattr(v, kind) if kind else None


def _read_message(cls: type[Message], body: bytes, content_type: str) -> Message:
    try:
        if "json" in content_type:
            return json_format.Parse(body, cls(), ignore_unknown_fields=True)
        return cls.FromString(body)
    except (json_format.ParseError, DecodeError, RecursionError, UnicodeDecodeError) as e:
        raise ValueError(f"not an OTLP logs request: {e}") from None


def parse_otlp(body: bytes, content_type: str) -> list[Batch]:
    rows = []
    for resource in _read_message(ExportLogsServiceRequest, body, content_type).resource_logs:
        attrs = {kv.key: _any_value(kv.value) for kv in resource.resource.attributes}
        named = next((attrs[k] for k in OTLP_SOURCE if isinstance(attrs.get(k), str)
                      and not attrs[k].startswith("unknown_service")), "")
        for scope in resource.scope_logs:
            for r in scope.log_records:
                own = {kv.key: _any_value(kv.value) for kv in r.attributes}
                text = _any_value(r.body)
                if isinstance(text, (dict, list)):
                    text = json.dumps(text, ensure_ascii=False)
                level = r.severity_text or (OTLP_LEVELS[(r.severity_number - 1) // 4] if 1 <= r.severity_number <= 24 else "")
                message = " ".join(str(p) for p in (text or r.event_name, own.get("exception.type"), own.get("exception.message")) if p)
                source = named or own.get("log.file.name") or "otlp"
                # one record, one line: a traceback in the body stays a single pattern
                line = " | ".join(part.strip() for part in message.splitlines() if part.strip())
                if line:
                    rows.append((clean_source(str(source)), iso(r.time_unix_nano or r.observed_time_unix_nano),
                                 json.dumps({"level": level, "msg": line}, ensure_ascii=False) if level else line))
    return group(rows)


def otlp_reply(content_type: str) -> tuple[bytes, str]:
    if "json" in content_type:
        return b"{}", "application/json"
    return ExportLogsServiceResponse().SerializeToString(), PROTOBUF


# ------------------------------------------------------------------ Elasticsearch bulk
def parse_bulk(text: str) -> tuple[list[Batch], list[dict]]:
    """Batches, and the per-document results an Elasticsearch client waits for."""
    rows, items = [], []
    lines = iter(line for line in text.splitlines() if line.strip())
    for action_line in lines:
        action = load_json(action_line)
        if not isinstance(action, dict) or len(action) != 1:
            raise ValueError("not an Elasticsearch bulk request")
        kind = next(iter(action))
        if kind not in ("index", "create", "update", "delete"):
            raise ValueError(f"unknown bulk action {kind[:20]!r}")
        items.append({kind: {"_index": "logpack", "_id": str(len(items)), "status": 201 if kind in ("index", "create") else 200}})
        if kind == "delete":
            continue
        doc = load_json(next(lines, "null"))
        if kind == "update" and isinstance(doc, dict):
            doc = doc.get("doc")
        if isinstance(doc, dict):
            message = doc.get("message")
            level = _path(doc, "log.level")
            slim = {"@timestamp": doc.get("@timestamp"), "level": level, "message": message} if isinstance(message, str) else doc
            slim = {k: v for k, v in slim.items() if v is not None}
            rows.append((source_of(doc) or "elastic", "", json.dumps(slim, ensure_ascii=False)))
    return group(rows), items
