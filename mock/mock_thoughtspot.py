"""Offline stand-in for a ThoughtSpot instance: MCP (Spotter 3 tools) + REST.

Shapes follow ThoughtSpot's published MCP tool reference (Spotter 3) and
REST v2 searchdata. The *behaviour* is scripted: "Spotter" here picks a
search-token query by keyword and narrates from the real numbers. It
exists so Coverage Lens can be built and tested before a trial exists.
It is not a model of Spotter's accuracy.

Run:  python -m mock.mock_thoughtspot --port 8765
"""
import argparse
import csv
import json
import os
import re
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from lens import tokens as tk  # noqa: E402
from mock import make_data  # noqa: E402

DS_ID = "mock-retail-model"
MEASURES = {"revenue", "units"}
DIM_COLS = {"store manager"}
TOKEN = "mock-token-123"
RECORD_LIMIT_DEFAULT = 5000


def _load():
    if not os.path.exists(make_data.FACT):
        make_data.build()
    with open(make_data.FACT) as f:
        facts = list(csv.DictReader(f))
    for r in facts:
        r["revenue"] = float(r["revenue"])
        r["units"] = int(r["units"])
        r["region"] = r["region"] or None
    dim = {}
    with open(make_data.DIM) as f:
        for r in csv.DictReader(f):
            dim.setdefault(r["store_id"], []).append(r["store_manager"])
    return facts, dim


FACTS, DIM = _load()


def _col(name):
    return name.lower().replace("_", " ").strip()


def _field(name):
    return {"order id": "order_id", "store manager": "store_manager", "store id": "store_id"}.get(name, name)


def _display(name, measure):
    return ("Total " + name.title()) if measure else name.title()


class QueryError(Exception):
    pass


def search(query, record_size=RECORD_LIMIT_DEFAULT):
    toks = tk.parse(query)
    known = {"order id", "year", "month", "region", "channel", "product", "store id",
             "currency", "revenue", "units", "store manager"}
    cols = [_col(t.column) for t in toks if t.kind == "column"]
    for t in toks:
        if t.column and _col(t.column) not in known:
            raise QueryError(f"Unknown column [{t.column}]")
    measures = [c for c in cols if c in MEASURES]
    attrs = [c for c in cols if c not in MEASURES]
    filters = [t for t in toks if t.kind == "filter"]
    top = next((int(t.value) for t in toks if t.kind == "top"), None)

    rows = []
    for r in FACTS:
        ok = True
        for f in filters:
            v = r[_field(_col(f.column))]
            v = "" if v is None else str(v).lower()
            if f.op == "=" and v != f.value.lower():
                ok = False
            elif f.op == "!=" and v == f.value.lower():
                ok = False
        if not ok:
            continue
        if "store manager" in attrs:  # join to store dim (duplicate S07 fans out)
            for m in DIM.get(r["store_id"], []):
                rows.append({**r, "store_manager": m})
        else:
            rows.append(r)

    groups = {}
    for r in rows:
        key = tuple(r[_field(a)] for a in attrs)
        if attrs and any(k is None or k == "" for k in key):
            continue  # simulated inner join: null keys drop out of grouped answers
        acc = groups.setdefault(key, [0.0] * len(measures))
        for i, m in enumerate(measures):
            acc[i] += r[m]
    out = [list(k) + [round(v, 2) for v in vals] for k, vals in groups.items()]
    if measures:
        out.sort(key=lambda x: -x[len(attrs)])
    if top:
        out = out[:top]
    available = len(out)
    out = out[:record_size]
    columns = [_display(a, False) for a in attrs] + [_display(m, True) for m in measures]
    return {"contents": [{"column_names": columns, "data_rows": out,
                          "returned_data_row_count": len(out),
                          "available_data_row_count": available,
                          "record_size": record_size}]}


# ---------------------------------------------------------------- "Spotter"
def plan(question):
    q = question.lower()
    yr = re.search(r"\b(2024|2025)\b", q)
    year = yr.group(1) if yr else "2025"   # assumes "this year" when unstated
    if "manager" in q:
        return f"[revenue] [store manager] [year] = '{year}'", "Revenue by store manager"
    if "top" in q and "product" in q:
        n = re.search(r"top\s+(\d+)", q)
        return f"top {n.group(1) if n else 5} [product] [revenue] [year] = '{year}'", "Top products by revenue"
    if "order" in q:
        return "[revenue] [order id]", "Revenue by order"
    if "region" in q:
        chan = "" if ("store" in q or "all channels" in q) else " [channel] = 'online'"
        return f"[revenue] [region] [year] = '{year}'{chan}", "Revenue by region"
    if "channel" in q:
        return f"[revenue] [channel] [year] = '{year}'", "Revenue by channel"
    return f"[revenue] [year] = '{year}'", "Total revenue"


def narrate(query, title):
    res = search(query)["contents"][0]
    rows, cols = res["data_rows"], res["column_names"]
    year = re.search(r"'(20\d\d)'", query)
    when = f" in {year.group(1)}" if year else ""
    if len(cols) == 1:
        return f"Total revenue{when} was {rows[0][0]:,.0f}."
    lead = ", ".join(f"{r[0]} ({r[-1]:,.0f})" for r in rows[:3])
    return f"{title}{when}: the leaders are {lead}. {len(rows)} groups in all."


SESSIONS = {}


def session_updates(sid, raw):
    s = SESSIONS[sid]
    s["polls"] += 1
    query, title = s["plan"]
    if s["polls"] == 1:
        if raw:
            return {"is_done": False, "session_updates": [
                {"type": "notification", "group_id": "g1", "code": "TOOL",
                 "metadata": {"type": "tool", "tool_name": "search", "tool_title": "Choosing data and columns"}},
                {"id": "t1", "type": "text-chunk", "group_id": "g1", "content": "Interpreting the question. ",
                 "metadata": {"format": "markdown", "type": "thinking"}}]}
        return {"is_done": False, "session_updates": [
            {"type": "step_notification", "is_thinking": True, "text": "Choosing data and columns"},
            {"type": "text_chunk", "is_thinking": True, "text": "Interpreting the question. "}]}
    text = narrate(query, title)
    truncated = "[order id]" in query
    warnings = [{"warningType": "ROW_LIMIT"}] if truncated else []
    gen = {"session_id": sid, "gen_no": 1}
    if raw:
        ups = [{"id": "t2", "type": "text-chunk", "group_id": "g2", "content": text,
                "metadata": {"format": "markdown", "type": "text"}},
               {"id": "a1", "type": "answer", "group_id": "g2", "title": title,
                "answer_id": json.dumps(gen),
                "metadata": {"sage_query": query, "session_id": sid, "gen_no": 1,
                             "warning_details": warnings, "ambiguous_phrases": [],
                             "query_intent": "aggregate", "sub_queries": [],
                             "worksheet_id": DS_ID, "type": "answer"}}]
    else:
        ups = [{"type": "text_chunk", "is_thinking": False, "text": text},
               {"type": "answer", "is_thinking": False, "answer_id": json.dumps(gen),
                "answer_title": title, "answer_data_source_id": DS_ID, "answer_query": query,
                "iframe_url": f"http://localhost/mock/answer/{sid}"}]
    return {"is_done": True, "session_updates": ups}


TOOLS = ["create_analysis_session", "send_session_message", "get_session_updates",
         "create_dashboard", "search_objects", "list_orgs", "switch_org", "check_connectivity"]


def call_tool(name, args, raw):
    if name == "check_connectivity":
        return {"success": True}
    if name == "create_analysis_session":
        sid = str(uuid.uuid4())
        SESSIONS[sid] = {"ds": args.get("data_source_id") or DS_ID, "polls": 0, "plan": None}
        return {"analytical_session_id": sid}
    if name == "send_session_message":
        s = SESSIONS[args["analytical_session_id"]]
        s["plan"], s["polls"] = plan(args["message"]), 0
        return {"success": True}
    if name == "get_session_updates":
        return session_updates(args["analytical_session_id"], raw)
    return {"status": "error", "error": {"code": "NOT_MOCKED", "message": name, "retryable": False}}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, code, obj, headers=None):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _authed(self):
        return self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def do_GET(self):
        if self.path.startswith("/api/rest/2.0/system"):
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            return self._json(200, {"release_version": "mock-26.10.0.cl", "type": "MOCK"})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        u = urlparse(self.path)
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if u.path == "/api/rest/2.0/auth/token/full":
            if body.get("username") and (body.get("password") or body.get("secret_key")):
                return self._json(200, {"token": TOKEN, "valid_for_username": body["username"]})
            return self._json(401, {"error": "bad credentials"})
        if not self._authed():
            return self._json(401, {"error": "unauthorized"})
        if u.path == "/api/rest/2.0/searchdata":
            try:
                return self._json(200, search(body["query_string"], body.get("record_size", RECORD_LIMIT_DEFAULT)))
            except QueryError as e:
                return self._json(400, {"error": {"message": str(e)}})
        if u.path == "/api/rest/2.0/metadata/tml/export":
            return self._json(200, [{"edoc": "model:\n  name: Retail (mock)\n", "info": {"type": "model"}}])
        if u.path.startswith("/token/mcp"):
            if not self.headers.get("x-ts-host"):
                return self._json(400, {"error": "x-ts-host header required"})
            raw = parse_qs(u.query).get("enable-raw-session-updates", ["false"])[0] == "true"
            return self._mcp(body, raw)
        self._json(404, {"error": "not found"})

    def _mcp(self, msg, raw):
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:  # notification
            self.send_response(202)
            self.end_headers()
            return
        if method == "initialize":
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "mock-thoughtspot-spotter3", "version": "2026-05-01"}}},
                {"Mcp-Session-Id": str(uuid.uuid4())})
        if method == "tools/list":
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "tools": [{"name": n, "inputSchema": {"type": "object"}} for n in TOOLS]}})
        if method == "tools/call":
            p = msg["params"]
            try:
                out = call_tool(p["name"], p.get("arguments", {}), raw)
                res = {"content": [{"type": "text", "text": json.dumps(out)}]}
            except Exception as e:
                res = {"content": [{"type": "text", "text": str(e)}], "isError": True}
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": res})
        return self._json(200, {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": method}})


def serve(port=8765):
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    return srv


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    print(f"mock ThoughtSpot on http://127.0.0.1:{a.port}  (MCP: /token/mcp, REST: /api/rest/2.0)")
    serve(a.port).serve_forever()
