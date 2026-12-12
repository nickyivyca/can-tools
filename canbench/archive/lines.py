"""Line codecs of the CAN log archive: one log file's bytes to a :class:`Segment` and back, byte for byte.

Standard library only. Formats: PEAK TRC 2.1 (as the Android loggers and canbench's TRCWriter write it; a line in
another layout is still parsed, and kept verbatim for the rebuild) and BUSMASTER (HEX mode, any of the line styles
seen in the corpus). Plan: reverse-it ``tools/plans/canbench-archive.md``, step 3; the archive rules:
reverse-it ``tools/plans/canbus-pipeline-v2.md`` section 4.4.

What a Segment holds:

- ``header``: every byte before the first body line, verbatim.
- ``style``: TRC: the line end. BUSMASTER: the line end, the padding of standard and extended ids, a trailing space,
  and ``empty``, what follows the DLC of a frame with no data.
- ``frames``: one row per data-frame line, in file order, as columns: ``line`` (position among the body lines),
  ``n`` (TRC record number, None for BUSMASTER), ``t`` (the time as written, one signed integer in the file's
  unit: microseconds of offset for TRC, 0.1 ms ticks for BUSMASTER), ``chan`` (the channel as written), ``id``,
  ``ext``, ``tx``, ``dlc``, ``data``. Every line that parses as a data frame has its row, also one that does not
  re-format to the same bytes; that line's text is then in ``overrides`` (line -> bytes) for the rebuild only.
- ``events``: one row per error or event line (TRC ``ER``, ``ST``, ``EC``, ``EV``; BUSMASTER ``ERR``): ``pos``,
  ``n``, ``t``, ``chan`` (the channel as written), ``rtype``, ``dir``, ``id`` (the BUSMASTER error-class mask;
  None for TRC), ``data``,
  ``text`` (``EV`` text), and ``line_text`` (the line verbatim, which the rebuild uses).
- ``residue``: every other body line (a comment, a BUSMASTER end or session line, a TRC ``RR`` request), verbatim
  with its position.
- ``tail``: the bytes after the last line end, as the partial line and the count of NUL bytes after it (a crash or
  power loss mid-write). A tail that is not "text, then only NULs" is kept whole, with a NUL count of 0.

A file this module does not take raises :class:`ArchiveError` with a reason ``code`` (see ``REASONS``); nothing is
ever cut or dropped silently.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

REASONS = {
    "format": "not a PEAK TRC or BUSMASTER log",
    "trc_version": "a TRC version other than 2.1",
    "trc_columns": "a TRC 2.1 $COLUMNS other than N,O,T,B,I,d,R,L,D",
    "can_fd": "a CAN FD frame (more than 8 data bytes, or a TRC FD type)",
    "busmaster_dec": "a BUSMASTER log in DEC mode",
    "busmaster_sessions": "a BUSMASTER log with a second logging session in its body (one first-record instant "
                          "cannot place both sessions)",
    "time_base": "no time base: a TRC $STARTTIME missing or local with no zone given, or a BUSMASTER file "
                 "without the instant of its first record",
}

FRAME_COLUMNS = ("line", "n", "t", "chan", "id", "ext", "tx", "dlc", "data")
EVENT_COLUMNS = ("pos", "n", "t", "chan", "rtype", "dir", "id", "data", "text", "line_text")
TRC_COLUMNS = b"N,O,T,B,I,d,R,L,D"
_TRC_FD_TYPES = {b"FD", b"FB", b"FE", b"BI"}
_TRC_EVENT_TYPES = {b"ER", b"ST", b"EC", b"EV"}
_HEX = re.compile(rb"^[0-9A-Fa-f]{1,2}$")
_BM_DATA = re.compile(rb"^(-?\d{1,2}):(-?\d{1,2}):(-?\d{1,2}):(-?\d{1,4})\s+(Tx|Rx)\s+(\d+)\s+0x([0-9A-Fa-f]+)\s+"
                      rb"([sx])\s+(\d+)\s*(.*)$", re.IGNORECASE)
_BM_ERR = re.compile(rb"^(-?\d{1,2}):(-?\d{1,2}):(-?\d{1,2}):(-?\d{1,4})\s+(Tx|Rx)\s+(\d+)\s+(0x[0-9A-Fa-f]+|\d+)\s+"
                     rb"ERR\b\s*(\d+)?\s*(.*)$", re.IGNORECASE)
_BM_DEC = re.compile(rb"^\*\*\*DEC\*\*\*", re.IGNORECASE)


class ArchiveError(ValueError):
    """A file the archive does not take. ``code`` is one of ``REASONS``; the text says what was found."""

    def __init__(self, code: str, text: str):
        assert code in REASONS, code
        super().__init__(f"{code}: {text}")
        self.code = code


@dataclass
class Segment:
    fmt: str                                # "trc21" or "busmaster"
    style: dict                             # the writer style: eol, and for BUSMASTER std_pad, ext_pad, trail
    header: bytes
    n_lines: int                            # complete body lines (each ended by the line end)
    frames: dict = field(default_factory=lambda: {k: [] for k in FRAME_COLUMNS})
    overrides: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    residue: list = field(default_factory=list)
    tail: bytes = b""
    tail_nuls: int = 0

    @property
    def n_frames(self) -> int:
        return len(self.frames["line"])


# ------------------------------------------------------------------ shared


def _eol(raw: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in raw[:65536] else b"\n"


def _split_tail(raw: bytes, eol: bytes):
    """(complete lines, partial line, NUL count)."""
    end = raw.rfind(eol)
    body, rest = (raw[:end], raw[end + len(eol):]) if end >= 0 else (b"", raw)
    lines = body.split(eol) if end >= 0 else []
    cut = rest.find(b"\0")
    if cut >= 0 and rest[cut:].count(b"\0") == len(rest) - cut:
        return lines, rest[:cut], len(rest) - cut
    return lines, rest, 0


def _hex_bytes(tokens) -> bytes | None:
    if not all(_HEX.match(t) for t in tokens):
        return None
    return bytes(int(t, 16) for t in tokens)


def _add_frame(seg: Segment, line_no, n, t, chan, aid, ext, tx, dlc, data, text, formatted):
    if dlc > 8 or len(data) > 8:
        raise ArchiveError("can_fd", f"line {line_no}: {text[:80]!r}")
    for k, v in zip(FRAME_COLUMNS, (line_no, n, t, chan, aid, ext, tx, dlc, data)):
        seg.frames[k].append(v)
    if formatted != text:
        seg.overrides[line_no] = text


def _tdiv(a: int, b: int):
    """Integer division as the Android writers do it (Kotlin/Java): toward zero, the remainder keeps a's sign."""
    q = abs(a) // abs(b) * (1 if (a >= 0) == (b > 0) else -1)
    return q, a - q * b


# ------------------------------------------------------------------ TRC 2.1


def _pad(s: bytes, w: int) -> bytes:
    return b" " * (w - len(s)) + s


def trc_offset(us: int) -> bytes:
    ms, u = _tdiv(us, 1000)
    return (b"-" if us < 0 and ms == 0 else b"") + str(ms).encode() + b"." + b"%03d" % abs(u)


def trc_line(n, us, bus, aid, ext, tx, dlc, data) -> bytes:
    """A DT record in the layout of canbench's TRCWriter and the Android loggers."""
    idh = (b"%08X" if ext else b"%04X") % aid
    dl = str(dlc).encode()
    out = (_pad(str(n).encode(), 7) + b" " + _pad(trc_offset(us), 13) + b" DT " + _pad(str(bus).encode(), 2) + b" "
           + _pad(idh, 8) + b" " + (b"Tx" if tx else b"Rx") + b" -  " + dl + b" " * (4 - len(dl)) + b" "
           + b" ".join(b"%02X" % x for x in data))
    return out.rstrip(b" ")


def _trc_us(tok: bytes) -> int | None:
    m = re.match(rb"^(-?)(\d+)(?:\.(\d{1,3}))?$", tok)
    if not m:
        return None
    us = int(m.group(2)) * 1000 + int((m.group(3) or b"0").ljust(3, b"0"))
    return -us if m.group(1) else us


def _trc_header_end(lines) -> int:
    h = 0
    while h < len(lines) and lines[h].startswith(b";"):
        h += 1
    return h


def _trc(raw: bytes) -> Segment:
    eol = _eol(raw)
    lines, tail, nuls = _split_tail(raw, eol)
    head = b"\n".join(lines[:12]) + b"\n" + tail[:4096]
    ver = re.search(rb";\$FILEVERSION\s*=\s*([\d.]+)", head)
    if not ver or ver.group(1) != b"2.1":
        raise ArchiveError("trc_version", f"$FILEVERSION {ver.group(1).decode() if ver else 'missing'}")
    cols = re.search(rb";\$COLUMNS\s*=\s*([A-Za-z,]+)", head)
    if not cols or cols.group(1) != TRC_COLUMNS:
        raise ArchiveError("trc_columns", f"$COLUMNS {cols.group(1).decode() if cols else 'missing'}")
    h = _trc_header_end(lines)
    seg = Segment("trc21", {"eol": eol}, b"".join(ln + eol for ln in lines[:h]), len(lines) - h,
                  tail=tail, tail_nuls=nuls)
    for i, text in enumerate(lines[h:]):
        _trc_record(seg, i, text)
    return seg


def _trc_record(seg: Segment, i: int, text: bytes) -> None:
    toks = text.split()
    if len(toks) < 4 or not toks[0].isdigit():
        seg.residue.append((i, text))
        return
    n, us, typ = int(toks[0]), _trc_us(toks[1]), toks[2]
    if us is None:
        seg.residue.append((i, text))
        return
    if typ in _TRC_FD_TYPES:
        raise ArchiveError("can_fd", f"line {i}: TRC type {typ.decode()}")
    b = toks[3]
    bus = int(b) if b.isdigit() else None
    if typ == b"EV":
        parts = text.split(None, 4)
        seg.events.append(dict(pos=i, n=n, t=us, chan=bus, rtype="EV", dir=None, id=None, data=b"",
                               text=(parts[4] if len(parts) > 4 else b"").decode("utf-8", "replace"),
                               line_text=text))
        return
    if typ in _TRC_EVENT_TYPES:
        data = _hex_bytes(toks[8:]) if len(toks) >= 8 else b""
        seg.events.append(dict(pos=i, n=n, t=us, chan=bus, rtype=typ.decode(), id=None,
                               dir=toks[5].decode() if len(toks) > 5 and toks[5] in (b"Rx", b"Tx") else None,
                               data=data if data is not None else b"", text=None, line_text=text))
        return
    if typ != b"DT" or len(toks) < 8 or bus is None or toks[5] not in (b"Rx", b"Tx") or not toks[7].isdigit():
        seg.residue.append((i, text))
        return
    data = _hex_bytes(toks[8:])
    try:
        aid = int(toks[4], 16)
    except ValueError:
        aid = None
    if data is None or aid is None:
        seg.residue.append((i, text))
        return
    ext = len(toks[4]) > 4 or aid > 0x7FF           # the rule of canbench.parsers.peak_trc._is_extended
    tx, dlc = toks[5] == b"Tx", int(toks[7])
    _add_frame(seg, i, n, us, bus, aid, ext, tx, dlc, data, text, trc_line(n, us, bus, aid, ext, tx, dlc, data))


def _trc_build(seg: Segment, out: list) -> None:
    f = seg.frames
    for j in range(seg.n_frames):
        i = f["line"][j]
        out[i] = seg.overrides.get(i) or trc_line(f["n"][j], f["t"][j], f["chan"][j], f["id"][j], f["ext"][j],
                                                  f["tx"][j], f["dlc"][j], f["data"][j])


# ------------------------------------------------------------------ BUSMASTER


def bm_time(ticks: int) -> bytes:
    s, t = _tdiv(ticks, 10000)
    m, s = _tdiv(s, 60)
    h, m = _tdiv(m, 60)
    return b"%02d:%02d:%02d:%04d" % (h, m, s, t)


def bm_line(style, ticks, tx, chan, aid, ext, dlc, data) -> bytes:
    pad = style["ext_pad"] if ext else style["std_pad"]
    body = b" ".join(b"%02X" % x for x in data)
    return (bm_time(ticks) + (b" Tx " if tx else b" Rx ") + str(chan).encode() + b" 0x" + (b"%0*X" % (pad, aid))
            + (b" x " if ext else b" s ") + str(dlc).encode() + (b" " + body if data else style["empty"])
            + (b" " if style["trail"] else b""))


def _bm_ticks(m) -> int:
    h, mi, s, t = (int(m.group(k)) for k in range(1, 5))
    return ((h * 60 + mi) * 60 + s) * 10000 + t


def _bm_fields(m):
    data = _hex_bytes(m.group(10).split())
    return (_bm_ticks(m), m.group(5).lower() == b"tx", int(m.group(6)), int(m.group(7), 16),
            m.group(8).lower() == b"x", int(m.group(9)), data)


# The Android BusmasterWriter writes "$dlc $dataStr", so a frame with no data ends "0 " (empty=b" "); the first
# style wins a tie, so a file with no frame that tells the styles apart gets the Android one.
STYLES = tuple(dict(std_pad=sp, ext_pad=ep, trail=tr, empty=em) for sp in (0, 3) for ep in (0, 8)
               for tr in (False, True) for em in (b" ", b""))


def bm_style(lines, sample: int = 20000) -> dict:
    """The id padding and trailing space that re-format the most data lines exactly (first ``sample`` lines)."""
    votes = [0] * len(STYLES)
    for text in lines[:sample]:
        m = _BM_DATA.match(text)
        if not m:
            continue
        f = _bm_fields(m)
        if f[-1] is None:
            continue
        for k, st in enumerate(STYLES):
            votes[k] += bm_line(st, *f) == text
    return dict(STYLES[max(range(len(STYLES)), key=lambda k: (votes[k], -k))])


def _bm(raw: bytes) -> Segment:
    eol = _eol(raw)
    lines, tail, nuls = _split_tail(raw, eol)
    h = 0
    while h < len(lines) and not (_BM_DATA.match(lines[h]) or _BM_ERR.match(lines[h])):
        if _BM_DEC.match(lines[h]):
            raise ArchiveError("busmaster_dec", f"header line {h}")
        h += 1
    body = lines[h:]
    style = dict(eol=eol, **bm_style(body))
    seg = Segment("busmaster", style, b"".join(ln + eol for ln in lines[:h]), len(body), tail=tail, tail_nuls=nuls)
    for i, text in enumerate(body):
        m = _BM_DATA.match(text)
        if m:
            ticks, tx, chan, aid, ext, dlc, data = _bm_fields(m)
            if data is not None:
                _add_frame(seg, i, None, ticks, chan, aid, ext, tx, dlc, data, text,
                           bm_line(style, ticks, tx, chan, aid, ext, dlc, data))
                continue
        m = _BM_ERR.match(text)
        if m:
            mask = m.group(7)
            seg.events.append(dict(pos=i, n=None, t=_bm_ticks(m), chan=int(m.group(6)), rtype="ERR",
                                   dir="Tx" if m.group(5).lower() == b"tx" else "Rx",
                                   id=int(mask, 16) if mask[:2].lower() == b"0x" else int(mask),
                                   data=_hex_bytes(m.group(9).split()) or b"", text=None, line_text=text))
            continue
        if _BM_DEC.match(text):
            raise ArchiveError("busmaster_dec", f"body line {i}")
        seg.residue.append((i, text))
    return seg


def _bm_build(seg: Segment, out: list) -> None:
    f = seg.frames
    for j in range(seg.n_frames):
        i = f["line"][j]
        out[i] = seg.overrides.get(i) or bm_line(seg.style, f["t"][j], f["tx"][j], f["chan"][j], f["id"][j],
                                                 f["ext"][j], f["dlc"][j], f["data"][j])


# ------------------------------------------------------------------ entry points


def split(raw: bytes) -> Segment:
    """One log file's bytes (not gzip) to a :class:`Segment`. Raises :class:`ArchiveError` for a file it does not
    take."""
    start = raw.lstrip(b"\xef\xbb\xbf")[:64]
    if start.startswith(b";$FILEVERSION"):
        return _trc(raw)
    if start.startswith(b"***BUSMASTER"):
        return _bm(raw)
    raise ArchiveError("format", f"starts {raw[:24]!r}")


def build(seg: Segment) -> bytes:
    """The file's bytes again, from a :class:`Segment`."""
    out = [None] * seg.n_lines
    (_trc_build if seg.fmt == "trc21" else _bm_build)(seg, out)
    for ev in seg.events:
        out[ev["pos"]] = ev["line_text"]
    for i, text in seg.residue:
        out[i] = text
    missing = [i for i, v in enumerate(out) if v is None]
    if missing:
        raise ValueError(f"segment covers no text for body lines {missing[:5]} ({len(missing)} in all)")
    eol = seg.style["eol"]
    return seg.header + b"".join(v + eol for v in out) + seg.tail + b"\0" * seg.tail_nuls
