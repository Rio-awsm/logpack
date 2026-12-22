# Configuration

[Back to the README](../README.md)

## Settings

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

## Endpoints differ, logpack adapts

On first contact it finds out which JSON mode, token parameter and kind of prompt
caching the endpoint accepts, and remembers it. Switched providers or got odd results? `logpack doctor` tests again.

## Prompt caching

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

## Keep it running with systemd

`/etc/systemd/system/logpack.service`:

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
