# Coverage Lens

Every Spotter answer gets a denominator: what share of the population the question asked about is reflected in the answer, what was left out and why, and whether Spotter's own text said so.

Standard-library Python only — one exception: Snowflake key-pair auth
(`pip install cryptography`, listed in requirements.txt). Password auth,
the CSV engine, the mock, and the whole audit layer use the stdlib alone.

## What's in the box

| Path | What it does |
|---|---|
| `lens/mcp_client.py` | Minimal MCP client (Streamable HTTP, JSON or SSE replies, session header) |
| `lens/spotter.py` | Spotter 3 session: `create_analysis_session` → `send_session_message` → poll `get_session_updates`. Reads both the default and raw update streams |
| `lens/rest.py` | REST v2: auth token, `searchdata`, `system`, TML export |
| `lens/tokens.py` | Search-token parser; decides which filters the question actually named |
| `lens/coverage.py` | The accounting: four partitions, named causes, in-payload vs in-narration flags, semantic checks |
| `server.py` + `static/index.html` | Web panel: Ask view and Batch view (distribution + failure taxonomy) |
| `lens_mcp_server.py` | Coverage Lens as its own MCP server (stdio), wrapping Spotter's. One tool: `ask_with_coverage` |
| `day0_probe.py` | Run first on a trial. Checks auth, release, MCP tool set per api-version, what the answer stream contains, whether searchdata and TML export work |
| `relay_test.py` | A/B test with Claude: raw Spotter tools vs Lens tool. Measures how often Claude's final text keeps each exclusion |
| `mock/` | Offline stand-in for ThoughtSpot (same MCP and REST shapes) over a seeded dataset with planted flaws |
| `live/` | Live backend: real LLM agent (`live/agent.py`) + real SQL engine (`live/engine.py`, sqlite3) serving the same wire shapes (`live/live_thoughtspot.py`) |
| `tests/` | 26 tests: 15 against the mock, 11 against the live backend |

## Run it now (offline)

```
python3 server.py --mock          # http://127.0.0.1:8080
python3 -m unittest discover tests
python3 day0_probe.py --mock
```

The mock's "Spotter" is scripted by keyword. It exists to build and test the plumbing. It says nothing about Spotter's real accuracy, so never present mock numbers as findings about ThoughtSpot.

## Run it against a real agent (no ThoughtSpot needed)

Credentials come from the environment; a `.env` file at the repo root is
loaded automatically at startup (real environment variables win over the
file). Required for a live LLM:

```
GEMINI_API_KEY=...                 # free at aistudio.google.com, works with Gmail
LENS_LLM_MODEL=gemini-3.5-flash-lite   # optional; the gemini-2.5-flash default
                                       # is retired for new API keys (404)
```

```
python3 server.py --live-agent     # http://127.0.0.1:8080
```

`--live-agent` starts the bundled live backend in-process: a **real LLM** (Gemini
free tier, or any OpenAI-compatible endpoint via `OPENAI_BASE_URL`/`OPENAI_API_KEY`)
planning search-token queries, executed by a **real SQL engine** (SQLite) over the
configured dataset, served over ThoughtSpot's exact MCP + REST v2 wire shapes.
By default that dataset is the seeded retail CSVs; to use **your own data**,
add a `tables` section to your `LENS_CONFIG` file (see `config.example.json`
for the shape — CSV paths, column types, measures, optional dimension join)
and the engine, agent prompt, and probes all follow your schema. CSV paths
may be relative to the repo root or absolute. Data loads into in-memory
SQLite once at startup (about 2-3s for 200k rows, indexed automatically, so
probes stay sub-second); the practical limit is RAM — millions of rows are
fine, tens of millions need a beefy machine.

**Drop-and-ask mode:** skip the config entirely — put CSVs in a folder and
set `LENS_DATA` to it (e.g. in `.env`: `LENS_DATA=tmp_custom`). On startup
the largest CSV becomes the fact table, numeric columns become measures
(IDs and date parts excluded), and the first column shared with another CSV
becomes the join. The startup line prints exactly what it detected; restart
after swapping a CSV, then ask.
Its mistakes — unrequested filters, silent narration drops — are organic LLM
behaviour, not scripted. Without an API key it falls back to a deterministic
offline agent, so the demo can never die on stage. The badge reads
"live agent · local engine · seeded data". This mode demonstrates that Coverage
Lens is engine-agnostic: ThoughtSpot is one adapter, not a dependency.

## The accounting

Denominator = the measure under **only the filters the question named**. Filters Spotter added on its own are measured as exclusions, not scope.

| Partition | Meaning |
|---|---|
| VERIFIED | In the answer, and the scope total reconciles to a control total you supply (`anchors` in config) |
| OBSERVED | In the answer, measured by the query engine, no control total to check against |
| EXCLUDED | Left out, with a cause: `UNREQUESTED_FILTER`, `NULL_OR_UNMATCHED_GROUP_KEY`, `TOP_N_CUTOFF`, `ROW_LIMIT` |
| INCONCLUSIVE | Can't be accounted for: `FANOUT_SUSPECTED`, `NAMED_SCOPE_NOT_APPLIED`, `ANCHOR_MISMATCH`, `PROBE_FAILED`, residuals |

Each exclusion carries two flags. **In payload**: is it visible in what the MCP server returns (tokens, warnings)? **In narration**: does Spotter's answer text, the part a host like Claude relays, mention it? "Silent" means not in the narration.

Semantic checks sit beside the partitions, because coverage is not correctness:
- `MIXED_UNITS` flags only; it doesn't change the partitions.
- `FANOUT_SUSPECTED` (grouped rows sum to more than the total) demotes the included share to INCONCLUSIVE.
- `NAMED_SCOPE_NOT_APPLIED` (the question names a value, the answer has no filter for it) also demotes. This is the opposite failure: the answer covers *more* than was asked, and a denominator built from the answer's own tokens can't see it.

Every number comes from `searchdata` probes, listed under each report. No LLM computes any part of the denominator.

## Day 0 on a real ThoughtSpot instance (optional — not needed for the demo)

The demo runs without a ThoughtSpot account (see `--live-agent` above). Do this
only if a trial, developer plan, or sandbox ever lands — note the trial form
requires a business email and silently filters free-mail domains like Gmail.

1. **Get an instance:** thoughtspot.com/trial (analytics, 14 days) or the
   developer plan via developers.thoughtspot.com (free 1 year, 10 users, 25M
   rows). Your user needs the *Can download data* privilege, because Spotter 3 requires it.
2. **Load the seeded data** (optional but recommended). Upload `mock/data/orders.csv` and `mock/data/stores.csv`, and model `orders.store_id → stores.store_id` as many-to-one. Store S07 is duplicated on purpose. How ThoughtSpot handles that join is itself a result worth noting.
3. **Set credentials:**
   ```
   export TS_HOST=your-trial.thoughtspot.cloud
   export TS_USERNAME=you@example.com
   export TS_PASSWORD=...            # or TS_SECRET_KEY, or TS_TOKEN
   export TS_DATA_SOURCE_ID=<model guid>
   ```
4. **Run `python3 day0_probe.py`** and read `day0_report.json`. The answer stream is saved to `day0_stream_raw.json`. Two results decide everything after: whether the pinned endpoint lists the Spotter 3 tools, and whether `searchdata` reproduces the answer.
5. **Configure:** `cp config.example.json config.json`, then set the GUID, measures, `unit_columns`, `scope_columns`, and at least one anchor. Run `export LENS_CONFIG=config.json`.
6. **Run `python3 server.py`.** Try questions with the scope left open, then the batch.
7. **Run the relay test:** set `ANTHROPIC_API_KEY`, then `python3 relay_test.py --limit 10`. It writes `relay_report.json`.

## Use it inside Claude Desktop

Add to `claude_desktop_config.json`:

```json
"coverage-lens": {
  "command": "python3",
  "args": ["/full/path/coverage-lens/lens_mcp_server.py"],
  "env": {"TS_HOST": "...", "TS_USERNAME": "...", "TS_PASSWORD": "...",
          "TS_DATA_SOURCE_ID": "...", "LENS_CONFIG": "/full/path/config.json"}
}
```

Add `"--mock"` to `args` to try it offline.

## Deploy the panel (Render)

`render.yaml` defines a web service running `python3 server.py`, which binds `0.0.0.0:$PORT`. Set the `TS_*` variables as secrets.

## What's verified and what isn't

| Claim | Status |
|---|---|
| Spotter 3 MCP tool names, inputs, polling model, `answer_query`, raw-stream fields (`sage_query`, `warning_details`, `ambiguous_phrases`) | Verified: ThoughtSpot MCP tool reference (Spotter 3) |
| `?api-version=2026-05-01`, `/token/mcp` with Bearer + `x-ts-host` | Verified: ThoughtSpot MCP server README |
| New instances default to Spotter 3; admins can switch versions; Spotter 3 needs *Can download data* | Verified: Spotter versions docs. Whether trials follow the same default isn't stated; `day0_probe` checks |
| REST paths `auth/token/full`, `searchdata`, `system`, `metadata/tml/export`, and their field names | **Not verified this session.** From my knowledge of REST v2; `day0_probe` tests each one |
| Whether the trial meters Spotter queries | Unknown |
| Lens against a real instance | **Not run.** Everything is tested against the mock only |

## Known limits

- Additive measures only. Averages and ratios return `NO_ADDITIVE_MEASURE`.
- "Named in the question" is a value-match heuristic. Override per run with `treat_as_requested`.
- `NULL_OR_UNMATCHED_GROUP_KEY` is inferred from the gap between the filtered total and the grouped rows, when no top-N or row limit explains it.
- `NAMED_SCOPE_NOT_APPLIED` only checks the columns you list in `scope_columns`.
- The relay test's mention-check is a keyword heuristic. Claude's full text is saved so you can judge by eye.
- The MCP client uses token auth, not the OAuth flow.
