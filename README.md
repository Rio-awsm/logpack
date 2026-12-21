# logpack

Plug in your logs, see what matters.

logpack runs next to your services, groups their log lines into a handful of patterns, and asks an AI model about
each new pattern **once**: what is it, how bad is it, does a human need to look? You watch the result in a live
terminal dashboard, from any terminal or browser.

- **Any OpenAI-compatible endpoint.** OpenAI, OpenRouter, Groq, Gemini, LiteLLM, vLLM, Ollama: a URL, a key, a model name.
- **Plugs into what is already running.** Files, Docker, Kubernetes, journald, syslog, and the shippers you may already
  have: Fluent Bit, Fluentd, Vector, Filebeat, Grafana Alloy, OpenTelemetry.
- **Cheap.** The model sees patterns, not lines. A 50,000-line sample log became 36 patterns and 2 model calls.
- **Always on.** Survives restarts, log rotation and an unreachable model. Dashboards attach and detach freely.

## Quick start

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or pipx).

```sh
uv tool install git+https://github.com/Rio-awsm/logpack

logpack init     # endpoint, key, model, log sources; tests the connection before saving
logpack serve    # leave this running
logpack dash     # the dashboard, or open http://127.0.0.1:7575
```

Just want a look first? This needs no server: `logpack replay some.log --rate 500`

### Docker

```sh
git clone https://github.com/Rio-awsm/logpack && cd logpack
cp .env.example .env          # fill in LOGPACK_BASE_URL, LOGPACK_API_KEY, LOGPACK_MODEL
docker compose up -d          # follows every container on this host
docker compose exec logpack logpack dash     # or open http://127.0.0.1:7575
```

If the model runs on the host itself (Ollama), use `http://host.docker.internal:11434/v1` as the base URL.

## Plug in your services

| You have | Do this |
|---|---|
| Log files | `logpack serve --file "/var/log/nginx/*.log" --file "api=/srv/api/logs/*.log"` |
| Docker containers | `logpack serve --docker "*"`, or by name: `--docker api --docker "web-*"`, `--docker "!noisy"` |
| Kubernetes | [deploy/kubernetes.yaml](deploy/kubernetes.yaml): the server, and Fluent Bit on every node |
| systemd services | `logpack serve --journald "*"`, or by unit: `--journald nginx --journald api` |
| Anything that speaks syslog | `logpack serve --syslog-port 5514` (UDP and TCP), see below |
| Any program | `your-app 2>&1 \| logpack ship --source your-app` |
| Python | `logpack.LogpackHandler`, see below |
| A log shipper | Point it here, see below |
| Anything with HTTP | `curl --data-binary @app.log "http://127.0.0.1:7575/ingest?source=app"` |

`logpack init` stores files, containers, units and the syslog port in the config, so plain `logpack serve` picks them up.

Lines may be plain text, JSON or logfmt. The usual formats of nginx, Apache, Caddy, Traefik, HAProxy, PostgreSQL, MySQL,
MariaDB, MongoDB, Redis, RabbitMQ, Kafka, Grafana and Prometheus were checked with the real programs. Other formats work
too; at worst an unknown timestamp style splits a message into a few patterns.

### Log shippers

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

### Syslog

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

### Python

No extra process. It sends in the background and never blocks or breaks your app:

```python
import logging, logpack
logging.getLogger().addHandler(logpack.LogpackHandler("http://127.0.0.1:7575", source="checkout-api"))
```

### Prometheus and Grafana

`/metrics` has lines per source, patterns and lines by severity, and model usage. An alert rule on
`logpack_patterns{severity="critical"}` is also the way to get notified, since logpack itself sends no notifications.

```yaml
scrape_configs:
  - job_name: logpack
    authorization: { credentials: TOKEN }
    static_configs: [{ targets: ["logpack:7575"] }]
```

## Commands

| Command | What it does |
|---|---|
| `logpack init` | Connect an endpoint and choose sources. For scripts: `--yes --base-url ... --model ...` |
| `logpack serve` | The server: follows logs, classifies, hosts the dashboard |
| `logpack dash [--url http://host:7575]` | Attach the dashboard, also from another machine |
| `logpack status` | The same numbers as plain text |
| `logpack ship [file]` | Send stdin or a file to a server |
| `logpack analyze file.log` | One-off report, no server |
| `logpack replay file.log --rate 500` | Play a file through the dashboard, no server |
| `logpack doctor` | Check the config, the server and the endpoint |
| `logpack reset [--verdicts]` | Forget patterns and counts, optionally the verdicts too |

Dashboard keys: `f` filter, `s` source, `/` search, `p` freeze, `t` theme, `q` quit (the server keeps running).

## Configuration

`logpack init` writes `config.toml` (`logpack doctor` prints where). Environment variables override it, so containers
need no file.

| Setting | Environment | Default |
|---|---|---|
| `llm.base_url`, `api_key`, `model` | `LOGPACK_BASE_URL`, `LOGPACK_API_KEY`, `LOGPACK_MODEL` | none |
| `llm.cache` | `LOGPACK_CACHE` | `auto` (`off`: never ask for prompt caching) |
| `llm.max_calls_per_hour` | `LOGPACK_MAX_CALLS_PER_HOUR` | `120` |
| `llm.timeout` | `LOGPACK_LLM_TIMEOUT` | `120` seconds |
| `llm.price_input`, `price_cached`, `price_output` | `LOGPACK_PRICE_INPUT`, `_CACHED`, `_OUTPUT` | none, USD per 1M tokens |
| `llm.price_cache_storage_hour` | `LOGPACK_PRICE_CACHE_STORAGE_HOUR` | `0`, for providers that bill cache storage |
| `server.host`, `port` | `LOGPACK_HOST`, `LOGPACK_PORT` | `127.0.0.1`, `7575` |
| `server.token` | `LOGPACK_TOKEN` | none |
| `server.web` | `LOGPACK_WEB` | `true`, the browser dashboard |
| `sources.files`, `docker` | `LOGPACK_FILES`, `LOGPACK_DOCKER` (comma separated) | none |
| `sources.journald` | `LOGPACK_JOURNALD` (comma separated units, `*` for all) | none |
| `sources.syslog_port` | `LOGPACK_SYSLOG_PORT` | `0`, off |
| `sources.backfill_mb` | `LOGPACK_BACKFILL_MB` | `10`, how much of an existing file to read at first |
| `data_dir` | `LOGPACK_DATA_DIR` | your user data directory |

**Endpoints differ, logpack adapts.** On first contact it finds out which JSON mode, token parameter and kind of prompt
caching the endpoint accepts, and remembers it. Switched providers or got odd results? `logpack doctor` tests again.

**Keep it running** with systemd (`/etc/systemd/system/logpack.service`):

```ini
[Unit]
Description=logpack
After=network-online.target

[Service]
User=YOUR_USER
ExecStart=/home/YOUR_USER/.local/bin/logpack serve
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

## Privacy and security

- **What leaves your machine:** patterns such as `ERROR [db] connection refused to <IP>:<NUM>`, never the raw log.
  Numbers, IPs, UUIDs and e-mail addresses are masked, and values that look like credentials (`password=`, `token=`,
  bearer tokens, passwords in URLs) are redacted before anything is stored or sent. This is pattern matching, not a
  guarantee: a new message is sent with its remaining words, for example a user name. For strict requirements, use a
  local model.
- **Free API tiers may train on what you send.** Google's free Gemini tier says so in its pricing table; its paid tier
  does not. Check your provider before connecting production logs.
- **The server listens on 127.0.0.1 only.** To open it up, set `server.token` and put a TLS reverse proxy in front.
  Clients send the token as `Authorization: Bearer ...`; browsers ask for it (any user name, token as password).
  Syslog has no authentication, so keep that port private.
- **The Docker socket** gives whoever holds it root on the host. The syslog or HTTP route avoids it.

## How it works

```
files ─┐
docker ┤            Drain3            new patterns only         any OpenAI-compatible
syslog ┼─> clean ─> clustering ─┬──────────────────────────────> model
HTTP  ─┘   redact               │      <- name, severity, action ─┘
                                └─> SQLite ─> state API ─> dashboards (terminal, browser)
```

Lines are cleaned (timestamps, ANSI codes and JSON wrapping removed) and clustered by
[Drain3](https://github.com/logpai/Drain3). A pattern that has settled for 3 seconds goes to the model in a batch of up
to 20, behind a system prompt that stays byte-identical so providers can cache it. The verdict is stored under a hash
of the pattern, so the same pattern is never asked about twice, not even after `logpack reset`. An alert pattern that
returns after 10 quiet minutes shows up in the alerts feed again.

Errors go first: when a busy service is connected, patterns that call themselves an error are classified before the rest.

Measured on the 50,000-line sample log with gemini-3.5-flash-lite (December 2026): 36 patterns, 2 calls, 6,265 prompt
tokens against about 3.2 million for the raw log, $0.0034 against $0.48 at the paid price. Prompt caching was not
available on the key used, so nothing in those numbers comes from caching.

**Limits.** Savings depend on repetition: if every line is different, logpack saves nothing. The indented lines of a stack
trace or SQL statement are counted but not shown; its first line, exception and causes each get a pattern. logpack shows
counts and patterns; it does not store or search raw lines, and it does not send notifications.

## Development

```sh
uv venv && uv pip install -e ".[dev]"
pytest                              # no network or API key needed
python scripts/make_examples.py     # regenerate examples/, each file hides one incident
```

`requirements.txt` pins the exact versions the Docker image uses; `pyproject.toml` has the supported ranges.
The design history is in [docs/BUILD_GUIDE.md](docs/BUILD_GUIDE.md). MIT licensed.
