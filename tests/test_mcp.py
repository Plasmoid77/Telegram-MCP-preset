import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import helpers  # adds agent/ to sys.path
from mcp import Mcp


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.methods = []
        self.stall = None
        self.expire_session = False
        self.disconnected = threading.Event()
        case = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                method = request["method"]
                case.methods.append(method)
                if method == "tools/call" and case.expire_session:
                    case.expire_session = False
                    self.reply(404)
                elif method == case.stall:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    # Each heartbeat keeps a socket timeout alive but must not extend the call.
                    until = time.monotonic() + 2
                    try:
                        while time.monotonic() < until:
                            self.wfile.write(b"D\r\n: heartbeat\n\n\r\n")
                            time.sleep(0.01)
                        self.wfile.write(b"0\r\n\r\n")
                    except OSError:
                        case.disconnected.set()
                elif method == "notifications/initialized":
                    self.reply(202)
                else:
                    self.reply(200, {"id": request["id"], "result": {"content": []}})

            def reply(self, status, data=None):
                body = json.dumps(data).encode() if data is not None else b""
                self.send_response(status)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Content-Type", "application/json")
                if status == 200:
                    self.send_header("Mcp-Session-Id", "session")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        server = self.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Handler))
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.mcp = Mcp(f"http://127.0.0.1:{server.server_port}/mcp")

    def assert_deadline(self, tool):
        start = time.monotonic()
        with self.assertRaises(TimeoutError):
            self.mcp.tool_result(tool, {}, deadline=start + 0.25)
        self.assertLess(time.monotonic() - start, 1)
        self.assertTrue(self.disconnected.wait(1), "client did not close the stalled request")

    def test_sse_heartbeats_do_not_extend_deadline(self):
        self.stall = "tools/call"
        self.assert_deadline("download_media")
        self.assertEqual(self.methods, ["initialize", "notifications/initialized", "tools/call"])
        self.stall = None
        self.assertEqual(self.mcp.tool_result("download_media", {}, deadline=time.monotonic() + 2),
                         {"content": []})

    def test_deadline_includes_session_recovery_and_prevents_late_retry(self):
        self.mcp.sid = "expired"
        self.expire_session = True
        self.stall = "initialize"
        self.assert_deadline("send_file")
        self.assertEqual(self.methods, ["tools/call", "initialize"])

    def test_deadline_includes_initial_setup_before_first_tool_call(self):
        self.stall = "notifications/initialized"
        self.assert_deadline("send_file")
        self.assertEqual(self.methods, ["initialize", "notifications/initialized"])
