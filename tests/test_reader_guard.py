"""canbench.reader_guard: the screen, the record, the guard, the reader thread and the fork-child reader.

Synthetic: stand-in buses only (a never-opened CanbenchPcanBus, a stand-in named as python-can's SocketCAN bus, a
plain object for any other backend), error frames made by canbench.errors itself. No adapter is opened. Run
standalone:
    python tests/test_reader_guard.py              # the checks
    python tests/test_reader_guard.py --can-fail   # the checks on the real module (control), then on each mutant:
                                                   # every mutant must make a check fail
"""
import importlib.util
import json
import multiprocessing
import os
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import can

from canbench import errors as E
from canbench import reader_guard as R
from canbench.live import pcan_bus as P


# ------------------------------------------------------------------ stand-ins

def frames():
    """The rows a PCAN opened with bus_states="report" hands up, made by canbench.errors, and a data frame."""
    return {"passive": E.from_pcan_status(E.PCAN_ERROR_BUSPASSIVE),
            "warning": E.from_pcan_status(E.PCAN_ERROR_BUSHEAVY),
            "active": E.from_pcan_status(E.PCAN_ERROR_OK),
            "busoff": E.from_pcan_status(E.PCAN_ERROR_BUSOFF),
            "restarted": E.error_frame(E.CAN_ERR_RESTARTED, b""),
            "overrun": E.from_pcan_status(E.PCAN_ERROR_OVERRUN),
            "qoverrun": E.from_pcan_status(E.PCAN_ERROR_QOVERRUN),
            "ack": E.error_frame(E.CAN_ERR_ACK, bytes(8)),
            "frame": can.Message(timestamp=12.5, arbitration_id=0x7F4, data=b"\x01\x02\x03", is_extended_id=False,
                                 is_rx=True, channel="ch0"),
            "ext": can.Message(timestamp=13.0, arbitration_id=0x18DAF110, data=bytes(8), is_extended_id=True,
                               is_rx=False, channel="ch0")}


RECV_MAX = 100_000                                  # recv calls per stand-in bus; the checks make a few hundred


def _feed(bus, src, then, delay, zero_only):
    calls = [0]

    def recv(timeout=None):
        calls[0] += 1
        if calls[0] > RECV_MAX:                     # a mutant reading on without end: quiet, so a stopped loop ends
            time.sleep(min(timeout or 0, 0.01))
            return None
        if delay:
            time.sleep(delay)
        if zero_only and timeout:                   # frames only for a non-blocking read (the drain after stop)
            time.sleep(min(timeout, 0.01))
            return None
        if src:
            m = src.pop(0)
            if callable(m):
                return m()
            return m
        if then is not None:
            return then()
        time.sleep(min(timeout or 0, 0.01))
        return None
    bus.recv = recv
    bus.left = src
    return bus


def pcan_bus(src, then=None, delay=0.0, zero_only=False):
    """canbench's PCAN bus class, never opened, so the classifier reads it as that bus; recv returns each of src in
    turn (calling a callable), then then() if given, else None."""
    b = object.__new__(getattr(P, "Canbench" "PcanBus"))
    b._is_shutdown = True                           # nothing for BusABC.__del__ to close
    return _feed(b, list(src), then, delay, zero_only)


class SocketcanBus:
    """Named as python-can's SocketCAN bus, which the classifier reads by name."""


class OtherBus:
    """Any other backend."""


def raises(exc):
    """A callable raising a new copy of exc on each call. Re-raising one object adds to its traceback each time, so
    a mutant that catches and reads on would grow memory without end (2026-12-02: about 63 GiB)."""
    def f():
        raise type(exc)(*exc.args)
    return f


def hang():
    time.sleep(30)


# ------------------------------------------------------------------ missed and screen

def test_missed_names_frames_lost_busoff_and_restart_only():
    F = frames()
    got = {k: R.missed(m) for k, m in F.items()}
    want = {"overrun": "frames lost", "qoverrun": "frames lost", "busoff": "bus-off",
            "restarted": "a restart after bus-off"}
    for k, m in got.items():
        assert m == want.get(k), (k, m)
    assert R.missed(None) is None


def test_screen_on_the_pcan_report_bus():
    F = frames()
    bus = pcan_bus([])
    rec = R.ReaderRecord("pcan")
    assert R.screen(bus, F["frame"], rec) is F["frame"] and R.screen(bus, None, rec) is None
    assert R.screen(bus, F["ack"], rec) is F["ack"], "a bus error (ACK) is kept"
    t0 = time.perf_counter()
    for k in ("passive", "warning", "active"):
        assert R.screen(bus, F[k], rec) is None, k
    assert rec.states == 3 and [s for _, s in rec.state_log] == ["passive", "warning", "active"], rec.state_log
    assert all(t0 <= t <= time.perf_counter() for t, _ in rec.state_log)
    assert rec.rows == 2 and rec.missed is None and rec.error is None
    for k, says in (("overrun", "frames lost"), ("qoverrun", "frames lost"), ("busoff", "bus-off"),
                    ("restarted", "a restart after bus-off")):
        try:
            R.screen(bus, F[k], rec)
        except R.MissedFrames as e:
            assert e.why == says and f"reports {says}" in str(e), (k, e)
            assert str(e).startswith(f"error frame 0x{F[k].arbitration_id:08X} data "), str(e)
        else:
            raise AssertionError(f"{k} not raised")
    assert "status=0x" in str(_raised(lambda: R.screen(bus, F["overrun"], rec))), "the PCAN status word is named"
    assert rec.states == 3 and rec.rows == 2 and rec.missed is None, "a raise is not counted or noted by screen"


def _raised(f):
    try:
        f()
    except Exception as e:
        return e
    raise AssertionError("nothing raised")


def test_screen_mark_keeps_the_row_and_notes_the_first_reason():
    F = frames()
    bus = pcan_bus([])
    rec = R.ReaderRecord("pcan")
    assert R.screen(bus, F["busoff"], rec, on_missed="mark") is F["busoff"]
    assert R.screen(bus, F["overrun"], rec, on_missed="mark") is F["overrun"]
    assert rec.missed == "bus-off" and rec.rows == 2 and rec.states == 0 and rec.error is None
    assert R.screen(bus, F["busoff"], None, on_missed="mark") is F["busoff"], "no record: still kept"
    try:
        R.screen(bus, F["frame"], rec, on_missed="drop")
    except R.ReaderGuardError:
        pass
    else:
        raise AssertionError("an unknown on_missed taken")


def test_screen_off_the_linux_layout_every_error_frame_is_kept():
    F = frames()
    rec = R.ReaderRecord("x")
    assert R.screen(OtherBus(), F["passive"], rec) is F["passive"] and rec.states == 0 and rec.rows == 1
    rec2 = R.ReaderRecord("kv")
    assert R.screen(SocketcanBus(), F["passive"], rec2) is None and rec2.states == 1, "SocketCAN: a state row"
    assert R.screen(SocketcanBus(), F["ack"], rec2) is F["ack"] and rec2.rows == 1
    try:
        R.screen(OtherBus(), F["overrun"], rec)
    except R.MissedFrames:
        pass
    else:
        raise AssertionError("an overrun off the Linux layout is still missed frames")


def test_state_log_is_capped_and_the_count_is_not():
    F = frames()
    bus = pcan_bus([])
    rec = R.ReaderRecord("pcan")
    for _ in range(R.STATE_LOG_MAX + 40):
        R.screen(bus, F["passive"], rec)
    assert R.STATE_LOG_MAX == 256 and rec.states == 296 and len(rec.state_log) == 256


# ------------------------------------------------------------------ the record and the guard

def test_record_keeps_the_first_exception_with_its_times():
    rec = R.ReaderRecord("pcan")
    t0, p0 = time.time(), time.perf_counter()
    rec.record(ValueError("A PCAN status 0x40000"))
    assert rec.error == "ValueError: A PCAN status 0x40000" and rec.exc_type == "ValueError"
    assert t0 <= rec.t <= time.time() and p0 <= rec.t_perf <= time.perf_counter()
    rec.record(RuntimeError("later"))
    assert rec.error.startswith("ValueError") and rec.exc_type == "ValueError" and rec.missed is None
    rec2 = R.ReaderRecord("pcan")
    rec2.record(R.MissedFrames("bus-off", "error frame ... reports bus-off"))
    assert rec2.missed == "bus-off" and rec2.exc_type == "MissedFrames"
    rec2.note_missed("frames lost")
    assert rec2.missed == "bus-off"


def test_record_round_trips_through_json():
    F = frames()
    rec = R.ReaderRecord("pcan witness")
    for k in ("passive", "warning", "frame"):
        R.screen(pcan_bus([]), F[k], rec)
    rec.record(R.MissedFrames("frames lost", "x"))
    rec.extra = {"stamp_check": "ok", "n": 3}
    back = R.ReaderRecord.from_dict(json.loads(json.dumps(rec.as_dict())))
    for k in R.ReaderRecord.FIELDS:
        assert getattr(back, k) == getattr(rec, k), (k, getattr(back, k), getattr(rec, k))
    assert isinstance(back.state_log[0], tuple)


def test_guard_records_the_first_raise_and_ends():
    rec, stop, n = R.ReaderRecord("pcan"), threading.Event(), [0]

    def step():
        n[0] += 1
        if n[0] == 3:
            raise KeyError("gone")
    th = threading.Thread(target=R.guard, args=(rec, stop, step), daemon=True)
    th.start()
    th.join(2.0)
    assert not th.is_alive() and n[0] == 3 and rec.error == "KeyError: 'gone'", (n, rec)
    rec2, stop2 = R.ReaderRecord("kv"), threading.Event()
    th2 = threading.Thread(target=R.guard, args=(rec2, stop2, lambda: time.sleep(0.005)), daemon=True)
    th2.start()
    time.sleep(0.05)
    assert th2.is_alive() and rec2.error is None
    stop2.set()
    th2.join(2.0)
    assert not th2.is_alive() and rec2.error is None
    rec3, stop3 = R.ReaderRecord("x"), threading.Event()
    try:
        R.guard(rec3, stop3, raises(KeyboardInterrupt("ctrl-c")))
    except KeyboardInterrupt:
        pass
    else:
        raise AssertionError("a thread's guard caught BaseException")
    R.guard(rec3, stop3, raises(KeyboardInterrupt("ctrl-c")), catch=BaseException)
    assert rec3.error == "KeyboardInterrupt: ctrl-c"


# ------------------------------------------------------------------ GuardedReader

def test_guarded_reader_keeps_rows_and_stops_at_missed_frames():
    F = frames()
    bus = pcan_bus([F["frame"], F["passive"], F["ack"], F["qoverrun"], F["frame"]])
    r = R.GuardedReader("pcan", bus, read_s=0.01).start()
    r._th.join(2.0)
    r.stop()                                        # a reader that did not end (a mutant) stops here, not later
    assert not r.is_alive(), "the reader ends at the overrun by itself"
    assert r.rows_kept == [F["frame"], F["ack"]] and len(bus.left) == 1, (r.rows_kept, bus.left)
    assert r.record.missed == "frames lost" and r.record.exc_type == "MissedFrames" and r.record.states == 1
    assert r.record.rows == 2 and r.join(1.0)


def test_guarded_reader_mark_reads_on_and_on_row():
    F = frames()
    got = []
    bus = pcan_bus([F["frame"], F["busoff"], F["restarted"], F["frame"]])
    r = R.GuardedReader("pcan", bus, on_row=got.append, read_s=0.01, on_missed="mark").start()
    t_end = time.monotonic() + 2.0
    while bus.left and time.monotonic() < t_end:
        time.sleep(0.005)
    r.stop()
    assert r.join(2.0) and not r.is_alive()
    assert got == [F["frame"], F["busoff"], F["restarted"], F["frame"]] and r.rows_kept == []
    assert r.record.missed == "bus-off" and r.record.error is None and r.record.rows == 4


def test_guarded_reader_records_a_raise_and_a_hang():
    F = frames()
    bus = pcan_bus([F["frame"]], then=raises(RuntimeError("A PCAN status 0x40000 BUSPASSIVE")))
    r = R.GuardedReader("pcan", bus, read_s=0.01).start()
    r._th.join(2.0)
    r.stop()
    assert r.rows_kept == [F["frame"]] and r.record.error == "RuntimeError: A PCAN status 0x40000 BUSPASSIVE"
    assert r.record.missed is None
    release = threading.Event()
    hb = pcan_bus([], then=lambda: release.wait(5) and None)
    h = R.GuardedReader("stuck", hb, read_s=0.01).start()
    time.sleep(0.02)
    h.stop()
    t0 = time.monotonic()
    ok = h.join(0.2)
    assert not ok and time.monotonic() - t0 < 1.0 and h.is_alive(), "left running, not killed"
    assert h.record.exc_type == "ReaderHung" and "did not end in 0.2 s" in h.record.error, h.record
    release.set()
    h._th.join(2.0)
    try:
        h.start()
    except R.ReaderGuardError:
        pass
    else:
        raise AssertionError("started twice")
    try:
        R.GuardedReader("x", bus, on_missed="drop")
    except R.ReaderGuardError:
        pass
    else:
        raise AssertionError("an unknown on_missed taken")


def test_guarded_reader_drains_after_stop_unless_told_not_to_and_runs_end_extra():
    F = frames()
    r = R.GuardedReader("kv", pcan_bus([F["frame"]] * 7, zero_only=True), read_s=0.01,
                        end_extra=lambda b: {"stamp_check": "ok", "left": len(b.left)}).start()
    time.sleep(0.05)
    r.stop()
    assert r.join(2.0) and len(r.rows_kept) == 7 and r.record.error is None, (len(r.rows_kept), r.record)
    assert r.record.extra == {"stamp_check": "ok", "left": 0}, r.record.extra
    r2 = R.GuardedReader("kv", pcan_bus([F["frame"]] * 7, zero_only=True), read_s=0.01, drain=False).start()
    time.sleep(0.05)
    r2.stop()
    assert r2.join(2.0) and r2.rows_kept == [] and r2.record.extra is None and r2.record.error is None
    r3 = R.GuardedReader("kv", pcan_bus([F["frame"]]), read_s=0.01,
                         end_extra=lambda b: raises(OSError("stamp_stats unreadable"))()).start()
    time.sleep(0.05)
    r3.stop()
    assert r3.join(2.0) and len(r3.rows_kept) == 1 and r3.record.error == "OSError: stamp_stats unreadable"


# ------------------------------------------------------------------ ForkedReader

def _forked(bus, run_s=0.15, join_s=3.0, **kw):
    r = R.ForkedReader("pcan witness", bus, read_s=0.01, batch_s=0.02, **kw).start()
    time.sleep(run_s)
    r.stop()
    ended = r.join(join_s)
    return r, ended


def test_forked_reader_ships_rows_and_the_record():
    F = frames()
    src = [F["frame"], F["passive"], F["ack"], F["ext"], F["warning"]] + [F["frame"]] * 50
    r, ended = _forked(pcan_bus(src))
    assert ended and not r.is_alive() and r.info["exitcode"] == 0 and r.info["batches"] >= 1, r.info
    assert len(r.rows_kept) == 53 and r.record.rows == 53 and r.record.states == 2, (len(r.rows_kept), r.record)
    assert [s for _, s in r.record.state_log] == ["passive", "warning"] and r.record.error is None
    want = [(12.5, 0x7F4, b"\x01\x02\x03", False, False, True, "ch0"),
            (0.0, E.CAN_ERR_ACK, bytes(8), True, False, True, None),
            (13.0, 0x18DAF110, bytes(8), False, True, False, "ch0")]
    for got, w in zip(r.rows_kept, want):
        assert isinstance(got, can.Message)
        fields = (got.timestamp, got.arbitration_id, bytes(got.data), got.is_error_frame, got.is_extended_id,
                  got.is_rx, got.channel)
        assert fields == w, (fields, w)
    assert r.record.name == "pcan witness" and r.info["pid"] not in (None, os.getpid())


def test_forked_reader_drains_after_stop():
    F = frames()
    r, ended = _forked(pcan_bus([F["frame"]] * 7, zero_only=True), run_s=0.08)
    assert ended and len(r.rows_kept) == 7 and r.record.error is None, (len(r.rows_kept), r.record)


def test_forked_reader_extract_end_extra_and_no_drain():
    F = frames()
    r, ended = _forked(pcan_bus([F["frame"], F["ext"]]),
                       extract=lambda m: {"hw_timestamp": m.timestamp + 100.0, "receipt": 1.5, "pid": os.getpid()},
                       end_extra=lambda b: {"stamp_check": "ok", "pid": os.getpid()})
    assert ended and len(r.rows_kept) == 2 and r.record.error is None, r.record
    a, b = r.rows_kept
    assert (a.hw_timestamp, a.receipt, b.hw_timestamp) == (112.5, 1.5, 113.0), (a.hw_timestamp, b.hw_timestamp)
    assert a.pid == r.info["pid"] != os.getpid(), "extract ran in the child"
    assert r.record.extra == {"stamp_check": "ok", "pid": r.info["pid"]}, r.record.extra
    r2, ended2 = _forked(pcan_bus([F["frame"]]), extract=lambda m: (m.timestamp,))
    assert ended2 and r2.rows_kept == [] and r2.record.exc_type == "ReaderGuardError", r2.record
    assert "not a dict" in r2.record.error
    r3, ended3 = _forked(pcan_bus([F["frame"]] * 7, zero_only=True), run_s=0.08, drain=False)
    assert ended3 and r3.rows_kept == [] and r3.record.error is None, (len(r3.rows_kept), r3.record)
    assert not hasattr(R.message_of(R.row_of(F["frame"])), "hw_timestamp"), "no extract: no attribute added"


def test_forked_reader_keeps_an_error_the_parent_had_taking_a_row():
    F = frames()

    def full(m):
        raise ValueError("the caller's list is full")
    r = R.ForkedReader("pcan witness", pcan_bus([F["frame"]] * 3), on_row=full, read_s=0.01, batch_s=0.02).start()
    time.sleep(0.1)
    r.stop()
    assert r.join(3.0), "the pipe is read on, the end comes"
    assert r.record.error == "ValueError: the caller's list is full" and r.record.rows == 3, r.record


def test_forked_reader_records_missed_frames_and_a_base_exception():
    F = frames()
    r, ended = _forked(pcan_bus([F["frame"], F["frame"], F["busoff"], F["frame"]]))
    assert ended and len(r.rows_kept) == 2 and r.record.missed == "bus-off" and r.record.exc_type == "MissedFrames"
    r2, ended2 = _forked(pcan_bus([F["frame"], F["busoff"], F["frame"]]), on_missed="mark")
    assert ended2 and len(r2.rows_kept) == 3 and r2.record.missed == "bus-off" and r2.record.error is None
    r3, ended3 = _forked(pcan_bus([F["frame"], raises(KeyboardInterrupt("ctrl-c"))]))
    assert ended3 and len(r3.rows_kept) == 1 and r3.record.error == "KeyboardInterrupt: ctrl-c", r3.record


def test_forked_reader_kills_a_hung_child_and_notes_a_lost_pipe():
    F = frames()
    t0 = time.monotonic()
    r, ended = _forked(pcan_bus([F["frame"], hang]), run_s=0.1, join_s=0.3)
    assert not ended and not r.is_alive() and time.monotonic() - t0 < 2.5, "killed within the join timeout"
    assert r.record.exc_type == "ReaderHung" and "did not end in 0.3 s: killed" in r.record.error, r.record
    assert r.info["exitcode"] is not None and r.info["exitcode"] != 0
    r2, ended2 = _forked(pcan_bus([F["frame"], lambda: os._exit(3)]))
    assert not ended2 and r2.record.exc_type == "ReaderLost" and "without its end message" in r2.record.error
    assert r2.info["exitcode"] == 3, r2.info


def test_forked_reader_refusals():
    bus = pcan_bus([])
    real = multiprocessing.get_all_start_methods
    R.multiprocessing.get_all_start_methods = lambda: ["spawn"]
    try:
        R.ForkedReader("x", bus).start()
    except R.ReaderGuardError as e:
        assert "fork" in str(e)
    else:
        raise AssertionError("started without fork")
    finally:
        R.multiprocessing.get_all_start_methods = real
    try:
        R.ForkedReader("x", bus, on_missed="drop")
    except R.ReaderGuardError:
        pass
    else:
        raise AssertionError("an unknown on_missed taken")


# ------------------------------------------------------------------ on_state and catch (2026-12-02)

def test_screen_row_mode_returns_state_rows_and_still_counts_them():
    F = frames()
    bus = pcan_bus([])
    rec = R.ReaderRecord("x")
    for k in ("warning", "passive", "active"):
        assert R.screen(bus, F[k], rec, on_state="row") is F[k], k
    assert rec.rows == 3 and rec.states == 3 and len(rec.state_log) == 3, rec
    assert R.screen(bus, F["warning"], None, on_state="row") is F["warning"]
    assert R.screen(bus, F["frame"], rec, on_state="row") is F["frame"] and rec.rows == 4 and rec.states == 3


def test_screen_count_mode_is_unchanged_and_an_unknown_on_state_is_refused():
    F = frames()
    bus = pcan_bus([])
    rec = R.ReaderRecord("x")
    for k in ("warning", "passive", "active"):
        assert R.screen(bus, F[k], rec) is None, k
    assert rec.rows == 0 and rec.states == 3, rec
    for msg in (None, F["warning"]):
        try:
            R.screen(bus, msg, rec, on_state="rows")
        except R.ReaderGuardError as e:
            assert "on_state" in str(e) and "count, row" in str(e), str(e)
        else:
            raise AssertionError("on_state='rows' taken")


def test_row_mode_leaves_missed_frames_to_on_missed():
    F = frames()
    bus = pcan_bus([])
    for k, why in (("overrun", "frames lost"), ("restarted", "a restart after bus-off")):
        try:
            R.screen(bus, F[k], R.ReaderRecord("x"), on_state="row")
        except R.MissedFrames as e:
            assert e.why == why, (k, e.why)
        else:
            raise AssertionError(f"{k} did not stop the reader in row mode")
        rec = R.ReaderRecord("x")
        assert R.screen(bus, F[k], rec, on_missed="mark", on_state="row") is F[k] and rec.missed == why
        assert rec.states == 0, "a missed-frames frame is not a state row"
    rec = R.ReaderRecord("x")
    assert R.screen(bus, F["ack"], rec, on_state="row") is F["ack"] and rec.states == 0


def test_guarded_reader_row_mode_keeps_state_rows_in_read_order():
    F = frames()
    src = [F["frame"], F["warning"], F["ext"], F["passive"]]
    r = R.GuardedReader("w", pcan_bus(list(src)), read_s=0.01, on_state="row")
    assert r.record.on_state == "row", "named before the start"
    r.start()
    time.sleep(0.1)
    r.stop()
    assert r.join(3.0)
    assert len(r.rows_kept) == 4 and all(a is b for a, b in zip(r.rows_kept, src)), r.rows_kept
    assert r.record.rows == 4 and r.record.states == 2 and r.record.on_state == "row", r.record


def test_forked_reader_row_mode_ships_state_rows_with_extract():
    F = frames()
    r, ended = _forked(pcan_bus([F["frame"], F["warning"], F["ext"], F["passive"]]), on_state="row",
                       extract=lambda m: {"tag": m.arbitration_id})
    assert ended and [m.is_error_frame for m in r.rows_kept] == [False, True, False, True], r.rows_kept
    assert [m.tag for m in r.rows_kept] == [m.arbitration_id for m in r.rows_kept], "extract on every row"
    assert r.record.on_state == "row" and r.record.states == 2 and r.record.rows == 4, r.record
    r2, ended2 = _forked(pcan_bus([F["frame"], F["warning"]]))
    assert ended2 and len(r2.rows_kept) == 1 and r2.record.on_state == "count" and r2.record.states == 1, r2.record


def test_readers_refuse_an_unknown_on_state_before_starting():
    for make in (lambda: R.GuardedReader("w", pcan_bus([]), on_state="all"),
                 lambda: R.ForkedReader("w", pcan_bus([]), on_state="all")):
        try:
            make()
        except R.ReaderGuardError as e:
            assert "on_state" in str(e), str(e)
        else:
            raise AssertionError("on_state='all' taken")
    rec = R.ReaderRecord("x")
    try:
        R.read_loop(pcan_bus([]), rec, threading.Event(), lambda m: None, on_state="all")
    except R.ReaderGuardError:
        pass
    else:
        raise AssertionError("read_loop took on_state='all'")


def test_guarded_reader_catch_base_exception_records_it_and_ends():
    F = frames()
    bus = pcan_bus([F["frame"], raises(SystemExit("bye")), F["ext"], F["frame"]])
    r = R.GuardedReader("w", bus, read_s=0.01, catch=BaseException).start()
    time.sleep(0.1)
    r.stop()
    assert r.join(3.0)
    assert r.record.error == "SystemExit: bye" and r.record.exc_type == "SystemExit", r.record
    assert len(r.rows_kept) == 1 and len(bus.left) == 2, "recorded, then the reader ended: nothing read after it"

    def end(bus):
        raise KeyboardInterrupt("at the end")
    r2 = R.GuardedReader("w", pcan_bus([F["frame"]]), read_s=0.01, catch=BaseException, end_extra=end).start()
    time.sleep(0.05)
    r2.stop()
    assert r2.join(3.0) and r2.record.error == "KeyboardInterrupt: at the end", r2.record


def test_guarded_reader_default_catch_leaves_a_base_exception_unrecorded():
    F = frames()
    bus = pcan_bus([F["frame"], raises(SystemExit("bye")), F["ext"]])
    r = R.GuardedReader("w", bus, read_s=0.01).start()
    time.sleep(0.1)
    r.stop()
    assert r.join(3.0) and not r.is_alive(), "the thread ended"
    assert r.record.error is None and len(r.rows_kept) == 1, r.record


def test_the_record_names_its_on_state():
    assert R.ReaderRecord("x").on_state == "count"
    assert R.GuardedReader("w", pcan_bus([])).record.on_state == "count"
    rec = R.ReaderRecord("x")
    rec.on_state = "row"
    back = R.ReaderRecord.from_dict(json.loads(json.dumps(rec.as_dict())))
    assert back.on_state == "row", back.as_dict()
    rec2 = R.ReaderRecord("y")
    stop = threading.Event()
    stop.set()
    R.read_loop(pcan_bus([]), rec2, stop, lambda m: None, on_state="row")
    assert rec2.on_state == "row", "read_loop names the mode it ran with"


# ------------------------------------------------------------------ runner and can-fail

MUTANTS = [
    ("reader_guard", '            if on_state == "count":\n                return None', '            if True:\n                return None'),
    ("reader_guard", '            if on_state == "count":\n                return None', '            if False:\n                return None'),
    ("reader_guard", '    if on_state not in ON_STATE:\n        raise', '    if False:\n        raise'),
    ("reader_guard", '    rec.on_state = on_state\n', '    pass\n'),
    ("reader_guard", '        self.on_state, self.catch = on_state, catch\n        self.record = ReaderRecord(name, on_state)',
     '        self.on_state, self.catch = on_state, catch\n        self.record = ReaderRecord(name)'),
    ("reader_guard", '        self.on_state, self.catch = on_state, catch\n', '        self.on_state, self.catch = "count", catch\n'),
    ("reader_guard", 'catch=self.catch, on_state=self.on_state)', 'catch=Exception, on_state=self.on_state)'),
    ("reader_guard", 'catch=self.catch, on_state=self.on_state)', 'catch=self.catch, on_state="count")'),
    ("reader_guard", '              tick=tick, catch=BaseException, on_state=on_state)', '              tick=tick, catch=BaseException, on_state="count")'),
    ("reader_guard", 'self.end_extra, self.on_state),', 'self.end_extra, "count"),'),
    ("reader_guard", '            m = bus.recv(0.0 if stopping else read_s)\n',
     '            try:\n                m = bus.recv(0.0 if stopping else read_s)\n            except catch as exc:\n                rec.record(exc)\n                continue\n'),
    ("reader_guard", '    if _errors.lost_frames(msg):\n        return "frames lost"',
     '    if False:\n        return "frames lost"'),
    ("reader_guard", '    if state == "busoff":', '    if state == "busoff!":'),
    ("reader_guard", '    if state == "restarted":', '    if state == "restarted!":'),
    ("reader_guard", '            if on_missed == "stop":\n                note',
     '            if False:\n                note'),
    ("reader_guard", '        elif not _layer.bus_error(bus, msg):', '        elif False:'),
    ("reader_guard", '        elif not _layer.bus_error(bus, msg):', '        elif True:'),
    ("reader_guard", '                rec.note_state(_errors.decode(msg).state)\n            if on_state == "count":\n                return None',
     '                rec.note_state(_errors.decode(msg).state)\n            if on_state == "count":\n                return msg'),
    ("reader_guard", '        self.states += 1\n', '        pass\n'),
    ("reader_guard", '        if len(self.state_log) < STATE_LOG_MAX:', '        if True:'),
    ("reader_guard", '                rec.note_missed(why)\n', '                pass\n'),
    ("reader_guard", '        if self.missed is None:\n            self.missed = why',
     '        if True:\n            self.missed = why'),
    ("reader_guard", '        if self.error is not None:\n            return', '        if False:\n            return'),
    ("reader_guard", '    return f"{type(exc).__name__}: {exc}"', '    return str(exc)'),
    ("reader_guard", '        if isinstance(exc, MissedFrames):\n            self.note_missed(exc.why)',
     '        if False:\n            self.note_missed(exc.why)'),
    ("reader_guard", '        self.t = time.time()', '        self.t = None'),
    ("reader_guard", '        rec.rows += 1', '        pass'),
    ("reader_guard", '+ (f" ({note})" if note else ""))', '+ "")'),
    ("reader_guard", '            rec.record(exc)\n            return\n', '            rec.record(exc)\n'),
    ("reader_guard", '            rec.record(exc)\n            return\n', '            return\n'),
    ("reader_guard", '        if self._th.is_alive():\n            self.record.record(ReaderHung',
     '        if False:\n            self.record.record(ReaderHung'),
    ("reader_guard", '            if m is None and stopping:\n                break',
     '            if stopping:\n                break'),
    ("reader_guard", '              tick=tick, catch=BaseException, on_state', '              tick=tick, catch=Exception, on_state'),
    ("reader_guard", '        if st["batch"]:\n            conn.send(("rows", st["batch"]))\n        conn.send',
     '        if False:\n            conn.send(("rows", st["batch"]))\n        conn.send'),
    ("reader_guard", '                if not self._ended:\n                    self.record.record(ReaderLost',
     '                if False:\n                    self.record.record(ReaderLost'),
    ("reader_guard", '                self.record = child\n', '                pass\n'),
    ("reader_guard", '            self._proc.kill()\n', '            pass\n'),
    ("reader_guard", '        for k in cls.FIELDS[1:]:', '        for k in cls.FIELDS[2:]:'),
    ("reader_guard", '        if "fork" not in multiprocessing.get_all_start_methods():',
     '        if False:'),
    ("reader_guard", '    if on_missed not in ON_MISSED:\n        raise ReaderGuardError(f"on_missed {on_missed!r}',
     '    if False:\n        raise ReaderGuardError(f"on_missed {on_missed!r}'),
    ("reader_guard", 'bool(msg.is_rx), msg.channel)', 'True, msg.channel)'),
    ("reader_guard", '            if stopping and not drain:\n                break', '            if stopping:\n                break'),
    ("reader_guard", '            if stopping and not drain:\n                break', '            if False:\n                break'),
    ("reader_guard", '            rec.extra = end_extra(bus)', '            end_extra(bus)'),
    ("reader_guard", '        except catch as exc:                    # noqa: BLE001\n            rec.record(exc)',
     '        except catch as exc:                    # noqa: BLE001\n            pass'),
    ("reader_guard", '            setattr(m, k, v)', '            pass'),
    ("reader_guard", '    if not isinstance(extra, dict):', '    if False:'),
    ("reader_guard", '    return row + (extra,)', '    return row'),
    ("reader_guard", 'st["batch"].append(row_of(m, extract))', 'st["batch"].append(row_of(m))'),
    ("reader_guard", 'self.on_missed, self.drain, self.extract,', 'self.on_missed, True, self.extract,'),
    ("reader_guard", 'drain=self.drain, end_extra=self.end_extra, catch', 'drain=True, end_extra=self.end_extra, catch'),
    ("reader_guard", '"rows", "extra", "on_state")', '"rows", "on_state")'),
    ("reader_guard", '                if child.error is None and self.record.error is not None:',
     '                if False:'),
    ("reader_guard", '                except Exception as exc:         # noqa: BLE001  a row the parent could not take: recorded, read on\n                    self.record.record(exc)',
     '                except Exception as exc:         # noqa: BLE001  a row the parent could not take: recorded, read on\n                    pass'),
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
    exec(compile(src.replace(old, new), f"<mutant {modname}>", "exec"), mod.__dict__)
    return mod


def can_fail():
    global R
    real = R
    control = run_all(verbose=False)
    print(f"control: {'PASS' if not control else 'FAIL ' + ', '.join(control)}")
    if control:
        return 1
    survived = 0
    for i, (modname, old, new) in enumerate(MUTANTS, 1):
        R = _load_mutant(modname, old, new)
        try:
            failed = run_all(verbose=False)
        finally:
            R = real
        print(f"mutant {i:2d} {modname}: {'caught by ' + failed[0] if failed else 'SURVIVED'}  ({old.strip()[:60]!r})")
        survived += not failed
    print(f"{len(MUTANTS)} mutants, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    if "--can-fail" in sys.argv:
        sys.exit(can_fail())
    sys.exit(1 if run_all() else 0)
