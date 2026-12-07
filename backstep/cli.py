"""backstep command line.

  backstep run script.py [args...]     record the program, then open the debugger
  backstep record script.py [args...]  record only (writes script.backstep)
  backstep open trace.backstep         open a saved recording
"""
from __future__ import annotations

import argparse
import os
import sys

from .recorder import record
from .server import serve


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="backstep", description="time-travel debugger for Python")
    ap.add_argument("command", choices=["run", "record", "open"])
    ap.add_argument("target")
    ap.add_argument("args", nargs=argparse.REMAINDER)
    ap.add_argument("-o", "--out", help="trace file (default: <script>.backstep)")
    ap.add_argument("--max-steps", type=int, default=2_000_000)
    ap.add_argument("--port", type=int, default=7777)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args(argv)
    if a.command == "open":
        serve(a.target, port=a.port, open_browser=not a.no_browser)
        return 0
    out = a.out or os.path.splitext(a.target)[0] + ".backstep"
    t = record(a.target, a.args, out, a.max_steps)
    m = t.meta
    note = " (truncated: raise --max-steps)" if m["truncated"] == "True" else ""
    crash = f" · program raised {m['error']}" if m["error"] else ""
    print(f"\nbackstep: recorded {int(m['steps']):,} steps in {float(m['seconds']):.2f}s{note}{crash} -> {out}", file=sys.stderr)
    if a.command == "run":
        serve(out, port=a.port, open_browser=not a.no_browser)
    return 0


if __name__ == "__main__":
    sys.exit(main())
