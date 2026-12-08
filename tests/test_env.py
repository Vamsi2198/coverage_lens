"""Tests for the .env loader: sets KEY=VALUE lines, never overrides real env."""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lens.app import load_dotenv  # noqa: E402

A, B = "LENS_TEST_DOTENV_A", "LENS_TEST_DOTENV_B"


class TestLoadDotenv(unittest.TestCase):
    def test_loads_values_and_export_prefix(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write(f"{A}= one \nexport {B}='two'\n# a comment\nNOT A LINE\n")
            path = f.name
        os.environ.pop(A, None)
        os.environ.pop(B, None)
        try:
            load_dotenv(path)
            self.assertEqual(os.environ[A], "one")
            self.assertEqual(os.environ[B], "two")
        finally:
            os.environ.pop(A, None)
            os.environ.pop(B, None)
            os.unlink(path)

    def test_existing_env_wins(self):
        with tempfile.NamedTemporaryFile("w", suffix=".env", delete=False) as f:
            f.write(f"{A}=fromfile\n")
            path = f.name
        os.environ[A] = "preset"
        try:
            load_dotenv(path)
            self.assertEqual(os.environ[A], "preset")
        finally:
            os.environ.pop(A, None)
            os.unlink(path)

    def test_missing_file_is_a_noop(self):
        load_dotenv(os.path.join(tempfile.gettempdir(), "definitely-not-here.env"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
