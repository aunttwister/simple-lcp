#!/usr/bin/env python3
"""OpenAI-compatible stub with kill switch and request recording.

One instance per fake provider (mercury/atlas/local-engine), each on its own host
port. Requests to /v1/chat/completions return a deterministic completion and append
the decoded request body to a JSONL file so the harness can prove tool stripping.

Control (no auth, loopback-only demo):
  GET /__state -> {"port": N, "down": bool, "hits": int}
  GET /__down  -> start failing every completion with HTTP 500
  GET /__up    -> resume serving 200

Usage:
  python3 stub.py --port 8099 --model demo-small --record /tmp/lcp-demo/stub-8099.jsonl
"""
import argparse
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer


class Handler(BaseHTTPRequestHandler):
    state = {"down": False, "hits": 0}
    lock = threading.Lock()
    model = "demo"
    record = None

    def _json(self, code, obj):
        data = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/__state":
            with self.lock:
                self._json(200, {"down": self.state["down"], "hits": self.state["hits"], "model": self.model})
        elif self.path == "/__down":
            with self.lock:
                self.state["down"] = True
            self._json(200, {"ok": True, "down": True})
        elif self.path == "/__up":
            with self.lock:
                self.state["down"] = False
            self._json(200, {"ok": True, "down": False})
        else:
            self._json(404, {"error": "not found"})

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(n)
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {"_raw": raw.decode(errors="replace")}
        with self.lock:
            self.state["hits"] += 1
            down = self.state["down"]
        if self.record:
            with open(self.record, "a") as f:
                f.write(json.dumps(body) + "\n")
        if down:
            self._json(500, {"error": {"message": "provider down (kill switch)", "type": "server_error"}})
            return
        self._json(200, {
            "id": f"demo-{self.model}",
            "object": "chat.completion",
            "created": 1700000000,
            "model": self.model,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": f"{self.model} response"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 12, "total_tokens": 112},
        })

    def log_message(self, format, *args):
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--model", required=True)
    ap.add_argument("--record", required=True)
    args = ap.parse_args()
    Handler.model = args.model
    Handler.record = args.record
    server = HTTPServer(("0.0.0.0", args.port), Handler)
    print(f"stub {args.model} on 0.0.0.0:{args.port} -> {args.record}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
