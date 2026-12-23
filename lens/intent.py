"""Deterministic question-intent classifier (no LLM).

Classifies the analytical FORM a question asks for, so Coverage Lens can check
the question's contract in addition to its volume coverage:

  RANKED_SLICE     "Top 5 categories by sales"           -> expects ORDER BY + LIMIT N
  SHARE_OF_TOTAL   "What share of sales do the top 5     -> expects an explicit
                    represent?"                            percentage/ratio output
  DELTA_COMPARISON "How did 2001 compare to 2000?"       -> expects two cohorts +
                                                            a delta/ratio metric
  SCALAR_AGGREGATE "Total sales" / "sales for Sports"   -> expects one scoped sum

Heuristics are intentionally simple and keyword-based; document known fuzziness.
"""
import re

RANKED_SLICE = "RANKED_SLICE"
SHARE_OF_TOTAL = "SHARE_OF_TOTAL"
DELTA_COMPARISON = "DELTA_COMPARISON"
SCALAR_AGGREGATE = "SCALAR_AGGREGATE"

_SHARE_RE = re.compile(r"\b(share|percentage|percent|proportion|concentration)\b", re.I)
_DELTA_RE = re.compile(
    r"\b(compare|comparison|yoy|vs\.?\b|versus|growth|delta|change|increase|decrease|prior period|prior year)\b",
    re.I)
_RANK_RE = re.compile(r"\b(?:top|bottom|worst|best)\s+\d+\b", re.I)


def classify(question):
    q = question or ""
    if _SHARE_RE.search(q):
        return SHARE_OF_TOTAL
    if _DELTA_RE.search(q):
        return DELTA_COMPARISON
    if _RANK_RE.search(q):
        return RANKED_SLICE
    return SCALAR_AGGREGATE
