"""Day-0 probe: run this first against your trial, before trusting anything else.

It answers, from your own instance rather than from docs:
  - does auth work, and what release is the instance on
  - which MCP tool set the server exposes at each api-version
    (create_analysis_session etc. = Spotter 3 tools; getAnswer etc. = legacy)
  - what one Spotter answer's stream actually contains (search tokens,
    warnings, ambiguous phrases) in raw and default modes
  - whether searchdata and TML export work, which Coverage Lens needs

  python day0_probe.py                       # live, reads TS_* env vars
  python day0_probe.py --mock                # dry run against the bundled mock
  python day0_probe.py --question "Revenue by region"

Writes day0_report.json and day0_stream_raw.json next to this file.
"""
import argparse
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(errors="replace")
    sys.stderr.reconfigure(errors="replace")

from lens.app import Settings, load_dotenv  # noqa: E402
from lens.mcp_client import MCPClient, MCPError  # noqa: E402
from lens.rest import RestError, ThoughtSpotREST  # noqa: E402
from lens.spotter import SpotterSession, mcp_url  # noqa: E402

SPOTTER3 = {"create_analysis_session", "send_session_message", "get_session_updates"}
LEGACY = {"getAnswer", "getRelevantQuestions", "getDataSourceSuggestions", "createLiveboard"}

report = {"started": time.strftime("%Y-%m-%d %H:%M:%S"), "checks": []}


def record(name, status, detail="", data=None):
    report["checks"].append({"check": name, "status": status, "detail": detail, "data": data})
    mark = {"PASS": "✓", "FAIL": "✗", "INFO": "·", "WARN": "!"}[status]
    print(f" {mark} {name}: {detail}")


def main():
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--question", default="What was revenue by region?")
    a = ap.parse_args()

    if a.mock:
        from server import start_mock
        s = start_mock(8767)
    else:
        s = Settings()
        if not s.host:
            sys.exit("Set TS_HOST (and TS_USERNAME + TS_PASSWORD or TS_SECRET_KEY, or TS_TOKEN).")

    rest = ThoughtSpotREST(s.host, token=s.token or None)
    try:
        if not rest.token:
            rest.login(s.username, s.password or None, s.secret_key or None)
        record("REST auth (token/full)", "PASS", f"token for {s.username or 'supplied token'}")
    except RestError as e:
        record("REST auth (token/full)", "FAIL", str(e))
        return finish()

    try:
        info = rest.system_info()
        record("Instance release", "INFO", str(info.get("release_version", "unknown")),
               {k: info.get(k) for k in ("release_version", "type", "deployment") if k in info})
    except RestError as e:
        record("Instance release", "WARN", f"/system not readable: {e}")

    headers = {"Authorization": f"Bearer {rest.token}", "x-ts-host": rest.host_header}
    pinned = None
    for label, ver in (("pinned " + s.api_version, s.api_version), ("latest", "latest"), ("unpinned", None)):
        url = s.mcp_base + (f"?api-version={ver}" if ver else "")
        try:
            c = MCPClient(url, headers)
            init = c.initialize()
            names = sorted(t["name"] for t in c.list_tools())
            kind = ("Spotter 3 tools" if SPOTTER3 <= set(names)
                    else "legacy tools" if set(names) & LEGACY else "unrecognised tool set")
            record(f"MCP tools @ {label}", "PASS" if kind == "Spotter 3 tools" else "INFO",
                   f"{kind}: {', '.join(names)}", {"server": init.get("serverInfo"), "tools": names})
            if ver == s.api_version:
                pinned = c
        except MCPError as e:
            record(f"MCP tools @ {label}", "FAIL", str(e))
    if not pinned:
        record("Spotter 3 session", "FAIL", "Pinned MCP endpoint unavailable; nothing more to test.")
        return finish()

    try:
        ok = pinned.call_tool("check_connectivity", {})
        record("check_connectivity", "PASS" if ok.get("success") else "FAIL", json.dumps(ok)[:200])
    except MCPError as e:
        record("check_connectivity", "WARN", str(e))

    answers = {}
    for mode, raw in (("raw", True), ("default", False)):
        c = MCPClient(mcp_url(s.mcp_base, s.api_version, raw), headers)
        try:
            c.initialize()
            sp = SpotterSession(c, poll_interval=0.1 if a.mock else 1.5)
            tr = sp.ask(a.question, data_source_id=s.data_source_id or None)
        except (MCPError, RuntimeError) as e:
            record(f"Spotter answer ({mode} stream)", "FAIL", str(e))
            continue
        if raw:
            with open(os.path.join(HERE, "day0_stream_raw.json"), "w") as f:
                json.dump(tr.raw_updates, f, indent=2)
        ans = tr.answers[0] if tr.answers else None
        answers[mode] = ans
        fields = sorted({k for u in tr.raw_updates for k in u} |
                        {k for u in tr.raw_updates for k in (u.get("metadata") or {})})
        record(f"Spotter answer ({mode} stream)", "PASS" if ans else "WARN",
               f"{len(tr.answers)} answer(s), {len(tr.steps)} steps, {tr.elapsed_s}s; "
               f"tokens: {ans.query if ans else '—'}",
               {"narration": tr.narration, "fields_seen": fields,
                "warnings": ans.warnings if ans else None,
                "ambiguous_phrases": ans.ambiguous_phrases if ans else None,
                "timed_out": tr.timed_out})

    ans = answers.get("raw") or answers.get("default")
    if ans and ans.query:
        record("Search tokens travel in the MCP payload", "PASS", ans.query)
        ds = ans.data_source_id or s.data_source_id
        try:
            res = rest.searchdata(ans.query, ds)
            record("searchdata reproduces the answer", "PASS",
                   f"{len(res.rows)} rows, columns {res.columns}, truncated={res.truncated}")
        except RestError as e:
            record("searchdata reproduces the answer", "FAIL",
                   f"{e}  -> Coverage Lens needs this; check the 'Can download data' privilege")
        try:
            rest.export_tml(ds)
            record("TML export of the model", "PASS", ds)
        except RestError as e:
            record("TML export of the model", "WARN", f"{e} (optional; only semantic checks lose detail)")
    else:
        record("Search tokens travel in the MCP payload", "FAIL",
               "No answer_query / sage_query in the stream: the probe step must be rebuilt.")

    record("Spotter version selector", "INFO",
           "Docs say new instances default to Spotter 3 and admins can switch versions. "
           "Confirm in the UI's Spotter version setting before naming the version in a demo.")
    return finish()


def finish():
    path = os.path.join(HERE, "day0_report.json")
    with open(path, "w") as f:
        json.dump(report, f, indent=2)
    fails = [c for c in report["checks"] if c["status"] == "FAIL"]
    print(f"\n{len(report['checks'])} checks, {len(fails)} failed. Report: {path}")
    return 1 if fails else 0


if __name__ == "__main__":
    sys.exit(main())
