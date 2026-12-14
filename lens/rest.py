"""ThoughtSpot REST API v2 client: auth token + searchdata. Standard library only.

searchdata runs a search-token query deterministically and returns rows.
Coverage Lens uses it for every denominator probe, so the denominator is
computed by the query engine, never by an LLM.

Endpoint paths are ThoughtSpot REST v2 as I know them; the day-0 probe
checks each one against your instance before you rely on it.
"""
import json
import urllib.error
import urllib.request


class RestError(RuntimeError):
    pass


class ThoughtSpotREST:
    def __init__(self, host, token=None, timeout=180, record_size=5000):
        self.host = host.rstrip("/")
        if not self.host.startswith("http"):
            self.host = "https://" + self.host
        self.token = token
        self.timeout = timeout
        self.record_size = record_size

    @property
    def host_header(self):
        return self.host.split("://", 1)[1]

    def _post(self, path, body):
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(
            self.host + path, data=json.dumps(body).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                raw = r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise RestError(f"{path} -> HTTP {e.code}: {e.read().decode('utf-8','replace')[:400]}") from None
        except urllib.error.URLError as e:
            raise RestError(f"{path} -> cannot reach {self.host}: {e.reason}") from None
        return json.loads(raw) if raw.strip() else {}

    def _get(self, path):
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        req = urllib.request.Request(self.host + path, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8", "replace") or "{}")
        except urllib.error.HTTPError as e:
            raise RestError(f"{path} -> HTTP {e.code}: {e.read().decode('utf-8','replace')[:400]}") from None
        except urllib.error.URLError as e:
            raise RestError(f"{path} -> cannot reach {self.host}: {e.reason}") from None

    def login(self, username, password=None, secret_key=None, validity_s=3600):
        body = {"username": username, "validity_time_in_sec": validity_s}
        if secret_key:
            body["secret_key"] = secret_key
        else:
            body["password"] = password
        resp = self._post("/api/rest/2.0/auth/token/full", body)
        self.token = resp.get("token")
        if not self.token:
            raise RestError(f"No token in auth response: {list(resp)}")
        return self.token

    def system_info(self):
        return self._get("/api/rest/2.0/system")

    def searchdata(self, query_string, data_source_id):
        resp = self._post(
            "/api/rest/2.0/searchdata",
            {
                "query_string": query_string,
                "logical_table_identifier": data_source_id,
                "data_format": "COMPACT",
                "record_offset": 0,
                "record_size": self.record_size,
            },
        )
        return Result.from_response(resp, self.record_size)

    def export_tml(self, guid):
        return self._post(
            "/api/rest/2.0/metadata/tml/export",
            {"metadata": [{"identifier": guid}], "export_associated": False, "export_fqn": True},
        )


class Result:
    def __init__(self, columns, rows, available=None, record_size=None):
        self.columns = columns
        self.rows = rows
        self.available = available
        self.truncated = bool(
            (available is not None and available > len(rows))
            or (record_size is not None and len(rows) >= record_size)
        )

    @classmethod
    def from_response(cls, resp, record_size):
        contents = resp.get("contents") or [{}]
        c = contents[0]
        cols = c.get("column_names") or []
        rows = c.get("data_rows") or []
        avail = c.get("available_data_row_count")
        return cls(cols, rows, avail, record_size)

    def numeric_columns(self):
        out = []
        for i, name in enumerate(self.columns):
            vals = [r[i] for r in self.rows if r[i] is not None]
            if vals and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
                out.append(name)
        return out

    def col(self, name):
        return self.columns.index(name)

    def total(self, measure_col):
        i = self.col(measure_col)
        return float(sum(r[i] for r in self.rows if isinstance(r[i], (int, float))))
