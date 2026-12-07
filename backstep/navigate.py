"""Debugger operations over a recorded trace, in both directions of time."""
from __future__ import annotations

from dataclasses import dataclass

from .recorder import DELETED
from .store import Trace


@dataclass
class Step:
    step: int
    frame_id: int
    line: int
    kind: str
    depth: int


class Debugger:
    def __init__(self, trace: Trace):
        self.t = trace
        self.n = trace.n_steps

    # ------------------------------------------------------------ basics
    def at(self, step: int) -> Step:
        step = max(1, min(step, self.n))
        return Step(*self.t.q1("SELECT step, frame_id, line, kind, depth FROM steps WHERE step = ?", step))

    def locals_at(self, frame_id: int, step: int) -> dict[str, str]:
        """Each variable's latest value in `frame_id` as of `step`."""
        rows = self.t.q(
            """SELECT c.name, c.value FROM changes c
               JOIN (SELECT name, MAX(step) AS s FROM changes WHERE frame_id = ? AND step <= ? GROUP BY name) m
               ON c.name = m.name AND c.step = m.s AND c.frame_id = ?""",
            frame_id, step, frame_id)
        return {k: v for k, v in sorted(rows) if v != DELETED}

    def changed_at(self, frame_id: int, step: int) -> set[str]:
        return {r[0] for r in self.t.q("SELECT name FROM changes WHERE frame_id = ? AND step = ?", frame_id, step)}

    def stack_at(self, step: int) -> list[dict]:
        """Call stack (innermost first) with each frame's current line and locals."""
        s = self.at(step)
        out, fid = [], s.frame_id
        while fid:
            parent, func, file_id, call_step = self.t.q1("SELECT parent_id, func, file_id, call_step FROM frames WHERE frame_id = ?", fid)
            line = self.t.q1("SELECT line FROM steps WHERE frame_id = ? AND step <= ? ORDER BY step DESC LIMIT 1", fid, step)
            path = self.t.q1("SELECT path FROM files WHERE file_id = ?", file_id)[0]
            out.append({"frame_id": fid, "func": func, "file": path, "line": line[0] if line else None,
                        "locals": self.locals_at(fid, step), "changed": sorted(self.changed_at(fid, step)) if fid == s.frame_id else []})
            fid = parent
        return out

    def output_until(self, step: int) -> str:
        return "".join(r[0] for r in self.t.q("SELECT text FROM output WHERE step <= ? ORDER BY rowid", step))

    # ------------------------------------------------------------ stepping (dir = +1 forward, -1 backward)
    def step_into(self, step: int, d: int) -> int:
        return max(1, min(self.n, step + d))

    def step_over(self, step: int, d: int) -> int:
        """Next/previous step at the same depth or shallower: skips over calls."""
        depth = self.at(step).depth
        op, order = (">", "ASC") if d > 0 else ("<", "DESC")
        r = self.t.q1(f"SELECT step FROM steps WHERE step {op} ? AND depth <= ? ORDER BY step {order} LIMIT 1", step, depth)
        return r[0] if r else (self.n if d > 0 else 1)

    def step_out(self, step: int, d: int) -> int:
        """Forward: first step after the current frame returns. Backward: the line that called it."""
        s = self.at(step)
        if d > 0:
            r = self.t.q1("SELECT step FROM steps WHERE step > ? AND depth < ? ORDER BY step LIMIT 1", step, s.depth)
            return r[0] if r else self.n
        call = self.t.q1("SELECT call_step FROM frames WHERE frame_id = ?", s.frame_id)[0]
        return max(1, call - 1)

    def run_to(self, step: int, d: int, breakpoints: list[tuple[int, int]]) -> int:
        """Continue (or reverse-continue) to the next breakpoint (file_id, line)."""
        if not breakpoints:
            return self.n if d > 0 else 1
        op, order = (">", "ASC") if d > 0 else ("<", "DESC")
        cond = " OR ".join("(f.file_id = ? AND s.line = ?)" for _ in breakpoints)
        args = [a for bp in breakpoints for a in bp]
        r = self.t.q1(f"""SELECT s.step FROM steps s JOIN frames f ON f.frame_id = s.frame_id
                          WHERE s.step {op} ? AND s.kind = 'line' AND ({cond}) ORDER BY s.step {order} LIMIT 1""", step, *args)
        return r[0] if r else (self.n if d > 0 else 1)

    # ------------------------------------------------------------ the time-travel questions
    def origin(self, frame_id: int, name: str, step: int) -> dict | None:
        """Where did this variable's current value come from?

        Finds the step at which the value was first observed, then the line in
        that frame that ran just before it, i.e. the line that assigned it."""
        r = self.t.q1("SELECT step, value FROM changes WHERE frame_id = ? AND name = ? AND step <= ? ORDER BY step DESC LIMIT 1",
                      frame_id, name, step)
        if not r:
            return None
        seen_step, value = r
        prev = self.t.q1("SELECT step, line FROM steps WHERE frame_id = ? AND step < ? ORDER BY step DESC LIMIT 1", frame_id, seen_step)
        if prev is None:  # a parameter: set by the call itself
            call = self.t.q1("SELECT call_step FROM frames WHERE frame_id = ?", frame_id)[0]
            return {"step": max(1, call - 1), "seen_at": seen_step, "value": value, "how": "argument"}
        return {"step": prev[0], "line": prev[1], "seen_at": seen_step, "value": value, "how": "assignment"}

    def history(self, frame_id: int, name: str) -> list[dict]:
        """Every value a variable took, with the step it appeared at."""
        return [{"step": s, "value": v} for s, v in
                self.t.q("SELECT step, value FROM changes WHERE frame_id = ? AND name = ? ORDER BY step", frame_id, name)]

    def search_value(self, text: str, limit: int = 50) -> list[dict]:
        """Every moment any variable's value contained `text`."""
        rows = self.t.q("""SELECT c.step, c.name, c.value, f.func FROM changes c JOIN frames f ON f.frame_id = c.frame_id
                           WHERE c.value LIKE ? ORDER BY c.step LIMIT ?""", f"%{text}%", limit)
        return [{"step": s, "name": n, "value": v, "func": fn} for s, n, v, fn in rows]

    def exceptions(self) -> list[dict]:
        return [{"step": s, "frame_id": f, "value": v} for s, f, v in self.t.q("SELECT step, frame_id, value FROM exceptions ORDER BY step")]

    def hits(self, file_id: int, line: int) -> list[int]:
        """Every step at which a line ran: a line's execution history."""
        return [r[0] for r in self.t.q("""SELECT s.step FROM steps s JOIN frames f ON f.frame_id = s.frame_id
                                          WHERE f.file_id = ? AND s.line = ? AND s.kind = 'line' ORDER BY s.step""", file_id, line)]
