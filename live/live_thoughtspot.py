"""Live stand-in for a ThoughtSpot instance: real LLM agent + real SQL engine,
serving ThoughtSpot's MCP (Spotter 3) and REST v2 shapes.

Same wire protocol as the mock, so Coverage Lens, the day-0 probe, and the
MCP-on-MCP wrapper run against it unchanged -- but the "Spotter" here is a
real LLM making real judgement calls over a real query engine. Its mistakes
(unrequested filters, silent narration drops) are organic, not scripted.

Run:  python -m live.live_thoughtspot --port 8766
Env:  GEMINI_API_KEY (or OPENAI_BASE_URL+OPENAI_API_KEY) for a real LLM;
      without them a deterministic offline fallback keeps the demo alive.
"""
import argparse
import json
import os
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from live.agent import Agent  # noqa: E402


def _make_engine():
    """SQLite demo engine by default; Snowflake when SNOWFLAKE_ACCOUNT is set."""
    if os.environ.get("SNOWFLAKE_ACCOUNT"):
        from live.snow_engine import SnowflakeEngine
        return SnowflakeEngine()
    from live.engine import Engine
    return Engine()


DS_ID = "snowflake-model" if os.environ.get("SNOWFLAKE_ACCOUNT") else "live-retail-model"
TOKEN = "live-token-123"

from live.engine import QueryError, RECORD_LIMIT_DEFAULT  # noqa: E402

ENGINE = _make_engine()
AGENT = Agent(ENGINE)
SESSIONS = {}
# AGENT.last_audit_query is shared mutable state: capture it under this lock so
# concurrent questions never read each other's audit spec.
PLAN_LOCK = threading.Lock()

TOOLS = ["create_analysis_session", "send_session_message", "get_session_updates",
         "create_dashboard", "search_objects", "list_orgs", "switch_org", "check_connectivity"]


def session_updates(sid, raw):
    s = SESSIONS[sid]
    s["polls"] += 1
    if s["polls"] == 1:
        if raw:
            return {"is_done": False, "session_updates": [
                {"type": "notification", "group_id": "g1", "code": "TOOL",
                 "metadata": {"type": "tool", "tool_name": "search", "tool_title": "Choosing data and columns"}},
                {"id": "t1", "type": "text-chunk", "group_id": "g1",
                 "content": "Interpreting the question. ",
                 "metadata": {"format": "markdown", "type": "thinking"}}]}
        return {"is_done": False, "session_updates": [
            {"type": "step_notification", "is_thinking": True, "text": "Choosing data and columns"},
            {"type": "text_chunk", "is_thinking": True, "text": "Interpreting the question. "}]}
    query, title = s["plan"]
    t0 = time.time()
    print(f"[agent] executing answer query: {query}", file=sys.stderr, flush=True)
    try:
        result = ENGINE.search(query)
    except QueryError as e:
        if isinstance(query, str) and query.lstrip().upper().startswith("SELECT"):
            repaired = None
            with PLAN_LOCK:
                repaired = AGENT.repair_sql(s["question"], query, str(e))
                if not repaired:
                    raise  # surface the LLM's SQL error honestly instead of answering a different measure
                query, title = repaired
                s["plan"] = (query, title)
                s["audit_query"] = getattr(AGENT, "last_audit_query", "")
            print(f"[agent] SQL failed ({str(e)[:100]}); retrying with repaired SQL...", file=sys.stderr, flush=True)
            result = ENGINE.search(query)
        else:
            print(f"[agent] answer query failed ({e}); trying fallback measure", file=sys.stderr, flush=True)
            fallback = (getattr(ENGINE, "measures", None) or ["revenue"])[0].replace("_", " ").lower()
            result = ENGINE.search(f"[{fallback}]")
    nrows = len(result["contents"][0]["data_rows"])
    print(f"[agent] answer query returned {nrows} row(s) in {time.time() - t0:.1f}s; writing narration...",
          file=sys.stderr, flush=True)
    text = AGENT.narrate(s["question"], query, result)
    res = result["contents"][0]
    truncated = res["available_data_row_count"] > len(res["data_rows"])
    warnings = [{"warningType": "ROW_LIMIT"}] if truncated else []
    gen = {"session_id": sid, "gen_no": 1}
    if raw:
        ups = [{"id": "t2", "type": "text-chunk", "group_id": "g2", "content": text,
                "metadata": {"format": "markdown", "type": "text"}},
               {"id": "a1", "type": "answer", "group_id": "g2", "title": title,
                "answer_id": json.dumps(gen),
                "metadata": {"sage_query": query, "audit_query": s.get("audit_query", ""),
                             "session_id": sid, "gen_no": 1,
                             "warning_details": warnings, "ambiguous_phrases": [],
                             "query_intent": "aggregate", "sub_queries": [],
                             "worksheet_id": DS_ID, "type": "answer"}}]
    else:
        ups = [{"type": "text_chunk", "is_thinking": False, "text": text},
               {"type": "answer", "is_thinking": False, "answer_id": json.dumps(gen),
                "answer_title": title, "answer_data_source_id": DS_ID, "answer_query": query,
                "audit_query": s.get("audit_query", ""),
                "iframe_url": f"http://localhost/live/answer/{sid}"}]
    return {"is_done": True, "session_updates": ups}


def call_tool(name, args, raw):
    if name == "check_connectivity":
        return {"success": True, "agent": AGENT.provider.name}
    if name == "create_analysis_session":
        sid = str(uuid.uuid4())
        SESSIONS[sid] = {"ds": args.get("data_source_id") or DS_ID, "polls": 0, "plan": None}
        return {"analytical_session_id": sid}
    if name == "send_session_message":
        s = SESSIONS[args["analytical_session_id"]]
        s["question"] = args["message"]
        with PLAN_LOCK:  # keep last_audit_query paired with the plan it belongs to
            s["plan"] = AGENT.plan(args["message"])  # the LLM call happens here
            s["audit_query"] = getattr(AGENT, "last_audit_query", "")
        s["polls"] = 0
        return {"success": True}
    if name == "get_session_updates":
        return session_updates(args["analytical_session_id"], raw)
    return {"status": "error", "error": {"code": "NOT_IMPLEMENTED", "message": name, "retryable": False}}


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
        try:
            self.wfile.write(body)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass  # client closed the tab or timed out while the query was running

    def _authed(self):
        return self.headers.get("Authorization") == f"Bearer {TOKEN}"

    def do_GET(self):
        if self.path.startswith("/api/rest/2.0/system"):
            if not self._authed():
                return self._json(401, {"error": "unauthorized"})
            return self._json(200, {"release_version": "live-1.0 (agent:%s)" % AGENT.provider.name,
                                    "type": "LIVE"})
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
                return self._json(200, ENGINE.search(body["query_string"],
                                                     body.get("record_size", RECORD_LIMIT_DEFAULT)))
            except QueryError as e:
                return self._json(400, {"error": {"message": str(e)}})
        if u.path == "/api/rest/2.0/metadata/tml/export":
            return self._json(200, [{"edoc": "model:\n  name: Retail (live)\n", "info": {"type": "model"}}])
        if u.path.startswith("/token/mcp"):
            if not self.headers.get("x-ts-host"):
                return self._json(400, {"error": "x-ts-host header required"})
            raw = parse_qs(u.query).get("enable-raw-session-updates", ["false"])[0] == "true"
            return self._mcp(body, raw)
        self._json(404, {"error": "not found"})

    def _mcp(self, msg, raw):
        mid, method = msg.get("id"), msg.get("method")
        if mid is None:
            self.send_response(202)
            self.end_headers()
            return
        if method == "initialize":
            return self._json(200, {"jsonrpc": "2.0", "id": mid, "result": {
                "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
                "serverInfo": {"name": "live-agentic-analytics", "version": AGENT.provider.name}}},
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


def serve(port=8766):
    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8766)
    a = ap.parse_args()
    print(f"live backend on http://127.0.0.1:{a.port}  agent={AGENT.provider.name}  "
          f"(MCP: /token/mcp, REST: /api/rest/2.0)")
    serve(a.port).serve_forever()
