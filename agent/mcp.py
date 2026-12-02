"""Minimal streamable-HTTP MCP client (stdlib only) for the upstream telegram-mcp server."""
import http.client
import json
import socket
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future
from contextlib import contextmanager
from urllib.parse import urlsplit

PROTOCOL = "2025-06-18"


class _RequestDeadline:
    """Track the live socket so a deadline can interrupt a blocking HTTP read."""

    def __init__(self, deadline):
        self.deadline = deadline
        self.socket = None

    def remaining(self):
        seconds = self.deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError("MCP call timed out")
        return seconds

    def disconnect(self):
        sock = self.socket
        if sock is not None:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    @contextmanager
    def open(self, req, timeout):
        url = urlsplit(req.full_url)
        connection = {"http": http.client.HTTPConnection, "https": http.client.HTTPSConnection}[url.scheme]
        conn = connection(url.netloc, timeout=min(timeout, self.remaining()))
        try:
            conn.connect()
            self.socket = conn.sock
            conn.sock.settimeout(min(timeout, self.remaining()))
            headers = dict(req.header_items())
            headers["Connection"] = "close"
            conn.request("POST", req.selector, req.data, headers)
            with conn.getresponse() as response:
                if not 200 <= response.status < 300:
                    error = urllib.error.HTTPError(req.full_url, response.status, response.reason,
                                                   response.headers, None)
                    error.close()
                    raise error
                yield response
        finally:
            self.socket = None
            conn.close()


class Mcp:
    def __init__(self, url):
        self.url, self.sid, self.n = url, None, 0
        self._request_deadline = None

    def _post(self, payload, timeout):
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": PROTOCOL}
        if self.sid:
            headers["Mcp-Session-Id"] = self.sid
        req = urllib.request.Request(self.url, json.dumps(payload).encode(), headers, method="POST")
        open_request = self._request_deadline.open if self._request_deadline else urllib.request.urlopen
        try:
            with open_request(req, timeout=timeout) as r:
                self.sid = r.headers.get("Mcp-Session-Id") or self.sid
                ctype = r.headers.get("Content-Type", "")
                body = r.read().decode("utf-8", "replace")
        except http.client.HTTPException as exc:
            raise OSError("MCP HTTP transport failed") from exc
        if "id" not in payload:
            return None
        if "text/event-stream" in ctype:
            for line in body.splitlines():
                if line.startswith("data:"):
                    msg = json.loads(line[5:])
                    if msg.get("id") == payload["id"]:
                        return msg
            raise RuntimeError("no response in event stream")
        return json.loads(body)

    def _connect(self):
        self.sid = None
        self._post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": PROTOCOL, "capabilities": {},
            "clientInfo": {"name": "telegram-agent", "version": "2"}}}, 30)
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, 30)

    def rpc(self, method, params, timeout):
        if not self.sid:
            self._connect()
        self.n += 1
        payload = {"jsonrpc": "2.0", "id": self.n, "method": method, "params": params}
        try:
            resp = self._post(payload, timeout)
        except urllib.error.HTTPError as e:
            if e.code not in (400, 404):  # 404: the session expired (server restart)
                raise
            self._connect()
            resp = self._post(payload, timeout)
        if "error" in resp:
            raise RuntimeError(f"{method}: {resp['error']}")
        return resp["result"]

    def catalog(self):
        """Every tool the server offers (all pages of tools/list)."""
        tools, params = [], {}
        while True:
            page = self.rpc("tools/list", params, 30)
            tools.extend(page["tools"])
            if not page.get("nextCursor"):
                return tools
            params = {"cursor": page["nextCursor"]}

    def tool_result(self, name, args, timeout=60, *, deadline=None):
        """Return the raw MCP result. An optional monotonic deadline bounds the whole RPC."""
        params = {"name": name, "arguments": args}
        if deadline is None:
            return self.rpc("tools/call", params, timeout)

        # Bound the whole call, including initialization, session recovery and SSE reads.
        # An expired worker must not update the caller's session.
        limit = _RequestDeadline(deadline)
        client = Mcp(self.url)
        client.sid, client.n = self.sid, self.n
        client._request_deadline = limit
        result = Future()

        def call_before_deadline():
            try:
                result.set_result(client.rpc("tools/call", params, timeout))
            except Exception as exc:
                result.set_exception(exc)

        limit.remaining()
        threading.Thread(target=call_before_deadline, daemon=True).start()
        try:
            reply = result.result(timeout=limit.remaining())
            limit.remaining()
        except TimeoutError:
            limit.disconnect()
            self.sid = None
            self.n += 1
            raise
        except Exception:
            self.sid, self.n = client.sid, client.n
            raise
        self.sid, self.n = client.sid, client.n
        return reply

    def call(self, name, args, timeout=60, raw=False):
        """A tool's text, parsed as JSON unless raw. A tool error raises RuntimeError."""
        result = self.tool_result(name, args, timeout)
        text = "".join(c.get("text", "") for c in result.get("content", []))
        if result.get("isError"):
            raise RuntimeError(f"{name}: {text[:300]}")
        if raw:
            return text
        try:
            return json.loads(text)
        except ValueError:
            raise RuntimeError(f"{name}: {text[:300]}") from None
