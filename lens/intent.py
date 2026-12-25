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

Delta vs. cross-sectional "compare": "compare category sales across all
channels" asks for a breakdown, not a period-over-period delta. A delta needs
time/cohort markers: two years, vs/versus/growth/change language, "compared to",
or "how did ... compare to ...". Bare "compare" alone is not a delta.
"""
import re

from .tokens import squash

RANKED_SLICE = "RANKED_SLICE"
SHARE_OF_TOTAL = "SHARE_OF_TOTAL"
DELTA_COMPARISON = "DELTA_COMPARISON"
SCALAR_AGGREGATE = "SCALAR_AGGREGATE"

_SHARE_RE = re.compile(r"\b(share|percentage|percent|proportion|concentration)\b", re.I)
_DELTA_WORDS_RE = re.compile(
    r"\b(yoy|vs\.?|versus|growth|delta|change|increase|decrease|decline|rise|drop|"
    r"prior period|prior year|previous year|over time|year over year|week over week|"
    r"month over month|compared? to)\b", re.I)
_TWO_YEARS_RE = re.compile(r"\b(?:19|20)\d\d\b[^.?]*\b(?:19|20)\d\d\b", re.I)
_COMPARE_WITH_RE = re.compile(r"\bcompare\b[^.?]*\b(?:to|with|against)\b|\bhow did\b", re.I)
_RANK_RE = re.compile(r"(?:\b(?:top|bottom|worst|best)\s+\d+\b)|(?:#\s*\d+\b)", re.I)


def classify(question):
    q = squash(question)
    if _SHARE_RE.search(q):
        return SHARE_OF_TOTAL
    if _DELTA_WORDS_RE.search(q) or _TWO_YEARS_RE.search(q) or _COMPARE_WITH_RE.search(q):
        return DELTA_COMPARISON
    if _RANK_RE.search(q):
        return RANKED_SLICE
    return SCALAR_AGGREGATE
