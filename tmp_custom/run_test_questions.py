"""Send the 14 failure-mode test questions to the running Coverage Lens server
and save each full JSON response for evaluation."""
import json
import sys
import time
import urllib.request

QUESTIONS = [
    # 1. Silent Filter Invention & Scope Drift
    "Show top 5 item categories by catalog sales price.",
    "What were catalog sales last year?",
    "Compare category sales across all channels.",
    # 2. Join Fan-Out, Grain Mismatch & Double Counting
    "What is total sales revenue by item category and promotion?",
    "How many orders had sales price above $100?",
    "Show daily sales alongside store/date attributes where some dates have zero sales.",
    # 3. Ambiguous Metrics, Synonyms & Tie Boundaries
    "Which category is #1 in sales?",
    "What is the average order value by region?",
    "Give me the bottom 3 categories by margin.",
    # 4. Typo, Malformed Input & Edge-Case Row Payloads
    "tTop 5 i category by cs sales price for 2001.",
    "Summarize or classify feedback for every row in a large table containing empty strings, huge text blobs, or unsupported values.",
    "Which products had a spike in returns last quarter compared to the prior period?",
    # 5. Narration vs. Result Discrepancy
    "Give me the top 5 categories by sales price and explain why the leader won.",
    "What share of total sales do the top 5 categories represent?",
]

BASE = "http://127.0.0.1:8080"

def post(question, timeout=600):
    req = urllib.request.Request(
        BASE + "/api/ask",
        data=json.dumps({"question": question}).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())

only = [int(x) for x in sys.argv[1:]]
for i, q in enumerate(QUESTIONS, 1):
    if only and i not in only:
        continue
    t0 = time.time()
    try:
        resp = post(q)
        status = resp.get("status", "ok")
    except Exception as e:
        resp = {"question": q, "status": "http_error", "error": str(e)}
        status = "http_error"
    out = f"tmp_custom/q{i:02d}.json"
    with open(out, "w") as f:
        json.dump(resp, f, indent=2)
    verdict = resp.get("verdict", "")
    print(f"[{i:02d}/14] {status} ({time.time()-t0:.0f}s) -> {out}\n        Q: {q}\n        V: {verdict}", flush=True)
