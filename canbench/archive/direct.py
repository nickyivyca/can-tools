"""The direct reader of the CAN log archive: ``parse_file()`` records built from the Parquet columns, with no temp
file and no text parse of the data-frame lines.

Plan: reverse-it ``tools/plans/canbench-archive.md``, step 8. Needs pyarrow and numpy (imported here only).

**What it gives:** the records ``parse_file()`` on the original log gives, in the same order, float for float, for
every option (``absolute``, ``include_errors``, ``include_events``, ``ids`` / ``clock_ids``, and with ``utc`` each
record's own ``ts_us``). That holds for an archive that passed check B of :func:`canbench.archive.parquet.verify`
(every archive is verified before it is kept): check B proves that its frame rows are the text parser's frames, in
file order. Then:

- **Data-frame rows** become ``CANFrame`` objects from the columns. Their times use the text parser's own float
  expressions on the stored integer time ``t``, which give the same float as the text: TRC ``(t / 1000) / 1000.0``
  (the offset in ms as written is the decimal ``t / 1000``; a float of the same rational is the same float);
  BUSMASTER ``float(s) + ticks * 0.0001``, with the seconds and ticks split from ``t`` as the line writer splits
  them (toward zero), so the parser's ``h * 3600.0 + m * 60.0 + s + ticks * 0.0001`` adds the same exact whole
  seconds.
- **Every other line** (a header line, an event, ``RR``, any other line, a frame line kept verbatim because it
  does not re-format to the same bytes, and the partial last line) is read from its text with the text parser's
  own line code (:class:`_TrcClock` and :class:`_BmClock` follow the parsers' loops step by step), so it takes
  part in the time origin and the BUSMASTER midnight rollover exactly as in the text.
- A TRC body line that changes the parser's state (``;$STARTTIME``, ``;$COLUMNS``, ``;$FILEVERSION``) changes it
  here too, in its place. A change that would make later frame lines parse otherwise fails check B, so no archive
  has one. The BUSMASTER lines that change it (``***DEC***``, ``***START DATE AND TIME``) are refused by the
  converter anywhere in the body.

``ids`` / ``clock_ids`` are Parquet filters: row groups whose ``id`` statistics hold none of the ids are not read.
Memory: one piece of the archive at a time.
"""
from __future__ import annotations

import io
import re

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from ..parsers import busmaster as BM
from ..parsers import peak_trc as PT
from ..parsers.base import CANEvent, CANFrame, id_filter_sets
from . import parquet as A

SLICE_ROWS = 65_536                                   # rows turned into Python objects at a time
_FRAME_COLS = ["ts_us", "chan", "id", "ext", "tx", "dlc"] + [f"d{i}" for i in range(8)] + \
              ["dlen_off", "k", "line", "line_text"]


def _text_lines(raw: bytes):
    """The lines a text parser reads from ``raw`` (UTF-8 with replacement, universal line ends)."""
    return io.StringIO(raw.decode("utf-8", errors="replace"), newline=None)


# ------------------------------------------------------------------ time rules, as the text parsers apply them


class _TrcClock:
    """The state of :meth:`canbench.parsers.peak_trc.PeakTrcParser.parse_file` for a TRC 2.1 file."""

    def __init__(self, absolute, include_events, id_set, clock_set):
        self.absolute, self.include_events = absolute, include_events
        self.id_set, self.clock_set = id_set, clock_set
        self.version, self.columns, self.day_seconds, self.t_origin = "1.0", None, 0.0, None
        self._p = PT.PeakTrcParser()

    def text(self, raw_line: str):
        """The records of one text line, as the parser's loop body gives them (a list)."""
        line = raw_line.strip()
        if not line:
            return []
        if line.startswith(";"):
            m = PT._VERSION_RE.match(line)
            if m:
                self.version = m.group(1)
                return []
            m = PT._STARTTIME_RE.match(line)
            if m:
                self.day_seconds = (float(m.group(1)) % 1.0) * 86400.0
                return []
            m = PT._COLUMNS_RE.match(line)
            if m:
                self.columns = [c.strip() for c in m.group(1).split(",") if c.strip()]
            return []
        if self.version.startswith("1"):
            raise ValueError("a TRC 1.x line in an archive")      # the archive takes TRC 2.1 only
        if self.columns is None:
            self.columns = PT._DEFAULT_COLUMNS.get(self.version, PT._DEFAULT_COLUMNS["2.1"]).split(",")
        # The parser's ids prefilter is not copied: a line it drops is no kept frame below either.
        rec = self._p._parse_v2(line, self.version, self.columns)
        if rec is None:
            return []
        kind, offset_ms, rec = rec
        clocked = True
        if self.id_set is not None:
            if kind != "frame" or rec.arbitration_id not in self.id_set:
                return []
            clocked = rec.arbitration_id in self.clock_set
        ts = self.stamp(offset_ms / 1000.0, clocked)
        if ts is None:
            return []
        if kind == "frame" or (kind == "event" and self.include_events):
            rec.timestamp = ts
            return [rec]
        return []

    def stamp(self, offset: float, clocked: bool):
        if self.absolute:
            return self.day_seconds + offset
        if not clocked:
            return None if self.t_origin is None else offset - self.t_origin
        if self.t_origin is None:
            self.t_origin = offset
        return offset - self.t_origin

    @staticmethod
    def times(t: np.ndarray) -> np.ndarray:
        """The parser's ``offset`` (seconds, float) of each stored offset ``t`` (integer microseconds)."""
        return (t.astype(np.float64) / 1000.0) / 1000.0

    def run(self, off: np.ndarray) -> np.ndarray:
        """``stamp()`` of a run of frames, all clocked (no ``ids``), as one array operation."""
        if self.absolute:
            return self.day_seconds + off
        if self.t_origin is None:
            self.t_origin = float(off[0])
        return off - self.t_origin


class _BmClock:
    """The state of :meth:`canbench.parsers.busmaster.BusmasterParser.parse_file`."""

    def __init__(self, absolute, include_errors, include_events, id_set, clock_set):
        self.absolute, self.include_errors, self.include_events = absolute, include_errors, include_events
        self.id_set, self.clock_set = id_set, clock_set
        self.prefilter = None
        if id_set is not None:
            self.prefilter = re.compile(r"\s0x0*(?:%s)\s" % "|".join("%X" % i for i in sorted(id_set)),
                                        re.IGNORECASE)
        self.hex_mode, self.t_origin, self.prev_rel, self.day_offset, self.session_epoch = True, None, None, 0.0, 0.0

    def text(self, raw_line: str):
        line = raw_line.strip()
        if not line:
            return []
        if BM._HEADER_RE.match(line):
            if BM._HEX_MODE_RE.match(line):
                self.hex_mode = True
            elif BM._DEC_MODE_RE.match(line):
                self.hex_mode = False
            elif self.absolute:
                m_st = BM._START_TIME_RE.match(line)
                if m_st:
                    h, mn, s = (int(x) for x in m_st.group("time").split(":"))
                    self.session_epoch = h * 3600.0 + mn * 60.0 + s
            return []
        clocked = True
        if self.id_set is not None:
            if not self.prefilter.search(line):
                return []
            m = BM._DATA_RE.match(line)
            if not m:
                return []
            arb_kept = int(m.group(4), 16)
            if arb_kept not in self.id_set:
                return []
            is_error = False
            clocked = arb_kept in self.clock_set
        else:
            m = BM._DATA_RE.match(line)
            is_error = False
            if not m:
                m = BM._ERR_RE.match(line)
                if not m:
                    return []
                is_error = True
        ts = self.stamp(BM._parse_timestamp(m.group(1)), clocked)
        if ts is None:
            return []
        if is_error:
            if self.include_events:
                ef = BM._error_frame(m, ts, self.hex_mode)
                return [CANEvent(ts, ef.bus, "ERR", ef.data, ef.is_tx, ef.arbitration_id)]
            if self.include_errors:
                return [BM._error_frame(m, ts, self.hex_mode)]
            return []
        _, direction, channel, arb_id_str, frame_type, dlc_str, data_str = m.groups()
        dlc = int(dlc_str)
        tokens = (data_str or "").split()
        data = bytes(int(b, 16) for b in tokens[:dlc]) if self.hex_mode else bytes(int(b) for b in tokens[:dlc])
        return [CANFrame(timestamp=ts, arbitration_id=int(arb_id_str, 16), data=data, bus=int(channel),
                         is_extended=frame_type.lower() == "x", dlc=dlc, is_tx=direction.upper() == "TX")]

    def stamp(self, rel_time: float, clocked: bool):
        if self.absolute:
            return self.session_epoch + rel_time
        if not clocked:
            if self.t_origin is None:
                return None
            own_day = self.day_offset
            if rel_time < self.prev_rel - BM._ROLLOVER_BACKSTEP:
                own_day += 86400.0
            return rel_time + own_day - self.t_origin
        if self.t_origin is None:
            self.t_origin = rel_time
            self.prev_rel = rel_time
        if rel_time < self.prev_rel - BM._ROLLOVER_BACKSTEP:
            self.day_offset += 86400.0
        self.prev_rel = rel_time
        return rel_time + self.day_offset - self.t_origin

    @staticmethod
    def times(t: np.ndarray) -> np.ndarray:
        """The parser's ``rel_time`` of each stored time ``t`` (0.1 ms ticks): whole seconds and ticks split toward
        zero, as :func:`canbench.archive.lines.bm_time` writes them."""
        s = np.abs(t) // 10000 * np.sign(t)
        return s.astype(np.float64) + (t - s * 10000).astype(np.float64) * 0.0001

    def run(self, rel: np.ndarray) -> np.ndarray:
        """``stamp()`` of a run of frames, all clocked (no ``ids``), as array operations: the rollover test of each
        frame against the one before it, a day added at each step back of more than 12 h."""
        if self.absolute:
            return self.session_epoch + rel
        if self.t_origin is None:
            self.t_origin = self.prev_rel = float(rel[0])
        prev = np.empty_like(rel)
        prev[0] = self.prev_rel
        prev[1:] = rel[:-1]
        steps = np.cumsum(rel < prev - BM._ROLLOVER_BACKSTEP)
        day = self.day_offset + 86400.0 * steps
        self.day_offset = float(day[-1])
        self.prev_rel = float(rel[-1])
        return rel + day - self.t_origin


# ------------------------------------------------------------------ reading


_EVENT_COLS = ["pos", "ts_us", "line_text"]


class LocalSource:
    """An archive pair on disk, as :func:`records` reads it. :class:`canbench.archive.remote.RemoteSource` gives the
    same things from a server, so one copy of the decode code serves both."""

    def __init__(self, path):
        from .reader import segment_of
        self.out_dir, self.name = segment_of(path)
        self.meta = A.read_meta(self.out_dir, self.name)
        fp, self.ep = A.paths(self.out_dir, self.name)
        self.pf = pq.ParquetFile(fp)
        self._pieces = list(A._pieces(self.meta, self.pf))

    def pieces(self) -> list:
        """The piece specs (``line0``, ``n_lines``, ``rows``, ``order``), in file order."""
        return [sp for sp, _g in self._pieces]

    def events(self):
        """Every event row (``pos``, ``ts_us``, ``line_text``) in file order."""
        pf = pq.ParquetFile(self.ep)
        for b in pf.iter_batches(batch_size=SLICE_ROWS, columns=_EVENT_COLS):
            yield from b.to_pylist()

    def events_window(self, k: int) -> pa.Table:
        """The event rows that :func:`records` takes with piece ``k``: ``pos`` not below the end of piece ``k - 1``,
        and below the end of piece ``k`` except for the last piece, which also takes any row after the body (so
        :func:`records` raises for it as on a local read). With no piece, window 0 is every row."""
        ends = [sp["line0"] + sp["n_lines"] for sp, _g in self._pieces]
        if not 0 <= k < max(1, len(ends)):
            raise ValueError(f"piece {k}: the archive has {len(ends)} pieces")
        filt = []
        if k > 0:
            filt.append(("pos", ">=", ends[k - 1]))
        if k < len(ends) - 1:
            filt.append(("pos", "<", ends[k]))
        return pq.read_table(self.ep, columns=_EVENT_COLS, filters=filt or None)

    def frames(self, k: int, ids=None):
        """The frame rows of piece ``k`` (columns ``_FRAME_COLS``), in stored order, or None when the piece has no
        row group to read. ``ids`` (sorted list): only the row groups whose ``id`` statistics can hold one of
        them, and only their rows."""
        groups = self._pieces[k][1]
        if ids is not None:
            groups = _groups_with(self.pf, groups, ids)
        if not groups:
            return None
        t = self.pf.read_row_groups(groups, columns=_FRAME_COLS)
        if ids is not None:
            t = t.filter(pc.is_in(t.column("id"), value_set=pa.array(ids, pa.uint32())))
        return t

    def has_err(self) -> bool:
        """True if the events table has an ``ERR`` row."""
        t = pq.read_table(self.ep, columns=["rtype"], filters=[("rtype", "=", "ERR")])
        return t.num_rows > 0

    def first_record_us(self):
        """The ``ts_us`` of the first timed row in file order (``ArchiveParser.start()``), or None."""
        return A.first_record_us(self.out_dir, self.name, self.meta)


def _groups_with(pf, groups: list, ids: list) -> list:
    """The row groups whose ``id`` statistics can hold one of ``ids``."""
    col = pf.schema_arrow.get_field_index("id")
    out = []
    for g in groups:
        st = pf.metadata.row_group(g).column(col).statistics
        if st is None or not st.has_min_max or any(st.min <= i <= st.max for i in ids):
            out.append(g)
    return out


def _file_order(t: pa.Table, order: str) -> pa.Table:
    return t.sort_by([("ts_us", "ascending"), ("k", "ascending")]) if order == "k" else t.sort_by("line")


_STATE_RES = (PT._VERSION_RE, PT._STARTTIME_RE, PT._COLUMNS_RE)


def _sets_state(e) -> bool:
    """True for a TRC line that changes the parser's state (``;$FILEVERSION``, ``;$STARTTIME``, ``;$COLUMNS``, as
    :meth:`_TrcClock.text` matches them), which the parser reads also with ``ids``. Any other comment line (the
    Android loggers write ``;   Bus 2: ...`` when a second adapter appears) changes nothing."""
    for line in _text_lines(e["line_text"] or b""):
        s = line.strip()
        if s.startswith(";") and any(r.match(s) for r in _STATE_RES):
            return True
    return False


class _Block:
    """One piece's frame rows, already in file order (:func:`_file_order`), as arrays."""

    def __init__(self, t: pa.Table, fmt: str, clock):
        self.n = t.num_rows
        self.ts_us = t.column("ts_us").to_numpy()
        self.t = (A._from_us_array(clock.tb, self.ts_us))
        self.time = clock.times(self.t)
        self.id = t.column("id").to_numpy()
        self.chan = t.column("chan").to_numpy()
        self.ext = t.column("ext").to_numpy(zero_copy_only=False)
        self.tx = t.column("tx").to_numpy(zero_copy_only=False)
        self.dlc = t.column("dlc").to_numpy()
        written = self.dlc.astype(np.int64) + t.column("dlen_off").to_numpy()
        self.length = written if fmt == "trc21" else np.minimum(written, self.dlc)
        d = np.zeros((self.n, 8), dtype=np.uint8)
        for i in range(8):
            d[:, i] = t.column(f"d{i}").fill_null(0).to_numpy()
        self.blob = d.tobytes()
        lt = t.column("line_text")
        self.verbatim = {}
        if lt.null_count < self.n:
            idx = pc.indices_nonzero(pc.is_valid(lt)).to_numpy()
            for i, v in zip(idx.tolist(), lt.take(pa.array(idx)).to_pylist()):
                self.verbatim[i] = v

    def frames(self, a: int, b: int, ts: np.ndarray):
        """The CANFrame objects of rows ``a`` to ``b``, with times ``ts``."""
        blob = self.blob
        data = [blob[8 * i: 8 * i + n] for i, n in zip(range(a, b), self.length[a:b].tolist())]
        return map(CANFrame, ts.tolist(), self.id[a:b].tolist(), data, self.chan[a:b].tolist(),
                   self.ext[a:b].tolist(), self.dlc[a:b].tolist(), self.tx[a:b].tolist())


def source_of(path):
    """``path`` itself if it is a source (it has ``frames``), else a :class:`LocalSource` on it."""
    return path if hasattr(path, "frames") else LocalSource(path)


def records(path, *, absolute: bool = False, include_errors: bool = False, include_events: bool = False,
            ids=None, clock_ids=None, utc: bool = False):
    """The records of ``parse_file()`` on the original log (see the module text). ``path``: either file of an
    archive pair, or a source (:class:`LocalSource`, ``canbench.archive.remote.RemoteSource``). ``utc``: each
    record's time is its row's ``ts_us`` as UTC epoch seconds (the records are those of the relative-time parse)."""
    if utc and absolute:
        raise ValueError("utc and absolute are two meanings of time: ask for one")
    src = source_of(path)
    name, meta = src.name, src.meta
    fmt = meta["format"]
    id_set, clock_set = id_filter_sets(ids, clock_ids)
    if fmt == "trc21":
        clock = _TrcClock(absolute, include_events, id_set, clock_set)
    else:
        clock = _BmClock(absolute, include_errors, include_events, id_set, clock_set)
    clock.tb = meta["time_base"]

    def stamped(recs, ts_us):
        if utc and recs:
            if ts_us is None:
                raise ValueError(f"archive {name}: no ts_us for a record of the partial last line")
            for r in recs:
                r.timestamp = ts_us / 1e6
        return recs

    for line in _text_lines(A._s2b(meta["header"])):
        yield from stamped(clock.text(line), None)

    ids_sorted = None if id_set is None else sorted(id_set)
    evs = src.events()
    ev = next(evs, None)
    for k, sp in enumerate(src.pieces()):
        end = sp["line0"] + sp["n_lines"]
        piece_all = []
        while ev is not None and ev["pos"] < end:
            piece_all.append(ev)
            ev = next(evs, None)
        # With ids, no line but a kept frame reaches the time base; a TRC comment line still sets the parser's state.
        piece_evs = piece_all if id_set is None else [e for e in piece_all if fmt == "trc21" and _sets_state(e)]
        # Without such a line the id filter is pushed to the source (row groups pruned, rows filtered).
        t = src.frames(k, ids_sorted if ids_sorted is not None and not piece_evs else None)
        pos = None
        if t is not None:
            t = _file_order(t, sp["order"])
            if piece_evs:                                  # the line of each frame row, before any id filter
                if sp["order"] == "line":
                    pos = t.column("line").to_numpy(zero_copy_only=False).astype(np.int64)
                else:
                    mask = np.ones(sp["n_lines"], dtype=bool)
                    mask[np.array([e["pos"] for e in piece_all], dtype=np.int64) - sp["line0"]] = False
                    pos = np.nonzero(mask)[0] + sp["line0"]
                    if len(pos) != t.num_rows:
                        raise ValueError(f"piece at line {sp['line0']}: {t.num_rows} frame rows for {len(pos)} "
                                         f"frame lines")
            if ids_sorted is not None:
                keep = pc.is_in(t.column("id"), value_set=pa.array(ids_sorted, pa.uint32()))
                t = t.filter(keep)
                if pos is not None:
                    pos = pos[keep.to_numpy(zero_copy_only=False)]
            blk = _Block(t, fmt, clock)
            del t
        else:
            blk = None
        n = 0 if blk is None else blk.n
        # Cut points: before frame row i, the events at lines before it; at row i, a verbatim frame line.
        cuts = []
        if piece_evs:
            if pos is None:
                pos = np.zeros(0, dtype=np.int64)
            at = np.searchsorted(pos, np.array([e["pos"] for e in piece_evs], dtype=np.int64)).tolist()
            cuts = [(i, 0, e) for i, e in zip(at, piece_evs)]
        if blk is not None:
            cuts += [(i, 1, None) for i in blk.verbatim]
        cuts.sort(key=lambda c: (c[0], c[1]))
        cuts.append((n, 2, None))
        a = 0
        for i, kind, e in cuts:
            while a < i:                                   # the column frames before the cut
                b = min(i, a + SLICE_ROWS)
                yield from _run(clock, blk, a, b, id_set, utc)
                a = b
            if kind == 0:
                yield from stamped(_lines_of(clock, e["line_text"]), e["ts_us"])
            elif kind == 1:
                yield from stamped(_lines_of(clock, blk.verbatim[i]), int(blk.ts_us[i]))
                a = i + 1
        del blk
    if ev is not None:
        raise ValueError(f"event row at line {ev['pos']} is outside the body")
    tail = A._s2b(meta["tail"]) + b"\0" * meta["tail_nuls"]
    if tail:
        for line in _text_lines(tail):
            yield from stamped(clock.text(line), None)


def _lines_of(clock, raw: bytes) -> list:
    out = []
    for line in _text_lines(raw):
        out += clock.text(line)
    return out


def _run(clock, blk: _Block, a: int, b: int, id_set, utc: bool):
    """The frames of column rows ``a`` to ``b``."""
    if id_set is None:
        ts = clock.run(blk.time[a:b])
        if utc:
            ts = blk.ts_us[a:b].astype(np.float64) / 1e6
        return blk.frames(a, b, ts)
    # ids: frame by frame, as the parser stamps a kept frame (a frame outside clock_ids before the origin is dropped)
    keep, ts = [], []
    clocked = clock.clock_set
    for j, (tm, aid) in enumerate(zip(blk.time[a:b].tolist(), blk.id[a:b].tolist())):
        s = clock.stamp(tm, aid in clocked)
        if s is not None:
            keep.append(a + j)
            ts.append(s)
    if not keep:
        return iter(())
    if len(keep) == b - a:
        tsa = blk.ts_us[a:b].astype(np.float64) / 1e6 if utc else np.array(ts, dtype=np.float64)
        return blk.frames(a, b, tsa)
    return _picked(blk, keep, ts, utc)


def _picked(blk: _Block, keep: list, ts: list, utc: bool):
    for i, s in zip(keep, ts):
        n = int(blk.length[i])
        yield CANFrame(int(blk.ts_us[i]) / 1e6 if utc else s, int(blk.id[i]), blk.blob[8 * i: 8 * i + n],
                       int(blk.chan[i]), bool(blk.ext[i]), int(blk.dlc[i]), bool(blk.tx[i]))
