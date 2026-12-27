"""Wiring: settings from the environment, one-question and batch runs."""
import json
import os
import sys
import time
from collections import Counter

from .coverage import assess
from .mcp_client import MCPClient
from .rest import ThoughtSpotREST
from .spotter import SpotterSession, mcp_url


class Settings:
    def __init__(self, env=None):
        e = env or os.environ
        self.host = e.get("TS_HOST", "")                      # e.g. my-trial.thoughtspot.cloud
        self.username = e.get("TS_USERNAME", "")
        self.password = e.get("TS_PASSWORD", "")
        self.secret_key = e.get("TS_SECRET_KEY", "")
        self.token = e.get("TS_TOKEN", "")
        self.mcp_base = e.get("TS_MCP_BASE", "https://agent.thoughtspot.app/token/mcp")
        self.api_version = e.get("TS_MCP_API_VERSION", "2026-05-01")
        self.raw = e.get("TS_MCP_RAW", "1") == "1"
        self.data_source_id = e.get("TS_DATA_SOURCE_ID", "")
        self.timeout = int(e.get("LENS_HTTP_TIMEOUT", "1800"))
        cfg_path = e.get("LENS_CONFIG", "")
        self.config = {}
        if cfg_path and os.path.exists(cfg_path):
            with open(cfg_path) as f:
                self.config = json.load(f)
        if self.data_source_id:
            self.config.setdefault("data_source_id", self.data_source_id)


def load_dotenv(path=None):
    """Minimal .env loader for the app entry points: KEY=VALUE lines are set
    into the environment only if not already defined. Real environment
    variables always win over the file."""
    path = path or os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, _, v = line.partition("=")
            k = k.strip()
            if k.startswith("export "):
                k = k[7:].strip()
            v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:
                os.environ[k] = v


class Lens:
    def __init__(self, settings: Settings):
        self.s = settings
        self.rest = ThoughtSpotREST(settings.host, token=settings.token or None, timeout=settings.timeout)
        if not self.rest.token:
            self.rest.login(settings.username, settings.password or None, settings.secret_key or None)
        self.mcp = MCPClient(
            mcp_url(settings.mcp_base, settings.api_version, settings.raw),
            headers={"Authorization": f"Bearer {self.rest.token}", "x-ts-host": self.rest.host_header},
            timeout=settings.timeout,
        )
        self.mcp.initialize()
        # One SpotterSession per Lens, but sessions are independent per ask and
        # the MCP client is thread-safe — questions may run concurrently, so a
        # slow scan on one never blocks the others.
        self.spotter = SpotterSession(self.mcp)

    def ask(self, question, data_source_id=None):
        ds = data_source_id or self.s.data_source_id or None
        return self._ask(question, ds)

    def _ask(self, question, ds):
        tr = self.spotter.ask(question, data_source_id=ds)
        if not tr.answers:
            return {"question": question, "status": "no_answer", "narration": tr.narration,
                    "steps": tr.steps, "elapsed_s": tr.elapsed_s, "timed_out": tr.timed_out}
        t0 = time.time()
        print(f"[lens] answer ready in {tr.elapsed_s}s; starting coverage audit...", file=sys.stderr, flush=True)
        rep = assess(question, tr.answers[0], tr.narration, self.rest, self.s.config)
        print(f"[lens] coverage audit finished in {time.time() - t0:.1f}s ({len(rep.probes)} probes)",
              file=sys.stderr, flush=True)
        out = rep.to_dict()
        out.update({"steps": tr.steps, "elapsed_s": tr.elapsed_s, "timed_out": tr.timed_out,
                    "iframe_url": tr.answers[0].iframe_url, "extra_answers": len(tr.answers) - 1})
        return out

    def batch(self, questions, data_source_id=None, on_result=None):
        results = []
        for q in questions:
            try:
                r = self.ask(q, data_source_id)
            except Exception as ex:  # one bad question shouldn't end the batch
                r = {"question": q, "status": "error", "error": str(ex)}
            results.append(r)
            if on_result:
                on_result(r)
        return {"results": results, "summary": summarize(results)}


def summarize(results):
    scored = [r for r in results if r.get("partitions")]
    causes = Counter()
    cause_share = Counter()
    silent = Counter()
    checks = Counter()
    for r in scored:
        for s in r["slices"]:
            if s["partition"] in ("EXCLUDED", "INCONCLUSIVE"):
                causes[s["cause"]] += 1
                cause_share[s["cause"]] += s["share"]
                if s["partition"] == "EXCLUDED" and not s["in_narration"]:
                    silent[s["cause"]] += 1
        for c in r.get("checks", []):
            checks[c["check"]] += 1
    included = [r["partitions"]["VERIFIED"] + r["partitions"]["OBSERVED"] for r in scored]
    buckets = Counter()
    for v in included:
        b = min(int(v * 10), 9) * 10
        buckets[f"{b}-{b + 10}%"] += 1
    return {
        "asked": len(results),
        "scored": len(scored),
        "unscored": {r["question"]: r.get("status") for r in results if not r.get("partitions")},
        "median_included": sorted(included)[len(included) // 2] if included else None,
        "full_coverage_answers": sum(1 for v in included if v >= 0.995),
        "answers_with_silent_exclusion": sum(1 for r in scored if r["silent_excluded_share"] > 0.005),
        "coverage_histogram": dict(sorted(buckets.items(), key=lambda kv: int(kv[0].split("-")[0]))),
        "cause_counts": dict(causes.most_common()),
        "cause_mean_share": {k: cause_share[k] / max(len(scored), 1) for k in cause_share},
        "silent_by_cause": dict(silent),
        "semantic_flags": dict(checks),
    }
