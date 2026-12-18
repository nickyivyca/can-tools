"""The remote CAN log archive as a log format: ``parse_file("canarchive://vtrux/<log name>")`` from any machine.

Plan: reverse-it ``tools/plans/canbench-archive.md``, step 9 (the pipeline's ``canbus-pipeline-v2.md`` step 2h).
canbench owns both ends of the protocol; the server's resolver (log name to archive file, and the listing) is the
caller's (reverse-it ``tools/can_ingest/``). Nothing is written on the client: no file copy, no cache.

**Names.** ``canarchive://<vehicle>/<original log name>``, and the forms ``Path()`` makes of it:
``canarchive:/vtrux/x.trc`` (POSIX) and ``canarchive:\\vtrux\\x.trc`` (Windows). ``canarchive://<vehicle>`` is a
root for :func:`list_logs`.

**Read.** :class:`RemoteArchiveParser` (``detect_format()`` gives it for such a name) takes every option of
``parse_file()`` on a local archive. The records are built by the same direct reader
(:mod:`canbench.archive.direct`) from a :class:`RemoteSource`, so they equal those of the same archive read
locally. The ``ids`` filter is applied on the server where that gives the same records. Memory: one piece of the
archive at a time on each end.

**Protocol, version 1.** One subprocess per client process, opened at first use and kept: ``ssh`` to the server
(``CANARCHIVE_SSH``), or the server command itself (``CANARCHIVE_LOCAL``). Each message is an 8-byte big-endian
length and its bytes. The server speaks first: ``{"protocol": 1, "canbench": <commit>}``. A request is one JSON
message; the answer is one JSON message, then one Arrow IPC stream message (zstd) when the JSON has
``"arrow": true``. A request's exception comes back as ``{"error": {kind, code, message}}`` and is raised on the
client as the same class (:data:`ERROR_KINDS`), else as :class:`RemoteArchiveError`; the connection stays up.

Configuration (environment):

- ``CANARCHIVE_LOCAL``: the server command line (local mode, no ssh). It wins over ``CANARCHIVE_SSH``.
- ``CANARCHIVE_SSH``: ``user@host``. ``CANARCHIVE_SSH_KEY``: a key file. ``CANARCHIVE_SSH_OPTS``: more ssh
  arguments. The command run is ``ssh -T -o BatchMode=yes -o ServerAliveInterval=30 [-i KEY] [OPTS] TARGET
  canarchive-serve``; the key's forced command on the server runs :func:`serve`.
"""
from __future__ import annotations

import fnmatch
import json
import os
import re
import shlex
import struct
import subprocess
import sys
import threading
from pathlib import PurePosixPath
from types import SimpleNamespace

from .reader import ArchiveParser, start_at

PROTOCOL = 1
SCHEME = "canarchive:"
MAX_MESSAGE = 1 << 30                                 # a longer length is a desync
ROW_KEYS = ("name", "size", "session", "first_us", "last_us")
ERROR_KINDS = ("ArchiveError", "FileNotFoundError", "NotImplementedError", "KeyError", "ValueError")
_NAME_RE = re.compile(r"^canarchive:[/\\]{1,2}([^/\\]+)(?:[/\\]([^/\\]+))?[/\\]?$")


class RemoteArchiveError(RuntimeError):
    """A remote archive error that has no local class: the server's exception of another kind, a lost or broken
    connection, or no server configured."""


# ------------------------------------------------------------------ names


def _text(x) -> str | None:
    if isinstance(x, ArchiveLog):
        return os.fspath(x)
    if isinstance(x, str):
        return x
    if isinstance(x, os.PathLike):
        s = os.fspath(x)
        return s if isinstance(s, str) else None
    return None


def is_remote(x) -> bool:
    """True for a ``canarchive:`` name or root in any of its forms (``str``, ``Path``, :class:`ArchiveLog`)."""
    s = _text(x)
    return s is not None and s.startswith(SCHEME)


def _check_part(part: str, what: str) -> str:
    if part in ("", ".", "..") or "\0" in part or "/" in part or "\\" in part:
        raise ValueError(f"canarchive: bad {what} {part!r}")
    return part


def parse_name(x) -> tuple[str, str | None]:
    """(vehicle, log name) of a ``canarchive:`` name; the log name is None for a root."""
    s = _text(x)
    m = _NAME_RE.match(s or "")
    if not m:
        raise ValueError(f"not a canarchive name: {x!r} (canarchive://<vehicle>/<log name>)")
    return _check_part(m.group(1), "vehicle"), (None if m.group(2) is None else _check_part(m.group(2), "log name"))


# ------------------------------------------------------------------ listing


class ArchiveLog(os.PathLike):
    """One log of a remote archive listing, path-like: ``Path(log)`` and ``parse_file(log)`` work. Attributes:
    ``name`` (the original log name), ``stem``, ``suffix``, ``vehicle``, ``session``, ``size`` (the original text
    size), ``first_us`` / ``last_us`` (the smallest and largest ``ts_us``), ``start_us`` (the instant ``start()``
    gives, None when the catalog does not have it), ``info`` (every other catalog column)."""

    def __init__(self, vehicle: str, row: dict):
        missing = [k for k in ROW_KEYS if k not in row]
        if missing:
            raise ValueError(f"canarchive list row for {row.get('name')!r} has no {', '.join(missing)}")
        self.vehicle = _check_part(vehicle, "vehicle")
        self.name = _check_part(row["name"], "log name")
        self.size = row["size"]
        self.session = row["session"]
        self.first_us = row["first_us"]
        self.last_us = row["last_us"]
        self.start_us = row.get("start_us")
        self.info = {k: v for k, v in row.items() if k not in ROW_KEYS and k != "start_us"}

    @property
    def stem(self) -> str:
        return PurePosixPath(self.name).stem

    @property
    def suffix(self) -> str:
        return PurePosixPath(self.name).suffix

    def __fspath__(self) -> str:
        return f"{SCHEME}//{self.vehicle}/{self.name}"

    __str__ = __fspath__

    def __repr__(self) -> str:
        return f"ArchiveLog({os.fspath(self)!r})"

    def __eq__(self, other) -> bool:
        return isinstance(other, ArchiveLog) and (self.vehicle, self.name) == (other.vehicle, other.name)

    def __hash__(self) -> int:
        return hash((self.vehicle, self.name))

    def __lt__(self, other) -> bool:
        return (self.vehicle, self.name) < (other.vehicle, other.name)

    def stat(self):
        """``st_size`` (the original text size) and ``st_mtime`` (the device file's mtime, ``info["mtime_ms"]``,
        else the first record's time)."""
        ms = self.info.get("mtime_ms")
        mtime = ms / 1000 if ms is not None else (None if self.first_us is None else self.first_us / 1e6)
        return SimpleNamespace(st_size=self.size, st_mtime=mtime)

    def exists(self) -> bool:
        return True

    def is_file(self) -> bool:
        return True

    def is_dir(self) -> bool:
        return False


def _overlaps(row, first_us, last_us) -> bool:
    if last_us is not None and row["first_us"] is not None and row["first_us"] > last_us:
        return False
    if first_us is not None and row["last_us"] is not None and row["last_us"] < first_us:
        return False
    return True


def list_logs(root, pattern: str | None = None, *, first_us: int | None = None,
              last_us: int | None = None) -> list[ArchiveLog]:
    """The logs under ``canarchive://<vehicle>``, sorted by name. ``pattern``: an fnmatch pattern on the log name.
    ``first_us`` / ``last_us``: only the logs whose records overlap that window (UTC epoch microseconds)."""
    vehicle, name = parse_name(root)
    if name is not None:
        raise ValueError(f"{root}: a log, not a root (canarchive://<vehicle>)")
    head, _ = connection().request({"op": "list", "vehicle": vehicle,
                                    "filters": {"pattern": pattern, "first_us": first_us, "last_us": last_us}})
    logs = [ArchiveLog(vehicle, r) for r in head["rows"]]
    logs = [g for g in logs if (pattern is None or fnmatch.fnmatchcase(g.name, pattern))
            and _overlaps({"first_us": g.first_us, "last_us": g.last_us}, first_us, last_us)]
    return sorted(logs)


# ------------------------------------------------------------------ framing


def _send(w, b: bytes) -> None:
    w.write(struct.pack(">Q", len(b)) + b)
    w.flush()


def _read_exact(r, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        b = r.read(n - len(buf))
        if not b:
            raise EOFError("canarchive: the other end closed the connection")
        buf += b
    return bytes(buf)


def _recv(r) -> bytes:
    n = struct.unpack(">Q", _read_exact(r, 8))[0]
    if n > MAX_MESSAGE:
        raise RemoteArchiveError(f"canarchive: message length {n} is over {MAX_MESSAGE}: the stream is out of step")
    return _read_exact(r, n)


def _ipc(table) -> bytes:
    import pyarrow as pa
    sink = pa.BufferOutputStream()
    with pa.ipc.new_stream(sink, table.schema, options=pa.ipc.IpcWriteOptions(compression="zstd")) as w:
        w.write_table(table)
    return sink.getvalue().to_pybytes()


def _from_ipc(b: bytes):
    import pyarrow as pa
    return pa.ipc.open_stream(pa.py_buffer(b)).read_all()


# ------------------------------------------------------------------ client


def _raise(err: dict):
    kind, msg = err.get("kind"), err.get("message", "")
    if kind == "ArchiveError":
        from .lines import ArchiveError
        e = ArchiveError.__new__(ArchiveError)
        ValueError.__init__(e, msg)
        e.code = err.get("code")
        raise e
    cls = {"FileNotFoundError": FileNotFoundError, "NotImplementedError": NotImplementedError,
           "KeyError": KeyError, "ValueError": ValueError}.get(kind)
    if cls is not None:
        raise cls(msg)
    raise RemoteArchiveError(f"server {err.get('type')}: {msg}")


def server_argv() -> list[str]:
    """The command that starts the server, from the environment (see the module text)."""
    local = os.environ.get("CANARCHIVE_LOCAL")
    if local:
        return shlex.split(local, posix=os.name != "nt")
    target = os.environ.get("CANARCHIVE_SSH")
    if not target:
        raise RemoteArchiveError("canarchive: no server configured: set CANARCHIVE_SSH (user@host, with "
                                 "CANARCHIVE_SSH_KEY) or CANARCHIVE_LOCAL (the server command)")
    argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ServerAliveInterval=30"]
    key = os.environ.get("CANARCHIVE_SSH_KEY")
    if key:
        argv += ["-i", key]
    argv += shlex.split(os.environ.get("CANARCHIVE_SSH_OPTS", ""), posix=os.name != "nt")
    return argv + [target, "canarchive-serve"]


class Connection:
    """One server subprocess; requests in turn, under a lock."""

    def __init__(self, argv: list[str]):
        self.argv = argv
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0)
        self.lock = threading.Lock()
        self.dead = False
        self.requests = 0
        self.rows_received = 0                       # rows of every table received
        self.frame_rows_received = 0                 # rows of "frames" answers only
        self.bytes_received = 0
        try:
            hello = json.loads(_recv(self.proc.stdout))
        except (EOFError, ValueError, RemoteArchiveError) as e:
            self.close()
            raise RemoteArchiveError(f"canarchive: no hello from the server ({' '.join(argv)}): {e}") from None
        if hello.get("protocol") != PROTOCOL:
            self.close()
            raise RemoteArchiveError(f"canarchive: the server speaks protocol {hello.get('protocol')}, this client "
                                     f"{PROTOCOL} (server canbench {hello.get('canbench')})")
        self.server_canbench = hello.get("canbench")

    def request(self, req: dict):
        """(answer JSON, table or None). Raises the server's error for this request."""
        with self.lock:
            if self.dead:
                raise RemoteArchiveError("canarchive: the connection is closed")
            try:
                _send(self.proc.stdin, json.dumps(req).encode())
                raw = _recv(self.proc.stdout)
                head = json.loads(raw)
                body = _recv(self.proc.stdout) if head.get("arrow") else None
                table = _from_ipc(body) if body is not None else None
                self.bytes_received += 16 + len(raw) + (len(body) if body is not None else 0)
            except (EOFError, OSError, ValueError, RemoteArchiveError) as e:
                self.close()
                raise RemoteArchiveError(f"canarchive: connection lost during {req.get('op')}: {e}") from None
            self.requests += 1
            if table is not None:
                self.rows_received += table.num_rows
                if req.get("op") == "frames":
                    self.frame_rows_received += table.num_rows
        if "error" in head:
            _raise(head["error"])
        return head, table

    def close(self):
        self.dead = True
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()


_conn: Connection | None = None
_conn_pid: int | None = None
_conn_lock = threading.Lock()


def connection() -> Connection:
    """This process's connection: opened at first use, again after a fork or a lost connection."""
    global _conn, _conn_pid
    with _conn_lock:
        if _conn is None or _conn.dead or _conn_pid != os.getpid():
            _conn, _conn_pid = Connection(server_argv()), os.getpid()
        return _conn


def close_connection() -> None:
    global _conn
    with _conn_lock:
        if _conn is not None and _conn_pid == os.getpid():
            _conn.close()
        _conn = None


class RemoteSource:
    """A remote archive as :func:`canbench.archive.direct.records` reads it (the same methods as
    :class:`canbench.archive.direct.LocalSource`)."""

    def __init__(self, path):
        self.vehicle, self.log = parse_name(path)
        if self.log is None:
            raise ValueError(f"{path}: a root, not a log (canarchive://<vehicle>/<log name>)")
        self._req = {"vehicle": self.vehicle, "name": self.log}
        head, _ = connection().request({"op": "open", **self._req})
        self.name, self.meta, self._pieces, self._has_err = head["segment"], head["meta"], head["pieces"], \
            head["has_err"]

    def pieces(self) -> list:
        return self._pieces

    def events(self):
        for k in range(max(1, len(self._pieces))):
            _, t = connection().request({"op": "events", "piece": k, **self._req})
            yield from t.to_pylist()

    def frames(self, k: int, ids=None):
        _, t = connection().request({"op": "frames", "piece": k, "ids": ids, **self._req})
        return t

    def has_err(self) -> bool:
        return self._has_err

    def first_record_us(self):
        head, _ = connection().request({"op": "start", **self._req})
        return head["ts_us"]


class RemoteArchiveParser(ArchiveParser):
    """``canbench.parsers`` parser for a ``canarchive:`` name (:func:`canbench.parsers.detect_format` gives it)."""

    def start(self, path):
        """The first timed record's instant, as :meth:`ArchiveParser.start` gives it on the same archive. An
        :class:`ArchiveLog` with ``start_us`` answers with no request."""
        if isinstance(path, ArchiveLog) and path.start_us is not None:
            return start_at(path.start_us)
        vehicle, log = parse_name(path)
        head, _ = connection().request({"op": "start", "vehicle": vehicle, "name": log})
        return start_at(head["ts_us"])

    def parse_file(self, path, *, absolute: bool = False, include_errors: bool = False,
                   include_events: bool = False, mark_inferred_errors: bool = False, ids=None, clock_ids=None,
                   utc: bool = False, tmp_dir=None, via_text: bool = False):
        if via_text or tmp_dir is not None:
            raise NotImplementedError("canarchive: via_text and tmp_dir are for a local archive only")
        if utc and absolute:
            raise ValueError("utc and absolute are two meanings of time: ask for one")
        from . import direct as D
        from .reader import _direct
        yield from _direct(D, RemoteSource(path), absolute=absolute, include_errors=include_errors,
                           include_events=include_events, mark_inferred_errors=mark_inferred_errors, ids=ids,
                           clock_ids=clock_ids, utc=utc)


# ------------------------------------------------------------------ server


def _commit() -> str:
    c = os.environ.get("CANBENCH_COMMIT")
    if c:
        return c
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        return subprocess.run(["git", "-C", here, "rev-parse", "--short", "HEAD"], capture_output=True, text=True,
                              timeout=5).stdout.strip() or "unknown"
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def _error(e: BaseException) -> dict:
    kind = next((c.__name__ for c in type(e).__mro__ if c.__name__ in ERROR_KINDS), None)
    msg = e.args[0] if isinstance(e, KeyError) and e.args else str(e)
    return {"kind": kind, "type": type(e).__name__, "code": getattr(e, "code", None), "message": str(msg)}


class _Server:
    def __init__(self, resolver):
        self.resolver = resolver
        self.key = self.src = None

    def source(self, req):
        from .direct import LocalSource
        key = (_check_part(req["vehicle"], "vehicle"), _check_part(req["name"], "log name"))
        if key != self.key:
            self.key, self.src = None, None
            path = self.resolver.path(*key)
            if path is None:
                raise FileNotFoundError(f"canarchive: no log {key[1]!r} for {key[0]!r}")
            self.src, self.key = LocalSource(path), key
        return self.src

    def handle(self, req: dict):
        op = req.get("op")
        if op == "list":
            rows = [dict(r) for r in self.resolver.list(_check_part(req["vehicle"], "vehicle"),
                                                        req.get("filters") or {})]
            for r in rows:
                missing = [k for k in ROW_KEYS if k not in r]
                if missing:
                    raise ValueError(f"resolver row for {r.get('name')!r} has no {', '.join(missing)}")
            return {"rows": rows}, None
        src = self.source(req)
        if op == "open":
            return {"segment": src.name, "meta": src.meta, "pieces": src.pieces(), "has_err": src.has_err()}, None
        if op == "events":
            return {"arrow": True}, src.events_window(int(req["piece"]))
        if op == "frames":
            ids = req.get("ids")
            t = src.frames(int(req["piece"]), None if ids is None else sorted(int(i) for i in ids))
            return ({"arrow": True}, t) if t is not None else ({"arrow": False}, None)
        if op == "start":
            return {"ts_us": src.first_record_us()}, None
        raise ValueError(f"canarchive: unknown request {op!r}")


def serve(rfile, wfile, resolver, *, commit: str | None = None) -> None:
    """Answer requests on ``rfile`` / ``wfile`` (binary streams) until ``rfile`` ends. ``resolver``:
    ``path(vehicle, name)`` gives the local ``.frames.parquet`` of a log (None or ``FileNotFoundError`` when there
    is none); ``list(vehicle, filters)`` gives rows with at least :data:`ROW_KEYS` (``filters``: ``pattern``,
    ``first_us``, ``last_us``, which it may ignore: the client filters again), and may add ``start_us`` and other
    catalog columns. While it runs, ``sys.stdout`` is ``sys.stderr``, so a print cannot break the stream."""
    real = sys.stdout
    sys.stdout = sys.stderr
    try:
        _send(wfile, json.dumps({"protocol": PROTOCOL, "canbench": commit or _commit()}).encode())
        srv = _Server(resolver)
        while True:
            try:
                req = json.loads(_recv(rfile))
            except EOFError:
                return
            try:
                head, table = srv.handle(req)
                body = _ipc(table) if table is not None else None
            except Exception as e:                  # noqa: BLE001  every request error goes back to the client
                head, body = {"error": _error(e)}, None
            _send(wfile, json.dumps(head).encode())
            if body is not None:
                _send(wfile, body)
    finally:
        sys.stdout = real


class DirResolver:
    """A resolver for archives in ``<root>/<vehicle>/<stem>.frames.parquet``, with no catalog (tests, and a quick
    server over a folder). A log's name is its stem with ``.trc`` (TRC) or ``.log`` (BUSMASTER)."""

    def __init__(self, root):
        from pathlib import Path
        self.root = Path(root)

    def _segments(self, vehicle):
        from . import parquet as A
        for fp in sorted((self.root / vehicle).glob("*.frames.parquet")):
            stem = fp.name[: -len(".frames.parquet")]
            meta = A.read_meta(fp.parent, stem)
            yield stem + (".trc" if meta["format"] == "trc21" else ".log"), fp, meta

    def path(self, vehicle, name):
        for n, fp, _m in self._segments(vehicle):
            if n == name:
                return fp
        return None

    def list(self, vehicle, filters):
        import pyarrow.parquet as pq
        from . import parquet as A
        rows = []
        for n, fp, meta in self._segments(vehicle):
            ts = pq.read_table(fp, columns=["ts_us"]).column("ts_us")
            import pyarrow.compute as pc
            mm = pc.min_max(ts).as_py() if len(ts) else {"min": None, "max": None}
            rows.append({"name": n, "size": meta["source"]["text_size"], "session": n.rsplit(".", 1)[0],
                         "first_us": mm["min"], "last_us": mm["max"],
                         "start_us": A.first_record_us(fp.parent, n.rsplit(".", 1)[0], meta),
                         "format": meta["format"]})
        return rows


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "serve-dir":
        serve(sys.stdin.buffer, sys.stdout.buffer, DirResolver(sys.argv[2]))
    else:
        print("usage: python -m canbench.archive.remote serve-dir <root>", file=sys.stderr)
        sys.exit(2)
