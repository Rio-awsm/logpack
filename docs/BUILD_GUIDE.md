# logpack: Plan and Build Guide

Pipe in logs. Drain3 groups the lines into a small set of patterns. Gemini 2.5 Flash-Lite classifies each new pattern exactly once, using a cached prompt. A terminal dashboard shows how much you saved.

## Verified decisions (checked 2026-10-10)

| Topic | Decision | How we know |
|---|---|---|
| LLM | `gemini-2.5-flash-lite` via the LiteLLM gateway in `.env` | Gateway `/v1/models` lists it |
| Client | `openai` Python SDK with `base_url=LITELLM_BASE_URL` | Gateway is OpenAI-compatible |
| Caching | **Explicit**: `cache_control: {"type":"ephemeral","ttl":"600s"}` on the system block | Probe: 7,774/7,789 tokens cached. Implicit caching gave **0** hits, so don't rely on it |
| Cache minimum | Cached block must be **≥ 2,048 tokens** for 2.5 Flash-Lite. Under that, the gateway returns **400** "Cached content is too small" | Measured in step 5. The LiteLLM docs' figure of 1,024 is wrong for this model |
| Cache hits | Read `usage.prompt_tokens_details.cached_tokens` | Probe + LiteLLM docs |
| JSON output | `response_format={"type":"json_object","response_schema":{...}}` | Probe returned valid JSON |
| Clustering | `drain3` `TemplateMiner.add_log_message()` returns `change_type`, `cluster_id`, `template_mined` | drain3 docs |
| UI | `rich.live.Live` + `Layout` / `Table` / `Panel` (no textual) | rich docs |
| Prices per 1M tokens | input $0.10 · cached $0.01 · output $0.40 · cache storage $1.00/hour | ai.google.dev/pricing |

## How the prompt is laid out (the core idea)

```
[SYSTEM, cached]  instructions + severity rubric + 27 worked examples  (~2,400 tokens, clears 2,048)
                  + CATALOG SNAPSHOT: known patterns, first-seen order, no counts
[USER, not cached] patterns added since the snapshot (the "tail")
                   + this batch of NEW patterns to classify (≤ 20)
```

- The cached block changes only when we **re-snapshot**, which happens once the tail passes 25 patterns. Each re-snapshot creates one new cache.
- Counts and timestamps never go in the cached block.
- The LLM is called only for new or changed templates. Results are stored by `template_hash`, so a pattern is never analysed twice.

## Layout

```
logpack/
  __main__.py   CLI: cluster | run | summary
  config.py     .env loading, prices, thresholds
  cluster.py    drain3 setup + masking
  store.py      SQLite pattern store
  llm.py        gateway client, classify(), summarize()
  prompt.py     cache-aware prompt builder
  metrics.py    token, cost and cache counters
  ui.py         rich dashboard
scripts/gen_logs.py   noisy sample log with a planted incident
data/                 logpack.db, drain3_state.bin (gitignored)
```

---

## Build steps (manual test after each)

### Step 0: Setup
Build: `python -m venv .venv`, activate it, then `pip install drain3 rich openai python-dotenv pydantic`. Create `.gitignore` with `.venv/ .env data/ *.log`. Add `config.py` to load `.env`.
Test: `python -c "import drain3, rich, openai; print('ok')"`
✅ Prints `ok`.

### Step 1: Sample log
Build: `scripts/gen_logs.py` writes `sample.log` with 50k lines from about 40 templates and random IDs, IPs and durations. Plant an incident around lines 35k–37k: DB connection refused, followed by 5xx spikes.
Test: `python scripts/gen_logs.py && (Get-Content sample.log | Measure-Object -Line).Lines`
✅ About 50,000 lines, and the incident lines are visible around 35k.

### Step 2: Clustering
Build: `cluster.py` uses `TemplateMiner` with `FilePersistence("data/drain3_state.bin")` and masks for IP, UUID, hex, numbers and durations. CLI: `python -m logpack cluster sample.log` prints the top 20 templates by count.
Test: run it twice.
✅ Prints ≤ 60 patterns for 50k lines, and the second run shows the **same cluster ids**.

### Step 3: Pattern store
Build: `store.py` uses two tables.
- `patterns(cluster_id PK, template, template_hash, level, service, count, first_seen, last_seen)` holds live counts and is wiped together with drain3 state on `--reset`.
- `analyses(template_hash PK, name, severity, action, reason, ...)` holds LLM verdicts and is **never wiped**.

Upserts are batched: one transaction per 1k lines.
Test: `python -m logpack cluster sample.log --reset` then `python -m logpack patterns --service db-pool`
✅ 35 rows, `sum(count)` = 50,000, and the database matches drain3 state exactly. Re-running doesn't duplicate rows. Error patterns span exactly the incident window. Analyses survive `--reset`, and a changed template shows up as unanalysed again.

### Step 4: Classify one pattern
Build: `llm.py` defines `classify(templates) -> list[{template_id, name, severity, action, reason}]` using the JSON schema. Severity is one of `low|medium|high|critical`; action is one of `ignore|watch|alert`.
Test: `python -m logpack.llm --test "Connection refused to db <IP>:<NUM>"`
✅ Valid JSON with severity `high` or `critical` and action `alert`.

### Step 5: Cache-aware prompt + batching
Build:
- `prompt.py` builds the layout above.
- `pipeline.py` sends a new pattern to the LLM once it has settled for 3 seconds (drain3 refines new templates early on), at most 20 per call. Stdin gets idle ticks so waiting patterns flush when the stream goes quiet.
- `run` logs `sha256(system_text)[:8]` on every call.
- `--fresh` also wipes the saved analyses.

Test 1: `python -m logpack run sample.log --fresh --debug` shows one line per call: `sys hash | batch | prompt | cached`.
Test 2: feed stdin in bursts with pauses.
✅ Every call caches the full fixed block, and the hash only changes on a re-snapshot. Measured results:
- File run: 2 calls, 78% hit rate.
- Streamed in bursts: 5 calls, **89%** hit rate, 91–98% after the snapshot rebuild.
- Incident patterns come back `critical` / `alert`.

### Step 6: Never analyse a pattern twice
Build:
- Skip the LLM when a template's hash is already in `analyses`.
- On a drain3 change (`cluster_created` / `cluster_template_changed`), restart the pattern's 3-second wait. Templates only ever get more general (a word turns into `<*>`, never back), so re-classification is limited.
- The run summary shows `served from store`, `classified` and `re-classified`.

Tests:
- Run the same file again → **0 calls**.
- `--reset` (drain3 rebuilt, 35 patterns + 12 changes) → **0 calls**, all 35 served from the store.
- One new line and one variant of a known line → 1 call: classified 1, re-classified 1, 98% cached.
- Replaying those lines → 0 calls.
✅ Every pattern hits the LLM once per distinct template.

### Step 7: Metrics + cost
Build: `metrics.py` tracks lines, patterns, prompt, cached and output tokens, and calls.
- Raw tokens are estimated as `raw_chars / chars_per_token`. Calibrate the ratio once by sending 200 raw lines and reading `prompt_tokens`.
- Cost = `(uncached×0.10 + cached×0.01 + out×0.40)/1e6`, plus cache storage.
Test: `python -m logpack run sample.log --stats`
✅ Prints lines→patterns, tokens sent vs raw (labelled *est.*), cache hit %, and $ actual vs $ raw. The numbers should add up by hand.

### Step 8: Live dashboard
Build: `ui.py` uses `Live(layout, refresh_per_second=4)` with three stat panels (lines→patterns, tokens sent vs raw, cache hit %), a table of the latest patterns (name, severity, action, count), and a strip of alerts. Accept `-` for stdin.
Test (PowerShell): `Get-Content sample.log -Wait | python -m logpack run - --ui`
Test (Git Bash or Docker): `tail -f sample.log | python -m logpack run - --ui` or `docker logs -f <ctr> 2>&1 | python -m logpack run - --ui`
✅ Numbers update live, no flicker. Appending new incident lines makes an alert appear.

### Step 9: Incident summary + demo
Build: `python -m logpack summary` sends the cached catalog plus the top pattern counts and alerts, and returns a short incident summary of 5 bullets. Add a `README` with a demo GIF.
Test: run it after Step 8.
✅ The summary names the planted DB outage and the 5xx spike, with the right time window.

---

## Gotchas
- On 2.5 Flash-Lite, a cached block under 2,048 tokens is a **400 error**, not a silent skip. `llm.py` retries once without `cache_control`. Always check `cached_tokens`.
- Each re-snapshot creates a new cache, which costs storage. Keep the TTL short (600s) and re-snapshot rarely.
- Keep the system text byte-identical: no timestamps, no counts, stable ordering.
- `.env` holds the API key. Never commit it.
