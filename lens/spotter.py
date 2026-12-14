"""Spotter 3 session wrapper over the ThoughtSpot MCP server.

Tool names and response shapes follow ThoughtSpot's "MCP tool reference
(Spotter 3)" page: create_analysis_session -> send_session_message ->
poll get_session_updates until is_done. Both the default update shape
and the raw event stream (enable-raw-session-updates=true) are handled.
"""
import json
import time
from dataclasses import dataclass, field

from .mcp_client import MCPClient

MCP_BASE = "https://agent.thoughtspot.app/token/mcp"
API_VERSION = "2026-05-01"


def mcp_url(base=MCP_BASE, api_version=API_VERSION, raw=True):
    url = f"{base}?api-version={api_version}"
    if raw:
        url += "&enable-raw-session-updates=true"
    return url


@dataclass
class Answer:
    title: str = ""
    query: str = ""                 # search tokens or SQL, e.g. "[sales] [region]"
    audit_query: str = ""           # token form of the scope when query is raw SQL
    data_source_id: str = ""
    answer_id: str = ""
    iframe_url: str = ""
    warnings: list = field(default_factory=list)
    ambiguous_phrases: list = field(default_factory=list)
    sub_queries: list = field(default_factory=list)
    query_intent: str = ""


@dataclass
class Transcript:
    question: str
    steps: list = field(default_factory=list)      # thinking / step notifications
    narration: str = ""                             # final text a relay host would read
    answers: list = field(default_factory=list)
    raw_updates: list = field(default_factory=list)
    elapsed_s: float = 0.0
    timed_out: bool = False


class SpotterSession:
    def __init__(self, client: MCPClient, poll_interval=1.5, timeout=240):
        self.client = client
        self.poll_interval = poll_interval
        self.timeout = timeout

    def ask(self, question, data_source_id=None, additional_context=None, session_id=None):
        t0 = time.time()
        if session_id is None:
            args = {"data_source_id": data_source_id} if data_source_id else {}
            created = self.client.call_tool("create_analysis_session", args)
            session_id = created.get("analytical_session_id")
            if not session_id:
                raise RuntimeError(f"create_analysis_session returned no id: {created}")
        msg = {"analytical_session_id": session_id, "message": question}
        if additional_context:
            msg["additional_context"] = additional_context
        self.client.call_tool("send_session_message", msg)

        tr = Transcript(question=question)
        chunks = []
        while True:
            upd = self.client.call_tool(
                "get_session_updates", {"analytical_session_id": session_id}
            )
            for u in upd.get("session_updates", []) or []:
                tr.raw_updates.append(u)
                _absorb(u, tr, chunks)
            if upd.get("is_done"):
                break
            if time.time() - t0 > self.timeout:
                tr.timed_out = True
                break
            time.sleep(self.poll_interval)
        tr.narration = "".join(chunks).strip()
        tr.elapsed_s = round(time.time() - t0, 1)
        tr.session_id = session_id
        return tr


def _absorb(u, tr, chunks):
    t = u.get("type", "")
    thinking = u.get("is_thinking", False)
    # default shape
    if t == "step_notification":
        tr.steps.append(u.get("text", ""))
    elif t == "text_chunk":
        (tr.steps.append if thinking else chunks.append)(u.get("text", ""))
    # raw shape
    elif t == "notification":
        md = u.get("metadata") or {}
        tr.steps.append(md.get("tool_title") or md.get("tool_name") or u.get("code", ""))
    elif t == "text-chunk":
        md = u.get("metadata") or {}
        text = u.get("content", "")
        if md.get("type") in ("thinking", "reasoning") or thinking:
            tr.steps.append(text)
        else:
            chunks.append(text)
    elif t == "answer":
        tr.answers.append(_answer_from(u))


def _answer_from(u):
    md = u.get("metadata") or {}
    a = Answer(
        title=u.get("answer_title") or u.get("title", ""),
        query=u.get("answer_query") or md.get("sage_query", ""),
        audit_query=u.get("audit_query") or md.get("audit_query", ""),
        data_source_id=u.get("answer_data_source_id") or md.get("worksheet_id", ""),
        answer_id=u.get("answer_id", ""),
        iframe_url=u.get("iframe_url", ""),
        warnings=md.get("warning_details") or [],
        ambiguous_phrases=md.get("ambiguous_phrases") or [],
        sub_queries=md.get("sub_queries") or [],
        query_intent=md.get("query_intent") or "",
    )
    if not a.data_source_id and a.answer_id:
        try:
            a.data_source_id = json.loads(a.answer_id).get("worksheet_id", "")
        except (json.JSONDecodeError, AttributeError):
            pass
    return a
