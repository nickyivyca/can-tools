"""canbench.echo_watch: own-echo accounting, the refused send, the bound, finish, the watched bus, open_for_echoes.

Synthetic: a stand-in SocketCAN bus that echoes what it is sent (or not, as told), refuses with ENOBUFS when told,
and hands out received frames queued by the test; a stepping clock. open_bench is replaced by a recorder. No adapter
is opened. Run standalone:
    python tests/test_echo_watch.py              # the checks
    python tests/test_echo_watch.py --can-fail   # the checks on the real module (control), then on each mutant:
                                                 # every mutant must make a check fail
"""
import errno
import importlib.util
import sys
import threading
from collections import deque
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import can

from canbench import bench_layer as L
from canbench import echo_watch as W
from canbench import errors as E


class Clock:
    """A clock that moves only when told (or by ``step`` on each read)."""

    def __init__(self, t=100.0, step=0.0):
        self.t, self.step = t, step

    def __call__(self):
        self.t += self.step
        return self.t


class LoopBus:
    """A stand-in SocketCAN bus. ``ack``: each send's echo (is_rx False) is queued; ``refuse``: the next sends raise
    that exception; ``during_send``: called with the echo inside send, before it returns (a reader on another thread
    taking it); ``rx``: what recv hands out, in order."""

    def __init__(self, ack=True):
        self.ack, self.refuse, self.during_send = ack, [], None
        self.rx = deque()
        self.sent, self.timeouts, self.reads, self.shut = [], [], [], False

    def send(self, msg, timeout=None):
        self.timeouts.append(timeout)
        if self.refuse:
            raise self.refuse.pop(0)
        self.sent.append(msg)
        echo = can.Message(arbitration_id=msg.arbitration_id, is_extended_id=msg.is_extended_id, data=msg.data,
                           is_rx=False)
        if self.during_send is not None:
            self.during_send(echo)
        elif self.ack:
            self.rx.append(echo)

    def recv(self, timeout=None):
        self.reads.append(timeout)
        if len(self.reads) > 100000:                # a loop that never ends (a mutant) fails instead of hanging
            raise RuntimeError("read for ever")
        return self.rx.popleft() if self.rx else None

    def shutdown(self):
        self.shut = True


def msg(aid=0x123, data=b"\x01", ext=False):
    return can.Message(arbitration_id=aid, data=data, is_extended_id=ext)


def rx(aid=0x7F4, data=b"\x09"):
    return can.Message(arbitration_id=aid, data=data, is_rx=True)


def expect(exc_type, f):
    try:
        f()
    except exc_type as e:
        return e
    raise AssertionError(f"{exc_type.__name__} not raised")


# ------------------------------------------------------------------ echoes

def test_a_send_is_echoed_matched_and_timed():
    bus, clk, seen = LoopBus(), Clock(), []
    w = W.EchoWatch(bus, 0.1, on_echo=lambda k, ts, te: seen.append((k, ts, te)), clock=clk)
    w.send(msg(), timeout=0.02)
    assert bus.timeouts == [0.02] and w.calls == 1 and w.echoed == 1 and not w.pending, "read right after the send"
    assert bus.reads[-1] == 0.0, "that read does not wait"
    assert seen == [((0x123, False, b"\x01"), 100.0, 100.0)] and w.echo_times == [100.0], seen
    clk.t = 100.5
    bus.ack = False
    w.send(msg(data=b"\x02"))
    assert w.calls == 2 and w.echoed == 1 and [e[0] for e in w.pending] == [100.5], list(w.pending)


def test_the_send_is_noted_before_bus_send_returns():
    bus = LoopBus()
    w = W.EchoWatch(bus, 0.1, clock=Clock())
    bus.during_send = w._take                       # a reader thread takes the echo before send returns
    w.send(msg())
    assert w.echoed == 1 and w.stray == 0 and not w.pending and w.calls == 1, (w.echoed, w.stray, list(w.pending))


def test_echoes_match_in_order_by_id_extended_and_data():
    bus = LoopBus(ack=False)
    w = W.EchoWatch(bus, 0.1, clock=Clock(step=0.001))
    for d in (b"\x01", b"\x02", b"\x01"):
        w.send(msg(data=d))
    t_first = w.pending[0][0]
    for m in (msg(data=b"\x01"), msg(data=b"\x01", ext=True), msg(aid=0x124, data=b"\x01")):
        bus.rx.append(can.Message(arbitration_id=m.arbitration_id, is_extended_id=m.is_extended_id, data=m.data,
                                  is_rx=False))
    w.poll()
    assert w.echoed == 1 and w.stray == 2, (w.echoed, w.stray)
    assert [e[1][2] for e in w.pending] == [b"\x02", b"\x01"] and w.pending[0][0] > t_first, "the oldest went first"


def test_received_and_error_frames_go_to_on_rx_not_matched():
    bus, got = LoopBus(ack=False), []
    w = W.EchoWatch(bus, 0.1, on_rx=lambda m, t: got.append((m.arbitration_id, t)), clock=Clock(t=5.0))
    w.send(msg())
    same = can.Message(arbitration_id=0x123, data=b"\x01", is_rx=True)            # another node's identical frame
    err = E.error_frame(E.CAN_ERR_ACK, bytes(8))
    err.is_rx = False
    bus.rx.extend([same, err, rx()])
    w.poll()
    assert got == [(0x123, 5.0), (E.CAN_ERR_ACK, 5.0), (0x7F4, 5.0)] and len(w.pending) == 1 and w.stray == 0, got
    W.EchoWatch(bus, 0.1).poll()                    # no on_rx: dropped, no error
    bus.rx.append(rx())
    W.EchoWatch(bus, 0.1).poll()


# ------------------------------------------------------------------ the refused send

def test_enobufs_raises_send_refused_not_pending_after_a_read():
    bus, clk, got = LoopBus(), Clock(t=7.0), []
    w = W.EchoWatch(bus, 0.1, on_rx=lambda m, t: got.append(m.arbitration_id), clock=clk)
    bus.refuse = [can.CanOperationError("Failed to transmit: [Errno 105] No buffer space available",
                                        error_code=errno.ENOBUFS)]
    bus.rx.append(rx(0x7F5))
    e = expect(W.SendRefused, lambda: w.send(msg()))
    assert isinstance(e, W.EchoWatchError) and e.t == 7.0 and isinstance(e.err, can.CanOperationError)
    assert "ENOBUFS" in str(e) and e.__cause__ is e.err
    assert not w.pending and w.calls == 0 and got == [0x7F5], "not pending, not counted, read after the refusal"
    assert len(bus.sent) == 0 and len(bus.timeouts) == 1, "not retried"


def test_refused_reads_errno_cause_and_text_and_nothing_else():
    def chained():
        try:
            raise OSError(errno.ENOBUFS, "No buffer space available")
        except OSError as os_err:
            try:
                raise can.CanOperationError("Failed to transmit") from os_err
            except can.CanOperationError as e:
                return e
    assert W.refused(can.CanOperationError("x", error_code=errno.ENOBUFS))
    assert W.refused(OSError(errno.ENOBUFS, "x"))
    assert W.refused(chained())
    assert W.refused(can.CanOperationError("Failed to transmit: ENOBUFS"))
    assert not W.refused(can.CanOperationError("Failed to transmit: [Errno 100] Network is down",
                                               error_code=errno.ENETDOWN))
    assert not W.refused(OSError(errno.EAGAIN, "Resource temporarily unavailable"))


def test_another_send_error_is_raised_as_it_is_not_pending():
    bus = LoopBus()
    w = W.EchoWatch(bus, 0.1, clock=Clock())
    down = can.CanOperationError("Failed to transmit: [Errno 100] Network is down", error_code=errno.ENETDOWN)
    bus.refuse = [down]
    e = expect(can.CanOperationError, lambda: w.send(msg()))
    assert e is down and not isinstance(e, W.EchoWatchError) and not w.pending and w.calls == 0
    assert bus.reads == [0.0], "read after the failed send too"


# ------------------------------------------------------------------ the bound

def test_echo_missing_once_the_oldest_pending_is_past_the_bound():
    bus, clk = LoopBus(ack=False), Clock(t=10.0)
    w = W.EchoWatch(bus, 0.125, clock=clk)          # times exact in binary, so "at the bound" is exact
    w.send(msg())
    clk.t = 10.0625
    w.send(msg(data=b"\x02"))
    clk.t = 10.125
    w.poll()                                        # at the bound: not past it
    clk.t = 10.1251
    e = expect(W.EchoMissing, w.poll)
    assert isinstance(e, W.EchoWatchError) and e.t == 10.1251 and e.pending == 2 and e.echoed == 0
    assert str(e) == "no own echo 125 ms after send returned (bound 125 ms; 2 sends unechoed, 0 echoed)", str(e)


def test_suspended_skips_the_bound_and_rebase_restarts_the_ages():
    bus, clk = LoopBus(ack=False), Clock(t=10.0)
    w = W.EchoWatch(bus, 0.1, clock=clk)
    w.send(msg())
    w.suspended = True
    clk.t = 15.0
    w.poll()
    w.rebase(14.95)
    w.suspended = False
    w.poll()
    assert w.pending[0][0] == 14.95
    clk.t = 15.06
    expect(W.EchoMissing, w.poll)
    w.rebase(1.0)
    assert w.pending[0][0] == 14.95, "rebase never moves an age back"


# ------------------------------------------------------------------ finish

def test_finish_waits_for_the_last_echoes():
    bus = LoopBus(ack=False)
    w = W.EchoWatch(bus, 0.1, clock=Clock(step=0.001))
    w.send(msg())
    bus.rx.append(can.Message(arbitration_id=0x123, data=b"\x01", is_extended_id=False, is_rx=False))
    assert w.finish() == [] and w.echoed == 1 and not w.pending
    assert 0.005 in bus.reads, "finish waits 5 ms a read"


def test_finish_forgives_and_excuses_up_to_the_count():
    def two_unechoed():
        bus = LoopBus(ack=False)
        w = W.EchoWatch(bus, 0.1, clock=Clock(step=0.001))
        w.send(msg(data=b"\x01"))
        w.send(msg(data=b"\x02"))
        return w
    w = two_unechoed()
    gone = w.finish(forgive=2)
    assert [g[1][2] for g in gone] == [b"\x01", b"\x02"] and not w.pending, gone
    w = two_unechoed()
    e = expect(W.EchoMissing, lambda: w.finish(forgive=1))
    assert str(e).endswith("; 0 of them excused, up to 1 forgiven, 1 unaccounted"), str(e)
    assert e.pending == 2 and isinstance(e.__cause__, W.EchoMissing)
    w = two_unechoed()
    gone = w.finish(excuse=lambda k: k[2] == b"\x02", forgive=1)
    assert len(gone) == 2
    w = two_unechoed()
    e = expect(W.EchoMissing, lambda: w.finish(excuse=lambda k: k[2] == b"\x02"))
    assert str(e).endswith("; 1 of them excused, up to 0 forgiven, 1 unaccounted"), str(e)
    w = two_unechoed()
    e = expect(W.EchoMissing, w.finish)
    assert "excused" not in str(e) and str(e).startswith("no own echo "), str(e)
    w = two_unechoed()
    w.suspended = True
    e = expect(W.EchoWatchError, w.finish)
    assert not isinstance(e, W.EchoMissing) and "suspended" in str(e)


# ------------------------------------------------------------------ read_after_send=False and saw

def test_without_read_after_send_send_never_reads():
    bus = LoopBus()
    w = W.EchoWatch(bus, 0.1, clock=Clock(), read_after_send=False)
    w.send(msg())
    assert bus.reads == [] and w.calls == 1 and len(w.pending) == 1 and len(bus.rx) == 1, "the echo left queued"
    bus.refuse = [can.CanOperationError("No buffer space available", error_code=errno.ENOBUFS)]
    expect(W.SendRefused, lambda: w.send(msg(data=b"\x02")))
    down = can.CanOperationError("Network is down", error_code=errno.ENETDOWN)
    bus.refuse = [down]
    assert expect(can.CanOperationError, lambda: w.send(msg(data=b"\x03"))) is down
    assert bus.reads == [] and len(w.pending) == 1, "no read after a refused or failed send either"


def test_saw_matches_own_echoes_only_and_checks_no_bound():
    bus, clk, seen, rxd = LoopBus(ack=False), Clock(t=3.0), [], []
    w = W.EchoWatch(bus, 0.1, on_rx=lambda m, t: rxd.append(m), on_echo=lambda k, ts, te: seen.append(k), clock=clk,
                    read_after_send=False)
    w.send(msg())
    w.send(msg(data=b"\x02"))
    clk.t = 9.0                                     # long past the bound: saw does not raise
    err = E.error_frame(E.CAN_ERR_ACK, bytes(8))
    err.is_rx = False
    assert w.saw(rx()) is False and w.saw(err) is False and rxd == [], "not an echo: False, no on_rx"
    assert w.saw(can.Message(arbitration_id=0x123, data=b"\x01", is_extended_id=False, is_rx=False)) is True
    assert w.saw(can.Message(arbitration_id=0x555, data=b"\x01", is_extended_id=False, is_rx=False)) is True
    assert w.echoed == 1 and w.stray == 1 and seen == [(0x123, False, b"\x01")] and w.echo_times == [9.0]
    assert [e[1][2] for e in w.pending] == [b"\x02"]
    e = expect(W.EchoMissing, w.check)
    assert e.pending == 1 and e.echoed == 1 and bus.reads == [], "the caller checks; nothing read"


def test_finish_without_reading_waits_for_saw_and_keeps_the_bound():
    bus, clk = LoopBus(), Clock(step=0.001)
    later = deque()

    naps = [0]

    def sleep(s):                                   # the caller's reader thread, between finish's checks
        assert s == 0.005
        naps[0] += 1
        if naps[0] > 100000:                        # a finish that never checks (a mutant) fails instead of hanging
            raise RuntimeError("waited for ever")
        if later:
            w.saw(later.popleft())
    w = W.EchoWatch(bus, 0.1, clock=clk, read_after_send=False, sleep=sleep)
    w.send(msg())
    later.append(bus.rx.popleft())
    assert w.finish() == [] and w.echoed == 1 and bus.reads == [], "finish never read"
    w.send(msg(data=b"\x02"))
    bus.rx.clear()
    e = expect(W.EchoMissing, w.finish)
    assert e.pending == 1 and bus.reads == []
    w2 = W.EchoWatch(bus, 0.1, clock=Clock(step=0.001), read_after_send=False, sleep=sleep)
    w2.send(msg(data=b"\x03"))
    assert len(w2.finish(forgive=1)) == 1 and bus.reads == []
    w3 = W.EchoWatch(bus, 0.1, clock=Clock(step=0.001), read_after_send=False, sleep=sleep)
    w3.send(msg(data=b"\x04"))
    assert w3.finish(read=True) == [] and bus.reads, "read=True overrides: finish reads"
    bus.reads.clear()
    w4 = W.EchoWatch(bus, 0.1, clock=Clock(step=0.001), sleep=sleep)
    w4.send(msg(data=b"\x05"))
    bus.ack = False
    w4.send(msg(data=b"\x06"))
    bus.reads.clear()
    expect(W.EchoMissing, lambda: w4.finish(read=False))
    assert bus.reads == [], "read=False overrides the default"


def test_echo_watched_bus_without_read_after_send_reads_only_in_recv():
    bus = LoopBus()
    b = W.EchoWatchedBus(bus, 0.1, clock=Clock(), read_after_send=False)
    bus.rx.append(rx(0x7F4))
    b.send(msg())
    assert bus.reads == [] and b.watch.read_after_send is False and b.watch.echoed == 0
    assert b.recv(0.0).arbitration_id == 0x7F4 and b.watch.echoed == 1 and bus.reads


# ------------------------------------------------------------------ the watched bus and the open

def test_echo_watched_bus_hands_up_only_what_is_not_an_echo():
    bus = LoopBus()
    clk = Clock(t=1.0)
    b = W.EchoWatchedBus(bus, 0.1, clock=clk)
    assert b.inner is bus and b.watch.bound_s == 0.1
    bus.rx.append(rx(0x7F4))
    b.send(msg())
    assert bus.timeouts == [0.05] and b.watch.echoed == 1
    b.send(msg(), timeout=0.2)
    assert bus.timeouts[-1] == 0.2
    got = b.recv(0.0)
    assert got.arbitration_id == 0x7F4 and b.recv(0.0) is None
    bus.ack = False
    b.send(msg(data=b"\x03"))
    bus.rx.append(rx(0x7F6))
    bus.rx.append(rx(0x7F7))
    assert b.recv(0.0).arbitration_id == 0x7F6
    clk.t = 2.0
    expect(W.EchoMissing, lambda: b.recv(0.0))      # with a frame still queued, the bound is checked too
    assert b.timeouts == bus.timeouts, "anything else passes through to the bus"
    b.shutdown()
    assert bus.shut


def test_open_for_echoes_keeps_echoes_drops_error_frames_and_refuses():
    calls = []
    real = W._layer.open_bench
    W._layer.open_bench = lambda role, bitrate=None, **kw: calls.append((role, bitrate, kw)) or "bus"
    try:
        assert W.open_for_echoes("kvaser", 500000, restart_ms=100) == "bus"
        assert calls == [("kvaser", 500000, {"receive_own_messages": True, "ignore_rx_error_frames": True,
                                             "restart_ms": 100})], calls
        W.open_for_echoes("canmain", 500000, mode="socketcan")
        assert calls[-1][2]["mode"] == "socketcan"
        for role, kw in (("pcanfd", {}), ("canmain", {}), ("kvaser", {"mode": "linuxcan"}),
                         ("kvaser", {"receive_own_messages": False}), ("kvaser", {"ignore_rx_error_frames": False})):
            e = expect(L.BenchLayerError, lambda: W.open_for_echoes(role, 500000, **kw))
            assert role in str(e), str(e)
        assert len(calls) == 2, "a refusal touches nothing"
    finally:
        W._layer.open_bench = real


def test_a_sender_and_a_poller_on_two_threads():
    bus = LoopBus(ack=False)
    w = W.EchoWatch(bus, 10.0)
    lock = threading.Lock()

    def send_all():
        for i in range(500):
            w.send(msg(data=bytes([i % 256, i // 256])))
            with lock:
                bus.rx.append(can.Message(arbitration_id=0x123, data=bytes([i % 256, i // 256]), is_extended_id=False,
                                              is_rx=False))
    th = threading.Thread(target=send_all)
    th.start()
    while th.is_alive():
        w.poll()
    th.join()
    w.finish()
    assert w.calls == 500 and w.echoed == 500 and w.stray == 0 and not w.pending, (w.echoed, w.stray)


# ------------------------------------------------------------------ runner and can-fail

MUTANTS = [
    ("echo_watch", "            self.pending.append(entry)              # before the send",
     "            pass              # before the send"),
    ("echo_watch", "        entry = [None, key_of(msg)]\n        with self._lock:\n            self.pending.append(entry)",
     "        entry = [None, key_of(msg)]\n        with self._lock:\n            pass"),
    ("echo_watch", "        entry[0] = self.clock()\n", "        entry[0] = 0.0\n"),
    ("echo_watch", "        with self._lock:\n            self.calls += 1\n        if self.read_after_send:\n            self._read_waiting()",
     "        with self._lock:\n            self.calls += 1"),
    ("echo_watch", "        with self._lock:\n            self.calls += 1\n        if self.read_after_send:",
     "        with self._lock:\n            self.calls += 1\n        if True:"),
    ("echo_watch", "            t = self.clock()\n            if self.read_after_send:", "            t = self.clock()\n            if True:"),
    ("echo_watch", "        if not self.saw(m) and self.on_rx is not None:", "        if self.on_rx is not None:"),
    ("echo_watch", "        if hit is not None and self.on_echo is not None:\n            self.on_echo(k, hit[0], hit[1])\n        return True",
     "        if hit is not None and self.on_echo is not None:\n            self.on_echo(k, hit[0], hit[1])\n        return hit is not None"),
    ("echo_watch", "        if read is None:\n            read = self.read_after_send", "        if read is None:\n            read = True"),
    ("echo_watch", "                if read:\n", "                if True:\n"),
    ("echo_watch", "                    self.sleep(0.005)\n                    self.check()", "                    self.sleep(0.005)"),
    ("echo_watch", "                    self.sleep(0.005)\n", "                    self.sleep(0.0)\n"),
    ("echo_watch", "                               read_after_send=read_after_send)", "                               read_after_send=True)"),
    ("echo_watch", "            t = self.clock()\n            if self.read_after_send:\n                self._read_waiting()\n",
     "            t = self.clock()\n"),
    ("echo_watch", "                    if x is entry:\n                        del self.pending[i]",
     "                    if False:\n                        del self.pending[i]"),
    ("echo_watch", "            if refused(e):\n                raise SendRefused(t, e) from e",
     "            if False:\n                raise SendRefused(t, e) from e"),
    ("echo_watch", "        if _replay.queue_full(x) or getattr(x, \"errno\", None) == errno.ENOBUFS:",
     "        if _replay.queue_full(x):"),
    ("echo_watch", "    for x in (err, getattr(err, \"__cause__\", None), getattr(err, \"__context__\", None)):",
     "    for x in (err,):"),
    ("echo_watch", "        if \"No buffer space\" in str(x) or \"ENOBUFS\" in str(x):", "        if False:"),
    ("echo_watch", "    return (msg.arbitration_id, bool(msg.is_extended_id), bytes(msg.data))",
     "    return (msg.arbitration_id, bytes(msg.data))"),
    ("echo_watch", "    return (msg.arbitration_id, bool(msg.is_extended_id), bytes(msg.data))",
     "    return (msg.arbitration_id, bool(msg.is_extended_id))"),
    ("echo_watch", "        if getattr(m, \"is_rx\", True) or m.is_error_frame:",
     "        if getattr(m, \"is_rx\", True):"),
    ("echo_watch", "        if getattr(m, \"is_rx\", True) or m.is_error_frame:",
     "        if m.is_error_frame:"),
    ("echo_watch", "                    del self.pending[i]\n                    self.echoed += 1",
     "                    self.echoed += 1"),
    ("echo_watch", "            for i, (t_sent, pk) in enumerate(self.pending):",
     "            for i, (t_sent, pk) in reversed(list(enumerate(self.pending))):"),
    ("echo_watch", "            else:\n                self.stray += 1", "            else:\n                pass"),
    ("echo_watch", "                if e[0] is not None and e[0] < t:", "                if e[0] is not None:"),
    ("echo_watch", "        if self.suspended:\n            return", "        if False:\n            return"),
    ("echo_watch", "            age = t - min(ts)", "            age = t - max(ts)"),
    ("echo_watch", "            if age > self.bound_s:", "            if age >= self.bound_s:"),
    ("echo_watch", "        m = self.bus.recv(timeout)\n", "        m = self.bus.recv(0.0)\n"),
    ("echo_watch", "                    if n - k <= forgive:", "                    if n <= forgive:"),
    ("echo_watch", "                    if n - k <= forgive:", "                    if n - k < forgive:"),
    ("echo_watch", "                if forgive or k:\n", "                if False:\n"),
    ("echo_watch", "        if self.suspended:\n            raise EchoWatchError",
     "        if False:\n            raise EchoWatchError"),
    ("echo_watch", "                self.poll(0.005)", "                self.poll(0.0)"),
    ("echo_watch", "        if not self._rx:\n            self.watch.poll(timeout or 0.0)\n        else:\n            self.watch.check()",
     "        if not self._rx:\n            self.watch.poll(timeout or 0.0)"),
    ("echo_watch", "        self.watch.send(msg, timeout=0.05 if timeout is None else timeout)",
     "        self.watch.send(msg)"),
    ("echo_watch", "    if want != \"socketcan\":", "    if want == \"pcan\":"),
    ("echo_watch", "    if given:\n", "    if False:\n"),
    ("echo_watch", "receive_own_messages=True, ignore_rx_error_frames=True, **kw)",
     "receive_own_messages=True, **kw)"),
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
    global W
    real = W
    control = run_all(verbose=False)
    print(f"control: {'PASS' if not control else 'FAIL ' + ', '.join(control)}")
    if control:
        return 1
    survived = 0
    for i, (modname, old, new) in enumerate(MUTANTS, 1):
        W = _load_mutant(modname, old, new)
        try:
            failed = run_all(verbose=False)
        finally:
            W = real
        print(f"mutant {i:2d} {modname}: {'caught by ' + failed[0] if failed else 'SURVIVED'}  ({old.strip()[:60]!r})")
        survived += not failed
    print(f"{len(MUTANTS)} mutants, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    if "--can-fail" in sys.argv:
        sys.exit(can_fail())
    sys.exit(1 if run_all() else 0)
