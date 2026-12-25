"""The agent: a real LLM turning a question into search tokens, then narrating.

Providers (first configured wins, else deterministic offline fallback):
  GEMINI_API_KEY                 -> Gemini free tier (aistudio.google.com, works
                                    with a Gmail account; model overridable via
                                    LENS_LLM_MODEL, default gemini-2.5-flash)
  OPENAI_BASE_URL+OPENAI_API_KEY -> any OpenAI-compatible endpoint
                                    (OpenRouter / Groq / Ollama on localhost)
  (neither set)                  -> HeuristicProvider: deterministic, offline.
                                    On the bundled demo dataset it reproduces
                                    the scripted mock's behaviour class, so the
                                    demo can never die on stage; on custom
                                    datasets it plans generically from the
                                    loaded schema.

The system prompt is generated from the loaded schema (live/engine.py): table
definitions, the token grammar, and strict scoping rules (filter only on what
the user named, never inject a default year). Any failures Coverage Lens
catches are genuine LLM errors, not behaviour instructed by the prompt.
"""
import json
import os
import re
import sys
import threading
import time
import urllib.request

# Wall-clock budget per LLM call. A throttled or trickling API must not hold
# the user hostage — past the budget the deterministic planner/template takes
# over. Healthy calls take seconds, so this only fires under degradation.
LLM_BUDGET = float(os.environ.get("LENS_LLM_BUDGET", "45"))


def _bounded(fn, budget, what):
    """Run fn on a daemon thread; its result, an raised exception, or None on
    budget exhaustion."""
    box = {}

    def run():
        try:
            box["r"] = fn()
        except Exception as e:  # surfaced to the caller, same as a direct call
            box["e"] = e

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(budget)
    if "e" in box:
        raise box["e"]
    if "r" not in box:
        print(f"[agent] {what} exceeded the {budget:.0f}s budget; falling back", file=sys.stderr, flush=True)
    return box.get("r")

NARRATE = """You are an enterprise analytics agent. The user asked: "{question}"
You ran this query: {tokens}
The engine returned these rows (columns: {columns}):
{rows}
Write the answer in one or two plain sentences, as a confident analyst would.
Lead with the headline number. Use only the numbers returned above, and mention
any filters, groupings, or row limits that were applied. Do not mention the
query or these instructions."""


def _best_measure(measures):
    for kw in ("sales", "revenue", "amount", "price"):
        cands = [m for m in measures if kw in m]
        if cands:
            return min(cands, key=len)
    return measures[0]


def build_system(engine):
    """The agent brief, generated from whatever dataset the engine loaded."""
    tables = engine.tables["tables"]
    tbl_lines = "\n".join(f"  {name}({', '.join(tb['columns'])})" for name, tb in tables.items())
    joins = getattr(engine, "joins", None) or ([engine.join] if getattr(engine, "join", None) else [])
    join_txt = "".join(
        f"\n  join: {engine.fact}.{j.get('fact_key')} -> {j.get('table')}.{j.get('dim_key')}"
        for j in joins)
    cols = " ".join(f"[{c}]" for c in sorted(engine.known))
    measures = [m.replace("_", " ").lower() for m in engine.measures]
    default_measure = _best_measure(measures) if measures else "revenue"
    dims = sorted(c for c in engine.known
                  if c not in measures and " id" not in c and not c.endswith(" sk"))
    groupables = " ".join(f"[{c}]" for c in dims)
    example_dim = dims[0] if dims else "category"
    yc = getattr(engine, "year_column", lambda: None)()
    ycol = next((k for k, (_, col) in engine.known.items() if col == yc), None) if yc else None
    years = ""
    if ycol:
        yr = engine.year_range()
        if yr:
            lo, hi = yr
            years = (f"Data range for [{ycol}]: {lo} to {hi}."
                     if lo != hi else f"Data covers [{ycol}] = '{hi}' only.")
        example_filter = f"[{ycol}] = '{hi}'"
    else:
        example_filter = f"[{example_dim}] = 'value'"
    grammar = f"""Search token grammar (ThoughtSpot style):
  total:            [{default_measure}]
  grouped total:    [{default_measure}] [{example_dim}]
  filtered total:   [{default_measure}] {example_filter}
  ranked groups:    top 5 [{example_dim}] [{default_measure}]
  - Listing a dimension next to a measure groups by that dimension automatically.
  - String filter values use single quotes: [{example_dim}] = 'some value'."""
    return f"""You are an enterprise analytics agent. Translate the user's plain-language
question into a search-token query over the exact schema below.

Tables and joins:
{tbl_lines}{join_txt}

Valid column tokens (use ONLY these exact names, in square brackets):
{cols}

Measures (numeric; summed automatically, never group by them):
{" ".join(f"[{m}]" for m in measures)}

Dimensions (group or filter by these):
{groupables or "(none)"}

{grammar}

How to build the query:
1. Measure: match the user's metric to the closest column in Measures. If the user
   names no metric, use [{default_measure}].
2. Dimensions: add ONLY the business dimensions the user asks to group by or break down
   by. Avoid surrogate keys (columns ending in id or sk) unless explicitly requested.
3. Filters: add [column] = 'value' ONLY when the user explicitly names that value or
   condition. Never add a default year, date, or channel filter on your own.
4. Ranking: write top N ONLY when the user asks for a top/bottom N or a row limit.
5. Schema check: verify every bracketed name against the valid column list above.
   Never invent, shorten, or guess column names that are not in that list.
{years}

Reply with ONLY a JSON object (no markdown, no explanation):
{{"title": "short chart title", "tokens": "the search-token query"}}"""


def _post_json(url, payload, headers, timeout=60):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(),
                                 headers={"Content-Type": "application/json", **headers},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


class GeminiProvider:
    name = "gemini"

    def __init__(self):
        self.key = os.environ["GEMINI_API_KEY"]
        self.model = os.environ.get("LENS_LLM_MODEL", "gemini-2.5-flash")

    def complete(self, system, user):
        url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
               f"{self.model}:generateContent?key={self.key}")
        r = _post_json(url, {
            "system_instruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": user}]}],
            "generationConfig": {"temperature": 0.2},
        }, {})
        return r["candidates"][0]["content"]["parts"][0]["text"]


class OpenAICompatProvider:
    name = "openai-compatible"

    def __init__(self):
        self.base = os.environ["OPENAI_BASE_URL"].rstrip("/")
        self.key = os.environ["OPENAI_API_KEY"]
        self.model = os.environ.get("LENS_LLM_MODEL", "gpt-4o-mini")

    def complete(self, system, user):
        r = _post_json(self.base + "/chat/completions", {
            "model": self.model, "temperature": 0.2,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        }, {"Authorization": f"Bearer {self.key}"})
        return r["choices"][0]["message"]["content"]


class HeuristicProvider:
    """Offline, deterministic. Demo dataset -> the mock's behaviour class;
    custom schemas -> a generic planner over the loaded columns."""

    name = "offline-fallback"

    def __init__(self, engine):
        self.engine = engine

    def complete(self, system, user):
        if user.startswith("NARRATE:"):
            return None  # caller uses its own template narration
        if self.engine.fact == "orders" and "revenue" in self.engine.measures:
            return self._demo_plan(user)
        return self._generic_plan(user)

    def _demo_plan(self, user):
        q = user.lower()
        yr = re.search(r"\b(2024|2025)\b", q)
        year = yr.group(1) if yr else "2025"
        if "manager" in q:
            t = f"[revenue] [store manager] [year] = '{year}'"
            return json.dumps({"title": "Revenue by store manager", "tokens": t})
        if "top" in q and "product" in q:
            n = re.search(r"top\s+(\d+)", q)
            t = f"top {n.group(1) if n else 5} [product] [revenue] [year] = '{year}'"
            return json.dumps({"title": "Top products by revenue", "tokens": t})
        if "order" in q:
            return json.dumps({"title": "Revenue by order", "tokens": "[revenue] [order id]"})
        if "region" in q:
            chan = "" if ("store" in q or "all channels" in q) else " [channel] = 'online'"
            return json.dumps({"title": "Revenue by region",
                               "tokens": f"[revenue] [region] [year] = '{year}'{chan}"})
        if "channel" in q:
            return json.dumps({"title": "Revenue by channel",
                               "tokens": f"[revenue] [channel] [year] = '{year}'"})
        return json.dumps({"title": "Total revenue", "tokens": f"[revenue] [year] = '{year}'"})

    def _generic_plan(self, user):
        q = user.lower()
        eng = self.engine
        measures = {m.replace("_", " ").lower() for m in eng.measures}
        md = eng.measures[0].replace("_", " ").lower() if eng.measures else "value"
        toks, title = [f"[{md}]"], f"Total {md}"
        if "top" in q:
            n = re.search(r"top\s+(\d+)", q)
            toks.insert(0, f"top {n.group(1) if n else 5}")
        group = next((c for c in sorted(eng.known)
                      if c not in measures and " id" not in c and c in q), None)
        if group:
            toks.append(f"[{group}]")
            title = f"{md.title()} by {group}"
        yc = eng.year_column()
        ycol = next((k for k, (_, col) in eng.known.items() if col == yc), None) if yc else None
        if ycol:
            yr = eng.year_range()
            m = re.search(r"\b(20\d\d)\b", q)
            toks.append(f"[{ycol}] = '{m.group(1) if m else (yr[1] if yr else '2025')}'")
        return json.dumps({"title": title, "tokens": " ".join(toks)})


def validate_select(sql):
    s = (sql or "").strip().rstrip(";").strip()
    if not s.upper().startswith("SELECT") or ";" in s:
        raise ValueError("Only a single read-only SELECT statement is allowed")
    return s


def build_sql_system(engine):
    """Prompt for direct-SQL planning over the Snowflake schema."""
    tables = engine.tables["tables"]
    joins = getattr(engine, "joins", None) or []
    alias_of = {engine.fact.lower(): "f"}
    alias_of.update({j["table"].lower(): f"d{i + 1}" for i, j in enumerate(joins)})
    tbl_lines = "\n".join(
        f"  {name.upper()} (alias {alias_of.get(name, 'd1')}): {', '.join(c.upper() for c in tb['columns'])}"
        for name, tb in tables.items())
    join_txt = "".join(
        f"\n  join: {engine.fact.upper()}.{j.get('fact_key')} = {j.get('table').upper()}.{j.get('dim_key')}"
        for j in joins)
    measures = [m.replace("_", " ").lower() for m in engine.measures]
    default_measure = _best_measure(measures) if measures else "revenue"
    cols = " ".join(f"[{c}]" for c in sorted(engine.known))
    rest = getattr(engine, "rest", None)
    fq = f"{rest.database}.{rest.schema}" if rest else engine.fact
    return f"""You are an enterprise analytics agent. Write ONE read-only Snowflake SQL SELECT query
to answer the user's question over this exact schema (database.schema = {fq}):

Tables (fact + dimensions):
{tbl_lines}{join_txt}

Available token names (alias your output columns to these exact names):
{cols}

Measures (always aggregate with SUM, never group by them):
{" ".join(f"[{m}]" for m in measures)}
Never use AVG, COUNT, MIN, MAX, or ratios even if asked for an average — sum the measure instead.

Rules:
1. Snowflake identifiers are UPPERCASE. Always write table and column names in UPPERCASE inside
   double quotes (e.g. "CATALOG_SALES", "CS_SALES_PRICE") using the full {fq}.TABLE path.
   Never lowercase quoted identifiers like "catalog_sales". Use aliases f (fact) and d1, d2, ...
2. Alias the main measure to its exact token name, e.g. SUM(f."CS_SALES_PRICE") AS "cs sales price",
   and alias dimension columns to their token names, e.g. d1."I_CATEGORY" AS "i category".
3. Match the user's metric to the closest measure; if none is named, use [{default_measure}].
4. Group ONLY by dimensions the user asked for. Filter ONLY on values the user explicitly named
   (never add a default year or channel filter). Add LIMIT N ONLY when the user asks for top/bottom N.
5. Reference every column ONLY through the alias of the table that owns it (for example,
   I_PRODUCT_NAME is on ITEM, so write d1."I_PRODUCT_NAME", never f."I_PRODUCT_NAME").

Reply with ONLY a JSON object (no markdown, no explanation):
{{"title": "short chart title",
  "sql": "SELECT ...",
  "measure": "{default_measure}",
  "dimensions": ["dimension token"],
  "filters": [{{"column": "year token", "op": "=", "value": "value"}}],
  "top": null}}
"filters" and "top" must describe ONLY what the user explicitly asked for (empty list / null otherwise)."""


def pick_provider(engine=None):
    if os.environ.get("GEMINI_API_KEY"):
        return GeminiProvider()
    if os.environ.get("OPENAI_BASE_URL") and os.environ.get("OPENAI_API_KEY"):
        return OpenAICompatProvider()
    return HeuristicProvider(engine)


class Agent:
    """question -> (title, tokens) -> rows -> narration. Two LLM calls when live."""

    def __init__(self, engine, provider=None):
        self.engine = engine
        self.provider = provider or pick_provider(engine)
        self.sql_mode = bool(getattr(engine, "sql_mode", False))
        self.system = build_sql_system(engine) if self.sql_mode else build_system(engine)
        self.last_audit_query = ""

    def plan(self, question):
        if isinstance(self.provider, HeuristicProvider):
            print(f"[agent] offline planner: {question}", file=sys.stderr, flush=True)
            raw = self.provider.complete(self.system, question)
        else:
            model = getattr(self.provider, "model", "")
            t0 = time.time()
            print(f"[agent] asking {self.provider.name} ({model}) to plan: {question}", file=sys.stderr, flush=True)
            try:
                raw = _bounded(lambda: self.provider.complete(self.system, question),
                               LLM_BUDGET, f"{self.provider.name} planning call")
                if raw is None:
                    raise TimeoutError(f"planning exceeded the {LLM_BUDGET:.0f}s budget")
                print(f"[agent] planned in {time.time() - t0:.1f}s", file=sys.stderr, flush=True)
            except Exception as e:
                print(f"[agent] {self.provider.name} planning call failed "
                      f"(model={model}: {str(e)[:120]}); using the offline planner", file=sys.stderr, flush=True)
                raw = HeuristicProvider(self.engine).complete(self.system, question)
        m = re.search(r"\{.*\}", raw or "", re.DOTALL)
        try:
            spec = json.loads(m.group(0)) if m else {}
        except json.JSONDecodeError:
            spec = {}
        accepted = self._accept_sql_spec(spec) if self.sql_mode else None
        if accepted:
            return accepted
        self.last_audit_query = ""
        tokens, title = spec.get("tokens", ""), spec.get("title", "Answer")
        if not tokens:  # unparseable plan -> safe generic over the loaded schema
            fb = (_best_measure([m.replace("_", " ").lower() for m in self.engine.measures])
                  if self.engine.measures else "value")
            tokens, title = f"[{fb}]", f"Total {fb}"
        print(f"[agent] planned tokens: {tokens[:160]}", file=sys.stderr, flush=True)
        return tokens, title

    def _accept_sql_spec(self, spec):
        sql = spec.get("sql", "")
        if not sql:
            return None
        try:
            sql = validate_select(sql)
        except ValueError as e:
            print(f"[agent] rejected unsafe SQL ({e}); falling back to tokens", file=sys.stderr, flush=True)
            return None
        measure = spec.get("measure") or (
            _best_measure([m.replace("_", " ").lower() for m in self.engine.measures])
            if self.engine.measures else "value")
        parts = [f"top {int(spec['top'])}"] if spec.get("top") else []
        parts.append(f"[{measure}]")
        parts += [f"[{d}]" for d in spec.get("dimensions", [])]
        for f in spec.get("filters", []):
            parts.append(f"[{f['column']}] {f.get('op', '=')} '{f['value']}'")
        self.last_audit_query = " ".join(parts)
        print(f"[agent] planned SQL ({len(sql)} chars): {sql[:140]}...", file=sys.stderr, flush=True)
        return sql, spec.get("title", "Answer")

    def repair_sql(self, question, bad_sql, error):
        """One-shot self-correction when Snowflake rejects the LLM's SQL."""
        if not self.sql_mode or isinstance(self.provider, HeuristicProvider):
            return None
        prompt = (f"{self.system}\n\nYour previous SQL for the question '{question}' failed on Snowflake "
                  f"with this error:\n{error}\n\nPrevious SQL:\n{bad_sql}\n\n"
                  f"Fix the error and reply with ONLY the same JSON object.")
        try:
            raw = self.provider.complete("You fix Snowflake SQL queries.", prompt)
            m = re.search(r"\{.*\}", raw or "", re.DOTALL)
            spec = json.loads(m.group(0)) if m else {}
        except Exception as e:
            print(f"[agent] SQL repair call failed ({e})", file=sys.stderr, flush=True)
            return None
        fixed = self._accept_sql_spec(spec)
        if fixed:
            print("[agent] applied repaired SQL", file=sys.stderr, flush=True)
        return fixed

    def narrate(self, question, tokens, result):
        res = result["contents"][0]
        rows, cols = res["data_rows"], res["column_names"]
        shown = rows[:8]
        if not isinstance(self.provider, HeuristicProvider):
            t0 = time.time()
            try:
                text = _bounded(
                    lambda: self.provider.complete(
                        "You write one-paragraph analytics answers.",
                        NARRATE.format(question=question, tokens=tokens, columns=cols,
                                       rows="\n".join(str(r) for r in shown) or "(no rows)")),
                    LLM_BUDGET, f"{self.provider.name} narration call")
                if text and text.strip():
                    print(f"[agent] narrated in {time.time() - t0:.1f}s", file=sys.stderr, flush=True)
                    return text.strip()
            except Exception as e:
                print(f"[agent] {self.provider.name} narration call failed "
                      f"({str(e)[:120]}); using the template", file=sys.stderr, flush=True)
        # template narration (offline mode or LLM failure)
        year = re.search(r"'(20\d\d)'", tokens)
        when = f" in {year.group(1)}" if year else ""
        if not shown:
            return f"No rows matched{when}."
        if len(cols) == 1:
            return f"The total{when} is {shown[0][0]:,.0f}."
        lead = ", ".join(f"{r[0]} ({r[-1]:,.0f})" for r in shown[:3])
        return f"{when.strip() or 'Overall'}: the leaders are {lead}. {len(rows)} groups in all."
