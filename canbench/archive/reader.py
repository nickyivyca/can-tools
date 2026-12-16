"""Reading the CAN log archive through ``canbench.parsers``: ``parse_file()`` on an archive pair, its start, and
the fast path ``load_ids()``.

Plan: reverse-it ``tools/plans/canbench-archive.md``, step 5. This module imports pyarrow only when an archive is
read, so ``canbench.parsers`` can name :class:`ArchiveParser` without it.

``parse_file()`` on an archive yields what ``parse_file()`` on the original log yields, for every option
(``absolute``, ``include_events``, ``include_errors``, ``ids`` / ``clock_ids``, ``mark_inferred_errors``), float for
float. Since step 8 (2026-12-15) it reads the Parquet columns directly (:mod:`canbench.archive.direct`): no temp
file, about 6x the text parse. ``via_text=True`` keeps the rebuild path: it writes the rebuilt text to a temp file,
piece by piece, and runs the original format's parser on it (about half the text parse's speed; the temp file is
deleted as soon as the parse ends, also when the caller stops early or an exception occurs, and for a large archive
it must be on disk, ``tmp_dir`` or ``TMPDIR``, as a tmpfs ``/tmp`` holds it in memory). For a few ids,
:func:`load_ids` returns a pyarrow table (Parquet filters: 40-60 ms for two ids of a 50 MB log).

``utc=True`` (on an archive): each record's time is its row's ``ts_us`` as UTC epoch seconds.
"""
from __future__ import annotations

import shutil
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

from ..parsers.base import BaseParser, CANEvent, CANFrame, CaptureStart

PARQUET_MAGIC = b"PAR1"
TEMP_PREFIX = "canbench-archive-parse-"
_SUFFIXES = (".frames.parquet", ".events.parquet")


def is_archive(path) -> bool:
    try:
        with open(path, "rb") as fh:
            return fh.read(4) == PARQUET_MAGIC
    except OSError:
        return False


def segment_of(path) -> tuple[Path, str]:
    """(folder, segment name) of either file of an archive pair."""
    p = Path(path)
    for suf in _SUFFIXES:
        if p.name.endswith(suf):
            return p.parent, p.name[: -len(suf)]
    raise ValueError(f"{p.name}: a Parquet file that is not one of an archive pair "
                     f"(<name>.frames.parquet / <name>.events.parquet)")


class ArchiveParser(BaseParser):
    """A ``canbench.parsers`` parser for an archive pair. :func:`canbench.parsers.detect_format` returns it for a
    Parquet file (by its magic bytes)."""

    @staticmethod
    def detect(lines: list[str]) -> bool:
        return False                                 # known by its magic bytes, not by text lines

    def start(self, path) -> CaptureStart | None:
        """The instant of the segment's first record (the line ``parse_file()`` makes t=0 when no ``ids`` are
        given), basis ``utc``: ``replay`` places a segment's first record at its start. Reads up to the first
        timed line only."""
        from . import parquet as A
        out_dir, name = segment_of(path)
        walk = A.walk(out_dir, name)
        try:
            ts = next((row["ts_us"] for _p, _k, row in walk if row["ts_us"] is not None), None)
        finally:
            walk.close()
        if ts is None:
            return None
        wall = datetime(1970, 1, 1) + timedelta(microseconds=ts)
        return CaptureStart(ts / 1e6, "utc", wall, None, "archive first record")

    def parse_file(self, path, *, absolute: bool = False, include_errors: bool = False,
                   include_events: bool = False, mark_inferred_errors: bool = False, ids=None, clock_ids=None,
                   utc: bool = False, tmp_dir=None, via_text: bool = False) -> Iterator[CANFrame | CANEvent]:
        """By default the direct reader (:mod:`canbench.archive.direct`): the records from the columns, no temp
        file. ``via_text``: the rebuild path, the text parser on the rebuilt text (the tests compare the two);
        ``tmp_dir`` then holds the rebuilt text while the parse runs (default ``tempfile.gettempdir()``), and for a
        large file it must be on disk, as a tmpfs folder holds it in memory."""
        if utc and absolute:
            raise ValueError("utc and absolute are two meanings of time: ask for one")
        from . import parquet as A
        if not via_text:
            from . import direct as D
            out_dir, name = segment_of(path)
            meta = A.read_meta(out_dir, name)
            yield from _direct(D, path, out_dir, name, meta, absolute=absolute, include_errors=include_errors,
                               include_events=include_events, mark_inferred_errors=mark_inferred_errors,
                               ids=ids, clock_ids=clock_ids, utc=utc)
            return
        yield from self._via_text(path, absolute=absolute, include_errors=include_errors,
                                  include_events=include_events, mark_inferred_errors=mark_inferred_errors, ids=ids,
                                  clock_ids=clock_ids, utc=utc, tmp_dir=tmp_dir)

    def _via_text(self, path, *, absolute, include_errors, include_events, mark_inferred_errors, ids, clock_ids,
                  utc, tmp_dir):
        from . import parquet as A
        from ..parsers import detect_format
        from ..parsers.busmaster import BusmasterParser
        from ..parsers.peak_trc import PeakTrcParser
        out_dir, name = segment_of(path)
        meta = A.read_meta(out_dir, name)
        tmpdir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=tmp_dir))
        try:
            tmp = tmpdir / (name + (".trc" if meta["format"] == "trc21" else ".log"))
            n_split = 0
            with open(tmp, "wb") as fh:
                for chunk in A.iter_rebuild(out_dir, name):
                    fh.write(chunk)
                    n_split += len(chunk.splitlines())
            parser = detect_format(tmp)
            if ids is not None or clock_ids is not None:
                kw = dict(ids=ids, clock_ids=clock_ids)
            else:
                kw = {}
            if isinstance(parser, BusmasterParser):
                records = parser.parse_file(tmp, absolute=absolute, include_errors=include_errors,
                                            include_events=include_events, **kw)
            elif isinstance(parser, PeakTrcParser):
                records = parser.parse_file(tmp, absolute=absolute, include_events=include_events, **kw)
            else:                                    # cannot happen: the archive holds TRC 2.1 or BUSMASTER
                raise ValueError(f"archive {name}: rebuilt text of format {meta['format']} not read")
            marked = None
            if mark_inferred_errors and isinstance(parser, BusmasterParser):
                from ..parsers.inferred_errors import inferred_error_marker
                marked = inferred_error_marker(tmp)
            ts_of = _line_times(out_dir, name, n_split, meta) if utc else None
            for rec in records:
                if marked is not None and isinstance(rec, CANFrame) and not rec.is_error and marked(rec):
                    rec.inferred_error = True
                if ts_of is not None:
                    ts = ts_of(parser.line_no)
                    if ts is None:
                        raise ValueError(f"archive {name}: no ts_us for the record on line {parser.line_no}")
                    rec.timestamp = ts / 1e6
                yield rec
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)


def _direct(D, path, out_dir, name, meta, *, mark_inferred_errors, **opts):
    """The direct reader's records, with ``mark_inferred_errors`` applied as the rebuild path applies it."""
    marked = None
    if mark_inferred_errors and meta["format"] == "busmaster":
        from ..parsers.busmaster import channel_adapters
        from ..parsers.inferred_errors import INFERRED_ERROR_IDS, marker_for
        from . import parquet as A

        def first_pass():
            # The rule reads the error frames and the frames of its ids. Any ERR line ends its pass, so the first
            # error frame stands for all of them; then the frames of its ids.
            if D.has_err(out_dir, name):
                yield CANFrame(0.0, 0, b"", 0, False, 0, is_error=True)
                return
            yield from D.records(path, include_errors=True, ids=INFERRED_ERROR_IDS)
        marked = marker_for(channel_adapters(text=A._s2b(meta["header"]).decode("utf-8", errors="replace")),
                            first_pass)
    recs = D.records(path, **opts)
    if marked is None:
        yield from recs
        return
    for rec in recs:
        if isinstance(rec, CANFrame) and not rec.is_error and marked(rec):
            rec.inferred_error = True
        yield rec


def _line_times(out_dir, name, n_split: int, meta: dict):
    """A function: raw line number in the rebuilt text -> ``ts_us`` (None for a line without one), asked in rising
    line order, as a parse yields its records. It walks the archive alongside the parse, so it holds one piece.
    Refuses a text whose lines a text-mode reader would count differently (``n_split``, the rebuilt text's
    ``splitlines()`` count; a lone CR inside a line), so a record is never given the time of another line."""
    from . import parquet as A
    header_n = len(A._s2b(meta["header"]).splitlines())
    tail = A._s2b(meta["tail"]) + b"\0" * meta["tail_nuls"]
    if n_split != header_n + meta["n_lines"] + (1 if tail else 0):
        raise ValueError(f"archive {name}: its line ends do not count as its lines (a lone CR inside a line), so "
                         f"utc=True cannot map records to lines")
    timed = ((header_n + p, row["ts_us"]) for p, _k, row in A.walk(out_dir, name, meta) if row["ts_us"] is not None)
    cur = [next(timed, None)]

    def ts_of(line_no):
        while cur[0] is not None and cur[0][0] < line_no:
            cur[0] = next(timed, None)
        return cur[0][1] if cur[0] is not None and cur[0][0] == line_no else None
    return ts_of


def load_ids(path, ids, chan=None, t0_us=None, t1_us=None):
    """The frames of ``ids`` (and of channel ``chan``, and with ``t0_us <= ts_us < t1_us``, if given) of an archive
    segment, as a pyarrow Table sorted by ``ts_us``: ``ts_us``, ``chan``, ``id``, ``ext``, ``tx``, ``dlc``,
    ``d0``..``d7``. Read with Parquet filters, so row groups of other ids or times are skipped. The fast path."""
    import pyarrow.parquet as pq
    from . import parquet as A
    out_dir, name = segment_of(path)
    filters = [("id", "in", sorted(int(i) for i in ids))]
    if chan is not None:
        filters.append(("chan", "=", int(chan)))
    if t0_us is not None:
        filters.append(("ts_us", ">=", int(t0_us)))
    if t1_us is not None:
        filters.append(("ts_us", "<", int(t1_us)))
    cols = ["ts_us", "chan", "id", "ext", "tx", "dlc"] + [f"d{i}" for i in range(8)]
    t = pq.read_table(A.paths(out_dir, name)[0], columns=cols, filters=filters)
    return t.sort_by("ts_us")
