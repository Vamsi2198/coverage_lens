"""Tests for the live backend: SQL engine equivalence, agent planning,
and Coverage Lens end-to-end against the live server (offline fallback)."""
import json
import os
import subprocess
import sys
import time
import unittest
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

from lens.app import Lens  # noqa: E402
from live.agent import Agent, HeuristicProvider, validate_select  # noqa: E402
from live.engine import Engine  # noqa: E402
from mock import mock_thoughtspot as mock_ts  # noqa: E402


class TestEngineEquivalence(unittest.TestCase):
    QUERIES = [
        "[revenue]",
        "[revenue] [year] = '2025'",
        "[revenue] [region]",
        "[revenue] [region] [year] = '2025' [channel] = 'online'",
        "[revenue] [store manager] [year] = '2025'",
        "top 5 [product] [revenue] [year] = '2025'",
        "[revenue] [order id]",
        "[revenue] [channel] != 'store'",
    ]

    def test_engine_matches_python_executor(self):
        e = Engine()
        for q in self.QUERIES:
            a = mock_ts.search(q)["contents"][0]
            b = e.search(q)["contents"][0]
            self.assertEqual(len(a["data_rows"]), len(b["data_rows"]), q)
            if a["column_names"][-1].startswith("Total"):
                ta = sum(r[-1] for r in a["data_rows"])
                tb = sum(r[-1] for r in b["data_rows"])
                self.assertAlmostEqual(ta, tb, delta=max(1.0, abs(ta)) * 1e-6, msg=q)

    def test_fanout_preserved(self):
        e = Engine()
        r = e.search("[revenue] [store manager] [year] = '2025'")["contents"][0]
        self.assertEqual(len(r["data_rows"]), 13)  # 12 managers + planted S07 duplicate

    def test_null_keys_dropped_when_grouped(self):
        e = Engine()
        grouped = sum(r[-1] for r in e.search("[revenue] [region]")["contents"][0]["data_rows"])
        total = e.search("[revenue]")["contents"][0]["data_rows"][0][0]
        self.assertLess(grouped, total)  # null-region rows drop out of the grouping

    def test_row_limit_reported(self):
        e = Engine()
        r = e.search("[revenue] [order id]")["contents"][0]
        self.assertGreater(r["available_data_row_count"], r["returned_data_row_count"])


class TestAgent(unittest.TestCase):
    def test_heuristic_plans_parse(self):
        a = Agent(Engine(), HeuristicProvider(Engine()))
        for q in ["What was revenue by region?", "Top 5 products by revenue in 2025",
                  "Total revenue in 2024"]:
            tokens, title = a.plan(q)
            self.assertTrue(tokens.startswith("[") or tokens.startswith("top"), q)

    def test_plan_survives_garbage_llm_output(self):
        class Garbage:
            name = "garbage"

            def complete(self, system, user):
                return "sure! here you go: not json at all"

        a = Agent(Engine(), Garbage())
        tokens, _ = a.plan("revenue by region")
        self.assertEqual(tokens, "[revenue]")  # safe fallback

    def test_narrate_uses_real_numbers(self):
        e = Engine()
        a = Agent(e, HeuristicProvider(e))
        tokens, title = a.plan("Total revenue in 2025")
        text = a.narrate("Total revenue in 2025", tokens, e.search(tokens))
        self.assertIn("40,111,64", text.replace(".", ","))  # real computed total

    def test_sql_mode_plan_and_audit(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class SqlEngine(Engine):
            sql_mode = True

        class FakeLlm:
            name = "fake-llm"

            def complete(self, system, user):
                if user.startswith("You are an enterprise analytics agent. The user asked"):
                    return "Sports leads."
                return json.dumps({
                    "title": "Top region",
                    "sql": 'SELECT o."REGION" AS "region", SUM(o."REVENUE") AS "revenue" FROM ORDERS o GROUP BY 1 LIMIT 1',
                    "measure": "revenue", "dimensions": ["region"], "filters": [], "top": 1,
                })

        eng = SqlEngine()
        agent = Agent(eng, FakeLlm())
        sql, title = agent.plan("Top region by revenue")
        self.assertTrue(sql.startswith("SELECT"))
        self.assertEqual(agent.last_audit_query, "top 1 [revenue] [region]")
        with self.assertRaises(ValueError):
            validate_select("DROP TABLE orders")
        with self.assertRaises(ValueError):
            validate_select("SELECT 1; DELETE FROM orders")

        class StubRest:
            def searchdata(self, query, ds):
                if query.startswith("SELECT"):
                    return type("R", (), {"rows": [["West", 100.0]], "columns": ["region", "revenue"],
                                          "truncated": False,
                                          "numeric_columns": lambda s: ["revenue"],
                                          "total": lambda s, c: 100.0})()
                val = 150.0 if query == "[revenue]" else 100.0
                return type("R", (), {"rows": [[val]], "columns": ["total revenue"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["total revenue"],
                                      "total": lambda s, c: val})()

        rep = assess("Top region by revenue",
                     Answer(title=title, query=sql, audit_query=agent.last_audit_query),
                     "West leads the top 1 region.", StubRest(), {"measures": ["revenue"]})
        self.assertEqual(rep.status, "ok")
        self.assertAlmostEqual(rep.denominator_value, 150.0)
        self.assertEqual(rep.answer_columns, ["region", "revenue"])
        self.assertEqual(rep.answer_rows, [["West", 100.0]])
        self.assertEqual(rep.answer_row_count, 1)
        self.assertTrue(any(s.cause == "TOP_N_CUTOFF" for s in rep.slices))
        self.assertIn("Top-N cutoff", rep.to_dict()["verdict"])

    def test_sql_repair_returns_validated_sql(self):
        class SqlEngine(Engine):
            sql_mode = True

        class FixerLlm:
            name = "fixer"

            def complete(self, system, user):
                if "failed on Snowflake" in user:
                    return json.dumps({"title": "Fixed", "sql": 'SELECT d1."I_CATEGORY" FROM ITEM d1',
                                       "measure": "cs sales price", "dimensions": ["i category"]})
                return json.dumps({"title": "Bad", "sql": 'SELECT T1."I_PRODUCT_NAME" FROM CATALOG_SALES T1',
                                   "measure": "cs sales price"})

        agent = Agent(SqlEngine(), FixerLlm())
        fixed = agent.repair_sql("products", 'SELECT T1."I_PRODUCT_NAME" FROM CATALOG_SALES T1',
                                 "002003: invalid identifier 'T1.I_PRODUCT_NAME'")
        self.assertEqual(fixed[0], 'SELECT d1."I_CATEGORY" FROM ITEM d1')
        self.assertEqual(agent.last_audit_query, "[cs sales price] [i category]")

    def test_contract_status_and_unjoined_bucket(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class BucketRest:
            def __init__(self):
                self.fact_calls = 0  # S, then T, then the fact-only probe all
                                     # send "[cs sales price]" — simulate the
                                     # engine's join-vs-no-join by call order
            def searchdata(self, query, ds):
                if query.startswith("SELECT"):
                    return type("R", (), {"rows": [["Sports", 130.0]],
                                          "columns": ["i category", "cs sales price"],
                                          "truncated": False,
                                          "numeric_columns": lambda s: ["cs sales price"],
                                          "total": lambda s, c: 130.0})()
                if query.strip() == "[cs sales price]":
                    self.fact_calls += 1
                    val = 150.0 if self.fact_calls >= 3 else 130.0
                else:
                    val = 130.0
                return type("R", (), {"rows": [[val]], "columns": ["total cs sales price"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["total cs sales price"],
                                      "total": lambda s, c: val})()

        cfg = {"measures": ["cs sales price"], "scope_columns": []}
        # pure grouping, no filters: fact total (150) exceeds the joined scoped
        # total (130) -> the difference is a genuine unjoined/NULL-key leak
        sql = ('SELECT SUM(CS_SALES_PRICE) AS "cs sales price" FROM CATALOG_SALES f '
               'JOIN ITEM d ON f.CS_ITEM_SK = d.I_ITEM_SK GROUP BY d.I_CATEGORY')
        rep = assess("What was cs sales price by i category?",
                     Answer(query=sql, audit_query="[cs sales price] [i category]"),
                     "Sports sales were $130.", BucketRest(), cfg)
        self.assertEqual(rep.intent, "SCALAR_AGGREGATE")
        self.assertEqual(rep.contract_check, "ok")
        checks = {c["check"]: c for c in rep.checks}
        self.assertIn("UNJOINED_BUCKET", checks)
        self.assertEqual(rep.partition_totals()["OBSERVED"], 1.0)
        # a dimension-column filter contaminates the same arithmetic (the gap
        # then mixes the filter complement with any join leak) -> stay silent
        rep2 = assess("What was total cs sales price for Sports?",
                      Answer(query=sql, audit_query="[cs sales price] [i category] = 'Sports'"),
                      "Sports sales were $130.", BucketRest(), cfg)
        self.assertNotIn("UNJOINED_BUCKET", {c["check"] for c in rep2.checks})

    def test_comparison_with_in_clause_passes_contract(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class CmpRest:
            def searchdata(self, query, ds):
                if query.startswith("SELECT"):
                    rows = [[2001, 143.55], [2002, 143.54]]
                    return type("R", (), {"rows": rows, "columns": ["d year", "cs sales price"],
                                          "truncated": False,
                                          "numeric_columns": lambda s: ["cs sales price"],
                                          "total": lambda s, c: sum(r[-1] for r in s.rows)})()
                return type("R", (), {"rows": [[287.09]], "columns": ["total cs sales price"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["total cs sales price"],
                                      "total": lambda s, c: 287.09})()

        sql = ('SELECT d1."D_YEAR" AS "d year", SUM(f."CS_SALES_PRICE") AS "cs sales price" '
               'FROM CATALOG_SALES f JOIN DATE_DIM d1 ON f."CS_SOLD_DATE_SK" = d1."D_DATE_SK" '
               'WHERE d1."D_YEAR" IN (2001, 2002) GROUP BY d1."D_YEAR"')
        rep = assess("How did sales in 2002 compare to 2001?",
                     Answer(query=sql, audit_query="[cs sales price]"),  # spec omitted the years
                     "Sales edged down from $143.55B in 2001 to $143.54B in 2002.",
                     CmpRest(), {"measures": ["cs sales price"], "scope_columns": ["i category"]})
        causes = {c["check"] for c in rep.checks}
        self.assertEqual(rep.intent, "DELTA_COMPARISON")
        self.assertNotIn("DELTA_NOT_COMPUTED", causes)
        self.assertNotIn("NAMED_SCOPE_UNRESOLVED", causes)
        self.assertEqual(rep.contract_check, "ok")
        self.assertIn("{2001, 2002}", rep.denominator_query)  # IN clause kept as one set
        self.assertAlmostEqual(rep.partition_totals()["OBSERVED"], 1.0)

    def test_delta_contract_flags_missing_comparison(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class DeltaRest:
            def searchdata(self, query, ds):
                val = 100.0 if "2000" in query else 200.0
                return type("R", (), {"rows": [[val]], "columns": ["cs sales price"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["cs sales price"],
                                      "total": lambda s, c: val})()

        sql = ('SELECT SUM(CS_SALES_PRICE) AS "cs sales price" FROM CATALOG_SALES '
               'JOIN DATE_DIM d ON CS_SOLD_DATE_SK = D_DATE_SK WHERE D_YEAR = 2000')
        rep = assess("How did 2001 compare to 2000?",
                     Answer(query=sql, audit_query="[cs sales price] [d year] = '2000'"),
                     "Sales in 2000 were $100.", DeltaRest(),
                     {"measures": ["cs sales price"], "scope_columns": []})
        self.assertEqual(rep.intent, "DELTA_COMPARISON")
        self.assertEqual(rep.contract_check, "failed")
        self.assertIn("DELTA_NOT_COMPUTED", {c["check"] for c in rep.checks})
        self.assertIn("Contract failed", rep.to_dict()["verdict"])

    def test_share_contract_fields_populated(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class ShareRest:
            def searchdata(self, query, ds):
                return type("R", (), {"rows": [[100.0]], "columns": ["cs sales price"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["cs sales price"],
                                      "total": lambda s, c: 100.0})()

        rep = assess("What share of total sales do the top 5 categories represent?",
                     Answer(query="top 5 [i category] [cs sales price]"),
                     "Top 5 shown.", ShareRest(),
                     {"measures": ["cs sales price"], "scope_columns": []})
        self.assertEqual(rep.intent, "SHARE_OF_TOTAL")
        self.assertEqual(rep.contract_check, "failed")
        self.assertTrue(rep.contract_detail.startswith("The question asks for a share"))
        self.assertGreaterEqual(len(rep.walkthrough), 4)
        self.assertIn("G =", rep.walkthrough[0]["body"])
        self.assertIn("S =", rep.walkthrough[1]["body"])
        self.assertEqual(rep.t_value, 100.0)
        self.assertEqual(rep.g_value, 100.0)

    def test_named_scope_unresolved_flags_nonexistent_value(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class ScopeRest:
            def searchdata(self, query, ds):
                if query == "[i category]":
                    rows = [["Sports"], ["Music"], ["Children"], ["Shoes"], ["Electronics"]]
                    return type("R", (), {"rows": rows, "columns": ["i category"], "truncated": False,
                                          "numeric_columns": lambda s: [],
                                          "total": lambda s, c: 0.0})()
                return type("R", (), {"rows": [[100.0]], "columns": ["total cs sales price"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["total cs sales price"],
                                      "total": lambda s, c: 100.0})()

        cfg = {"measures": ["cs sales price"], "scope_columns": ["i category"]}
        rep = assess("What is total sales in vehicles", Answer(query="[cs sales price]"),
                     "Total sales reached $100 with no filters.", ScopeRest(), cfg)
        self.assertIn("NAMED_SCOPE_UNRESOLVED", {c["check"] for c in rep.checks})
        self.assertEqual(rep.partition_totals()["INCONCLUSIVE"], 1.0)
        self.assertIn("Scope missed", rep.to_dict()["verdict"])

    def test_named_scope_unresolved_does_not_fire_when_value_exists_or_filtered(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class ScopeRest:
            def searchdata(self, query, ds):
                if query == "[i category]":
                    return type("R", (), {"rows": [["Sports"]], "columns": ["i category"], "truncated": False,
                                          "numeric_columns": lambda s: [], "total": lambda s, c: 0.0})()
                return type("R", (), {"rows": [[100.0]], "columns": ["total cs sales price"], "truncated": False,
                                      "numeric_columns": lambda s: ["total cs sales price"],
                                      "total": lambda s, c: 100.0})()

        cfg = {"measures": ["cs sales price"], "scope_columns": ["i category"]}
        ok = assess("What is total sales in Sports",
                    Answer(query="[cs sales price] [i category] = 'Sports'"),
                    "Sports sales were $100.", ScopeRest(), cfg)
        self.assertNotIn("NAMED_SCOPE_UNRESOLVED", {c["check"] for c in ok.checks})
        self.assertEqual(ok.partition_totals()["OBSERVED"], 1.0)
        plain = assess("What is total sales", Answer(query="[cs sales price]"),
                       "Total sales were $100.", ScopeRest(), cfg)
        self.assertNotIn("NAMED_SCOPE_UNRESOLVED", {c["check"] for c in plain.checks})
        share = assess("What share of total sales do top 5 represent",
                       Answer(query="top 5 [i category] [cs sales price]"),
                       "Top 5 shown.", ScopeRest(), cfg)
        self.assertNotIn("NAMED_SCOPE_UNRESOLVED", {c["check"] for c in share.checks})

    def test_intent_checks_catch_substituted_measure_and_missing_grouping(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class StubRest:
            def searchdata(self, query, ds):
                val = 3654098796.0 if "coupon" in query else 723463432141.74
                return type("R", (), {"rows": [[val]], "columns": ["total cs coupon amt"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["total cs coupon amt"],
                                      "total": lambda s, c: val})()

        cfg = {"measures": ["cs coupon amt", "cs sales price"], "scope_columns": []}
        rep = assess("Top 5 category by cs sales price", Answer(query="[cs coupon amt]"),
                     "The top category generated $3.65B.", StubRest(), cfg)
        causes = {c["check"] for c in rep.checks}
        self.assertIn("NAMED_MEASURE_NOT_APPLIED", causes)
        self.assertIn("MISSING_REQUESTED_GROUPING", causes)
        self.assertEqual(rep.partition_totals()["INCONCLUSIVE"], 1.0)
        self.assertIn("Off target", rep.to_dict()["verdict"])

    def test_share_question_without_ratio_is_flagged(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class ShareRest:
            def searchdata(self, query, ds):
                rows = [["Sports", 14.54], ["Children", 14.52], ["Music", 14.44], ["Home", 14.43], ["Women", 14.42]] \
                    if query.startswith("SELECT") else [[144.32]]
                return type("R", (), {"rows": rows, "columns": ["cs sales price"], "truncated": False,
                                      "numeric_columns": lambda s: ["cs sales price"],
                                      "total": lambda s, c: sum(r[-1] for r in s.rows)})()

        sql = ('SELECT I_CATEGORY AS "i category", SUM(CS_SALES_PRICE) AS "cs sales price" '
               'FROM CATALOG_SALES WHERE D_YEAR = 2000 GROUP BY 1 ORDER BY 2 DESC LIMIT 5')
        rep = assess("What share of total sales do the top 5 categories represent in year 2000",
                     Answer(query=sql, audit_query="top 5 [cs sales price] [i category] [d year] = '2000'"),
                     "The top five categories ranged from 14.42B to 14.54B.", ShareRest(),
                     {"measures": ["cs sales price"], "scope_columns": []})
        self.assertIn("RATIO_NOT_COMPUTED", {c["check"] for c in rep.checks})
        self.assertAlmostEqual(rep.partition_totals()["INCONCLUSIVE"], 0.5011, places=3)
        self.assertIn("Contract failed", rep.to_dict()["verdict"])
        self.assertEqual(rep.contract_check, "failed")

    def test_negative_total_subset_is_not_fanout(self):
        from lens.spotter import Answer
        from lens.coverage import assess

        class NegRest:
            def searchdata(self, query, ds):
                val = -1100.0 if query.startswith("top 3") else -3676.0
                return type("R", (), {"rows": [[val]], "columns": ["total cs net profit"],
                                      "truncated": False,
                                      "numeric_columns": lambda s: ["total cs net profit"],
                                      "total": lambda s, c: val})()

        rep = assess("Bottom 3 categories by cs net profit",
                     Answer(query="top 3 [i category] [cs net profit]"),
                     "Bottom 3 shown.", NegRest(),
                     {"measures": ["cs net profit"], "scope_columns": []})
        self.assertNotIn("FANOUT_SUSPECTED", {c["check"] for c in rep.checks})

    def test_session_fallback_uses_engine_measure_not_revenue(self):
        from live import live_thoughtspot as lt
        from live.engine import QueryError

        class SnowLikeEngine:
            measures = ["CS_SALES_PRICE"]
            auto_config = {"measures": ["cs sales price"]}

            def search(self, query):
                if query == "[cs sales price]":
                    return {"contents": [{"column_names": ["total cs sales price"],
                                          "data_rows": [[10.0]], "returned_data_row_count": 1,
                                          "available_data_row_count": 1, "record_size": 5000,
                                          "truncated": False}]}
                raise QueryError("Unknown column")

        class FakeAgent:
            class provider:
                name = "fake"

            def narrate(self, *a):
                return "ok"

        old_engine, old_agent = lt.ENGINE, lt.AGENT
        self.addCleanup(setattr, lt, "ENGINE", old_engine)
        self.addCleanup(setattr, lt, "AGENT", old_agent)
        lt.ENGINE, lt.AGENT = SnowLikeEngine(), FakeAgent()
        sid = "s-test"
        lt.SESSIONS[sid] = {"ds": "d", "polls": 1, "plan": ("[cs sales price] [year] = '1999'", "t"),
                            "question": "q"}
        out = lt.session_updates(sid, raw=True)
        self.assertTrue(out["is_done"])


class TestLensOnLiveBackend(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from server import start_live_agent
        cls.settings = start_live_agent(8899)
        time.sleep(0.3)
        cls.lens = Lens(cls.settings)
        cls.lens.spotter.poll_interval = 0.05

    def test_ask_scores_with_anchor_verified(self):
        r = self.lens.ask("Total revenue in 2025")
        self.assertEqual(r["status"], "ok")
        self.assertGreater(r["partitions"]["VERIFIED"], 0.9)  # anchor reconciles

    def test_ask_catches_unrequested_filters(self):
        r = self.lens.ask("What was revenue by region?")
        self.assertEqual(r["status"], "ok")
        causes = {s["cause"] for s in r["slices"]}
        self.assertIn("UNREQUESTED_FILTER", causes)
        self.assertGreater(r["partitions"]["EXCLUDED"], 0.1)

    def test_ask_catches_fanout(self):
        r = self.lens.ask("Revenue by store manager in 2025")
        self.assertEqual(r["status"], "ok")
        checks = {c["check"] for c in r["checks"]}
        self.assertIn("FANOUT_SUSPECTED", checks)

    def test_batch_summary(self):
        b = self.lens.batch(["What was revenue by region?", "Total revenue in 2025"])
        self.assertEqual(b["summary"]["scored"], 2)


if __name__ == "__main__":
    unittest.main()
