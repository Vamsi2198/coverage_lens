# Verification & Go-Live Checklist

Verified in sandbox, 2026-10-23. Mock and live-agent modes fully exercised.
ThoughtSpot access attempted but unavailable (trial form filtered the email);
the demo no longer depends on it.

## The demo path — live-agent mode (no ThoughtSpot account needed)

```
export GEMINI_API_KEY=...        # free at aistudio.google.com (works with Gmail)
python3 server.py --live-agent   # http://127.0.0.1:8080
```

A real LLM plans the queries, a real SQL engine (SQLite) executes them, served
over ThoughtSpot's exact MCP + REST v2 wire shapes. Its mistakes are organic
LLM behaviour, not scripted. Without an API key a deterministic offline agent
takes over, so the demo cannot die on stage. The badge reads
"live agent · local engine · seeded data" — say what the engine is, plainly.

Demo script: open-scope question first ("What was revenue by region?" ->
73% excluded, 33% silent), then "Total revenue in 2025" (-> VERIFIED 100%
against the control total), then the batch tab (distribution + failure
taxonomy), then the same question through `ask_with_coverage` in Claude
Desktop to show trust travelling with the answer.

## Boxes ticked (verified by running, not reading)

| # | Box | Status |
|---|-----|--------|
| 1 | Full test suite: 26/26 pass (`python3 -m unittest discover tests`) | PASS |
| 2 | Day-0 probe: 12/12 checks pass against mock AND against live backend | PASS |
| 3 | Ask flow: question -> agent session -> answer tokens -> coverage report | PASS (27% reflected / 73% excluded / 33% silent on "What was revenue by region?") |
| 4 | Four partitions with named causes + in-payload / in-narration flags | PASS (UNREQUESTED_FILTER x2, NULL_OR_UNMATCHED_GROUP_KEY, OBSERVED/NO_ANCHOR) |
| 5 | VERIFIED partition live: anchor reconciles "Total revenue in 2025" to 100% | PASS (ANCHOR_RECONCILED) |
| 6 | Semantic checks (MIXED_UNITS, FANOUT_SUSPECTED, NAMED_SCOPE_NOT_APPLIED) | PASS (fanout caught on store-manager question -> demoted to INCONCLUSIVE) |
| 7 | Batch mode: async job + distribution + failure taxonomy + silent-exclusion count | PASS |
| 8 | MCP-on-MCP wrapper: `ask_with_coverage` over stdio, relay-safe text output | PASS (works in both mock and live-agent mode) |
| 9 | Denominator is deterministic: 7 logged `searchdata` probes per answer, no LLM in accounting | PASS |
| 10 | Live SQL engine equivalence: SQLite executor matches Python executor on 10 query shapes | PASS (fan-out, null-drop, row-limit all identical) |
| 11 | Agent robustness: unparseable LLM output falls back safely; narration uses real numbers | PASS |
| 12 | Honest framing: UI badge names the engine per mode; README bars presenting mock numbers as Spotter findings | PASS |
| 13 | Real ThoughtSpot hosted MCP endpoint reachable; version-pinned URL shape confirmed | PASS (400 without auth, as expected) |

## Optional — only if ThoughtSpot access ever lands

Not required for the demo. Worth doing if the hiring team offers a sandbox,
or a trial/developer-plan signup ever gets through (both need a business
email; the /trial form filtered Gmail with no response):

1. Upload `mock/data/orders.csv` and `mock/data/stores.csv` (Data -> Utilities
   -> Upload CSV), join orders.store_id -> stores.store_id many-to-one,
   create a Model, copy its GUID.
2. Set TS_HOST, TS_USERNAME, TS_PASSWORD (or TS_TOKEN), TS_DATA_SOURCE_ID.
3. Run `python3 day0_probe.py` — it confirms whether the instance exposes the
   Spotter 3 MCP tools and whether searchdata works with your privileges.
4. Fill `config.json` from `config.example.json` (measures, unit_columns,
   scope_columns, one anchor = 2025 revenue control total), then
   `python3 server.py` (no flag = ThoughtSpot mode).

## Demo-room guardrails

- Say what the engine is: a real LLM + SQLite on a seeded dataset, measured
  live. Never present mock or live-agent numbers as findings about Spotter.
- Frame: "silent exclusion is the sin, not exclusion itself" (coverage != correctness).
- The engine-agnostic line is the strength: "ThoughtSpot is one adapter, not a
  dependency — the same probes measure any agentic analytics engine."
- If a ThoughtSpot sandbox lands later, confirm the instance's Spotter version
  in the UI before naming "Spotter 3" on stage.
