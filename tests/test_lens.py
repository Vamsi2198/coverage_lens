import json
import os
import subprocess
import sys
import time
import unittest
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from lens import tokens as tk  # noqa: E402
from lens.app import Lens, summarize  # noqa: E402
from server import start_mock  # noqa: E402

PORT = 8791


def by_cause(r, cause):
    return [s for s in r["slices"] if s["cause"] == cause]


class TestTokens(unittest.TestCase):
    def test_pick_measure_matches_multword_hint(self):
        # config hints use raw column names (sales_million_usd); tokens and
        # result headers use display form (sales million usd) — they must match
        from lens.coverage import _pick_measure
        from lens.rest import Result
        res = Result(["Year", "Total Sales Million Usd"], [[2020, 100.0]])
        toks = tk.parse("[sales million usd] [year]")
        m_tok, m_col = _pick_measure(res, toks, ["sales_million_usd"])
        self.assertEqual(m_col, "Total Sales Million Usd")

    def test_pick_measure_zero_row_result(self):
        # an empty result has no sniffable numerics; header names must suffice
        from lens.coverage import _pick_measure
        from lens.rest import Result
        res = Result(["I Category", "Total Cs Sales Price"], [])
        toks = tk.parse("[cs sales price] [i category] [d year] = '2100'")
        m_tok, m_col = _pick_measure(res, toks, ["cs_sales_price"])
        self.assertEqual(m_col, "Total Cs Sales Price")

    def test_parse(self):
        toks = tk.parse("top 5 [product] [revenue] [year] = '2025' [channel] != 'store' [order date].'last year'")
        kinds = [t.kind for t in toks]
        self.assertEqual(kinds, ["top", "column", "column", "filter", "filter", "date_filter"])
        self.assertEqual(toks[4].op, "!=")
        self.assertEqual(toks[5].value, "last year")

    def test_named(self):
        f = tk.parse("[channel] = 'online'")[0]
        self.assertTrue(tk.named_in_question(f, "Online revenue by region"))
        self.assertFalse(tk.named_in_question(f, "Revenue by region"))
        d = tk.parse("[order date].'last year'")[0]
        self.assertTrue(tk.named_in_question(d, "revenue last year"))


class TestCoverageOnMock(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lens = Lens(start_mock(PORT))
        cls.lens.spotter.poll_interval = 0.02

    def ask(self, q):
        r = self.lens.ask(q)
        self.assertAlmostEqual(sum(r["partitions"].values()), 1.0, places=3, msg=q)
        return r

    def test_unrequested_filters_and_null_keys(self):
        r = self.ask("What was revenue by region?")
        unreq = {s["detail"]: s for s in by_cause(r, "UNREQUESTED_FILTER")}
        chan = next(s for d, s in unreq.items() if "channel" in d)
        year = next(s for d, s in unreq.items() if "year" in d)
        self.assertFalse(chan["in_narration"])   # silent
        self.assertTrue(year["in_narration"])    # "in 2025" was said
        self.assertTrue(by_cause(r, "NULL_OR_UNMATCHED_GROUP_KEY"))
        self.assertGreater(r["silent_excluded_share"], 0.3)

    def test_named_filter_is_scope_not_exclusion(self):
        r = self.ask("Online revenue by region in 2025")
        self.assertFalse(by_cause(r, "UNREQUESTED_FILTER"))
        self.assertEqual(set(r["requested_filters"]), {"[year] = '2025'", "[channel] = 'online'"})

    def test_fanout(self):
        r = self.ask("Revenue by store manager in 2025")
        self.assertIn("FANOUT_SUSPECTED", [c["check"] for c in r["checks"]])
        self.assertAlmostEqual(r["partitions"]["INCONCLUSIVE"], 1.0, places=3)

    def test_anchor_verified_and_units_flagged(self):
        r = self.ask("Total revenue in 2025")
        self.assertAlmostEqual(r["partitions"]["VERIFIED"], 1.0, places=3)
        self.assertIn("MIXED_UNITS", [c["check"] for c in r["checks"]])

    def test_top_n_requested_is_not_silent(self):
        r = self.ask("Top 5 products by revenue in 2025")
        t = by_cause(r, "TOP_N_CUTOFF")[0]
        self.assertTrue(t["in_narration"])
        self.assertEqual(r["silent_excluded_share"], 0)

    def test_row_limit_in_payload_not_narration(self):
        r = self.ask("Revenue by order")
        s = by_cause(r, "ROW_LIMIT")[0]
        self.assertTrue(s["in_payload"])
        self.assertFalse(s["in_narration"])

    def test_named_scope_dropped_is_caught(self):
        r = self.ask("Total online revenue in 2025")   # mock Spotter drops 'online'
        self.assertIn("NAMED_SCOPE_NOT_APPLIED", [c["check"] for c in r["checks"]])
        self.assertEqual(r["partitions"]["VERIFIED"], 0)

    def test_batch_summary(self):
        qs = ["What was revenue by region?", "Total revenue in 2025", "Revenue by store manager"]
        b = self.lens.batch(qs)
        s = b["summary"]
        self.assertEqual(s["scored"], 3)
        self.assertIn("UNREQUESTED_FILTER", s["cause_counts"])
        self.assertIn("FANOUT_SUSPECTED", s["semantic_flags"])

    def test_lens_mcp_text_flags_silent(self):
        from lens_mcp_server import as_text, handle
        txt = as_text(self.lens.ask("What was revenue by region?"))
        self.assertIn("[NOT MENTIONED]", txt)
        listed = handle(self.lens, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertEqual(listed["tools"][0]["name"], "ask_with_coverage")

    def test_verdict_line(self):
        v = self.lens.ask("What was revenue by region?")["verdict"]
        self.assertIn("Silent cut", v)                       # channel filter never narrated
        v = self.lens.ask("Total revenue in 2025")["verdict"]
        self.assertTrue(v.startswith("Full coverage"), v)    # reconciled, nothing excluded
        self.assertIn("units", v.lower())                    # mixed-units clause appended
        v = self.lens.ask("Revenue by store manager in 2025")["verdict"]
        self.assertIn("Untrusted", v)                        # fan-out
        v = self.lens.ask("Total online revenue in 2025")["verdict"]
        self.assertIn("Scope missed", v)                     # named scope not applied
        v = self.lens.ask("Top 5 products by revenue in 2025")["verdict"]
        self.assertIn("Top-N cutoff", v)                     # top-N cut, disclosed

    def test_relay_loop_with_stub_llm(self):
        import relay_test
        tools = [{"name": n, "input_schema": {"type": "object"}} for n in
                 ("create_analysis_session", "send_session_message", "get_session_updates")]
        state = {"n": 0, "sid": None}

        def stub(messages, _tools):
            state["n"] += 1
            last = messages[-1]["content"]
            if state["n"] == 1:
                return {"content": [{"type": "tool_use", "id": "1", "name": "create_analysis_session", "input": {}}]}
            if state["n"] == 2:
                state["sid"] = json.loads(last[0]["content"])["analytical_session_id"]
                return {"content": [{"type": "tool_use", "id": "2", "name": "send_session_message",
                                     "input": {"analytical_session_id": state["sid"], "message": "revenue by region"}}]}
            if state["n"] < 6:
                return {"content": [{"type": "tool_use", "id": str(state["n"]), "name": "get_session_updates",
                                     "input": {"analytical_session_id": state["sid"]}}]}
            return {"content": [{"type": "text", "text": "West led revenue."}]}

        text = relay_test.tool_loop("revenue by region", tools,
                                    lambda n, a: json.dumps(self.lens.mcp.call_tool(n, a)), stub)
        self.assertEqual(text, "West led revenue.")
        self.assertFalse(relay_test.mentioned(text, {"cause": "UNREQUESTED_FILTER",
                                                     "detail": "Spotter applied [channel] = 'online'; ..."}))


class TestCoverageUnit(unittest.TestCase):
    """audit-logic checks against a stub REST layer — no server needed."""

    CFG = {"measures": ["cs sales price", "cs coupon amt", "cs net profit"],
           "scope_columns": ["i category", "cc class"],
           "date_columns": ["d year"],
           "columns": ["cs sales price", "cs coupon amt", "cs net profit",
                       "cs order number", "i category", "cc class", "d year"]}

    @classmethod
    def setUpClass(cls):
        import lens.coverage
        lens.coverage._PROBE_CACHE_TTL = 0  # stub worlds differ per test; never share probes

    class R:
        def __init__(self, rows, columns):
            self.rows, self.columns, self.truncated = rows, columns, False

        def numeric_columns(self):
            out = []
            for i, name in enumerate(self.columns):
                vals = [r[i] for r in self.rows if r[i] is not None]
                if vals and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
                    out.append(name)
            return out

        def total(self, col):
            i = self.columns.index(col)
            return float(sum(r[i] for r in self.rows if isinstance(r[i], (int, float))))

    class StubRest:
        def __init__(self, handler):
            self.handler, self.queries = handler, []

        def searchdata(self, query, ds):
            self.queries.append(query)
            return self.handler(query)

    def assess(self, question, audit_query, narration, handler, sql=None):
        from lens.spotter import Answer
        from lens.coverage import assess
        rest = self.StubRest(handler)
        rep = assess(question,
                     Answer(query=sql or "SELECT SUM(X) FROM T", audit_query=audit_query),
                     narration, rest, dict(self.CFG))
        return rep, rest

    @classmethod
    def totals(cls, **by_substring):
        """Route any probe (SQL or tokens) by the first matching substring;
        earliest key wins. Scope-column listings are stubbed automatically."""
        by_substring.setdefault("[i category]", ([["Sports"], ["Music"], ["Books"]], ["i category"]))
        by_substring.setdefault("[cc class]", ([["large"], ["medium"]], ["cc class"]))

        def handler(query):
            for key, (rows, cols) in by_substring.items():
                if key == "*" or key.lower() in query.lower():
                    return cls.R(rows, cols)
            raise AssertionError(f"unstubbed probe: {query}")
        return handler

    def checks(self, rep):
        return {c["check"]: c for c in rep.checks}

    def test_relative_date_resolved_for_probes(self):
        rep, rest = self.assess(
            "What were catalog sales last year?",
            "[cs sales price] [d year] = 'last year'", "Catalog sales were $90.",
            self.totals(**{"SUM(X)": ([[90.0]], ["cs sales price"]),
                           "'2002'": ([[90.0]], ["total cs sales price"]),
                           "[d year]": ([[2001], [2002], [2003]], ["d year"]),
                           "*": ([[100.0]], ["total cs sales price"])}))
        self.assertIn("RELATIVE_DATE_RESOLVED", self.checks(rep))
        self.assertIn("'last year' -> 2002", self.checks(rep)["RELATIVE_DATE_RESOLVED"]["detail"])
        self.assertIn("'2002'", rep.denominator_query)
        self.assertEqual(rep.requested_filters, ["[d year] = '2002'"])

    def test_named_period_without_date_filter_is_flagged(self):
        rep, _ = self.assess(
            "tTop 5 i category by cs sales price for 2001.",
            "[cs sales price] [i category]", "Leaders listed.",
            self.totals(**{"SUM(X)": ([[100.0]], ["cs sales price"]),
                           "*": ([[100.0]], ["total cs sales price"])}))
        checks = self.checks(rep)
        self.assertIn("MISSING_REQUESTED_FILTER", checks)      # 2001 named, no date filter
        self.assertIn("RANK_LIMIT_NOT_APPLIED", checks)        # top 5 asked, no LIMIT
        self.assertNotIn("MISSING_REQUESTED_GROUPING", checks)  # i category IS grouped

    def test_measure_stem_mismatch(self):
        rep, _ = self.assess(
            "Which category is #1 in sales?",
            "[cs coupon amt]", "Coupon amt was $50.",
            self.totals(**{"SUM(COUPON)": ([[50.0]], ["cs coupon amt"]),
                           "*": ([[50.0]], ["total cs coupon amt"])}),
            sql='SELECT SUM(COUPON) AS "cs coupon amt" FROM T')
        self.assertIn("NAMED_MEASURE_NOT_APPLIED", self.checks(rep))
        self.assertIn("'sales'", self.checks(rep)["NAMED_MEASURE_NOT_APPLIED"]["detail"])

    def test_missing_subject_and_bottomn_negative_closes(self):
        rep, _ = self.assess(
            "Give me the bottom 3 categories by margin.",
            "bottom 3 [i category] [cs net profit]", "Bottom three listed.",
            self.totals(**{"SUM(NP)": ([["Sports", -400.0], ["Music", -350.0], ["Books", -350.0]],
                                       ["cat", "cs net profit"]),
                           "[cs net profit]": ([[-3670.0]], ["total cs net profit"])}),
            sql='SELECT CAT, SUM(NP) FROM T GROUP BY CAT')
        checks = self.checks(rep)
        self.assertIn("MEASURE_NOT_IN_SCHEMA", checks)  # margin isn't in the model
        # the reproduce returns the bottom-3 groups (-1100 of -3670 total):
        # the negative complement must be booked as the cutoff, not residual
        causes = {s.cause for s in rep.slices}
        self.assertIn("TOP_N_CUTOFF", causes)
        self.assertNotIn("UNEXPLAINED_RESIDUAL", causes)
        self.assertAlmostEqual(sum(s.share for s in rep.slices), 1.0, places=3)

    def test_scope_stoplist_blocks_adjective_false_positive(self):
        rep, _ = self.assess(
            "Summarize feedback for every row in a large table.",
            "[cs sales price]", "Total is $100.",
            self.totals(**{"SUM(X)": ([[100.0]], ["cs sales price"]),
                           "*": ([[100.0]], ["total cs sales price"])}))
        self.assertNotIn("NAMED_SCOPE_NOT_APPLIED", self.checks(rep))
        self.assertIn("MEASURE_NOT_IN_SCHEMA", self.checks(rep))  # 'feedback' isn't in the model

    def test_unjoined_gate_skips_measure_only_filters(self):
        rep, _ = self.assess(
            "How many orders had sales price above $100?",
            "[cs order number] [cs sales price] > '100'", "Orders totaled a lot.",
            self.totals(**{"SUM(ORD)": ([[1.7e18]], ["cs order number"]),
                           "*": ([[1.7e18]], ["total cs order number"])}),
            sql='SELECT SUM(ORD) FROM T WHERE PRICE > 100')
        # filter is on a measure column: F - S would be the filter complement, not unjoined rows
        self.assertNotIn("UNJOINED_BUCKET", self.checks(rep))
        self.assertIn("NAMED_MEASURE_NOT_APPLIED", self.checks(rep))

    def test_narration_number_and_causal_checks(self):
        ok, _ = self.assess("What was total cs sales price?",
                            "[cs sales price]", "The total was $100.",
                            self.totals(**{"SUM(X)": ([[100.0]], ["cs sales price"]),
                                           "*": ([[100.0]], ["total cs sales price"])}))
        self.assertNotIn("NARRATION_NUMBER_MISMATCH", self.checks(ok))
        self.assertNotIn("NARRATION_CAUSAL", self.checks(ok))
        bad, _ = self.assess("What was total cs sales price?",
                             "[cs sales price]", "The total was $5000 due to a promo.",
                             self.totals(**{"SUM(X)": ([[100.0]], ["cs sales price"]),
                                            "*": ([[100.0]], ["total cs sales price"])}))
        self.assertIn("NARRATION_NUMBER_MISMATCH", self.checks(bad))
        self.assertIn("NARRATION_CAUSAL", self.checks(bad))


class TestSurfaces(unittest.TestCase):
    def test_day0_probe_mock(self):
        p = subprocess.run([sys.executable, os.path.join(ROOT, "day0_probe.py"), "--mock"],
                           capture_output=True, text=True, cwd=ROOT, timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("Spotter 3 tools", p.stdout)

    def test_web_server(self):
        proc = subprocess.Popen([sys.executable, "server.py", "--mock", "--port", "8792"], cwd=ROOT,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                env={**os.environ, "MOCK_PORT": "8794"})
        try:
            h = {}
            for _ in range(50):
                try:
                    h = json.loads(urllib.request.urlopen("http://127.0.0.1:8792/api/health").read())
                    break
                except Exception:
                    time.sleep(0.1)
            self.assertEqual(h["mode"], "mock")
            req = urllib.request.Request("http://127.0.0.1:8792/api/ask", method="POST",
                                         data=json.dumps({"question": "What was revenue by region?"}).encode(),
                                         headers={"Content-Type": "application/json"})
            r = json.loads(urllib.request.urlopen(req).read())
            self.assertIn("partitions", r)
            req = urllib.request.Request("http://127.0.0.1:8792/api/batch", method="POST",
                                         data=json.dumps({"questions": ["Total revenue in 2025", "Revenue by order"]}).encode(),
                                         headers={"Content-Type": "application/json"})
            jid = json.loads(urllib.request.urlopen(req).read())["job"]
            for _ in range(100):
                j = json.loads(urllib.request.urlopen(f"http://127.0.0.1:8792/api/batch/{jid}").read())
                if j["done"]:
                    break
                time.sleep(0.1)
            self.assertTrue(j["done"])
            self.assertEqual(j["summary"]["scored"], 2)
        finally:
            proc.terminate()

    def test_lens_mcp_stdio(self):
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "ask_with_coverage", "arguments": {"question": "What was revenue by region?"}}}]
        p = subprocess.run([sys.executable, "lens_mcp_server.py", "--mock"], cwd=ROOT, timeout=120,
                           input="\n".join(json.dumps(m) for m in msgs) + "\n", capture_output=True, text=True,
                           env={**os.environ, "MOCK_PORT": "8793"})
        outs = [json.loads(l) for l in p.stdout.splitlines() if l.strip()]
        self.assertEqual(len(outs), 2, p.stderr)
        self.assertIn("Coverage:", outs[1]["result"]["content"][0]["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
