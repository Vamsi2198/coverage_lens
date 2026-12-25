"""Tests for the deterministic question-intent classifier."""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lens.intent import (RANKED_SLICE, SHARE_OF_TOTAL, DELTA_COMPARISON,  # noqa: E402
                         SCALAR_AGGREGATE, classify)


class TestIntent(unittest.TestCase):
    def test_share_beats_rank(self):
        self.assertEqual(classify("What share of total sales do the top 5 represent?"),
                         SHARE_OF_TOTAL)

    def test_percentage_and_proportion(self):
        self.assertEqual(classify("What percentage of revenue is from online?"),
                         SHARE_OF_TOTAL)
        self.assertEqual(classify("What proportion of orders are returns?"),
                         SHARE_OF_TOTAL)

    def test_delta_comparison(self):
        self.assertEqual(classify("How did 2001 compare to 2000?"), DELTA_COMPARISON)
        self.assertEqual(classify("What was revenue growth year over year?"),
                         DELTA_COMPARISON)
        self.assertEqual(classify("Which products spiked last quarter vs the prior period?"),
                         DELTA_COMPARISON)

    def test_ranked_slice(self):
        self.assertEqual(classify("Top 5 categories by cs sales price"), RANKED_SLICE)
        self.assertEqual(classify("Show the bottom 3 categories by margin"),
                         RANKED_SLICE)

    def test_scalar_aggregate(self):
        self.assertEqual(classify("What was total cs sales price?"), SCALAR_AGGREGATE)
        self.assertEqual(classify("What was revenue by region?"), SCALAR_AGGREGATE)

    def test_compare_across_is_not_a_delta(self):
        # "compare X across Y" is a cross-sectional breakdown, not a period delta
        self.assertEqual(classify("Compare category sales across all channels"),
                         SCALAR_AGGREGATE)

    def test_compared_to_is_a_delta(self):
        self.assertEqual(classify("How did sales in 2002 compare to 2001?"),
                         DELTA_COMPARISON)

    def test_typo_doubled_leading_letter_still_ranks(self):
        self.assertEqual(classify("tTop 5 i category by cs sales price for 2001"),
                         RANKED_SLICE)
        self.assertEqual(classify("Which category is #1 in sales?"), RANKED_SLICE)

    def test_share_wins_over_compare(self):
        self.assertEqual(classify("Compare the share of sales across channels"),
                         SHARE_OF_TOTAL)


if __name__ == "__main__":
    unittest.main(verbosity=2)
