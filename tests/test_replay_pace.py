"""canbench.replay.pace and looped: the absolute schedule, lag, catch-up, the three waits, stops and errors.

Synthetic: a fake clock that moves by a small tick on each read, by what sleep is asked for, and by what a send takes;
sends are no-ops that record when they were called. One check runs on the real clock with a no-op send. Nothing
touches CAN. Run standalone:
    python tests/test_replay_pace.py              # the checks
    python tests/test_replay_pace.py --can-fail   # the checks on the real module (control), then on each mutant:
                                                  # every mutant must make a check fail
"""
import importlib.util
import itertools
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from canbench import replay as RP

TICK = 1e-6


class Fake:
    """A clock (reads move it by TICK), a sleep (moves it by what is asked, recorded) and a send (records the clock
    when called, then moves it by ``takes[item]``)."""

    def __init__(self, t=1000.0, takes=None, fail=None):
        self.t, self.takes, self.fail = t, takes or {}, fail or {}
        self.sleeps, self.calls, self.reads = [], [], 0

    def clock(self):
        self.reads += 1
        self.t += TICK
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s

    def send(self, item):
        self.calls.append((item, self.t))
        self.t += self.takes.get(item, 0.0)
        if item in self.fail:
            raise self.fail[item]

    def run(self, schedule, **kw):
        kw.setdefault("t0", 1000.0)
        return RP.pace(schedule, self.send, clock=self.clock, sleep=self.sleep, **kw)


def close(a, b, tol=1e-4):
    return a is not None and abs(a - b) <= tol


# ------------------------------------------------------------------ the schedule

def test_on_time_frames_go_at_their_due_time_with_no_catchup():
    f = Fake()
    r = f.run([(0.0, "a"), (0.01, "b"), (0.02, "c")])
    assert r.sent == 3 and r.failed == 0 and r.catchup == 0 and r.ended == "end", r
    for (item, t), due in zip(f.calls, (1000.0, 1000.01, 1000.02)):
        assert due <= t <= due + 1e-4, (item, t, due)
    assert close(r.start_lag_s, 0.0) and close(r.max_lag_s, 0.0) and r.max_lag_s >= 0.0, r
    assert close(r.elapsed_s, 0.02), r.elapsed_s


def test_the_schedule_is_absolute_late_frames_go_back_to_back_and_count_as_catchup():
    f = Fake(takes={"a": 0.025})
    r = f.run([(0.0, "a"), (0.01, "b"), (0.02, "c"), (0.04, "d")])
    ts = dict(f.calls)
    assert close(ts["b"], 1000.025) and close(ts["c"], 1000.025), ts
    assert close(ts["d"], 1000.04), "the next frame keeps its own due time; nothing was reset: %r" % ts
    assert r.catchup == 2 and close(r.max_lag_s, 0.015) and close(r.max_send_s, 0.025), r


def test_catchup_counts_only_frames_due_when_the_previous_send_returned():
    f = Fake(takes={"a": 0.0099})
    r = f.run([(0.0, "a"), (0.01, "b"), (0.02, "c")])
    assert r.catchup == 0 and r.sent == 3, r          # b was due just after a returned: waited for, not catch-up
    f2 = Fake(takes={"a": 0.0101})
    assert f2.run([(0.0, "a"), (0.01, "b"), (0.02, "c")]).catchup == 1


def test_t0_defaults_to_the_clock_and_lag_is_from_the_due_time():
    f = Fake()
    r = RP.pace([(0.005, "a")], f.send, clock=f.clock, sleep=f.sleep)
    assert close(f.calls[0][1], 1000.005) and close(r.start_lag_s, 0.0), (f.calls, r)
    f2 = Fake()
    r2 = f2.run([(0.0, "a"), (0.001, "b")], t0=999.99)
    assert close(r2.start_lag_s, 0.01) and close(r2.max_lag_s, 0.01) and r2.catchup == 1, r2
    assert RP.pace([], f.send, clock=f.clock, sleep=f.sleep).start_lag_s is None


# ------------------------------------------------------------------ the waits

def test_hybrid_sleeps_to_spin_s_before_then_spins():
    f = Fake()
    f.run([(0.0, "a"), (0.01, "b")], spin_s=0.002)
    assert len(f.sleeps) == 1 and close(f.sleeps[0], 0.008), f.sleeps
    f2 = Fake()
    f2.run([(0.0, "a"), (0.0015, "b")], spin_s=0.002)
    assert f2.sleeps == [], "less than spin_s to wait: no sleep"


def test_spin_never_sleeps():
    f = Fake()
    f.run([(0.0, "a"), (0.01, "b")], wait="spin")
    assert f.sleeps == [] and close(f.calls[1][1], 1000.01) and f.reads > 5000, (f.sleeps, f.reads)


def test_yield_sleeps_zero_in_its_spin():
    f = Fake()
    f.run([(0.0, "a"), (0.01, "b")], wait="yield", spin_s=0.002)
    assert close(f.sleeps[0], 0.008) and len(f.sleeps) > 100 and set(f.sleeps[1:]) == {0}, f.sleeps[:3]
    assert close(f.calls[1][1], 1000.01)


def test_an_unknown_wait_is_refused():
    try:
        RP.pace([(0.0, "a")], lambda i: None, wait="busy")
    except ValueError as e:
        assert "busy" in str(e)
    else:
        raise AssertionError("wait='busy' taken")


# ------------------------------------------------------------------ stops and errors

def test_stop_and_until_end_the_run():
    stop = threading.Event()
    f = Fake()
    f.takes = {}
    orig = f.send

    def send(item):
        orig(item)
        if item == "b":
            stop.set()
    r = RP.pace([(0.0, "a"), (0.001, "b"), (0.002, "c")], send, t0=1000.0, stop=stop, clock=f.clock, sleep=f.sleep)
    assert [c[0] for c in f.calls] == ["a", "b"] and r.ended == "stop" and r.sent == 2, r
    f2 = Fake()
    r2 = f2.run([(0.0, "a"), (0.01, "b"), (0.0100001, "c")], until_s=0.01)
    assert [c[0] for c in f2.calls] == ["a", "b"] and r2.ended == "until", r2


def test_caught_errors_are_counted_and_kept_others_propagate():
    f = Fake(fail={"b": OSError("No buffer space available"), "c": OSError("again"), "d": OSError("more")},
             takes={"b": 0.003})
    r = f.run([(0.0, "a"), (0.01, "b"), (0.02, "c"), (0.03, "d"), (0.04, "e")], errors_kept=2)
    assert r.sent == 2 and r.failed == 3 and r.ended == "end", r
    fe = r.first_error
    assert fe["index"] == 1 and fe["offset_s"] == 0.01 and fe["error"] == "OSError: No buffer space available", fe
    assert abs(fe["t"] - time.time()) < 60, "host time"
    assert [e["index"] for e in r.errors] == [1, 2] and r.errors[0] == fe, r.errors
    assert close(r.max_send_s, 0.003), "a failed send's time counts"
    f2 = Fake(fail={"b": OSError("x")}, takes={"b": 0.004})
    r2 = f2.run([(0.0, "a"), (0.01, "b"), (0.02, "c")], stop_on_error=True)
    assert r2.ended == "error" and r2.sent == 1 and r2.failed == 1 and [c[0] for c in f2.calls] == ["a", "b"], r2
    assert close(r2.max_send_s, 0.004), r2
    f3 = Fake(fail={"b": RuntimeError("not mine")})
    try:
        f3.run([(0.0, "a"), (0.01, "b")], catch=(OSError,))
    except RuntimeError:
        pass
    else:
        raise AssertionError("an error outside catch was swallowed")
    f4 = Fake(fail={"a": OSError("x")})
    r4 = f4.run([(0.0, "a")], errors_kept=0)
    assert r4.errors == [] and r4.first_error["index"] == 0, "the first error is kept even with errors_kept=0"


def test_looped_repeats_with_the_offset_growing():
    g = RP.looped([(0.0, "a"), (0.004, "b")], 0.01)
    got = [next(g) for _ in range(6)]
    assert got == [(0.0, "a"), (0.004, "b"), (0.01, "a"), (0.014, "b"), (0.02, "a"), (0.024, "b")], got
    f = Fake()
    r = f.run(itertools.islice(RP.looped([(0.0, "a")], 0.01), 100), until_s=0.035)   # capped: a mutant ends
    assert r.sent == 4 and r.ended == "until", r
    for bad in (([], 0.01), ([(0.0, "a")], 0), ([(0.0, "a")], -1.0)):
        try:
            RP.looped(*bad)                         # refused when called: never iterated, so nothing can hang
        except ValueError:
            pass
        else:
            raise AssertionError(f"looped{bad} taken")


def test_real_clock_noop_send_at_4000_fps():
    sched = [(i / 4000.0, i) for i in range(200)]
    for wait in RP.PACE_WAITS:
        got = []
        r = RP.pace(sched, got.append, wait=wait)
        assert r.sent == 200 and got == list(range(200)) and r.elapsed_s >= 199 / 4000.0, (wait, r)


# ------------------------------------------------------------------ runner and can-fail

MUTANTS = [
    ("replay", "        if prev_return is not None and prev_return >= due:",
     "        if prev_return is not None and prev_return > due + 0.0005:"),
    ("replay", "        if prev_return is not None and prev_return >= due:", "        if prev_return is not None:"),
    ("replay", "        prev_return = t_ret\n", "        prev_return = None\n"),
    ("replay", "            res.catchup += 1\n", "            res.catchup += 1\n            start += prev_return - due\n            due = prev_return\n"),
    ("replay", "    start = clock() if t0 is None else t0", "    start = clock()"),
    ("replay", "        lag = t_call - due", "        lag = 0.0"),
    ("replay", "        if res.start_lag_s is None:\n            res.start_lag_s = lag",
     "        if True:\n            res.start_lag_s = lag"),
    ("replay", "        if res.max_lag_s is None or lag > res.max_lag_s:", "        if res.max_lag_s is None:"),
    ("replay", "        res.max_send_s = max(res.max_send_s, t_ret - t_call)\n        prev_return",
     "        prev_return"),
    ("replay", "        if left > spin_s:\n            sleep(left - spin_s)",
     "        if left > spin_s:\n            sleep(left)"),
    ("replay", "    if wait != \"spin\":", "    if True:"),
    ("replay", "            sleep(0)                                # releases the GIL",
     "            pass                                    # releases the GIL"),
    ("replay", "    if wait not in PACE_WAITS:", "    if False:"),
    ("replay", "        if stop is not None and stop.is_set():", "        if False:"),
    ("replay", "        if until_s is not None and off > until_s:", "        if until_s is not None and off >= until_s:"),
    ("replay", "            res.failed += 1", "            pass"),
    ("replay", "            if res.first_error is None:\n                res.first_error = rec",
     "            if True:\n                res.first_error = rec"),
    ("replay", "            if len(res.errors) < errors_kept:", "            if True:"),
    ("replay", "            if stop_on_error:\n", "            if False:\n"),
    ("replay", "\"error\": f\"{type(e).__name__}: {e}\"}", "\"error\": str(e)}"),
    ("replay", "        base += span_s", "        base = span_s"),
    ("replay", "    if not frames:\n        raise ValueError", "    if False:\n        raise ValueError"),
    ("replay", "    if not span_s > 0:", "    if False:"),
    ("replay", "            res.sent += 1", "            pass"),
    ("replay", "    res.elapsed_s = clock() - start", "    res.elapsed_s = 0.0"),
]


def run_all(verbose=True):
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                if verbose:
                    print(f"PASS {name}")
            except Exception as e:
                failed.append(name)
                if verbose:
                    print(f"FAIL {name}: {type(e).__name__}: {e}")
    return failed


def _load_mutant(modname, old, new):
    src = (ROOT / "canbench" / f"{modname}.py").read_text()
    assert src.count(old) == 1, f"mutant anchor not unique in {modname}: {old!r} ({src.count(old)})"
    spec = importlib.util.spec_from_loader(f"canbench.{modname}", loader=None)
    mod = importlib.util.module_from_spec(spec)
    mod.__package__ = "canbench"
    sys.modules["canbench._mutant_" + modname] = mod             # dataclasses look the module up by name
    mod.__name__ = "canbench._mutant_" + modname
    exec(compile(src.replace(old, new), f"<mutant {modname}>", "exec"), mod.__dict__)
    return mod


def can_fail():
    global RP
    real = RP
    control = run_all(verbose=False)
    print(f"control: {'PASS' if not control else 'FAIL ' + ', '.join(control)}")
    if control:
        return 1
    survived = 0
    for i, (modname, old, new) in enumerate(MUTANTS, 1):
        RP = _load_mutant(modname, old, new)
        try:
            failed = run_all(verbose=False)
        finally:
            RP = real
        print(f"mutant {i:2d} {modname}: {'caught by ' + failed[0] if failed else 'SURVIVED'}  ({old.strip()[:60]!r})")
        survived += not failed
    print(f"{len(MUTANTS)} mutants, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    if "--can-fail" in sys.argv:
        sys.exit(can_fail())
    sys.exit(1 if run_all() else 0)
