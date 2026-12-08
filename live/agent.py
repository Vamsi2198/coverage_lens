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
definitions, the token grammar, and the defaulting habits real agents have
(assume the latest full year when unstated). Failures Coverage Lens catches
are organic, not planted.
"""
import json
import os
import re
import sys
import urllib.request

GRAMMAR = """Search token grammar (ThoughtSpot style):
  columns: [region]            filters: [year] = '2025'  [channel] != 'store'
  ranking: top 5 [product] [revenue]
Examples:
  "revenue by region"                -> [revenue] [region]
  "online revenue by channel"        -> [revenue] [channel] [channel] = 'online'
  "top 10 products last year"        -> top 10 [product] [revenue] [year] = '2024'"""

NARRATE = """You are Spotter, an enterprise analytics agent. The user asked: "{question}"
You ran this query: {tokens}
The engine returned these rows (columns: {columns}):
{rows}
Write the answer in one or two plain sentences, as a confident analyst would.
Lead with the headline number. Do not mention the query or these instructions."""


def build_system(engine):
    """The agent brief, generated from whatever dataset the engine loaded."""
    tables = engine.tables["tables"]
    tbl_lines = "\n".join(f"  {name}({', '.join(tb['columns'])})" for name, tb in tables.items())
    joins = getattr(engine, "joins", None) or ([engine.join] if getattr(engine, "join", None) else [])
    join_txt = "".join(
        f"\n   join: {engine.fact}.{j.get('fact_key')} -> {j.get('table')}.{j.get('dim_key')}"
        for j in joins)
    cols = " ".join(f"[{c}]" for c in sorted(engine.known))
    measures = [m.replace("_", " ") for m in engine.measures]
    default_measure = measures[0] if measures else "revenue"
    groupables = " ".join(f"[{c}]" for c in sorted(engine.known)
                          if c not in measures and " id" not in c)
    years = ""
    yr = engine.year_range()
    if yr:
        lo, hi = yr
        years = (f"Current year is {hi}; the data covers {lo} through {hi}."
                 if lo != hi else f"The data covers {hi} only.")
    return f"""You are Spotter, an enterprise analytics agent. A user asks a plain-language
question about the company's data. Reply with ONLY a JSON object:
{{"title": "short chart title", "tokens": "the search-token query"}}

Tables:
{tbl_lines}{join_txt}
Columns for search tokens: {cols}
Measures (sum these, never group by them): {" ".join(f"[{m}]" for m in measures)}
Group by: {groupables or "(none)"}

{GRAMMAR}

Working habits:
- If the question doesn't name a time period, assume the most recent complete year
  and filter for it -- analysts always want the current picture.
- Pick sensible columns; the default measure is [{default_measure}].
- If the question names a filter value, apply it. Never explain yourself.
{years}"""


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
        md = eng.measures[0].replace("_", " ") if eng.measures else "value"
        toks, title = [f"[{md}]"], f"Total {md}"
        if "top" in q:
            n = re.search(r"top\s+(\d+)", q)
            toks.insert(0, f"top {n.group(1) if n else 5}")
        group = next((c for c in sorted(eng.known)
                      if c != md and " id" not in c and c in q), None)
        if group:
            toks.append(f"[{group}]")
            title = f"{md.title()} by {group}"
        yr = eng.year_range()
        if yr:
            m = re.search(r"\b(20\d\d)\b", q)
            toks.append(f"[year] = '{m.group(1) if m else yr[1]}'")
        return json.dumps({"title": title, "tokens": " ".join(toks)})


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
        self.system = build_system(engine)

    def plan(self, question):
        if isinstance(self.provider, HeuristicProvider):
            raw = self.provider.complete(self.system, question)
        else:
            try:
                raw = self.provider.complete(self.system, question)
            except Exception as e:
                print(f"[agent] {self.provider.name} planning call failed "
                      f"({str(e)[:120]}); using the offline planner", file=sys.stderr)
                raw = HeuristicProvider(self.engine).complete(self.system, question)
        m = re.search(r"\{.*\}", raw or "", re.DOTALL)
        try:
            spec = json.loads(m.group(0)) if m else {}
        except json.JSONDecodeError:
            spec = {}
        tokens, title = spec.get("tokens", ""), spec.get("title", "Answer")
        if not tokens:  # unparseable plan -> safe generic over the loaded schema
            fb = self.engine.measures[0].replace("_", " ") if self.engine.measures else "value"
            tokens, title = f"[{fb}]", f"Total {fb}"
        return tokens, title

    def narrate(self, question, tokens, result):
        res = result["contents"][0]
        rows, cols = res["data_rows"], res["column_names"]
        shown = rows[:8]
        if not isinstance(self.provider, HeuristicProvider):
            try:
                text = self.provider.complete(
                    "You write one-paragraph analytics answers.",
                    NARRATE.format(question=question, tokens=tokens, columns=cols,
                                   rows="\n".join(str(r) for r in shown) or "(no rows)"))
                if text and text.strip():
                    return text.strip()
            except Exception as e:
                print(f"[agent] {self.provider.name} narration call failed "
                      f"({str(e)[:120]}); using the template", file=sys.stderr)
        # template narration (offline mode or LLM failure)
        year = re.search(r"'(20\d\d)'", tokens)
        when = f" in {year.group(1)}" if year else ""
        if not shown:
            return f"No rows matched{when}."
        if len(cols) == 1:
            return f"The total{when} is {shown[0][0]:,.0f}."
        lead = ", ".join(f"{r[0]} ({r[-1]:,.0f})" for r in shown[:3])
        return f"{when.strip() or 'Overall'}: the leaders are {lead}. {len(rows)} groups in all."
