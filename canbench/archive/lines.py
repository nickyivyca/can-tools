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

Streaming (step 7 of the plan): :class:`Stream` reads a file in blocks and gives the body in batches of lines, each a
``Segment`` that holds the rows of its own lines (``line0`` is its first body line), so memory does not grow with
the file. :func:`split` is a :class:`Stream` read as one batch; there is one code path.
"""
from __future__ import annotations

import hashlib
import io
import re
from collections import deque
from dataclasses import dataclass, field

BLOCK = 8 << 20                             # bytes read at a time
MAX_LINE = 64 << 20                         # a longer line, tail or header is refused (line_size)
STYLE_SAMPLE = 20000                        # BUSMASTER body lines that vote on the writer style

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
    "line_size": "a line, partial last line or header over 64 MiB (not a text log)",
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
    line0: int = 0                          # the first body line of a batch (0 for a whole file)

    @property
    def n_frames(self) -> int:
        return len(self.frames["line"])


# ------------------------------------------------------------------ shared


def _eol(raw: bytes) -> bytes:
    return b"\r\n" if b"\r\n" in raw[:65536] else b"\n"


class LineSource:
    """The complete lines of a binary stream, split on the line end found in its first 64 KiB, read ``block`` bytes
    at a time. After :meth:`lines` ends: ``tail`` (the bytes after the last line end) and ``tail_nuls``: if the tail
    is text and then only NUL bytes, the NULs are counted, not kept (they are counted as they arrive, so a long NUL
    run costs no memory); any other tail is kept whole with a count of 0. ``sha256`` and ``size`` cover every byte
    read."""

    def __init__(self, fh, block: int = BLOCK):
        self._fh, self._block = fh, block
        self.sha256, self.size = hashlib.sha256(), 0
        first = b""
        while len(first) < 65536:
            d = self._read()
            if not d:
                break
            first += d
        self.first = first
        self.eol = _eol(first)
        self.tail, self.tail_nuls = None, 0

    def _read(self) -> bytes:
        d = self._fh.read(self._block)
        if d:
            self.sha256.update(d)
            self.size += len(d)
        return d

    def lines(self):
        eol = self.eol
        rest, nuls = b"", 0                 # the partial line, without its trailing NUL run (counted in nuls)
        data, self.first = self.first, None
        while data:
            if not data.strip(b"\0"):       # only NULs: count them
                nuls += len(data)
            else:
                if len(rest) + nuls > MAX_LINE:
                    raise ArchiveError("line_size", f"a line of over {len(rest) + nuls} bytes")
                buf = rest + b"\0" * nuls + data
                parts = buf.split(eol)
                rest = parts.pop()
                if len(buf) > MAX_LINE and parts and max(map(len, parts)) > MAX_LINE:
                    raise ArchiveError("line_size", f"a line of {max(map(len, parts))} bytes")
                yield from parts
                kept = rest.rstrip(b"\0")
                rest, nuls = kept, len(rest) - len(kept)
                if len(rest) > MAX_LINE:
                    raise ArchiveError("line_size", f"a line of over {len(rest)} bytes")
            data = self._read()
        if b"\0" in rest:                   # NULs inside the tail: kept whole
            if len(rest) + nuls > MAX_LINE:
                raise ArchiveError("line_size", f"a partial last line of {len(rest) + nuls} bytes")
            self.tail, self.tail_nuls = rest + b"\0" * nuls, 0
        else:
            self.tail, self.tail_nuls = rest, nuls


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


def _trc_check(first: list, tail: bytes | None) -> None:
    """The version and columns, from the first 12 lines, and the tail if the file has no more lines than that."""
    head = b"\n".join(first[:12]) + b"\n" + (tail[:4096] if tail is not None else b"")
    ver = re.search(rb";\$FILEVERSION\s*=\s*([\d.]+)", head)
    if not ver or ver.group(1) != b"2.1":
        raise ArchiveError("trc_version", f"$FILEVERSION {ver.group(1).decode() if ver else 'missing'}")
    cols = re.search(rb";\$COLUMNS\s*=\s*([A-Za-z,]+)", head)
    if not cols or cols.group(1) != TRC_COLUMNS:
        raise ArchiveError("trc_columns", f"$COLUMNS {cols.group(1).decode() if cols else 'missing'}")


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


def _bm_record(seg: Segment, i: int, text: bytes) -> None:
    m = _BM_DATA.match(text)
    if m:
        ticks, tx, chan, aid, ext, dlc, data = _bm_fields(m)
        if data is not None:
            _add_frame(seg, i, None, ticks, chan, aid, ext, tx, dlc, data, text,
                       bm_line(seg.style, ticks, tx, chan, aid, ext, dlc, data))
            return
    m = _BM_ERR.match(text)
    if m:
        mask = m.group(7)
        seg.events.append(dict(pos=i, n=None, t=_bm_ticks(m), chan=int(m.group(6)), rtype="ERR",
                               dir="Tx" if m.group(5).lower() == b"tx" else "Rx",
                               id=int(mask, 16) if mask[:2].lower() == b"0x" else int(mask),
                               data=_hex_bytes(m.group(9).split()) or b"", text=None, line_text=text))
        return
    if _BM_DEC.match(text):
        raise ArchiveError("busmaster_dec", f"body line {i}")
    seg.residue.append((i, text))


def _bm_build(seg: Segment, out: list) -> None:
    f = seg.frames
    for j in range(seg.n_frames):
        i = f["line"][j]
        out[i] = seg.overrides.get(i) or bm_line(seg.style, f["t"][j], f["tx"][j], f["chan"][j], f["id"][j],
                                                 f["ext"][j], f["dlc"][j], f["data"][j])


# ------------------------------------------------------------------ entry points


class Stream:
    """One log file (a binary file object of the text, not gzip) read as a stream. On creation it reads the header
    (and for BUSMASTER the first ``STYLE_SAMPLE`` body lines, for the style vote) and raises :class:`ArchiveError`
    for a file it does not take. Then :meth:`next_batch` gives the body in batches; after it returns None,
    ``tail``, ``tail_nuls``, ``n_lines``, ``text_sha256`` and ``text_size`` are set. Attributes: ``fmt``,
    ``style``, ``header``, ``line`` (the next body line)."""

    def __init__(self, fh, *, block: int = BLOCK):
        self._src = LineSource(fh, block)
        first = self._src.first
        start = first.lstrip(b"\xef\xbb\xbf")[:64]
        if start.startswith(b";$FILEVERSION"):
            self.fmt, self._record = "trc21", _trc_record
        elif start.startswith(b"***BUSMASTER"):
            self.fmt, self._record = "busmaster", _bm_record
        else:
            raise ArchiveError("format", f"starts {first[:24]!r}")
        self._it = self._src.lines()
        self._ahead = deque()
        self.line = 0
        self.tail = self.tail_nuls = self.text_sha256 = self.text_size = None
        hdr = self._trc_header() if self.fmt == "trc21" else self._bm_header()
        eol = self._src.eol
        self.header = b"".join(ln + eol for ln in hdr)

    def _next(self):
        if self._ahead:
            return self._ahead.popleft()
        return next(self._it, None)

    def _take_header(self, is_body) -> list:
        hdr, size = [], 0
        while True:
            ln = self._next()
            if ln is None:
                return hdr
            if is_body(ln, len(hdr)):
                self._ahead.appendleft(ln)
                return hdr
            hdr.append(ln)
            size += len(ln)
            if size > MAX_LINE:
                raise ArchiveError("line_size", "a header of over 64 MiB")

    def _trc_header(self) -> list:
        first = []
        while len(first) < 13:
            ln = next(self._it, None)
            if ln is None:
                break
            first.append(ln)
        _trc_check(first, self._src.tail if len(first) < 13 else None)
        self._ahead.extend(first)
        self.style = {"eol": self._src.eol}
        return self._take_header(lambda ln, _h: not ln.startswith(b";"))

    def _bm_header(self) -> list:
        def is_body(ln, h):
            if _BM_DATA.match(ln) or _BM_ERR.match(ln):
                return True
            if _BM_DEC.match(ln):
                raise ArchiveError("busmaster_dec", f"header line {h}")
            return False
        hdr = self._take_header(is_body)
        sample = []
        while len(sample) < STYLE_SAMPLE:
            ln = self._next()
            if ln is None:
                break
            sample.append(ln)
        self._ahead.extend(sample)
        self.style = dict(eol=self._src.eol, **bm_style(sample))
        return hdr

    def next_batch(self, max_lines: int) -> Segment | None:
        """The next up to ``max_lines`` body lines as a :class:`Segment` (``line0`` its first line, ``n_lines``
        its line count, no header or tail), or None at the end of the file."""
        seg = Segment(self.fmt, self.style, b"", 0, line0=self.line)
        rec, i, stop = self._record, self.line, self.line + max_lines
        while i < stop:
            ln = self._next()
            if ln is None:
                break
            rec(seg, i, ln)
            i += 1
        if i == self.line:
            self._finish()
            return None
        seg.n_lines, self.line = i - self.line, i
        return seg

    def _finish(self):
        if self.tail is None:
            self.tail, self.tail_nuls = self._src.tail, self._src.tail_nuls
            self.text_sha256, self.text_size = self._src.sha256.hexdigest(), self._src.size

    @property
    def n_lines(self) -> int:
        return self.line


def split(raw: bytes) -> Segment:
    """One log file's bytes (not gzip) to a :class:`Segment`, as one :class:`Stream` batch. Raises
    :class:`ArchiveError` for a file it does not take."""
    st = Stream(io.BytesIO(raw))
    seg = st.next_batch(1 << 62)
    if seg is None:
        seg = Segment(st.fmt, st.style, b"", 0)
    else:
        st.next_batch(1)                    # None: the end, which sets the tail
    seg.header, seg.tail, seg.tail_nuls = st.header, st.tail, st.tail_nuls
    return seg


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
