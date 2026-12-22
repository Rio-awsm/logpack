# Try logpack by hand

This guide connects logpack to a small running shop, breaks the shop on purpose, and shows what you should see at every
step. It takes about 20 minutes. At the end you know the whole flow: install, connect an AI, connect a service, read the
dashboard, add your own connector.

```
 demo shop (Docker)                 logpack serve                      you
 nginx + app + audit log  ──logs──> groups the lines, asks the  ────>  dashboard in the terminal
                                    AI once per kind of message        or on http://127.0.0.1:7575
```

**You need**

- Python 3.11 or newer, and Docker (Docker Desktop on Windows and macOS).
- A key from any AI provider: Gemini, OpenAI, Anthropic, OpenRouter, Groq and so on. Or a local model such as Ollama.
- Three terminals, all in the `logpack` folder. Below they are called **A** (the server), **B** (the dashboard) and **C** (commands).

> The AI provider receives the kinds of message found in your logs, with numbers, addresses and passwords masked. Free
> tiers may train on what you send, so use the demo shop for this test, not production logs.

## 1. Install

Windows, PowerShell:

```powershell
py -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -e .
logpack --version
```

If PowerShell refuses to run `Activate.ps1`, run `Set-ExecutionPolicy -Scope Process Bypass` first.

Linux, macOS:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e .
logpack --version
```

**You should see** `logpack` and a version number. In every new terminal, run the activate line again.

## 2. Start the demo shop

Terminal **C**:

```sh
docker compose -f demo/compose.yml up -d
```

Open <http://localhost:8088>.

**You should see** "Demo shop, the database is **up**" and two links: *Break the database* and *Repair it*. Do not click yet.
Customers order all the time by themselves, so both containers, `demo-shop` and `demo-nginx`, are already writing logs.

## 3. Onboarding: connect your AI and the shop

Terminal **A**:

```sh
logpack init
```

| It asks | Answer |
|---|---|
| Base URL | the address of your provider, from the list it prints |
| API key | paste your key and press Enter. **Nothing appears while you paste**, that is on purpose |
| Model name | one from the list, for example `gemini-3.5-flash-lite`. A small, cheap model is enough |
| Log files to follow | press Enter |
| Containers to follow | `demo-*`. It lists every running container; `*` would send logs of all of them |
| Accept syslog on port 5514? | `y` |
| Connect something else? | `n`, that comes in step 8 |
| Enter the model's prices now? | `y` if you want to see the cost. They are on the provider's pricing page |

**You should see** the connection being tested before anything is saved, like this:

```
Testing gemini-3.5-flash-lite at https://generativelanguage.googleapis.com/v1beta/openai (a few small requests)...
  ✓ classification works (json_schema mode, 1.7s)
  - no prompt caching seen (Gemini caches when it sees fit, without a guarantee)
  ✓ log text runs at 1.43 characters per token
    DB connection refused: critical / alert
    Cache hit: low / ignore
  setup used 14,898 prompt tokens, once for this model
```

The caching line depends on your provider, see step 11. A wrong key or model name is reported here, and it asks again.

## 4. Start the server and open the dashboard

Terminal **A**, and leave it running:

```sh
logpack serve
```

**You should see** `following container demo-nginx`, `following container demo-shop`, and after some seconds `LLM call 1: ...`.

Terminal **B**:

```sh
logpack dash
```

The same dashboard is in the browser on <http://127.0.0.1:7575>.

**You should see** within about half a minute a green box:

![Nothing needs your attention](images/calm.png)

How to read it, from top to bottom:

1. **The box** answers "is something wrong?" in one sentence. Under it: how many log lines were read, and how few kinds of message they are.
2. **The list** has one row per kind of message. `TIMES` is how often it happened, `SEEN` when it last did.
   `WATCH` means fine as it is, bad if it grows. A few declined cards and 404s are normal for a shop.
3. **What this means** explains the row you selected with the arrow keys.
4. **What happened when** is the history, the latest on top.

Press `3` to see everything including the normal messages, `1` to go back, `?` for help.

## 5. Break something

Click *Break the database* on <http://localhost:8088>, and watch the dashboard.

**You should see** the box turn red after 5 to 30 seconds:

![4 problems right now](images/problem.png)

One cause, seen from several sides: the app cannot reach the database, orders cannot be saved, nginx answers with error 500.
(The picture has a fourth problem, from the connector you add in step 8.) Names differ a little from model to model.

Look at `TIMES`: it keeps counting, but the AI is not asked again. Press `a` to check: *Asked ... times so far* stops growing once every row has been judged.

## 6. Repair it

Click *Repair it*.

**You should see**

- *Database connection restored*, or a similar name, as a new row.
- The rows change from `PROBLEM` to `EARLIER` two minutes after the last error, and the box says
  *No problem right now. The last one: ...*. The two minutes are there so that a problem that comes and goes does not flicker.

Now break it a second time: the box turns red within a second or two, because these messages are already known.
Repair it afterwards.

## 7. Disagree with the AI

Select *Payment card declined* (or any other row), press `m`, then `n` for normal.

**You should see** the row leave the first tab. It is under `2 Normal` now, and stays there after a restart. The AI gets your
decision as an example for similar messages. `m` and `w` takes it back.

## 8. A system logpack does not know: your own connector

The shop has an audit log that is in no file and in no container log, only behind its own address:
<http://localhost:8088/audit?after=0>. That stands for any logging system without a ready connection.
[demo/audit_connector.py](../demo/audit_connector.py) reads it with about five lines of Python.

Terminal **C**. First try it, without the server and without saving anything:

```sh
logpack connector test demo/audit_connector.py --option url=http://localhost:8088
```

**You should see** lines such as `audit | ... | order 48212 saved for user 3107` and `audit_connector works`.

Then keep it:

```sh
logpack connector add audit --python demo/audit_connector.py --option url=http://localhost:8088 --every 5
```

A command that prints logs is a connector too. This one reports when the shop's container stops and starts:

```sh
logpack connector add docker-events --command "docker events --filter container=demo-shop"
logpack connector list
```

Connectors are read at the start, so restart the server: `Ctrl+C` in terminal **A**, then `logpack serve`. The dashboard
in terminal **B** says *No connection* for a moment and comes back by itself.

**You should see** after `docker restart demo-shop`, when you press `i` in the dashboard, both connectors as *working*, and
`audit` and `docker-events` as services of their own. The restart itself may show up as a problem, since a container was stopped.
Break the shop again: *Database server stopped* comes from the audit log.

To write your own:

```sh
logpack connector new my-system            # writes my-system.py, a small example that already works
logpack connector test my-system.py
```

Replace the example with a request to your system. Ready examples: [Grafana Loki](../examples/connectors/loki.py) and
[a database table](../examples/connectors/database_table.py).

## 9. Other ways in

Terminal **C**. No restart needed for any of these.

| Way | Windows PowerShell | Linux, macOS |
|---|---|---|
| A program | `"ERROR nightly backup failed: no space left on /dev/sdb1" \| logpack ship --source backup` | `echo "ERROR nightly backup failed: no space left on /dev/sdb1" \| logpack ship --source backup` |
| HTTP | `curl.exe --data-binary "WARN certificate for shop.example expires in 6 days" "http://127.0.0.1:7575/ingest?source=certs"` | the same with `curl` |
| Syslog | `docker run --rm --log-driver syslog --log-opt syslog-address=udp://host.docker.internal:5514 --log-opt tag=cronjob python:3.13-alpine echo "ERROR invoice job crashed: out of memory"` | the same with `udp://127.0.0.1:5514` |

**You should see** *backup*, *certs* and *cronjob* as services after some seconds, each with its message judged. Press `s` to
look at one service at a time, `esc` for all.

## 10. Restart, and look at the state

Stop the server with `Ctrl+C`, wait half a minute, start it again with `logpack serve`.

**You should see** the same counts as before, plus what the containers wrote in between: it goes on where it stopped.

```sh
logpack status     # the numbers and the list as plain text
logpack doctor     # checks the config, the server and the AI, and says where the config file is
```

## 11. Another provider, and prompt caching

Stop the server and run `logpack init` again. It offers your old answers, so you only change the URL, the key and the model.
Verdicts you already have are kept. To see the new model judge everything again: `logpack reset --verdicts`, then `logpack serve`.

Every provider caches in its own way. logpack picks the right one and tells you, in `init`, in `doctor`, and in the dashboard under `a`:

| Provider | You should see |
|---|---|
| Claude, `https://api.anthropic.com` | `prompt caching works (cache_control)`, except for Haiku 4.5 and Opus 4.5 and 4.6 while the prompt is below their minimum of 4,096 tokens |
| OpenAI, GPT-5.6 and newer | `prompt caching works (marked with a breakpoint)` |
| OpenAI before that, Groq, DeepSeek, Mistral, xAI | `prompt caching works (automatic)`. These decide by themselves when to cache, so it can also be missed once |
| Gemini | either `prompt caching works (automatic)` or `no prompt caching seen`. Google calls it opportunistic and promises nothing. On a free key it showed up in 2 of about 10 checks |
| Ollama and other local servers | `no prompt caching reported`, and it costs nothing anyway |

Only Gemini with a free key has been run against the real service so far. The others follow the providers' documentation and are
tested against a stand-in, so if you have one of those keys, this step is the one worth your attention.

In the `a` window, *% of the text sent was read from the provider's cache* starts at 0. It rises with later requests, if they
come within a few minutes of each other and the prompt is long enough for the provider: 512 to 4,096 tokens, depending on the
model. The prompt grows from about 2,900 tokens as logpack learns more kinds of message.

## 12. The same in Docker

This is how it would run on a server. Stop the server in terminal **A** first, both want port 7575. Then create `.env` from
`.env.example`, or add these lines if you already have one:

```sh
LOGPACK_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
LOGPACK_API_KEY=your key
LOGPACK_MODEL=gemini-3.5-flash-lite
LOGPACK_TOKEN=choose-a-password
LOGPACK_DOCKER=demo-*
TZ=Asia/Kolkata
```

```sh
docker compose up -d
docker compose logs -f        # Ctrl+C leaves the logs, not the server
```

**You should see** the same lines as in step 4. Open <http://127.0.0.1:7575>: the browser asks for a user name (anything) and a
password (your token). In a terminal: `docker compose exec logpack logpack dash`.

## Clean up

```sh
docker compose down -v                         # logpack in Docker, with its data (step 12)
docker compose -f demo/compose.yml down        # the shop
docker image rm logpack python:3.13-alpine nginx:alpine
logpack reset --verdicts                       # what logpack has learned
```

`logpack doctor` prints where `config.toml` is. It holds your key, so delete it if you do not go on.

## If something is different

| You see | Do this |
|---|---|
| `Waiting for the first log line` | `docker ps` must show `demo-shop` and `demo-nginx`. Containers to follow must be `demo-*`: check with `logpack doctor`, change with `logpack init` |
| `The AI cannot be reached` | Press `a` for the reason, then `logpack doctor`. Lines are still counted and judged later |
| `New messages wait` | The provider's rate limit, usual on free keys. It goes on by itself |
| `Connector ... is failing` | Press `i` for the reason. `logpack connector test NAME` runs it alone |
| Port 7575 is in use | Another `logpack serve` is running, or the Docker one from step 12 |
| Times are off by some hours | The log does not name its time zone. In Docker, set `TZ` |
