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
                if user.startswith("You are Spotter, an enterprise analytics agent. The user asked"):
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
        self.assertTrue(any(s.cause == "TOP_N_CUTOFF" for s in rep.slices))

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
