"""Coverage Lens as its own MCP server (stdio). Standard library only.

It wraps ThoughtSpot's Spotter MCP server: the host (Claude Desktop,
Claude Code, any MCP client) calls one tool, ask_with_coverage, and gets
Spotter's answer back with the coverage accounting attached, so the trust
information travels inside the payload the host relays.

Claude Desktop config (claude_desktop_config.json):

  "coverage-lens": {
    "command": "python3",
    "args": ["/path/to/coverage-lens/lens_mcp_server.py"],      # add "--mock" for offline
    "env": {"TS_HOST": "...", "TS_USERNAME": "...", "TS_PASSWORD": "...",
            "TS_DATA_SOURCE_ID": "...", "LENS_CONFIG": "/path/to/config.json"}
  }
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from lens.app import Lens, Settings, load_dotenv  # noqa: E402

TOOLS = [
    {
        "name": "ask_with_coverage",
        "description": (
            "Ask ThoughtSpot Spotter an analytics question. Returns Spotter's answer plus a "
            "coverage report: what share of the population the question asked about is reflected "
            "in the answer, what was excluded and why, and which exclusions Spotter's own text "
            "did not mention. When you relay the answer, include the coverage line and every "
            "exclusion marked NOT MENTIONED."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "The analytics question, in plain language."},
                "data_source_id": {"type": "string", "description": "Optional ThoughtSpot model GUID."},
            },
            "required": ["question"],
        },
    },
    {
        "name": "coverage_batch",
        "description": "Run several questions through Spotter and summarise coverage and exclusion causes across them.",
        "inputSchema": {
            "type": "object",
            "properties": {"questions": {"type": "array", "items": {"type": "string"}}},
            "required": ["questions"],
        },
    },
]


def as_text(r):
    if not r.get("partitions"):
        return f"Spotter returned no scorable answer ({r.get('status')}). {r.get('narration', '')}".strip()
    P = r["partitions"]
    inc = P["VERIFIED"] + P["OBSERVED"]
    lines = [
        f"Spotter's answer: {r['narration']}",
        f"Search tokens: {r['answer_query']}",
        f"Verdict: {r.get('verdict', '')}",
        f"Coverage: {inc:.0%} of the asked-about population is reflected "
        f"(denominator {r['denominator_query']} = {r['denominator_value']:,.0f}). "
        f"Excluded {P['EXCLUDED']:.0%}, of which {r['silent_excluded_share']:.0%} is not mentioned in Spotter's text. "
        f"Inconclusive {P['INCONCLUSIVE']:.0%}.",
    ]
    for s in r["slices"]:
        flag = ""
        if s["partition"] == "EXCLUDED":
            flag = " [mentioned]" if s["in_narration"] else " [NOT MENTIONED]"
        lines.append(f"- {s['partition']} {s['share']:.1%} {s['cause']}: {s['detail']}{flag}")
    for c in r.get("checks", []):
        lines.append(f"- CHECK {c['check']} ({c['severity']}): {c['detail']}")
    return "\n".join(lines)


def handle(lens, msg):
    mid, method = msg.get("id"), msg.get("method")
    if mid is None:
        return None
    if method == "initialize":
        return {"protocolVersion": msg.get("params", {}).get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "coverage-lens", "version": "0.1.0"}}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "ping":
        return {}
    if method == "tools/call":
        name = msg["params"]["name"]
        args = msg["params"].get("arguments", {})
        try:
            if name == "ask_with_coverage":
                r = lens.ask(args["question"], args.get("data_source_id"))
                return {"content": [{"type": "text", "text": as_text(r)}], "structuredContent": r}
            if name == "coverage_batch":
                b = lens.batch(args["questions"])
                return {"content": [{"type": "text", "text": json.dumps(b["summary"], indent=2)}],
                        "structuredContent": b["summary"]}
            return {"content": [{"type": "text", "text": f"Unknown tool {name}"}], "isError": True}
        except Exception as e:
            return {"content": [{"type": "text", "text": f"Coverage Lens error: {e}"}], "isError": True}
    raise ValueError(method)


def main():
    load_dotenv()
    if "--mock" in sys.argv:
        from server import start_mock
        settings = start_mock(int(os.environ.get("MOCK_PORT", 8765)))
    elif "--live-agent" in sys.argv:
        from server import start_live_agent
        settings = start_live_agent(int(os.environ.get("LIVE_PORT", 8766)))
    else:
        settings = Settings()
    lens = Lens(settings)
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        try:
            result = handle(lens, msg)
            if result is None:
                continue
            out = {"jsonrpc": "2.0", "id": msg["id"], "result": result}
        except Exception as e:
            out = {"jsonrpc": "2.0", "id": msg.get("id"), "error": {"code": -32601, "message": str(e)}}
        sys.stdout.write(json.dumps(out) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
