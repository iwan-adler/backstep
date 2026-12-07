"""Record a Python program's execution, line by line, so it can be replayed
backwards later.

Uses PEP 669 (`sys.monitoring`, Python 3.12+) rather than `sys.settrace`:
events for code outside the program being debugged (the standard library,
site-packages) are switched off per code object with `DISABLE`, so they cost
nothing after the first call.

What is recorded, per step:
  * which line of which frame is about to run, and the call depth
  * the local variables that *changed* since that frame's previous step
    (values are stored as bounded, readable reprs, so recording never keeps
    objects alive or explodes on huge data structures)
  * call / return events with return values, raised exceptions
  * everything printed to stdout / stderr, tagged with the step it happened at
"""
from __future__ import annotations

import dis
import io
import itertools
import os
import reprlib
import sys
import time
import types

from .store import Trace

TOOL_ID = sys.monitoring.DEBUGGER_ID
E = sys.monitoring.events
IMMUTABLE = (int, float, complex, str, bytes, bool, type(None), range, frozenset)
SKIP_TYPES = (types.ModuleType, types.FunctionType, types.BuiltinFunctionType, type, types.MethodType)
DELETED = "<deleted>"
PKG_DIR = os.path.dirname(os.path.abspath(__file__))


class ValueRepr(reprlib.Repr):
    """Bounded repr that also shows the fields of plain objects."""

    def __init__(self):
        super().__init__()
        self.maxlist = self.maxtuple = self.maxset = self.maxfrozenset = self.maxdeque = 10
        self.maxdict = 8
        self.maxstring = 100
        self.maxother = 140
        self.maxlevel = 3

    # reprlib sorts every key of a dict/set before truncating, which costs
    # O(n log n) per call on big containers; show insertion order instead
    def repr_dict(self, x, level):
        n = len(x)
        if n == 0:
            return "{}"
        if level <= 0:
            return "{...}"
        parts = [f"{self.repr1(k, level - 1)}: {self.repr1(x[k], level - 1)}" for k in itertools.islice(x, self.maxdict)]
        return "{" + ", ".join(parts) + (", ..." if n > self.maxdict else "") + "}"

    def repr_set(self, x, level):
        if not x:
            return "set()"
        if level <= 0:
            return "{...}"
        parts = [self.repr1(v, level - 1) for v in itertools.islice(x, self.maxset)]
        return "{" + ", ".join(parts) + (", ..." if len(x) > self.maxset else "") + "}"

    def repr_instance(self, obj, level):
        cls = type(obj)
        if cls.__repr__ is object.__repr__ and hasattr(obj, "__dict__"):
            if level <= 0:
                return f"{cls.__name__}(...)"
            fields = list(vars(obj).items())[:8]
            inner = ", ".join(f"{k}={self.repr1(v, level - 1)}" for k, v in fields)
            return f"{cls.__name__}({inner})"
        try:
            s = repr(obj)
        except Exception as e:  # a broken __repr__ must not break recording
            return f"<{cls.__name__}: repr failed: {e!r}>"
        return s if len(s) <= self.maxother else s[: self.maxother - 3] + "..."


_slow_repr = ValueRepr().repr
_PRIM = frozenset((int, float, bool, type(None), complex))
_SHORT = 100


def _flat(x, depth: int = 2) -> bool:
    """True if builtin repr() of x is guaranteed short and side-effect free:
    primitives, short strings, and short tuples/lists of those (two levels)."""
    t = type(x)
    if t in _PRIM:
        return True
    if t is str or t is bytes:
        return len(x) <= _SHORT
    if depth and (t is tuple or t is list) and len(x) <= 6:
        return all(_flat(v, depth - 1) for v in x)
    return False


def _repr(x) -> str:
    """Bounded repr. Builtin containers of small primitives (the common case)
    go through the C repr, which is ~20x faster than reprlib."""
    t = type(x)
    if _flat(x):
        return repr(x)
    if t is dict:
        n = len(x)
        head = itertools.islice(x.items(), 8)
        parts = []
        for k, v in head:
            if not (_flat(k) and _flat(v)):
                return _slow_repr(x)
            parts.append(f"{k!r}: {v!r}")
        return "{" + ", ".join(parts) + (", ..." if n > 8 else "") + "}"
    if t is list and all(_flat(v) for v in itertools.islice(x, 10)):
        return "[" + ", ".join(map(repr, itertools.islice(x, 10))) + (", ..." if len(x) > 10 else "") + "]"
    return _slow_repr(x)


NAME_OPS = {"LOAD_FAST", "STORE_FAST", "DELETE_FAST", "LOAD_FAST_CHECK", "LOAD_FAST_AND_CLEAR", "LOAD_NAME",
            "STORE_NAME", "DELETE_NAME", "LOAD_GLOBAL", "STORE_GLOBAL", "LOAD_DEREF", "STORE_DEREF", "LOAD_CLOSURE",
            "LOAD_FAST_LOAD_FAST", "STORE_FAST_STORE_FAST", "STORE_FAST_LOAD_FAST", "LOAD_FROM_DICT_OR_DEREF"}


STORE_OPS = {"STORE_FAST", "DELETE_FAST", "STORE_NAME", "DELETE_NAME", "STORE_GLOBAL", "STORE_DEREF",
             "STORE_FAST_STORE_FAST", "STORE_FAST_LOAD_FAST", "LOAD_FAST_AND_CLEAR"}
# opcodes through which a line can mutate an object it merely loaded
MUTATING_OPS = {"STORE_SUBSCR", "DELETE_SUBSCR", "STORE_ATTR", "DELETE_ATTR", "STORE_SLICE", "CALL", "CALL_KW",
                "CALL_FUNCTION_EX", "BINARY_OP", "LIST_EXTEND", "SET_UPDATE", "DICT_UPDATE", "DICT_MERGE"}


def touched_names(code) -> dict[int, frozenset]:
    """For each line of a code object, the variables that running it could change.

    A line can only rebind the names it stores to, and can only mutate an
    object it loaded if it calls something, assigns into it, or applies an
    (possibly in-place) operator. Every other variable is guaranteed
    unchanged, so the recorder skips it."""
    stored: dict[int, set] = {}
    loaded: dict[int, set] = {}
    mutating: set[int] = set()
    for ins in dis.get_instructions(code):
        line = ins.positions.lineno if ins.positions else None
        if line is None:
            continue
        if ins.opname in MUTATING_OPS:
            mutating.add(line)
        if ins.opname not in NAME_OPS:
            continue
        names = ins.argval if isinstance(ins.argval, tuple) else (ins.argval,)
        names = [n for n in names if isinstance(n, str)]
        if ins.opname == "STORE_FAST_LOAD_FAST":
            stored.setdefault(line, set()).add(names[0])
            loaded.setdefault(line, set()).update(names[1:])
        elif ins.opname in STORE_OPS:
            stored.setdefault(line, set()).update(names)
        else:
            loaded.setdefault(line, set()).update(names)
    out = {}
    for line in set(stored) | set(loaded):
        names = set(stored.get(line, ()))
        if line in mutating:
            names |= loaded.get(line, set())
        out[line] = frozenset(names)
    return out


class _Tee(io.TextIOBase):
    """Pass writes through to the real stream and log them with the current step."""

    def __init__(self, real, rec, stream):
        self.real, self.rec, self.stream = real, rec, stream

    def write(self, s):
        if s:
            self.rec.output.append((self.rec.step, self.stream, s))
        return self.real.write(s)

    def flush(self):
        self.real.flush()

    def isatty(self):
        return False


class Recorder:
    def __init__(self, roots: list[str], max_steps: int = 2_000_000):
        self.roots = [os.path.abspath(r) for r in roots]
        self.max_steps = max_steps
        self.step = 0
        self.truncated = False
        # recorded data, flushed to SQLite at the end
        self.steps: list[tuple] = []       # (step, frame_id, line, kind, depth)
        self.changes: list[tuple] = []     # (step, frame_id, name, value)
        self.frames: dict[int, list] = {}  # frame_id -> [parent, func, file, first_line, call_step, end_step, retval, exc]
        self.output: list[tuple] = []      # (step, stream, text)
        self.exceptions: list[tuple] = []  # (step, frame_id, value)
        self.files: dict[str, int] = {}
        # live state
        self._stack: list[tuple] = []      # (frame object, frame_id)
        self._gen_ids: dict[int, int] = {}  # id(frame) -> frame_id for suspended generators/coroutines
        self._seen: dict[int, dict] = {}   # frame_id -> name -> (id(value), repr)
        self._wanted: dict = {}            # code object -> bool
        self._touched: dict = {}           # code object -> {line: names}
        self._last: dict[int, tuple] = {}  # frame_id -> (line it was on, global event count then)
        self._events = 0                   # recorded events in any frame
        self._next_frame = 1

    # -------------------------------------------------------------- filtering
    def _want(self, code) -> bool:
        w = self._wanted.get(code)
        if w is None:
            f = os.path.abspath(code.co_filename)
            w = any(f.startswith(r + os.sep) or f == r for r in self.roots) and not f.startswith(PKG_DIR + os.sep)
            self._wanted[code] = w
        return w

    def _file_id(self, path: str) -> int:
        fid = self.files.get(path)
        if fid is None:
            fid = self.files[path] = len(self.files) + 1
        return fid

    # -------------------------------------------------------------- snapshots
    def _diff_locals(self, frame, fid: int, step: int, line: int) -> None:
        seen = self._seen.get(fid)
        loc = frame.f_locals
        last = self._last.get(fid)
        self._last[fid] = (line, self._events)
        if seen is None or last is None or last[1] != self._events - 1:
            # first visit, or other recorded code ran since this frame's last
            # step (a callee may have mutated shared objects): check everything
            if seen is None:
                seen = self._seen[fid] = {}
            names = None
        else:
            code = frame.f_code
            table = self._touched.get(code)
            if table is None:
                table = self._touched[code] = touched_names(code)
            names = table.get(last[0], frozenset())
            # aliases: other names bound to a mutable object this line touched
            ids = {seen[n][0] for n in names if n in seen}
            if ids:
                names = names | {n for n, v in seen.items() if v[0] in ids}
        items = loc.items() if names is None else ((n, loc[n]) for n in names if n in loc)
        present = set()
        for name, val in items:
            # module and class namespaces are full of functions and dunders: show data only
            if name.startswith("__") or isinstance(val, SKIP_TYPES):
                continue
            present.add(name)
            prev = seen.get(name)
            vid = id(val)
            if prev is not None and prev[0] == vid and isinstance(val, IMMUTABLE):
                continue  # same immutable object: cannot have changed
            r = _repr(val)
            if prev is None or prev[1] != r:
                self.changes.append((step, fid, name, r))
            seen[name] = (vid, r)
        candidates = seen.keys() if names is None else [n for n in names if n in seen]
        for gone in [n for n in candidates if n not in present and n not in loc]:
            del seen[gone]
            self.changes.append((step, fid, gone, DELETED))

    def _record(self, frame, fid: int, line: int, kind: str) -> None:
        if self.step >= self.max_steps:
            if not self.truncated:
                self.truncated = True
                sys.monitoring.set_events(TOOL_ID, 0)
            return
        self.step += 1
        self._events += 1
        self.steps.append((self.step, fid, line, kind, len(self._stack)))
        self._diff_locals(frame, fid, self.step, line)

    # -------------------------------------------------------------- callbacks
    def _on_start(self, code, offset):
        if not self._want(code):
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        parent = self._stack[-1][1] if self._stack else 0
        fid = self._next_frame
        self._next_frame += 1
        self.frames[fid] = [parent, code.co_qualname, self._file_id(os.path.abspath(code.co_filename)),
                            code.co_firstlineno, self.step + 1, None, None, None]
        self._stack.append((frame, fid))
        self._record(frame, fid, frame.f_lineno or code.co_firstlineno, "call")

    def _on_resume(self, code, offset):
        if not self._want(code):
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        fid = self._gen_ids.pop(id(frame), None)
        if fid is None:
            return self._on_start(code, offset)
        self._stack.append((frame, fid))

    def _pop(self, frame):
        if self._stack and self._stack[-1][0] is frame:
            return self._stack.pop()[1]
        return None

    def _on_return(self, code, offset, retval):
        if not self._want(code):
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        fid = self._stack[-1][1] if self._stack and self._stack[-1][0] is frame else None
        if fid is None:
            return
        self._record(frame, fid, frame.f_lineno, "return")
        self._pop(frame)
        self.frames[fid][5] = self.step
        self.frames[fid][6] = _repr(retval)

    def _on_yield(self, code, offset, value):
        if not self._want(code):
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        if self._stack and self._stack[-1][0] is frame:
            fid = self._stack[-1][1]
            self._record(frame, fid, frame.f_lineno, "yield")
            self._pop(frame)
            self._gen_ids[id(frame)] = fid

    def _on_line(self, code, line):
        if not self._want(code):
            return sys.monitoring.DISABLE
        frame = sys._getframe(1)
        if not self._stack or self._stack[-1][0] is not frame:
            return
        self._record(frame, self._stack[-1][1], line, "line")

    def _on_raise(self, code, offset, exc):
        if not self._want(code) or not self._stack:
            return
        frame = sys._getframe(1)
        if self._stack[-1][0] is frame:
            self.exceptions.append((self.step, self._stack[-1][1], f"{type(exc).__name__}: {exc}"))

    def _on_unwind(self, code, offset, exc):
        frame = sys._getframe(1)
        fid = self._pop(frame)
        if fid is not None:
            self.frames[fid][5] = self.step
            self.frames[fid][7] = f"{type(exc).__name__}: {exc}"

    # -------------------------------------------------------------- control
    def start(self):
        sys.monitoring.use_tool_id(TOOL_ID, "backstep")
        cb = sys.monitoring.register_callback
        cb(TOOL_ID, E.PY_START, self._on_start)
        cb(TOOL_ID, E.PY_RESUME, self._on_resume)
        cb(TOOL_ID, E.PY_RETURN, self._on_return)
        cb(TOOL_ID, E.PY_YIELD, self._on_yield)
        cb(TOOL_ID, E.LINE, self._on_line)
        cb(TOOL_ID, E.RAISE, self._on_raise)
        cb(TOOL_ID, E.PY_UNWIND, self._on_unwind)
        sys.monitoring.set_events(TOOL_ID, E.PY_START | E.PY_RESUME | E.PY_RETURN | E.PY_YIELD | E.LINE | E.RAISE | E.PY_UNWIND)
        self._real = (sys.stdout, sys.stderr)
        sys.stdout = _Tee(sys.stdout, self, "stdout")
        sys.stderr = _Tee(sys.stderr, self, "stderr")
        self._t0 = time.perf_counter()

    def stop(self):
        sys.monitoring.set_events(TOOL_ID, 0)
        sys.monitoring.free_tool_id(TOOL_ID)
        sys.stdout, sys.stderr = self._real
        self.elapsed = time.perf_counter() - self._t0

    def save(self, path: str, script: str, argv: list[str], error: str | None) -> Trace:
        sources = {}
        for p in self.files:
            try:
                with open(p, encoding="utf-8") as f:
                    sources[p] = f.read()
            except OSError:
                sources[p] = ""
        return Trace.write(path, self, sources, {
            "script": script, "argv": " ".join(argv), "python": sys.version.split()[0],
            "seconds": f"{self.elapsed:.3f}", "steps": str(self.step),
            "truncated": str(self.truncated), "error": error or "",
        })


def record(script: str, argv: list[str], out: str, max_steps: int = 2_000_000) -> Trace:
    """Run `script` as __main__ under the recorder and save the trace to `out`."""
    script = os.path.abspath(script)
    rec = Recorder([os.path.dirname(script)], max_steps)
    with open(script, encoding="utf-8") as f:
        code = compile(f.read(), script, "exec")
    g = {"__name__": "__main__", "__file__": script, "__builtins__": __builtins__}
    old_argv, old_path = sys.argv, list(sys.path)
    sys.argv = [script] + list(argv)
    sys.path.insert(0, os.path.dirname(script))
    error = None
    rec.start()
    try:
        exec(code, g)
    except SystemExit:
        pass
    except BaseException as e:  # the program's own crash is part of the recording
        error = f"{type(e).__name__}: {e}"
    finally:
        rec.stop()
        sys.argv, sys.path[:] = old_argv, old_path
    return rec.save(out, script, argv, error)
