# logpack

Plug in your logs, see what matters.

logpack runs next to your services, groups their log lines into a handful of patterns, and asks an AI model about
each new pattern **once**: what is it, how bad is it, does a human need to look? You watch the result in a live
terminal dashboard, from any terminal or browser.

- **Any OpenAI-compatible endpoint.** OpenAI, OpenRouter, Groq, Gemini, LiteLLM, vLLM, Ollama: a URL, a key, a model name.
- **Plugs into what is already running.** Log files, Docker containers, syslog (nginx, rsyslog), HTTP (Fluent Bit,
  Vector, curl), pipes, or a Python logging handler.
- **Cheap.** The model sees patterns, not lines. A 50,000-line sample log became 35 patterns and 2 model calls.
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
| Any program | `your-app 2>&1 \| logpack ship --source your-app` |
| Anything with HTTP | `curl --data-binary @app.log "http://127.0.0.1:7575/ingest?source=app"` |

`logpack init` stores files, containers and the syslog port in the config, so plain `logpack serve` picks them up.

**nginx**, without touching its log files (start with `logpack serve --syslog-port 5514`):

```nginx
access_log syslog:server=127.0.0.1:5514,tag=nginx combined;
error_log  syslog:server=127.0.0.1:5514,tag=nginx warn;
```

**One Docker container**, without giving logpack access to Docker:

```sh
docker run --log-driver syslog --log-opt syslog-address=udp://127.0.0.1:5514 --log-opt tag="{{.Name}}" your-image
```

**Python**, no extra process. It sends in the background and never blocks or breaks your app:

```python
import logging, logpack
logging.getLogger().addHandler(logpack.LogpackHandler("http://127.0.0.1:7575", source="checkout-api"))
```

**Fluent Bit**

```ini
[OUTPUT]
  Name    http
  Match   *
  Host    127.0.0.1
  Port    7575
  Uri     /ingest
  Format  json_lines
```

**Vector**

```yaml
sinks:
  logpack:
    type: http
    inputs: ["your_source"]
    uri: "http://127.0.0.1:7575/ingest"
    method: post
    framing: { method: newline_delimited }
    encoding: { codec: json }
```

JSON records can name their own source through `service`, `container_name` or `kubernetes.container_name`.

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
- **The server listens on 127.0.0.1 only.** To open it up, set `server.token` and put a TLS reverse proxy in front.
  Clients send the token as `Authorization: Bearer ...`; browsers ask for it (any user name, token as password).
  Syslog over UDP has no authentication, so keep that port private.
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

Measured on the 50,000-line sample log with gemini-2.5-flash-lite (October 2026, with the version before the server
existed): 35 patterns, 2 calls, 6,145 prompt tokens against about 2.76 million for the raw log, $0.0014 against $0.28.

**Limits.** Savings depend on repetition: if every line is different, logpack saves nothing. A stack trace sent as
separate lines becomes several patterns (the Python handler keeps it as one). logpack shows counts and patterns; it does
not store or search raw lines, and it does not send notifications.

## Development

```sh
uv venv && uv pip install -e ".[dev]"
pytest                              # no network or API key needed
python scripts/make_examples.py     # regenerate examples/, each file hides one incident
```

`requirements.txt` pins the exact versions the Docker image uses; `pyproject.toml` has the supported ranges.
The design history is in [docs/BUILD_GUIDE.md](docs/BUILD_GUIDE.md). MIT licensed.
