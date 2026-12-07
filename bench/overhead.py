"""Recording overhead: plain run vs backstep (sys.monitoring) vs the same
recorder driven by sys.settrace, the mechanism older Python debuggers use."""
import os
import runpy
import sys
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from backstep.recorder import Recorder  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
W = os.path.join(HERE, "workload.py")


def plain():
    runpy.run_path(W, run_name="__main__")


def monitored():
    r = Recorder([os.path.dirname(W)])
    r.start()
    try:
        runpy.run_path(W, run_name="__main__")
    finally:
        r.stop()
    return r.step


def settraced():
    """Same bookkeeping, but every frame (stdlib included) goes through a trace function."""
    r = Recorder([os.path.dirname(W)])
    stack = {}

    def local(frame, event, arg):
        fid = stack[id(frame)]
        if event == "line":
            r._record(frame, fid, frame.f_lineno, "line")
        return local

    def glob(frame, event, arg):
        if not r._want(frame.f_code):
            return None
        stack[id(frame)] = r._next_frame
        r._next_frame += 1
        return local

    sys.settrace(glob)
    try:
        runpy.run_path(W, run_name="__main__")
    finally:
        sys.settrace(None)
    return r.step


def best(f, n=3):
    times = []
    for _ in range(n):
        t0 = time.perf_counter()
        out = f()
        times.append(time.perf_counter() - t0)
    return min(times), out


if __name__ == "__main__":
    devnull = open(os.devnull, "w")
    real = sys.stdout
    for name in ("workload.py", "libheavy.py"):
        W = os.path.join(HERE, name)
        sys.stdout = devnull
        tp, _ = best(plain)
        tm, steps = best(monitored)
        ts, _ = best(settraced)
        sys.stdout = real
        print(f"--- {name}")
        print(f"plain run              {tp * 1000:8.1f} ms")
        print(f"backstep (monitoring)  {tm * 1000:8.1f} ms  {tm / tp:5.1f}x   {steps:,} steps, {steps / tm / 1e6:.2f} M steps/s")
        print(f"same recorder, settrace{ts * 1000:8.1f} ms  {ts / tp:5.1f}x")
