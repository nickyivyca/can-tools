"""The reader guard and the screen: a bench reader that dies, or misses frames, says so.

Asked for by the charge-interposer reviewer under the shared-first rule and approved by both ESP reviewers
(2026-11-21; plan: reverse-it ``tools/plans/canbench-shared-bench-helpers.md``). It carries the interposer's
``reader_death`` (guard, screen, the record of the first exception) and gen-inhibit's ``ProcWitness`` (a reader in a
fork child) into canbench, without either project's verdicts: what counts as VOID, and the line that says so, stay
in each project.

* :func:`missed` -- what an error frame says a reader missed frames on: ``"frames lost"`` (:func:`errors.lost_frames`,
  an rx overflow), ``"bus-off"`` or ``"a restart after bus-off"`` (:func:`errors.decode`'s state: the controller was
  off the bus and read nothing meanwhile), else ``None``.
* :func:`screen` -- one read through the classifier: a data frame, and an error frame that
  :func:`bench_layer.bus_error` counts, are kept (returned); an error frame :func:`missed` names raises
  :class:`MissedFrames` (``on_missed="stop"``, the default) or is kept and noted in the record (``"mark"``); any
  other error frame is a state row (error warning, passive, back to active): counted and logged in the record, and
  not returned (``on_state="count"``, the default) or also returned as a row (``"row"``; gen-inhibit reviewer,
  2026-12-02: its witnesses keep these frames as rows, with their stamps; plan reverse-it
  ``tools/plans/reader-guard-state-rows.md``). The record names the mode (``on_state``). Off SocketCAN and ``CanbenchPcanBus`` every error frame counts as a bus error (can-tools' classifier), so
  it is kept.
* :class:`ReaderRecord` -- what a reader recorded: the first exception only (``"Type: text"``, its type's name, host
  and perf time), the first missed-frames reason, the state-row count and the first 256 state rows with their perf
  time, the rows kept. ``as_dict()`` / ``from_dict()`` carry it across a process boundary.
* :func:`guard` -- runs a step until a stop event is set; the first exception is recorded and ends the loop.
  It catches ``Exception`` in a thread (``GuardedReader(catch=BaseException)`` widens it, gen-inhibit reviewer,
  2026-12-02); :class:`ForkedReader`'s child catches ``BaseException`` so its end message is always sent (both
  reviewers, 2026-11-21). A caught exception always ends the loop.
* :func:`read_loop` -- both readers' loop: :func:`screen` over ``bus.recv(read_s)`` until stop, rows to
  ``on_row``; with ``drain`` (the default) it reads on after stop until a read comes back empty, so frames queued at
  stop are read (gen-inhibit reviewer, 2026-11-21: a witness window must reach its end); then ``end_extra(bus)``,
  if given, into ``record.extra``.
* :class:`GuardedReader` -- :func:`read_loop` in a thread, rows to ``on_row(msg)`` or ``.rows_kept``. A thread that
  does not end within ``join(timeout)`` is recorded (:class:`ReaderHung`), not killed. A bus that never goes quiet
  keeps a draining reader reading until then: pass ``drain=False`` to stop at the first read after stop.
* :class:`ForkedReader` -- the same reader in a fork child (POSIX only), gen-inhibit's ``ProcWitness`` shape: rows
  batched to the parent over a one-way pipe, the record shipped at the end. A child that does not end within
  ``join(timeout)`` is killed and recorded (:class:`ReaderHung`); a pipe that closes before the end message is
  recorded (:class:`ReaderLost`). Rows cross as ``(timestamp, arbitration_id, data, is_error_frame,
  is_extended_id, is_rx, channel)`` and are rebuilt as ``can.Message`` in the parent; ``extract(msg)``, run in the
  child, adds a dict whose items are set as attributes of the rebuilt message (a project's per-frame stamps), and
  ``end_extra(bus)``, run in the child after the drain, crosses as ``record.extra`` (gen-inhibit reviewer,
  2026-11-21).

Nothing here opens a bus: the caller opens it (``bench_layer.open_bench``, with ``bus_states="report"`` for a PCAN
so its states come as error frames) and hands it over.
"""
from __future__ import annotations

import multiprocessing
import sys
import threading
import time

import can

from . import bench_layer as _layer
from . import errors as _errors

STATE_LOG_MAX = 256                 # state rows kept with their time (both reviewers, 2026-11-21); all are counted
ON_MISSED = ("stop", "mark")
ON_STATE = ("count", "row")
BATCH_S = 0.05                      # a fork child sends its rows this often (gen-inhibit's ProcWitness)


class ReaderGuardError(Exception):
    """A refused call (an unknown on_missed, a fork where there is none, a reader started twice)."""


class MissedFrames(Exception):
    """A reader read an error frame that says it missed frames (:func:`missed`). ``.why`` is the reason."""

    def __init__(self, why: str, text: str):
        super().__init__(text)
        self.why = why


class ReaderHung(Exception):
    """A reader that did not end within its join timeout (a thread: left running; a fork child: killed)."""


class ReaderLost(Exception):
    """A fork child whose pipe closed before its end message."""


def text_of(exc: BaseException) -> str:
    """``"Type: text"`` of an exception."""
    return f"{type(exc).__name__}: {exc}"


class ReaderRecord:
    """What a reader recorded. ``error`` is None until the first exception, then its ``"Type: text"``; ``exc_type``
    its type's name; ``t`` the host time (``time.time()``, for kernel-log windows) and ``t_perf``
    (``time.perf_counter()``) when it was recorded. Only the first exception is kept. ``missed`` is the first
    missed-frames reason (:func:`missed`), whether the reader stopped on it or marked it. ``states`` counts the state
    rows :func:`screen` saw (in ``on_state="row"`` mode they are in ``rows`` too; ``on_state`` names the mode the
    reader ran in, so a reader of the record knows); ``state_log`` holds the first :data:`STATE_LOG_MAX` as
    ``(t_perf, state)``, ``state`` being :func:`errors.decode`'s (``None`` for a frame that names no state).
    ``rows`` counts the rows :func:`screen` returned; ``extra`` is the value of a reader's ``end_extra(bus)``."""

    FIELDS = ("name", "error", "exc_type", "t", "t_perf", "missed", "states", "state_log", "rows", "extra", "on_state")

    def __init__(self, name: str, on_state: str = "count"):
        self.name = name
        self.on_state = on_state
        self.error = None
        self.exc_type = None
        self.t = None
        self.t_perf = None
        self.missed = None
        self.states = 0
        self.state_log = []
        self.rows = 0
        self.extra = None

    def record(self, exc: BaseException) -> None:
        if self.error is not None:
            return
        self.error = text_of(exc)
        self.exc_type = type(exc).__name__
        self.t = time.time()
        self.t_perf = time.perf_counter()
        if isinstance(exc, MissedFrames):
            self.note_missed(exc.why)

    def note_missed(self, why: str) -> None:
        if self.missed is None:
            self.missed = why

    def note_state(self, state) -> None:
        self.states += 1
        if len(self.state_log) < STATE_LOG_MAX:
            self.state_log.append((time.perf_counter(), state))

    def as_dict(self) -> dict:
        d = {k: getattr(self, k) for k in self.FIELDS}
        d["state_log"] = [list(s) for s in self.state_log]
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "ReaderRecord":
        r = cls(d["name"])
        for k in cls.FIELDS[1:]:
            setattr(r, k, d[k])
        r.state_log = [tuple(s) for s in d["state_log"]]
        return r

    def __repr__(self):
        return f"ReaderRecord({self.name!r}, error={self.error!r}, missed={self.missed!r}, " \
               f"states={self.states}, rows={self.rows})"


def missed(msg) -> str | None:
    """What ``msg`` says a reader missed frames on, or None: ``"frames lost"`` (:func:`errors.lost_frames`: a
    controller report with CAN_ERR_CRTL_RX_OVERFLOW), ``"bus-off"`` or ``"a restart after bus-off"``
    (:func:`errors.decode`'s state ``busoff`` / ``restarted``). The interposer's ``adapter_roles.missed``."""
    if msg is None or not msg.is_error_frame:
        return None
    if _errors.lost_frames(msg):
        return "frames lost"
    state = _errors.decode(msg).state
    if state == "busoff":
        return "bus-off"
    if state == "restarted":
        return "a restart after bus-off"
    return None


def _check(on_missed, on_state):
    if on_missed not in ON_MISSED:
        raise ReaderGuardError(f"on_missed {on_missed!r}: one of {', '.join(ON_MISSED)}")
    if on_state not in ON_STATE:
        raise ReaderGuardError(f"on_state {on_state!r}: one of {', '.join(ON_STATE)}")


def screen(bus, msg, rec: ReaderRecord | None = None, on_missed: str = "stop", on_state: str = "count"):
    """One message read from ``bus`` -> the message to keep as a row, or None (nothing read, or a state row in
    ``on_state="count"`` mode). See the module doc. With ``on_missed="stop"`` a missed-frames row raises
    :class:`MissedFrames`; with ``"mark"`` it is kept and its reason noted in ``rec.missed`` (the first only). A state
    row is counted and logged in ``rec`` in both ``on_state`` modes; ``"row"`` also returns it."""
    _check(on_missed, on_state)
    if msg is None:
        return None
    if msg.is_error_frame:
        why = missed(msg)
        if why is not None:
            if on_missed == "stop":
                note = getattr(msg, "raw_note", "")
                raise MissedFrames(why, f"error frame 0x{msg.arbitration_id:08X} data {bytes(msg.data).hex()} "
                                        f"reports {why}" + (f" ({note})" if note else ""))
            if rec is not None:
                rec.note_missed(why)
        elif not _layer.bus_error(bus, msg):
            if rec is not None:
                rec.note_state(_errors.decode(msg).state)
            if on_state == "count":
                return None
    if rec is not None:
        rec.rows += 1
    return msg


def guard(rec: ReaderRecord, stop, step, catch=Exception) -> None:
    """Run ``step()`` until ``stop`` (an Event) is set. The first exception of ``catch`` it raises is recorded in
    ``rec`` and ends the loop."""
    while not stop.is_set():
        try:
            step()
        except catch as exc:                    # noqa: BLE001  recorded, never a silent short reader
            rec.record(exc)
            return


def read_loop(bus, rec: ReaderRecord, stop, on_row, *, read_s: float = 0.05, on_missed: str = "stop",
              drain: bool = True, end_extra=None, tick=None, catch=Exception, on_state: str = "count",
              halt=None) -> None:
    """The readers' loop: ``screen(bus, bus.recv(read_s), rec, on_missed)`` until ``stop`` is set, each row to
    ``on_row(msg)``; with ``drain``, after stop it reads on with ``recv(0.0)`` until a read comes back empty (frames
    already queued at stop are read, not dropped). The first exception of ``catch`` is recorded and ends the loop.
    Then ``end_extra(bus)``, if given, is run and its value kept in ``rec.extra`` (an exception there is recorded
    too). ``tick()``, if given, runs after every read (the fork child's batching). ``on_state`` goes to
    :func:`screen` and into ``rec.on_state``. ``halt``, an event, if given and set, ends the loop before its next read,
    with no drain (the fork child's sender stopping its reader)."""
    _check(on_missed, on_state)
    rec.on_state = on_state
    try:
        while True:
            if halt is not None and halt.is_set():
                break
            stopping = stop.is_set()
            if stopping and not drain:
                break
            m = bus.recv(0.0 if stopping else read_s)
            if m is None and stopping:
                break
            m = screen(bus, m, rec, on_missed, on_state)
            if m is not None:
                on_row(m)
            if tick is not None:
                tick()
    except catch as exc:                        # noqa: BLE001  recorded, never a silent short reader
        rec.record(exc)
    if end_extra is not None:
        try:
            rec.extra = end_extra(bus)
        except catch as exc:                    # noqa: BLE001
            rec.record(exc)


class GuardedReader:
    """A reader thread over ``bus`` running :func:`read_loop` until :meth:`stop` (and, with ``drain``, the default,
    on to an empty read); each row goes to ``on_row(msg)`` (on the reader thread) or, with none, to ``.rows_kept``.
    ``end_extra(bus)``, if given, runs on the thread at the end and its value is ``record.extra``. A bus that never
    goes quiet keeps a draining reader reading: it ends at the join timeout, recorded as :class:`ReaderHung`.
    ``on_state`` as :func:`screen`'s. ``catch``: what the thread records (``Exception``; ``BaseException`` also
    records a ``SystemExit`` or ``KeyboardInterrupt`` that ends it); a caught exception always ends the reader."""

    def __init__(self, name: str, bus, on_row=None, read_s: float = 0.05, on_missed: str = "stop",
                 drain: bool = True, end_extra=None, on_state: str = "count", catch=Exception):
        _check(on_missed, on_state)
        self.bus, self.read_s, self.on_missed, self.drain, self.end_extra = bus, read_s, on_missed, drain, end_extra
        self.on_state, self.catch = on_state, catch
        self.record = ReaderRecord(name, on_state)
        self.rows_kept = []
        self._on_row = on_row if on_row is not None else self.rows_kept.append
        self._stop = threading.Event()
        self._th = None

    def _run(self):
        read_loop(self.bus, self.record, self._stop, self._on_row, read_s=self.read_s, on_missed=self.on_missed,
                  drain=self.drain, end_extra=self.end_extra, catch=self.catch, on_state=self.on_state)

    def start(self) -> "GuardedReader":
        if self._th is not None:
            raise ReaderGuardError(f"reader {self.record.name!r} already started")
        self._th = threading.Thread(target=self._run, name=f"reader {self.record.name}", daemon=True)
        self._th.start()
        return self

    def stop(self) -> None:
        self._stop.set()

    def is_alive(self) -> bool:
        return self._th is not None and self._th.is_alive()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the thread (call :meth:`stop` first). False, and :class:`ReaderHung` recorded, if it is still
        running after ``timeout`` s: it is left running, not killed."""
        if self._th is None:
            return True
        self._th.join(timeout)
        if self._th.is_alive():
            self.record.record(ReaderHung(f"the {self.record.name} reader thread did not end in {timeout} s"))
            return False
        return True


def row_of(msg, extract=None) -> tuple:
    """The tuple a fork child sends for a row: ``(timestamp, arbitration_id, data, is_error_frame, is_extended_id,
    is_rx, channel)``, plus ``extract(msg)`` (a dict) as an eighth item when ``extract`` is given."""
    row = (msg.timestamp, msg.arbitration_id, bytes(msg.data), bool(msg.is_error_frame), bool(msg.is_extended_id),
           bool(msg.is_rx), msg.channel)
    if extract is None:
        return row
    extra = extract(msg)
    if not isinstance(extra, dict):
        raise ReaderGuardError(f"extract returned {type(extra).__name__}, not a dict of attribute names to values")
    return row + (extra,)


class RowMessage(can.Message):
    """A ``can.Message`` that takes attributes of its own (``can.Message`` has ``__slots__``): a fork child's row
    rebuilt in the parent, with its extract dict's items set on it."""


def message_of(row: tuple) -> can.Message:
    """A row tuple (:func:`row_of`) as a :class:`RowMessage`, each item of an extract dict set as an attribute."""
    ts, aid, data, err, ext, rx, ch = row[:7]
    m = RowMessage(timestamp=ts, arbitration_id=aid, data=data, is_error_frame=err, is_extended_id=ext,
                    is_rx=rx, channel=ch)
    if len(row) > 7:
        for k, v in row[7].items():
            setattr(m, k, v)
    return m


def _child(bus, conn, stop_ev, name, read_s, batch_s, on_missed, drain, extract, end_extra, on_state):
    """In the fork child: :func:`read_loop` over ``bus`` on a reader thread, catching BaseException, each row added to
    a list; the child's main thread sends that list as ``("rows", [row, ...])`` every ``batch_s``, then the rows left
    and ``("end", record dict, {"pending_max": n, "rows_sent": n})``. The reader never touches the pipe, so a send
    that blocks (the parent slow to read) does not stop the reads: the rows wait here, not in the socket buffer.
    Under the lock the sender only swaps the list for an empty one; it pickles and sends outside it. A BaseException
    on the sender (a failed send, a signal) is recorded and halts the reader, with no drain; the end is still sent if
    the pipe takes it."""
    rec = ReaderRecord(name, on_state)
    lock = threading.Lock()
    halt = threading.Event()
    st = {"batch": [], "pending_max": 0, "rows_sent": 0}

    def on_row(m):
        row = row_of(m, extract)
        with lock:
            st["batch"].append(row)
            if len(st["batch"]) > st["pending_max"]:
                st["pending_max"] = len(st["batch"])

    def send_held():
        with lock:
            batch, st["batch"] = st["batch"], []
        if batch:
            conn.send(("rows", batch))
            st["rows_sent"] += len(batch)
    th = threading.Thread(target=read_loop, args=(bus, rec, stop_ev, on_row), name=f"reader {name}", daemon=True,
                          kwargs=dict(read_s=read_s, on_missed=on_missed, drain=drain, end_extra=end_extra,
                                      catch=BaseException, on_state=on_state, halt=halt))
    try:
        th.start()
        while th.is_alive():
            th.join(batch_s)
            send_held()
    except BaseException as exc:                # noqa: BLE001  recorded; the end is still sent
        rec.record(exc)
        halt.set()
        th.join(read_s + 1.0)
    try:
        send_held()
        conn.send(("end", rec.as_dict(), {"pending_max": st["pending_max"], "rows_sent": st["rows_sent"]}))
    finally:
        conn.close()


class ForkedReader:
    """The reader of :class:`GuardedReader`, in a fork child (POSIX only). The parent must not read ``bus`` while it
    runs. Rows reach ``on_row(msg)`` (on the parent's receiving thread) or ``.rows_kept`` as ``can.Message``, a batch
    at a time; ``.record`` is the child's, once its end message is in, plus anything the parent recorded (a killed
    child, a lost pipe). ``.info``: the child's pid, batches received, exit code.
    ``extract(msg)``, if given, runs in the child on each row and returns a small picklable dict; it crosses with the
    row and each item is set as an attribute of the rebuilt message (a project's per-frame stamps, say).
    ``end_extra(bus)``, if given, runs in the child after the drain; its value crosses in the end message as
    ``record.extra`` (a bus's per-open stamp check, say). ``drain`` and ``on_state`` as :class:`GuardedReader`'s
    (state rows cross the pipe as error-frame rows, with ``extract`` run on them).
    The child reads on while the parent is slow to take its rows: they wait in the child's memory, with no cap. So the
    ``join`` timeout must cover the backlog at stop, or the child is killed as :class:`ReaderHung` (rows not lost
    unseen). ``.info`` after the end: ``pending_max``, the most rows the child held at once; ``rows_sent``, the rows
    it sent; ``rows_received``, the rows that reached the parent (equal to ``rows_sent`` when none was lost)."""

    def __init__(self, name: str, bus, on_row=None, read_s: float = 0.05, on_missed: str = "stop",
                 batch_s: float = BATCH_S, drain: bool = True, extract=None, end_extra=None, on_state: str = "count"):
        _check(on_missed, on_state)
        self.name, self.bus, self.read_s, self.on_missed, self.batch_s = name, bus, read_s, on_missed, batch_s
        self.drain, self.extract, self.end_extra, self.on_state = drain, extract, end_extra, on_state
        self.record = ReaderRecord(name, on_state)
        self.rows_kept = []
        self._on_row = on_row if on_row is not None else self.rows_kept.append
        self.info = {"pid": None, "batches": 0, "exitcode": None, "pending_max": None, "rows_sent": None,
                     "rows_received": 0}
        self._proc = self._recv_th = self._conn = self._stop = None
        self._ended = False

    def start(self) -> "ForkedReader":
        if "fork" not in multiprocessing.get_all_start_methods():
            raise ReaderGuardError("ForkedReader needs fork (POSIX); use GuardedReader here")
        if self._proc is not None:
            raise ReaderGuardError(f"reader {self.name!r} already started")
        ctx = multiprocessing.get_context("fork")
        self._stop = ctx.Event()
        parent, child = ctx.Pipe(duplex=False)
        for f in (sys.stdout, sys.stderr):       # the child's exit flushes what it inherited: nothing printed twice
            try:
                f.flush()
            except Exception:                    # noqa: BLE001  a closed or odd stream: nothing to print twice
                pass
        self._proc = ctx.Process(target=_child, args=(self.bus, child, self._stop, self.name, self.read_s,
                                                      self.batch_s, self.on_missed, self.drain, self.extract,
                                                      self.end_extra, self.on_state),
                                 name=f"reader {self.name}", daemon=True)
        self._proc.start()
        child.close()
        self._conn = parent
        self.info["pid"] = self._proc.pid
        self._recv_th = threading.Thread(target=self._receive, name=f"reader {self.name} pipe", daemon=True)
        self._recv_th.start()
        return self

    def _receive(self):
        while True:
            try:
                msg = self._conn.recv()
            except (EOFError, OSError) as e:
                if not self._ended:
                    self.record.record(ReaderLost(f"the {self.name} reader child ended without its end message "
                                                  f"({type(e).__name__})"))
                return
            kind, body = msg[0], msg[1]
            if kind == "rows":
                self.info["batches"] += 1
                self.info["rows_received"] += len(body)
                try:
                    for row in body:
                        self._on_row(message_of(row))
                except Exception as exc:         # noqa: BLE001  a row the parent could not take: recorded, read on
                    self.record.record(exc)
            elif kind == "end":
                child = ReaderRecord.from_dict(body)
                if child.error is None and self.record.error is not None:     # the parent's own, kept
                    for k in ("error", "exc_type", "t", "t_perf"):
                        setattr(child, k, getattr(self.record, k))
                self.record = child
                if len(msg) > 2:
                    self.info.update(msg[2])
                self._ended = True
                return

    def stop(self) -> None:
        if self._stop is not None:
            self._stop.set()

    def is_alive(self) -> bool:
        return self._proc is not None and self._proc.is_alive()

    def join(self, timeout: float | None = None) -> bool:
        """Wait for the child's last rows and its end (call :meth:`stop` first), up to ``timeout`` s in all. A child
        still running then is killed and :class:`ReaderHung` recorded; False if the end message never came."""
        if self._proc is None:
            return True
        t_end = None if timeout is None else time.monotonic() + timeout

        def left():
            return None if t_end is None else max(0.0, t_end - time.monotonic())
        self._recv_th.join(left())
        self._proc.join(left())
        if self._proc.is_alive():                # recorded before the kill, so the pipe's EOF after it is not first
            self.record.record(ReaderHung(f"the {self.name} reader child did not end in {timeout} s: killed"))
            self._proc.kill()
            self._proc.join(1.0)
        self._recv_th.join(1.0)
        self.info["exitcode"] = self._proc.exitcode
        self._conn.close()
        return self._ended
