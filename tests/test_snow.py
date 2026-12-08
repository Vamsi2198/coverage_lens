"""Tests for the Snowflake adapter: SQL translation, measure sniffing,
multi-join star schemas — all against a fake REST client, no network."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from live.snow_engine import SnowflakeEngine, QueryError  # noqa: E402


class FakeSnow:
    """Answers the queries SnowflakeEngine is expected to send."""
    COLS = {
        "SALES": {"YEAR": "NUMBER", "AMOUNT": "FLOAT", "REGION": "VARCHAR",
                  "ORDER_ID": "VARCHAR", "MONTH_NUMBER": "NUMBER",
                  "SOLD_DATE_SK": "NUMBER", "ITEM_SK": "NUMBER"},
        "DATE_DIM": {"D_DATE_SK": "NUMBER", "YEAR": "NUMBER", "MONTH": "VARCHAR"},
        "ITEM": {"I_ITEM_SK": "NUMBER", "I_CATEGORY": "VARCHAR", "I_BRAND": "VARCHAR"},
    }
    database = "DEMO_DB"
    schema = "DEMO_SCHEMA"

    def __init__(self):
        self.sent = []

    def tables(self):
        return list(self.COLS)

    def columns(self, table):
        return dict(self.COLS[table.upper()])

    def rows(self, sql):
        self.sent.append(sql)
        u = " ".join(sql.upper().split())
        if "INFORMATION_SCHEMA" in u:
            table = [t for t in self.COLS if f"'{t}'" in u or t in u.split("TABLE_NAME = ")[-1][:20]] or ["SALES"]
            return ["COLUMN_NAME", "DATA_TYPE"], [[k, v] for k, v in self.COLS[table[0]].items()]
        if "MIN(" in u and "MAX(" in u:
            return ["MIN(YEAR)", "MAX(YEAR)"], [[2001, 2003]]
        if "GROUP BY" in u:
            return ["REGION", "SUM(AMOUNT)"], [["West", 100.0], ["East", 50.0]]
        return ["SUM(AMOUNT)"], [[150.0]]


JOINS = [{"table": "DATE_DIM", "fact_key": "SOLD_DATE_SK", "dim_key": "D_DATE_SK"},
         {"table": "ITEM", "fact_key": "ITEM_SK", "dim_key": "I_ITEM_SK"}]


class TestSnowflakeEngine(unittest.TestCase):
    def setUp(self):
        self.fake = FakeSnow()
        self.eng = SnowflakeEngine(rest=self.fake, table="SALES", joins=JOINS)

    def test_measures_and_scope_sniffed(self):
        # amount is the only real measure; ids, date parts and *_sk keys excluded
        self.assertEqual(self.eng.measures, ["AMOUNT"])
        # scope columns come from the joined dims, not the fact; capped at 10
        self.assertNotIn("region", self.eng.auto_config["scope_columns"])
        self.assertIn("month", self.eng.auto_config["scope_columns"])
        self.assertNotIn("order id", self.eng.auto_config["scope_columns"])

    def test_both_joins_registered(self):
        self.assertEqual([j["table"] for j in self.eng.joins], ["DATE_DIM", "ITEM"])
        self.assertEqual(self.eng.year_range(), (2001, 2003))              # year comes from the dim

    def test_build_sql_uses_only_needed_dim(self):
        # month lives in DATE_DIM -> join happens; ITEM is not needed -> not joined.
        # The fact has its own YEAR, so [year] correctly resolves to the fact.
        sql, params, attrs, measures = self.eng._build_sql("[amount] [month] [year] = '2001'", 5000)
        self.assertIn('JOIN DEMO_DB.DEMO_SCHEMA."DATE_DIM" d1 ON d1."D_DATE_SK" = o."SOLD_DATE_SK"', sql)
        self.assertNotIn('"ITEM"', sql.split("WHERE")[0])
        self.assertIn('LOWER(CAST(o."YEAR" AS TEXT)) = LOWER(?)', sql)
        self.assertEqual(params, ["2001"])

    def test_build_sql_two_dims(self):
        # display names carry the dim prefix ([i brand]); both dims get joined
        sql, _, _, _ = self.eng._build_sql("[amount] [i brand] [i category]", 5000)
        self.assertIn('"ITEM" d2', sql)
        self.assertIn('GROUP BY d2."I_BRAND", d2."I_CATEGORY"', sql)

    def test_search_shapes_searchdata(self):
        out = self.eng.search("[amount] [region] [year] = '2001'")["contents"][0]
        self.assertEqual(out["column_names"], ["region", "total amount"])
        self.assertEqual(out["data_rows"], [["West", 100.0], ["East", 50.0]])
        self.assertFalse(out["truncated"])

    def test_unknown_column_raises(self):
        with self.assertRaises(QueryError):
            self.eng.search("[nonsense] [amount]")

    def test_invalid_join_keys_skipped(self):
        eng = SnowflakeEngine(rest=self.fake, table="SALES",
                              joins=[{"table": "ITEM", "fact_key": "NOPE", "dim_key": "I_ITEM_SK"}])
        self.assertEqual(eng.joins, [])

    def test_demo_questions_cover_the_story(self):
        qs = self.eng.auto_config["questions"]
        self.assertTrue(any(q.startswith("Top 5") for q in qs))        # top-N trigger
        self.assertTrue(any("by" in q and "?" in q for q in qs))       # grouping triggers
        self.assertTrue(any(q.startswith("What was total") for q in qs))  # clean baseline
        self.assertLessEqual(len(qs), 6)

    def test_interface_matches_demo_engine(self):
        for attr in ("tables", "fact", "join", "joins", "dim", "columns", "measures",
                     "known", "col_table", "auto_config"):
            self.assertTrue(hasattr(self.eng, attr), attr)
        self.assertTrue(callable(self.eng.search))
        self.assertTrue(callable(self.eng.year_range))


if __name__ == "__main__":
    unittest.main(verbosity=2)
