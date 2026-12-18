"""canbench.archive.remote: parse_file("canarchive://...") through a server gives the records of the same archive read
locally, for every option, fixture and piece size; the ids filter on the server; names in every form; the listing
(ArchiveLog); start() with no round trip; errors as their own class; the protocol version and a desync refused;
one connection per process, a new one after a fork; a print on the server; nothing written on the client;
convert()'s first_record_us.

The server runs in local mode (CANARCHIVE_LOCAL): ``python -m canbench.archive.remote serve-dir <root>`` over a
pipe, or a test server script in a temp folder. Needs pyarrow and numpy; without pyarrow this file prints SKIP and
exits 0. Synthetic fixtures only (those of test_archive_direct.py), written to temp folders.

Run standalone:
    python tests/test_archive_remote.py              # the checks
    python tests/test_archive_remote.py --can-fail   # each mutant in a child on a mutated copy of the package
"""
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PureWindowsPath

ROOT = Path(__file__).resolve().parent.parent
PKG_ROOT = os.environ.get("CANBENCH_MUTANT_ROOT") or str(ROOT)
sys.path.insert(0, PKG_ROOT)
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import pyarrow  # noqa: F401
except ImportError:
    print("SKIP: pyarrow is not installed (canbench.archive needs it)")
    sys.exit(0)

import canbench.parsers  # noqa: E402,F401  (first, as a caller imports it)
from canbench.archive import parquet as A  # noqa: E402
from canbench.archive import reader as RD  # noqa: E402
from canbench.archive import remote as R  # noqa: E402
from canbench.archive.lines import ArchiveError  # noqa: E402
from canbench.parsers import detect_format, parse_file  # noqa: E402
import test_archive_direct as TD  # noqa: E402

PIECES = {"p1": 1, "p2": 2, "p3": 3, "pall": A.PIECE_ROWS}
os.environ["PYTHONPATH"] = PKG_ROOT + os.pathsep + os.environ.get("PYTHONPATH", "")

SERVER_SCRIPT = r'''
import sys
from canbench.archive import remote as R
from canbench.archive.lines import ArchiveError


class Resolver(R.DirResolver):
    def path(self, vehicle, name):
        print("a print in the resolver", flush=True)  # must not reach the protocol stream
        if name == "refused.log":
            raise ArchiveError("busmaster_dec", "test refusal")
        if name == "zero.log":
            return 1 / 0
        return super().path(vehicle, name)

    def list(self, vehicle, filters):
        if vehicle == "norows":
            return [{"name": "x.log"}]
        return super().list(vehicle, filters)


R.serve(sys.stdin.buffer, sys.stdout.buffer, Resolver(sys.argv[1]), commit="test")
'''

_root = None


def root() -> Path:
    """The server root: every fixture converted at every piece size, vehicle = the piece size's key."""
    global _root
    if _root is None:
        _root = Path(tempfile.mkdtemp(prefix="canbench-archive-rm-"))
        for veh, rows in PIECES.items():
            for key, (raw, name, kw) in TD.FIXTURES.items():
                src = _root / "src" / f"{key}{Path(name).suffix}"
                src.parent.mkdir(parents=True, exist_ok=True)
                src.write_bytes(raw)
                A.convert(src, _root / veh, key, piece_rows=rows, batch_lines=2, **kw)
    return _root


def local_mode(cmd=None):
    R.close_connection()
    # -P: no current folder on sys.path, so the server imports the package under test (PYTHONPATH), also a mutant
    os.environ["CANARCHIVE_LOCAL"] = cmd or f"{shlex.quote(sys.executable)} -B -P -m canbench.archive.remote " \
                                            f"serve-dir {shlex.quote(str(root()))}"


def script_mode():
    p = root() / "server.py"
    p.write_text(SERVER_SCRIPT)
    local_mode(f"{shlex.quote(sys.executable)} -B -P {shlex.quote(str(p))} {shlex.quote(str(root()))}")


def log_name(key):
    return key + Path(TD.FIXTURES[key][1]).suffix


def local_fp(veh, key):
    return A.paths(root() / veh, key)[0]


def outcome(fn):
    try:
        return list(fn())
    except ValueError as e:
        return ("ValueError", str(e))


def same(a, b):
    if isinstance(a, tuple) or isinstance(b, tuple):
        return a == b
    return a == b and [r.timestamp for r in a] == [r.timestamp for r in b] and \
        [type(r) for r in a] == [type(r) for r in b] and \
        [getattr(r, "inferred_error", None) for r in a] == [getattr(r, "inferred_error", None) for r in b]


def options():
    for o in TD.option_grid():
        yield o
        if not o.get("absolute"):
            yield dict(o, utc=True)
    yield {"mark_inferred_errors": True}
    yield {"mark_inferred_errors": True, "include_events": True}
    yield {"mark_inferred_errors": True, "ids": {0x308}}


# ------------------------------------------------------------------ parity


def test_every_option_fixture_and_piece_size_equals_the_local_archive():
    local_mode()
    for veh in PIECES:
        for key in TD.FIXTURES:
            fp = local_fp(veh, key)
            name = f"canarchive://{veh}/{log_name(key)}"
            for o in options():
                want = outcome(lambda: RD.ArchiveParser().parse_file(fp, **o))
                got = outcome(lambda: parse_file(name, **o))
                assert same(got, want), f"{veh} {key} {o}:\n local  {want}\n remote {got}"


def test_ids_are_filtered_on_the_server():
    local_mode()
    c = R.connection()
    import pyarrow.parquet as pq
    # trc_rr_residue has a plain body comment line, which changes no parser state, so its filter goes to the server
    for key in ("bm_laptop", "trc_back", "trc", "trc_rr_residue"):
        fp = local_fp("pall", key)
        ids = pq.read_table(fp, columns=["id"]).column("id").to_pylist()
        ident = min(set(ids), key=ids.count)                 # an id with only some of the rows
        before = c.frame_rows_received
        got = list(parse_file(f"canarchive://pall/{log_name(key)}", ids={ident}))
        sent = c.frame_rows_received - before
        assert same(got, list(RD.ArchiveParser().parse_file(fp, ids={ident}))), key
        assert got and sent == ids.count(ident) < len(ids), (key, sent, len(ids))


def test_name_forms_and_path_objects():
    local_mode()
    want = list(RD.ArchiveParser().parse_file(local_fp("p2", "trc"), include_events=True))
    for name in ("canarchive://p2/trc.trc", "canarchive:/p2/trc.trc", "canarchive:\\p2\\trc.trc",
                 Path("canarchive://p2/trc.trc"), str(PureWindowsPath("canarchive://p2/trc.trc"))):
        assert type(detect_format(name)).__name__ == "RemoteArchiveParser", name
        assert same(list(parse_file(name, include_events=True)), want), name
    for x, want_remote in (("canarchive://vtrux", True), (Path("canarchive://vtrux/a.trc"), True),
                           ("/tmp/canarchive/a.trc", False), ("a.trc", False), (b"canarchive://v/a", False),
                           (3, False)):
        assert R.is_remote(x) is want_remote, x
    for bad in ("canarchive://v/../x", "canarchive://../x", "canarchive:///x", "canarchive://v/a/b"):
        try:
            R.parse_name(bad)
        except ValueError:
            continue
        raise AssertionError(f"{bad} was taken")


def test_listing_gives_path_like_logs():
    local_mode()
    logs = R.list_logs("canarchive://pall")
    assert [g.name for g in logs] == sorted(log_name(k) for k in TD.FIXTURES)
    g = next(g for g in logs if g.name == "trc_back.trc")
    fp = local_fp("pall", "trc_back")
    meta = A.read_meta(fp.parent, "trc_back")
    assert (g.vehicle, g.stem, g.suffix, g.size) == ("pall", "trc_back", ".trc", meta["source"]["text_size"])
    assert g.info["format"] == "trc21" and "start_us" not in g.info
    assert g.stat().st_size == g.size and g.stat().st_mtime == g.first_us / 1e6
    m = R.ArchiveLog("v", {"name": "x.log", "size": 5, "session": "s", "first_us": 7_000_000, "last_us": 8_000_000,
                           "mtime_ms": 1234, "start_us": 7_000_001, "device": "d"})
    assert m.stat().st_mtime == 1.234 and m.info == {"mtime_ms": 1234, "device": "d"} and m.start_us == 7_000_001
    assert os.fspath(g) == "canarchive://pall/trc_back.trc" and str(Path(g)).endswith("trc_back.trc")
    assert same(list(parse_file(g)), list(RD.ArchiveParser().parse_file(fp)))
    assert same(list(parse_file(Path(g))), list(RD.ArchiveParser().parse_file(fp)))
    assert [x.name for x in R.list_logs(Path("canarchive://pall"), "trc_*")] == \
        sorted(log_name(k) for k in TD.FIXTURES if k.startswith("trc_"))
    # the window keeps the logs whose records overlap it
    win = R.list_logs("canarchive://pall", first_us=g.first_us, last_us=g.first_us)
    assert g in win and all(x.first_us is None or x.first_us <= g.first_us for x in win)
    assert all(x.last_us is None or x.last_us >= g.first_us for x in win)
    assert R.list_logs("canarchive://pall", first_us=g.last_us + 10**12) == \
        [x for x in logs if x.first_us is None]
    try:
        R.list_logs("canarchive://pall/trc.trc")
    except ValueError:
        pass
    else:
        raise AssertionError("a log name taken as a root")


def test_start_comes_from_the_listing_with_no_request():
    local_mode()
    c = R.connection()
    from canbench.logio import capture_start
    for g in R.list_logs("canarchive://p1"):
        want = RD.ArchiveParser().start(local_fp("p1", g.stem))
        n = c.requests
        assert R.RemoteArchiveParser().start(g) == want == capture_start(g), g
        assert c.requests == n or g.start_us is None, f"{g}: start() made a request"
        assert R.RemoteArchiveParser().start(os.fspath(g)) == want      # by name: one request
    bare = R.ArchiveLog("p1", {"name": "trc.trc", "size": 1, "session": "s", "first_us": 1, "last_us": 2})
    n = c.requests
    assert R.RemoteArchiveParser().start(bare) == RD.ArchiveParser().start(local_fp("p1", "trc"))
    assert c.requests == n + 1


def test_convert_gives_the_first_record_in_file_order():
    src = Path(tempfile.mkdtemp(prefix="canbench-archive-rm-")) / "b.trc"
    src.write_bytes(TD.FIXTURES["trc_back"][0])
    out = src.parent / "out"
    s = A.convert(src, out, "seg")
    st = RD.ArchiveParser().start(A.paths(out, "seg")[0])
    assert s["first_record_us"] == round(st.seconds * 1e6) != s["first_ts_us"], s
    z = src.parent / "z.log"
    z.write_bytes(TD.FIXTURES["bm_no_records"][0])
    assert A.convert(z, out, "zz", **TD.BM_KW)["first_record_us"] is None


def test_an_event_row_after_the_body_is_refused_as_on_a_local_read():
    import pyarrow as pa
    import pyarrow.parquet as pq
    local_mode()
    # the last case has no piece at all (a log with no body line)
    for veh, rows, key in (("bad1", 1, "trc_event_first"), ("badall", A.PIECE_ROWS, "trc_event_first"),
                           ("bad0", A.PIECE_ROWS, "bm_no_records")):
        raw, name, kw = TD.FIXTURES[key]
        src = root() / "src" / ("stray" + Path(name).suffix)
        src.write_bytes(raw)
        A.convert(src, root() / veh, "stray", piece_rows=rows, **kw)
        fp, ep = A.paths(root() / veh, "stray")
        ev = pq.read_table(ep)
        extra = [{"pos": A.read_meta(root() / veh, "stray")["n_lines"] + 5, "line_text": b"x"}]
        pq.write_table(pa.concat_tables([ev, pa.Table.from_pylist(extra, schema=ev.schema)]), ep)
        want = outcome(lambda: RD.ArchiveParser().parse_file(fp, include_events=True))
        got = outcome(lambda: parse_file(f"canarchive://{veh}/stray{src.suffix}", include_events=True))
        assert isinstance(want, tuple) and "outside the body" in want[1] and got == want, (veh, want, got)


# ------------------------------------------------------------------ errors and the connection


def test_errors_come_back_as_their_own_class_and_the_connection_stays_up():
    script_mode()
    for name, cls in (("nolog.log", FileNotFoundError), ("refused.log", ArchiveError),
                      ("zero.log", R.RemoteArchiveError)):
        try:
            list(parse_file(f"canarchive://pall/{name}"))
        except cls as e:
            if cls is ArchiveError:
                assert e.code == "busmaster_dec" and "test refusal" in str(e), e
        else:
            raise AssertionError(f"{name}: no {cls.__name__}")
    c = R.connection()
    for req, cls in (({"op": "frames", "vehicle": "pall", "name": "trc.trc", "piece": 99}, IndexError),
                     ({"op": "events", "vehicle": "pall", "name": "trc.trc", "piece": 99}, ValueError),
                     ({"op": "nosuch", "vehicle": "pall", "name": "trc.trc"}, ValueError),
                     ({"op": "open", "vehicle": "pall"}, KeyError),
                     ({"op": "open", "vehicle": "pall", "name": "../x"}, ValueError),
                     ({"op": "list", "vehicle": "norows"}, ValueError)):
        try:
            c.request(req)
        except Exception as e:                       # noqa: BLE001
            assert isinstance(e, R.RemoteArchiveError if cls is IndexError else cls), (req, type(e), e)
        else:
            raise AssertionError(f"{req}: no error")
    assert c is R.connection() and not c.dead and c.server_canbench == "test"
    want = list(RD.ArchiveParser().parse_file(local_fp("pall", "trc")))
    assert same(list(parse_file("canarchive://pall/trc.trc")), want)        # after a print in the resolver
    e = R._error(ArchiveError("busmaster_sessions", "x"))
    assert e["kind"] == "ArchiveError" and e["code"] == "busmaster_sessions"
    assert R._error(UnicodeDecodeError("utf-8", b"", 0, 1, "x"))["kind"] == "ValueError"


def fake_server(body: str):
    p = root() / "fake.py"
    p.write_text("import json, struct, sys\nw = sys.stdout.buffer\n"
                 "def send(b):\n    w.write(struct.pack('>Q', len(b)) + b); w.flush()\n" + body)
    local_mode(f"{shlex.quote(sys.executable)} -B {shlex.quote(str(p))}")


def test_another_protocol_version_is_refused():
    fake_server("send(json.dumps({'protocol': 2, 'canbench': 'x'}).encode())\nsys.stdin.buffer.read()\n")
    try:
        R.connection()
    except R.RemoteArchiveError as e:
        assert "protocol 2" in str(e) and "client 1" in str(e), e
    else:
        raise AssertionError("protocol 2 taken")


def test_a_desync_closes_the_connection():
    fake_server("send(json.dumps({'protocol': 1, 'canbench': 'x'}).encode())\nsys.stdin.buffer.read(8)\n"
                "w.write(struct.pack('>Q', 1 << 40)); w.flush()\nsys.stdin.buffer.read()\n")
    c = R.connection()
    try:
        c.request({"op": "list", "vehicle": "v"})
    except R.RemoteArchiveError as e:
        assert "out of step" in str(e), e
    else:
        raise AssertionError("a 1 TB length taken")
    assert c.dead


def test_no_server_configured():
    R.close_connection()
    saved = {k: os.environ.pop(k, None) for k in ("CANARCHIVE_LOCAL", "CANARCHIVE_SSH")}
    try:
        R.connection()
    except R.RemoteArchiveError as e:
        assert "CANARCHIVE_SSH" in str(e)
    else:
        raise AssertionError("connected with no server")
    finally:
        os.environ.update({k: v for k, v in saved.items() if v is not None})


def test_ssh_command_line():
    saved = {k: os.environ.pop(k, None) for k in ("CANARCHIVE_LOCAL", "CANARCHIVE_SSH", "CANARCHIVE_SSH_KEY",
                                                   "CANARCHIVE_SSH_OPTS")}
    try:
        os.environ.update({"CANARCHIVE_SSH": "u@h", "CANARCHIVE_SSH_KEY": "/k", "CANARCHIVE_SSH_OPTS": "-p 2222"})
        assert R.server_argv() == ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30", "-i", "/k",
                                   "-p", "2222", "u@h", "canarchive-serve"]
        os.environ["CANARCHIVE_LOCAL"] = "srv --x"
        assert R.server_argv() == ["srv", "--x"]
    finally:
        for k in ("CANARCHIVE_LOCAL", "CANARCHIVE_SSH", "CANARCHIVE_SSH_KEY", "CANARCHIVE_SSH_OPTS"):
            os.environ.pop(k, None)
        os.environ.update({k: v for k, v in saved.items() if v is not None})


def test_one_connection_per_process_and_a_new_one_after_a_fork():
    local_mode()
    c = R.connection()
    assert R.connection() is c
    import warnings
    r, w = os.pipe()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)     # pyarrow's threads; the child only talks to a pipe
        pid = os.fork()
    if pid == 0:
        ok = 0
        try:
            d = R.connection()
            ok = int(d is not c and d.proc.pid != c.proc.pid and len(R.list_logs("canarchive://p1")) > 0)
        finally:
            os.write(w, str(ok).encode())
            os._exit(0)
    os.close(w)
    got = os.read(r, 4)
    os.waitpid(pid, 0)
    assert got == b"1", "the child did not get its own connection"
    assert R.connection() is c and R.list_logs("canarchive://p1")


def test_nothing_is_written_on_the_client_and_via_text_is_refused():
    local_mode()
    R.connection()
    saved = tempfile.tempdir
    tempfile.tempdir = "/nonexistent/canbench-remote-test"
    try:
        assert list(parse_file("canarchive://p3/bm_android.log", include_events=True, utc=True))
    finally:
        tempfile.tempdir = saved
    for kw in ({"via_text": True}, {"tmp_dir": "/tmp"}):
        try:
            list(R.RemoteArchiveParser().parse_file("canarchive://p3/trc.trc", **kw))
        except NotImplementedError:
            continue
        raise AssertionError(f"{kw} taken")


MUTANTS = [
    ("archive/remote.py", '    return s is not None and s.startswith(SCHEME)', '    return s is not None and "canarchive" in s'),
    ("archive/remote.py", '    if part in ("", ".", "..") or "\\0" in part or "/" in part or "\\\\" in part:',
     '    if part in ("",) or "\\0" in part:'),
    ("archive/remote.py", '        self.info = {k: v for k, v in row.items() if k not in ROW_KEYS and k != "start_us"}',
     '        self.info = dict(row)'),
    ("archive/remote.py", '        mtime = ms / 1000 if ms is not None else (None if self.first_us is None else self.first_us / 1e6)',
     '        mtime = None if self.first_us is None else self.first_us / 1e6'),
    ("archive/remote.py", '    if last_us is not None and row["first_us"] is not None and row["first_us"] > last_us:',
     '    if last_us is not None and row["first_us"] is not None and row["first_us"] >= last_us:'),
    ("archive/remote.py", '    if first_us is not None and row["last_us"] is not None and row["last_us"] < first_us:',
     '    if False:'),
    ("archive/remote.py", '    logs = [g for g in logs if (pattern is None or fnmatch.fnmatchcase(g.name, pattern))',
     '    logs = [g for g in logs if (True)'),
    ("archive/remote.py", '    return sorted(logs)', '    return logs[::-1]'),
    ("archive/remote.py", '    if n > MAX_MESSAGE:', '    if False:'),
    ("archive/remote.py", '        e.code = err.get("code")', '        e.code = None'),
    ("archive/remote.py", '        if hello.get("protocol") != PROTOCOL:', '        if False:'),
    ("archive/remote.py", '        if _conn is None or _conn.dead or _conn_pid != os.getpid():',
     '        if _conn is None or _conn.dead:'),
    ("archive/remote.py", '        for k in range(max(1, len(self._pieces))):', '        for k in range(len(self._pieces)):'),
    ("archive/direct.py", '            t = t.filter(pc.is_in(t.column("id"), value_set=pa.array(ids, pa.uint32())))',
     '            pass'),
    ("archive/remote.py", '        if isinstance(path, ArchiveLog) and path.start_us is not None:', '        if False:'),
    ("archive/remote.py", '        if via_text or tmp_dir is not None:', '        if via_text:'),
    ("archive/remote.py", '    sys.stdout = sys.stderr\n', '    pass\n'),
    ("archive/remote.py", '                head, body = {"error": _error(e)}, None', '                raise'),
    ("archive/remote.py", '        key = (_check_part(req["vehicle"], "vehicle"), _check_part(req["name"], "log name"))',
     '        key = (req["vehicle"], req["name"])'),
    ("archive/remote.py", '        if key != self.key:', '        if self.key is None:'),
    ("archive/remote.py", '            t = src.frames(int(req["piece"]), None if ids is None else sorted(int(i) for i in ids))',
     '            t = src.frames(int(req["piece"]))'),
    ("archive/remote.py", '                    raise ValueError(f"resolver row for', '                    print(f"resolver row for'),
    ("archive/direct.py", '        if k > 0:\n            filt.append(("pos", ">=", ends[k - 1]))', '        if False:\n            pass'),
    ("archive/direct.py", '        if k < len(ends) - 1:\n            filt.append(("pos", "<", ends[k]))',
     '        if k < len(ends) - 1:\n            filt.append(("pos", "<=", ends[k]))'),
    ("archive/direct.py", '        if k < len(ends) - 1:\n            filt.append(("pos", "<", ends[k]))',
     '        if k < len(ends):\n            filt.append(("pos", "<", ends[k]))'),
    ("archive/parquet.py", '            "first_record_us": first_record_us(out_dir, name, meta)}', '            "first_record_us": lo}'),
    ("parsers/autodetect.py", "    if _remote.is_remote(path):", "    if False:"),
    ("archive/direct.py", "        if s.startswith(\";\") and any(r.match(s) for r in _STATE_RES):",
     "        if s.startswith(\";\"):"),
]


def run_all(verbose=True):
    failed = []
    try:
        for name, fn in sorted(globals().items()):
            if name.startswith("test_") and callable(fn):
                try:
                    fn()
                    if verbose:
                        print(f"PASS {name}")
                except Exception as e:              # noqa: BLE001
                    failed.append(name)
                    if verbose:
                        print(f"FAIL {name}: {type(e).__name__}: {e}")
    finally:
        R.close_connection()
        if _root is not None:
            shutil.rmtree(_root, ignore_errors=True)
    return failed


def can_fail():
    control = run_all(verbose=False)
    print(f"control: {'PASS' if not control else 'FAIL ' + ', '.join(control)}")
    if control:
        return 1
    survived = 0
    for i, (rel, old, new) in enumerate(MUTANTS, 1):
        tmpd = Path(tempfile.mkdtemp(prefix="canbench-archive-rm-mutant-"))
        try:
            shutil.copytree(ROOT / "canbench", tmpd / "canbench", ignore=shutil.ignore_patterns("__pycache__"))
            path = tmpd / "canbench" / rel
            src = path.read_text()
            assert src.count(old) == 1, f"mutant anchor not unique in {rel}: {old!r} ({src.count(old)})"
            path.write_text(src.replace(old, new))
            env = dict(os.environ, CANBENCH_MUTANT_ROOT=str(tmpd))
            env.pop("CANARCHIVE_LOCAL", None)
            r = subprocess.run([sys.executable, "-B", __file__], env=env, capture_output=True, text=True,
                               timeout=1800)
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
