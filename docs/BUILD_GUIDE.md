# logpack: Plan and Build Guide

> **Historical.** This is the build log of the first version: one file in, one gateway, one process. Its measurements
> still hold, but the commands (`run`, `ui`, `cluster`, `patterns`), the `.env` settings and the file layout have
> changed, and Step 9 (incident summary) was never built. For how logpack works today, see the [README](../README.md).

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
| Clustering | `drain3` (depth 5, similarity 0.7) after normalization: ANSI stripped, JSON flattened, 11 header formats stripped, HTTP status class put first | Grid search on 11 LogHub datasets: mean grouping accuracy 0.62 → 0.735 |
| Cache TTL | 120s for file runs, 600s for stdin streams (`--ttl` overrides). Storage is billed for the whole TTL | Step 7 cost breakdown |
| UI | **Textual 8.2.8**: thread worker plus `call_from_thread` snapshots every 0.25s; DataTable, Digits, Sparkline, RichLog; custom `logpack` theme plus 6 dark themes | Textual docs (Context7) and a headless pilot test |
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
  pipeline.py   ingest → cluster → store → batch → cached LLM
  ui.py         Textual live dashboard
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
Build: `metrics.py` tracks lines, patterns, prompt, cached and output tokens, calls and caches created.
- Raw tokens = `raw_chars / chars_per_token`. Run `python -m logpack.metrics --calibrate sample.log` once; it measures with 2 real calls, `(prompt_tokens with 300 lines − without) / chars`, and saves to `data/calibration.json`. The measured value is **1.645**, so the 3.5 default would have understated the raw baseline by more than half.
- Cost = uncached×$0.10 + cached×$0.01 + output×$0.40, plus cache creation and storage. **Conservative**: the first call on each new cache pays full input price for its cached tokens (Google publishes no creation rate), plus storage for the full TTL.
Test: `python -m logpack run sample.log --fresh --stats`
✅ Fresh run measured:
- 50,000 → 35 patterns (1,429x)
- 6,145 vs ~2.76M raw tokens (449x fewer; raw wouldn't even fit the 1M context window)
- 78% cache hit rate
- **$0.00142 vs $0.276 (194x cheaper)**

Every line in the breakdown checks out by hand. A re-run reports "no LLM calls, $0" instead of a misleading 0x.

### Step 7b: Scenario suite (20 scenarios + stream + re-runs)
(The suite script and its test data were removed after the run, at the user's request; the results are kept below.)
Build: a scenario harness ran 11 real LogHub logs (scored against the correct pattern for each line) and synthetic edge cases: nginx 5xx, JSON, Java/Python tracebacks, messy input, very varied input, empty input, a single line, and the 50k sample. Each scenario gets its own database.
✅ See the results section below. Every LLM run is appended to `data/cost_ledger.jsonl`; `python -m logpack.metrics --ledger` shows the total.

### Step 8: Live dashboard
Build: `ui.py` is a Textual app, launched with `python -m logpack ui <file> [--follow] [--rate N] [--fresh|--reset] [--ttl]`.
- **Header:** gradient `logpack` logo, tagline, source, model, cache TTL, and a status pill (LIVE / FOLLOWING / PAUSED / DONE) with elapsed time and speed.
- **4 KPI tiles** with big numbers: compression (with a lines/s sparkline), tokens sent vs raw, cache hit % (with a meter), cost vs raw.
- **Patterns table**, sorted by severity then count. Severity is an icon plus label (`▲ CRIT`, `● HIGH`, `◐ MED`, `○ LOW`), never colour alone. The title shows severity counts.
- **Right column:** an alerts & watch feed stamped with each pattern's **first-seen log time**, an LLM call log (batch size, % cached, seconds), and a detail panel (verdict reason, first/last seen, full template).
- **Keys:** `p` pause, `f` filter (all / watch+alert / alert), `/` search, `+`/`-` replay speed, `t` theme, `q` quit (fast, no final LLM pass; state is saved).
- **Severity palette** `#4f9cf9 / #f2cc0c / #ff7f11 / #ef2f6e`, validated with the dataviz checker on 3 dark terminal backgrounds (worst normal-vision ΔE 18.1, all ≥ 3:1 contrast). Light terminals can't separate yellow from orange, so the dashboard ships dark themes only.
- **Input is a file, not stdin:** Textual reads the keyboard from the console, so piped stdin would fight it. Use `--follow` for growing logs (`docker logs -f c > app.log`).

Test: `python -m logpack ui sample.log --fresh --rate 3000` (demo), and `python -m logpack ui app.log --follow` while appending lines.
✅ Headless pilot tests:
- Replay: 50k → 36 patterns, 4 calls, 88–90% cache hit.
- Filter, search, theme and selection all work.
- Follow: appended incident lines alert within seconds.
- Pause holds exactly; resume catches up.
- Quit takes under 0.2s, and quitting mid-replay saves state.

### Step 9: Incident summary + demo
Build: `python -m logpack summary` sends the cached catalog plus the top pattern counts and alerts, and returns a short incident summary of 5 bullets. Add a `README` with a demo GIF.
Test: run it after Step 8.
✅ The summary names the planted DB outage and the 5xx spike, with the right time window.

---

## Scenario suite results (2026-10-10, final run)

21 scenarios, 168 checks, **all pass**. Each scenario's checks include: every pattern classified, the cache hit rate, noise not over-alerted, expected verdicts, and a re-run making **0** LLM calls.

| Scenario | Lines → patterns | Grouping accuracy* | Cache hit | x cheaper than raw |
|---|---|---|---|---|
| HDFS / Apache / OpenSSH | 2k → 23 / 6 / 24 | 0.94 / 1.00 / 0.93 | 64–95% | 13–23x |
| Zookeeper / Spark / HealthApp / BGL | 2k → 41 / 29 / 75 / 108 | 0.96 / 0.92 / 1.00 / 0.94 | 70–80% | 3–10x |
| Linux / Android / OpenStack / Proxifier | 2k → 117 / 152 / 35 / 98 | 0.62 / 0.63 / 0.24 / 0.00 | 63–83% | 2–27x |
| nginx 5xx / JSON / Java / Python / messy | 0.3–3k → 5–8 | – | 84–97% | 7–41x |
| very varied input (every line different) | 400 → 358 | – | 91% | **0x (logpack costs more)** |
| 50k app sample, file / stream | 50k → 36 | – | 78% / 89% | **260x / 118x** |

*Grouping accuracy is LogPAI's metric against LogHub's correct answers. Mean 0.745, up from 0.62 after the fixes below.

- **BGL:** 100% of the 143 lines labelled as anomalies land in `watch`/`alert` patterns; 13.8% of normal lines land in `alert` patterns.
- **Cost:** the gateway charged $0.034 for the full suite, against $0.062 from our conservative model. Real cost is about 1.8x **lower** than reported.

**Fixes the suite forced:**
- Normalization: header stripping for 11 formats, ANSI, JSON flattening, moving the level word to the front.
- Access logs: the HTTP status class goes first as a digit-free word.
- Masks: `<LONG>` for 200+ character runs, and `0x` hex.
- drain3 depth 5 / similarity 0.7 (grid search).
- 500-character cap on templates sent to the LLM.
- UTF-8 console output on Windows.

**Limits (honest):**
- Savings scale with lines per pattern. Every line unique → no savings; 2k-line samples → 2–27x; 50k lines → 260x.
- Variable-length messages (Proxifier) and OpenStack's request logs still group poorly; that's a known drain3 weakness.

---

## Gotchas
- On 2.5 Flash-Lite, a cached block under 2,048 tokens is a **400 error**, not a silent skip. `llm.py` retries once without `cache_control`. Always check `cached_tokens`.
- Each re-snapshot creates a new cache, which costs storage. Keep the TTL short (600s) and re-snapshot rarely.
- Keep the system text byte-identical: no timestamps, no counts, stable ordering.
- drain3 routes only on the first `depth − 3` words; everything after is compared by similarity. That's why the level word is moved to the front.
- Any word containing a digit is treated as variable by drain3. Marker words must be digit-free (`HTTP_SERVER_ERROR`, not `HTTP_5XX`).
- `.env` holds the API key. Never commit it.
