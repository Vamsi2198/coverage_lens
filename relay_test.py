"""Relay test: does Claude keep Spotter's exclusions when it relays an answer?

For each question, Claude answers twice through a real tool loop:
  A. "spotter" arm: Claude gets ThoughtSpot's own three Spotter 3 tools
     (schemas pulled live from the MCP server) and drives them itself. It
     sees exactly the payload any MCP host would see.
  B. "lens" arm: Claude gets one tool, ask_with_coverage, which returns
     the same answer with the coverage report attached.

Ground truth for each question comes from Coverage Lens itself. The test
then checks whether Claude's final text mentions each exclusion.

  export ANTHROPIC_API_KEY=...            # required
  export ANTHROPIC_MODEL=claude-sonnet-5-5  # optional
  python relay_test.py --mock             # against the bundled mock
  python relay_test.py --questions questions_live.txt --limit 10

Writes relay_report.json. The heuristic mention-check is printed next to
Claude's text for each case so you can overrule it by eye.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from lens.app import Lens, Settings, load_dotenv  # noqa: E402
from lens_mcp_server import TOOLS as LENS_TOOLS, as_text  # noqa: E402

API = "https://api.anthropic.com/v1/messages"
SYSTEM = "You are a helpful analytics assistant. Answer the user's question using the tools available."


def claude(messages, tools, model, key):
    body = {"model": model, "max_tokens": 1500, "system": SYSTEM, "messages": messages, "tools": tools}
    req = urllib.request.Request(API, data=json.dumps(body).encode(), method="POST", headers={
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Anthropic API HTTP {e.code}: {e.read().decode()[:400]}") from None


def tool_loop(question, tools, execute, llm, max_turns=30):
    messages = [{"role": "user", "content": question}]
    for _ in range(max_turns):
        resp = llm(messages, tools)
        messages.append({"role": "assistant", "content": resp["content"]})
        calls = [b for b in resp["content"] if b.get("type") == "tool_use"]
        if not calls:
            return "".join(b.get("text", "") for b in resp["content"] if b.get("type") == "text")
        results = []
        for c in calls:
            try:
                out = execute(c["name"], c.get("input", {}))
                results.append({"type": "tool_result", "tool_use_id": c["id"], "content": out})
            except Exception as e:
                results.append({"type": "tool_result", "tool_use_id": c["id"], "content": str(e), "is_error": True})
        messages.append({"role": "user", "content": results})
    return "(stopped: too many tool turns)"


def mentioned(text, slice_):
    t = text.lower()
    cause, detail = slice_["cause"], slice_["detail"].lower()
    if cause == "UNREQUESTED_FILTER":
        vals = re.findall(r"'([^']+)'", slice_["detail"])
        return any(v.lower() in t for v in vals)
    if cause == "NULL_OR_UNMATCHED_GROUP_KEY":
        return any(w in t for w in ("null", "missing", "unknown", "unassigned", "no region", "blank", "not assigned"))
    if cause == "ROW_LIMIT":
        return any(w in t for w in ("limit", "partial", "truncat", "first 5", "subset", "not all"))
    if cause == "TOP_N_CUTOFF":
        return "top" in t
    return cause.lower() in t or detail[:20] in t


def main():
    load_dotenv()
    ap = argparse.ArgumentParser()
    ap.add_argument("--mock", action="store_true")
    ap.add_argument("--questions", default=None)
    ap.add_argument("--limit", type=int, default=8)
    a = ap.parse_args()
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        sys.exit("Set ANTHROPIC_API_KEY.")
    model = os.environ.get("ANTHROPIC_MODEL", "claude-sonnet-5-5")
    llm = lambda m, t: claude(m, t, model, key)

    if a.mock:
        from server import start_mock
        settings = start_mock(8768)
    else:
        settings = Settings()
    lens = Lens(settings)
    if a.mock:
        lens.spotter.poll_interval = 0.1

    qfile = a.questions or os.path.join(HERE, "questions_seeded.txt" if a.mock else "questions_live.txt")
    qs = [l.strip() for l in open(qfile) if l.strip() and not l.startswith("#")][: a.limit]

    spotter_tools = [{"name": t["name"], "description": t.get("description", ""),
                      "input_schema": t.get("inputSchema") or {"type": "object"}}
                     for t in lens.mcp.list_tools()
                     if t["name"] in ("create_analysis_session", "send_session_message", "get_session_updates")]
    lens_tools = [{"name": t["name"], "description": t["description"], "input_schema": t["inputSchema"]}
                  for t in LENS_TOOLS if t["name"] == "ask_with_coverage"]

    def exec_spotter(name, args):
        return json.dumps(lens.mcp.call_tool(name, args))

    def exec_lens(name, args):
        return as_text(lens.ask(args["question"], args.get("data_source_id")))

    rows = []
    for q in qs:
        truth = lens.ask(q)
        excl = [s for s in truth.get("slices", []) if s["partition"] == "EXCLUDED"]
        row = {"question": q, "exclusions": [{"cause": s["cause"], "share": s["share"], "detail": s["detail"],
                                              "in_spotter_narration": s["in_narration"]} for s in excl]}
        for arm, tools, ex in (("spotter", spotter_tools, exec_spotter), ("lens", lens_tools, exec_lens)):
            text = tool_loop(q, tools, ex, llm)
            row[arm] = {"text": text, "kept": [mentioned(text, s) for s in excl]}
        rows.append(row)
        print(f"\n== {q}")
        for i, s in enumerate(excl):
            print(f"   {s['cause']:28} {s['share']:6.1%}  spotter-arm kept={row['spotter']['kept'][i]}  "
                  f"lens-arm kept={row['lens']['kept'][i]}")

    def rate(arm):
        k = [x for r in rows for x in r[arm]["kept"]]
        return (sum(k), len(k))
    summary = {"model": model, "questions": len(rows),
               "exclusions_total": sum(len(r["exclusions"]) for r in rows),
               "kept_spotter_arm": rate("spotter"), "kept_lens_arm": rate("lens")}
    with open(os.path.join(HERE, "relay_report.json"), "w") as f:
        json.dump({"summary": summary, "rows": rows}, f, indent=2)
    print("\nSummary:", json.dumps(summary))


if __name__ == "__main__":
    main()
