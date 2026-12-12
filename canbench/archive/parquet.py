"""Parquet segment files of the CAN log archive: convert, rebuild, verify, and the records in file order.

Needs pyarrow (imported here only; the rest of canbench does not). Plan: reverse-it
``tools/plans/canbench-archive.md``, step 4; the archive rules: reverse-it ``tools/plans/canbus-pipeline-v2.md``
section 4.4.

One log file (a segment) becomes two files: ``<name>.frames.parquet`` and ``<name>.events.parquet``.

- **frames**: ``ts_us`` (absolute UTC epoch microseconds), ``chan`` (the channel as written), ``id``, ``ext``,
  ``tx``, ``dlc``, ``d0``..``d7``, and for the rebuild: ``dlen_off`` (data bytes written minus DLC, almost always
  0), ``n_off`` (TRC record number minus line position), the order column (``k``, the rank among equal times, if
  frame times never step back in file order; else ``line``), and ``line_text`` (null except for a line that does
  not re-format to the same bytes). Sorted by ``chan``, ``id``, ``ts_us``, then the order column.
- **events**: every body line that is not a data frame: ``pos``, ``n``, ``ts_us``, ``chan``, ``rtype`` (``ER``,
  ``ST``, ``EC``, ``EV``, ``ERR``, ``RR``, or ``LINE`` for any other line), ``dir``, ``id`` (the BUSMASTER
  error-class mask), ``data``, ``text`` (``EV`` text), ``line_text`` (the line verbatim). In file order.
- **metadata** (the frames file's footer, key ``canbench.archive``, JSON): the schema version, format, writer
  style, header, tail and NUL count, body line count, the time base, the bus map, and the source's size and
  SHA-256. Bytes are stored as latin-1 text, one character per byte.

Time: ``ts_us`` is an anchor plus each record's offset, so the inverse is exact. TRC: ``$STARTTIME`` as an instant
(a ``local`` start, from PEAK's software, needs ``tz``) plus the record's offset; ``start_us`` replaces
``$STARTTIME`` (a clock correction, kept beside the start as written). BUSMASTER: ``first_us`` (the instant of the
first record, frame or ``ERR``, which the caller takes from session classification, reverse-it
``canre.utils.timebase.TimebaseIndex``) plus the record's offset from that record. BUSMASTER hours do not wrap at
midnight, so no day wrap is needed.
"""
from __future__ import annotations

import gzip
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from . import lines as L

SCHEMA_VERSION = 1
META_KEY = b"canbench.archive"
WRITE_KW = dict(compression="zstd", compression_level=9, row_group_size=1_048_576, use_dictionary=False)
_DELTA = ("ts_us", "n_off", "k", "line", "pos", "n")
_BM_UNIT_US = 100                                   # a BUSMASTER tick is 0.1 ms
_BM_SESSION_START = re.compile(rb"^\*\*\*START DATE AND TIME", re.IGNORECASE)


def _b2s(b: bytes | None):
    return None if b is None else b.decode("latin-1")


def _s2b(s: str | None):
    return None if s is None else s.encode("latin-1")


def read_source(src) -> tuple[bytes, bytes]:
    """(the file's bytes as given, the log text): gzip, known by its magic bytes, is decompressed."""
    raw = Path(src).read_bytes()
    return raw, (gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw)


def paths(out_dir, name) -> tuple[Path, Path]:
    d = Path(out_dir)
    return d / f"{name}.frames.parquet", d / f"{name}.events.parquet"


# ------------------------------------------------------------------ time base


def _time_base(seg: L.Segment, src, start_us, start_reason, first_us, tz) -> dict:
    if seg.fmt == "trc21":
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
    t_first = _bm_first_t(seg)
    hs = header_start_text(src, header_start)
    return {"kind": "first_record", "first_us": int(first_us), "t_first": t_first, "unit_us": _BM_UNIT_US,
            "start_written": hs, "start_corrected_us": None, "start_reason": start_reason}


def header_start_text(src, header_start):
    try:
        st = header_start(src)
    except (OSError, ValueError):
        return None
    return None if st is None else {"basis": st.basis, "wall": st.wall.isoformat(), "zone": st.zone, "us": None}


def _bm_first_t(seg: L.Segment):
    """The time of the first record in file order, a frame or an ERR line (parse_file's origin), or 0 if none."""
    best = None
    if seg.n_frames:
        best = (seg.frames["line"][0], seg.frames["t"][0])
    for ev in seg.events:
        if ev["rtype"] == "ERR":
            if best is None or ev["pos"] < best[0]:
                best = (ev["pos"], ev["t"])
            break
    return 0 if best is None else best[1]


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


# ------------------------------------------------------------------ convert


def _rr_fields(text: bytes):
    toks = text.split()
    if len(toks) >= 4 and toks[0].isdigit() and toks[2] == b"RR":
        us = L._trc_us(toks[1])
        if us is not None:
            return int(toks[0]), us, (int(toks[3]) if toks[3].isdigit() else None)
    return None


def _frames_table(seg: L.Segment, tb: dict):
    f = seg.frames
    n = seg.n_frames
    ts = [_to_us(tb, t) for t in f["t"]]
    cols = {"ts_us": pa.array(ts, pa.int64()), "chan": pa.array(f["chan"], pa.uint8()),
            "id": pa.array(f["id"], pa.uint32()), "ext": pa.array(f["ext"], pa.bool_()),
            "tx": pa.array(f["tx"], pa.bool_()), "dlc": pa.array(f["dlc"], pa.uint8())}
    padded = [d + bytes(8 - len(d)) for d in f["data"]]
    for i in range(8):
        cols[f"d{i}"] = pa.array([d[i] for d in padded], pa.uint8())
    cols["dlen_off"] = pa.array([len(d) - c for d, c in zip(f["data"], f["dlc"])], pa.int8())
    if seg.fmt == "trc21":
        cols["n_off"] = pa.array([nn - ln for nn, ln in zip(f["n"], f["line"])], pa.int32())
    ordered = all(a <= b for a, b in zip(ts, ts[1:]))
    if ordered:
        k = [0] * n
        for j in range(1, n):
            if ts[j] == ts[j - 1]:
                k[j] = k[j - 1] + 1
        cols["k"] = pa.array(k, pa.uint32())
    else:
        cols["line"] = pa.array(f["line"], pa.uint32())
    cols["line_text"] = pa.array([seg.overrides.get(ln) for ln in f["line"]], pa.binary())
    order = "k" if ordered else "line"
    t = pa.table(cols).sort_by([("chan", "ascending"), ("id", "ascending"), ("ts_us", "ascending"),
                                (order, "ascending")])
    return t, order


def _events_table(seg: L.Segment, tb: dict):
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
    schema = pa.schema([("pos", pa.uint32()), ("n", pa.int64()), ("ts_us", pa.int64()), ("chan", pa.uint8()),
                        ("rtype", pa.string()), ("dir", pa.string()), ("id", pa.uint32()), ("data", pa.binary()),
                        ("text", pa.string()), ("line_text", pa.binary())])
    return pa.Table.from_pylist(rows, schema=schema)


def convert(src, out_dir, name, *, start_us=None, start_reason=None, first_us=None, tz=None, bus_map=None) -> dict:
    """Write ``<name>.frames.parquet`` and ``<name>.events.parquet`` in ``out_dir`` from the log ``src`` (plain or
    gzip) and return the catalog summary. Raises :class:`canbench.archive.lines.ArchiveError` (with ``code``) for
    a file the archive does not take, or with no time base (``time_base``)."""
    raw, text = read_source(src)
    seg = L.split(text)
    if seg.fmt == "busmaster":
        for pos, line in seg.residue:
            if _BM_SESSION_START.match(line.strip()):
                raise L.ArchiveError("busmaster_sessions", f"body line {pos}: {line[:60]!r}")
    tb = _time_base(seg, src, start_us, start_reason, first_us, tz)
    frames, order = _frames_table(seg, tb)
    events = _events_table(seg, tb)
    src_sha = hashlib.sha256(raw).hexdigest()
    text_sha = src_sha if text is raw else hashlib.sha256(text).hexdigest()
    meta = {"schema": SCHEMA_VERSION, "format": seg.fmt,
            "style": {k: (_b2s(v) if isinstance(v, bytes) else v) for k, v in seg.style.items()},
            "header": _b2s(seg.header), "tail": _b2s(seg.tail), "tail_nuls": seg.tail_nuls, "n_lines": seg.n_lines,
            "order": order, "time_base": tb, "bus_map": {str(k): v for k, v in (bus_map or {}).items()},
            "source": {"size": len(raw), "sha256": src_sha, "gzip": text is not raw,
                       "text_size": len(text), "text_sha256": text_sha}}
    fp, ep = paths(out_dir, name)
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    kw = dict(WRITE_KW, column_encoding={c: "DELTA_BINARY_PACKED" for c in _DELTA if c in frames.column_names})
    pq.write_table(frames.replace_schema_metadata({META_KEY: json.dumps(meta).encode()}), fp, **kw)
    ekw = dict(WRITE_KW, column_encoding={c: "DELTA_BINARY_PACKED" for c in ("pos",)})
    pq.write_table(events.replace_schema_metadata({META_KEY: json.dumps({"schema": SCHEMA_VERSION}).encode()}),
                   ep, **ekw)
    ts = frames.column("ts_us")
    ev_ts = [v for v in events.column("ts_us").to_pylist() if v is not None]
    all_ts = ([pc.min(ts).as_py(), pc.max(ts).as_py()] if frames.num_rows else []) + ev_ts
    return {"format": seg.fmt, "frames": frames.num_rows, "events": events.num_rows,
            "first_ts_us": min(all_ts) if all_ts else None, "last_ts_us": max(all_ts) if all_ts else None,
            "order": order, "overrides": len(seg.overrides), "residue": len(seg.residue),
            "truncated": bool(seg.tail or seg.tail_nuls), "tail_len": len(seg.tail), "tail_nuls": seg.tail_nuls,
            "tail_is_frame": _tail_is_frame(seg),
            "start_written": tb["start_written"], "start_corrected_us": tb["start_corrected_us"],
            "start_reason": tb["start_reason"], "style": meta["style"], "source_sha256": src_sha,
            "source_size": len(raw), "text_sha256": text_sha, "frames_path": str(fp), "events_path": str(ep),
            "frames_bytes": fp.stat().st_size, "events_bytes": ep.stat().st_size}


# ------------------------------------------------------------------ read back


def read_meta(out_dir, name) -> dict:
    fp, _ = paths(out_dir, name)
    return json.loads(pq.read_schema(fp).metadata[META_KEY])


def load(out_dir, name):
    """(metadata, frames rows in file order with their line positions and ``t``, events rows in file order)."""
    fp, ep = paths(out_dir, name)
    meta = read_meta(out_dir, name)
    tb = meta["time_base"]
    ft = pq.read_table(fp)
    et = pq.read_table(ep)
    events = et.to_pylist()
    taken = {e["pos"] for e in events}
    fr = ft.to_pydict()
    n = ft.num_rows
    if meta["order"] == "line":
        idx = sorted(range(n), key=lambda j: fr["line"][j])
        lines = [fr["line"][j] for j in idx]
    else:
        idx = sorted(range(n), key=lambda j: (fr["ts_us"][j], fr["k"][j]))
        free = (p for p in range(meta["n_lines"]) if p not in taken)
        lines = [next(free) for _ in idx]
    rows = []
    for j, line in zip(idx, lines):
        dlc = fr["dlc"][j]
        data = bytes(fr[f"d{i}"][j] for i in range(8))[:dlc + fr["dlen_off"][j]]
        rows.append({"line": line, "n": (fr["n_off"][j] + line) if "n_off" in fr else None,
                     "t": _from_us(tb, fr["ts_us"][j]), "ts_us": fr["ts_us"][j], "chan": fr["chan"][j],
                     "id": fr["id"][j], "ext": fr["ext"][j], "tx": fr["tx"][j], "dlc": dlc, "data": data,
                     "line_text": fr["line_text"][j]})
    return meta, rows, events


def segment(out_dir, name) -> L.Segment:
    """The :class:`canbench.archive.lines.Segment` back from the two files (events as rows with ``pos`` and
    ``line_text``, which is all :func:`canbench.archive.lines.build` reads of them)."""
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


def rebuild(out_dir, name) -> bytes:
    """The log text again (not gzip), byte for byte."""
    return L.build(segment(out_dir, name))


def records(out_dir, name):
    """The archive's records in file order, as ``("frame", row)`` and ``("event", row)``, each row with its
    ``ts_us``; ``LINE`` and ``RR`` rows are left out, as ``parse_file()`` yields nothing for them."""
    meta, rows, events = load(out_dir, name)
    if meta["format"] == "busmaster":                # parse_file keeps the first DLC bytes of a BUSMASTER line
        rows = [dict(r, data=r["data"][:r["dlc"]]) for r in rows]
    merged = [(r["line"], "frame", r) for r in rows]
    merged += [(e["pos"], "event", e) for e in events if e["rtype"] not in ("LINE", "RR")]
    merged.sort(key=lambda x: x[0])
    return [(kind, row) for _pos, kind, row in merged]


def _parse_text(text: bytes, fmt: str, **opts) -> list:
    """``parse_file()`` on ``text``, through a temp file that is removed at once."""
    from ..parsers import parse_file
    d = Path(tempfile.mkdtemp(prefix="canbench-archive-verify-"))
    try:
        p = d / ("t.trc" if fmt == "trc21" else "t.log")
        p.write_bytes(text)
        return list(parse_file(p, **opts))
    finally:
        shutil.rmtree(d, ignore_errors=True)


def _tail_is_frame(seg: L.Segment) -> bool:
    """True if the partial last line, alone after the header, parses as a frame (a cut write that a text parser
    still yields, with what data it has); the catalog keeps it beside the truncated flag."""
    if not seg.tail.strip():
        return False
    from ..parsers import CANFrame
    recs = _parse_text(seg.header + seg.tail + seg.style["eol"], seg.fmt)
    return any(isinstance(r, CANFrame) for r in recs)


def verify(src, out_dir, name) -> dict:
    """Check A: the rebuild has the log text's SHA-256. Check B: ``parse_file(src, include_events=True)`` and the
    archive give the same frames and events in file order, with the same fields and the same time from the first
    record to the microsecond. A truncated file is compared without its tail, which the archive keeps verbatim, not
    as a record (``parse_file()`` on the archive still yields what the text does). Returns ``{"check_a": bool, "check_b": "PASS" or "FAIL: ...", "frames": n,
    "events": n}``."""
    from ..parsers import CANEvent, parse_file
    _raw, text = read_source(src)
    ok_a = hashlib.sha256(rebuild(out_dir, name)).hexdigest() == hashlib.sha256(text).hexdigest()
    meta = read_meta(out_dir, name)
    tail = _s2b(meta["tail"]) + b"\0" * meta["tail_nuls"]
    if tail:                                         # the tail is kept verbatim, not as a record: compare without it
        ref = _parse_text(text[: len(text) - len(tail)], meta["format"], include_events=True)
    else:
        ref = list(parse_file(src, include_events=True))
    got = records(out_dir, name)
    out = {"check_a": ok_a, "frames": sum(k == "frame" for k, _ in got), "events": sum(k == "event" for k, _ in got)}
    if len(ref) != len(got):
        out["check_b"] = f"FAIL: parse_file {len(ref)} records, archive {len(got)}"
        return out
    t0_ref = ref[0].timestamp if ref else 0.0
    t0_got = got[0][1]["ts_us"] if got else 0
    for i, (r, (kind, g)) in enumerate(zip(ref, got)):
        dt = round((r.timestamp - t0_ref) * 1e6) - (g["ts_us"] - t0_got)
        if isinstance(r, CANEvent):
            same = (kind == "event" and r.kind == g["rtype"] and r.bus == g["chan"] and bytes(r.data or b"") ==
                    (g["data"] or b"") and (r.text or None) == (g["text"] or None) and r.is_tx == (g["dir"] == "Tx")
                    and r.arbitration_id == g["id"] and dt == 0)
        else:
            same = (kind == "frame" and (r.arbitration_id, r.is_extended, r.is_tx, r.dlc, bytes(r.data), r.bus)
                    == (g["id"], g["ext"], g["tx"], g["dlc"], g["data"], g["chan"]) and dt == 0)
        if not same:
            out["check_b"] = f"FAIL at record {i}: parse_file {r} vs archive {kind} {g}"
            return out
    out["check_b"] = "PASS"
    return out
