"""Coverage Lens web panel. Standard library only.

  python server.py --mock            # offline: starts the scripted mock in-process
  python server.py --live-agent      # live agent: real LLM + SQL engine in-process
  python server.py                   # ThoughtSpot: reads TS_* settings from the environment

Open http://127.0.0.1:8080
"""
import argparse
import json
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from lens.app import Lens, Settings, load_dotenv, summarize

HERE = os.path.dirname(os.path.abspath(__file__))
STATE = {"lens": None, "mode": "", "jobs": {}, "lock": threading.Lock(), "info": {}}


def start_mock(port=8765):
    from mock import mock_thoughtspot as m
    srv = m.serve(port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return Settings({
        "TS_HOST": f"http://127.0.0.1:{port}", "TS_USERNAME": "demo", "TS_PASSWORD": "demo",
        "TS_MCP_BASE": f"http://127.0.0.1:{port}/token/mcp",
        "LENS_CONFIG": os.path.join(HERE, "config.mock.json"),
    })


def run_batch(job_id, questions, ds):
    job = STATE["jobs"][job_id]
    lens = STATE["lens"]

    def on_result(r):
        with STATE["lock"]:
            job["results"].append(r)

    lens.batch(questions, ds, on_result=on_result)
    job["summary"] = summarize(job["results"])
    job["done"] = True


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        if not isinstance(body, (bytes, bytearray)):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass  # client went away mid-response (proxy timeout, tab closed)

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(os.path.join(HERE, "static", "index.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/api/health":
            return self._send(200, {"mode": STATE["mode"], **STATE["info"]})
        if self.path.startswith("/api/batch/"):
            job = STATE["jobs"].get(self.path.rsplit("/", 1)[-1])
            if not job:
                return self._send(404, {"error": "no such job"})
            return self._send(200, job)
        if self.path == "/api/questions":
            cfg = (STATE["lens"].s.config if STATE["lens"] else {}) or {}
            if cfg.get("questions"):
                return self._send(200, {"questions": list(cfg["questions"])})
            name = "questions_seeded.txt" if STATE["mode"] in ("mock", "live-agent") else "questions_live.txt"
            with open(os.path.join(HERE, name)) as f:
                return self._send(200, {"questions": [l.strip() for l in f if l.strip() and not l.startswith("#")]})
        self._send(404, {"error": "not found"})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
        if self.path == "/api/ask":
            q = (body.get("question") or "").strip()
            if not q:
                return self._send(400, {"error": "question is empty"})
            try:
                return self._send(200, STATE["lens"].ask(q, body.get("data_source_id") or None))
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                return  # client already gone; nothing useful to send
            except Exception as e:
                try:
                    return self._send(502, {"error": str(e)})
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    return
        if self.path == "/api/batch":
            qs = [q.strip() for q in body.get("questions", []) if q.strip()]
            if not qs:
                return self._send(400, {"error": "no questions"})
            jid = uuid.uuid4().hex[:8]
            STATE["jobs"][jid] = {"id": jid, "total": len(qs), "results": [], "done": False, "summary": None}
            threading.Thread(target=run_batch, args=(jid, qs, body.get("data_source_id") or None),
                             daemon=True).start()
            return self._send(200, {"job": jid})
        self._send(404, {"error": "not found"})


def start_live_agent(port=8766):
    from live import live_thoughtspot as lt
    srv = lt.serve(port)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    settings = Settings({
        "TS_HOST": f"http://127.0.0.1:{port}", "TS_USERNAME": "demo", "TS_PASSWORD": "demo",
        "TS_MCP_BASE": f"http://127.0.0.1:{port}/token/mcp",
        "TS_DATA_SOURCE_ID": "live-retail-model",
        # a user-supplied LENS_CONFIG (custom dataset) wins over the bundled demo config;
        # the live backend reads the same variable, so both sides stay on one schema
        "LENS_CONFIG": os.environ.get("LENS_CONFIG") or os.path.join(HERE, "config.live.json"),
    })
    auto = getattr(lt.ENGINE, "auto_config", None)
    if auto:  # drop-and-ask mode: engine sniffed the CSVs, mirror its accounting config
        settings.config.update(auto)
    return settings


def main():
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true", help="run against the bundled offline mock")
    ap.add_argument("--live-agent", action="store_true",
                    help="run against the in-process live backend (real LLM + SQL engine)")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PORT", 8080)))
    a = ap.parse_args()
    if a.mock:
        settings, STATE["mode"] = start_mock(int(os.environ.get("MOCK_PORT", 8765))), "mock"
    elif a.live_agent:
        settings, STATE["mode"] = start_live_agent(int(os.environ.get("LIVE_PORT", 8766))), "live-agent"
    else:
        settings, STATE["mode"] = Settings(), "thoughtspot"
    lens = Lens(settings)
    STATE["lens"] = lens
    STATE["info"] = {"host": lens.rest.host_header,
                     "mcp_server": (lens.mcp.server_info or {}).get("serverInfo", {}),
                     "mcp_api_version": settings.api_version,
                     "engine": "snowflake" if os.environ.get("SNOWFLAKE_ACCOUNT") else "local",
                     "data_source_id": settings.config.get("data_source_id", "")}
    if a.mock or a.live_agent:
        lens.spotter.poll_interval = 0.1
    host = "0.0.0.0" if os.environ.get("PORT") else "127.0.0.1"
    print(f"Coverage Lens ({STATE['mode']}) on http://{host}:{a.port}")
    ThreadingHTTPServer((host, a.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
