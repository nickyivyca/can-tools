"""canbench.archive.reader: parse_file() on an archive pair yields what parse_file() on the original yields, for every
option; utc=True; the start; replay and read_messages on an archive; load_ids(); the temp file always removed.

Needs pyarrow (run it with a Python that has it). Without it this file prints SKIP and exits 0. Synthetic fixtures
only (those of test_archive_lines.py and test_archive_parquet.py), written to temp folders.

Run standalone:
    python tests/test_archive_reader.py              # the checks
    python tests/test_archive_reader.py --can-fail   # each mutant in a child on a mutated copy of the package
"""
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

from canbench import logio, replay  # noqa: E402
from canbench.archive import parquet as A  # noqa: E402
from canbench.archive import reader as RD  # noqa: E402
from canbench.parsers import CANFrame, detect_format, parse_file  # noqa: E402
import test_archive_lines as F  # noqa: E402

FIRST_US = 1739407918000000
INNO_HEAD = F.BM_HEAD.replace(b"***CHANNEL 1 - Innomaker - 500000 bps***",
                              b"***CHANNEL 1 - Innomaker - 500000 bps***\n***CHANNEL 2 - Kvaser - 500000 bps***")

FIXTURES = {
    "trc": (F.trc(), "a.trc", {}),
    "trc_rr_first": (F.trc([b"      1         0.100 RR  1     0308 Rx -  8"] + F.TRC_BODY), "r.trc", {}),
    "trc_peak": (F.trc([b"       1       100.000 DT 1     0308 Rx - 2    01 02",
                        b"       2       100.500 ER 1        - Rx - 5    04 01 0A 00 00",
                        b"       3       101.000 DT 2 18DAF110 Rx - 8    00 11 22 33 44 55 66 77"]), "p.trc", {}),
    "bm_android": (F.bm([b"16:51:58:0300 Rx 1 0x20000004 ERR 8 00 00 08 00 00 00 00 00"] + F.BM_ANDROID, end=F.BM_END),
                   "a.log", {"first_us": FIRST_US}),
    "bm_laptop": (F.bm(F.BM_LAPTOP, eol=b"\r\n"), "l.log", {"first_us": FIRST_US}),
    "bm_inferred": (F.bm([b"16:51:58:0000 Rx 1 0x004 s 8 00 04 00 00 00 00 00 00",
                          b"16:51:58:0100 Rx 1 0x004 s 8 12 34 56 78 9A BC DE F0",
                          b"16:51:58:0200 Rx 1 0x308 s 2 01 02",
                          b"16:51:58:0300 Rx 1 0x00C s 8 00 04 00 00 00 00 00 00"], head=INNO_HEAD),
                    "i.log", {"first_us": FIRST_US}),
}
OPTIONS = [{}, {"include_events": True}, {"include_errors": True}, {"absolute": True},
           {"absolute": True, "include_events": True}, {"ids": {0x308}}, {"ids": {0x308, 0x18DAF110}, "clock_ids": {0x18DAF110}},
           {"mark_inferred_errors": True}, {"mark_inferred_errors": True, "include_events": True}]


def tmp():
    return Path(tempfile.mkdtemp(prefix="canbench-archive-rd-"))


def pair(key):
    raw, name, kw = FIXTURES[key]
    src = tmp() / name
    src.write_bytes(raw)
    out = tmp()
    A.convert(src, out, "seg", **kw)
    return src, A.paths(out, "seg")


def temp_dirs():
    return {p for p in Path(tempfile.gettempdir()).iterdir() if p.name.startswith(RD.TEMP_PREFIX)}


# ------------------------------------------------------------------ parity

def test_parse_file_on_an_archive_is_the_original_parse_for_every_option():
    for key in FIXTURES:
        src, (fp, ep) = pair(key)
        for opts in OPTIONS:
            want = list(parse_file(src, **opts))
            for via_text in (False, True):                  # the direct reader and the rebuild path
                got = list(RD.ArchiveParser().parse_file(fp, via_text=via_text, **opts))
                assert got == want, f"{key} {opts} via_text={via_text}:\n want {want}\n got  {got}"
                assert [r.timestamp for r in got] == [r.timestamp for r in want], (key, opts, via_text)
            assert list(parse_file(fp, **opts)) == want, (key, opts)
        assert list(parse_file(ep)) == list(parse_file(src)), f"{key}: the events file names the segment too"


def test_inferred_errors_are_marked_on_an_archive():
    src, (fp, _ep) = pair("bm_inferred")
    for via_text in (False, True):
        marks = [r.inferred_error for r in RD.ArchiveParser().parse_file(fp, mark_inferred_errors=True,
                                                                         via_text=via_text)]
        assert marks == [True, False, False, True], (via_text, marks)


def test_detect_format_and_a_misnamed_parquet_file():
    _src, (fp, _ep) = pair("trc")
    assert isinstance(detect_format(fp), RD.ArchiveParser)
    odd = tmp() / "x.parquet"
    shutil.copy(fp, odd)
    try:
        list(parse_file(odd))
    except ValueError as e:
        assert "archive pair" in str(e), e
    else:
        raise AssertionError("a misnamed Parquet file parsed")


# ------------------------------------------------------------------ utc

def test_utc_on_an_archive_is_each_lines_ts_us():
    for key in ("trc", "trc_rr_first", "bm_android", "bm_laptop"):
        src, (fp, _ep) = pair(key)
        out, name = RD.segment_of(fp)
        rows = [r for k, r in A.records(out, name)]
        for via_text in (False, True):
            got = list(RD.ArchiveParser().parse_file(fp, utc=True, include_events=True, via_text=via_text))
            assert [round(r.timestamp * 1e6) for r in got] == [r["ts_us"] for r in rows], (key, via_text)
            assert [r.timestamp for r in got] == [r["ts_us"] / 1e6 for r in rows], (key, via_text)
            assert [type(r) for r in got] == [type(r) for r in parse_file(src, include_events=True)], key


def test_utc_on_text_needs_a_utc_start():
    src, (fp, _ep) = pair("trc")
    a = [r.timestamp for r in parse_file(src, utc=True)]
    b = [r.timestamp for r in parse_file(fp, utc=True)]
    assert len(a) == len(b) and all(abs(x - y) < 2e-6 for x, y in zip(a, b)), (a, b)
    for key in ("trc_peak", "bm_android"):
        s, _ = pair(key) if key != "trc_peak" else (None, None)
        path = s if s is not None else (tmp() / "pk.trc")
        if s is None:
            path.write_bytes(F.trc([b"       1       100.000 DT 1     0308 Rx - 2    01 02"],
                                   head=F.TRC_HEAD.replace(b";   Start time (local): 2026-11-13T08:14:10.697-08:00 "
                                                           b"America/Los_Angeles\r\n", b"")))
        try:
            list(parse_file(path, utc=True))
        except ValueError as e:
            assert "utc=True needs a start" in str(e), e
        else:
            raise AssertionError(f"{key}: utc on a text without a UTC start")
    for p in (src, fp, "via_text"):
        try:
            if p == "via_text":
                list(RD.ArchiveParser().parse_file(fp, utc=True, absolute=True, via_text=True))
            else:
                list(parse_file(p, utc=True, absolute=True))
        except ValueError as e:
            assert "ask for one" in str(e)
        else:
            raise AssertionError("utc with absolute")


def test_utc_refuses_lines_a_reader_would_count_otherwise():
    # The rebuild path maps records to text lines, so it refuses a lone CR; the direct reader takes each record's
    # time from its own row.
    raw = F.bm(F.BM_ANDROID[:2] + [b"a comment line\rwith a lone CR"] + F.BM_ANDROID[4:])
    src = tmp() / "cr.log"
    src.write_bytes(raw)
    out = tmp()
    A.convert(src, out, "seg", first_us=FIRST_US)
    fp = A.paths(out, "seg")[0]
    assert list(parse_file(fp)) == list(parse_file(src)), "the plain parse still works"
    try:
        list(RD.ArchiveParser().parse_file(fp, utc=True, via_text=True))
    except ValueError as e:
        assert "lone CR" in str(e), e
    else:
        raise AssertionError("utc mapped lines across a lone CR")
    got = [r.timestamp for r in parse_file(fp, utc=True)]
    assert got == [r["ts_us"] / 1e6 for k, r in A.records(out, "seg") if k == "frame"], got


# ------------------------------------------------------------------ start, replay, read_messages, load_ids

def test_start_replay_and_read_messages():
    src, (fp, _ep) = pair("bm_android")
    st = logio.capture_start(fp)
    assert st.basis == "utc" and round(st.seconds * 1e6) == FIRST_US, st
    a = replay.load_for_replay([src], raw_channel=True)
    b = replay.load_for_replay([fp], raw_channel=True)
    assert b.fmt == "archive" and len(a.messages) == len(b.messages) > 0, (a.fmt, b.fmt)
    for x, y in zip(a.messages, b.messages):
        assert (x.arbitration_id, bytes(x.data), x.channel) == (y.arbitration_id, bytes(y.data), y.channel)
    da = [m.timestamp - a.messages[0].timestamp for m in a.messages]
    db = [m.timestamp - b.messages[0].timestamp for m in b.messages]
    assert all(abs(x - y) < 1e-6 for x, y in zip(da, db)), (da, db)
    msgs = list(logio.read_messages(fp, include_errors=True))
    assert [round(m.timestamp * 1e6) for m in msgs] == [r["ts_us"] for k, r in A.records(*RD.segment_of(fp))]
    assert msgs[0].is_error_frame and msgs[0].arbitration_id == 0x20000004


def test_load_ids_filters_ids_channel_and_time():
    _src, (fp, _ep) = pair("trc")
    t = RD.load_ids(fp, [0x308])
    assert t.column("id").to_pylist() == [0x308, 0x308] and t.column("ts_us").to_pylist() == sorted(t.column("ts_us").to_pylist())
    base = t.column("ts_us")[0].as_py()
    assert RD.load_ids(fp, [0x308], t0_us=base + 1).num_rows == 1
    assert RD.load_ids(fp, [0x308], t1_us=base + 1).num_rows == 1
    last = t.column("ts_us")[1].as_py()
    assert RD.load_ids(fp, [0x308], t1_us=last).num_rows == 1, "t1_us is exclusive"
    assert RD.load_ids(fp, [0x308], t0_us=last).num_rows == 1, "t0_us is inclusive"
    assert RD.load_ids(fp, [0x308, 0x18DAF110], chan=2).column("id").to_pylist() == [0x18DAF110]
    assert RD.load_ids(fp, [0x123]).column("d0").to_pylist() == [0xFF]


# ------------------------------------------------------------------ the temp file

def test_the_temp_file_is_removed_on_end_early_stop_and_error():
    _src, (fp, _ep) = pair("bm_android")
    before = temp_dirs()
    g = parse_file(fp)
    next(g)
    assert temp_dirs() == before, "the direct reader writes no temp file"
    g.close()

    def via(fp):
        return RD.ArchiveParser().parse_file(fp, via_text=True)
    list(via(fp))
    assert temp_dirs() == before, "left after a full parse"
    g = via(fp)
    next(g)
    assert len(temp_dirs() - before) == 1, "the temp file exists while the parse runs"
    g.close()
    assert temp_dirs() == before, "left after an early stop"
    g = via(fp)
    next(g)
    try:
        g.throw(RuntimeError("the caller failed"))
    except RuntimeError:
        pass
    assert temp_dirs() == before, "left after an exception"


# ------------------------------------------------------------------ runner and can-fail

MUTANTS = [
    ("archive/reader.py", "            return fh.read(4) == PARQUET_MAGIC", "            return False"),
    ("archive/reader.py", "            shutil.rmtree(tmpdir, ignore_errors=True)", "            pass"),
    ("archive/reader.py", "                records = parser.parse_file(tmp, absolute=absolute, include_errors=include_errors,",
     "                records = parser.parse_file(tmp, absolute=False, include_errors=include_errors,"),
    ("archive/reader.py", "                records = parser.parse_file(tmp, absolute=absolute, include_events=include_events, **kw)",
     "                records = parser.parse_file(tmp, absolute=absolute, include_events=include_events)"),
    ("archive/reader.py", "                                            include_events=include_events, **kw)",
     "                                            include_events=False, **kw)"),
    ("archive/reader.py", "            if mark_inferred_errors and isinstance(parser, BusmasterParser):", "            if False:"),
    ("archive/reader.py", "                    rec.timestamp = ts / 1e6", "                    pass"),
    ("archive/reader.py", "    if n_split != header_n + meta[\"n_lines\"] + (1 if tail else 0):", "    if False:"),
    ("archive/reader.py", "    timed = ((header_n + p, row", "    timed = ((p, row"),
    ("archive/reader.py", "                    n_split += len(chunk.splitlines())", "                    n_split += chunk.count(b\"\\n\")"),
    ("archive/reader.py", "        while cur[0] is not None and cur[0][0] < line_no:", "        while cur[0] is not None and cur[0][0] <= line_no:"),
    ("archive/reader.py", "        filters.append((\"chan\", \"=\", int(chan)))", "        pass"),
    ("archive/reader.py", "        filters.append((\"ts_us\", \">=\", int(t0_us)))", "        pass"),
    ("archive/reader.py", "        filters.append((\"ts_us\", \"<\", int(t1_us)))", "        filters.append((\"ts_us\", \"<=\", int(t1_us)))"),
    ("archive/reader.py", 'for _p, _k, row in walk if row["ts_us"] is not None), None)', 'for _p, _k, row in walk if _k == "frame"), None)'),
    ("archive/reader.py", "        raise ValueError(\"utc and absolute are two meanings of time: ask for one\")", "        pass"),
    ("parsers/autodetect.py", "    if _archive_reader.is_archive(path):", "    if False:"),
    ("parsers/autodetect.py", "            rec.timestamp += shift", "            pass"),
    ("parsers/autodetect.py", "        shift = utc_shift(path) if isinstance(parser, PeakTrcParser) else None",
     "        shift = utc_shift(path) if isinstance(parser, PeakTrcParser) else 0.0"),
    ("parsers/peak_trc.py", "                return st.instant_ns() / 1e9 - (float(m.group(1)) % 1.0) * 86400.0",
     "                return st.instant_ns() / 1e9"),
    ("parsers/peak_trc.py", "    if st is None or st.basis != UTC:", "    if st is None:"),
    ("parsers/busmaster.py", "            for self.line_no, raw_line in enumerate(fh):", "            for self.line_no, raw_line in enumerate(fh, 1):"),
    ("parsers/peak_trc.py", "            for self.line_no, raw_line in enumerate(fh):", "            for self.line_no, raw_line in enumerate(fh, 1):"),
    ("logio.py", "_OWN_FORMATS = (BusmasterParser, SavvyCANParser, ArchiveParser)", "_OWN_FORMATS = (BusmasterParser, SavvyCANParser)"),
    ("logio.py", "        frames = parser.parse_file(path, include_errors=include_errors, utc=True)",
     "        frames = parser.parse_file(path, include_errors=include_errors)"),
    ("replay.py", "    own = kind in (BusmasterParser, PeakTrcParser, ArchiveParser)", "    own = kind in (BusmasterParser, PeakTrcParser)"),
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
        tmpd = Path(tempfile.mkdtemp(prefix="canbench-archive-rd-mutant-"))
        try:
            shutil.copytree(ROOT / "canbench", tmpd / "canbench", ignore=shutil.ignore_patterns("__pycache__"))
            path = tmpd / "canbench" / rel
            src = path.read_text()
            assert src.count(old) == 1, f"mutant anchor not unique in {rel}: {old!r} ({src.count(old)})"
            path.write_text(src.replace(old, new))
            r = subprocess.run([sys.executable, "-B", __file__], env=dict(os.environ, CANBENCH_MUTANT_ROOT=str(tmpd)),
                               capture_output=True, text=True, timeout=300)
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
