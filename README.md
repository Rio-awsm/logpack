<p align="center">
  <img src="docs/images/banner.png" alt="logpack: plug in your logs, see what matters" width="100%">
</p>

<p align="center">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-8b7bff" alt="License: MIT"></a>
  <img src="https://img.shields.io/badge/python-3.11%2B-6f9dfc" alt="Python 3.11 or newer">
  <img src="https://img.shields.io/badge/AI-any%20OpenAI--compatible%20or%20Claude-54b9f8" alt="Works with any OpenAI-compatible endpoint, or Claude">
  <img src="https://img.shields.io/badge/self--hosted-yes-38d9f5" alt="Self-hosted">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="docs/TESTING_GUIDE.md">Guided tour</a> ·
  <a href="#plug-in-your-services">Plug in your services</a> ·
  <a href="#the-dashboard">Dashboard</a> ·
  <a href="docs/CONFIGURATION.md">Configuration</a> ·
  <a href="#privacy-and-security">Privacy</a>
</p>

Your services write thousands of log lines, and most of them say the same few things. **logpack** runs next to them, puts
lines that mean the same together, and asks an AI about each new kind of message **once**: what is it, how bad is it, does a
human need to look? The answer is a live dashboard in your terminal or browser.

![The logpack dashboard: 4 problems right now, what they are, and what the selected one means](docs/images/problem.png)

<p align="center"><sub>A shop whose database was just switched off: 2,726 log lines, 35 kinds of message, 4 that matter.</sub></p>

## Why logpack

- **One answer first.** The top line says whether something is wrong. Everything else explains it.
- **Plugs into what is already running.** Files, Docker, Kubernetes, systemd, syslog, and the log shippers you may already have.
  Anything else takes [one command or a few lines of Python](docs/INTEGRATIONS.md#your-own-connector).
- **Bring your own AI.** OpenAI, Claude, Gemini, OpenRouter, Groq, LiteLLM, vLLM, Ollama: a URL, a key and a model name.
- **Cheap.** The AI sees each kind of message, not each line. A 50,000-line sample log took 2 requests and
  [less than one cent](#what-it-costs).
- **Learns from you.** Disagree with a verdict, press `m`, and logpack remembers.
- **Always on.** It goes on where it stopped after a restart, follows rotated files, and keeps counting while the AI is unreachable.

## Quick start

You need Python 3.11+ and [uv](https://docs.astral.sh/uv/) (or pipx).

```sh
uv tool install git+https://github.com/Rio-awsm/logpack

logpack init     # connect your AI and choose your logs; tests the connection before saving
logpack serve    # leave this running
logpack dash     # the dashboard, or open http://127.0.0.1:7575
```

> [!TIP]
> **First time?** The [guided tour](docs/TESTING_GUIDE.md) takes about 20 minutes. You connect a small demo shop, break it,
> repair it, and see what logpack makes of it at every step.

Only want a look? This needs no server: `logpack replay some.log --rate 500`

<details>
<summary><b>With Docker</b></summary>

```sh
git clone https://github.com/Rio-awsm/logpack && cd logpack
cp .env.example .env          # fill in LOGPACK_BASE_URL, LOGPACK_API_KEY, LOGPACK_MODEL
docker compose up -d          # follows every container on this host
docker compose exec logpack logpack dash     # or open http://127.0.0.1:7575
```

To follow only some containers, set `LOGPACK_DOCKER=api,web-*` in `.env`. If the model runs on the host itself (Ollama), use
`http://host.docker.internal:11434/v1` as the base URL.
</details>

## Plug in your services

| You have | Do this |
|---|---|
| Log files | `logpack serve --file "/var/log/nginx/*.log" --file "api=/srv/api/logs/*.log"` |
| Docker containers | `logpack serve --docker api --docker "web-*"`, or all of them: `--docker "*"` |
| Kubernetes | [deploy/kubernetes.yaml](deploy/kubernetes.yaml): the server, and Fluent Bit on every node |
| systemd services | `logpack serve --journald nginx --journald api`, or the whole journal: `--journald "*"` |
| nginx, HAProxy, rsyslog, anything with syslog | `logpack serve --syslog-port 5514`, then [point it there](docs/INTEGRATIONS.md#syslog) |
| Grafana Alloy, OpenTelemetry, Filebeat, Fluent Bit, Fluentd, Vector | [Copy the configuration](docs/INTEGRATIONS.md#log-shippers) |
| A Python app | [`logpack.LogpackHandler`](docs/INTEGRATIONS.md#python) |
| Any program | `your-app 2>&1 \| logpack ship --source your-app` |
| Anything with HTTP | `curl --data-binary @app.log "http://127.0.0.1:7575/ingest?source=app"` |
| A command that prints logs | `logpack serve --command "api=kubectl logs -f deploy/api"` |
| Any other logging system | [Your own connector](docs/INTEGRATIONS.md#your-own-connector) |

`logpack init` stores your choice, so that plain `logpack serve` picks it up.

Lines may be plain text, JSON or logfmt. The usual formats of nginx, Apache, Caddy, Traefik, HAProxy, PostgreSQL, MySQL,
MariaDB, MongoDB, Redis, RabbitMQ, Kafka, Grafana and Prometheus were checked with the real programs. Other formats work
too; at worst an unknown timestamp style splits a message into a few rows.

## The dashboard

| It says | It means |
|---|---|
| `▲ PROBLEM` | Someone should look at this now |
| `△ EARLIER` | A problem that has not shown up for 2 minutes |
| `◉ WATCH` | Fine as it is, bad if it grows |
| `· normal` | Routine, on the second tab |

| Key | What it does |
|---|---|
| `1` `2` `3` | Problems and things to watch, normal, everything |
| `m` | Disagree: mark the row as a problem, to watch, or normal |
| `/` `s` `esc` | Search, one service only, show all again |
| `i` | Inputs: what arrives from where, what went silent, are the connectors working |
| `a` | The AI: does it work, what does it cost, is the prompt cache used |
| `p` `t` `?` `q` | Freeze, colours, help, quit (the server keeps running) |

<details>
<summary><b>What it looks like when all is well</b></summary>

![The dashboard with a green box: nothing needs your attention](docs/images/calm.png)
</details>

Times are shown in the time zone of the machine that runs the dashboard, if the log or its source names one. In Docker, set `TZ`.

logpack sends no notifications itself. For alerts, let Prometheus read [`/metrics`](docs/INTEGRATIONS.md#prometheus-and-grafana).

## Commands

| Command | What it does |
|---|---|
| `logpack init` | Connect an AI and choose sources. For scripts: `--yes --base-url ... --model ...` |
| `logpack serve` | The server: follows logs, asks the AI, hosts the dashboard |
| `logpack dash [--url http://host:7575]` | Attach the dashboard, also from another machine |
| `logpack connector new\|test\|add\|remove\|list` | [Your own inputs](docs/INTEGRATIONS.md#your-own-connector) |
| `logpack status` | The numbers and the list as plain text |
| `logpack ship [file]` | Send stdin or a file to a server |
| `logpack analyze file.log` | One-off report, no server |
| `logpack replay file.log --rate 500` | Play a file through the dashboard, no server |
| `logpack doctor` | Check the config, the server and the AI |
| `logpack reset [--verdicts]` | Forget the counts, optionally what the AI said too |

Every setting, environment variable and the rules of prompt caching per provider: [docs/CONFIGURATION.md](docs/CONFIGURATION.md).

## How it works

```mermaid
flowchart LR
    A["Files, Docker, syslog,<br>HTTP, connectors"] --> B["Clean<br>and redact"]
    B --> C["Group lines that<br>say the same"]
    C -- "new kinds only" --> D["Your AI"]
    D -- "name, severity, action" --> E[("SQLite")]
    C -- "counts" --> E
    E --> F["Dashboard<br>terminal, browser"]
```

Lines are cleaned (timestamps, colour codes and JSON wrapping removed) and grouped by
[Drain3](https://github.com/logpai/Drain3). A kind of message that has settled for 3 seconds goes to the AI, up to 20 in one
request and errors first. The verdict is stored, so the same kind is never asked about twice, not even after `logpack reset`.
The instructions stay identical from request to request, so that
[providers can cache them](docs/CONFIGURATION.md#prompt-caching).

### What it costs

Measured on the 50,000-line sample log with gemini-3.5-flash-lite, December 2026, at the standard paid price of $0.30 in and
$2.50 out per 1M tokens, without any prompt caching:

| | Every line to the AI (estimate) | logpack |
|---|---|---|
| Tokens sent | about 3.2 million | 6,265 |
| Cost | about $0.96 | $0.0068 |

The 50,000 lines were 36 kinds of message. Connecting a model for the first time costs about 15,000 tokens more, once.

### Limits

- Savings depend on repetition. If every line is different, logpack saves nothing.
- It shows kinds of message and counts. It does not store or search the raw lines.
- The indented lines of a stack trace or SQL statement are counted but not shown; its first line, exception and causes are.
- An AI can be wrong. Treat the verdicts as a good first look, and correct them with `m`.

## Privacy and security

- **What leaves your machine:** kinds of message such as `ERROR [db] connection refused to <IP>:<NUM>`, never the raw log.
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

## Development

```sh
git clone https://github.com/Rio-awsm/logpack && cd logpack
uv venv && uv pip install -e ".[dev]"
pytest                              # no network or API key needed
python scripts/make_examples.py     # regenerate examples/, each file hides one incident
```

`requirements.txt` pins the exact versions the Docker image uses; `pyproject.toml` has the supported ranges.
The design history is in [docs/BUILD_GUIDE.md](docs/BUILD_GUIDE.md).

Bug reports and connectors for other systems are welcome. So are reports from providers other than Gemini: their prompt caching
follows the documentation, but only Gemini has been run against the real service so far.

## License

[MIT](LICENSE)
