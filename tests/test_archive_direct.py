"""canbench.archive.direct: parse_file() on an archive from the Parquet columns gives the text parse's records, float
for float, for every option, every fixture and every piece size; the rebuild path (via_text=True) gives the same;
ids as column filters; mark_inferred_errors; utc from each row; the files read through the rebuild.

Needs pyarrow and numpy (run it with a Python that has them). Without pyarrow this file prints SKIP and exits 0.
Synthetic fixtures only, written to temp folders.

Run standalone:
    python tests/test_archive_direct.py              # the checks
    python tests/test_archive_direct.py --can-fail   # each mutant in a child on a mutated copy of the package
"""
import itertools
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
    import pyarrow  # noqa: F401
except ImportError:
    print("SKIP: pyarrow is not installed (canbench.archive needs it)")
    sys.exit(0)

import canbench.parsers  # noqa: E402,F401  (first, as a caller imports it)
from canbench.archive import direct as D  # noqa: E402
from canbench.archive import parquet as A  # noqa: E402
from canbench.archive import reader as RD  # noqa: E402
from canbench.parsers import parse_file  # noqa: E402
import test_archive_lines as F  # noqa: E402

FIRST_US = 1739407918000000
BM_KW = {"first_us": FIRST_US}
INNO_HEAD = F.BM_HEAD.replace(b"***CHANNEL 1 - Innomaker - 500000 bps***",
                              b"***CHANNEL 1 - Innomaker - 500000 bps***\n***CHANNEL 2 - Kvaser - 500000 bps***")
CUT = b"     10         4.000 DT  2     0308 Rx -  8    00 64 64 00 64 64 04"            # a cut line that parses

FIXTURES = {
    "trc": (F.trc(), "a.trc", {}),
    "trc_event_first": (F.trc([b"      1         0.100 ER  1        - Rx -  5    04 01 0A 00 00"] + F.TRC_BODY), "e.trc", {}),
    "trc_rr_residue": (F.trc([b"      1         0.100 RR  1     0308 Rx -  8"] + F.TRC_BODY[:2] + [b"; comment",
                              b"garbage that is no record", b"      3         0.300 XL  1     0308 Rx -  8"]
                             + F.TRC_BODY[2:], eol=b"\n"), "r.trc", {}),
    "trc_negative": (F.trc([b"      1        -1.500 DT  1     0308 Rx -  1    01",
                            b"      2        -0.500 DT  2 18DAF110 Rx -  1    02",
                            b"      3         0.000 DT  1     0308 Rx -  1    03"], eol=b"\n"), "n.trc", {}),
    "trc_peak_layout": (F.trc([b"       1       100.000 DT 1     0308 Rx - 2    01 02",
                               b"      2       100.5 DT  1     0308 Rx -  2    03 04",
                               b"       3       100.700 ER 1        - Rx - 5    04 01 0A 00 00",
                               b"      4       101.000 DT  1     0308 Rx -  0    ",
                               b"       5       101.500 DT 2 18DAF110 Rx - 8    00 11 22 33 44 55 66 77"]), "p.trc", {}),
    # 0.009 ms: (9 / 1000) / 1000.0 is 8.999999999999999e-06, as the parser computes it, and 9 / 1e6 is 9e-06.
    "trc_fine": (F.trc([b"      1         0.000 DT  1     0308 Rx -  1    01",
                        b"      2         0.009 DT  1     0308 Rx -  1    02"]), "f.trc", {}),
    "trc_cut_frame": (F.trc(tail=CUT), "c.trc", {}),
    "trc_tail_nuls": (F.trc(tail=b"     10         4.000 DT  1     03" + b"\0" * 300), "t.trc", {}),
    "trc_back": (F.trc([b"      1         5.000 DT  1     0308 Rx -  1    01",
                        b"      2         4.000 DT  1     0100 Rx -  1    02",
                        b"      3         6.000 DT  2 18DAF110 Rx -  1    03",
                        b"      4         3.000 DT  1     0308 Rx -  1    04"]), "b.trc", {}),
    "bm_android": (F.bm([b"16:51:58:0300 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00"] + F.BM_ANDROID, end=F.BM_END),
                   "a.log", BM_KW),
    "bm_laptop": (F.bm(F.BM_LAPTOP, eol=b"\r\n"), "l.log", BM_KW),
    "bm_wrap": (F.bm([b"23:59:58:0000 Rx 1 0x308 s 1 01", b"23:59:59:5000 Rx 1 0x100 s 1 02",
                      b"23:59:59:9000 Rx 2 0x18DAF110 x 1 03", b"00:00:00:1000 Rx 1 0x100 s 1 04",
                      b"00:00:00:2000 Rx 1 0x308 s 1 05", b"23:59:59:9500 Rx 1 0x100 s 1 06",
                      b"00:00:00:3000 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00",
                      b"00:00:01:0000 Rx 2 0x18DAF110 x 1 07"], eol=b"\r\n"), "w.log", BM_KW),
    "bm_negative_layout": (F.bm([b"00:00:00:-500 Rx 1 0x308 s 1 01", b"-1:-2:-3:-004 Rx 1 0x308 s 1 02",
                                 b"00:00:01:0000 Rx 2 0x18DAF110 x 1 03", b"00:00:01:0001 Rx 1 0x0308 s 1 04",
                                 b"-01:-02:-03:-0004 Rx 1 0x308 s 1 05", b"00:00:01:0500 Tx 1 0x7F4 s 0",
                                 b"00:00:01:0600 Rx 1 0x100 s 8 01 02 03", b"00:00:01:0700 Rx 1 0x100 s 2 01 02 03",
                                 # mixed signs: 1.0 + -500 * 0.0001 is 0.95, the re-formatted 00:00:00:9500 gives
                                 # 0.9500000000000001, so only the text gives the parser's float
                                 b"00:00:01:-500 Rx 1 0x308 s 1 06"]),
                           "g.log", BM_KW),
    "bm_back_tail": (F.bm([b"00:00:01:0000 Rx 1 0x308 s 1 01", b"00:00:01:0000 Rx 1 0x100 s 1 02",
                           b"00:00:01:5000 Rx 1 0x308 s 1 04", b"00:00:00:5000 Rx 1 0x308 s 1 05",
                           b"***HEX***", b"00:00:02:0000 Rx 2 0x18DAF110 x 1 06"],
                          tail=b"00:00:03:0000 Rx 1 0x308 s 2 0A"), "b.log", BM_KW),
    "bm_err_only_first": (F.bm([b"00:00:00:9000 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00",
                                b"00:00:01:0000 Rx 1 0x308 s 1 01"]), "r.log", BM_KW),
    "bm_inferred": (F.bm([b"16:51:58:0000 Rx 1 0x004 s 8 00 04 00 00 00 00 00 00",
                          b"16:51:58:0100 Rx 1 0x004 s 8 12 34 56 78 9A BC DE F0",
                          b"16:51:58:0200 Rx 1 0x308 s 2 01 02",
                          b"16:51:58:0250 Rx 2 0x000 s 4 00 00 05 00",
                          b"16:51:58:0300 Rx 1 0x00C s 8 00 04 00 00 00 00 00 00",
                          b"16:51:58:0400 Rx 1 0x00C s 8 00 00 00 00 00 00 00 00",     # all zero, but 0x00C fails:
                          b"16:51:58:0500 Rx 1 0x00C s 8 FF FF FF FF FF FF FF FF"],    # not marked
                    head=INNO_HEAD),
                    "i.log", BM_KW),
    "bm_inferred_after_fix": (F.bm([b"16:51:58:0000 Rx 1 0x004 s 8 00 04 00 00 00 00 00 00",
                                    b"16:51:58:0100 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00",
                                    b"16:51:58:0250 Rx 2 0x000 s 4 00 00 05 00"], head=INNO_HEAD), "j.log", BM_KW),
    "bm_not_innomaker": (F.bm([b"16:51:58:0000 Rx 1 0x004 s 8 00 04 00 00 00 00 00 00",
                               b"16:51:58:0250 Rx 2 0x000 s 4 00 00 05 00"],
                              head=INNO_HEAD.replace(b"Innomaker", b"PEAK")), "k.log", BM_KW),
    # a START DATE AND TIME the parser reads (two-digit month), so absolute adds its 16:51:57
    "bm_start_read": (F.bm(F.BM_ANDROID[:3], head=F.BM_HEAD.replace(b"12:2:2025", b"12:02:2025")), "s.log", BM_KW),
    "bm_no_records": (F.bm([], end=F.BM_END), "z.log", BM_KW),
}
NO_CHECK_B = {"bm_wrap"}
IDS = [None, ({0x308}, None), ({0x308, 0x18DAF110}, {0x18DAF110}), ({0x308, 0x100}, {0x100}), ({0x999}, None)]


def option_grid():
    for absolute, events, errors, ids in itertools.product((False, True), (False, True), (False, True), IDS):
        o = {}
        if absolute:
            o["absolute"] = True
        if events:
            o["include_events"] = True
        if errors:
            o["include_errors"] = True
        if ids is not None:
            o["ids"] = ids[0]
            if ids[1] is not None:
                o["clock_ids"] = ids[1]
        yield o


def tmp():
    return Path(tempfile.mkdtemp(prefix="canbench-archive-di-"))


def pair(key, **opts):
    raw, name, kw = FIXTURES[key]
    src = tmp() / name
    src.write_bytes(raw)
    out = tmp()
    A.convert(src, out, "seg", **kw, **opts)
    # A midnight wrap fails check B (ts_us has no day wrap, while the relative parse adds a day), so no archive has
    # one; bm_wrap still checks that the reader applies the parser's rollover rule as the parser does.
    assert A.verify(src, out, "seg")["check_b"].startswith("FAIL" if key in NO_CHECK_B else "PASS"), key
    return src, out, A.paths(out, "seg")[0]


def direct(fp, **opts):
    return list(RD.ArchiveParser().parse_file(fp, **opts))


def text_parse(src, **opts):
    try:
        return list(parse_file(src, **opts))
    except ValueError as e:
        return ("ValueError", str(e))


def archive_parse(fp, **opts):
    try:
        return direct(fp, **opts)
    except ValueError as e:
        return ("ValueError", str(e))


def same(a, b):
    """Equal records with the same float times (CANFrame equality compares times with ==, so this is exact)."""
    if isinstance(a, tuple) or isinstance(b, tuple):
        return isinstance(a, tuple) and isinstance(b, tuple)
    return a == b and [r.timestamp for r in a] == [r.timestamp for r in b] and \
        [type(r) for r in a] == [type(r) for r in b]


# ------------------------------------------------------------------ parity

def test_every_option_on_every_fixture_and_piece_size_is_the_text_parse():
    for key in FIXTURES:
        src = None
        for piece_rows in (1, 2, 3, A.PIECE_ROWS):
            src, _out, fp = pair(key, piece_rows=piece_rows, batch_lines=2)
            for opts in option_grid():
                want = text_parse(src, **opts)
                got = archive_parse(fp, **opts)
                assert same(got, want), f"{key} pieces of {piece_rows} {opts}:\n want {want}\n got  {got}"


def test_utc_is_each_rows_ts_us_and_the_rebuild_path_agrees():
    for key in FIXTURES:
        if key.startswith(("trc_cut", "trc_tail", "bm_back_tail")):
            continue
        for piece_rows in (1, A.PIECE_ROWS):
            _src, _out, fp = pair(key, piece_rows=piece_rows)
            for opts in option_grid():
                if opts.get("absolute"):
                    continue
                a = direct(fp, utc=True, **opts)
                b = direct(fp, utc=True, via_text=True, **opts)
                assert same(a, b), f"{key} {piece_rows} {opts}:\n direct {a}\n text   {b}"


def test_utc_refuses_a_record_of_the_partial_last_line_on_both_paths():
    for key in ("trc_cut_frame", "bm_back_tail"):
        _src, _out, fp = pair(key)
        for via_text in (False, True):
            try:
                direct(fp, utc=True, via_text=via_text)
            except ValueError as e:
                assert "ts_us" in str(e), (key, via_text, e)
            else:
                raise AssertionError(f"{key} via_text={via_text}: utc gave the partial last line a time")
        assert len(direct(fp)) == len(direct(fp, via_text=True)), key


def test_inferred_errors_on_both_paths():
    for key, want in (("bm_inferred", [True, False, False, True, True, False, False]),
                      ("bm_inferred_after_fix", [False, True]), ("bm_not_innomaker", [False, True])):
        src, _out, fp = pair(key)
        for opts in ({}, {"include_events": True}, {"include_errors": True}, {"ids": {0x004, 0x000}}):
            ref = list(parse_file(src, mark_inferred_errors=True, **opts))
            for via_text in (False, True):
                got = direct(fp, mark_inferred_errors=True, via_text=via_text, **opts)
                assert same(got, ref) and [getattr(r, "inferred_error", None) for r in got] == \
                    [getattr(r, "inferred_error", None) for r in ref], (key, opts, via_text, got, ref)
            if not opts:
                assert [r.inferred_error for r in ref] == want, (key, ref)
    _src, _out, fp = pair("trc")
    assert not any(r.inferred_error for r in direct(fp, mark_inferred_errors=True))


def test_the_direct_reader_writes_no_temp_file():
    src, _out, fp = pair("trc")
    keep = tempfile.tempdir
    tempfile.tempdir = str(tmp() / "no-such-folder")        # the rebuild path would fail to make its temp folder
    try:
        assert same(direct(fp, include_events=True), list(parse_file(src, include_events=True)))
    finally:
        tempfile.tempdir = keep


def test_a_ts_us_off_the_busmaster_tick_grid_is_refused():
    import pyarrow.compute as pc
    import pyarrow.parquet as pq
    _src, out, fp = pair("bm_android")
    kv = {k: v for k, v in pq.read_metadata(fp).metadata.items() if k != b"ARROW:schema"}
    t = pq.read_table(fp)
    t = t.set_column(0, "ts_us", pc.add(t.column("ts_us"), 1)).replace_schema_metadata(kv)
    pq.write_table(t, fp)
    try:
        direct(fp)
    except ValueError as e:
        assert "tick grid" in str(e), e
    else:
        raise AssertionError("a ts_us 1 us off the tick grid was read")


def test_ids_skip_row_groups_without_them():
    keep = A.RG_ROWS
    A.RG_ROWS = 2
    try:
        src, _out, fp = pair("bm_wrap")
    finally:
        A.RG_ROWS = keep
    import pyarrow.parquet as pq
    pf = pq.ParquetFile(fp)
    groups = list(range(pf.metadata.num_row_groups))
    assert len(groups) >= 3, groups
    kept = D._groups_with(pf, groups, [0x18DAF110])
    assert 0 < len(kept) < len(groups), (kept, groups)
    assert D._groups_with(pf, groups, [0x050]) == [], "an id below every group"
    for ids in ({0x18DAF110}, {0x308, 0x18DAF110}, {0x050}):
        assert same(direct(fp, ids=ids), list(parse_file(src, ids=ids))), ids


# ------------------------------------------------------------------ a body line that changes the parser's state

def test_a_body_line_that_changes_the_parser_state_is_read_in_its_place():
    cases = [
        (F.trc(F.TRC_BODY[:3] + [b";$STARTTIME=46339.5"] + F.TRC_BODY[3:]), "s.trc", {}),
        (F.trc(F.TRC_BODY[:3] + [b";$COLUMNS=N,O,T,B,I,d,R,L,D"] + F.TRC_BODY[3:]), "c.trc", {}),
        (F.trc(F.TRC_BODY[:3] + [b";$FILEVERSION=2.1"] + F.TRC_BODY[3:]), "v.trc", {}),
        (F.bm(F.BM_ANDROID[:2] + [b"***DEC***"] + F.BM_ANDROID[4:]), "d.log", BM_KW),
    ]
    converted = []
    for raw, name, kw in cases:
        src = tmp() / name
        src.write_bytes(raw)
        out = tmp()
        try:
            A.convert(src, out, "seg", **kw)
        except ValueError:
            continue                                   # the converter refuses it: nothing to read
        converted.append(name)
        fp = A.paths(out, "seg")[0]
        for opts in option_grid():
            assert same(archive_parse(fp, **opts), text_parse(src, **opts)), (name, opts)
    assert converted == ["s.trc", "c.trc", "v.trc"], converted
    # Row groups of 2 rows: with ids, a piece with a comment line reads every group (the line of each frame row
    # needs them all), so the frames of other groups do not shift the comment's place.
    src = tmp() / "s.trc"
    src.write_bytes(cases[0][0])
    keep = A.RG_ROWS
    A.RG_ROWS = 2
    try:
        out = tmp()
        A.convert(src, out, "seg")
    finally:
        A.RG_ROWS = keep
    fp = A.paths(out, "seg")[0]
    for ids in ({0x308}, {0x123}, {0x18DAF110}):
        for absolute in (False, True):
            assert same(archive_parse(fp, ids=ids, absolute=absolute), text_parse(src, ids=ids, absolute=absolute)), \
                (ids, absolute)


def test_a_version_1_archive_reads_directly():
    import test_archive_stream as S
    for key in ("trc_back", "bm_wrap", "trc_peak_layout"):
        src, out, fp = pair(key)
        S.as_version_1(out)
        for opts in ({}, {"absolute": True, "include_events": True}, {"ids": {0x308}}):
            assert same(direct(fp, **opts), list(parse_file(src, **opts))), (key, opts)


# ------------------------------------------------------------------ runner and can-fail

MUTANTS = [
    ("archive/direct.py", "        return (t.astype(np.float64) / 1000.0) / 1000.0", "        return t.astype(np.float64) / 1e6"),
    ("archive/direct.py", "        s = np.abs(t) // 10000 * np.sign(t)", "        s = t // 10000"),
    ("archive/direct.py", "        return s.astype(np.float64) + (t - s * 10000).astype(np.float64) * 0.0001",
     "        return t.astype(np.float64) * 0.0001"),
    ("archive/direct.py", "            self.t_origin = float(off[0])", "            self.t_origin = 0.0"),
    ("archive/direct.py", "            return self.day_seconds + off\n", "            return off\n"),
    ("archive/direct.py", "            return self.session_epoch + rel\n", "            return rel\n"),
    ("archive/direct.py", "        steps = np.cumsum(rel < prev - BM._ROLLOVER_BACKSTEP)", "        steps = np.cumsum(rel < prev - 0.0)"),
    ("archive/direct.py", "        prev[0] = self.prev_rel", "        prev[0] = rel[0]"),
    ("archive/direct.py", "        self.day_offset = float(day[-1])", "        pass"),
    ("archive/direct.py", "        self.prev_rel = float(rel[-1])", "        pass"),
    ("archive/direct.py", "        return rel + day - self.t_origin", "        return rel - self.t_origin"),
    ("archive/direct.py", "            if rel_time < self.prev_rel - BM._ROLLOVER_BACKSTEP:\n                own_day += 86400.0",
     "            if False:\n                own_day += 86400.0"),
    ("archive/direct.py", "            return None if self.t_origin is None else offset - self.t_origin",
     "            return offset - (self.t_origin or 0.0)"),
    ("archive/direct.py", "        self.length = written if fmt == \"trc21\" else np.minimum(written, self.dlc)",
     "        self.length = written"),
    ("archive/direct.py", "    return t.sort_by([(\"ts_us\", \"ascending\"), (\"k\", \"ascending\")]) if order == \"k\" else t.sort_by(\"line\")",
     "    return t.sort_by([(\"ts_us\", \"ascending\")]) if order == \"k\" else t.sort_by(\"line\")"),
    ("archive/direct.py", "                    pos = pos[keep.to_numpy(zero_copy_only=False)]", "                    pass"),
    ("archive/direct.py", "        t = src.frames(k, ids_sorted if ids_sorted is not None and not piece_evs else None)",
     "        t = src.frames(k, ids_sorted)"),
    ("archive/direct.py", "        cuts.sort(key=lambda c: (c[0], c[1]))", "        cuts.sort(key=lambda c: (c[0], -c[1]))"),
    ("archive/direct.py", "                a = i + 1", "                a = i"),
    ("archive/direct.py", "            cuts += [(i, 1, None) for i in blk.verbatim]", "            pass"),
    ("archive/direct.py", "        if kind == \"frame\" or (kind == \"event\" and self.include_events):",
     "        if kind == \"frame\" or kind == \"event\":"),
    ("archive/direct.py", "            if self.include_errors:\n                return [BM._error_frame(m, ts, self.hex_mode)]",
     "            if True:\n                return [BM._error_frame(m, ts, self.hex_mode)]"),
    ("archive/direct.py", "    if tail:\n        for line in _text_lines(tail):", "    if False:\n        for line in _text_lines(tail):"),
    ("archive/direct.py", "            if ts_us is None:\n                raise", "            if False:\n                raise"),
    ("archive/direct.py", "            ts = blk.ts_us[a:b].astype(np.float64) / 1e6", "            pass"),
    ("archive/direct.py", "        tsa = blk.ts_us[a:b].astype(np.float64) / 1e6 if utc else np.array(ts, dtype=np.float64)",
     "        tsa = np.array(ts, dtype=np.float64)"),
    ("archive/direct.py", "        yield CANFrame(int(blk.ts_us[i]) / 1e6 if utc else s,", "        yield CANFrame(s,"),
    ("archive/direct.py", "            groups = _groups_with(self.pf, groups, ids)", "            groups = groups[:1]"),
    ("archive/direct.py", "                t = t.filter(keep)", "                pass"),
    ("archive/direct.py", "        if st is None or not st.has_min_max or any(st.min <= i <= st.max for i in ids):",
     "        if st is None or not st.has_min_max or any(st.min < i <= st.max for i in ids):"),
    ("archive/direct.py", "                    mask[np.array([e[\"pos\"] for e in piece_all], dtype=np.int64) - sp[\"line0\"]] = False",
     "                    mask[:len(piece_all)] = False"),
    ("archive/direct.py", "            clocked = arb_kept in self.clock_set", "            clocked = True"),
    ("archive/direct.py", "            clocked = rec.arbitration_id in self.clock_set", "            clocked = True"),
    ("archive/reader.py", "            if src.has_err():", "            if False:"),
    ("archive/reader.py", "            yield from D.records(src, include_errors=True, ids=INFERRED_ERROR_IDS)",
     "            yield from D.records(src, include_errors=True, ids={0x004})"),
    ("archive/parquet.py", "    q, r = divmod(ts - tb[\"first_us\"], tb[\"unit_us\"])\n    if r.any():",
     "    q, r = divmod(ts - tb[\"first_us\"], tb[\"unit_us\"])\n    if False:"),
    ("parsers/inferred_errors.py", "    if not _innomaker_named(adapters):\n        return None",
     "    if False:\n        return None"),
    ("parsers/busmaster.py", "        return _channel_adapters(io.StringIO(text, newline=None))", "        return {}"),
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
        tmpd = Path(tempfile.mkdtemp(prefix="canbench-archive-di-mutant-"))
        try:
            shutil.copytree(ROOT / "canbench", tmpd / "canbench", ignore=shutil.ignore_patterns("__pycache__"))
            path = tmpd / "canbench" / rel
            src = path.read_text()
            assert src.count(old) == 1, f"mutant anchor not unique in {rel}: {old!r} ({src.count(old)})"
            path.write_text(src.replace(old, new))
            r = subprocess.run([sys.executable, "-B", __file__], env=dict(os.environ, CANBENCH_MUTANT_ROOT=str(tmpd)),
                               capture_output=True, text=True, timeout=900)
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
