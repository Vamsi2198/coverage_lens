"""Drop-and-ask mode: CSVs in LENS_DATA are auto-detected when no config has tables."""
import csv
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from live.engine import Engine  # noqa: E402


class TestAutoData(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        with open(os.path.join(self.dir, "sales.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["sale_id", "year", "country", "amount"])
            for i in range(30):
                w.writerow([f"S{i}", 2025, "India", 10.5])
        with open(os.path.join(self.dir, "regions.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["country", "manager"])
            w.writerow(["India", "Anita"])
        os.environ["LENS_DATA"] = self.dir

    def tearDown(self):
        os.environ.pop("LENS_DATA", None)

    def test_auto_detects_fact_measures_and_join(self):
        e = Engine()
        self.assertIsNotNone(e.auto_config)
        self.assertEqual(e.fact, "sales")                       # more rows than the dim
        self.assertIn("amount", e.measures)                     # numeric, not an id/date part
        self.assertNotIn("sale_id", e.measures)
        self.assertNotIn("year", e.measures)
        self.assertEqual(e.tables["join"]["fact_key"], "country")
        self.assertEqual(e.auto_config["measures"], e.measures)  # accounting mirrors the engine

    def test_auto_schema_answers_queries(self):
        e = Engine()
        r = e.search("[amount] [country] [year] = '2025'")["contents"][0]
        self.assertEqual(r["data_rows"], [["India", 315.0]])

    def test_explicit_tables_bypass_auto(self):
        e = Engine(tables={"fact": "t", "tables": {"t": {
            "csv": os.path.join(self.dir, "sales.csv"),
            "columns": {"sale_id": "text", "amount": "float"}}}})
        self.assertIsNone(e.auto_config)
        self.assertEqual(e.measures, [])  # no measures declared on the explicit schema


if __name__ == "__main__":
    unittest.main(verbosity=2)
