"""Tests for make_config.py: type sniffing, measure guessing, join matching."""
import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import make_config as mc  # noqa: E402

FACT = """sale_id,year,country,amount,qty
S1,2025,India,100.5,2
S2,2025,Brazil,200.75,3
S3,2024,,50,1
"""
DIM = """country,manager
India,Anita
Brazil,Carlos
"""


class TestMakeConfig(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.fact = os.path.join(self.dir, "sales.csv")
        self.dim = os.path.join(self.dir, "regions.csv")
        open(self.fact, "w").write(FACT)
        open(self.dim, "w").write(DIM)

    def test_sniff_types(self):
        cols = mc.sniff_types(self.fact)
        self.assertEqual(cols["sale_id"][0], "text")
        self.assertEqual(cols["year"][0], "int")
        self.assertEqual(cols["amount"][0], "float")
        self.assertEqual(cols["country"][0], "text")

    def test_build_guesses_measures_and_join(self):
        cfg = mc.build(self.fact, self.dim)
        self.assertEqual(cfg["measures"], ["amount", "qty"])
        self.assertEqual(cfg["scope_columns"], ["country"])
        j = cfg["tables"]["join"]
        self.assertEqual((j["table"], j["fact_key"]), ("regions", "country"))
        self.assertIn("questions", cfg)

    def test_ids_and_date_parts_are_not_measures(self):
        cols = mc.sniff_types(self.fact)
        self.assertFalse(mc.guess_measure("sale_id", cols["sale_id"]))
        self.assertFalse(mc.guess_measure("year", cols["year"]))
        self.assertFalse(mc.guess_measure("month_number", ("int", 12, False)))

    def test_distinct_floats_stay_measures(self):
        # a money column where every value is distinct must not be read as an ID
        self.assertTrue(mc.guess_measure("revenue", ("float", 60, True)))
        self.assertFalse(mc.guess_measure("row_id", ("int", 60, True)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
