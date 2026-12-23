"""Stands in for Slack, ReportPortal and the GitHub API on 127.0.0.1, and prints each request.

usage: listener.py PORT [STATUS]
"""

import base64
import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

STATUS = int(sys.argv[2]) if len(sys.argv) > 2 else 200
CONSTELLATION = b"status: candidate\nservices:\n  uni-region:\n    version: v1.16.4-c2153ee\n"


class Handler(BaseHTTPRequestHandler):
    def answer(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        print(self.command, self.path, " ".join(body.split())[:2000], flush=True)
        path = self.path.split("?")[0]
        if path.endswith("/pulls"):
            reply = [{"number": 1, "head": {"ref": "candidate", "sha": "abc"}}]
        elif path.endswith("/constellations"):
            reply = [{"name": "candidate.yaml"}]
        elif path.endswith("/candidate.yaml"):
            reply = {"encoding": "base64", "content": base64.b64encode(CONSTELLATION).decode()}
        else:
            reply = {"id": "fake-id", "message": "ok"}
        self.send_response(STATUS)
        self.end_headers()
        self.wfile.write(json.dumps(reply).encode())

    do_GET = do_POST = do_PUT = answer

    def log_message(self, *args):
        pass


HTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
