"""BUSMASTER frames with DLC 0 are read, not dropped.

The Android BusmasterWriter writes "$dlc $dataStr", so a frame with no data ends "s 0 ". The parser strips each
line before matching, and before 2026-12-12 its pattern needed whitespace after the DLC, so every DLC 0 frame was
skipped (found by reverse-it tools/plans/canbench-archive.md step 3, comparing the archive's frames with
parse_file()). Synthetic fixtures only.

Run standalone:
    python tests/test_parsers_busmaster_dlc0.py              # the checks
    python tests/test_parsers_busmaster_dlc0.py --can-fail   # each mutant in a child on a mutated copy of the package
"""
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, os.environ.get("CANBENCH_MUTANT_ROOT") or str(ROOT))

from canbench.parsers import parse_file  # noqa: E402
from canbench.parsers.busmaster import BusmasterParser  # noqa: E402

HEAD = ("***BUSMASTER Ver 3.2.2***\n***PROTOCOL CAN***\n***[START LOGGING SESSION]***\n"
        "***START DATE AND TIME 12:2:2025 16:51:57:846***\n***HEX***\n"
        "***<Time><Tx/Rx><Channel><CAN ID><Type><DLC><DataBytes>***\n")
BODY = ("16:51:58:0000 Rx 1 0x308 s 2 01 02\n"
        "16:51:58:0100 Tx 1 0x7F4 s 0 \n"                 # the Android writer's DLC 0 line
        "16:51:58:0200 Rx 2 0x18DAF110 x 0\n"             # DLC 0 with nothing after it
        "16:51:58:0300 Rx 1 0x308 s 2 03 04\n")


def write(text):
    p = Path(tempfile.mkdtemp(prefix="canbench-dlc0-")) / "d.log"
    p.write_text(text)
    return p


def test_dlc0_frames_are_read():
    got = list(parse_file(write(HEAD + BODY)))
    assert [(f.arbitration_id, f.dlc, f.data, f.is_tx) for f in got] == [
        (0x308, 2, b"\x01\x02", False), (0x7F4, 0, b"", True), (0x18DAF110, 0, b"", False),
        (0x308, 2, b"\x03\x04", False)], got
    assert [round(f.timestamp, 4) for f in got] == [0.0, 0.01, 0.02, 0.03]


def test_dlc0_frames_with_ids_and_in_scan_ids():
    p = write(HEAD + BODY)
    assert [f.dlc for f in parse_file(p, ids={0x7F4})] == [0]
    assert BusmasterParser.scan_ids(p)[1] == {1: 3, 2: 1}


def test_a_dlc_glued_to_text_is_still_no_frame():
    assert list(parse_file(write(HEAD + "16:51:58:0000 Rx 1 0x308 s 2x 01 02\n"))) == []


MUTANTS = [
    ('    r"(\\d+)"                               # DLC\n    r"(?:\\s+(.*)|$)",',
     '    r"(\\d+)\\s+"                               # DLC\n    r"(.*)",'),
    ('    r"(?:\\s+(.*)|$)",', '    r"(?:\\s+(.*)|.*)",'),
    ('                data_tokens = (data_str or "").split()', '                data_tokens = data_str.split()'),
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
    for i, (old, new) in enumerate(MUTANTS, 1):
        tmp = Path(tempfile.mkdtemp(prefix="canbench-dlc0-mutant-"))
        try:
            shutil.copytree(ROOT / "canbench", tmp / "canbench", ignore=shutil.ignore_patterns("__pycache__"))
            path = tmp / "canbench" / "parsers" / "busmaster.py"
            src = path.read_text()
            assert src.count(old) == 1, f"mutant anchor not unique: {old!r} ({src.count(old)})"
            path.write_text(src.replace(old, new))
            r = subprocess.run([sys.executable, "-B", __file__], env=dict(os.environ, CANBENCH_MUTANT_ROOT=str(tmp)),
                               capture_output=True, text=True, timeout=120)
            failed = [ln.split()[1].rstrip(":") for ln in r.stdout.splitlines() if ln.startswith("FAIL ")]
            if r.returncode and not failed:
                failed = [f"rc {r.returncode}"]
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        print(f"mutant {i}: {'caught by ' + failed[0] if failed else 'SURVIVED'}  ({old.strip()[:60]!r})")
        survived += not failed
    print(f"{len(MUTANTS)} mutants, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    if "--can-fail" in sys.argv:
        sys.exit(can_fail())
    sys.exit(1 if run_all() else 0)
