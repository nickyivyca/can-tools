"""Own-echo accounting on a SocketCAN bus: a send counts once its own echo is read back (kvaser_usb first).

Asked for by the charge-interposer reviewer under the shared-first rule and approved by both ESP reviewers
(2026-11-21; plan: reverse-it ``tools/plans/canbench-shared-bench-helpers.md``). It is the interposer's
``kvaser_link.EchoWatch`` / ``WatchedBus`` with its stall rule taken out: the bound is the caller's (the interposer
passes its ``STALL_S``), and what a missing echo means stays in each project.

* :class:`EchoWatch` -- ``send(msg)`` notes the send before ``bus.send`` (a reader on another thread may take the
  echo before ``send`` returns) and sets its time once ``send`` returns; every send, refused ones included, is
  followed by a non-blocking read. A send refused with ENOBUFS raises :class:`SendRefused` (not retried, not
  pending: a retry would hide what the caller judges); any other error is raised as it is, not pending.
  ``poll(timeout)`` reads what is waiting: own echoes (``is_rx`` False, not an error frame) are matched in order to
  the pending sends by ``(arbitration_id, is_extended_id, data)``; anything else goes to ``on_rx(msg, t)``; an echo
  matching no send is counted in ``stray``. It raises :class:`EchoMissing` once the oldest pending send is older than
  ``bound_s``, unless ``suspended`` (a window where no ACK is expected; ``rebase(t)`` when the ACK is back, so
  pending ages count from then). ``finish(forgive, excuse)`` reads until every send is echoed.
  ``read_after_send=False`` (the interposer reviewer, 2026-11-23: a driver whose own thread reads the bus): the
  watch never reads; ``send`` does no read after it, the caller's reader hands each frame it reads to ``saw(msg)``
  (True for an own echo, matched), calls ``check()`` for the bound from its own loop, and ``finish`` waits for those
  ``saw`` calls, checking the bound every 5 ms, so a reader still running never loses a frame to it.
* :class:`EchoWatchedBus` -- a bus whose ``send`` goes through an :class:`EchoWatch` and whose ``recv`` returns only
  what is not an own echo; ``.inner`` is the python-can bus (the one :func:`bench_layer.bus_error` classifies on).
* :func:`open_for_echoes` -- :func:`bench_layer.open_bench` with ``receive_own_messages=True`` and
  ``ignore_rx_error_frames=True``: echoes kept, error frames off (with nothing ACKing, error frames come by the
  thousand a second and an echo arriving on a full receive queue is lost: interposer, 2026-11-20). Refused for a
  role whose mode is not SocketCAN.

Both errors subclass :class:`EchoWatchError` and carry ``.t`` (the watch's clock when raised).
"""
from __future__ import annotations

import collections
import errno
import threading
import time

from . import bench_layer as _layer
from . import replay as _replay


class EchoWatchError(Exception):
    """An echo-watch failure, at ``.t`` on the watch's clock."""

    def __init__(self, text: str, t: float):
        super().__init__(text)
        self.t = t


class SendRefused(EchoWatchError):
    """A send refused with ENOBUFS (the interface's transmit queue full). ``.err`` is the send's exception."""

    def __init__(self, t: float, err: BaseException):
        super().__init__(f"send refused with ENOBUFS ({err})", t)
        self.err = err


class EchoMissing(EchoWatchError):
    """The oldest pending send is older than the bound. ``.pending`` and ``.echoed`` are the counts then."""

    def __init__(self, t: float, pending: int, echoed: int, text: str):
        super().__init__(text, t)
        self.pending = pending
        self.echoed = echoed


def refused(err: BaseException) -> bool:
    """Whether a send's exception is ENOBUFS: python-can's error code (:func:`replay.queue_full`), an OSError's
    errno, or the text, on the exception or its cause / context."""
    for x in (err, getattr(err, "__cause__", None), getattr(err, "__context__", None)):
        if x is None:
            continue
        if _replay.queue_full(x) or getattr(x, "errno", None) == errno.ENOBUFS:
            return True
        if "No buffer space" in str(x) or "ENOBUFS" in str(x):
            return True
    return False


def key_of(msg) -> tuple:
    """What an echo is matched on: ``(arbitration_id, is_extended_id, data)``."""
    return (msg.arbitration_id, bool(msg.is_extended_id), bytes(msg.data))


class EchoWatch:
    """Own-echo accounting on ``bus`` (opened with its echoes kept: :func:`open_for_echoes`). See the module doc.
    ``.calls`` counts sends that returned, ``.echoed`` sends whose echo was read, ``.stray`` echoes matching no send;
    ``.pending`` holds ``[t send returned (None until it has), key]`` in send order; ``.echo_times`` the time each echo
    was read. ``on_echo(key, t_sent, t_echo)`` is called for each echo matched. One thread may send while another
    polls or calls :meth:`saw`. ``read_after_send=False``: the watch never reads the bus (see the module doc);
    ``sleep`` is what ``finish`` waits with then."""

    def __init__(self, bus, bound_s: float, on_rx=None, on_echo=None, clock=time.perf_counter,
                 read_after_send: bool = True, sleep=time.sleep):
        self.bus, self.bound_s, self.on_rx, self.on_echo, self.clock = bus, bound_s, on_rx, on_echo, clock
        self.read_after_send, self.sleep = read_after_send, sleep
        self.pending = collections.deque()
        self.calls = self.echoed = self.stray = 0
        self.echo_times = []
        self.suspended = False
        self._lock = threading.Lock()

    def send(self, msg, timeout: float = 0.05) -> None:
        entry = [None, key_of(msg)]
        with self._lock:
            self.pending.append(entry)              # before the send: a reader may take the echo before it returns
        try:
            self.bus.send(msg, timeout=timeout)
        except Exception as e:
            with self._lock:
                for i, x in enumerate(self.pending):
                    if x is entry:
                        del self.pending[i]
                        break
            t = self.clock()
            if self.read_after_send:
                self._read_waiting()
            if refused(e):
                raise SendRefused(t, e) from e
            raise
        entry[0] = self.clock()
        with self._lock:
            self.calls += 1
        if self.read_after_send:
            self._read_waiting()

    def _read_waiting(self) -> None:
        m = self.bus.recv(0.0)
        while m is not None:
            self._take(m)
            m = self.bus.recv(0.0)

    def _take(self, m) -> None:
        if not self.saw(m) and self.on_rx is not None:
            self.on_rx(m, self.clock())

    def saw(self, m) -> bool:
        """A frame the caller's own reader read: True for an own echo (``is_rx`` False, not an error frame), matched
        to the oldest pending send with its key or counted stray, ``on_echo`` called; False for anything else. Calls
        no ``on_rx`` and checks no bound (the caller calls :meth:`check`)."""
        if getattr(m, "is_rx", True) or m.is_error_frame:
            return False
        k = key_of(m)
        hit = None
        with self._lock:
            for i, (t_sent, pk) in enumerate(self.pending):
                if pk == k:
                    del self.pending[i]
                    self.echoed += 1
                    hit = (t_sent, self.clock())
                    self.echo_times.append(hit[1])
                    break
            else:
                self.stray += 1
        if hit is not None and self.on_echo is not None:
            self.on_echo(k, hit[0], hit[1])
        return True

    def rebase(self, t: float) -> None:
        """The ACK is back at ``t``: every pending send's age counts from ``t`` at the earliest."""
        with self._lock:
            for e in self.pending:
                if e[0] is not None and e[0] < t:
                    e[0] = t

    def check(self) -> None:
        """:class:`EchoMissing` if the oldest pending send is older than the bound (not while ``suspended``)."""
        if self.suspended:
            return
        with self._lock:
            ts = [e[0] for e in self.pending if e[0] is not None]
            n_pending, n_echoed = len(self.pending), self.echoed
        if ts:
            t = self.clock()
            age = t - min(ts)
            if age > self.bound_s:
                raise EchoMissing(t, n_pending, n_echoed,
                                  f"no own echo {age * 1000.0:.0f} ms after send returned (bound "
                                  f"{self.bound_s * 1000.0:.0f} ms; {n_pending} sends unechoed, {n_echoed} echoed)")

    def poll(self, timeout: float = 0.0) -> None:
        """Read what is waiting (the first read waits up to ``timeout``), then :meth:`check`."""
        m = self.bus.recv(timeout)
        while m is not None:
            self._take(m)
            m = self.bus.recv(0.0)
        self.check()

    def finish(self, forgive: int = 0, excuse=None, read: bool | None = None) -> list:
        """Read until every send is echoed. Once the bound passes, the sends ``excuse(key)`` names, however many,
        and up to ``forgive`` others leave pending and are returned (``[t_sent, key]`` each); more of the others than
        that is :class:`EchoMissing`, its text saying how many were excused and forgiven. An excused send that does
        echo is counted echoed. Refused while ``suspended`` (the bound is not checked, so it could wait for ever).
        ``read`` (default: the constructor's ``read_after_send``): False never reads; it waits for the caller's
        :meth:`saw` calls, checking the bound every 5 ms."""
        if self.suspended:
            raise EchoWatchError("finish() while suspended: rebase() and clear suspended first", self.clock())
        if read is None:
            read = self.read_after_send
        while self.pending:
            try:
                if read:
                    self.poll(0.005)
                else:
                    self.sleep(0.005)
                    self.check()
            except EchoMissing as e:
                with self._lock:
                    n = len(self.pending)
                    k = sum(1 for x in self.pending if excuse is not None and excuse(x[1]))
                    if n - k <= forgive:
                        gone = list(self.pending)
                        self.pending.clear()
                        return gone
                if forgive or k:
                    raise EchoMissing(e.t, e.pending, e.echoed,
                                      f"{e}; {k} of them excused, up to {forgive} forgiven, "
                                      f"{n - k - forgive} unaccounted") from e
                raise
        return []


class EchoWatchedBus:
    """``bus`` (opened with its echoes kept) behind an :class:`EchoWatch`, for a sender that treats it as a plain
    python-can bus: ``send`` goes through the watch, ``recv`` returns only what is not an own echo (it may return
    None before ``timeout`` when only echoes arrived), and either raises :class:`EchoMissing` once the bound passes.
    ``.inner`` is the python-can bus, ``.watch`` the watch. ``read_after_send=False``: ``send`` does no read, so a
    reader thread calling ``recv`` does all the reading."""

    def __init__(self, bus, bound_s: float, clock=time.perf_counter, read_after_send: bool = True):
        self.bus = self.inner = bus
        self._rx = collections.deque()
        self.watch = EchoWatch(bus, bound_s, on_rx=lambda m, t: self._rx.append(m), clock=clock,
                               read_after_send=read_after_send)

    def send(self, msg, timeout: float | None = None) -> None:
        self.watch.send(msg, timeout=0.05 if timeout is None else timeout)

    def recv(self, timeout: float | None = None):
        if not self._rx:
            self.watch.poll(timeout or 0.0)
        else:
            self.watch.check()
        return self._rx.popleft() if self._rx else None

    def shutdown(self) -> None:
        self.bus.shutdown()

    def __getattr__(self, name):
        return getattr(self.bus, name)


def open_for_echoes(role: str, bitrate: int | None = None, **kw):
    """:func:`bench_layer.open_bench` with ``receive_own_messages=True`` and ``ignore_rx_error_frames=True``. A role
    whose mode (``mode=`` or ``bench_layer.DEFAULT_MODES``) is not ``socketcan`` is refused before anything is
    touched, as are those two keywords."""
    given = [k for k in ("receive_own_messages", "ignore_rx_error_frames") if k in kw]
    if given:
        raise _layer.BenchLayerError(f"open_for_echoes({role!r}): {', '.join(given)} is set here, not by the caller")
    want = kw.get("mode") or _layer.DEFAULT_MODES.get(role)
    if want != "socketcan":
        raise _layer.BenchLayerError(f"open_for_echoes({role!r}): own echoes are read on SocketCAN; the role's mode "
                                     f"is {want!r} (pass mode='socketcan' for a role that has it)")
    return _layer.open_bench(role, bitrate, receive_own_messages=True, ignore_rx_error_frames=True, **kw)
