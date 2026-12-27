"""Minimal MCP client over Streamable HTTP. Standard library only.

Speaks JSON-RPC 2.0 over POST, accepts either a JSON body or an SSE
stream in response, and carries the Mcp-Session-Id header between calls.
"""
import json
import threading
import urllib.error
import urllib.request

PROTOCOL_VERSION = "2025-06-18"


class MCPError(RuntimeError):
    pass


class MCPClient:
    def __init__(self, url, headers=None, timeout=180):
        self.url = url
        self.base_headers = dict(headers or {})
        self.timeout = timeout
        self.session_id = None
        self._id = 0
        self._id_lock = threading.Lock()  # ids must stay unique across threads
        self.server_info = None

    # -- transport -------------------------------------------------------
    def _post(self, payload, expect_response=True):
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            **self.base_headers,
        }
        if self.session_id:
            headers["Mcp-Session-Id"] = self.session_id
            headers["MCP-Protocol-Version"] = PROTOCOL_VERSION
        req = urllib.request.Request(
            self.url, data=json.dumps(payload).encode(), headers=headers, method="POST"
        )
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                sid = resp.headers.get("Mcp-Session-Id")
                if sid:
                    self.session_id = sid
                ctype = resp.headers.get("Content-Type", "")
                body = resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:500]
            raise MCPError(f"HTTP {e.code} from MCP server: {detail}") from None
        except urllib.error.URLError as e:
            raise MCPError(f"Cannot reach MCP server at {self.url}: {e.reason}") from None

        if not expect_response or not body.strip():
            return None
        if "text/event-stream" in ctype:
            return self._from_sse(body, payload.get("id"))
        return json.loads(body)

    @staticmethod
    def _from_sse(body, want_id):
        last = None
        for block in body.split("\n\n"):
            data = "\n".join(
                line[5:].lstrip() for line in block.splitlines() if line.startswith("data:")
            )
            if not data:
                continue
            try:
                msg = json.loads(data)
            except json.JSONDecodeError:
                continue
            if msg.get("id") == want_id:
                return msg
            last = msg
        return last

    def _rpc(self, method, params=None):
        with self._id_lock:
            self._id += 1
            rid = self._id
        msg = {"jsonrpc": "2.0", "id": rid, "method": method}
        if params is not None:
            msg["params"] = params
        resp = self._post(msg)
        if resp is None:
            raise MCPError(f"No response to {method}")
        if "error" in resp:
            raise MCPError(f"{method} failed: {resp['error']}")
        return resp.get("result", {})

    # -- protocol --------------------------------------------------------
    def initialize(self):
        result = self._rpc(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "coverage-lens", "version": "0.1.0"},
            },
        )
        self.server_info = result
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_response=False)
        return result

    def list_tools(self):
        return self._rpc("tools/list").get("tools", [])

    def call_tool(self, name, arguments=None):
        result = self._rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if result.get("isError"):
            raise MCPError(f"Tool {name} returned an error: {_text_of(result)[:500]}")
        if "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"]
        text = _text_of(result)
        try:
            return json.loads(text)
        except (json.JSONDecodeError, TypeError):
            return {"_text": text}


def _text_of(result):
    parts = [c.get("text", "") for c in result.get("content", []) if c.get("type") == "text"]
    return "\n".join(parts)
