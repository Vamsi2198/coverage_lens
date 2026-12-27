"""Tests for the Snowflake adapter: SQL translation, measure sniffing,
multi-join star schemas — all against a fake REST client, no network."""
import base64
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lens.snow import SnowError, SnowflakeREST  # noqa: E402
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
        # scope columns come from the joined dims, not the fact; capped at 10;
        # period columns (month) are date filters, not categorical scopes
        self.assertNotIn("region", self.eng.auto_config["scope_columns"])
        self.assertNotIn("month", self.eng.auto_config["scope_columns"])
        self.assertIn("month", self.eng.auto_config["date_columns"])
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
        self.assertIn('o."YEAR" = 2001', sql)   # numeric column: numeric compare, inlined
        self.assertEqual(params, [])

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
        self.assertTrue(any(q.startswith("Top 5") for q in qs))             # top-N trigger
        self.assertTrue(any(q.startswith("What is total") and q.endswith("?") for q in qs))
        self.assertTrue(any(" share " in f" {q.lower()} " for q in qs))    # share/contract demo
        self.assertTrue(any("compare" in q for q in qs))                    # delta demo
        self.assertTrue(any("vehicles" in q for q in qs))                   # fake-scope demo
        self.assertTrue(any("by" in q and "?" in q for q in qs))            # grouping trigger
        self.assertLessEqual(len(qs), 7)

    def test_offline_planner_generates_executable_snowflake_tokens(self):
        from live.agent import Agent, HeuristicProvider
        agent = Agent(self.eng, HeuristicProvider(self.eng))
        for q in ("Amount by month", "Amount by item category"):
            tokens, _ = agent.plan(q)
            out = self.eng.search(tokens)["contents"][0]
            self.assertTrue(out["data_rows"])

    def test_numeric_and_set_filters(self):
        sql, params, _, _ = self.eng._build_sql("[amount] [sold date sk] > '100'", 5000)
        self.assertIn('o."SOLD_DATE_SK" > 100', sql)   # numeric compare, literal inlined
        self.assertEqual(params, [])
        sql2, params2, _, _ = self.eng._build_sql("[amount] [region] = 'West'", 5000)
        self.assertIn('LOWER(CAST(o."REGION" AS TEXT)) = LOWER(?)', sql2)
        self.assertEqual(params2, ["West"])
        # a set value compiles to IN (...) — never AND-ed equality pairs
        sql3, _, _, _ = self.eng._build_sql("[amount] [year] = '{2001, 2002}'", 5000)
        self.assertIn('o."YEAR" IN (2001, 2002)', sql3)

    def test_sql_mode_executes_raw_select(self):
        eng = SnowflakeEngine(rest=self.fake, table="SALES", joins=JOINS, sql_mode=True)
        self.fake.rows = lambda sql: (["REGION", "SUM(AMOUNT)"], [["West", 100.0]])
        out = eng.search('SELECT o."REGION", SUM(o."AMOUNT") FROM DEMO_DB.DEMO_SCHEMA."SALES" o GROUP BY 1')["contents"][0]
        self.assertEqual(out["column_names"], ["region", "sum(amount)"])
        self.assertEqual(out["data_rows"], [["West", 100.0]])

    def test_interface_matches_demo_engine(self):
        for attr in ("tables", "fact", "join", "joins", "dim", "columns", "measures",
                     "known", "col_table", "auto_config"):
            self.assertTrue(hasattr(self.eng, attr), attr)
        self.assertTrue(callable(self.eng.search))
        self.assertTrue(callable(self.eng.year_range))


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


class TestSnowflakeRESTAuth(unittest.TestCase):
    def setUp(self):
        self.env_patch = mock.patch.dict(os.environ, {
            "SNOWFLAKE_ACCOUNT": "org-acct", "SNOWFLAKE_USER": "alice@example.com",
            "SNOWFLAKE_PASSWORD": "secret", "SNOWFLAKE_PASSCODE": "",
            "SNOWFLAKE_PRIVATE_KEY": "",
        })
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    def test_login_surfaces_mfa_error_message(self):
        payload = {"success": False, "message": "Failed to authenticate: MFA with TOTP is required.",
                   "data": {"nextAction": "RETRY_LOGIN"}}
        sf = SnowflakeREST(private_key="")
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(json.dumps(payload).encode())):
            with self.assertRaises(SnowError) as ctx:
                sf._login()
        self.assertIn("MFA with TOTP is required", str(ctx.exception))
        self.assertNotIn("returned no token", str(ctx.exception))

    def test_login_sends_passcode(self):
        payload = {"success": True, "data": {"token": "tok-1"}}
        sf = SnowflakeREST(private_key="", passcode="123456")
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(json.dumps(payload).encode())) as m:
            sf._login()
        body = json.loads(m.call_args[0][0].data.decode())["data"]
        self.assertEqual(body["PASSCODE"], "123456")
        self.assertEqual(body["EXT_AUTHN_DUO_METHOD"], "passcode")
        self.assertEqual(sf._token, "tok-1")

    def test_explicit_empty_password_selects_keypair(self):
        sf = SnowflakeREST(password="", private_key="some_key.p8")
        self.assertTrue(sf.use_key)
        sf_auth = SnowflakeREST(password="secret", private_key="some_key.p8")
        self.assertFalse(sf_auth.use_key)
        with mock.patch.dict(os.environ, {"SNOWFLAKE_AUTH": "keypair"}):
            self.assertTrue(SnowflakeREST(private_key="some_key.p8").use_key)

    def test_jwt_claims_include_fingerprint_and_uppercase_user(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        with tempfile.NamedTemporaryFile("wb", suffix=".p8", delete=False) as f:
            f.write(pem)
            path = f.name
        self.addCleanup(os.unlink, path)
        sf = SnowflakeREST(password="", private_key=path)
        payload = sf._jwt().split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        self.assertEqual(claims["sub"], "ORG-ACCT.ALICE@EXAMPLE.COM")
        self.assertRegex(claims["iss"], r"^ORG-ACCT\.ALICE@EXAMPLE\.COM\.SHA256:[A-Za-z0-9+/=]+$")
        with mock.patch("urllib.request.urlopen", return_value=FakeResponse(b"{}")) as m:
            sf.rows("SELECT 1")
        headers = m.call_args[0][0].headers
        self.assertEqual(headers["X-snowflake-authorization-token-type"], "KEYPAIR_JWT")

    def test_jwt_accepts_inline_pem_key(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(serialization.Encoding.PEM,
                                serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption()).decode()
        sf = SnowflakeREST(password="", private_key=pem)
        payload = sf._jwt().split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        self.assertIn("SHA256:", claims["iss"])

    def test_sqlapi_treats_090001_as_success(self):
        payload = {"code": "090001", "message": "Statement executed successfully.",
                   "resultSetMetaData": {"rowType": [{"name": "A", "type": "fixed", "scale": 0},
                                                     {"name": "B", "type": "text"}]},
                   "data": [["2001", "x"]]}
        sf = SnowflakeREST(password="", private_key="dummy.p8")
        with mock.patch.object(sf, "_token_header", return_value="Bearer x"), \
                mock.patch("urllib.request.urlopen", return_value=FakeResponse(json.dumps(payload).encode())):
            cols, rows = sf.rows("SELECT 2001, 'x'")
        self.assertEqual(cols, ["A", "B"])
        self.assertEqual(rows, [[2001, "x"]])


if __name__ == "__main__":
    unittest.main(verbosity=2)
