"""Snowflake client. Standard library only.

Two auth paths, chosen automatically:
  - password  (SNOWFLAKE_USER + SNOWFLAKE_PASSWORD): the same login-request
              flow the official drivers use -> master token -> legacy
              /queries/v1/query-request endpoint. Works on accounts where
              the SQL API refuses password/basic auth. If the account enforces
              TOTP MFA, supply SNOWFLAKE_PASSCODE (or enter the 6-digit code
              at the prompt on an interactive terminal).
  - key-pair  (snowflake_key.p8 or SNOWFLAKE_PRIVATE_KEY): RS256 JWT as
              Bearer token against the SQL API (/api/v2/statements).
              Set SNOWFLAKE_AUTH=keypair to prefer the key when a password
              is also configured.

Either way, `rows(statement)` -> (column_names, rows-as-native-types) is the
only surface the probe layer needs.
"""
import base64
import hashlib
import json
import os
import sys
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
                 schema=None, warehouse=None, role=None, timeout=None,
                 private_key=None, passcode=None):
        e = os.environ
        default_key = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                   "snowflake_key.p8")
        self.account = (account if account is not None else e.get("SNOWFLAKE_ACCOUNT", "")).strip()
        self.user = user if user is not None else e.get("SNOWFLAKE_USER", "")
        self.password = e.get("SNOWFLAKE_PASSWORD", "") if password is None else password
        self.passcode = e.get("SNOWFLAKE_PASSCODE", "") if passcode is None else passcode
        self.database = database if database is not None else e.get("SNOWFLAKE_DATABASE", "")
        self.schema = schema if schema is not None else e.get("SNOWFLAKE_SCHEMA", "")
        self.warehouse = warehouse if warehouse is not None else e.get("SNOWFLAKE_WAREHOUSE", "")
        self.role = (role if role is not None else e.get("SNOWFLAKE_ROLE", "")) or None
        self.private_key = private_key if private_key is not None else (
            e.get("SNOWFLAKE_PRIVATE_KEY", "") or (default_key if os.path.exists(default_key) else ""))
        self.auth = (e.get("SNOWFLAKE_AUTH", "") or "").lower()
        self.use_key = bool(self.private_key) and (not self.password or self.auth in ("key", "keypair", "jwt"))
        self.timeout = int(timeout if timeout is not None else e.get("LENS_HTTP_TIMEOUT", "1800"))
        if not (self.account and self.user and (self.password or self.private_key)):
            raise SnowError("Set SNOWFLAKE_ACCOUNT and SNOWFLAKE_USER, plus either "
                            "SNOWFLAKE_PASSWORD or a private key file.")
        self.host = f"https://{self.account}.snowflakecomputing.com"
        self._token = None
        self._token_time = 0.0

    # -- password flow (driver protocol) -----------------------------------
    def _login_attempt(self, passcode=""):
        data = {
            "ACCOUNT_NAME": self.account,
            "LOGIN_NAME": self.user,
            "PASSWORD": self.password,
            "WAREHOUSE": self.warehouse,
            **({"ROLE": self.role} if self.role else {}),
            **({"PASSCODE": passcode, "EXT_AUTHN_DUO_METHOD": "passcode"} if passcode else {}),
        }
        params = [f"requestId={uuid.uuid4()}"]
        if self.warehouse:
            params.append(f"warehouse={self.warehouse}")
        if self.database:
            params.append(f"databaseName={self.database}")
        if self.schema:
            params.append(f"schemaName={self.schema}")
        req = urllib.request.Request(f"{self.host}/session/v1/login-request?{'&'.join(params)}",
                                     data=json.dumps({"data": data}).encode(),
                                     headers=self._base_headers(), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            raise SnowError(f"Snowflake login failed: HTTP {e.code}: "
                            f"{e.read().decode('utf-8', 'replace')[:300]}") from None
        except urllib.error.URLError as e:
            raise SnowError(f"Cannot reach Snowflake at {self.host}: {e.reason}") from None

    def _login(self):
        resp = self._login_attempt(self.passcode)
        d = resp.get("data") or {}
        msg = str(resp.get("message") or d.get("errorMessage") or "")
        if not d.get("token") and d.get("nextAction") == "RETRY_LOGIN" and not self.passcode:
            if "totp" in msg.lower() or "mfa" in msg.lower():
                if sys.stdin and sys.stdin.isatty():
                    try:
                        code = input("Snowflake MFA: enter the 6-digit TOTP code from your authenticator app: ").strip()
                    except (EOFError, KeyboardInterrupt):
                        code = ""
                    if code:
                        resp = self._login_attempt(code)
                        d = resp.get("data") or {}
                        msg = str(resp.get("message") or d.get("errorMessage") or msg)
        token = d.get("token")
        if not token:
            detail = msg or f"unexpected response keys: {list(d)}"
            raise SnowError(f"Snowflake login failed ({self.user}): {detail}")
        self._token = token
        self._token_time = time.time()

    def _token_header(self):
        if self.use_key:
            return "Bearer " + self._jwt()
        if not self._token:
            self._login()
        return 'Snowflake Token="%s"' % self._token

    # -- key-pair flow (SQL API) -------------------------------------------
    def _jwt(self):
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import padding
        try:
            if "BEGIN" in self.private_key:  # inline PEM (e.g. pasted into an env var)
                key = serialization.load_pem_private_key(self.private_key.encode(), password=None)
            else:
                with open(self.private_key, "rb") as f:
                    key = serialization.load_pem_private_key(f.read(), password=None)
        except (OSError, TypeError, ValueError) as e:
            raise SnowError(f"Cannot load Snowflake private key {self.private_key[:40]}...: {e}") from None
        der = key.public_key().public_bytes(serialization.Encoding.DER,
                                            serialization.PublicFormat.SubjectPublicKeyInfo)
        fp = "SHA256:" + base64.b64encode(hashlib.sha256(der).digest()).decode()
        account = self.account.upper().replace(".", "-")
        qualified = f"{account}.{self.user.upper()}"
        enc = lambda o: base64.urlsafe_b64encode(json.dumps(o).encode()).rstrip(b"=").decode()
        now = int(time.time())
        body = {"iss": f"{qualified}.{fp}", "sub": qualified, "iat": now, "exp": now + 3540}
        signing_input = f"{enc({'alg': 'RS256', 'typ': 'JWT'})}.{enc(body)}"
        sig = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
        return signing_input + "." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()

    # -- execution ----------------------------------------------------------
    def _base_headers(self):
        return {"Content-Type": "application/json", "Accept": "application/json",
                "User-Agent": "coverage-lens"}

    def rows(self, statement):
        """-> (column_names, rows). Raises SnowError on any failure."""
        t0 = time.time()
        print(f"[snow] SQL> {' '.join(statement.split())}", file=sys.stderr, flush=True)
        if self.use_key:
            cols, rows = self._rows_sqlapi(statement)
        else:
            cols, rows = self._rows_legacy(statement)
        print(f"[snow] done in {time.time() - t0:.1f}s, {len(rows)} row(s)", file=sys.stderr, flush=True)
        return cols, rows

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
                                     headers={**self._base_headers(), "Authorization": self._token_header(),
                                              "X-Snowflake-Authorization-Token-Type": "KEYPAIR_JWT"},
                                     method="POST")
        resp = None
        for attempt in range(4):  # the gateway sometimes 408s a submission under load
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as r:
                    resp = json.loads(r.read().decode("utf-8", "replace"))
                break
            except urllib.error.HTTPError as e:
                if e.code == 408 and attempt < 3:
                    print(f"[snow] submission HTTP 408; retrying ({attempt + 1}/3)...",
                          file=sys.stderr, flush=True)
                    time.sleep(5)
                    continue
                raise SnowError(f"HTTP {e.code}: {e.read().decode('utf-8', 'replace')[:400]}") from None
            except urllib.error.URLError as e:
                raise SnowError(f"Cannot reach Snowflake at {self.host}: {e.reason}") from None
        poll_start = time.time()
        deadline = poll_start + self.timeout
        handle = resp.get("statementHandle")
        last_beat = poll_start
        retries = 0
        if resp.get("code") == "333334" and handle:
            print(f"[snow] query running asynchronously (handle {handle}); polling...", file=sys.stderr, flush=True)
        while resp.get("code") == "333334" and resp.get("statementHandle") and time.time() < deadline:
            time.sleep(min(4 + 2 * retries, 15))  # growing backoff: 4s, 6s, 8s ... capped at 15s
            status_req = urllib.request.Request(
                f"{self.host}/api/v2/statements/{resp['statementHandle']}",
                headers={**self._base_headers(), "Authorization": self._token_header(),
                         "X-Snowflake-Authorization-Token-Type": "KEYPAIR_JWT"})
            try:
                with urllib.request.urlopen(status_req, timeout=30) as r:
                    resp = json.loads(r.read().decode("utf-8", "replace"))
                retries = 0
            except urllib.error.HTTPError as e:
                if e.code == 408:
                    # this gateway signals "statement still executing" as 408;
                    # the handle stays valid, so keep polling to the deadline
                    if time.time() - last_beat >= 20:
                        last_beat = time.time()
                        print(f"[snow] still running... {time.time() - poll_start:.0f}s elapsed",
                              file=sys.stderr, flush=True)
                    continue
                if e.code in (429, 500, 502, 503, 504):
                    retries += 1
                    if retries > 10:
                        raise SnowError(
                            f"Snowflake status poll failed repeatedly (HTTP {e.code}) for handle {handle}. "
                            f"The query is still running server-side — on an X-Small warehouse heavy "
                            f"group-bys can outlast the gateway; resize the warehouse or retry.") from None
                    print(f"[snow] transient poll error HTTP {e.code}; retrying ({retries}/10)...",
                          file=sys.stderr, flush=True)
                    continue
                raise SnowError(f"Snowflake status poll failed: HTTP {e.code}: "
                                f"{e.read().decode('utf-8', 'replace')[:200]}") from None
            except urllib.error.URLError as e:
                retries += 1
                if retries > 10:
                    raise SnowError(f"Snowflake status poll failed repeatedly ({e.reason}) "
                                    f"for handle {handle}") from None
                print(f"[snow] transient poll error ({e.reason}); retrying ({retries}/10)...",
                      file=sys.stderr, flush=True)
                continue
            if resp.get("code") == "333334" and time.time() - last_beat >= 10:
                last_beat = time.time()
                print(f"[snow] still running... {time.time() - poll_start:.0f}s elapsed",
                      file=sys.stderr, flush=True)
        if resp.get("code") == "333334":
            raise SnowError(f"Query timed out after {self.timeout}s (handle {handle})")
        if resp.get("code") and str(resp["code"]) != "090001":
            raise SnowError(f"{resp['code']}: {str(resp.get('message'))[:300]}")
        meta = resp.get("resultSetMetaData") or {}
        row_type = meta.get("rowType") or []
        cols = [c.get("name", "") for c in row_type]
        rows = [[_coerce(v, c.get("type", "text"), c.get("scale")) for v, c in zip(r, row_type)]
                for r in (resp.get("data") or [])]
        return cols, rows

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
