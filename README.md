# logpack

Plug in your logs, see what matters.

logpack runs next to your services, groups their log lines into a handful of patterns, and asks an AI model about
each new pattern **once**: what is it, how bad is it, does a human need to look? You watch the result in a live
terminal dashboard, from any terminal or browser.

![The dashboard: 4 problems right now, what they are and what they mean](docs/images/problem.png)

- **Any OpenAI-compatible endpoint, and Claude directly.** OpenAI, OpenRouter, Groq, Gemini, LiteLLM, vLLM, Ollama: a URL,
  a key, a model name.
- **Plugs into what is already running.** Files, Docker, Kubernetes, journald, syslog, and the shippers you may already
  have: Fluent Bit, Fluentd, Vector, Filebeat, Grafana Alloy, OpenTelemetry. For anything else, write a
  [connector](#your-own-connector): one command, or a few lines of Python.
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

**New here?** [Try it by hand](docs/TESTING_GUIDE.md) walks you through everything with a small demo shop that you can break
and repair, and says what you should see at every step.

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
| A command that prints logs | `logpack serve --command "api=kubectl logs -f deploy/api"` |
| Any other logging system | [Your own connector](#your-own-connector) |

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

`/metrics` has lines per source, patterns and lines by severity, model usage, and `logpack_connector_up`. An alert rule on
`logpack_patterns{severity="critical"}` is also the way to get notified, since logpack itself sends no notifications.

```yaml
scrape_configs:
  - job_name: logpack
    authorization: { credentials: TOKEN }
    static_configs: [{ targets: ["logpack:7575"] }]
```

### Your own connector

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
it delivered in `LOGPACK_SINCE`. Ready examples: [Grafana Loki](examples/connectors/loki.py),
[a database table](examples/connectors/database_table.py), [the demo shop](demo/audit_connector.py). In Docker, mount the
files and set `LOGPACK_CONNECTORS=/connectors/my-system.py`.

Connectors run with logpack's own rights, so only add code you trust.

## The dashboard

The box on top answers one question: is something wrong? Below it is one row per kind of message.

| | |
|---|---|
| `▲ PROBLEM` | Someone should look at this now |
| `△ EARLIER` | A problem that has not shown up for 2 minutes |
| `◉ WATCH` | Fine as it is, bad if it grows |
| `· normal` | Routine, on the second tab |

| Key | |
|---|---|
| `1` `2` `3` | Problems and things to watch, normal, everything |
| `m` | Disagree: mark the row as a problem, to watch, or normal. logpack remembers it and shows it to the AI as an example |
| `/` `s` `esc` | Search, one service only, show all again |
| `i` | Inputs: what arrives from where, what went silent, are the connectors working |
| `a` | The AI: does it work, what does it cost, is the prompt cache used |
| `p` `t` `?` `q` | Freeze, colours, help, quit (the server keeps running) |

Times are shown in the time zone of the machine that runs the dashboard, if the log or its source names one. In Docker, set `TZ`.

## Commands

| Command | What it does |
|---|---|
| `logpack init` | Connect an endpoint and choose sources. For scripts: `--yes --base-url ... --model ...` |
| `logpack serve` | The server: follows logs, classifies, hosts the dashboard |
| `logpack dash [--url http://host:7575]` | Attach the dashboard, also from another machine |
| `logpack connector new\|test\|add\|remove\|list` | Your own inputs, see [above](#your-own-connector) |
| `logpack status` | The same numbers as plain text |
| `logpack ship [file]` | Send stdin or a file to a server |
| `logpack analyze file.log` | One-off report, no server |
| `logpack replay file.log --rate 500` | Play a file through the dashboard, no server |
| `logpack doctor` | Check the config, the server and the endpoint |
| `logpack reset [--verdicts]` | Forget patterns and counts, optionally the verdicts too |

## Configuration

`logpack init` writes `config.toml` (`logpack doctor` prints where). Environment variables override it, so containers
need no file.

| Setting | Environment | Default |
|---|---|---|
| `llm.base_url`, `api_key`, `model` | `LOGPACK_BASE_URL`, `LOGPACK_API_KEY`, `LOGPACK_MODEL` | none |
| `llm.api` | `LOGPACK_API` | `auto`: `anthropic` for api.anthropic.com, else `openai` |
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
| `[[connectors]]` | `LOGPACK_CONNECTORS` (comma separated `[name=]file.py`) | none |
| `sources.backfill_mb` | `LOGPACK_BACKFILL_MB` | `10`, how much of an existing file to read at first |
| `data_dir` | `LOGPACK_DATA_DIR` | your user data directory |

**Endpoints differ, logpack adapts.** On first contact it finds out which JSON mode, token parameter and kind of prompt
caching the endpoint accepts, and remembers it. Switched providers or got odd results? `logpack doctor` tests again.

### Prompt caching

Every request starts with the same instructions. Providers charge much less for a beginning they have seen before, but each
has its own rules, so logpack uses the one that fits:

| Provider | What logpack does | The provider's rules |
|---|---|---|
| Claude | Uses Anthropic's own API, because its OpenAI-compatible one has no caching. Marks the instructions with `cache_control`, for 5 minutes or 1 hour depending on how often it asks | Writing costs 1.25x (1 hour: 2x), reading a tenth or less. From 512 tokens on the newest models, 4,096 on Haiku 4.5, Opus 4.5 and 4.6 |
| OpenAI, GPT-5.6 and newer | Sets an explicit breakpoint after the instructions; the automatic one sits behind the part that changes | Writing costs 1.25x. From 1,024 tokens |
| OpenAI before that, Mistral, xAI, Fireworks | Sends a stable `prompt_cache_key` where it is accepted, so requests reach the same cache | Automatic |
| Gemini, DeepSeek, Groq, Kimi, Together | Nothing is needed, it reads the reported numbers | Automatic, without a promise. Gemini from 2,048 (2.5) or 4,096 tokens |
| OpenRouter, LiteLLM and other gateways | Tries automatic, then `cache_control` or a breakpoint, by model name | Those of the model behind it |
| Ollama, vLLM, LM Studio | Nothing | Reuse the beginning by themselves, usually without reporting it |

`a` in the dashboard shows whether it works and what share came from the cache; the cost includes the price of writing.
The rules are from the providers' documentation, December 2026. **Only Gemini has been run against the real service**; the
others are tested against a stand-in that follows the documentation. Reports from real keys are welcome.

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
- **Connectors are code.** They run with logpack's rights. Commands do not get logpack's own API key and token.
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
returns after 10 quiet minutes shows up in the history again.

Errors go first: when a busy service is connected, patterns that call themselves an error are classified before the rest.

Measured on the 50,000-line sample log with gemini-3.5-flash-lite (December 2026): 36 patterns, 2 calls, 6,265 prompt
tokens against about 3.2 million for the raw log, $0.0068 against $0.96 at the standard paid price ($0.30 in, $2.50 out per
1M tokens). Nothing in those numbers comes from prompt caching.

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
