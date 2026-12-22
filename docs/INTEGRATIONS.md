# Plug in your services

All the ways to get logs into logpack, with a configuration to copy for each. [Back to the README](../README.md)

- [Log shippers](#log-shippers): Grafana Alloy, OpenTelemetry, Filebeat, Fluent Bit, Fluentd, Vector
- [Syslog](#syslog): nginx, HAProxy, rsyslog, Docker
- [Python](#python)
- [Prometheus and Grafana](#prometheus-and-grafana)
- [Your own connector](#your-own-connector): anything else

Files, containers, Kubernetes and systemd services need no configuration of their own, see the
[table in the README](../README.md#plug-in-your-services).

## Log shippers

All of these talk to the one port. Replace `logpack` with your host, and leave the token out if you have not set one.

| Shipper | Address | Protocol |
|---|---|---|
| Grafana Alloy, Promtail, Fluent Bit `loki`, Vector `loki` | `http://logpack:7575/loki/api/v1/push` | Loki |
| OpenTelemetry Collector and SDKs, Fluent Bit `opentelemetry` | `http://logpack:7575` (`/v1/logs`) | OTLP over HTTP, not gRPC |
| Filebeat, Fluent Bit `es`, Vector `elasticsearch` | `http://logpack:7575/elasticsearch` | Elasticsearch bulk |
| Fluent Bit `http`, Fluentd `http`, Vector `http` | `http://logpack:7575/ingest` | JSON lines or array |

<details><summary><b>Grafana Alloy</b></summary>

```alloy
loki.write "logpack" {
  endpoint {
    url          = "http://logpack:7575/loki/api/v1/push"
    bearer_token = "TOKEN"
  }
}
```
</details>

<details><summary><b>OpenTelemetry Collector</b></summary>

```yaml
exporters:
  otlp_http:
    endpoint: http://logpack:7575
    headers: { Authorization: "Bearer TOKEN" }
service:
  pipelines:
    logs: { receivers: [your_receiver], exporters: [otlp_http] }
```
</details>

<details><summary><b>Filebeat</b></summary>

```yaml
output.elasticsearch:
  hosts: ["http://logpack:7575"]
  path: /elasticsearch
  username: logpack   # any name; the token is the password
  password: TOKEN
setup.ilm.enabled: false
setup.template.enabled: false
```
</details>

<details><summary><b>Fluent Bit</b></summary>

```yaml
pipeline:
  outputs:
    - name: http
      match: '*'
      host: logpack
      port: 7575
      uri: /ingest
      format: json_lines
      header: Authorization Bearer TOKEN
```
</details>

<details><summary><b>Fluentd</b></summary>

```
<match **>
  @type http
  endpoint http://logpack:7575/ingest
  headers {"Authorization":"Bearer TOKEN"}
  json_array true
  <format>
    @type json
  </format>
</match>
```
</details>

<details><summary><b>Vector</b></summary>

```yaml
sinks:
  logpack:
    type: http
    inputs: [your_source]
    uri: http://logpack:7575/ingest
    framing: { method: newline_delimited }
    encoding: { codec: json }
    auth: { strategy: bearer, token: TOKEN }
```
</details>

The service name comes from what the shipper sends (`service.name`, `container_name`, `kubernetes.container_name`, the
`service_name` or `container` label, the file name). For `/ingest`, `?source=NAME` sets it by hand.

## Syslog

nginx, without touching its log files:

```nginx
access_log syslog:server=127.0.0.1:5514,tag=nginx combined;
error_log  syslog:server=127.0.0.1:5514,tag=nginx warn;
```

HAProxy: `log 127.0.0.1:5514 local0`. rsyslog, everything the machine logs: `*.* @@127.0.0.1:5514`.
One Docker container, without giving logpack access to Docker:

```sh
docker run --log-driver syslog --log-opt syslog-address=udp://127.0.0.1:5514 --log-opt tag="{{.Name}}" your-image
```

With `tcp://` Docker refuses to start the container while logpack is down; with `udp://` it does not care.

## Python

No extra process. It sends in the background and never blocks or breaks your app:

```python
import logging, logpack
logging.getLogger().addHandler(logpack.LogpackHandler("http://127.0.0.1:7575", source="checkout-api"))
```

## Prometheus and Grafana

`/metrics` has lines per source, patterns and lines by severity, model usage, and `logpack_connector_up`. An alert rule on
`logpack_patterns{severity="critical"}` is also the way to get notified, since logpack itself sends no notifications.

```yaml
scrape_configs:
  - job_name: logpack
    authorization: { credentials: TOKEN }
    static_configs: [{ targets: ["logpack:7575"] }]
```

## Your own connector

For a system that logpack does not know and that cannot send. A connector is a Python file with one function:

```python
import json, urllib.request, logpack

def read(ctx):
    url = f"{ctx.options['url']}/audit?after={ctx.position or 0}"
    for entry in json.load(urllib.request.urlopen(url, timeout=10)):
        yield logpack.Record(entry["text"], source="audit", time=entry["at"], position=entry["id"])
```

```sh
logpack connector new my-system                 # writes a small example that already works
logpack connector test my-system.py --option url=http://localhost:8088     # shows the lines, saves nothing
logpack connector add my-system --python my-system.py --option url=http://localhost:8088 --option 'token=${MY_TOKEN}'
```

- It may return, and is called again after `--every` seconds, or run for ever and wait with `ctx.sleep(5)`.
- `position` is anything JSON can hold. logpack saves the last one together with the counts and gives it back as
  `ctx.position`, so nothing is lost or counted twice after a restart.
- Yield plain strings, dicts (treated like a JSON log line) or `Record`s. Only the text is needed.
- If it raises, the dashboard shows the error, and it is called again after 5 seconds, then later and later up to 5 minutes.
- `${NAME}` as an option reads the environment, so that secrets stay out of the config file.

A command works too: `logpack connector add api --command "kubectl logs -f deploy/api"`. It finds the time of the last line
it delivered in `LOGPACK_SINCE`. Ready examples: [Grafana Loki](../examples/connectors/loki.py),
[a database table](../examples/connectors/database_table.py), [the demo shop](../demo/audit_connector.py). In Docker, mount the
files and set `LOGPACK_CONNECTORS=/connectors/my-system.py`.

Connectors run with logpack's own rights, so only add code you trust.
