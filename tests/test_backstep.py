import json
import os
import sys
import textwrap
import threading
import urllib.request

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
from backstep.navigate import Debugger  # noqa: E402
from backstep.recorder import record  # noqa: E402


def run(tmp_path, src, max_steps=2_000_000):
    p = tmp_path / "prog.py"
    p.write_text(textwrap.dedent(src))
    t = record(str(p), [], str(tmp_path / "prog.backstep"), max_steps)
    return Debugger(t)


def frames_named(d, func):
    return [r[0] for r in d.t.q("SELECT frame_id FROM frames WHERE func = ? ORDER BY frame_id", func)]


def test_locals_and_changes(tmp_path):
    d = run(tmp_path, """
        x = 1
        y = [1, 2]
        x = x + 41
        y.append(3)
        del x
        z = 'done'
    """)
    mod = frames_named(d, "<module>")[0]
    assert d.locals_at(mod, d.n) == {"y": "[1, 2, 3]", "z": "'done'"}
    hist = [h["value"] for h in d.history(mod, "x")]
    assert hist == ["1", "42", "<deleted>"]
    assert [h["value"] for h in d.history(mod, "y")] == ["[1, 2]", "[1, 2, 3]"]  # in-place mutation is caught


def test_origin_points_at_the_assigning_line(tmp_path):
    d = run(tmp_path, """
        def f(a):
            b = a * 2
            c = b + 1
            return c
        r = f(5)
    """)
    fid = frames_named(d, "f")[0]
    last = max(s for s, in d.t.q("SELECT step FROM steps WHERE frame_id = ?", fid))
    o = d.origin(fid, "c", last)
    assert o["how"] == "assignment" and o["line"] == 4 and o["value"] == "11"
    o = d.origin(fid, "a", last)
    assert o["how"] == "argument"
    assert d.at(o["step"]).line == 6  # the call site


def test_recursion_and_stepping_both_ways(tmp_path):
    d = run(tmp_path, """
        def fact(n):
            if n <= 1:
                return 1
            return n * fact(n - 1)
        v = fact(5)
        w = v + 1
    """)
    assert len(frames_named(d, "fact")) == 5
    assert d.t.q1("SELECT retval FROM frames WHERE func = '<module>'") is not None
    # from the line `v = fact(5)`, step over lands on `w = v + 1`
    call_line = d.t.q1("SELECT step FROM steps s JOIN frames f USING(frame_id) WHERE f.func='<module>' AND s.line=6 AND s.kind='line'")[0]
    nxt = d.step_over(call_line, 1)
    assert d.at(nxt).line == 7
    assert d.step_over(nxt, -1) == call_line  # and back again
    # deepest frame: step out goes back up to the caller
    deep = max(frames_named(d, "fact"))
    s = d.t.q1("SELECT MAX(step) FROM steps WHERE frame_id = ?", deep)[0]
    assert d.at(d.step_out(s, 1)).depth < d.at(s).depth
    assert d.at(d.step_out(s, -1)).frame_id != deep


def test_generators_resume_in_the_same_frame(tmp_path):
    d = run(tmp_path, """
        def gen():
            total = 0
            for i in range(3):
                total += i
                yield total
        out = list(gen())
    """)
    gens = frames_named(d, "gen")
    assert len(gens) == 1
    assert [h["value"] for h in d.history(gens[0], "total")] == ["0", "1", "3"]
    assert d.locals_at(frames_named(d, "<module>")[0], d.n)["out"] == "[0, 1, 3]"


def test_exceptions_and_crash(tmp_path):
    d = run(tmp_path, """
        def risky(x):
            return 10 // x
        try:
            risky(0)
        except ZeroDivisionError:
            handled = True
        risky(0)
    """)
    assert d.t.meta["error"].startswith("ZeroDivisionError")
    excs = d.exceptions()
    assert len(excs) >= 2 and "by zero" in excs[0]["value"]
    assert all(r[0] for r in d.t.q("SELECT exc FROM frames WHERE func = 'risky'"))


def test_output_is_tied_to_steps(tmp_path):
    d = run(tmp_path, """
        print("one")
        x = 1
        print("two")
    """)
    mid = d.t.q1("SELECT step FROM steps WHERE line = 3 AND kind = 'line'")[0]
    assert d.output_until(mid) == "one\n"
    assert d.output_until(d.n) == "one\ntwo\n"


def test_objects_show_their_fields(tmp_path):
    d = run(tmp_path, """
        class P:
            def __init__(self, x):
                self.x = x
        p = P(3)
        p.x = 4
    """)
    mod = frames_named(d, "<module>")[0]
    assert [h["value"] for h in d.history(mod, "p")] == ["P(x=3)", "P(x=4)"]


def test_truncation(tmp_path):
    d = run(tmp_path, "for i in range(10000):\n    pass\n", max_steps=500)
    assert d.n == 500 and d.t.meta["truncated"] == "True"


def test_breakpoints_and_line_hits(tmp_path):
    d = run(tmp_path, """
        acc = 0
        for i in range(4):
            acc += i
        end = acc
    """)
    fid = d.t.q1("SELECT file_id FROM files")[0]
    hits = d.hits(fid, 4)
    assert len(hits) == 4
    assert d.run_to(1, 1, [(fid, 4)]) == hits[0]
    assert d.run_to(d.n, -1, [(fid, 4)]) == hits[-1]


def test_example_bug_is_findable(tmp_path):
    """The README walkthrough: Bob's wrong price traces back to Alice's checkout."""
    ex = os.path.join(os.path.dirname(__file__), "..", "examples", "checkout.py")
    d = Debugger(record(ex, [], str(tmp_path / "c.backstep")))
    assert "bob was charged 2340" in d.t.meta["error"]
    hits = [h for h in d.search_value("'mouse']") if h["name"] == "coupon"]
    first = hits[0]
    stack = d.stack_at(first["step"])
    caller = d.locals_at(stack[0]["frame_id"], first["step"])
    assert caller["customer"] == "'alice'"  # the coupon was mutated during *alice's* order


def test_http_api(tmp_path):
    from http.server import ThreadingHTTPServer

    from backstep.server import make_handler
    d = run(tmp_path, "a = 1\nb = a + 1\n")
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(d))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    get = lambda p: json.loads(urllib.request.urlopen(base + p).read())  # noqa: E731
    assert get("/api/meta")["steps"] == d.n
    st = get(f"/api/state?step={d.n}")
    assert st["stack"][0]["locals"] == {"a": "1", "b": "2"}
    assert get("/api/nav?step=1&op=into&dir=1")["step"] == 2
    assert b"backstep" in urllib.request.urlopen(base + "/").read()
    srv.shutdown()


def test_aliases_are_rechecked(tmp_path):
    d = run(tmp_path, """
        a = [1]
        b = a
        c = [9]
        a.append(2)
        c = c
    """)
    mod = frames_named(d, "<module>")[0]
    # the append only names `a`, but `b` is the same list and must be seen changing too
    assert [h["value"] for h in d.history(mod, "b")] == ["[1]", "[1, 2]"]
    assert [h["value"] for h in d.history(mod, "c")] == ["[9]"]
