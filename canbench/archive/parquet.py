"""Parquet segment files of the CAN log archive: convert, rebuild, verify, and the records in file order.

Needs pyarrow (imported here only; the rest of canbench does not). Plan: reverse-it
``tools/plans/canbench-archive.md``, steps 4 and 7; the archive rules: reverse-it
``tools/plans/canbus-pipeline-v2.md`` section 4.4.

One log file (a segment) becomes two files: ``<name>.frames.parquet`` and ``<name>.events.parquet``.

- **frames**: ``ts_us`` (absolute UTC epoch microseconds), ``chan`` (the channel as written), ``id``, ``ext``,
  ``tx``, ``dlc``, ``d0``..``d7``, and for the rebuild: ``dlen_off`` (data bytes written minus DLC, almost always
  0), ``n_off`` (TRC record number minus line position), the order columns ``k`` and ``line`` (one of them null in
  each piece, below), and ``line_text`` (null except for a line that does not re-format to the same bytes).
- **events**: every body line that is not a data frame: ``pos``, ``n``, ``ts_us``, ``chan``, ``rtype`` (``ER``,
  ``ST``, ``EC``, ``EV``, ``ERR``, ``RR``, or ``LINE`` for any other line), ``dir``, ``id`` (the BUSMASTER
  error-class mask), ``data``, ``text`` (``EV`` text), ``line_text`` (the line verbatim). In file order.
- **metadata** (the frames file's key-value metadata, key ``canbench.archive``, JSON; read it with
  :func:`read_meta`): the schema version, format, writer style, header, tail and NUL count, body line count, the
  pieces, the time base, the bus map, and the source's size and SHA-256. Bytes are stored as latin-1 text, one
  character per byte.

**Pieces (schema version 2).** The file is read as a stream and written in pieces: a piece is a run of up to
``piece_rows`` consecutive body lines (default 4,194,304). Each piece's frames are sorted by ``chan``, ``id``,
``ts_us``, then its order column, and written as row groups of up to 1,048,576 rows. A piece whose frame times
never step back in file order stores ``k`` (the rank among equal times) and a null ``line``; any other piece stores
``line`` and a null ``k``. So memory does not grow with the file, and a file of up to ``piece_rows`` body lines is
laid out as in version 1 (one sort over the whole file). Version 1 files (no pieces, one order column) still read.

Time: ``ts_us`` is an anchor plus each record's offset, so the inverse is exact. TRC: ``$STARTTIME`` as an instant
(a ``local`` start, from PEAK's software, needs ``tz``) plus the record's offset; ``start_us`` replaces
``$STARTTIME`` (a clock correction, kept beside the start as written). BUSMASTER: ``first_us`` (the instant of the
first record, frame or ``ERR``, which the caller takes from session classification, reverse-it
``canre.utils.timebase.TimebaseIndex``) plus the record's offset from that record. BUSMASTER hours do not wrap at
midnight, so no day wrap is needed.

Temp files: :func:`verify` writes small temp files in ``tmp_dir`` (default ``tempfile.gettempdir()``) to parse a
partial last line alone. ``parse_file()`` on an archive writes none since step 8 (the direct reader); with
``via_text=True`` it writes the whole rebuilt text there, so for a large file ``tmp_dir`` must then be on disk: a
tmpfs ``/tmp`` holds it in memory.
"""
from __future__ import annotations

import dataclasses
import gzip
import hashlib
import json
import os
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq

from . import lines as L

SCHEMA_VERSION = 2
META_KEY = b"canbench.archive"
WRITER_KW = dict(compression="zstd", compression_level=9, use_dictionary=False)
RG_ROWS = 1_048_576
PIECE_ROWS = 4 * RG_ROWS
BATCH_LINES = 100_000                               # lines held as Python objects at a time
SLICE_ROWS = 65_536                                 # rows turned into Python objects at a time on read
_DELTA = ("ts_us", "n_off", "k", "line")
_BM_UNIT_US = 100                                   # a BUSMASTER tick is 0.1 ms
_BM_SESSION_START = re.compile(rb"^\*\*\*START DATE AND TIME", re.IGNORECASE)
PARITY_OPTIONS = ({}, {"absolute": True, "include_events": True})

EVENTS_SCHEMA = pa.schema([("pos", pa.uint32()), ("n", pa.int64()), ("ts_us", pa.int64()), ("chan", pa.uint8()),
                           ("rtype", pa.string()), ("dir", pa.string()), ("id", pa.uint32()), ("data", pa.binary()),
                           ("text", pa.string()), ("line_text", pa.binary())])


def _frames_schema(fmt: str):
    f = [("ts_us", pa.int64()), ("chan", pa.uint8()), ("id", pa.uint32()), ("ext", pa.bool_()), ("tx", pa.bool_()),
         ("dlc", pa.uint8())] + [(f"d{i}", pa.uint8()) for i in range(8)] + [("dlen_off", pa.int8())]
    if fmt == "trc21":
        f.append(("n_off", pa.int32()))
    return pa.schema(f + [("k", pa.uint32()), ("line", pa.uint32()), ("line_text", pa.binary())])


def _b2s(b: bytes | None):
    return None if b is None else b.decode("latin-1")


def _s2b(s: str | None):
    return None if s is None else s.encode("latin-1")


def read_source(src) -> tuple[bytes, bytes]:
    """(the file's bytes as given, the log text): gzip, known by its magic bytes, is decompressed. Whole-file;
    the archive itself reads through :func:`open_text`."""
    raw = Path(src).read_bytes()
    return raw, (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)


@contextmanager
def open_text(src):
    """(binary file object of the log text, is_gzip): gzip, known by its magic bytes, is read through gzip."""
    with open(src, "rb") as raw:
        gz = raw.read(2) == b"\x1f\x8b"
        raw.seek(0)
        if gz:
            with gzip.GzipFile(fileobj=raw) as g:
                yield g, True
        else:
            yield raw, False


def _file_sha256(path, block: int = L.BLOCK) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while d := fh.read(block):
            h.update(d)
    return h.hexdigest()


def text_sha256(src, block: int = L.BLOCK) -> str:
    """The SHA-256 of the log text (gzip decompressed), read as a stream."""
    h = hashlib.sha256()
    with open_text(src) as (fh, _gz):
        while d := fh.read(block):
            h.update(d)
    return h.hexdigest()


def paths(out_dir, name) -> tuple[Path, Path]:
    d = Path(out_dir)
    return d / f"{name}.frames.parquet", d / f"{name}.events.parquet"


# ------------------------------------------------------------------ time base


def _time_base(fmt: str, src, start_us, start_reason, first_us, tz) -> dict:
    if fmt == "trc21":
        from ..parsers.peak_trc import trc_start
        st = trc_start(src)
        written = None
        if st is not None:
            written = {"basis": st.basis, "wall": st.wall.isoformat(), "zone": st.zone, "us": None}
            if st.basis == "utc" or tz is not None:
                written["us"] = st.instant_ns(tz) // 1000
        if start_us is None:
            if written is None or written["us"] is None:
                raise L.ArchiveError("time_base", "a TRC $STARTTIME that is missing, or local with no tz given")
            base = written["us"]
        else:
            base = int(start_us)
        return {"kind": "trc_start", "base_us": base, "start_written": written,
                "start_corrected_us": None if start_us is None else int(start_us), "start_reason": start_reason}
    if first_us is None:
        raise L.ArchiveError("time_base", "a BUSMASTER file needs first_us, the instant of its first record")
    from ..parsers.busmaster import header_start
    hs = header_start_text(src, header_start)
    return {"kind": "first_record", "first_us": int(first_us), "t_first": None, "unit_us": _BM_UNIT_US,
            "start_written": hs, "start_corrected_us": None, "start_reason": start_reason}


def header_start_text(src, header_start):
    try:
        st = header_start(src)
    except (OSError, ValueError):
        return None
    return None if st is None else {"basis": st.basis, "wall": st.wall.isoformat(), "zone": st.zone, "us": None}


def _bm_first_t(seg: L.Segment):
    """The time of the first record of a batch in file order, a frame or an ERR line (parse_file's origin), or None
    if the batch has none."""
    best = None
    if seg.n_frames:
        best = (seg.frames["line"][0], seg.frames["t"][0])
    for ev in seg.events:
        if ev["rtype"] == "ERR":
            if best is None or ev["pos"] < best[0]:
                best = (ev["pos"], ev["t"])
            break
    return None if best is None else best[1]


def _to_us(tb: dict, t: int) -> int:
    if tb["kind"] == "trc_start":
        return tb["base_us"] + t
    return tb["first_us"] + (t - tb["t_first"]) * tb["unit_us"]


def _from_us(tb: dict, ts: int) -> int:
    if tb["kind"] == "trc_start":
        return ts - tb["base_us"]
    q, r = divmod(ts - tb["first_us"], tb["unit_us"])
    if r:
        raise ValueError(f"ts_us {ts} is not on the BUSMASTER tick grid of this segment")
    return q + tb["t_first"]


def _from_us_array(tb: dict, ts):
    """:func:`_from_us` of a numpy int64 array."""
    if tb["kind"] == "trc_start":
        return ts - tb["base_us"]
    q, r = divmod(ts - tb["first_us"], tb["unit_us"])
    if r.any():
        raise ValueError("a ts_us that is not on the BUSMASTER tick grid of this segment")
    return q + tb["t_first"]


# ------------------------------------------------------------------ convert


def _rr_fields(text: bytes):
    toks = text.split()
    if len(toks) >= 4 and toks[0].isdigit() and toks[2] == b"RR":
        us = L._trc_us(toks[1])
        if us is not None:
            return int(toks[0]), us, (int(toks[3]) if toks[3].isdigit() else None)
    return None


class _Piece:
    """The frames of one piece, collected batch by batch as Arrow tables."""

    def __init__(self, fmt: str, line0: int):
        self.fmt, self.line0, self.n_lines = fmt, line0, 0
        self.tables, self.ordered, self.prev, self.pk = [], True, None, 0
        self.ts_min = self.ts_max = None

    def add(self, seg: L.Segment, tb: dict, schema) -> None:
        self.n_lines += seg.n_lines
        f, n = seg.frames, seg.n_frames
        if not n:
            return
        ts = [_to_us(tb, t) for t in f["t"]]
        k = [0] * n
        prev, pk, ordered = self.prev, self.pk, self.ordered
        for j, x in enumerate(ts):
            if x == prev:
                pk += 1
            else:
                if prev is not None and x < prev:
                    ordered = False
                pk = 0
            k[j] = pk
            prev = x
        self.prev, self.pk, self.ordered = prev, pk, ordered
        lo, hi = min(ts), max(ts)
        self.ts_min = lo if self.ts_min is None else min(self.ts_min, lo)
        self.ts_max = hi if self.ts_max is None else max(self.ts_max, hi)
        cols = {"ts_us": pa.array(ts, pa.int64()), "chan": pa.array(f["chan"], pa.uint8()),
                "id": pa.array(f["id"], pa.uint32()), "ext": pa.array(f["ext"], pa.bool_()),
                "tx": pa.array(f["tx"], pa.bool_()), "dlc": pa.array(f["dlc"], pa.uint8())}
        padded = [d + bytes(8 - len(d)) for d in f["data"]]
        for i in range(8):
            cols[f"d{i}"] = pa.array([d[i] for d in padded], pa.uint8())
        cols["dlen_off"] = pa.array([len(d) - c for d, c in zip(f["data"], f["dlc"])], pa.int8())
        if self.fmt == "trc21":
            cols["n_off"] = pa.array([nn - ln for nn, ln in zip(f["n"], f["line"])], pa.int32())
        cols["k"] = pa.array(k, pa.uint32())
        cols["line"] = pa.array(f["line"], pa.uint32())
        ov = seg.overrides
        cols["line_text"] = (pa.array([ov.get(ln) for ln in f["line"]], pa.binary()) if ov
                             else pa.nulls(n, pa.binary()))
        self.tables.append(pa.table(cols, schema=schema))

    def table(self, schema):
        """(the piece's frames sorted, its order mode)."""
        order = "k" if self.ordered else "line"
        if not self.tables:
            return schema.empty_table(), order
        t = pa.concat_tables(self.tables)
        self.tables = []
        other = "line" if self.ordered else "k"
        t = t.set_column(t.schema.get_field_index(other), schema.field(other), pa.nulls(t.num_rows, pa.uint32()))
        t = t.sort_by([("chan", "ascending"), ("id", "ascending"), ("ts_us", "ascending"), (order, "ascending")])
        return t, order


def _event_rows(seg: L.Segment, tb: dict) -> list:
    rows = []
    for ev in seg.events:
        rows.append(dict(pos=ev["pos"], n=ev["n"], ts_us=_to_us(tb, ev["t"]), chan=ev["chan"], rtype=ev["rtype"],
                         dir=ev["dir"], id=ev["id"], data=ev["data"], text=ev["text"], line_text=ev["line_text"]))
    for pos, text in seg.residue:
        rr = _rr_fields(text) if seg.fmt == "trc21" else None
        rows.append(dict(pos=pos, n=rr[0] if rr else None, ts_us=_to_us(tb, rr[1]) if rr else None,
                         chan=rr[2] if rr else None, rtype="RR" if rr else "LINE", dir=None, id=None, data=None,
                         text=None, line_text=text))
    rows.sort(key=lambda r: r["pos"])
    return rows


def convert(src, out_dir, name, *, start_us=None, start_reason=None, first_us=None, tz=None, bus_map=None,
            piece_rows: int = PIECE_ROWS, batch_lines: int = BATCH_LINES, block: int = L.BLOCK,
            tmp_dir=None) -> dict:
    """Write ``<name>.frames.parquet`` and ``<name>.events.parquet`` in ``out_dir`` from the log ``src`` (plain or
    gzip) and return the catalog summary. Reads ``src`` as a stream, in pieces of ``piece_rows`` body lines, so
    memory does not grow with the file. Both files are written as ``*.part`` and renamed when complete; on any
    error they are removed. Raises :class:`canbench.archive.lines.ArchiveError` (with ``code``) for a file the
    archive does not take, or with no time base (``time_base``). ``tmp_dir`` holds the one small temp file of the
    tail check."""
    fp, ep = paths(out_dir, name)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    fpart, epart = fp.with_name(fp.name + ".part"), ep.with_name(ep.name + ".part")
    writers = []
    try:
        with open_text(src) as (fh, gz):
            st = L.Stream(fh, block=block)
            fmt = st.fmt
            tb = _time_base(fmt, src, start_us, start_reason, first_us, tz)
            schema = _frames_schema(fmt)
            fw = pq.ParquetWriter(fpart, schema, column_encoding={c: "DELTA_BINARY_PACKED" for c in _DELTA
                                                                  if c in schema.names}, **WRITER_KW)
            writers.append(fw)
            ew = pq.ParquetWriter(epart, EVENTS_SCHEMA.with_metadata(
                {META_KEY: json.dumps({"schema": SCHEMA_VERSION}).encode()}),
                column_encoding={"pos": "DELTA_BINARY_PACKED"}, **WRITER_KW)
            writers.append(ew)
            pieces, ev_buf, ev_n = [], [], 0
            n_frames = n_events = n_over = n_res = 0
            lo = hi = None
            done = False
            while not done:
                piece = _Piece(fmt, st.line)
                while piece.n_lines < piece_rows:
                    seg = st.next_batch(min(batch_lines, piece_rows - piece.n_lines))
                    if seg is None:
                        done = True
                        break
                    if fmt == "busmaster":
                        for pos, line in seg.residue:
                            if _BM_SESSION_START.match(line.strip()):
                                raise L.ArchiveError("busmaster_sessions", f"body line {pos}: {line[:60]!r}")
                        if tb["t_first"] is None:
                            tb["t_first"] = _bm_first_t(seg)
                    piece.add(seg, tb, schema)
                    n_over += len(seg.overrides)
                    n_res += len(seg.residue)
                    rows = _event_rows(seg, tb)
                    if rows:
                        for r in rows:
                            if r["ts_us"] is not None:
                                lo = r["ts_us"] if lo is None else min(lo, r["ts_us"])
                                hi = r["ts_us"] if hi is None else max(hi, r["ts_us"])
                        ev_buf.append(pa.Table.from_pylist(rows, schema=EVENTS_SCHEMA))
                        ev_n += len(rows)
                        n_events += len(rows)
                        if ev_n >= RG_ROWS:
                            ew.write_table(pa.concat_tables(ev_buf), row_group_size=RG_ROWS)
                            ev_buf, ev_n = [], 0
                if piece.n_lines:
                    t, order = piece.table(schema)
                    if t.num_rows:
                        fw.write_table(t, row_group_size=RG_ROWS)
                    n_frames += t.num_rows
                    if piece.ts_min is not None:
                        lo = piece.ts_min if lo is None else min(lo, piece.ts_min)
                        hi = piece.ts_max if hi is None else max(hi, piece.ts_max)
                    pieces.append({"line0": piece.line0, "n_lines": piece.n_lines, "rows": t.num_rows,
                                   "order": order})
            if ev_buf:
                ew.write_table(pa.concat_tables(ev_buf), row_group_size=RG_ROWS)
            text_sha, text_size = st.text_sha256, st.text_size
        if fmt == "busmaster" and tb["t_first"] is None:
            tb["t_first"] = 0
        src_size = Path(src).stat().st_size
        src_sha = _file_sha256(src) if gz else text_sha
        modes = {p["order"] for p in pieces}
        order = "mixed" if len(modes) > 1 else (modes.pop() if modes else "k")
        style = {k: (_b2s(v) if isinstance(v, bytes) else v) for k, v in st.style.items()}
        meta = {"schema": SCHEMA_VERSION, "format": fmt, "style": style,
                "header": _b2s(st.header), "tail": _b2s(st.tail), "tail_nuls": st.tail_nuls, "n_lines": st.n_lines,
                "order": order, "pieces": pieces, "piece_rows": piece_rows, "time_base": tb,
                "bus_map": {str(k): v for k, v in (bus_map or {}).items()},
                "source": {"size": src_size, "sha256": src_sha, "gzip": gz,
                           "text_size": text_size, "text_sha256": text_sha}}
        fw.add_key_value_metadata({META_KEY: json.dumps(meta).encode()})
        fw.close()
        ew.close()
        os.replace(fpart, fp)
        os.replace(epart, ep)
    except BaseException:
        for w in writers:
            try:
                w.close()
            except Exception:                       # noqa: BLE001  the first error is the one raised
                pass
        for p in (fpart, epart):
            p.unlink(missing_ok=True)
        raise
    return {"format": fmt, "frames": n_frames, "events": n_events, "first_ts_us": lo, "last_ts_us": hi,
            "order": order, "pieces": len(pieces), "overrides": n_over, "residue": n_res,
            "truncated": bool(st.tail or st.tail_nuls), "tail_len": len(st.tail), "tail_nuls": st.tail_nuls,
            "tail_is_frame": _tail_is_frame(fmt, st.header, st.tail, st.style["eol"], tmp_dir),
            "start_written": tb["start_written"], "start_corrected_us": tb["start_corrected_us"],
            "start_reason": tb["start_reason"], "style": style, "source_sha256": src_sha,
            "source_size": src_size, "text_sha256": text_sha, "frames_path": str(fp), "events_path": str(ep),
            "frames_bytes": fp.stat().st_size, "events_bytes": ep.stat().st_size,
            "first_record_us": first_record_us(out_dir, name, meta)}


# ------------------------------------------------------------------ read back


def read_meta(out_dir, name) -> dict:
    """The archive metadata (the same keys in schema versions 1 and 2; version 2 adds ``pieces``)."""
    fp, _ = paths(out_dir, name)
    return json.loads(pq.read_metadata(fp).metadata[META_KEY])


def _pieces(meta: dict, pf):
    """(piece, its row group numbers) for each piece; a version 1 file is one piece."""
    specs = meta.get("pieces")
    if specs is None:
        specs = [{"line0": 0, "n_lines": meta["n_lines"], "rows": pf.metadata.num_rows, "order": meta["order"]}]
    rg, n_rg = 0, pf.metadata.num_row_groups
    for sp in specs:
        groups, need = [], sp["rows"]
        while need > 0 and rg < n_rg:
            need -= pf.metadata.row_group(rg).num_rows
            groups.append(rg)
            rg += 1
        if need != 0:
            raise ValueError(f"piece at line {sp['line0']}: its {sp['rows']} rows do not end on a row group")
        yield sp, groups


def _piece_frames(pf, sp: dict, groups: list, tb: dict):
    """The frame rows of one piece in file order, as dicts (``line`` None in a ``k`` piece)."""
    if not groups:
        return
    t = pf.read_row_groups(groups)
    order = sp["order"]
    t = t.sort_by([("ts_us", "ascending"), ("k", "ascending")]) if order == "k" else t.sort_by("line")
    has_n = "n_off" in t.column_names
    for off in range(0, t.num_rows, SLICE_ROWS):
        d = t.slice(off, SLICE_ROWS).to_pydict()
        m = len(d["ts_us"])
        lines = d["line"] if order == "line" else [None] * m
        n_off = d["n_off"] if has_n else [None] * m
        for ts, chan, aid, ext, tx, dlc, dl, no, ln, lt, *b in zip(
                d["ts_us"], d["chan"], d["id"], d["ext"], d["tx"], d["dlc"], d["dlen_off"], n_off, lines,
                d["line_text"], *(d[f"d{i}"] for i in range(8))):
            yield {"line": ln, "n_off": no, "t": _from_us(tb, ts), "ts_us": ts, "chan": chan, "id": aid, "ext": ext,
                   "tx": tx, "dlc": dlc, "data": bytes(b)[:dlc + dl], "line_text": lt}


def _iter_events(ep):
    pf = pq.ParquetFile(ep)
    for b in pf.iter_batches(batch_size=SLICE_ROWS):
        yield from b.to_pylist()


def first_record_us(out_dir, name, meta: dict | None = None):
    """The ``ts_us`` of the first row in file order that has one (frame or event), or None: the instant
    ``ArchiveParser.start()`` gives. It is not ``first_ts_us`` of :func:`convert`, the smallest ``ts_us``, when the
    file order is not time order. Reads up to that row (one piece at most)."""
    w = walk(out_dir, name, meta)
    try:
        return next((row["ts_us"] for _p, _k, row in w if row["ts_us"] is not None), None)
    finally:
        w.close()


def walk(out_dir, name, meta: dict | None = None):
    """Every body line with its row, in file order, piece by piece: ``(pos, "frame", row)`` or
    ``(pos, "event", row)``. Frame rows have ``line``, ``n``, ``t``, ``ts_us``, ``chan``, ``id``, ``ext``, ``tx``,
    ``dlc``, ``data``, ``line_text``; event rows are the events table's rows. Memory: one piece."""
    fp, ep = paths(out_dir, name)
    meta = meta or read_meta(out_dir, name)
    tb = meta["time_base"]
    pf = pq.ParquetFile(fp)
    evs = _iter_events(ep)
    ev = next(evs, None)
    for sp, groups in _pieces(meta, pf):
        frames = _piece_frames(pf, sp, groups, tb)
        fr = next(frames, None)
        for p in range(sp["line0"], sp["line0"] + sp["n_lines"]):
            if ev is not None and ev["pos"] == p:
                yield p, "event", ev
                ev = next(evs, None)
                continue
            if fr is None or (fr["line"] is not None and fr["line"] != p):
                raise ValueError(f"segment covers no text for body line {p}")
            fr["line"] = p
            no = fr.pop("n_off")
            fr["n"] = None if no is None else no + p
            yield p, "frame", fr
            fr = next(frames, None)
        if fr is not None:
            raise ValueError(f"piece at line {sp['line0']}: frame rows left over")
    if ev is not None:
        raise ValueError(f"event row at line {ev['pos']} is outside the body")


def load(out_dir, name):
    """(metadata, frames rows in file order with their line positions and ``t``, events rows in file order).
    Whole-file: for small files and tests; :func:`walk` reads piece by piece."""
    meta = read_meta(out_dir, name)
    rows, events = [], []
    for _p, kind, row in walk(out_dir, name, meta):
        (rows if kind == "frame" else events).append(row)
    return meta, rows, events


def segment(out_dir, name) -> L.Segment:
    """The :class:`canbench.archive.lines.Segment` back from the two files (events as rows with ``pos`` and
    ``line_text``, which is all :func:`canbench.archive.lines.build` reads of them). Whole-file."""
    meta, rows, events = load(out_dir, name)
    style = {k: (_s2b(v) if k in ("eol", "empty") else v) for k, v in meta["style"].items()}
    seg = L.Segment(meta["format"], style, _s2b(meta["header"]), meta["n_lines"], tail=_s2b(meta["tail"]),
                    tail_nuls=meta["tail_nuls"])
    for r in rows:
        for k in L.FRAME_COLUMNS:
            seg.frames[k].append(r[k])
        if r["line_text"] is not None:
            seg.overrides[r["line"]] = r["line_text"]
    seg.events = [{"pos": e["pos"], "line_text": e["line_text"]} for e in events]
    return seg


def iter_rebuild(out_dir, name, *, chunk_lines: int = 65_536):
    """The log text again (not gzip), byte for byte, in chunks: the header, then the body in chunks of whole lines,
    then the tail. Memory: one piece."""
    meta = read_meta(out_dir, name)
    style = {k: (_s2b(v) if k in ("eol", "empty") else v) for k, v in meta["style"].items()}
    eol, trc = style["eol"], meta["format"] == "trc21"
    yield _s2b(meta["header"])
    buf = []
    for _p, kind, r in walk(out_dir, name, meta):
        if r["line_text"] is not None:
            buf.append(r["line_text"])
        elif trc:
            buf.append(L.trc_line(r["n"], r["t"], r["chan"], r["id"], r["ext"], r["tx"], r["dlc"], r["data"]))
        else:
            buf.append(L.bm_line(style, r["t"], r["tx"], r["chan"], r["id"], r["ext"], r["dlc"], r["data"]))
        if len(buf) >= chunk_lines:
            yield eol.join(buf) + eol
            buf = []
    if buf:
        yield eol.join(buf) + eol
    yield _s2b(meta["tail"]) + b"\0" * meta["tail_nuls"]


def rebuild(out_dir, name) -> bytes:
    """The log text again (not gzip), byte for byte, as one bytes object (small files; see :func:`iter_rebuild`)."""
    return b"".join(iter_rebuild(out_dir, name))


def records(out_dir, name):
    """The archive's records in file order, as ``("frame", row)`` and ``("event", row)``, each row with its
    ``ts_us``; ``LINE`` and ``RR`` rows are left out, as ``parse_file()`` yields nothing for them. A generator."""
    meta = read_meta(out_dir, name)
    bm = meta["format"] == "busmaster"
    for _p, kind, row in walk(out_dir, name, meta):
        if kind == "frame":
            if bm:                                   # parse_file keeps the first DLC bytes of a BUSMASTER line
                row["data"] = row["data"][:row["dlc"]]
            yield "frame", row
        elif row["rtype"] not in ("LINE", "RR"):
            yield "event", row


def _parse_text(text: bytes, fmt: str, tmp_dir=None, **opts) -> list:
    """``parse_file()`` on ``text`` (small), through a temp file that is removed at once."""
    from ..parsers import parse_file
    d = Path(tempfile.mkdtemp(prefix="canbench-archive-verify-", dir=tmp_dir))
    try:
        p = d / ("t.trc" if fmt == "trc21" else "t.log")
        p.write_bytes(text)
        return list(parse_file(p, **opts))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _tail_is_frame(fmt: str, header: bytes, tail: bytes, eol: bytes, tmp_dir=None) -> bool:
    """True if the partial last line, alone after the header, parses as a frame (a cut write that a text parser
    still yields, with what data it has); the catalog keeps it beside the truncated flag."""
    if not tail.strip():
        return False
    from ..parsers import CANFrame
    recs = _parse_text(header + tail + eol, fmt, tmp_dir)
    return any(isinstance(r, CANFrame) for r in recs)


def _no_time(rec):
    return dataclasses.replace(rec, timestamp=0.0)


def _check_b(src, out_dir, name, meta: dict, tmp_dir) -> tuple[str, int, int]:
    from ..parsers import CANEvent, parse_file
    ref = iter(parse_file(src, include_events=True))
    got = records(out_dir, name)
    nf = ne = i = 0
    t0_ref = t0_got = None
    for kind, g in got:
        r = next(ref, None)
        if r is None:
            n_got = i + 1 + sum(1 for _ in got)
            return f"FAIL: parse_file {i} records, archive {n_got}", nf, ne
        if t0_ref is None:
            t0_ref, t0_got = r.timestamp, g["ts_us"]
        dt = round((r.timestamp - t0_ref) * 1e6) - (g["ts_us"] - t0_got)
        if isinstance(r, CANEvent):
            same = (kind == "event" and r.kind == g["rtype"] and r.bus == g["chan"] and bytes(r.data or b"") ==
                    (g["data"] or b"") and (r.text or None) == (g["text"] or None) and r.is_tx == (g["dir"] == "Tx")
                    and r.arbitration_id == g["id"] and dt == 0)
        else:
            same = (kind == "frame" and (r.arbitration_id, r.is_extended, r.is_tx, r.dlc, bytes(r.data), r.bus)
                    == (g["id"], g["ext"], g["tx"], g["dlc"], g["data"], g["chan"]) and dt == 0)
        if not same:
            return f"FAIL at record {i}: parse_file {r} vs archive {kind} {g}", nf, ne
        nf += kind == "frame"
        ne += kind == "event"
        i += 1
    extra = [r for _j, r in zip(range(2), ref)]
    n_extra = len(extra) + sum(1 for _ in ref)
    if n_extra:
        # The tail is kept verbatim, not as a record. Its line, parsed alone after the header, must give exactly
        # the records the whole text gives past the archive's (at most the one cut line).
        tail = _s2b(meta["tail"]) + b"\0" * meta["tail_nuls"]
        alone = _parse_text(_s2b(meta["header"]) + tail, meta["format"], tmp_dir, include_events=True) \
            if tail.strip(b"\0") else []
        if n_extra > 1 or [_no_time(x) for x in extra] != [_no_time(x) for x in alone]:
            return f"FAIL: parse_file {i + n_extra} records, archive {i}", nf, ne
    return "PASS", nf, ne


def _parity(src, out_dir, name) -> str:
    from ..parsers import parse_file
    from .reader import ArchiveParser
    fp = paths(out_dir, name)[0]
    for opts in PARITY_OPTIONS:
        b = ArchiveParser().parse_file(fp, **opts)
        try:
            n = 0
            for x in parse_file(src, **opts):
                y = next(b, None)
                if x != y:
                    return f"FAIL {opts} at record {n}: text {x} vs archive {y}"
                n += 1
            if next(b, None) is not None:
                return f"FAIL {opts}: the archive gives more than {n} records"
        finally:
            b.close()
    return "PASS"


def verify(src, out_dir, name, *, parity: bool = False, tmp_dir=None) -> dict:
    """Check A: the rebuild has the log text's SHA-256 (both hashed as streams). Check B:
    ``parse_file(src, include_events=True)`` and the archive give the same frames and events in file order, with
    the same fields and the same time from the first record to the microsecond (two streams). A truncated file's
    tail is kept verbatim, not as a record: the text may give at most one record more, at the end, and only the one
    its tail line gives when parsed alone. With ``parity``: ``parse_file()`` on the archive equals ``parse_file()``
    on the text, record for record and float for float, for each of ``PARITY_OPTIONS``: the text parser against the
    direct reader (:mod:`canbench.archive.direct`), two separate code paths. Returns ``{"check_a": bool,
    "check_b": "PASS" or "FAIL: ...", "frames": n, "events": n}``, plus ``"parity"`` if asked."""
    meta = read_meta(out_dir, name)
    h = hashlib.sha256()
    for chunk in iter_rebuild(out_dir, name):
        h.update(chunk)
    out = {"check_a": h.hexdigest() == text_sha256(src)}
    out["check_b"], out["frames"], out["events"] = _check_b(src, out_dir, name, meta, tmp_dir)
    if parity:
        out["parity"] = _parity(src, out_dir, name)
    return out
