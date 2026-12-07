"""A small JSON API over a trace, plus the single-page debugger UI.
Standard library only (http.server), so `pip install backstep` pulls in nothing."""
from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from .navigate import Debugger
from .store import Trace

STATIC = os.path.join(os.path.dirname(__file__), "static")


def make_handler(dbg: Debugger):
    t = dbg.t
    files = [{"id": i, "path": p, "source": s} for i, p, s in t.q("SELECT file_id, path, source FROM files ORDER BY file_id")]

    def frame_file(fid: int) -> int:
        return t.q1("SELECT file_id FROM frames WHERE frame_id = ?", fid)[0]

    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            u = urlparse(self.path)
            p = {k: v[0] for k, v in parse_qs(u.query).items()}
            i = lambda k, d=0: int(p.get(k, d))  # noqa: E731
            try:
                if u.path == "/":
                    with open(os.path.join(STATIC, "index.html"), "rb") as f:
                        return self.send(200, f.read(), "text/html; charset=utf-8")
                if u.path == "/api/meta":
                    out = {"meta": t.meta, "steps": dbg.n, "files": files, "exceptions": dbg.exceptions()}
                elif u.path == "/api/state":
                    s = dbg.at(i("step", 1))
                    stack = dbg.stack_at(s.step)
                    for fr in stack:
                        fr["file_id"] = frame_file(fr["frame_id"])
                    out = {"step": s.step, "kind": s.kind, "line": s.line, "depth": s.depth, "stack": stack,
                           "output": dbg.output_until(s.step)}
                elif u.path == "/api/nav":
                    step, d, op = i("step", 1), i("dir", 1), p.get("op", "into")
                    bps = [tuple(map(int, b.split(":"))) for b in p.get("bps", "").split(",") if b]
                    out = {"step": {"into": dbg.step_into, "over": dbg.step_over, "out": dbg.step_out}[op](step, d)
                           if op != "run" else dbg.run_to(step, d, bps)}
                elif u.path == "/api/origin":
                    out = dbg.origin(i("frame"), p["name"], i("step")) or {}
                elif u.path == "/api/history":
                    out = dbg.history(i("frame"), p["name"])
                elif u.path == "/api/search":
                    out = dbg.search_value(p.get("text", ""))
                elif u.path == "/api/coverage":
                    rows = t.q("""SELECT s.line, COUNT(*) FROM steps s JOIN frames f ON f.frame_id = s.frame_id
                                  WHERE f.file_id = ? AND s.kind = 'line' GROUP BY s.line""", i("file"))
                    out = dict(rows)
                else:
                    return self.send(404, b"not found", "text/plain")
                self.send(200, json.dumps(out).encode(), "application/json")
            except Exception as e:  # report API errors to the UI instead of dropping the connection
                self.send(500, json.dumps({"error": f"{type(e).__name__}: {e}"}).encode(), "application/json")

    return H


def serve(trace_path: str, host: str = "127.0.0.1", port: int = 7777, open_browser: bool = True) -> None:
    dbg = Debugger(Trace(trace_path))
    srv = ThreadingHTTPServer((host, port), make_handler(dbg))
    url = f"http://{host}:{port}/"
    print(f"backstep: {dbg.n:,} steps recorded · open {url}  (Ctrl-C to quit)")
    if open_browser:
        import webbrowser
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
