"""canbench.archive in pieces (step 7): the streaming read, pieces of both order modes, bounded lines, late refusals,
the streaming verify and parity, schema version 1 files still read.

Needs pyarrow: run it with a Python that has it. Without pyarrow this file prints SKIP and exits 0.
Synthetic fixtures only (those of test_archive_lines.py and a few more), written to temp folders.

Each fixture is converted with small pieces, small batches and blocks of a few bytes (a CRLF line end split across
two blocks, NUL runs read a byte at a time), and must give exactly what the whole-file path gives.

Run standalone:
    python tests/test_archive_stream.py              # the checks
    python tests/test_archive_stream.py --can-fail   # each mutant in a child on a mutated copy of the package
"""
import gzip
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, os.environ.get("CANBENCH_MUTANT_ROOT") or str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:
    print("SKIP: pyarrow is not installed (canbench.archive needs it)")
    sys.exit(0)

from canbench.parsers import parse_file  # noqa: E402  (first: canbench.parsers imports the archive reader)
from canbench.archive import lines as L  # noqa: E402
from canbench.archive import parquet as A  # noqa: E402
from canbench.archive import reader as RD  # noqa: E402
import test_archive_lines as F  # noqa: E402

FIRST_US = 1739407918000000
BM_KW = {"first_us": FIRST_US}
CUT = b"     10         4.000 DT  2     0647 Rx -  8    00 64 64 00 64 64 04"       # a cut line that parses

FIXTURES = {
    "trc": (F.trc(), "a.trc", {}),
    "trc_lf_residue_rr": (F.trc([b"      1         0.100 RR  1     0308 Rx -  8"] + F.TRC_BODY[:2] + [b"; comment"]
                                + F.TRC_BODY[2:], eol=b"\n"), "r.trc", {}),
    "trc_tail_nuls": (F.trc(tail=b"     10         4.000 DT  1     03" + b"\0" * 300), "t.trc", {}),
    "trc_cut_frame": (F.trc(tail=CUT), "c.trc", {}),
    "trc_peak": (F.trc([b"       1       100.000 DT 1     0308 Rx - 2    01 02",
                        b"       2       100.500 ER 1        - Rx - 5    04 01 0A 00 00",
                        b"       3       101.000 DT 2 18DAF110 Rx - 8    00 11 22 33 44 55 66 77"]), "p.trc", {}),
    "bm_android": (F.bm([b"16:51:58:0300 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00"] + F.BM_ANDROID, end=F.BM_END),
                   "a.log", BM_KW),
    "bm_laptop": (F.bm(F.BM_LAPTOP, eol=b"\r\n"), "l.log", BM_KW),
    "bm_back": (F.bm([b"00:00:01:0000 Rx 1 0x308 s 1 01", b"00:00:01:0000 Rx 1 0x100 s 1 02",
                      b"00:00:01:0000 Rx 1 0x050 s 1 03", b"00:00:01:5000 Rx 1 0x308 s 1 04",
                      b"00:00:00:5000 Rx 1 0x308 s 1 05", b"00:00:02:0000 Rx 2 0x308 s 1 06",
                      b"00:00:02:0000 Rx 2 0x308 s 1 07"], tail=b"ab\0\0cd" + b"\0" * 40), "b.log", BM_KW),
    "bm_tail_only_nuls": (F.bm(F.BM_ANDROID[:3], tail=b"\0" * 513), "n.log", BM_KW),
}


def tmp():
    return Path(tempfile.mkdtemp(prefix="canbench-archive-st-"))


def src_of(key, gz=False):
    raw, name, kw = FIXTURES[key]
    p = tmp() / (name + (".gz" if gz else ""))
    p.write_bytes(gzip.compress(raw) if gz else raw)
    return raw, p, kw


def conv(key, gz=False, **opts):
    raw, src, kw = src_of(key, gz)
    out = tmp()
    summ = A.convert(src, out, "seg", **kw, **opts)
    return raw, src, out, summ


def file_order(out):
    """(meta, frames rows, events rows) in file order, without what depends on the layout."""
    meta, rows, events = A.load(out, "seg")
    return rows, events


# ------------------------------------------------------------------ the streaming read

def test_stream_batches_equal_the_whole_file_for_every_block_size():
    for key, (raw, _name, _kw) in FIXTURES.items():
        whole = L.split(raw)
        for block in (1, 2, 3, 7, 64):
            for batch in (1, 2, 5):
                st = L.Stream(io.BytesIO(raw), block=block)
                frames = {k: [] for k in L.FRAME_COLUMNS}
                events, residue, overrides, starts = [], [], {}, []
                while (seg := st.next_batch(batch)) is not None:
                    assert seg.n_lines <= batch and seg.line0 == sum(starts), (key, block, batch)
                    starts.append(seg.n_lines)
                    for k in L.FRAME_COLUMNS:
                        frames[k] += seg.frames[k]
                    events += seg.events
                    residue += seg.residue
                    overrides.update(seg.overrides)
                got = (st.header, st.style, frames, events, residue, overrides, st.tail, st.tail_nuls, st.n_lines)
                want = (whole.header, whole.style, whole.frames, whole.events, whole.residue, whole.overrides,
                        whole.tail, whole.tail_nuls, whole.n_lines)
                assert got == want, (key, block, batch)
                import hashlib
                assert st.text_sha256 == hashlib.sha256(raw).hexdigest() and st.text_size == len(raw)


def test_a_crlf_line_end_split_across_blocks():
    raw = F.bm(F.BM_LAPTOP, eol=b"\r\n")
    for block in range(1, 9):
        st = L.Stream(io.BytesIO(raw), block=block)
        assert st.style["eol"] == b"\r\n", block
        seg = st.next_batch(100)
        assert seg.n_frames == 3 and st.next_batch(1) is None and st.tail == b"", block


def test_long_lines_tails_and_headers_are_refused_and_nul_runs_are_counted():
    keep = L.MAX_LINE
    L.MAX_LINE = 1000                               # the fixture header is 557 bytes
    try:
        def code(raw, block=7):
            try:
                st = L.Stream(io.BytesIO(raw), block=block)
                while st.next_batch(10) is not None:
                    pass
            except L.ArchiveError as e:
                return e.code
            return None
        assert code(F.bm(F.BM_ANDROID)) is None and code(F.bm(F.BM_ANDROID, tail=b"y" * 900)) is None
        assert code(F.bm(F.BM_ANDROID[:2] + [b"x" * 1500] + F.BM_ANDROID[2:])) == "line_size", "a long line"
        assert code(F.bm(F.BM_ANDROID[:2] + [b"x" * 1500] + F.BM_ANDROID[2:]), block=10000) == "line_size"
        assert code(F.bm(F.BM_ANDROID[:2], tail=b"y" * 1500)) == "line_size", "a long tail"
        assert code(F.bm(F.BM_ANDROID[:2], tail=b"y" * 1500), block=10000) == "line_size", "a long tail, one block"
        assert code(F.bm(F.BM_ANDROID[:2], tail=b"ab\0cd" + b"\0" * 1500)) == "line_size", "a long tail with NULs"
        assert code(F.bm(F.BM_ANDROID[:2], head=F.BM_HEAD + b"***NOTE***\n" * 80)) == "line_size", "a long header"
        assert code(F.bm(F.BM_ANDROID[:2], tail=b"ab" + b"\0" * 5000), block=1) is None, "NULs after text: counted"
        st = L.Stream(io.BytesIO(F.bm(F.BM_ANDROID[:2], tail=b"ab" + b"\0" * 5000)), block=1)
        while st.next_batch(10) is not None:
            pass
        assert st.tail == b"ab" and st.tail_nuls == 5000
        st = L.Stream(io.BytesIO(F.bm(F.BM_ANDROID[:2], tail=b"ab\0cd" + b"\0" * 50)), block=1)
        while st.next_batch(10) is not None:
            pass
        assert st.tail == b"ab\0cd" + b"\0" * 50 and st.tail_nuls == 0, "text after a NUL: the tail kept whole"
    finally:
        L.MAX_LINE = keep


# ------------------------------------------------------------------ pieces

def test_every_fixture_in_small_pieces_rebuilds_and_verifies():
    for key in FIXTURES:
        raw, src, out0, s0 = conv(key)
        rows0, events0 = file_order(out0)
        for piece_rows in (1, 2, 3, 7):
            for batch in (1, 2):
                _raw, src, out, summ = conv(key, piece_rows=piece_rows, batch_lines=batch, block=3)
                assert A.rebuild(out, "seg") == raw, (key, piece_rows, batch)
                v = A.verify(src, out, "seg", parity=True)
                assert v["check_a"] and v["check_b"] == "PASS" and v["parity"] == "PASS", (key, piece_rows, v)
                assert file_order(out) == (rows0, events0), (key, piece_rows, batch)
                meta = A.read_meta(out, "seg")
                n = meta["n_lines"]
                assert [p["n_lines"] for p in meta["pieces"]] == [min(piece_rows, n - i)
                                                                    for i in range(0, n, piece_rows)], (key, piece_rows)
                assert summ["pieces"] == len(meta["pieces"])
                for k in ("frames", "events", "first_ts_us", "last_ts_us", "overrides", "residue", "truncated",
                          "tail_len", "tail_nuls", "tail_is_frame", "text_sha256", "source_sha256"):
                    assert summ[k] == s0[k], (key, piece_rows, k, summ[k], s0[k])


def test_each_piece_is_sorted_in_itself_and_stores_one_order_column():
    raw, src, out, summ = conv("bm_back", piece_rows=3)
    meta = A.read_meta(out, "seg")
    assert [p["order"] for p in meta["pieces"]] == ["k", "line", "k"] and summ["order"] == meta["order"] == "mixed"
    pf = pq.ParquetFile(A.paths(out, "seg")[0])
    t = pf.read().to_pylist()
    first, second, third = t[:3], t[3:6], t[6:]
    for part, order in ((first, "k"), (second, "line"), (third, "k")):
        keys = [(r["chan"], r["id"], r["ts_us"], r[order]) for r in part]
        assert keys == sorted(keys), order
        other = "line" if order == "k" else "k"
        assert all(r[other] is None for r in part) and all(r[order] is not None for r in part), order
    assert [r["k"] for r in first] == [2, 1, 0], "equal times: the rank in file order"
    _raw, _src, out1, summ1 = conv("bm_back")
    assert summ1["order"] == "line" and summ1["pieces"] == 1


def test_the_order_mode_follows_a_step_back_in_a_later_batch():
    raw, src, out, summ = conv("bm_back", batch_lines=1, piece_rows=100)
    assert summ["order"] == "line" and A.rebuild(out, "seg") == raw


def test_equal_times_across_a_piece_edge_and_pieces_of_events_only():
    body = [b"16:51:58:0000 Rx 1 0x308 s 1 01", b"16:51:58:0000 Rx 1 0x100 s 1 02",
            b"16:51:58:0000 Rx 1 0x050 s 1 03", b"***a note***", b"***a note***", b"***a note***",
            b"16:51:58:0000 Rx 1 0x050 s 1 04", b"16:51:58:0300 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00"]
    p = tmp() / "e.log"
    p.write_bytes(F.bm(body))
    for piece_rows in (1, 2, 3, 4):
        out = tmp()
        A.convert(p, out, "seg", first_us=FIRST_US, piece_rows=piece_rows)
        assert A.rebuild(out, "seg") == p.read_bytes(), piece_rows
        v = A.verify(p, out, "seg", parity=True)
        assert v == {"check_a": True, "check_b": "PASS", "frames": 4, "events": 1, "parity": "PASS"}, (piece_rows, v)


def test_pieces_over_several_row_groups():
    keep = A.RG_ROWS
    A.RG_ROWS = 2
    try:
        raw, src, out, summ = conv("bm_back", piece_rows=5)
        pf = pq.ParquetFile(A.paths(out, "seg")[0])
        assert pf.metadata.num_row_groups == 4, pf.metadata.num_row_groups      # 5 frames (2+2+1), then 2
        assert [pf.metadata.row_group(i).num_rows for i in range(4)] == [2, 2, 1, 2]
        assert A.rebuild(out, "seg") == raw and A.verify(src, out, "seg")["check_b"] == "PASS"
        body = [b"16:51:58:%04d Rx 1 0x3%02X s 1 01" % (i, i % 7) for i in range(9)]
        p = tmp() / "ev.log"
        p.write_bytes(F.bm([b"16:51:57:0000 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00"] * 5 + body))
        out = tmp()
        A.convert(p, out, "seg", first_us=FIRST_US, batch_lines=1)
        assert pq.ParquetFile(A.paths(out, "seg")[1]).metadata.num_rows == 5
        assert A.rebuild(out, "seg") == p.read_bytes()
    finally:
        A.RG_ROWS = keep


def test_gzip_with_small_blocks():
    raw, src, out, summ = conv("bm_laptop", gz=True, block=2, piece_rows=2)
    import hashlib
    assert summ["source_sha256"] == hashlib.sha256(src.read_bytes()).hexdigest() != summ["text_sha256"]
    assert A.read_meta(out, "seg")["source"]["gzip"] and A.rebuild(out, "seg") == raw
    v = A.verify(src, out, "seg", parity=True)
    assert v["check_a"] and v["check_b"] == "PASS" and v["parity"] == "PASS", v


# ------------------------------------------------------------------ refusals leave nothing

def test_a_late_refusal_leaves_no_files():
    block = [b"***[STOP LOGGING SESSION]***", b"***[START LOGGING SESSION]***",
             b"***START DATE AND TIME 8:1:2025 20:16:11:392***", b"00:00:00:0100 Rx 1 0x308 s 2 07 08"]
    p = tmp() / "two.log"
    p.write_bytes(F.bm(F.BM_ANDROID * 4 + block))
    out = tmp()
    try:
        A.convert(p, out, "seg", first_us=FIRST_US, piece_rows=3, batch_lines=2)
    except L.ArchiveError as e:
        assert e.code == "busmaster_sessions", e
    else:
        raise AssertionError("two sessions converted")
    assert list(out.iterdir()) == [], list(out.iterdir())


# ------------------------------------------------------------------ verify

def test_check_b_does_not_take_an_extra_record_the_tail_does_not_give():
    raw, src, out, summ = conv("trc_cut_frame")
    assert summ["tail_is_frame"]
    fp = A.paths(out, "seg")[0]
    kv = dict(pq.read_metadata(fp).metadata)
    meta = json.loads(kv[A.META_KEY])
    meta["tail"] = ""                                # the archive now says: no tail
    kv[A.META_KEY] = json.dumps(meta).encode()
    t = pq.read_table(fp).replace_schema_metadata({k: v for k, v in kv.items() if k != b"ARROW:schema"})
    pq.write_table(t, fp)
    v = A.verify(src, out, "seg")
    assert v["check_b"].startswith("FAIL") and not v["check_a"], v


def test_parity_finds_a_changed_archive():
    raw, src, out, summ = conv("trc")
    fp = A.paths(out, "seg")[0]
    kv = {k: v for k, v in pq.read_metadata(fp).metadata.items() if k != b"ARROW:schema"}
    t = pq.read_table(fp)
    d1 = t.column("d1").to_pylist()
    d1[0] ^= 1
    t = t.set_column(t.schema.get_field_index("d1"), "d1", pa.array(d1, pa.uint8()))
    pq.write_table(t.replace_schema_metadata(kv), fp)
    v = A.verify(src, out, "seg", parity=True)
    assert v["parity"].startswith("FAIL") and v["check_b"].startswith("FAIL"), v


def test_a_line_column_with_a_gap_is_refused():
    raw, src, out, summ = conv("bm_back")
    assert summ["order"] == "line"
    fp = A.paths(out, "seg")[0]
    kv = {k: v for k, v in pq.read_metadata(fp).metadata.items() if k != b"ARROW:schema"}
    t = pq.read_table(fp)
    ln = t.column("line").to_pylist()
    ln[ln.index(max(ln))] += 1                      # the last frame now names a line past the body
    t = t.set_column(t.schema.get_field_index("line"), "line", pa.array(ln, pa.uint32()))
    pq.write_table(t.replace_schema_metadata(kv), fp)
    try:
        A.rebuild(out, "seg")
    except ValueError as e:
        assert "covers no text" in str(e), e
    else:
        raise AssertionError("a line column with a gap rebuilt")


def test_parity_finds_an_archive_that_gives_more_records():
    raw, src, out, summ = conv("trc")
    fp = A.paths(out, "seg")[0]
    kv = {k: v for k, v in pq.read_metadata(fp).metadata.items() if k != b"ARROW:schema"}
    meta = json.loads(kv[A.META_KEY])
    meta["tail"] = (F.TRC_BODY[0] + b"\r\n").decode("latin-1")     # a whole extra record after the body
    kv[A.META_KEY] = json.dumps(meta).encode()
    pq.write_table(pq.read_table(fp).replace_schema_metadata(kv), fp)
    v = A.verify(src, out, "seg", parity=True)
    assert not v["check_a"] and v["parity"].startswith("FAIL") and "more than" in v["parity"], v


def test_the_archive_reader_imports_first():
    for mod in ("canbench.archive.reader", "canbench.archive.parquet", "canbench.parsers"):
        r = subprocess.run([sys.executable, "-B", "-c", f"import {mod}"], capture_output=True, text=True, cwd=tmp(),
                           env=dict(os.environ, PYTHONPATH=os.environ.get("CANBENCH_MUTANT_ROOT") or str(ROOT)))
        assert r.returncode == 0, (mod, r.stderr[-300:])


def test_temp_files_go_to_tmp_dir_and_are_removed():
    raw, src, out, summ = conv("bm_android")
    td = tmp()
    g = RD.ArchiveParser().parse_file(A.paths(out, "seg")[0], tmp_dir=td)
    next(g)
    assert [p.name[:len(RD.TEMP_PREFIX)] for p in td.iterdir()] == [RD.TEMP_PREFIX]
    g.close()
    assert list(td.iterdir()) == []
    keep = tempfile.tempdir
    tempfile.tempdir = str(td / "no-such-folder")  # the default would fail: tmp_dir must be the one used
    try:
        v = A.verify(src, out, "seg", parity=True, tmp_dir=td)
    finally:
        tempfile.tempdir = keep
    assert v["parity"] == "PASS" and list(td.iterdir()) == []


# ------------------------------------------------------------------ schema version 1

def as_version_1(out):
    """Rewrite a one-piece version 2 archive as version 1 wrote it: one order column, no pieces, schema 1."""
    fp = A.paths(out, "seg")[0]
    meta = A.read_meta(out, "seg")
    assert len(meta["pieces"]) == 1
    meta.pop("pieces")
    meta.pop("piece_rows")
    meta["schema"] = 1
    t = pq.read_table(fp)
    t = t.drop_columns(["line" if meta["order"] == "k" else "k"])
    pq.write_table(t.replace_schema_metadata({A.META_KEY: json.dumps(meta).encode()}), fp)


def test_a_version_1_archive_still_reads_and_verifies():
    for key in ("trc", "bm_back", "trc_lf_residue_rr"):
        raw, src, out, summ = conv(key)
        want = file_order(out)
        as_version_1(out)
        assert "pieces" not in A.read_meta(out, "seg")
        assert file_order(out) == want and A.rebuild(out, "seg") == raw, key
        v = A.verify(src, out, "seg", parity=True)
        assert v["check_a"] and v["check_b"] == "PASS" and v["parity"] == "PASS", (key, v)
        fp = A.paths(out, "seg")[0]
        assert list(parse_file(fp, utc=True, include_events=True)) and RD.ArchiveParser().start(fp) is not None


# ------------------------------------------------------------------ runner and can-fail

MUTANTS = [
    ("archive/lines.py", "        while len(first) < 65536:", "        if len(first) < 65536:"),
    ("archive/lines.py", "                if len(buf) > MAX_LINE and parts and max(map(len, parts)) > MAX_LINE:",
     "                if False:"),
    ("archive/lines.py", "                if len(rest) > MAX_LINE:", "                if False:"),
    ("archive/lines.py", "            if len(rest) + nuls > MAX_LINE:\n                raise ArchiveError(\"line_size\", f\"a partial",
     "            if False:\n                raise ArchiveError(\"line_size\", f\"a partial"),
    ("archive/lines.py", "            if size > MAX_LINE:", "            if False:"),
    ("archive/lines.py", "            self.tail, self.tail_nuls = rest + b\"\\0\" * nuls, 0", "            self.tail, self.tail_nuls = rest, nuls"),
    ("archive/lines.py", "                self._ahead.appendleft(ln)", "                pass"),
    ("archive/lines.py", "        self._ahead.extend(sample)", "        pass"),
    ("archive/lines.py", "        rec, i, stop = self._record, self.line, self.line + max_lines",
     "        rec, i, stop = self._record, self.line, self.line + max_lines + 1"),
    ("archive/lines.py", "        seg.n_lines, self.line = i - self.line, i", "        seg.n_lines, self.line = i - self.line, i - 1"),
    ("archive/lines.py", "            self.sha256.update(d)", "            pass"),
    ("archive/parquet.py", "        self.prev, self.pk, self.ordered = prev, pk, ordered", "        self.prev, self.pk = prev, pk"),
    ("archive/parquet.py", "        self.prev, self.pk, self.ordered = prev, pk, ordered", "        self.ordered = ordered"),
    ("archive/parquet.py", "        other = \"line\" if self.ordered else \"k\"", "        other = \"k\" if self.ordered else \"line\""),
    ("archive/parquet.py", "        t = t.set_column(t.schema.get_field_index(other), schema.field(other), pa.nulls(t.num_rows, pa.uint32()))",
     "        pass"),
    ("archive/parquet.py", "                    seg = st.next_batch(min(batch_lines, piece_rows - piece.n_lines))",
     "                    seg = st.next_batch(batch_lines)"),
    ("archive/parquet.py", "                        if tb[\"t_first\"] is None:", "                        if True:"),
    ("archive/parquet.py", "                            ev_buf, ev_n = [], 0", "                            ev_n = 0"),
    ("archive/parquet.py", "    t = t.sort_by([(\"ts_us\", \"ascending\"), (\"k\", \"ascending\")]) if order == \"k\" else t.sort_by(\"line\")",
     "    t = t.sort_by([(\"ts_us\", \"ascending\")]) if order == \"k\" else t.sort_by(\"line\")"),
    ("archive/parquet.py", "            fr[\"n\"] = None if no is None else no + p", "            fr[\"n\"] = no"),
    ("archive/parquet.py", "            p.unlink(missing_ok=True)", "            pass"),
    ("archive/parquet.py", "        order = \"mixed\" if len(modes) > 1 else (modes.pop() if modes else \"k\")",
     "        order = modes.pop() if modes else \"k\""),
    ("archive/parquet.py", "            if fr is None or (fr[\"line\"] is not None and fr[\"line\"] != p):",
     "            if fr is None:"),
    ("archive/parquet.py", "        src_sha = _file_sha256(src) if gz else text_sha", "        src_sha = text_sha"),
    ("archive/parquet.py", "    if specs is None:", "    if False:"),
    ("archive/parquet.py", "            if next(b, None) is not None:", "            if False:"),
    ("archive/parquet.py", "        b = ArchiveParser().parse_file(fp, tmp_dir=tmp_dir, **opts)",
     "        b = ArchiveParser().parse_file(fp, **opts)"),
    ("archive/parquet.py", "        if n_extra > 1 or [_no_time(x) for x in extra] != [_no_time(x) for x in alone]:", "        if n_extra > 1:"),
    ("archive/parquet.py", "    if n_extra:", "    if False:"),
    ("parsers/autodetect.py", "from ..archive import reader as _archive_reader",
     "from ..archive.reader import ArchiveParser, is_archive\nfrom ..archive import reader as _archive_reader"),
    ("archive/reader.py", "        tmpdir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX, dir=tmp_dir))",
     "        tmpdir = Path(tempfile.mkdtemp(prefix=TEMP_PREFIX))"),
]


def run_all(verbose=True):
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                if verbose:
                    print(f"PASS {name}")
            except Exception as e:                  # noqa: BLE001
                failed.append(name)
                if verbose:
                    print(f"FAIL {name}: {type(e).__name__}: {e}")
    return failed


def can_fail():
    control = run_all(verbose=False)
    print(f"control: {'PASS' if not control else 'FAIL ' + ', '.join(control)}")
    if control:
        return 1
    survived = 0
    for i, (rel, old, new) in enumerate(MUTANTS, 1):
        tmpd = Path(tempfile.mkdtemp(prefix="canbench-archive-st-mutant-"))
        try:
            shutil.copytree(ROOT / "canbench", tmpd / "canbench", ignore=shutil.ignore_patterns("__pycache__"))
            path = tmpd / "canbench" / rel
            src = path.read_text()
            assert src.count(old) == 1, f"mutant anchor not unique in {rel}: {old!r} ({src.count(old)})"
            path.write_text(src.replace(old, new))
            r = subprocess.run([sys.executable, "-B", __file__], env=dict(os.environ, CANBENCH_MUTANT_ROOT=str(tmpd)),
                               capture_output=True, text=True, timeout=600)
            failed = [ln.split()[1].rstrip(":") for ln in r.stdout.splitlines() if ln.startswith("FAIL ")]
            if r.returncode and not failed:
                failed = [f"rc {r.returncode}"]
        finally:
            shutil.rmtree(tmpd, ignore_errors=True)
        print(f"mutant {i:2d} {rel}: {'caught by ' + failed[0] if failed else 'SURVIVED'}  ({old.strip()[:50]!r})")
        survived += not failed
    print(f"{len(MUTANTS)} mutants, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    if "--can-fail" in sys.argv:
        sys.exit(can_fail())
    sys.exit(1 if run_all() else 0)
