"""Coverage accounting for one Spotter answer.

The question: of the population the user asked about, how much is
reflected in the answer, what was left out and why, and was each gap
disclosed in the narration a relay host (Claude, ChatGPT) passes on?

Partitions (shares of the scoped denominator, summing to 100%):
  VERIFIED      included in the answer, and the scope total reconciles
                to an external control total (anchor)
  OBSERVED      included in the answer, measured by the query engine,
                but no external anchor to reconcile against
  EXCLUDED      left out, with a named cause
  INCONCLUSIVE  can't be accounted for, with a named cause

Coverage is not correctness. Semantic checks (fan-out, mixed units) sit
beside the partitions and can demote included value to INCONCLUSIVE, but
they don't pretend to grade the answer.

Every number here comes from searchdata (deterministic). No LLM call.
"""
import re
import sys
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, asdict

from . import intent as it
from . import tokens as tk
from .rest import RestError

TOL = 0.005  # 0.5% of the denominator
CONTRACT_CHECKS = {"RATIO_NOT_COMPUTED", "DELTA_NOT_COMPUTED"}

# Probe results are re-measurements of static warehouse data; within a demo or
# eval run the same denominator (e.g. the full-fact total) is re-scanned by
# every question. Cache probe results briefly (TTL seconds, 0 disables) so the
# first heavy question pays the scan and the rest reuse it. The reproduce-the-
# answer probe is never cached — it must always re-run the agent's own query.
_PROBE_CACHE_TTL = float(os.environ.get("LENS_PROBE_CACHE_TTL", "900"))
_probe_cache = {}
_probe_cache_lock = threading.Lock()

_REL_DATE_RE = re.compile(r"^(last|this|prior|previous|next)\s+(year|quarter|month|week)$", re.I)
_YEAR_RE = re.compile(r"\b(?:19|20)\d\d\b")
# scope-column values that are common English words: matching them as "named
# scopes" produces false positives ("a LARGE table" is not a cc_class filter)
_SCOPE_VALUE_STOP = {"large", "small", "big", "huge", "tiny", "new", "old", "high", "low",
                     "all", "every", "each", "total", "full", "empty", "many", "few",
                     "first", "last", "most", "least", "unsupported", "unknown"}
# question words that name analytical FORM, not a metric/subject of the data
_FORM_WORDS = {"share", "percentage", "percent", "proportion", "average", "total",
               "value", "order", "orders", "number", "count", "many", "much", "row",
               "rows", "table", "data", "sales", "revenue", "price",
               "top", "bottom", "year", "quarter", "month", "week", "period", "date",
               "day", "daily", "prior", "next", "this", "last", "compared",
               "compare", "comparison", "versus", "growth", "change", "increase",
               "decrease", "spike", "across", "every", "each", "all", "containing",
               "give", "show", "summarize", "summarise", "classify", "explain", "why",
               "who", "which", "what", "how", "were", "had", "did", "for", "with",
               "alongside", "attributes", "attribute", "some", "zero", "leader",
               "won", "item", "items", "catalog", "category", "categories",
               "above", "below", "under", "over", "have", "has", "do", "does",
               "are", "be", "been", "will", "would", "can", "could", "should",
               "may", "might", "must", "than", "then", "into", "out", "about"}
_CASUAL_RE = re.compile(r"\b(?:due to|because of|driven by|owing to|thanks to|as a result of)\b", re.I)
_NUM_WORD_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*(trillion|billion|million|thousand)?", re.I)
_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9, "trillion": 1e12}


def _date_columns(config, known_cols=()):
    """Columns that hold calendar periods — named in questions as '2001',
    'last year', etc. Config wins; otherwise sniff names."""
    cfg = [c for c in config.get("date_columns", []) if c]
    if cfg:
        return cfg
    out = []
    for c in known_cols:
        n = c.lower().replace("_", " ")
        if any(k in n.split() for k in ("year", "quarter", "month", "week")) or \
                any(n.endswith(k) for k in (" year", " quarter", " month", " week")):
            out.append(c)
    return out


def _is_date_col(column, date_cols):
    n = (column or "").lower().replace("_", " ")
    return any(n == d.lower().replace("_", " ") or n.endswith(" " + d.lower().replace("_", " "))
               for d in date_cols)


@dataclass
class Slice:
    partition: str
    share: float
    value: float
    cause: str = ""
    detail: str = ""
    in_payload: bool = None      # visible in the MCP answer payload (tokens / warnings)
    in_narration: bool = None    # mentioned in the text a relay host reads


@dataclass
class Report:
    question: str
    answer_title: str = ""
    answer_query: str = ""
    narration: str = ""
    measure: str = ""
    denominator_query: str = ""
    denominator_value: float = None
    requested_filters: list = field(default_factory=list)
    unrequested_filters: list = field(default_factory=list)
    slices: list = field(default_factory=list)
    checks: list = field(default_factory=list)
    spotter_warnings: list = field(default_factory=list)
    probes: list = field(default_factory=list)
    answer_columns: list = field(default_factory=list)
    answer_rows: list = field(default_factory=list)
    answer_row_count: int = 0
    intent: str = ""
    contract_check: str = "ok"
    contract_detail: str = ""
    t_value: float = None
    g_value: float = None
    walkthrough: list = field(default_factory=list)
    status: str = "ok"

    def partition_totals(self):
        out = {"VERIFIED": 0.0, "OBSERVED": 0.0, "EXCLUDED": 0.0, "INCONCLUSIVE": 0.0}
        for s in self.slices:
            out[s.partition] += s.share
        return out

    def silent_excluded_share(self):
        return sum(s.share for s in self.slices if s.partition == "EXCLUDED" and not s.in_narration)

    def to_dict(self):
        d = asdict(self)
        d["partitions"] = self.partition_totals()
        d["silent_excluded_share"] = self.silent_excluded_share()
        d["verdict"] = verdict_line(self)
        return d


STATUS_VERDICT = {
    "no_answer_query": "No audit possible: the agent returned no reproducible query.",
    "probe_failed": "Audit failed: the query engine could not run the reproduction probes.",
    "no_measure": "No denominator: the answer has no summable measure, so coverage cannot be computed.",
}


def verdict_line(rep):
    """One plain sentence on what Lens found — deterministic, like every
    other number in the report."""
    if rep.status != "ok":
        return STATUS_VERDICT.get(rep.status, "The answer could not be fully audited.")
    p = rep.partition_totals()
    inc = p["VERIFIED"] + p["OBSERVED"]
    excl, inconc = p["EXCLUDED"], p["INCONCLUSIVE"]
    silent = rep.silent_excluded_share()
    checks = {c["check"] for c in rep.checks}

    if rep.contract_check == "failed":
        line = f"Contract failed: {rep.contract_detail}"
    elif "FANOUT_SUSPECTED" in checks:
        line = "Untrusted: the grouped rows sum past the ungrouped total — a join is likely duplicating rows."
    elif checks & {"NAMED_MEASURE_NOT_APPLIED", "MISSING_REQUESTED_GROUPING",
                  "MISSING_REQUESTED_FILTER", "RANK_LIMIT_NOT_APPLIED"}:
        line = "Off target: the answer did not use the measure or breakdown your question asked for."
    elif "RATIO_NOT_COMPUTED" in checks:
        line = "Off target: you asked for a share/ratio, but the answer returned raw totals without computing it."
    elif "NAMED_SCOPE_NOT_APPLIED" in checks or "NAMED_SCOPE_UNRESOLVED" in checks:
        line = ("Scope missed: you named a value the answer has no filter for — "
                "it covers more than you asked about, so nothing in it can be priced.")
    elif silent > 0.005:
        line = (f"Silent cut: only {inc:.0%} of what you asked about is in the answer, "
                f"and {excl:.0%} went missing without the answer ever mentioning it.")
    elif excl > 0.005:
        causes = {s.cause for s in rep.slices if s.partition == "EXCLUDED"}
        if causes == {"TOP_N_CUTOFF"}:
            line = (f"Top-N cutoff: the answer includes {inc:.0%} of what you asked about; "
                    f"the remaining {excl:.0%} was cut by the requested row limit (and disclosed).")
        else:
            line = (f"Narrowed: only {inc:.0%} of what you asked about is in the answer; "
                    f"the rest was cut by filters the question didn't name (but disclosed).")
    elif inconc > 0.005:
        line = f"Unaccounted: {inconc:.0%} of what you asked about can't be reconciled by the probes."
    else:
        line = "Full coverage: everything you asked about is reflected in the answer."
    if "MIXED_UNITS" in checks:
        line += " Also: amounts mix units (e.g. currencies) without conversion."
    return line


class Prober:
    """Runs and logs every probe query so the report shows its own work."""

    def __init__(self, rest, ds, log):
        self.rest, self.ds, self.log = rest, ds, log

    def run(self, purpose, query):
        t0 = time.time()
        try:
            res = self.rest.searchdata(query, self.ds)
            self.log.append({"purpose": purpose, "query": query, "rows": len(res.rows),
                             "truncated": res.truncated})
            print(f"[probe] {time.time() - t0:.1f}s ({len(res.rows)} row(s)): {purpose}", file=sys.stderr, flush=True)
            return res
        except RestError as e:
            self.log.append({"purpose": purpose, "query": query, "error": str(e)})
            print(f"[probe] failed ({time.time() - t0:.1f}s): {purpose}: {e}", file=sys.stderr, flush=True)
            raise

    def run_cached(self, purpose, query):
        """Like run(), but reuses a recent identical probe within the TTL."""
        if _PROBE_CACHE_TTL <= 0:
            return self.run(purpose, query), False
        key = (self.ds, query)
        with _probe_cache_lock:
            hit = _probe_cache.get(key)
            if hit and time.time() - hit[0] < _PROBE_CACHE_TTL:
                res = hit[1]
                self.log.append({"purpose": purpose + " (cached)", "query": query,
                                 "rows": len(res.rows), "truncated": res.truncated})
                print(f"[probe] cached: {purpose}", file=sys.stderr, flush=True)
                return res, True
        res = self.run(purpose, query)
        with _probe_cache_lock:
            _probe_cache[key] = (time.time(), res)
        return res, False


def _pick_measure(result, toks, measures_hint):
    numeric = result.numeric_columns()
    col_tokens = [t for t in toks if t.kind == "column"]
    norm = lambda s: s.lower().replace("_", " ")
    hint = {norm(m) for m in (measures_hint or [])}
    # honor the config hint, but never let it hide the only numeric column
    pool = [t for t in col_tokens if not hint or norm(t.column) in hint] or col_tokens
    for t in pool:
        for c in numeric:
            if norm(t.column) in norm(c):
                return t, c
    if not numeric:
        # zero-row result: nothing to sniff, fall back to header-name matching
        for t in pool:
            for c in result.columns:
                if norm(t.column) in norm(c):
                    return t, c
    return None, None


def _mentions(narration, *needles):
    n = (narration or "").lower()
    return any(x and x.lower() in n for x in needles)


_SCOPE_PREP_RE = re.compile(r"\b(?:in|for|of)\s+([a-z0-9][a-z0-9 ']*?)\s*(?:\?|$)", re.I)
_SCOPE_GENERIC = {"total", "sales", "revenue", "all", "each", "every", "across", "data", "dataset"}
_SCOPE_CUT = {"do", "does", "did", "is", "are", "was", "were", "be", "been", "top", "bottom",
              "best", "worst", "highest", "lowest", "no", "not",
              "compare", "compared", "comparison", "versus", "vs", "difference"}


def _scope_phrase(question, config):
    """Extract the value the user scoped the question on ("in vehicles" -> "vehicles"),
    minus known column/measure names and generic aggregate words. Empty if none."""
    m = _SCOPE_PREP_RE.search(question or "")
    if not m:
        return ""
    words = []
    for w in tk._norm_words(m.group(1)):
        if w in _SCOPE_GENERIC or w in _SCOPE_CUT:
            break
        if re.fullmatch(r"(19|20)\d\d", w):  # years are periods, not scope values
            continue
        words.append(w)
    drop = {" ".join(tk._norm_words(c)) for c in config.get("scope_columns", [])}
    drop |= {" ".join(tk._norm_words(c)) for c in config.get("measures", [])}
    phrase = " ".join(words)
    for d in sorted((d for d in drop if d), key=len, reverse=True):
        phrase = phrase.replace(d, " ")
    return " ".join(phrase.split())


def _sql_filters(query):
    """Extract simple WHERE conditions from raw SQL as token filters, using the
    query's own aliases ('d1."D_YEAR" AS "d year"') to name them. Covers
    'col op value' and 'col IN (a, b, ...)'; returns [] for token queries."""
    sql = query or ""
    if not sql.lstrip().upper().startswith("SELECT"):
        return []
    m = re.search(r"\bWHERE\b(.+?)(?:\bGROUP\s+BY\b|\bORDER\s+BY\b|\bLIMIT\b|$)", sql, re.I | re.S)
    if not m:
        return []
    where = m.group(1)
    alias = {a.group(1).lower(): a.group(2)
             for a in re.finditer(r'"([A-Za-z_]\w*)"\s+AS\s+"([^"]+)"', sql, re.I)}
    out = []
    for col, op, val in re.findall(r'"([A-Za-z_]\w*)"\s*(=|!=|>=|<=|>|<)\s*\'?(-?[\w.]+)\'?', where):
        name = alias.get(col.lower())
        if name and re.fullmatch(r"-?\d+(\.\d+)?", val):
            out.append(tk.Token("filter", f"[{name}] {op} '{val}'", name, op, val))
    for inm in re.finditer(r'"([A-Za-z_]\w*)"\s+IN\s*\(([^)]+)\)', where, re.I):
        name = alias.get(inm.group(1).lower())
        if not name:
            continue
        items = [v.strip().strip("'\"") for v in inm.group(2).split(",")]
        items = [v for v in items if re.fullmatch(r"-?\d+(\.\d+)?", v)]
        if items:
            setval = "{" + ", ".join(items) + "}"
            out.append(tk.Token("filter", f"[{name}] = '{setval}'", name, "=", setval))
    return out


def assess(question, answer, narration, rest, config=None):
    config = config or {}
    rep = Report(question=question, answer_title=answer.title, answer_query=answer.query,
                 narration=narration, spotter_warnings=list(answer.warnings or []))
    rep.intent = it.classify(question)
    if not answer.query:
        rep.status = "no_answer_query"
        rep.slices.append(Slice("INCONCLUSIVE", 1.0, 0.0, "NO_ANSWER_QUERY",
                                "The agent returned no query to reproduce."))
        return rep
    ds = answer.data_source_id or config.get("data_source_id")
    pr = Prober(rest, ds, rep.probes)
    toks = tk.parse(answer.audit_query or answer.query)

    try:
        A, _ = pr.run_cached("reproduce the answer", answer.query)
    except RestError as e:
        rep.status = "probe_failed"
        rep.slices.append(Slice("INCONCLUSIVE", 1.0, 0.0, "PROBE_FAILED", str(e)))
        return rep
    rep.answer_columns = list(A.columns)
    rep.answer_row_count = len(A.rows)
    rep.answer_rows = [list(r) for r in A.rows[:50]]

    m_tok, m_col = _pick_measure(A, toks, config.get("measures"))
    if not m_tok:
        rep.status = "no_measure"
        rep.slices.append(Slice("INCONCLUSIVE", 1.0, 0.0, "NO_ADDITIVE_MEASURE",
                                "No summable measure in the answer, so there is no denominator to report."))
        return rep
    rep.measure = m_tok.column

    overrides = {o.lower() for o in config.get("treat_as_requested", [])}
    filters = [t for t in toks if t.is_filter]
    # In SQL mode the plan's structured spec may omit filters that live inside
    # the SQL (e.g. years in an IN clause) — recover them from the WHERE text.
    have = {(f.column.lower(), f.value) for f in filters}
    for t in _sql_filters(answer.query):
        if (t.column.lower(), t.value) not in have:
            filters.append(t)
            have.add((t.column.lower(), t.value))
    req = [t for t in filters if tk.named_in_question(t, question) or t.text.lower() in overrides]
    unreq = [t for t in filters if t not in req]
    attrs = [t for t in toks if t.kind == "column" and t is not m_tok]
    top = next((t for t in toks if t.kind == "top"), None)

    # Relative dates ("last year") can't run as probe filters; resolve them
    # against the data (max year in the column) before any probe runs, and
    # disclose the concrete value the scope was priced with.
    date_cols = _date_columns(config)
    distinct_cache = {}

    def _distinct(col):
        if col not in distinct_cache:
            res = pr.run(f"resolve relative date: values of {col}", f"[{col}]")
            distinct_cache[col] = [r[0] for r in res.rows if r and r[0] is not None]
        return distinct_cache[col]

    def _resolve(f):
        """-> (probe_token, (source, resolved_value or None if unresolvable))"""
        m = _REL_DATE_RE.match((f.value or "").strip())
        if not m or not _is_date_col(f.column, date_cols):
            return f, None
        if m.group(2).lower() != "year":  # quarter/month/week need a year anchor
            return f, (f.value.strip(), None)
        nums = []
        for v in _distinct(f.column):
            try:
                nums.append(int(float(str(v).strip())))
            except (TypeError, ValueError):
                continue
        if not nums:
            return f, (f.value.strip(), None)
        mx = max(nums)
        which = m.group(1).lower()
        y = mx if which == "this" else (mx + 1 if which == "next" else mx - 1)
        nt = tk.Token("filter", f"[{f.column}] = '{y}'", f.column, "=", str(y))
        return nt, (f.value.strip(), y)

    rel_notes, rel_unresolved = [], None
    req_r, unreq_r = [], []
    for f in req + unreq:
        nf, note = _resolve(f)
        (req_r if f in req else unreq_r).append(nf)
        if note:
            src, dst = note
            if dst is None:
                rel_unresolved = note
            else:
                rel_notes.append(f"'{src}' -> {dst}")
    if rel_unresolved:
        src, _ = rel_unresolved
        rep.slices.append(Slice("INCONCLUSIVE", 1.0, 0.0, "RELATIVE_DATE_UNRESOLVED",
                                f"The relative date '{src}' can't be resolved against the data "
                                f"(it needs a year anchor), so coverage can't be priced."))
        rep.requested_filters = [t.text for t in req_r]
        rep.unrequested_filters = [t.text for t in unreq_r]
        return rep
    if rel_notes:
        rep.checks.append({"check": "RELATIVE_DATE_RESOLVED", "severity": "low",
                           "detail": "Relative date(s) in the question were resolved against the data: "
                                     + "; ".join(rel_notes) + "."})
    req, unreq = req_r, unreq_r
    rep.requested_filters = [t.text for t in req]
    rep.unrequested_filters = [t.text for t in unreq]

    def total(purpose, extra):
        q = tk.join([m_tok] + extra)
        res, _ = pr.run_cached(purpose, q)
        col = next((c for c in res.numeric_columns() if m_tok.column.lower() in c.lower()), None)
        return (res.total(col) if col else 0.0), q

    # Every probe below is independent — run them concurrently. On a warehouse
    # backend the audit wall-time becomes one scan wave instead of the sum of
    # sequential scans (S, T, one per unrequested filter).
    # Note: a "fact total without dimension joins" probe can't be expressed in
    # the search-token grammar, and with no filters it would send byte-identical
    # SQL to S anyway. NULL/unmatched join keys instead surface soundly as the
    # T-vs-G gap (NULL_OR_UNMATCHED_GROUP_KEY) in grouped answers.
    no_filters = not (req or unreq)
    plan = [("S", "denominator: filters named in the question", req)]
    if not no_filters:
        # with filters present, T (all filters, grouping stripped) differs from S
        plan.append(("T", "answer filters, no grouping", req + unreq))
    for f in unreq:
        plan.append((f.text, f"isolate unrequested filter {f.text}", req + [f]))

    results, errors = {}, {}
    with ThreadPoolExecutor(max_workers=min(8, len(plan))) as ex:
        futs = {name: ex.submit(total, purpose, extra) for name, purpose, extra in plan}
        for name, fut in futs.items():
            try:
                results[name] = fut.result()
            except RestError as e:
                errors[name] = e
    if "S" in errors or "T" in errors:
        rep.status = "probe_failed"
        rep.slices.append(Slice("INCONCLUSIVE", 1.0, 0.0, "PROBE_FAILED",
                                str(errors.get("S") or errors.get("T"))))
        return rep
    S, s_query = results["S"]
    T, t_query = (S, s_query) if no_filters else results["T"]
    rep.denominator_query, rep.denominator_value = s_query, S
    rep.t_value = T
    G = A.total(m_col)
    rep.g_value = G

    if abs(S) < 1e-9:
        rep.slices.append(Slice("INCONCLUSIVE", 1.0, 0.0, "ZERO_DENOMINATOR",
                                f"The scoped population sums to zero — the requested filters "
                                f"({', '.join(t.text for t in req) or 'none'}) matched no rows. "
                                f"A date or value likely didn't resolve as intended."))
        return rep
    share = lambda v: v / S

    # ---- semantic checks (can demote included value) -------------------
    demote = None
    q_phrase = " " + " ".join(tk._norm_words(question)) + " "
    ans_m = " ".join(tk._norm_words(m_tok.column))
    named_measures = []
    for cm in config.get("measures", []):
        cm_norm = " ".join(tk._norm_words(cm))
        tail = cm_norm.split(" ", 1)[1] if " " in cm_norm and len(cm_norm.split(" ", 1)[0]) <= 3 else cm_norm
        if f" {cm_norm} " in q_phrase or (tail != cm_norm and f" {tail} " in q_phrase):
            named_measures.append((cm_norm, tail))
    if named_measures and not any(
            f" {nm} " in f" {ans_m} " or f" {tl} " in f" {ans_m} " for nm, tl in named_measures):
        names = ", ".join(cm for cm, _ in named_measures)
        rep.checks.append({"check": "NAMED_MEASURE_NOT_APPLIED", "severity": "high",
                           "detail": f"The question asks for {names}, but the answer measured {m_tok.column}."})
        demote = "NAMED_MEASURE_NOT_APPLIED"
    # Word-level backstop: the question mentions a word that IS a configured
    # measure's content word ("sales" in "which category is #1 in sales"), but
    # the answer's measure contains none of those words (it measured coupon amt).
    ans_words = set(tk._norm_words(m_tok.column))
    qn = tk.squash(question).lower()
    q_word_set = set(tk._norm_words(qn))
    stem_hits = set()
    for cm in config.get("measures", []):
        words = tk._norm_words(cm)
        if words and len(words[0]) <= 3:
            words = words[1:]  # drop the table prefix: "cs sales price" -> sales price
        stem_hits |= {w for w in words if w in q_word_set}
    if stem_hits and not any(w in ans_words for w in stem_hits) \
            and not any(c["check"] == "NAMED_MEASURE_NOT_APPLIED" for c in rep.checks):
        rep.checks.append({"check": "NAMED_MEASURE_NOT_APPLIED", "severity": "high",
                           "detail": f"The question is about '{sorted(stem_hits)[0]}', but the answer "
                                     f"measured {m_tok.column}."})
        demote = demote or "NAMED_MEASURE_NOT_APPLIED"
    wants_rank = bool(re.search(r"\b(?:top|bottom)\s+\d+\b|#\s*\d+\b", qn, re.I))
    wants_group = bool(re.search(r"\bby\s+[a-z]", qn))
    # a dimension named as the subject ("compare category sales…") implies a
    # grouping even when the question never says "by"
    mentioned_dims = [c for c in config.get("scope_columns", [])
                      if set(tk._norm_words(c)) and set(tk._norm_words(c)) <= q_word_set]
    if not attrs and (wants_rank or wants_group or mentioned_dims):
        if mentioned_dims and not (wants_rank or wants_group):
            detail = (f"The question is about {', '.join(mentioned_dims)}, but the answer "
                      f"returned a single ungrouped total.")
        else:
            missing = "ranking and grouping" if (wants_rank and wants_group) else (
                "ranking" if wants_rank else "grouping")
            detail = f"The question asks for a {missing}, but the answer returned a single ungrouped total."
        rep.checks.append({"check": "MISSING_REQUESTED_GROUPING", "severity": "high", "detail": detail})
        demote = demote or "MISSING_REQUESTED_GROUPING"
    if wants_rank and not top:
        rep.checks.append({"check": "RANK_LIMIT_NOT_APPLIED", "severity": "high",
                           "detail": "The question asks for a top/bottom N, but the answer's query has no row limit."})
        demote = demote or "RANK_LIMIT_NOT_APPLIED"
    named_period = bool(_YEAR_RE.search(qn)) or bool(
        re.search(r"\b(?:last|this|prior|previous|next)\s+(?:year|quarter|month|week)\b", qn))
    if date_cols and named_period and not any(_is_date_col(f.column, date_cols) for f in filters):
        rep.checks.append({"check": "MISSING_REQUESTED_FILTER", "severity": "high",
                           "detail": "The question names a period, but the answer has no filter on any "
                                     "date column — it covers every period."})
        demote = demote or "MISSING_REQUESTED_FILTER"
    wants_ratio = rep.intent == it.SHARE_OF_TOTAL or bool(
        re.search(r"\b(ratio|average)\b", qn, re.I))
    q_sql = (answer.query or "").upper()
    computed_ratio = bool(re.search(r"\bAVG\s*\(|RATIO_TO_REPORT|PERCENT_RANK|CUME_DIST|/", q_sql))
    if wants_ratio and not computed_ratio:
        rep.checks.append({"check": "RATIO_NOT_COMPUTED", "severity": "high",
                           "detail": "The question asks for a share, ratio, or average, but the query "
                                     "returned raw totals without computing one."})
        demote = demote or "RATIO_NOT_COMPUTED"
    if re.search(r"\bhow many\b", qn) and not re.search(r"\bCOUNT\s*\(", q_sql) \
            and not any(k in m_tok.column for k in ("count", "number", "qty", "quantity")):
        rep.checks.append({"check": "HOW_MANY_NOT_COUNTED", "severity": "medium",
                           "detail": f"The question asks how many, but the answer summed {m_tok.column} "
                                     f"instead of counting."})
    if rep.intent == it.DELTA_COMPARISON:
        distinct_periods = set()
        for f in filters:
            if not (f.column and f.value):
                continue
            if f.value.strip().startswith("{"):
                distinct_periods |= {(f.column.lower(), v.strip())
                                     for v in f.value.strip("{}").split(",") if v.strip()}
            else:
                distinct_periods.add((f.column.lower(), f.value))
        computed_delta = (len(distinct_periods) >= 2
                          or bool(re.search(r"LAG\s*\(|LEAD\s*\(|RATIO_TO_REPORT|OVER\s*\(", q_sql)))
        if not computed_delta:
            rep.checks.append({"check": "DELTA_NOT_COMPUTED", "severity": "high",
                               "detail": "The question asks for a comparison/growth, but the query "
                                         "compares nothing (no two-period filter and no delta computation)."})
            demote = demote or "DELTA_NOT_COMPUTED"
    for check in rep.checks:
        if check["check"] in CONTRACT_CHECKS:
            rep.contract_check = "failed"
            rep.contract_detail = check["detail"]
    if G > T + TOL * abs(S) and not (T < 0 and G <= 0):
        over = G - T
        rep.checks.append({"check": "FANOUT_SUSPECTED", "severity": "high",
                           "detail": f"Grouped rows sum to {G:,.0f} but the ungrouped total is {T:,.0f}. "
                                     f"A join is likely duplicating rows; the answer overstates by {over:,.0f}."})
        demote = "FANOUT_SUSPECTED"
    for ucol in config.get("unit_columns", []):
        if any(a.column.lower() == ucol.lower() for a in attrs):
            continue
        try:
            res = pr.run(f"unit check: distinct {ucol}", tk.join(
                [tk.Token("column", f"[{ucol}]", ucol), m_tok] + req + unreq))
            i = next((k for k, c in enumerate(res.columns) if ucol.lower() in c.lower()), None)
            vals = sorted({str(r[i]) for r in res.rows if i is not None and r[i] is not None})
            if len(vals) > 1:
                # Flag, don't demote: units are a correctness problem, not a coverage one.
                rep.checks.append({"check": "MIXED_UNITS", "severity": "high",
                                   "detail": f"{m_tok.column} sums across {len(vals)} values of {ucol} "
                                             f"({', '.join(vals[:5])}) without converting.",
                                   "in_narration": _mentions(narration, *vals)})
        except RestError:
            rep.checks.append({"check": "UNIT_CHECK_FAILED", "severity": "low", "detail": ucol})
    # The opposite failure: the question named a value, Spotter applied no filter for it,
    # so the answer (and our denominator, built from its tokens) covers more than was asked.
    q_words = " " + " ".join(tk._norm_words(question)) + " "
    filtered_cols = {f.column.lower() for f in filters if f.column}
    all_scope_vals = set()
    scope_cols = [c for c in config.get("scope_columns", []) if c.lower() not in filtered_cols]

    def _probe(scol):
        try:
            res, _ = pr.run_cached(f"scope check: values of {scol}", f"[{scol}]")
            return scol, res, None
        except RestError as e:
            return scol, None, e

    if scope_cols:
        workers = min(8, len(scope_cols))
        scope_results = list(ThreadPoolExecutor(max_workers=workers).map(_probe, scope_cols))
    else:
        scope_results = []
    for scol, res, err in scope_results:
        if err:
            continue
        vals = {str(r[0]) for r in res.rows if r and r[0] not in (None, "")}
        all_scope_vals |= {" ".join(tk._norm_words(v)) for v in vals}
        named = [v for v in vals
                 if " ".join(tk._norm_words(v)) not in _SCOPE_VALUE_STOP
                 and (" " + " ".join(tk._norm_words(v)) + " ") in q_words]
        if named:
            rep.checks.append({"check": "NAMED_SCOPE_NOT_APPLIED", "severity": "high",
                               "detail": f"The question names {scol} '{named[0]}' but the answer has no {scol} filter, "
                                         f"so it covers more than was asked."})
            demote = demote or "NAMED_SCOPE_NOT_APPLIED"
    # Fallback pass: the question scopes on a value ("in vehicles", "for india") that
    # exists in NO scope column, and the answer applied no filter for it -> the answer
    # silently covers more than was asked, with no data value to match against.
    scope_phrase = _scope_phrase(question, config)
    if scope_phrase and scope_phrase not in all_scope_vals \
            and not any(scope_phrase in " ".join(tk._norm_words(f.value)) for f in filters):
        rep.checks.append({"check": "NAMED_SCOPE_UNRESOLVED", "severity": "high",
                           "detail": f"The question scopes on '{scope_phrase}', which matches no value in any scope "
                                     f"column, and the answer has no filter for it — it covers more than was asked."})
        demote = demote or "NAMED_SCOPE_UNRESOLVED"
    if answer.ambiguous_phrases:
        rep.checks.append({"check": "AMBIGUOUS_PHRASES", "severity": "medium",
                           "detail": ", ".join(map(str, answer.ambiguous_phrases))})
    # Subject the schema doesn't have: the question names a thing ("margin",
    # "feedback") that is no measure or dimension here, so the agent necessarily
    # answered with a substitute and the substitution should be disclosed.
    known_words = set()
    for src in (config.get("measures", []), config.get("scope_columns", []),
                config.get("columns", []), date_cols):
        for c in src:
            known_words |= set(tk._norm_words(c))
    filter_vals = {" ".join(tk._norm_words(f.value)) for f in filters}

    def _singular(w):
        if w.endswith("ies") and len(w) > 3:
            return w[:-3] + "y"
        return w[:-1] if w.endswith("s") and len(w) > 3 else w

    missing_subject = []
    for w in sorted(q_word_set):
        if len(w) < 2 or w.isdigit() or w in _FORM_WORDS or w in known_words or w in filter_vals:
            continue
        if w in all_scope_vals or _singular(w) in all_scope_vals or _singular(w) in known_words:
            continue  # a data value or a plural of a known column, not a missing subject
        missing_subject.append(w)
    if missing_subject:
        rep.checks.append({"check": "MEASURE_NOT_IN_SCHEMA", "severity": "medium",
                           "detail": f"'{missing_subject[0]}' (named in the question) isn't a measure or "
                                     f"dimension in this model; the agent answered with {m_tok.column} instead."})
    # Narration vs. result: figures cited in the prose must exist in the answer's
    # own numbers (or the totals derived from them), and causal explanations are
    # unverifiable from any query. Magnitudes compare — signs in prose vary.
    row_nums = [float(v) for r in A.rows for v in r
                if isinstance(v, (int, float)) and not isinstance(v, bool)]
    row_nums += [G, T, S]
    unmatched = []
    for m in _NUM_WORD_RE.finditer(narration or ""):
        try:
            n = float(m.group(1).replace(",", ""))
        except ValueError:
            continue
        if m.group(2):
            n *= _SCALE[m.group(2).lower()]
        if n < 1000 or 1900 <= n <= 2100:
            continue  # counts and years aren't ledger figures
        if not any(abs(abs(n) - abs(rv)) <= max(abs(rv) * 0.01, 1.0) for rv in row_nums):
            unmatched.append(n)
    if unmatched:
        rep.checks.append({"check": "NARRATION_NUMBER_MISMATCH", "severity": "medium",
                           "detail": f"The narration cites {len(unmatched)} figure(s) not present in the "
                                     f"answer's numbers, e.g. {unmatched[0]:,.0f}."})
    if _CASUAL_RE.search(narration or ""):
        rep.checks.append({"check": "NARRATION_CAUSAL", "severity": "low",
                           "detail": "The narration gives a causal explanation the query result cannot verify."})

    # ---- included -------------------------------------------------------
    included = min(G, T) if demote == "FANOUT_SUSPECTED" else G
    anchor = _match_anchor(config.get("anchors", []), m_tok.column, req)
    if demote:
        rep.slices.append(Slice("INCONCLUSIVE", share(included), included, demote,
                                "Included in the answer, but a semantic check failed, so its value can't be trusted as shown."))
    elif anchor is not None:
        if abs(anchor - S) <= TOL * abs(S):
            rep.slices.append(Slice("VERIFIED", share(included), included, "ANCHOR_RECONCILED",
                                    f"Scope total reconciles to control total {anchor:,.0f}."))
        else:
            rep.slices.append(Slice("INCONCLUSIVE", share(included), included, "ANCHOR_MISMATCH",
                                    f"Scope total {S:,.0f} vs control total {anchor:,.0f}."))
    else:
        rep.slices.append(Slice("OBSERVED", share(included), included, "NO_ANCHOR",
                                "Measured by the query engine; no control total to reconcile against."))

    # ---- excluded by filters the question didn't name -------------------
    u_parts_info = []
    U = S - T
    if abs(U) > TOL * abs(S) and unreq:
        parts = []
        for f in unreq:
            if f.text in errors:
                parts.append((f, 0.0))  # isolation probe failed: other filters split the gap
                continue
            v, _ = results[f.text]
            parts.append((f, max(S - v, 0.0)))
        tot = sum(p for _, p in parts) or 1.0
        for f, p in parts:
            v = U * p / tot
            if abs(v) <= TOL * abs(S):
                continue
            u_parts_info.append((f.text, share(v), v))
            rep.slices.append(Slice(
                "EXCLUDED", share(v), v, "UNREQUESTED_FILTER",
                f"The agent applied {f.text}; the question didn't name it.",
                in_payload=True, in_narration=_mentions(narration, f.value)))

    # ---- gap between filtered total and what the answer shows -----------
    # D = T - G is a set identity (the kept vs. the cut), so it books with
    # either sign: bottom-N on a negative measure has G > T, and the excluded
    # complement must still be accounted for.
    d_info = None
    D = T - G
    fanout_explains = G > T + TOL * abs(S) and not (T < 0 and G <= 0)
    if abs(D) > TOL * abs(S) and not fanout_explains:
        if A.truncated:
            cause, det = "ROW_LIMIT", f"Answer returned {len(A.rows)} rows; more exist."
            payload = bool(answer.warnings)
            narr = _mentions(narration, "partial", "limit", "truncat", "subset", "first ")
        elif top:
            cause, det = "TOP_N_CUTOFF", f"{top.text} keeps only the leading groups."
            payload, narr = True, _mentions(narration, "top", top.value)
        elif attrs:
            names = ", ".join(a.column for a in attrs)
            cause = "NULL_OR_UNMATCHED_GROUP_KEY"
            det = f"Rows with no value for {names} (null, or no match in the join) drop out of the grouping."
            payload = False
            narr = _mentions(narration, "null", "missing", "unknown", "unassigned", "no " + attrs[0].column.lower())
        else:
            cause, det, payload, narr = "UNEXPLAINED_GAP", "Gap between filtered total and answer.", False, False
        part = "EXCLUDED" if cause != "UNEXPLAINED_GAP" else "INCONCLUSIVE"
        if cause == "TOP_N_CUTOFF" and ("top" in qn or "bottom" in qn):
            narr = True  # the user asked for a cutoff; that's scope, not a silent drop
        d_info = (cause, D, det)
        rep.slices.append(Slice(part, share(D), D, cause, det, in_payload=payload, in_narration=narr))

    # ---- residual -------------------------------------------------------
    resid = 1.0 - sum(s.share for s in rep.slices)
    if abs(resid) > TOL:
        rep.slices.append(Slice("INCONCLUSIVE", resid, resid * S, "UNEXPLAINED_RESIDUAL",
                                "Shares don't close; probes disagree with each other."))

    # ---- walkthrough: how this answer was measured -----------------------
    def _f(x):
        return f"{x:,.2f}"

    wt = [{
        "title": "Reproduce the answer (G)",
        "body": f"Re-ran the agent's query on the engine and summed the returned "
                f"'{m_col}' rows: G = {_f(G)}. The answer's own numbers, re-measured.",
        "query": answer.query,
    }, {
        "title": "Build your scope — the denominator S",
        "body": f"Kept only the filters you named ({', '.join(t.text for t in req) or 'none — the whole population'}) "
                f"and summed the same measure: S = {_f(S)}. This is everything your question refers to.",
        "query": s_query,
    }, {
        "title": "Strip grouping & limits — filtered total T",
        "body": f"Applied all of the answer's filters but removed GROUP BY / ORDER BY / LIMIT: T = {_f(T)}. "
                f"If T is smaller than S, the agent narrowed the population on its own.",
        "query": t_query,
    }]
    if u_parts_info:
        desc = "; ".join(f"'{txt}' removed {sh * 100:.1f}%" for txt, sh, _ in u_parts_info)
        wt.append({"title": f"Gap 1 — filters you didn't name (S - T = {_f(S - T)})",
                   "body": f"The answer applied filters the question never named. Isolating each one: {desc}. "
                           f"This value is booked as EXCLUDED (UNREQUESTED_FILTER)."})
    if d_info:
        cause, dv, det = d_info
        wt.append({"title": f"Gap 2 — the answer's shape (T - G = {_f(dv)})",
                   "body": f"The returned rows sum to less than the filtered total. Classified as {cause}: {det}"})
    fired = [c for c in rep.checks if c["check"] not in ("UNIT_CHECK_FAILED", "UNJOINED_CHECK_FAILED")]
    if fired:
        wt.append({"title": "Semantic & intent checks",
                   "body": " ".join(f"{c['check']}: {c['detail']}" for c in fired)})
    wt.append({"title": "Disclosure check",
               "body": f"Compared the agent's written text against every exclusion: "
                       f"{rep.silent_excluded_share() * 100:.1f}% of the excluded value is never mentioned — silent."})
    p = rep.partition_totals()
    wt.append({"title": "Verdict",
               "body": f"REFLECTED {(p['VERIFIED'] + p['OBSERVED']) * 100:.1f}% · EXCLUDED {p['EXCLUDED'] * 100:.1f}% · "
                       f"INCONCLUSIVE {p['INCONCLUSIVE'] * 100:.1f}%. {verdict_line(rep)}"})
    for i, step in enumerate(wt, 1):
        step["icon"] = str(i)
    rep.walkthrough = wt
    return rep


def _match_anchor(anchors, measure, req_filters):
    want = {(t.column.lower(), t.value.lower()) for t in req_filters if t.column}
    for a in anchors:
        if a.get("measure", "").lower() != measure.lower():
            continue
        have = {(k.lower(), str(v).lower()) for k, v in (a.get("filters") or {}).items()}
        if have == want:
            return float(a["value"])
    return None
