# can-tools (`canbench`)

Standalone CAN **acquisition, logging, replay, and GUI** toolkit. Detects every
connected CAN dongle, logs traffic from all of them at once, replays captures
back onto hardware, and (Phase 2) drives it all from a distributable desktop GUI.

This repo is the runtime/hardware/UI half of a CAN reverse-engineering workflow.
The offline analysis framework (surveys, correlation, DBC building, UDS) lives
separately; nothing in here depends on it.

## Status

| Area | State |
|------|-------|
| Hardware layer (`canbench.live`) | Working — ixxat, kvaser, pcan, socketcan, gs_usb |
| `can_logger` / `can_replayer` (CLI) | Working — candump / SocketCAN default format; the replayer reads BUSMASTER (incl. `_T` sessions) and PEAK TRC by content and picks buses by anchors |
| Passthrough bridge (`can_logger --passthrough`) + virtual/udp test bus | Working |
| Desktop GUI logger (`can_gui.py`): profiles, dongle select, per-bus frames/sec, candump logging | Phase 2 proto — working, iterating |
| Windows packaging (PyInstaller onedir zip) | Working — `packaging/build.py`; gs_usb/libusb bundled, verified in the frozen exe |
| Live signal decode | Phase 3 (planned) |

## Log format

The default capture format is **candump / SocketCAN `.log`** — read and written
natively by [python-can](https://python-can.readthedocs.io), plain-text and
greppable, with absolute epoch timestamps (each frame's own, from its adapter's clock put on the
wall clock: `canbench/live/clock.py`) and a per-line interface field that
preserves multi-bus identity (`can0`, `can1`, ...). Vector `.asc` / `.blf` and
CSV are also supported for read/replay (dispatched by file extension).

**Reading is by content first.** `canbench.parsers` (stdlib-only readers for
BUSMASTER, candump, PEAK TRC 1.x/2.0, Vector ASC and SavvyCAN CSV; see
`canbench/parsers/parsers.md`) detects a file's format from its first lines, and
`canbench.logio.read_messages` reads BUSMASTER and SavvyCAN through it, since
python-can has no reader for either. A BUSMASTER `.log` is therefore no longer
mistaken for candump. The replayer loads through `canbench.replay`, which also
reads PEAK TRC with its error and status records.

**Error frames, one layout for every adapter.** Adapters report bus errors in
their own styles. canbench carries them all as Linux `can/error.h` error
frames: SocketCAN and gs_usb already give that layout, and the tools'
PCAN and Kvaser classes (`canbench.live.pcan_bus`, `canbench.live.kvaser_bus`,
selected by `canbench.live.backends.install()`, which `can_logger`,
`can_replayer` and `can_gui` call) translate theirs, keeping the adapter's own
id and bytes on the message. `canbench.errors` decodes the layout into one
record, and `can_logger -o x.trc` writes TRC 2.1 with each error as PEAK's
`ER` / `ST` / `EC` records plus an `EV` line holding what the adapter itself
reported (python-can's TRC writer drops error, remote and CAN FD frames). The
PCAN class also turns on PCAN-Basic's hard reset (without it a reset does not
clear bus-off on Linux) and resets the channel itself after bus-off, because
PCAN-Basic for Linux's auto-reset does not fire on a failed send
(`canbench/live/pcan-busoff-recovery.md`).

## Requirements

```
py -3.12 -m pip install -r requirements.txt     # Windows
python3   -m pip install -r requirements.txt     # Linux (socketcan)
```

No Python is required on machines that run the packaged Windows build (Phase 2).
The only prerequisites are the **vendor drivers** for whichever dongle you use
(Kvaser CANlib, ixxat VCI4, PCAN driver). The Innomaker/gs_usb dongle and the
virtual/localhost test bus need no driver at all.

## CLI usage

```bash
# Log every connected dongle to a timestamped candump .log in the current dir
python tools/can_logger.py

# On Windows with an ixxat dongle, use the self-elevating launcher so
# receive-overflow USB recovery can run (needs admin):
tools\can_logger_admin.bat --output capture.log

# Replay a capture back onto hardware at original timing
python tools/can_replayer.py capture.log

# Replay one bus of a BUSMASTER session, every _T chunk, chosen by anchor ids
python tools/can_replayer.py coda_20261025_193221_T0.log --session --vehicle coda --bus d_can

# Replay only 120 s to 200 s after the log's first frame (no cut file needed)
python tools/can_replayer.py capture.log --window 120:200
```

A channel number in a BUSMASTER or TRC capture is dongle insertion order, not a
bus, so `--bus 2` is refused for those formats unless `--raw-channel` is given;
`--vehicle <v> --bus <name>` finds the bus by anchor ids
(`canbench/live/vehicle_configs.py`) and refuses when they do not separate.
The replayer never transmits non-frame records (BUSMASTER `ERR`, TRC
`ER`/`ST`/`EC`/`EV`), error frames, or frames marked as inferred adapter error
reports (`canbench/parsers/inferred_errors.py`); it counts each in its summary.

Adapters are chosen the same way: by identity, not position. With one adapter
detected, every replayed bus goes out on it. With two or more, pin each bus with
`--adapter BUS=ID`, using the ids printed at startup (`serial:<s>` or
`usb:<port>` name a physical adapter; `canN`, `PCAN_USBBUSn` and Kvaser channel
numbers follow plug order), or narrow `--brands` to one; otherwise the replayer
refuses rather than guess which wire each adapter is on.

**On the madhouse bench, ask for an adapter by its canctl role** (user ruling 2026-11-18,
canbus-esp-fw-vtrux `shared/bench/SPEC.md` section 8): `canmain`, `canchg`, `canx2`, `kvaser`,
`pcanfd`. Every tool that opens a bench adapter, in any session, does this; no tool takes one by an
enumeration index, a channel number or the first of its kind found. `canbench.bench_roles` turns a
role into a device through canctl's read-only `canctl roles` (no serials): `resolve(role)` says where
it is and how to bring it up (netdev, USB bus and address), and `open_role(role, modes=...,
hw_timestamps=...)` opens it, after the caller's own `canctl up` (`bench_roles` never brings a link up or
down), refusing with the reason when the role is absent, in a mode the caller did not allow, or its
link is down. On a bench host every detected adapter also carries a `role:<role>` id, so the CLIs take
`can_replayer --adapter b_can=role:pcanfd --adapter d_can=role:canx2` and `can_logger --roles
canmain,kvaser`. The serial, USB and channel ids above stay for use off the bench.

**`canbench.bench_layer`, the bench-role layer** (both ESP reviewers' request, 2026-11-19; the owner allowed
canbench to run canctl on an explicit call, behind a plugged-in guard): `set_guard(fn)` registers the caller's
bench guard (with none, nothing here touches the bench); `link_up(role, bitrate, restart_ms=)` /
`link_down(role)` run `sudo -n canctl up|down` and read the link back with `ip -details -json` (UP, bitrate, not
listen-only); `link_counters(role)` reads a SocketCAN role's counters, read-only and without the guard (`ip -details -s -s -json`: `state`, `bus_off`, `restarts`, `error_passive`, `error_warning`, `bus_error`, `arbitration_lost`, `tx_dropped`, `tx_aborted_errors`, `tx_errors`, `tx_packets`; cumulative, so read before and after a window; a missing key raises, never reads as 0); `set_mode` / `to_libusb` / `to_socketcan` run `canctl mode` and read the role back from `canctl
roles`; `open_bench(role, bitrate, mode=, hw_timestamps=, restore=True, if_up="take")` brings the role to the
caller's mode (defaults `DEFAULT_MODES`: pcanfd pcan, canchg and canmain libusb, kvaser socketcan), brings a
SocketCAN link up, opens it by role, and on `shutdown()` puts it back as found; a failed open, at any step (a mode
that did not settle, a link that read back wrong, the open itself), puts it back too. `restore=False` keeps it for
a whole run; `gs_mode(bus, start)` (gen-inhibit reviewer, 2026-12-02) puts an open libusb gs_usb role in START (the open's flags: it acknowledges) or RESET (silent) by one MODE control transfer, never `GsUsb.start()`, behind the guard, and returns the perf times just before and after it (no read-back; `bus.bench_gs_mode` is what was last sent); it refuses any other bus, a non-bool `start`, a shut-down bus and a device with more than one channel, so a probe opens its acknowledging node once per arm; `if_up="refuse"` refuses a role whose link is found up, touching nothing (`LinkFoundUp`, a `BenchLayerError` carrying `role`, `netdev` and the `link` read). A libusb gs_usb role must
be read: the device stops taking sends after 257 unread TX echoes; `drain=True` (libusb gs_usb only) runs a reader
thread that reads and counts everything (`bus.bench_drain`) for a caller that only sends, refuses `recv` while it
runs, and stops on `bus.stop_drain()` or `shutdown()`; its counts are split at the bus's first `send()` (`before_send`, with the first 32 frames' kind, id and data, and `after_send`), and `open_bench` returns once a drain read has come back empty (`primed`, at most 50 ms), so a frame the device hands over at open (one left from an earlier session) is counted before the first send; it reads 1 ms at a time, so a stop waits out at most one read (`stop_ms` in the counts; on the bench 1.1-2.5 ms, the whole `shutdown()` 1.5-3.0 ms). A libusb gs_usb role from `open_role` honours
`send(msg, timeout)` (python-can's GsUsbBus ignores it; pyusb's default is 1 s). Index, channel, USB bus / address, device id, serial and interface keywords are refused.
A PCAN role opened with `bus_states="report"` (`open_role` / `open_bench`, both ESP reviewers 2026-11-19) is
`canbench.live.pcan_bus.CanbenchPcanBus`: bus states, status messages and overruns come up as Linux-layout
controller-state error frames in the stream and are never raised (python-can's `PcanBus`, the default
`bus_states="raise"`, raises on error passive, bus-off and overruns); an overrun carries `CAN_ERR_CRTL_RX_OVERFLOW`,
which `canbench.errors.lost_frames(msg)` tests; `canbench_busoff_reset=False` passes through for a witness.
`bus_error(bus, msg)` counts only bus-error classes on SocketCAN and on `CanbenchPcanBus` (not CRTL, BUSOFF,
RESTARTED, CNT alone), every error frame elsewhere. `canbench.bench_scan` is the adapter-open scan a project runs on its own tree from its own
test (`scan_paths`, `py_files`, `self_check`).

**`canbench.reader_guard`, the reader guard and the screen** (the charge-interposer reviewer's request under the
shared-first rule, approved by both ESP reviewers 2026-11-21): `screen(bus, msg, rec, on_missed="stop")` keeps a data
frame and an error frame `bus_error` counts, raises `MissedFrames` on an error frame `missed(msg)` names ("frames
lost", "bus-off", "a restart after bus-off"; `on_missed="mark"` keeps it and notes the reason), and counts any other
error frame as a state row (the first 256 logged with their perf time). `ReaderRecord` keeps the first exception
only (`"Type: text"`, its type, host and perf time), the first missed-frames reason, the state rows and the rows
kept, with `as_dict()` / `from_dict()`. `guard(rec, stop, step)` runs a step until stop, recording the first raise.
Both readers run `read_loop`: with `drain=True` (the default) they read on after stop until a read comes back empty,
so frames queued at stop are read (a bus that never goes quiet keeps a draining reader reading until its join
timeout), and an `end_extra(bus)` hook's value lands in `record.extra`. `GuardedReader` is a reader thread (a thread
that outlives `join(timeout)` is recorded as `ReaderHung`, not killed); `ForkedReader` is the same reader in a fork
child (POSIX), rows batched over a one-way pipe and rebuilt as `can.Message` (`RowMessage`) in the parent, an
`extract(msg)` hook's dict set as attributes on each (a project's per-frame stamps), the record shipped at the end,
a child that outlives `join(timeout)` killed (`ReaderHung`), a pipe closed before the end recorded (`ReaderLost`).
Two options (gen-inhibit reviewer, 2026-12-02, approved by both ESP reviewers): `on_state="row"` (on `screen`,
`read_loop` and both readers) also returns a state row as a row, still counted in `states` and `state_log`, and the
record names the mode (`record.on_state`, also across the pipe); `GuardedReader(catch=BaseException)` records a
`SystemExit` or `KeyboardInterrupt` that ends the thread (a caught exception always ends the reader). The defaults,
`"count"` and `Exception`, are as before.
`ForkedReader`'s child reads on a thread of its own and sends from its main thread (gen-inhibit tester, 2026-12-04,
approved by both ESP reviewers): a send that blocks because the parent is slow no longer stops the reads, so the
socket buffer no longer overflows unseen at full-bus rate. Rows wait in the child with no cap, so `join`'s timeout
must cover the backlog at stop. `.info` gains `pending_max` (the most rows the child held), `rows_sent` and
`rows_received`. `read_loop(halt=)` ends the loop before its next read, with no drain.
No VOID lines or verdicts: those stay in each project.

**`canbench.echo_watch`, own-echo accounting on a SocketCAN bus** (same request and approval): `EchoWatch(bus,
bound_s)` notes each send before `bus.send` and times it when `send` returns, reads what is waiting after every send
(refused ones too), matches own echoes in order by id, extended flag and data, hands everything else to `on_rx`,
and raises `EchoMissing` once the oldest pending send is older than the caller's bound (not while `suspended`;
`rebase(t)` when the ACK is back). A send refused with ENOBUFS raises `SendRefused`, not retried and not pending.
`finish(forgive, excuse)` waits out the last echoes. `read_after_send=False` (the interposer reviewer, 2026-11-23) is for a driver whose own thread reads the bus: the watch never reads, the reader hands each frame to `saw(msg)` (True for an own echo, matched; no `on_rx`, no bound) and calls `check()` itself, and `finish` waits for those calls, checking the bound every 5 ms (`finish(read=...)` overrides). `EchoWatchedBus` is a bus whose `recv` returns only what is not
an own echo (`.inner` for the classifier); `open_for_echoes(role, bitrate)` is `open_bench` with own messages on
and rx error frames off, for a SocketCAN role only. The bound's meaning (a stall, VOID) stays in each project.

**`canbench.replay.pace`, the send pacer** (same request and approval): `pace(schedule, send, t0=, wait=, spin_s=,
stop=, until_s=, catch=, stop_on_error=, errors_kept=)` calls the caller's `send(item)` for each `(offset_s, item)`
at `t0 + offset_s` on an absolute schedule that is never reset (a late frame goes at once, the time is owed);
`wait` is `"hybrid"` (sleep to `spin_s` before, then spin), `"spin"`, or `"yield"` (hybrid with `sleep(0)` in the
spin, releasing the GIL to a reader thread in the same process). `PaceResult`: `sent`, `failed`, `start_lag_s`,
`max_lag_s` (due time to the call of `send`), `max_send_s`, `catchup` (frames already due when the previous send
returned), `elapsed_s`, `first_error` / `errors`, `ended`. `looped(frames, span_s)` repeats a slice with the offset
growing. No CAN is touched and no verdict made. Two hooks (gen-inhibit reviewer, 2026-12-02, for its flood loops;
approved by both ESP reviewers): `before(i, due)`, called once before each frame's wait, also for a frame already
due; and `fill(i, due)`, called inside the wait only while `clock() < due - fill_guard_s` (so never for a frame
already due), returning the clock time of its next call or None, with `pace` waiting between calls in its own
`wait`. `PaceResult` counts them: `before_calls`, `max_before_s`, `fill_calls`, `max_fill_s`, `fill_overrun` (the
last fill call returned after the frame's due time). A hook's exception propagates, not counted in `failed`; any
exception that ends the run carries the result so far as `exc.pace_result` (charge-interposer reviewer).

`<interface>:serial:<s>` also names the backend. On Linux an Innomaker is either on
the kernel's gs_usb driver (SocketCAN) or on libusb (python-can `gs_usb`), with the
same serial: `serial:<s>` matches it on whichever it is on, `socketcan:serial:<s>`
or `gs_usb:serial:<s>` only on that backend, and a pin to the wrong backend is
refused with the reason. Innomakers can be on both backends at once: detection
lists each libusb one (opened by USB bus and address) beside the SocketCAN ones.

**Localhost replay, no hardware:** `--udp-multicast GROUP[:PORT]` on both the replayer and
the logger uses python-can's `udp_multicast` bus instead of detected adapters, e.g.

```bash
python tools/can_logger.py --udp-multicast 239.99.0.11:47811 --udp-multicast 239.99.0.12:47812 -o cap.trc
python tools/can_replayer.py coda.log --vehicle coda --udp-multicast 239.99.0.11:47811 \
    --udp-multicast 239.99.0.12:47812 --adapter d_can=udp:239.99.0.11 --adapter b_can=udp:239.99.0.12
```

Every bus can-tools opens goes through `canbench.buses.open_bus`, which opens a
`udp_multicast` bus with hop limit 0 and reads it back (`confine_to_host`), refusing to
start otherwise: python-can's default of 1 puts every frame on the LAN, which flooded
the house network on 2026-09-01. Give each bus its own port: python-can binds every
socket to its port on all addresses, so two groups on one port hear each other's frames,
and the tools refuse a shared port.

See `tools/README-can_logger.md` for the logger's hardware handling and ixxat
overflow recovery.

## Layout

```
canbench/
  live/          dongle detection, per-bus RX threads, ixxat USB reset
                 (see live/pcan-busoff-recovery.md for the PCAN bus-off / no-ACK failure mode)
                 linux_fixes.py: two Linux workarounds applied when receiver is imported (or call
                 linux_fixes.apply()): python-can's Kvaser backend on linuxcan (SET_LOCAL_TXACK needs a
                 4-byte buffer) and gs_usb's start() without the USB reset that makes an Innomaker
                 re-enumerate. Hand an Innomaker back to the kernel in-process only after release_gs_usb().
                 backends.py: install() puts pcan_bus.CanbenchPcanBus and kvaser_bus.CanbenchKvaserBus
                 behind python-can's "pcan" / "kvaser" names (Linux-layout error reports, PCAN bus-off reset)
  live/clock.py  frame timestamps: the adapter's clock on the wall clock (drift, wrap)
  bench_roles.py open a bench adapter by its canctl role (canctl roles -> resolve / open_role, refusals),
                 role:<role> ids on detected adapters; shared/bench SPEC section 8 (2026-11-18)
  bench_layer.py the bench-role layer: guard, canctl link/mode with read-back, open_bench (restore as found),
                 pick refusals, bus-error classifier (2026-11-19); gs_mode, START/RESET on an open
                 libusb gs_usb bus (2026-12-02)
  bench_scan.py  the adapter-open scan a project runs on its own tree (2026-11-19)
  reader_guard.py  the screen (missed frames, state rows), the reader record, guard, GuardedReader and
                 ForkedReader (a reader in a fork child) (2026-11-21)
  echo_watch.py  own-echo accounting on a SocketCAN bus: EchoWatch, EchoWatchedBus, open_for_echoes (2026-11-21)
  live/socketcan_hw.py  opt-in SocketCAN bus (SocketcanHwBus) with SO_TIMESTAMPING: each frame keeps the host
                 receive stamp (msg.timestamp) and the adapter's raw hardware stamp (msg.hw_timestamp), all
                 error classes passed; a per-open check (bus.stamp_check) that the hardware stamps are nonzero,
                 advancing and on the adapter's clock, else host stamps only and why. Kvaser on kvaser_usb first
  errors.py      the canonical error record: Linux error-frame decoding, PCAN / Kvaser translations, TRC records
  trcwriter.py   TRC 2.1 writer keeping error (ER/ST/EC + EV), remote and CAN FD frames; $STARTTIME UTC,
                 plus `Start time (UTC)` / `Start time (local)` comment lines (owner ruling 2026-11-13)
  logio.py       log read/write: content-detected reading, candump writing (.trc: trcwriter); capture_start (a capture's start, utc or local basis, from its format's parser)
  replay.py      loading a capture for replay: _T segments chained on their capture starts (any format that states one; utc and local not mixed), buses by anchors, what is not sent; per-bus send failures (SendStats), the wait on a full SocketCAN queue (send_waiting, ENOBUFS); the send pacer (pace, PaceResult, looped; 2026-11-21)
  parsers/       stdlib log readers (BUSMASTER, candump, TRC 1.0-2.1, ASC, SavvyCAN), each also from gzip; parsers.md
  archive/       the CAN log archive (2026-12-12, reverse-it tools/plans/canbench-archive.md): lines.py, TRC 2.1
                 and BUSMASTER to a Segment (frames, events, residue, tail) and back byte for byte, stdlib only;
                 ArchiveError(code) for a file it does not take (another format or TRC version, CAN FD, DEC mode)
                 parquet.py (needs pyarrow, imported only there): convert a log to <name>.frames.parquet and
                 <name>.events.parquet (ts_us absolute UTC; the TRC start, a corrected start, or the BUSMASTER
                 first-record instant the caller gives), rebuild it, verify it against parse_file(); load, records.
                 Streaming since 2026-12-14 (plan step 7): read in blocks and written in pieces of up to 4,194,304
                 lines, each sorted in itself, so memory does not grow with the file; verify, iter_rebuild and
                 walk work piece by piece; temp files go to tmp_dir, which must be on disk for a large file
                 reader.py: ArchiveParser, so parse_file(), detect_format(), capture_start, read_messages and
                 replay take an archive pair (records identical to the original's); parse_file(utc=True) for
                 UTC epoch times; load_ids() returns chosen ids as a pyarrow table
                 direct.py (needs numpy): since 2026-12-15 (plan step 8) parse_file() on an archive builds the
                 records from the columns, about 6x the text parse, no temp file; via_text=True keeps the
                 rebuild path
                 remote.py: since 2026-12-17 (plan step 9) the remote archive as a log format:
                 parse_file("canarchive://<vehicle>/<log name>") with every option, list_logs() of path-like
                 ArchiveLog objects, over one ssh connection per process (CANARCHIVE_SSH, CANARCHIVE_SSH_KEY) or a
                 local server (CANARCHIVE_LOCAL); serve() is the server loop, the resolver is the caller's
  gui/           PyQt logger GUI                          (Phase 2)
  passthrough.py two-dongle bridge                        (Phase 2)
  profiles.py    vehicle-profile .ini loader              (Phase 2)
tools/           CLI entry points; trc_parity_fixtures.py writes tests/fixtures/trc_parity
                 (synthetic error-decoding and TRC vectors for other implementations, e.g. the Android loggers)
packaging/       PyInstaller onedir build                 (Phase 2)
tests/           virtual/udp-bus tests, no hardware       (Phase 2)
```

## License

GPL-3.0-or-later: see `LICENSE`. The packaged Windows build bundles PyQt5 (GPL) along with
python-can and libusb (LGPL), so a copy of the zip passed on carries the same terms, with this
repository as its source.
