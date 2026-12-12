"""Loading a capture for replay: format by content, buses by anchors.

``load_for_replay`` turns one or more capture files into the time-ordered list of
``can.Message`` objects ``tools/can_replayer.py`` transmits, and reports what it left
out. Each message's ``channel`` is its output key: the bus name when the buses were
resolved by anchors, else the log's channel number.

Rules (owner ruling 4, reverse-it ``tools/plans/can-replay-readers.md`` step 5):

- **Format by content.** BUSMASTER and PEAK TRC are read by ``canbench.parsers``;
  everything else by ``logio.read_messages`` (python-can by extension, SavvyCAN CSV).
- **``_T`` segments chain** on each segment's capture start (``logio.capture_start``:
  the BUSMASTER header, TRC ``$STARTTIME``, candump's first epoch, the ASC ``date``
  line): a segment's frames keep their spacing relative to its first record, which is
  placed at its start, so a session crossing midnight stays in order. Several files are
  refused when one has no start (nothing to chain it on), or when they mix a ``utc``
  start with a ``local`` one (an app TRC with a PEAK TRC: the offset between them is
  the recording machine's zone, which the files do not give).
- **Buses by anchors.** ``vehicle`` + a bus name resolves every file on its own
  (a logger can renumber a bus between chunks) and keeps the channels named that
  bus. A file whose anchors do not separate raises instead of guessing.
- **A bare channel number is not a bus.** For BUSMASTER and TRC input, a numeric bus
  is refused unless ``raw_channel`` is set. candump channels keep the old behaviour.
- **Never transmitted, always counted:** non-frame records (``CANEvent`` by kind),
  error frames, and frames marked ``inferred_error`` (adapter error reports and
  status frames written as data frames; ``parsers/inferred_errors.py``).
"""
from __future__ import annotations

import errno
import re
import time
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Union

import can

from canbench import logio
from canbench.live.vehicle_configs import (
    VEHICLES, BusResolution, observed_ids_per_channel, resolve_buses,
)
from canbench.parsers import CANEvent, CANFrame, detect_format, parse_file
from canbench.parsers.busmaster import BusmasterParser
from canbench.parsers.peak_trc import PeakTrcParser
from canbench.archive.reader import ArchiveParser

_CHUNK_RE = re.compile(r"^(?P<prefix>.+_T)(?P<n>\d+)$")


class ReplayInputError(ValueError):
    """The input cannot be replayed as asked; the message says why and what to do."""


def assign_adapters(buses, adapters, pins=(), matches=None):
    """Which adapter each replayed bus goes out on: ``{bus: index into adapters}``.

    ``pins`` are ``BUS=ID`` strings (``--adapter``): BUS is a replayed bus as
    the summary names it (``d_can``, ``1``), ID one of the adapter's ids (see
    ``canbench.live.receiver.Adapter``; a bare serial works). ``matches(adapter,
    id)`` defaults to ``receiver.adapter_matches``.

    One adapter and no pins: every bus goes out on it. Two or more adapters:
    every bus must be pinned to exactly one. Detection order follows plug order
    (canN, PCAN_USBBUSn, Kvaser channel numbers, a libusb scan index), so
    taking the first adapter, or pairing buses with adapters by position, would
    be a guess about which wire each adapter is on. Raises ReplayInputError
    naming the adapters and their ids instead.
    """
    if matches is None:
        from canbench.live.receiver import adapter_matches as matches
    listing = "\n".join(f"  {getattr(a, 'desc', a[2])}  ids: "
                         f"{', '.join(getattr(a, 'ids', ())) or 'none'}" for a in adapters)
    names = {str(b).lower(): b for b in buses}
    out = {}
    for pin in pins:
        bus, sep, key = pin.partition("=")
        if not sep or not bus.strip() or not key.strip():
            raise ReplayInputError(f"--adapter {pin!r}: expected BUS=ID, e.g. d_can=serial:HW123456")
        b = names.get(bus.strip().lower())
        if b is None:
            raise ReplayInputError(f"--adapter {pin!r}: no replayed bus {bus.strip()!r}; "
                                   f"buses: {', '.join(str(x) for x in buses)}")
        hit = [i for i, a in enumerate(adapters) if matches(a, key)]
        if not hit:
            from canbench.live.receiver import backend_mismatch
            why = backend_mismatch(adapters, key)
            if not why:
                from canbench.bench_roles import role_mismatch
                why = role_mismatch(key) if key.strip().lower().startswith("role:") else None
            if why:
                raise ReplayInputError(f"--adapter {pin!r}: {why}. Detected:\n{listing}")
        if len(hit) != 1:
            raise ReplayInputError(
                f"--adapter {pin!r}: {'no adapter has' if not hit else f'{len(hit)} adapters have'} "
                f"id {key.strip()!r}. Detected:\n{listing}")
        if b in out and out[b] != hit[0]:
            raise ReplayInputError(f"--adapter: bus {b} pinned twice")
        out[b] = hit[0]
    if out:
        missing = [b for b in buses if b not in out]
        if missing:
            raise ReplayInputError(f"--adapter: pin every replayed bus; not pinned: "
                                   f"{', '.join(str(b) for b in missing)}")
        return out
    if len(adapters) == 1:
        return {b: 0 for b in buses}
    raise ReplayInputError(
        f"{len(adapters)} adapters detected and nothing says which bus goes out on which. "
        f"Pin each bus with --adapter BUS=ID (buses: {', '.join(str(b) for b in buses)}), "
        f"or narrow --brands to one adapter. Detected:\n{listing}")


@dataclass
class ReplayLoad:
    """What ``load_for_replay`` read, kept and left out."""
    messages: List[can.Message]
    files: List[Path]
    fmt: str
    selection: str
    events: Counter = field(default_factory=Counter)          # CANEvent kind -> count
    error_frames: int = 0
    inferred_errors: Counter = field(default_factory=Counter)  # arbitration id -> count
    resolutions: Dict[Path, BusResolution] = field(default_factory=dict)
    # {file: {channel: output key}} for every channel kept
    kept_channels: Dict[Path, Dict[int, Union[int, str]]] = field(default_factory=dict)

    @property
    def keys(self) -> List[Union[int, str]]:
        """Output keys in a stable order (numbers first, then names)."""
        ks = {m.channel for m in self.messages}
        return sorted(ks, key=lambda k: (isinstance(k, str), k))


def session_chunks(path: Union[Path, str]) -> List[Path]:
    """All ``<prefix>_T<n>`` siblings of a chunk, in chunk order (``_M`` numbers are
    separate sessions and are not joined). A file not named ``_T<n>`` is returned alone."""
    path = Path(path)
    m = _CHUNK_RE.match(path.stem)
    if not m:
        return [path]
    prefix = m.group("prefix")
    found = []
    for p in path.parent.glob(f"{Path(prefix).name}*{path.suffix}"):
        mm = _CHUNK_RE.match(p.stem)
        if mm and mm.group("prefix") == prefix:
            found.append((int(mm.group("n")), p))
    return [p for _, p in sorted(found)]


def _is_bus_name(bus) -> bool:
    return bus is not None and not str(bus).isdigit()


def load_for_replay(paths, *, vehicle: Optional[str] = None, bus=None,
                    raw_channel: bool = False) -> ReplayLoad:
    """Read *paths* for replay. *bus* is a bus name (needs *vehicle*) or a channel
    number; see the module docstring for the rules. Raises ``ReplayInputError``."""
    files = [Path(p) for p in paths]
    if not files:
        raise ReplayInputError("no input files")
    for p in files:
        if not p.exists():
            raise ReplayInputError(f"log file not found: {p}")
    if vehicle is not None and vehicle not in VEHICLES:
        raise ReplayInputError(f"unknown vehicle {vehicle!r}; known: {', '.join(sorted(VEHICLES))}")
    if _is_bus_name(bus) and vehicle is None:
        raise ReplayInputError(f"--bus {bus} is a bus name: give --vehicle so it can be found by anchors")

    kinds = set()
    for p in files:
        try:
            kinds.add(type(detect_format(p)))
        except ValueError:
            kinds.add(None)
    if len(kinds) != 1:
        raise ReplayInputError("all input files must be one format")
    kind = kinds.pop()
    own = kind in (BusmasterParser, PeakTrcParser, ArchiveParser)
    starts = {p: logio.capture_start(p) for p in files}
    if len(files) > 1:
        missing = [p.name for p, st in starts.items() if st is None]
        if missing:
            raise ReplayInputError(
                f"cannot chain files whose capture start is unknown: {', '.join(missing)} "
                f"(several files are joined only as _T segments of a format that states its "
                f"start: BUSMASTER, TRC, candump, Vector ASC)")
        bases = sorted({st.basis for st in starts.values()})
        if len(bases) > 1:
            listing = ", ".join(f"{p.name}: {st.basis}" for p, st in starts.items())
            raise ReplayInputError(
                f"cannot chain files that mix utc and local capture starts ({listing}): the "
                f"offset between them is the recording machine's zone, which the files do not give")
    if own and bus is not None and not _is_bus_name(bus) and not raw_channel:
        raise ReplayInputError(
            f"--bus {bus} is a channel number, and in a BUSMASTER/TRC capture that is dongle "
            f"insertion order, not a bus. Use --vehicle <v> --bus <name> to pick the bus by "
            f"anchors, or add --raw-channel to replay channel {bus} as it is.")

    load = ReplayLoad(messages=[], files=files, fmt="", selection="all channels")
    per_file: List[tuple] = []          # (path, [(t, frame-like, channel)])

    if own:
        load.fmt = {BusmasterParser: "busmaster", PeakTrcParser: "trc"}.get(kind, "archive")
        for p in files:
            frames = []
            base = starts[p].seconds if starts[p] else 0.0
            for rec in parse_file(p, include_events=True, mark_inferred_errors=True):
                if isinstance(rec, CANEvent):
                    load.events[rec.kind] += 1
                elif rec.is_error:
                    load.error_frames += 1
                elif rec.inferred_error:
                    load.inferred_errors[rec.arbitration_id] += 1
                else:
                    frames.append(rec)
            per_file.append((p, base, frames))
    else:
        load.fmt = files[0].suffix.lower().lstrip(".") or "unknown"
        for p in files:
            frames = []
            first = None
            for msg in logio.read_messages(p):
                if first is None:
                    first = msg.timestamp
                if msg.is_error_frame:
                    load.error_frames += 1
                    continue
                frames.append(msg)
            if len(files) > 1 and first is not None:
                # One file keeps its timestamps as read; a segment is placed at its start.
                shift = starts[p].seconds - first
                for msg in frames:
                    msg.timestamp += shift
            per_file.append((p, 0.0, frames))

    def chan(fr):
        return fr.bus if isinstance(fr, CANFrame) else logio.channel_bus_id(fr.channel)

    # ---- bus resolution, per file ----
    if vehicle is not None:
        cfg = VEHICLES[vehicle]
        problems = []
        for p, _, frames in per_file:
            if frames and isinstance(frames[0], CANFrame):
                observed = observed_ids_per_channel(frames)
            else:
                observed = {}
                for fr in frames:
                    observed.setdefault(chan(fr), set()).add(fr.arbitration_id)
            res = resolve_buses(cfg, observed)
            load.resolutions[p] = res
            problems += [f"{p.name}: {why}" for why in res.ambiguous]
        if problems:
            raise ReplayInputError(
                "the anchors do not separate, so no channel can be named without guessing: "
                + "; ".join(problems))

    # ---- selection ----
    want_name = _is_bus_name(bus)
    want_num = int(bus) if bus is not None and not want_name else None
    out = []
    for p, base, frames in per_file:
        res = load.resolutions.get(p)
        keep: Dict[int, Union[int, str]] = {}
        for ch in sorted({chan(fr) for fr in frames}):
            name = res.assignments.get(ch) if res else None
            if want_name:
                if name == bus:
                    keep[ch] = name
            elif want_num is not None:
                if ch == want_num:
                    keep[ch] = ch
            else:
                keep[ch] = name if name else ch
        load.kept_channels[p] = keep
        for fr in frames:
            k = keep.get(chan(fr))
            if k is None:
                continue
            if isinstance(fr, CANFrame):
                out.append(can.Message(timestamp=base + fr.timestamp, arbitration_id=fr.arbitration_id,
                                       is_extended_id=fr.is_extended, dlc=fr.dlc, data=fr.data,
                                       channel=k, is_rx=not fr.is_tx))
            else:
                out.append(can.Message(timestamp=fr.timestamp, arbitration_id=fr.arbitration_id,
                                       is_extended_id=fr.is_extended_id, dlc=fr.dlc, data=fr.data,
                                       is_remote_frame=fr.is_remote_frame, channel=k,
                                       is_rx=fr.is_rx))

    if want_name:
        if not out:
            seen = {p.name: dict(r.assignments) for p, r in load.resolutions.items()}
            raise ReplayInputError(f"no channel resolves to bus {bus!r} ({vehicle}); "
                                   f"resolved per file: {seen}")
        load.selection = f"bus {bus} by anchors ({vehicle})"
    elif want_num is not None:
        if not out:
            have = sorted({c for keep in load.kept_channels.values() for c in keep} |
                          {chan(fr) for _, _, frs in per_file for fr in frs})
            raise ReplayInputError(f"channel {want_num} not found; channels present: {have}")
        load.selection = f"raw channel {want_num}" if own else f"log bus {want_num}"
    elif vehicle is not None:
        load.selection = f"all channels, named by anchors ({vehicle})"

    out.sort(key=lambda m: m.timestamp)        # file order is not time order
    load.messages = out
    return load


def parse_window(text: str):
    """``START:END`` (seconds after the log's first frame; END may be left out for the end of
    the log) as ``(start, end)``. Raises ``ReplayInputError``."""
    a, sep, b = str(text).partition(":")
    try:
        start = float(a)
        end = float(b) if b.strip() else float("inf")
    except ValueError:
        start = end = None
    if not sep or start is None or start < 0 or end <= start:
        raise ReplayInputError(f"--window {text}: give START:END in seconds after the log's first "
                               f"frame, 0 <= START < END (END may be left out)")
    return start, end


def window(messages, start: float, end: float):
    """The frames of *messages* (time-ordered, as :func:`load_for_replay` gives them) whose time
    after the first frame is in ``[start, end)``. Raises ``ReplayInputError`` when none is."""
    if not messages:
        return []
    t0 = messages[0].timestamp
    out = [m for m in messages if start <= m.timestamp - t0 < end]
    if not out:
        dur = messages[-1].timestamp - t0
        raise ReplayInputError(f"--window {start:g}:{end:g} holds no frames; the log is {dur:.1f} s long")
    return out


class SendStats:
    """Per-bus send results of a replay, with rate-limited warnings.

    Until 2026-11-13 the replayer logged one warning per failed send and its
    summary counted only the frames it never tried (``Not sent``), so a replay
    whose adapter failed part-way still reported "Replay complete" with nothing
    missing (the Android session's two-bus bench run: 230,922 failed sends,
    10,785 warning lines per 10 s). Now each bus keeps its sent and failed
    counts, the failures by error text, and the log time of its first and last
    failure. The first failure of each kind on a bus is logged with its frame
    number; after that a bus logs one line per ``report_every_s`` while it keeps
    failing, and :meth:`flush` reports what is left at the end.

    ``bus`` is the frame's output key (the log bus name or number).
    """

    def __init__(self, report_every_s: float = 10.0, clock=None, log=None):
        import logging
        import time
        self.report_every_s = report_every_s
        self._clock = clock or time.monotonic
        self._log = log or logging.getLogger("canbench.replay")
        self.sent: Counter = Counter()
        self.failed: Counter = Counter()
        self.kinds: Dict[Union[int, str], Counter] = {}
        self.first_fail: Dict[Union[int, str], float] = {}
        self.last_fail: Dict[Union[int, str], float] = {}
        self._pending: Counter = Counter()        # failures not yet in a log line
        self._reported_at: Dict[Union[int, str], float] = {}
        self._last_text: Dict[Union[int, str], str] = {}
        self.waited: Counter = Counter()          # frames sent after waiting on a full queue
        self.wait_max: Dict[Union[int, str], float] = {}
        self.stalled_at: Dict[Union[int, str], float] = {}   # log time a bus's queue first stayed full past the wait

    def ok(self, bus) -> None:
        self.sent[bus] += 1

    def stalled(self, bus, t_log: float) -> None:
        """Record that ``bus``'s transmit queue stayed full past the whole wait at log time ``t_log``."""
        self.stalled_at.setdefault(bus, t_log)

    def stall_lines(self) -> List[str]:
        """One line per bus whose transmit queue stayed full past the wait: the adapter stopped completing
        transmissions (2026-11-13: a Kvaser on kvaser_usb did this with no kernel message and its link still
        ERROR-ACTIVE, and the summary showed only ENOBUFS counts)."""
        return [f"{bus}: transmit queue stayed full from t={self.stalled_at[bus]:.3f} s in the log: the adapter "
                f"stopped completing transmissions (no ACK on its bus, or the adapter or its USB link stopped); "
                f"check its link state and the kernel log, and reset it before the next run"
                for bus in sorted(self.stalled_at, key=lambda k: (isinstance(k, str), k))]

    def waited_for(self, bus, seconds: float) -> None:
        """Count a frame that went out after ``seconds`` waiting on a full transmit queue."""
        self.waited[bus] += 1
        self.wait_max[bus] = max(self.wait_max.get(bus, 0.0), seconds)

    def fail(self, bus, index: int, total: int, t_log: float, err) -> None:
        """Count a failed send of frame ``index`` (0-based, of ``total``) at log time ``t_log`` s."""
        text = str(err)
        kinds = self.kinds.setdefault(bus, Counter())
        new_kind = text not in kinds
        kinds[text] += 1
        self.failed[bus] += 1
        self.first_fail.setdefault(bus, t_log)
        self.last_fail[bus] = t_log
        self._last_text[bus] = text
        now = self._clock()
        if new_kind:
            self._log.warning(
                "bus %s: send failed at frame %d of %d (t=%.3f s in the log): %s; "
                "further failures on this bus are counted and reported every %g s",
                bus, index + 1, total, t_log, text, self.report_every_s)
            self._reported_at[bus] = now
            return
        self._pending[bus] += 1
        if now - self._reported_at.get(bus, now) >= self.report_every_s:
            self._report(bus, now)

    def _report(self, bus, now) -> None:
        self._log.warning("bus %s: %d more send failures (%d in all, last at t=%.3f s): %s",
                          bus, self._pending[bus], self.failed[bus], self.last_fail[bus],
                          self._last_text[bus])
        self._pending[bus] = 0
        self._reported_at[bus] = now

    def flush(self) -> None:
        """Log the failures not yet reported (call at the end of a pass)."""
        now = self._clock()
        for bus in [b for b, n in self._pending.items() if n]:
            self._report(bus, now)

    @property
    def total_failed(self) -> int:
        return sum(self.failed.values())

    def summary_lines(self) -> List[str]:
        """One line per bus that had a failure, for the replayer's summary."""
        out = []
        for bus in sorted(self.failed, key=lambda k: (isinstance(k, str), k)):
            kinds = "; ".join(f"{n:,} x {t}" for t, n in self.kinds[bus].most_common())
            out.append(f"{bus}: {self.sent[bus]:,} sent, {self.failed[bus]:,} failed "
                       f"(t={self.first_fail[bus]:.3f}-{self.last_fail[bus]:.3f} s in the log): {kinds}")
        return out

    def wait_lines(self) -> List[str]:
        """One line per bus where a frame waited on a full transmit queue (and then went out)."""
        return [f"{bus}: {self.waited[bus]:,} frames waited, longest {self.wait_max[bus] * 1000:.1f} ms"
                for bus in sorted(self.waited, key=lambda k: (isinstance(k, str), k))]


def queue_full(err) -> bool:
    """True for SocketCAN's ENOBUFS ("No buffer space available", python-can error code 105).

    The interface's transmit queue (``txqueuelen``, 10 by default) is full for the moment
    and the frame was not taken; ``select`` does not wait for room, so python-can's own
    send timeout does not help. Other backends' errors are not matched.
    """
    return getattr(err, "error_code", None) == errno.ENOBUFS


def send_waiting(bus, msg, wait_s: float, sleep=None, clock=None) -> float:
    """``bus.send(msg)``, trying again while it raises ENOBUFS, for up to ``wait_s`` seconds.

    Waits 0.5 ms between tries, doubling to 5 ms. Returns the time spent waiting (0.0
    when the first send went out). Any other error is raised at once; ENOBUFS is raised
    when the queue is still full after ``wait_s`` (or at once when ``wait_s`` <= 0).
    """
    import time
    sleep = sleep or time.sleep
    clock = clock or time.monotonic
    start = None
    pause = 0.0005
    while True:
        try:
            bus.send(msg)
            return 0.0 if start is None else clock() - start
        except can.CanError as e:
            if not queue_full(e) or wait_s <= 0:
                raise
            now = clock()
            if start is None:
                start = now
            elif now - start >= wait_s:
                raise
            sleep(pause)
            pause = min(pause * 2, 0.005)


# --------------------------------------------------------------------------- the send pacer
# The charge-interposer reviewer's request under the shared-first rule, approved by both ESP reviewers 2026-11-21
# (reverse-it tools/plans/canbench-shared-bench-helpers.md): the four gen-inhibit replay loops' and the interposer's
# bench_pacer's schedule, without their verdicts.

PACE_WAITS = ("hybrid", "spin", "yield")


@dataclass
class PaceResult:
    """What :func:`pace` did. ``sent`` / ``failed``: sends that returned / raised one of ``catch``.
    ``start_lag_s``: the first frame's lag, ``max_lag_s`` the largest (each from its due time to the call of
    ``send``; None when nothing was sent). ``max_send_s``: the longest time inside ``send``. ``catchup``: frames
    already due when the previous send returned, so sent with no wait. ``elapsed_s``: from ``t0`` to the end.
    ``first_error`` and ``errors`` (the first ``errors_kept``): ``{"index", "offset_s", "t" (host time.time()),
    "error" ("Type: text")}``. ``ended``: ``"end"`` (the schedule ran out), ``"stop"`` (the stop event), ``"until"``
    (the next offset was past ``until_s``) or ``"error"`` (``stop_on_error``).
    ``before_calls`` / ``max_before_s`` and ``fill_calls`` / ``max_fill_s``: how often :func:`pace` called its
    ``before`` and ``fill`` hooks and the longest single call. ``fill_overrun``: frames whose last ``fill`` call
    returned after the frame's due time (the fill made the frame late; its lag is in ``max_lag_s``)."""
    sent: int = 0
    failed: int = 0
    start_lag_s: Optional[float] = None
    max_lag_s: Optional[float] = None
    max_send_s: float = 0.0
    catchup: int = 0
    elapsed_s: float = 0.0
    first_error: Optional[dict] = None
    errors: list = field(default_factory=list)
    ended: str = "end"
    before_calls: int = 0
    max_before_s: float = 0.0
    fill_calls: int = 0
    max_fill_s: float = 0.0
    fill_overrun: int = 0


def _wait_until(due: float, wait: str, spin_s: float, clock, sleep) -> None:
    if wait != "spin":
        left = due - clock()
        if left > spin_s:
            sleep(left - spin_s)
    if wait == "yield":
        while clock() < due:
            sleep(0)                                # releases the GIL to the process's other threads
    else:
        while clock() < due:
            pass


def _fill(i, due, fill, guard_s, wait, spin_s, clock, sleep, res) -> None:
    edge = due - guard_s
    last_ret = None
    while clock() < edge:
        t_in = clock()
        res.fill_calls += 1
        try:
            nxt = fill(i, due)
        finally:
            last_ret = clock()
            res.max_fill_s = max(res.max_fill_s, last_ret - t_in)
        if nxt is None:
            break
        if nxt > last_ret:
            _wait_until(min(nxt, edge), wait, spin_s, clock, sleep)
    if last_ret is not None and last_ret > due:
        res.fill_overrun += 1


def pace(schedule, send, *, t0: Optional[float] = None, wait: str = "hybrid", spin_s: float = 0.002, stop=None,
         until_s: Optional[float] = None, catch=(Exception,), stop_on_error: bool = False, errors_kept: int = 50,
         before=None, fill=None, fill_guard_s: float = 0.0,
         clock=time.perf_counter, sleep=time.sleep) -> PaceResult:
    """Call ``send(item)`` for each ``(offset_s, item)`` of ``schedule`` at ``t0 + offset_s`` (``t0``: the clock when
    called, by default). The schedule is absolute and never reset: a late frame is sent at once and the time lost is
    owed, never moved onto the frames after it.

    ``wait``: ``"hybrid"`` sleeps until ``spin_s`` before the due time, then spins (the gen-inhibit sleep pacers and
    the interposer's); ``"spin"`` only spins (e4); ``"yield"`` is hybrid with ``sleep(0)`` in the spin, releasing the
    GIL, for a pacer sharing its process with a reader thread (gen-inhibit, 2026-11-19: a thread witness beside a
    continuous spin read 1.3-30 % of the frames). Stops at the schedule's end, on ``stop`` (an Event, checked before
    each frame) or before the first frame whose offset is past ``until_s``. Exceptions in ``catch`` are counted and
    kept (:class:`PaceResult`); with ``stop_on_error`` the first ends the run; any other propagates. ``send`` is the
    caller's own (``bus.send``, :func:`send_waiting`, ``EchoWatch.send``): nothing here touches CAN, and no verdict
    is made here.

    Two hooks, both the caller's own and both off by default (gen-inhibit reviewer, 2026-12-02, for its flood loops;
    plan reverse-it ``tools/plans/pace-fill-hook.md``): ``before(i, due)`` is called once before frame ``i``'s wait,
    also for a frame already due (after the ``stop`` / ``until_s`` checks; e4's per-frame poster start).
    ``fill(i, due)`` is called inside the wait, only while ``clock() < due - fill_guard_s``, so never for a frame
    already due; it returns the clock time it next wants to be called, or None for no more calls before this frame,
    and :func:`pace` waits to the earlier of that and ``due - fill_guard_s`` with its own ``wait``. The hooks' time
    counts against the frame (it shows in its lag). ``due`` is on ``clock``. An exception from either hook
    propagates, not counted in ``failed`` or ``errors``.

    Any exception that ends the run (from a hook, or from ``send`` outside ``catch``) carries the result so far as
    ``exc.pace_result``, with ``elapsed_s`` set (charge-interposer reviewer, 2026-12-02)."""
    if wait not in PACE_WAITS:
        raise ValueError(f"pace: wait={wait!r}; one of {', '.join(PACE_WAITS)}")
    start = clock() if t0 is None else t0
    res = PaceResult()
    try:
        _pace(schedule, send, start, wait, spin_s, stop, until_s, catch, stop_on_error, errors_kept, before, fill,
              fill_guard_s, clock, sleep, res)
    except BaseException as e:
        res.elapsed_s = clock() - start
        try:
            e.pace_result = res
        except Exception:                           # noqa: BLE001 -- an exception object that takes no attribute
            pass
        raise
    res.elapsed_s = clock() - start
    return res


def _pace(schedule, send, start, wait, spin_s, stop, until_s, catch, stop_on_error, errors_kept, before, fill,
          fill_guard_s, clock, sleep, res) -> None:
    prev_return = None
    for i, (off, item) in enumerate(schedule):
        if stop is not None and stop.is_set():
            res.ended = "stop"
            break
        if until_s is not None and off > until_s:
            res.ended = "until"
            break
        due = start + off
        if prev_return is not None and prev_return >= due:
            res.catchup += 1
        if before is not None:
            t_in = clock()
            res.before_calls += 1
            try:
                before(i, due)
            finally:
                res.max_before_s = max(res.max_before_s, clock() - t_in)
        if fill is not None:
            _fill(i, due, fill, fill_guard_s, wait, spin_s, clock, sleep, res)
        _wait_until(due, wait, spin_s, clock, sleep)
        t_call = clock()
        lag = t_call - due
        if res.start_lag_s is None:
            res.start_lag_s = lag
        if res.max_lag_s is None or lag > res.max_lag_s:
            res.max_lag_s = lag
        try:
            send(item)
        except catch as e:
            t_ret = clock()
            res.failed += 1
            rec = {"index": i, "offset_s": off, "t": time.time(), "error": f"{type(e).__name__}: {e}"}
            if res.first_error is None:
                res.first_error = rec
            if len(res.errors) < errors_kept:
                res.errors.append(rec)
            if stop_on_error:
                res.max_send_s = max(res.max_send_s, t_ret - t_call)
                res.ended = "error"
                break
        else:
            t_ret = clock()
            res.sent += 1
        res.max_send_s = max(res.max_send_s, t_ret - t_call)
        prev_return = t_ret


def looped(frames, span_s: float):
    """``frames`` (a list of ``(offset_s, item)``) again and again, each pass's offsets ``span_s`` later than the
    last's (gen-inhibit skip_method's and lowid's ``base += span``). Never ends: give :func:`pace` ``until_s`` or
    ``stop``."""
    frames = list(frames)
    if not frames:
        raise ValueError("looped: no frames")
    if not span_s > 0:
        raise ValueError(f"looped: span_s={span_s!r} must be > 0")
    return _looped(frames, span_s)                  # checked when called, not at the first next()


def _looped(frames, span_s):
    base = 0.0
    while True:
        for off, item in frames:
            yield base + off, item
        base += span_s
