"""canbench.replay.pace and looped: the absolute schedule, lag, catch-up, the three waits, stops and errors, the
before and fill hooks, and the partial result on an exception.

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
        if self.reads > 5_000_000:                  # a mutant's endless loop ends as a failure, not a hang
            raise RuntimeError("fake clock read 5,000,000 times")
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


# ------------------------------------------------------------------ the before and fill hooks

class HookErr(Exception):
    pass


def test_fill_is_called_only_while_time_is_left_before_the_guard():
    f = Fake()
    calls = []

    def fill(i, due):
        calls.append((i, due, f.t))
        return f.t + 0.001
    r = f.run([(0.0, "a"), (0.01, "b")], fill=fill, fill_guard_s=0.0035)
    assert {c[0] for c in calls} == {1}, "not for frame 0, already due at t0: %r" % calls
    assert all(c[1] == 1000.01 for c in calls), calls
    edge = 1000.01 - 0.0035
    assert all(c[2] < edge for c in calls) and calls[-1][2] > edge - 0.0011, (edge, calls[-3:])
    assert len(calls) == 7 and r.fill_calls == 7, (len(calls), r.fill_calls)
    assert close(dict(f.calls)["b"], 1000.01) and r.sent == 2, f.calls
    f2 = Fake(takes={"b": 0.015})
    calls2 = []
    f2.run([(0.0, "a"), (0.01, "b"), (0.02, "c")], fill=lambda i, due: calls2.append(i))
    assert calls2 == [1], "frame 2 was due when b's send returned: no fill for it; %r" % calls2


def test_the_fill_return_value_sets_the_next_call():
    f = Fake()
    calls = []
    plan = {0: 0.004, 1: None}

    def fill(i, due):
        calls.append(f.t)
        d = plan[len(calls) - 1]
        return None if d is None else f.t + d
    f.run([(0.0, "a"), (0.01, "b")], fill=fill)
    assert len(calls) == 2 and close(calls[1] - calls[0], 0.004), calls
    f2 = Fake()
    n = []
    f2.run([(0.0, "a"), (0.01, "b")], fill=lambda i, due: n.append(f2.t))
    assert len(n) == 1, "None: no more calls before that frame"
    f3 = Fake()
    t3 = []
    f3.run([(0.0, "a"), (0.01, "b")], fill=lambda i, due: (t3.append(f3.t), f3.t - 1.0 if len(t3) == 1 else None)[1])
    assert len(t3) == 2 and t3[1] - t3[0] < 1e-4, "a time in the past: called again at once; %r" % t3
    f4 = Fake()
    r4 = f4.run([(0.0, "a"), (0.01, "b")], fill=lambda i, due: f4.t + 1.0)
    assert close(dict(f4.calls)["b"], 1000.01) and close(r4.max_lag_s, 0.0), "a time past due: the frame keeps it"


def test_the_fill_waits_use_the_wait_mode():
    def once(f):
        state = []

        def fill(i, due):
            state.append(f.t)
            return f.t + 0.005 if len(state) == 1 else None
        return fill
    f = Fake()
    f.run([(0.0, "a"), (0.02, "b")], fill=once(f), spin_s=0.002)
    assert close(f.sleeps[0], 0.003), f.sleeps
    f2 = Fake()
    f2.run([(0.0, "a"), (0.02, "b")], fill=once(f2), wait="spin")
    assert f2.sleeps == [], f2.sleeps[:3]
    f3 = Fake()
    f3.run([(0.0, "a"), (0.02, "b")], fill=once(f3), wait="yield", spin_s=0.002)
    assert close(f3.sleeps[0], 0.003) and f3.sleeps[1] == 0, f3.sleeps[:3]


def test_an_exception_ends_the_run_with_the_partial_result():
    f = Fake()

    def fill(i, due):
        if i == 2:
            raise HookErr("flood adapter gone")
        return None
    try:
        f.run([(0.0, "a"), (0.01, "b"), (0.02, "c")], fill=fill)
    except HookErr as e:
        r = e.pace_result
        assert r.sent == 2 and r.failed == 0 and r.errors == [] and r.fill_calls == 2, r
        assert close(r.elapsed_s, 0.01, 1e-3) and [c[0] for c in f.calls] == ["a", "b"], (r, f.calls)
    else:
        raise AssertionError("fill's exception was swallowed")
    f2 = Fake()

    def before(i, due):
        if i == 1:
            raise HookErr("poster")
    try:
        f2.run([(0.0, "a"), (0.01, "b")], before=before)
    except HookErr as e:
        assert e.pace_result.sent == 1 and e.pace_result.before_calls == 2 and [c[0] for c in f2.calls] == ["a"]
    else:
        raise AssertionError("before's exception was swallowed")
    f3 = Fake(fail={"b": HookErr("not in catch")})
    try:
        f3.run([(0.0, "a"), (0.01, "b")], catch=(OSError,))
    except HookErr as e:
        assert e.pace_result.sent == 1 and close(e.pace_result.elapsed_s, 0.01, 1e-3), e.pace_result
    else:
        raise AssertionError("send's exception was swallowed")


def test_fill_counts_and_overrun():
    f = Fake()
    takes = iter([0.0005, 0.0001])

    def fill(i, due):
        f.t += next(takes, 0.0)
        return f.t + 0.001 if i == 1 else None
    r = f.run([(0.0, "a"), (0.01, "b")], fill=fill)
    assert close(r.max_fill_s, 0.0005, 2e-5) and r.fill_overrun == 0, r
    f2 = Fake()

    def slow(i, due):
        if i == 1:
            f2.t += 0.015
        return None
    r2 = f2.run([(0.0, "a"), (0.01, "b"), (0.03, "c")], fill=slow)
    assert r2.fill_overrun == 1 and close(r2.max_lag_s, 0.005, 1e-3), r2
    ts = dict(f2.calls)
    assert close(ts["b"], 1000.015, 1e-3) and close(ts["c"], 1000.03), "absolute: c keeps its due time; %r" % ts


def test_before_once_per_frame_also_when_due_and_before_fill():
    f = Fake(takes={"b": 0.015})
    ev = []
    f.run([(0.0, "a"), (0.01, "b"), (0.02, "c")],
          before=lambda i, due: ev.append(("before", i, due)), fill=lambda i, due: ev.append(("fill", i, due)))
    assert [e for e in ev if e[0] == "before"] == [("before", 0, 1000.0), ("before", 1, 1000.01),
                                                   ("before", 2, 1000.02)], ev
    assert ev.index(("before", 1, 1000.01)) < ev.index(("fill", 1, 1000.01)), ev
    f2 = Fake()
    takes = iter([0.0004, 0.0001])
    seen = []

    def before(i, due):
        seen.append(i)
        f2.t += next(takes, 0.0)
    r2 = f2.run([(0.0, "a"), (0.01, "b"), (0.02, "c")], before=before, until_s=0.015)
    assert seen == [0, 1] and r2.before_calls == 2 and r2.ended == "until", (seen, r2)
    assert close(r2.max_before_s, 0.0004, 2e-5), r2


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
    ("replay", "        raise\n    res.elapsed_s = clock() - start", "        raise\n    res.elapsed_s = 0.0"),
    ("replay", "    edge = due - guard_s\n", "    edge = due\n"),
    ("replay", "        if nxt is None:\n            break", "        if nxt is None:\n            nxt = last_ret"),
    ("replay", "        if nxt > last_ret:\n", "        if False:\n"),
    ("replay", "            _wait_until(min(nxt, edge), wait, spin_s, clock, sleep)",
     "            _wait_until(nxt, wait, spin_s, clock, sleep)"),
    ("replay", "            _wait_until(min(nxt, edge), wait, spin_s, clock, sleep)",
     "            _wait_until(min(nxt, edge), \"spin\", spin_s, clock, sleep)"),
    ("replay", "    if last_ret is not None and last_ret > due:", "    if last_ret is not None:"),
    ("replay", "        res.fill_overrun += 1", "        pass"),
    ("replay", "        res.fill_calls += 1", "        pass"),
    ("replay", "            res.max_fill_s = max(res.max_fill_s, last_ret - t_in)",
     "            res.max_fill_s = last_ret - t_in"),
    ("replay", "            nxt = fill(i, due)", "            nxt = fill(i, edge)"),
    ("replay", "                before(i, due)", "                before(i, off)"),
    ("replay", "        if before is not None:\n            t_in", "        if before is not None and clock() < due:\n            t_in"),
    ("replay", "            res.before_calls += 1", "            pass"),
    ("replay", "                res.max_before_s = max(res.max_before_s, clock() - t_in)",
     "                res.max_before_s = clock() - t_in"),
    ("replay", "        if fill is not None:\n            _fill(i, due, fill, fill_guard_s, wait, spin_s, clock, sleep, res)\n",
     ""),
    ("replay", "            e.pace_result = res", "            pass"),
    ("replay", "        res.elapsed_s = clock() - start\n        try:", "        try:"),
    ("replay", "    except BaseException as e:", "    except OSError as e:"),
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
