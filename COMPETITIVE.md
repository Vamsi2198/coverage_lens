# Coverage Lens vs the market (October 2026)

The claim: no shipping product, in any camp, does what Coverage Lens does —
a deterministic, per-answer accounting of what share of the asked-about
population the answer reflects, what was excluded and why, and whether the
narration a relay host passes on disclosed it. Market scan supports the claim
(search for "answer coverage / denominator attestation / silent-exclusion
detection" returns no product).

The market splits into three camps. Each solves a *different* trust problem.

## Camp 1 — Agentic analytics vendors (the answers)

| Product | Their trust mechanism | What they can't tell you |
|---|---|---|
| ThoughtSpot Spotter | Editable search tokens; Spotter Semantics; no published accuracy % | Tokens verify the *interpretation*, live in the TS UI, and don't travel through MCP |
| Snowflake Cortex Analyst / CoWork | "90%+ SQL accuracy" (internal 150-question benchmark, Aug 2024); refuses out-of-scope questions; Cortex Sense runtime context | A benchmark average, not a per-answer number; refusal is binary — no coverage reporting on the answers it *does* give |
| Databricks Genie (Genie One, June 2026) | "32% → 90%+" (internal benchmark, May 2026); 84.5% BIRD with ontology; Unity Catalog permissions | Documented verbatim as "nondeterministic"; accuracy is a curation statistic, not per-answer evidence |
| Microsoft Power BI Copilot / Fabric data agents | Grounded via Fabric IQ; honors the signed-in user's permissions | Permissions tell you what you *may* see, not what the answer *left out* |
| Tableau Agent / Looker (Gemini) | Semantic-model grounding (LookML/Tableau semantics) | Same class: interpretation aids, no denominator accounting |

Every camp-1 vendor quotes an **average accuracy number from an internal
benchmark**. None can attach a per-answer, reproducible figure to the answer a
CFO is reading right now. Reviewers describe the shared failure mode as
"fluent, confident, wrong answers that burn user trust."

## Camp 2 — AI eval / observability (the judges)

| Product | What it evaluates | Why it doesn't cover this |
|---|---|---|
| Galileo (Luna-2), Patronus (Glider/Lynx), Arize Phoenix/AX, LangSmith, Braintrust | Traces, hallucination, faithfulness, toxicity, prompt injection — via LLM-as-judge or small judge models | Probabilistic *text* judging: "does the answer match its context?" They never recompute against the source data, so they cannot see an exclusion the context doesn't mention. A judge can't flag a missing 33% it never saw. |

The distinction is fundamental: camp 2 asks *"is this text faithful?"* —
Coverage Lens asks *"of what the user asked about, how much is in this text?"*
One needs an LLM judge; the other needs SQL. Only one of those is auditable.

## Camp 3 — Data observability (the pipelines)

Monte Carlo, Anomalo, Sifflet et al. monitor freshness, volume, schema, and
distribution anomalies in *pipelines*. They operate below the answer layer:
a perfectly healthy pipeline still produces an agent answer that silently
drops 30% of the population through an unrequested filter.

## Where Coverage Lens is better — the four structural edges

1. **Deterministic, not probabilistic.** Every number comes from query-engine
   probes against the source; no LLM participates in the accounting. The
   output is reproducible and audit-grade — the one property benchmark claims
   and LLM judges both lack.
2. **Per-answer, not per-benchmark.** "90% accurate on our eval set" vs
   "this answer reflects 27% of what you asked about, and here is why."
   Executives need the second; the market only sells the first.
3. **Travels with the answer.** Wrapped as an MCP server itself, the coverage
   report rides inside the payload Claude/ChatGPT relay — closing the gap
   where every camp-1 vendor's trust cues fall off (their own UI).
4. **Engine-agnostic, therefore complementary.** It measures Spotter, Genie,
   Cortex, or any NLQ engine through the same probes. That's why it belongs
   *inside* a platform like ThoughtSpot rather than competing with it — and
   why it maps to the Open Semantic Interchange bet: cross-platform semantics
   need cross-platform attestation.

## Where it is NOT better (say this first in the room)

- Not an analytics engine, not a governance enforcement layer, not a full
  observability platform. It is the missing **attestation layer** — a
  complement to all three camps, not a replacement.
- Coverage ≠ correctness: an answer can be fully covered and still wrong
  (semantic checks — fan-out, mixed units, named-scope — sit beside the
  partitions for exactly this reason).
- Today it scores additive measures only; ratios and averages need numerator/
  denominator decomposition before the same accounting applies.

## The one-line version for the interview

"Everyone in the market sells an accuracy *claim*. Coverage Lens ships
accuracy *evidence* — deterministic, per-answer, and delivered on every
surface the answer travels to."
