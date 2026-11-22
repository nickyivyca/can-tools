# tests/

Hardware-free tests for `canbench` (Phase 2).

Tests run against python-can's **`virtual`** bus (in-process) and
**`udp_multicast`** bus (cross-process localhost "network CAN"), so the logger,
replayer, passthrough bridge, and candump round-trip can be validated with no
dongles attached.

`test_udp_cli.py` replays a synthetic two-bus candump log with can_replayer onto two localhost buses and
records it with can_logger to TRC, end to end, whole and with `--window` (a slice of the log).
`test_replay_load.py` covers `replay.parse_window` / `replay.window` on their own.

`test_socketcan_hw.py` covers `canbench.live.socketcan_hw` with a fake socket (crafted `struct can_frame`
and `SCM_TIMESTAMPING` data): both stamps per frame, error frames passed whole, and the per-open stamp check's
pass and its failures (all-zero hardware stamps, host time posing as hardware, stamps that don't advance).

`test_bench_roles.py` covers `canbench.bench_roles` on synthetic `canctl roles` text: each kind and mode resolved, every refusal, `open_role` only after the caller's `canctl up`, `hw_timestamps` only on a SocketCAN netdev, `role:` ids added by what canctl reports, a replay bus pinned by role, a missing or pre-roles canctl, `open_role` applying `linux_fixes` and releasing a libusb gs_usb role on `shutdown()`, and its `send(msg, timeout)` setting pyusb's write timeout for that send only (a socketcan role's send untouched).

`test_bench_layer.py` covers `canbench.bench_layer` and `canbench.bench_scan` on a stateful fake canctl and a fake `ip -details -json`: no guard or a refusing guard touches nothing; each link and mode read-back fails when the fake lies (wrong bitrate, listen-only, not up, restart-ms, still up, not settled, canctl rc 3); `open_bench` with the defaults, an override and `restore=False`, putting the role back as found on shutdown, on a failed open, on a mode move that exits 0 but does not settle and on a link that reads back wrong; `if_up="refuse"` touching nothing, raised as `LinkFoundUp` with the role and the link read; `drain=True` counting echoes, received and error frames, refusing `recv`, stopping before the device closes and within one 1 ms read, not spinning on a read that fails at once (its wait cut by the stop); splitting its counts at the first send, keeping the ids and data of what was read before it (capped), returning from `open_bench` only once the queue has been read empty, `stop_drain()` returning a copy; a PCAN role opened as `CanbenchPcanBus` with `bus_states="report"` (and `canbench_busoff_reset` passed through), python-can's pcan by default, and the refusals (an unknown `bus_states`, `report` off a PCAN role, `canbench_busoff_reset` without it); on a fake Linux PCAN-Basic, error passive, an overrun, a queue overrun with bus-heavy and error passive with an empty queue all read as error frames, never raised, with `lost_frames` true exactly for the two overruns and only the PCAN error message counted by `bus_error`; `link_counters` reading every counter with no canctl call and no guard, naming any key the fake `ip` leaves out (and `tx_aborted_errors`, which needs `-s` twice), and refusing an unreadable netdev, a role with none and a non-name; every pick refusal; the bus-error classifier; the scan's self-check and its count on can-tools' own tree. `--can-fail` runs the checks on each of 61 mutants of bench_layer, bench_scan, errors and live/pcan_bus; each must make a check fail.

`test_reader_guard.py` covers `canbench.reader_guard` on stand-in buses (a never-opened `CanbenchPcanBus`, a stand-in named as python-can's SocketCAN bus, any other backend) with error frames made by `canbench.errors`: `missed` naming the two overruns, bus-off and the restart after it and nothing else; `screen` keeping frames and bus errors, counting and logging state rows (capped at 256, the count not), raising `MissedFrames` with the reason and the PCAN status word, or keeping it with `on_missed="mark"` and noting the first reason; every error frame kept off the Linux layout; the record keeping only the first exception with its type and times, and its JSON round trip; `guard` ending at the first raise, on stop, and catching `BaseException` only when asked; `GuardedReader` stopping at missed frames, reading on with `mark` and `on_row`, recording a raise, and recording a thread that outlives its join as `ReaderHung` without killing it; `ForkedReader` shipping rows (rebuilt as `can.Message`, fields intact) and the record, reading on to an empty read after stop, recording missed frames and a `KeyboardInterrupt` in the child, killing a hung child (`ReaderHung`), recording a child that exits without its end message (`ReaderLost`), and refusing where there is no fork. `--can-fail` runs the checks on each of 30 mutants of reader_guard; each must make a check fail.

**The default suite opens no real adapter** (2026-11-18): detection in the tests runs on fake sysfs with python-can's `Bus` and the libusb scan stubbed, the GUI smoke test stubs detection, and `test_gui_hardware.py` runs only with `CANBENCH_HARDWARE_TESTS=1`, inside your own bench take. Before that, the suite's GUI tests ran real detection (PCAN channels opened at 500k) during another session's take on the madhouse bench.

Every `udp_multicast` bus is opened through `canbench.buses.open_bus`, hop limit 0, checked
(`test_buses.py`). Tests that need buses kept apart give each its own port (47800-47999).

_Test modules land here in Phase 2._
