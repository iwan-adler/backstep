# backstep

A time-travel debugger for Python. Run your program once under `backstep`, then
step through the recording **forwards and backwards**, scrub a timeline, and ask
the question normal debuggers can't answer: *where did this value come from?*

```
pip install -e .
backstep run examples/checkout.py      # record, then open the debugger in your browser
```

No dependencies. Python 3.12+, because it is built on PEP 669 (`sys.monitoring`).

## The bug it was built for

`examples/checkout.py` is a tiny checkout service. Bob buys one mouse and should
pay $25.99. He is charged $23.40:

```
 alice: 3 items, $91.39
   bob: 1 items, $23.40
AssertionError: bob was charged 2340 cents
```

Nothing in Bob's checkout looks wrong. With a normal debugger you set a breakpoint
in `checkout`, rerun, see that `coupon["applies_to"]` contains `"mouse"`, and
then start guessing who put it there, because that happened *earlier*, during
somebody else's call, and that frame is long gone.

With backstep you are already in the recording. Open Bob's `checkout` frame,
click `coupon`, and press its **origin** button ("jump to the line that gave it this value"). The same query from Python:

```python
>>> d.search_value("'mouse']")
[{'step': 30, 'name': 'coupon', 'func': 'checkout',
  'value': "{'code': 'CABLE10', 'applies_to': ['cable', 'mouse'], 'percent': 10}"}, ...]
>>> d.origin(frame_id=6, name="coupon", step=30)   # frame 6 = alice's checkout
{'step': 29, 'line': 28, 'how': 'assignment', ...}
```

Step 29 is line 28, inside **Alice's** checkout:

```python
def checkout(customer, items, coupon=DEFAULT_COUPON):
    if len(items) >= 3:
        coupon["applies_to"].append("mouse")   # line 28: mutates the shared default
```

The classic mutable-default-argument bug, found by walking backwards from the
symptom instead of guessing. The whole recording is 76 steps.

## What you can do in a recording

| | |
|---|---|
| step into / over / out | in **both** directions (`←` `→`, Shift for over, Alt for out) |
| reverse-continue | run backwards to the previous breakpoint hit (Shift+F8) |
| origin | jump to the line that gave a variable its current value, or the call that passed it in |
| history | every value a variable ever took, each a link to that moment |
| search | every moment *any* variable's value contained some text (`"mouse"`, `-1`, `None`) |
| line hits | every time a line ran; the gutter shows hit counts like a coverage report |
| output | stdout/stderr are recorded per step, so scrubbing back un-prints them |
| exceptions | every raise, including ones that were caught |

Generators and coroutines keep one frame across `yield`/resume, recursion shows
a real call stack at every step, and objects without a `__repr__` show their fields
(`LineItem(sku='mouse', unit_cents=2599, qty=1)`).

## How it works

**Recording** (`backstep/recorder.py`) registers PEP 669 callbacks for line, call,
return, yield, resume, raise and unwind events. The first time a code object
from outside your project fires (stdlib, site-packages), the callback returns
`sys.monitoring.DISABLE` and CPython switches that event off *for that code
object*, so library code runs at full speed afterwards. `sys.settrace`, which
`pdb` and most older debuggers use, has no such switch: every frame of every
library pays for the trace function forever.

**Not re-snapshotting everything.** Storing every local at every step is what
makes naive recorders unusable. backstep stores only *changes*, and avoids even
looking at most variables:

* Each code object is disassembled once. For every line it records which names
  that line *stores*, and which it *loads* through an instruction that could
  mutate them (a call, `x[i] = …`, `x.a = …`, an in-place operator). Any other
  variable cannot have changed when that line ran, so it is skipped.
* Aliases are followed: if `a` and `b` are the same list and a line appends to
  `a`, `b` is re-checked too.
* If any other recorded code ran between two steps of a frame (a callee could
  have mutated anything it was given), the frame falls back to a full check.
* Values are stored as bounded reprs (containers show the first few items, at
  most three levels deep), so recording never keeps your objects alive and
  never explodes on a million-element list. Builtin containers of small
  primitives go through the C `repr` instead of `reprlib`, about 20x faster.

**Storage** (`backstep/store.py`) is a single SQLite file: tables for steps,
frames, per-step variable changes, output and exceptions, with indexes on
`(frame, name, step)`. Reconstructing the locals of any frame at any step is one
query ("latest change of each name at or before step N"), and every time-travel
question above is a few lines of SQL (`backstep/navigate.py`). A trace is a
normal file you can attach to a bug report and open later.

**UI** (`backstep/static/index.html`) is one HTML file served by the standard
library's `http.server`: source view with hit counts, a timeline slider, call
stack, locals with changed values highlighted, and the output as it was at
that moment.

## Overhead, measured honestly

`bench/overhead.py` runs two workloads three ways (best of 3, Python 3.13, idle 4-vCPU VM):

* `workload.py`: busy user code (build a 3000-node graph, Dijkstra, word counts).
* `libheavy.py`: a little user code driving a lot of pure-Python stdlib
  (`fractions`, `statistics`, `textwrap`), the typical shape of application code.

| | user-code heavy | library heavy |
|---|---:|---:|
| plain Python | 3.6–3.9 ms | 3.7–5.8 ms |
| backstep (`sys.monitoring`) | 420–451 ms (**~117x**) | 6.7–10.7 ms (**~1.9x**) |
| same recorder driven by `sys.settrace` | 382–457 ms (~110x) | 23.5–33.6 ms (~6x) |

What the numbers say:

* **Every recorded line costs about 8 µs** (50,238 steps in ~430 ms), mostly
  building reprs of the containers a line touched (`dist[v] = nd` means `dist`
  has to be looked at again). For tight loops in your own code, that is the
  price of recording everything; `sys.monitoring` doesn't help there, the two
  mechanisms are within noise of each other.
* **Library code is where PEP 669 wins**: after the first call, stdlib frames
  cost nothing, so a program that mostly runs library code records at ~2x
  instead of ~6x with `settrace`, which still pays a call into Python for every
  library function call.

Fine for reproducing a bug, not for production.
Steps are capped (`--max-steps`, default 2M); a truncated recording says so.

## Limits

* Python code only: changes made inside C extensions are seen when control
  returns to Python, not as they happen.
* Container previews are bounded, so a change deep inside a big dict (key
  #3000) is recorded as a change of the dict only if the preview changes.
* Single-threaded programs. Other threads are not recorded.

## Layout

```
backstep/recorder.py   PEP 669 recorder, line analysis, bounded reprs
backstep/store.py      SQLite trace format
backstep/navigate.py   stepping in both directions, origin, history, search
backstep/server.py     JSON API + static UI (stdlib http.server)
backstep/static/       the debugger UI
examples/checkout.py   the mutable-default bug from above
bench/overhead.py      monitoring vs settrace vs plain, two workloads
tests/                 recursion, generators, exceptions, aliases, output, UI API
```

```
pytest -q        # 12 tests
python bench/overhead.py
```

MIT licensed.
