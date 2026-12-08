"""Snowflake client. Standard library only.

Two auth paths, chosen automatically:
  - password  (SNOWFLAKE_USER + SNOWFLAKE_PASSWORD): the same login-request
              flow the official drivers use -> master token -> legacy
              /queries/v1/query-request endpoint. Works on accounts where
              the SQL API refuses password/basic auth.
  - key-pair  (snowflake_key.p8 or SNOWFLAKE_PRIVATE_KEY): RS256 JWT as
              Bearer token against the SQL API (/api/v2/statements).

Either way, `rows(statement)` -> (column_names, rows-as-native-types) is the
only surface the probe layer needs.
"""
import base64
import json
import os
import time
import urllib.error
import urllib.request
import uuid


class SnowError(RuntimeError):
    pass


def _coerce(value, typ, scale):
    if value is None:
        return None
    if typ == "fixed":
        try:
            return int(value) if not scale else round(float(value), scale)
        except (ValueError, TypeError):
            return value
    if typ in ("real", "float"):
        try:
            return float(value)
        except (ValueError, TypeError):
            return value
    if typ == "boolean":
        return str(value).lower() == "true"
    return value  # text, dates, timestamps stay as strings


class SnowflakeREST:
    def __init__(self, account=None, user=None, password=None, database=None,
                 schema=None, warehouse=None, role=None, timeout=120,
                 private_key=None):
        e = os.environ
        self.account = (account or e.get("SNOWFLAKE_ACCOUNT", "")).strip()
        self.user = user or e.get("SNOWFLAKE_USER", "")
        self.password = password or e.get("SNOWFLAKE_PASSWORD", "")
        self.database = database or e.get("SNOWFLAKE_DATABASE", "")
        self.schema = schema or e.get("SNOWFLAKE_SCHEMA", "")
        self.warehouse = warehouse or e.get("SNOWFLAKE_WAREHOUSE", "")
        self.role = role or e.get("SNOWFLAKE_ROLE", "") or None
        self.private_key = private_key or e.get("SNOWFLAKE_PRIVATE_KEY", ""
                                               ) or ("snowflake_key.p8" if os.path.exists("snowflake_key.p8") else "")
        self.timeout = timeout
        if not (self.account and self.user and (self.password or self.private_key)):
            raise SnowError("Set SNOWFLAKE_ACCOUNT and SNOWFLAKE_USER, plus either "
                            "SNOWFLAKE_PASSWORD or a private key file.")
        self.host = f"https://{self.account}.snowflakecomputing.com"
        self._token = None
        self._token_time = 0.0

    # -- password flow (driver protocol) -----------------------------------
    def _login(self):
        body = json.dumps({"data": {
            "ACCOUNT_NAME": self.account,
            "LOGIN_NAME": self.user,
            "PASSWORD": self.password,
            "WAREHOUSE": self.warehouse,
            **({"ROLE": self.role} if self.role else {}),
        }}).encode()
        req = urllib.request.Request(self.host + "/session/v1/login-request", data=body,
                                     headers=self._base_headers(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise SnowError(f"Snowflake login failed: HTTP {e.code}: "
                            f"{e.read().decode('utf-8', 'replace')[:300]}") from None
        except urllib.error.URLError as e:
            raise SnowError(f"Cannot reach Snowflake at {self.host}: {e.reason}") from None
        token = (resp.get("data") or {}).get("token")
        if not token:
            raise SnowError(f"Snowflake login returned no token: {list(resp.get('data') or {})}")
        self._token = token
        self._token_time = time.time()

    def _token_header(self):
        if not self.password and self.private_key:
            return "Bearer " + self._jwt()
        if not self._token:
            self._login()
        return 'Snowflake Token="%s"' % self._token

    # -- key-pair flow (SQL API) -------------------------------------------
    def _jwt(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        with open(self.private_key, "rb") as f:
            key = serialization.load_pem_private_key(f.read(), password=None)
        enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
        qualified = f"{self.account.upper()}.{self.user}"  # account upper; user keeps case
        now = int(time.time())
        body = {"iss": qualified, "sub": qualified, "iat": now - 60, "exp": now + 3540}
        signing_input = f"{enc({'alg': 'RS256', 'typ': 'JWT'})}.{enc(body)}"
        sig = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return signing_input + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()

    # -- execution ----------------------------------------------------------
    def _base_headers(self):
        return {"Content-Type": "application/json", "Accept": "application/json",
                "User-Agent": "coverage-lens"}

    def rows(self, statement):
        """-> (column_names, rows). Raises SnowError on any failure."""
        if self.password:
            return self._rows_legacy(statement)
        return self._rows_sqlapi(statement)

    def _rows_legacy(self, statement, retried=False):
        params = [f"requestId={uuid.uuid4()}"]
        if self.warehouse:
            params.append(f"warehouse={self.warehouse}")
        if self.database:
            params.append(f"databaseName={self.database}")
        if self.schema:
            params.append(f"schemaName={self.schema}")
        url = f"{self.host}/queries/v1/query-request?{'&'.join(params)}"
        headers = {**self._base_headers(), "Authorization": self._token_header()}
        req = urllib.request.Request(url, data=json.dumps({"sqlText": statement}).encode(),
                                     headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403) and not retried:
                self._token = None  # token expired: log in once more and retry
                return self._rows_legacy(statement, retried=True)
            raise SnowError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from None
        except urllib.error.URLError as e:
            raise SnowError(f"Cannot reach Snowflake at {self.host}: {e.reason}") from None
        if not resp.get("success", True):
            d = resp.get("data") or {}
            code = d.get("errorCode") or resp.get("code") or "error"
            msg = d.get("errorMessage") or resp.get("message") or json.dumps(d)[:200]
            raise SnowError(f"{code}: {str(msg)[:300]}")
        d = resp.get("data") or {}
        cols = [(c.get("name", ""), c.get("type", "text"), c.get("scale")) for c in (d.get("rowtype") or [])]
        rows = [[_coerce(v, t, s) for v, (_, t, s) in zip(r, cols)] for r in (d.get("rowset") or [])]
        return [c[0] for c in cols], rows

    def _rows_sqlapi(self, statement):
        body = {"statement": statement, "timeout": 60}
        if self.database:
            body["database"] = self.database
        if self.schema:
            body["schema"] = self.schema
        if self.warehouse:
            body["warehouse"] = self.warehouse
        if self.role:
            body["role"] = self.role
        req = urllib.request.Request(self.host + "/api/v2/statements", data=json.dumps(body).encode(),
                                     headers={**self._base_headers(), "Authorization": self._token_header()},
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                resp = json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise SnowError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from None
        except urllib.error.URLError as e:
            raise SnowError(f"Cannot reach Snowflake at {self.host}: {e.reason}") from None
        if resp.get("code"):
            raise SnowError(f"{resp['code']}: {str(resp.get('message'))[:300]}")
        meta = resp.get("resultSetMetaData") or {}
        cols = [c.get("name", "") for c in (meta.get("rowType") or [])]
        return cols, [list(r) for r in (resp.get("data") or [])]

    # -- helpers -------------------------------------------------------------
    def tables(self):
        """Tables visible in the configured database/schema."""
        _, rows = self.rows(f"SHOW TABLES IN SCHEMA {self.database}.{self.schema}")
        return [r[1] for r in rows]

    def columns(self, table):
        """column name -> Snowflake type, via INFORMATION_SCHEMA."""
        q = (f"SELECT COLUMN_NAME, DATA_TYPE FROM {self.database}.INFORMATION_SCHEMA.COLUMNS "
             f"WHERE TABLE_SCHEMA = '{self.schema}' AND TABLE_NAME = '{table.upper()}' ORDER BY ORDINAL_POSITION")
        _, rows = self.rows(q)
        return {r[0]: (r[1] or "").upper() for r in rows}
