"""The bench-role layer: set a bench adapter up by its canctl role, open it, and put it back.

Asked for by both ESP reviewers (charge-interposer and gen-inhibit, 2026-11-19) so neither project carries its own
copy; plan: reverse-it ``tools/plans/bench-role-layer.md``. It sits on :mod:`canbench.bench_roles` (which stays
read-only: it resolves and opens, and never touches a link or a mode).

This module runs ``sudo -n /usr/local/sbin/canctl``, and only when its caller asks (owner, 2026-11-19: canbench may
bring a link up or down, on an explicit call, behind a plugged-in bench guard):

* :func:`set_guard` -- **the bench guard.** A callable run before every canctl call and every open here. With none
  set, everything here that touches the bench refuses (:class:`NoGuard`). Each project plugs in its own (the ESP
  projects' ``require_bench`` reads shared/bench's lock; canbench takes no lock dependency, since the Android and
  can-tools hand-take roles have no shared/bench).
* :func:`link_up` / :func:`link_down` -- ``canctl up <role> <bitrate> [restart-ms N]`` / ``canctl down <role>``,
  each read back with ``ip -details -json link show <netdev>`` (no root): UP, that bitrate, not listen-only (and
  the restart-ms asked for); or not UP.
* :func:`link_counters` -- read-only: a SocketCAN role's bus-off, restart, error-state, bus-error and
  arbitration-lost counts and its TX dropped / aborted / errors / packets, from ``ip -s -s -details -json``, for a
  caller that reads them before and after a window. No guard (it changes nothing), like :func:`link_info`.
* :func:`set_mode` (and :func:`to_libusb`, :func:`to_socketcan`) -- ``canctl mode <role> <mode>`` (``--wait`` for
  socketcan), read back from ``canctl roles`` until the role resolves in that mode (gs_usb socketcan: bound to
  gs_usb, with a netdev, link down). A netdev role whose link is up is refused: take it down first.
* :func:`open_bench` -- the one call a harness needs: the role brought to the caller's mode (or
  :data:`DEFAULT_MODES`), a socketcan link brought up at the bitrate, then :func:`bench_roles.open_role`. A failed
  open, at any step after the first canctl call (a mode that did not settle, a link that read back wrong, the open
  itself), puts the role back as found (mode, and link down or up at its old bitrate); with ``restore=True`` (the
  default) the bus's ``shutdown()`` does too, and with ``restore=False`` the caller keeps it set for a whole run
  and puts it back with :func:`set_mode` / :func:`link_down` itself. A link found up is taken down and put back up
  at close (``if_up="take"``, the default), or refused before anything is touched (``if_up="refuse"``, for runs that
  treat an up link as someone else's; raised as :class:`LinkFoundUp`, carrying the role and the link read). A libusb gs_usb role's caller must read the bus: the device stops taking
  sends after 257 unread TX echoes (gen-inhibit tester, 2026-11-19). ``drain=True`` runs a reader thread that
  reads and counts everything (``bus.bench_drain``) for a caller that only sends, split at the first send
  (``before_send``, with the frames' ids, and ``after_send``: the device can hand a frame left from an earlier
  session to the next open); ``recv`` is refused while it runs, and ``bus.stop_drain()`` or ``shutdown()`` stops
  it.
* :func:`gs_mode` -- an open libusb gs_usb bus to START (the flags its open started it with: it acknowledges) or
  RESET (the controller off: silent) by one MODE control transfer, never ``GsUsb.start()``; returns the perf
  times just before and after it, since gs_usb has no mode read-back (gen-inhibit reviewer, 2026-12-02, after the
  charge-interposer's ``gs_mode()`` in ``bench_t19_probe.py``; plan reverse-it ``tools/plans/bench-gs-mode.md``).
  A probe opens the acknowledging node once for a whole arm and switches it per hold.
* :func:`refuse_picks` -- index, channel, USB bus / address, device id, serial and interface keywords are refused
  everywhere here: an adapter is asked for by its role (shared/bench SPEC section 8).
* :func:`bus_error` / :func:`bus_error_class` -- the error-frame classifier (gen-inhibit reviewer, 2026-11-18): on
  SocketCAN only the bus-error classes count (TX_TIMEOUT, LOSTARB, PROT, TRX, ACK, BUSERROR), not the controller's
  CRTL, BUSOFF, RESTARTED, nor CNT alone; on any other backend every error frame counts.

The adapter-open scan each project runs on its own tree is :mod:`canbench.bench_scan`.

Errors are :class:`BenchLayerError` (a :class:`bench_roles.RoleError` passes through as it is), naming the step,
canctl's exit (2 refused, 3 did not take) and what was read back. The command lists, the clock and the sleep are
module globals so tests run on a fake canctl and a fake ``ip``.
"""
from __future__ import annotations

import json
import subprocess
import threading
import time

from canbench import bench_roles
from canbench import errors as _e

SUDO = ["sudo", "-n"]
CANCTL = None                           # None: bench_roles.CANCTL (env CANBENCH_CANCTL or /usr/local/sbin/canctl)
IP_SHOW = ["ip", "-details", "-json", "link", "show"]
IP_STATS = ["ip", "-details", "-statistics", "-statistics", "-json", "link", "show", "dev"]   # -s twice: tx aborted_errors
XSTATS_KEYS = ("bus_off", "restarts", "error_passive", "error_warning", "bus_error", "arbitration_lost")
TX_KEYS = ("dropped", "aborted_errors", "errors", "packets")
CANCTL_TIMEOUT_S = 60
WAIT_S = 10.0
POLL_S = 0.25
RC_MEANING = {2: "refused", 3: "did not take"}         # canctl's header
sleep = time.sleep
monotonic = time.monotonic
perf = time.perf_counter                # gs_mode's window bounds

PICK_KW = ("channel", "index", "bus", "address", "device_id", "serial", "interface")
MODES_BY_KIND = {"gs_usb": ("socketcan", "libusb"), "kvaser": ("socketcan", "linuxcan"), "pcan": ("pcan",),
                 "slcan": ("socketcan", "tty")}
# The defaults the two ESP projects use; a caller passes mode= for anything else (gen-inhibit's runs that hold
# canmain in libusb, a caller wanting canmain on SocketCAN, the Kvaser on leaf). canx2 has none: say which.
DEFAULT_MODES = {"pcanfd": "pcan", "canchg": "libusb", "canmain": "libusb", "kvaser": "socketcan"}

IF_UP = ("take", "refuse")
# The drain thread's read timeout, gs_usb's least (1 ms): stop_drain() waits out at most one read, so the device
# can be closed within about 2 ms of the stop (gen-inhibit reviewer, 2026-11-19: NONODE and canmain_burst_check close
# 5 +/- 3 ms after the last frame, with nothing ACKing from close + 20 ms).
DRAIN_READ_S = 0.001
DRAIN_FAIL_WAIT_S = 0.02                # after a read that fails at once (device gone): an Event wait, cut by stop
# open_bench(drain=True) returns once the drain has had a read come back empty (the device had nothing more queued),
# for at most this long, so what the device held at open is read before the caller's first send.
DRAIN_PRIME_S = 0.05
DRAIN_FRAMES_KEPT = 32                  # before_send["frames"]: the first this many frames read before the first send

BUS_ERROR_CLASSES = (_e.CAN_ERR_TX_TIMEOUT | _e.CAN_ERR_LOSTARB | _e.CAN_ERR_PROT | _e.CAN_ERR_TRX
                     | _e.CAN_ERR_ACK | _e.CAN_ERR_BUSERROR)


class BenchLayerError(RuntimeError):
    """A bench step that failed or was refused, with the reason."""


class NoGuard(BenchLayerError):
    """No bench guard is set (set_guard): nothing on the bench is touched."""


class LinkFoundUp(BenchLayerError):
    """open_bench(if_up="refuse") found the role's link up and touched nothing. ``role``, ``netdev``, and ``link``:
    the link as read (link_info: up, bitrate, listen_only, restart_ms, state; None if it could not be read)."""

    def __init__(self, msg, role, netdev, link):
        super().__init__(msg)
        self.role, self.netdev, self.link = role, netdev, link


_guard = None


def set_guard(fn):
    """Register the bench guard: a no-argument callable that raises unless this process may use the bench now.
    ``set_guard(None)`` clears it. Returns the previous one."""
    global _guard
    old, _guard = _guard, fn
    return old


def guard(what: str):
    """Run the bench guard before ``what``; NoGuard if none is set. A guard's own exception passes through."""
    if _guard is None:
        raise NoGuard(f"{what}: no bench guard set; canbench.bench_layer.set_guard(fn) first (each tool plugs in "
                      f"its own check that it holds the bench)")
    _guard()


def refuse_picks(kw, who="this call"):
    """Refuse any keyword that picks an adapter by something other than its role."""
    bad = [k for k in PICK_KW if k in kw]
    if bad:
        raise BenchLayerError(f"{who}: {', '.join(f'{k}={kw[k]!r}' for k in bad)} refused; a bench adapter is asked "
                              f"for by its canctl role, never by index, channel, USB bus/address, device id, serial "
                              f"or interface (shared/bench SPEC section 8)")


def _check_name(role):
    if not isinstance(role, str):
        raise BenchLayerError(f"role {role!r} refused: a bench adapter is asked for by its canctl role name")


def _canctl_argv(args):
    return list(SUDO) + [CANCTL or bench_roles.CANCTL] + [str(a) for a in args]


def _resolve(role):
    _check_name(role)
    return bench_roles.resolve(role, text=bench_roles.canctl_roles_text(CANCTL or bench_roles.CANCTL))


def _rc_text(rc):
    return f"rc {rc}" + (f", {RC_MEANING[rc]}" if rc in RC_MEANING else "")


def canctl(*args) -> str:
    """Run a canctl command (as root, through sudo -n) after the guard; BenchLayerError unless it exits 0."""
    guard("canctl " + " ".join(str(a) for a in args))
    argv = _canctl_argv(args)
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=CANCTL_TIMEOUT_S, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise BenchLayerError(f"canctl {' '.join(map(str, args))}: timed out after {CANCTL_TIMEOUT_S} s")
    except OSError as e:
        raise BenchLayerError(f"canctl {' '.join(map(str, args))}: could not run: {e}")
    out = (p.stdout + p.stderr).strip()
    if p.returncode != 0:
        last = out.splitlines()[-1] if out else "no output"
        raise BenchLayerError(f"canctl {' '.join(map(str, args))} failed ({_rc_text(p.returncode)}): {last}")
    return out


def link_info(netdev: str) -> dict:
    """The netdev's state from ``ip -details -json link show`` (no root): up, bitrate, listen_only, restart_ms,
    state. BenchLayerError if it cannot be read."""
    try:
        p = subprocess.run(IP_SHOW + [netdev], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            raise BenchLayerError(f"ip link show {netdev}: rc {p.returncode}: {(p.stderr or p.stdout).strip()[:200]}")
        d = json.loads(p.stdout)[0]
    except BenchLayerError:
        raise
    except Exception as e:
        raise BenchLayerError(f"the link state of {netdev} cannot be read: {type(e).__name__}: {e}")
    data = (d.get("linkinfo") or {}).get("info_data") or {}
    return {"up": "UP" in (d.get("flags") or []),
            "bitrate": (data.get("bittiming") or {}).get("bitrate"),
            "listen_only": "LISTEN-ONLY" in (data.get("ctrlmode") or []),
            "restart_ms": data.get("restart_ms"),
            "state": data.get("state")}


def link_counters(role: str) -> dict:
    """A SocketCAN role's controller and TX counters, read-only (``ip -details -statistics -statistics -json link
    show dev <netdev>``, no root, no guard): ``netdev``, ``state`` (info_data), the CAN extended stats ``bus_off``,
    ``restarts``, ``error_passive``, ``error_warning``, ``bus_error``, ``arbitration_lost`` (info_xstats), and
    ``tx_dropped``, ``tx_aborted_errors``, ``tx_errors``, ``tx_packets`` (stats64.tx). The counters are cumulative
    since the netdev appeared: read before and after a window and subtract. BenchLayerError if the role has no netdev,
    the netdev cannot be read, or any key is missing (never 0 in place of a missing value). Asked for by the
    charge-interposer tester (2026-11-20, bench_vport's bus-off count per wrong-bit-rate window)."""
    dev = _netdev(role)
    try:
        p = subprocess.run(IP_STATS + [dev], capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL)
        if p.returncode != 0:
            raise BenchLayerError(f"ip -s -s link show {dev}: rc {p.returncode}: {(p.stderr or p.stdout).strip()[:200]}")
        d = json.loads(p.stdout)[0]
    except BenchLayerError:
        raise
    except Exception as e:
        raise BenchLayerError(f"the counters of {dev} cannot be read: {type(e).__name__}: {e}")
    li = d.get("linkinfo") or {}
    xs = li.get("info_xstats") or {}
    tx = (d.get("stats64") or {}).get("tx") or {}
    state = (li.get("info_data") or {}).get("state")
    missing = ([f"info_xstats.{k}" for k in XSTATS_KEYS if not isinstance(xs.get(k), int)]
               + [f"stats64.tx.{k}" for k in TX_KEYS if not isinstance(tx.get(k), int)]
               + ([] if isinstance(state, str) else ["info_data.state"]))
    if missing:
        raise BenchLayerError(f"the counters of {dev} ({role}) lack {', '.join(missing)}")
    out = {"netdev": dev, "state": state}
    out.update({k: xs[k] for k in XSTATS_KEYS})
    out.update({f"tx_{k}": tx[k] for k in TX_KEYS})
    return out


def _netdev(role, res=None):
    res = res or _resolve(role)
    if not res.netdev:
        raise BenchLayerError(f"{role} has no netdev (mode {res.mode}); a link is brought up or down only on a "
                              f"SocketCAN netdev")
    return res.netdev


def link_up(role: str, bitrate: int, restart_ms: int | None = None) -> dict:
    """``canctl up <role> <bitrate> [restart-ms N]``, then read back: UP, that bitrate, listen-only off, and the
    restart-ms asked for. Returns the read-back."""
    guard(f"link_up {role}")
    dev = _netdev(role)
    args = ["up", role, int(bitrate)] + (["restart-ms", int(restart_ms)] if restart_ms is not None else [])
    canctl(*args)
    got = link_info(dev)
    wrong = []
    if not got["up"]:
        wrong.append("not UP")
    if got["bitrate"] != int(bitrate):
        wrong.append(f"bitrate {got['bitrate']} (asked {bitrate})")
    if got["listen_only"]:
        wrong.append("listen-only on")
    if restart_ms is not None and got["restart_ms"] != int(restart_ms):
        wrong.append(f"restart-ms {got['restart_ms']} (asked {restart_ms})")
    if wrong:
        raise BenchLayerError(f"canctl {' '.join(map(str, args))} exited 0 but {dev} reads back {', '.join(wrong)}")
    return got


def link_down(role: str) -> dict:
    """``canctl down <role>``, then read back: not UP. Returns the read-back."""
    guard(f"link_down {role}")
    dev = _netdev(role)
    canctl("down", role)
    got = link_info(dev)
    if got["up"]:
        raise BenchLayerError(f"canctl down {role} exited 0 but {dev} still reads UP")
    return got


def _table_role(role):
    """The role's raw ``canctl roles`` line (bench_roles.Role), unresolved: a half-moved role (libusb mode, still
    bound) reads here where bench_roles.resolve refuses it."""
    _check_name(role)
    table = bench_roles.roles(bench_roles.canctl_roles_text(CANCTL or bench_roles.CANCTL))
    if role not in table:
        _resolve(role)                                  # bench_roles' own refusal, with the role list
    return table[role]


def _in_mode(res, mode):
    """Whether a Resolved is settled in ``mode`` (gs_usb socketcan: bound, netdev present, link down). A gs_usb role
    in libusb mode resolves only when unbound, with a bus and address (bench_roles refuses it otherwise)."""
    if res.mode != mode:
        return False
    if res.role.kind == "gs_usb" and mode == "socketcan":
        return res.role.driver == "gs_usb" and bool(res.netdev) and res.role.link != "up"
    return True


def set_mode(role: str, mode: str, wait_s: float = WAIT_S):
    """``canctl mode <role> <mode>`` (gs_usb: socketcan / libusb; kvaser: socketcan / linuxcan), then read back
    from ``canctl roles`` until the role resolves settled in that mode, for up to ``wait_s``. A role already
    there is left alone. Refused while a netdev role's link is up. Returns the Resolved."""
    guard(f"set_mode {role} {mode}")
    r = _table_role(role)
    if r.kind not in ("gs_usb", "kvaser") or mode not in MODES_BY_KIND[r.kind]:
        raise BenchLayerError(f"{role} ({r.kind}) has no canctl mode {mode!r} (gs_usb: socketcan, libusb; kvaser: "
                              f"socketcan, linuxcan)")
    try:
        res = _resolve(role)
        if _in_mode(res, mode):
            return res
    except bench_roles.RoleError:
        pass                                            # half-moved (e.g. libusb mode, still bound): canctl again
    if r.netdev and r.link == "up":
        raise BenchLayerError(f"{role}: link {r.netdev} is up; take it down (link_down) before moving it to {mode}")
    canctl("mode", role, mode, *(["--wait", int(wait_s)] if mode == "socketcan" else []))
    t_end = monotonic() + wait_s
    last = None
    while True:
        try:
            res = _resolve(role)
            if _in_mode(res, mode):
                return res
            last = f"mode {res.mode}, driver {res.role.driver}, netdev {res.netdev}, link {res.role.link}"
        except bench_roles.RoleError as e:
            last = str(e)
        if monotonic() >= t_end:
            raise BenchLayerError(f"canctl mode {role} {mode} exited 0 but {role} is not settled in {mode} after "
                                  f"{wait_s} s: {last}")
        sleep(POLL_S)


def to_libusb(role: str, wait_s: float = WAIT_S):
    """A gs_usb role handed to libusb (python-can's gs_usb by bus and address), read back."""
    return set_mode(role, "libusb", wait_s)


def to_socketcan(role: str, wait_s: float = WAIT_S):
    """A role handed back to its kernel driver (netdev present, link down), read back."""
    return set_mode(role, "socketcan", wait_s)


def _found(res):
    """What open_bench must put back: the mode, and a netdev's link (up or down, and its settings)."""
    f = {"mode": res.mode, "link": None}
    if res.netdev:
        f["link"] = link_info(res.netdev)
    return f


def _put_back(role, found, now_mode):
    """Undo open_bench's changes: the mode as found, then a netdev's link as found (up at its old settings, or
    down). The mode step reads the raw role line, so a role a failed set_mode left half-moved is put back too.
    BenchLayerError naming the step that failed."""
    fails = []
    if found["mode"] != now_mode:
        try:
            r = _table_role(role)
            if r.netdev and r.link == "up":
                link_down(role)
            set_mode(role, found["mode"])
        except Exception as e:
            fails.append(f"mode back to {found['mode']}: {e}")
    lk = found["link"]
    if lk is not None and not fails:
        try:
            if lk["up"]:
                link_up(role, lk["bitrate"], lk["restart_ms"])
            elif _resolve(role).role.link == "up":
                link_down(role)
        except Exception as e:
            fails.append(f"link back {'up' if lk['up'] else 'down'}: {e}")
    if fails:
        raise BenchLayerError(f"{role} not put back as found: " + "; ".join(fails))


def _link_matches(lk, bitrate, restart_ms):
    return bool(lk and lk["up"] and lk["bitrate"] == int(bitrate) and not lk["listen_only"]
                and (restart_ms is None or lk["restart_ms"] == int(restart_ms)))


def open_bench(role: str, bitrate: int | None = None, *, mode: str | None = None, hw_timestamps: bool = False,
               restore: bool = True, restart_ms: int | None = None, wait_s: float = WAIT_S, if_up: str = "take",
               drain: bool = False, **kw):
    """Bring ``role`` to ``mode`` (or DEFAULT_MODES[role]), bring a SocketCAN link up at ``bitrate``, and open it
    by role. A failed open puts the role back as found; ``restore=True``: shutdown() does too. ``if_up="refuse"``:
    a link found up is refused, nothing touched (default "take": taken down or reused, and put back at close).
    ``drain=True`` (libusb gs_usb only): a reader thread reads and counts what arrives, for a caller that only
    sends (bus.bench_drain, bus.stop_drain()).
    Extra keywords go to python-can (receive_own_messages, can_filters, auto_reset, ...), never a pick
    (refuse_picks)."""
    refuse_picks(kw, f"open_bench({role!r})")
    _check_name(role)
    if if_up not in IF_UP:
        raise BenchLayerError(f"open_bench({role!r}): if_up={if_up!r}; one of {', '.join(IF_UP)}")
    guard(f"open_bench {role}")
    res = _resolve(role)
    if if_up == "refuse" and res.netdev and res.role.link == "up":
        try:
            lk = link_info(res.netdev)
        except BenchLayerError:
            lk = None
        raise LinkFoundUp(f"open_bench({role!r}): link {res.netdev} found up"
                          + (f" (bitrate {lk['bitrate']}, state {lk['state']})" if lk else "")
                          + ", refused (if_up='refuse'); nothing was touched", role, res.netdev, lk)
    kind = res.role.kind
    want = mode or DEFAULT_MODES.get(role)
    if want is None:
        raise BenchLayerError(f"open_bench({role!r}): no default mode for {role}; pass mode= "
                              f"({', '.join(MODES_BY_KIND.get(kind, ()))})")
    if want not in MODES_BY_KIND.get(kind, ()):
        raise BenchLayerError(f"open_bench({role!r}): {kind} has no mode {want!r} "
                              f"({', '.join(MODES_BY_KIND.get(kind, ()))})")
    if want == "socketcan" and bitrate is None and not (res.mode == "socketcan" and res.role.link == "up"):
        raise BenchLayerError(f"open_bench({role!r}): socketcan needs bitrate= to bring the link up")
    if want != "socketcan" and bitrate is None:
        raise BenchLayerError(f"open_bench({role!r}): mode {want} is set up when opened: give bitrate=")
    if drain and not (kind == "gs_usb" and want == "libusb"):
        raise BenchLayerError(f"open_bench({role!r}): drain is for a gs_usb role in libusb mode, not {kind} {want}")
    found = _found(res)
    # changed is set before each step that runs canctl: a step that fails part-way (a mode that did not settle, a
    # link that read back wrong) may have changed the role already, so it is put back as found.
    changed = False
    try:
        if kind in ("gs_usb", "kvaser") and res.mode != want:
            changed = True                              # before the mode move
            if res.netdev and res.role.link == "up":
                link_down(role)
            set_mode(role, want, wait_s)
        if want == "socketcan" and bitrate is not None and not (
                res.mode == want and _link_matches(found["link"], bitrate, restart_ms)):
            changed = True                              # before the link up
            link_up(role, bitrate, restart_ms)
        bus = bench_roles.open_role(role, bitrate=None if want == "socketcan" else bitrate, modes=(want,),
                                    hw_timestamps=hw_timestamps,
                                    text=bench_roles.canctl_roles_text(CANCTL or bench_roles.CANCTL), **kw)
    except Exception as e:
        if changed:
            try:
                _put_back(role, found, want)
            except BenchLayerError as e2:
                raise BenchLayerError(f"open_bench({role!r}) failed: {e}; and {e2}") from e
        raise
    try:
        bus.bench_layer = {"role": role, "mode": want, "found": found, "restore": restore}
    except AttributeError:
        pass
    if drain:
        _start_drain(bus, role)
    if restore and changed:
        _restore_on_shutdown(bus, role, found, want)
    return bus


def _start_drain(bus, role):
    """A reader thread on a libusb gs_usb bus that reads and counts every frame (TX echoes, received frames, error
    frames) so a caller that only sends never fills the device's echo slots. bus.recv is refused while it runs;
    bus.stop_drain() stops it (and returns the counts, with stop_ms: how long the stop took), as shutdown() does
    before closing the device. Each read is 1 ms (DRAIN_READ_S), so a stop waits out at most one read.

    echoes / rx / errors count everything read; before_send and after_send split them at the bus's first send()
    (gen-inhibit reviewer, 2026-11-19: canmain handed a replay one frame more than it sent, read at the next open).
    before_send also keeps the first DRAIN_FRAMES_KEPT frames read (kind, id, extended, data hex). Before returning,
    the caller waits until a read has come back empty (primed; at most DRAIN_PRIME_S), so what the device held at
    open lands in before_send."""
    def counts():
        return {"echoes": 0, "rx": 0, "errors": 0}

    stats = {"echoes": 0, "rx": 0, "errors": 0, "running": True, "error": None, "stop_ms": None, "primed": False,
             "before_send": dict(counts(), frames=[]), "after_send": counts()}
    stop, primed, sent = threading.Event(), threading.Event(), threading.Event()
    orig_recv, orig_shutdown, orig_send = bus.recv, bus.shutdown, bus.send

    def reader():
        try:
            while not stop.is_set():
                t0 = time.monotonic()
                m = orig_recv(DRAIN_READ_S)
                if m is None:
                    if time.monotonic() - t0 < DRAIN_READ_S / 2:
                        stop.wait(DRAIN_FAIL_WAIT_S)    # a read that fails at once (device gone): do not spin
                    elif not primed.is_set():
                        stats["primed"] = True
                        primed.set()
                    continue
                kind = "errors" if m.is_error_frame else "rx" if m.is_rx else "echoes"
                stats[kind] += 1
                part = stats["after_send" if sent.is_set() else "before_send"]
                part[kind] += 1
                if not sent.is_set() and len(part["frames"]) < DRAIN_FRAMES_KEPT:
                    part["frames"].append({"kind": {"errors": "error", "rx": "rx", "echoes": "echo"}[kind],
                                           "id": m.arbitration_id, "extended": m.is_extended_id,
                                           "data": bytes(m.data).hex()})
        except Exception as e:
            stats["error"] = f"{type(e).__name__}: {e}"
        finally:
            stats["running"] = False
            primed.set()

    def send(*a, **k):
        sent.set()                                      # before the frame goes: its echo counts after the send
        return orig_send(*a, **k)

    def recv(*a, **k):
        raise BenchLayerError(f"{role}: the drain thread is reading this bus (open_bench drain=True); "
                              f"bus.stop_drain() first")

    def stop_drain():
        t0 = time.monotonic()
        stop.set()
        t.join(5)
        if t.is_alive():
            raise BenchLayerError(f"{role}: the drain thread did not stop within 5 s")
        if stats["stop_ms"] is None:
            stats["stop_ms"] = round((time.monotonic() - t0) * 1000, 3)
        bus.recv = orig_recv
        return {k: (dict(v, frames=list(v["frames"])) if k == "before_send" else dict(v) if isinstance(v, dict) else v)
                for k, v in stats.items()}

    def shutdown():
        try:
            stop_drain()
        finally:
            orig_shutdown()

    t = threading.Thread(target=reader, name=f"bench-drain-{role}", daemon=True)
    bus.bench_drain, bus.stop_drain, bus.recv, bus.shutdown, bus.send = stats, stop_drain, recv, shutdown, send
    t.start()
    primed.wait(DRAIN_PRIME_S)


def _restore_on_shutdown(bus, role, found, now_mode):
    orig = bus.shutdown
    state = {"done": False}

    def shutdown():
        if state["done"]:
            return
        state["done"] = True
        try:
            orig()
        finally:
            _put_back(role, found, now_mode)

    bus.shutdown = shutdown


def gs_mode(bus, start: bool) -> tuple[float, float]:
    """Put an open libusb gs_usb ``bus`` (from :func:`open_bench` or ``bench_roles.open_role``) in START
    (``start=True``: the flags its open started it with, so it acknowledges) or RESET (``start=False``: the
    controller off, silent), by one MODE control transfer. Never ``GsUsb.start()`` or ``reset()``, and no
    BITTIMING: the timing the open set stays.

    Returns ``(t_before, t_after)``: ``perf`` just before and just after the transfer. gs_usb has no mode
    read-back, so these bound when the mode changed. ``bus.bench_gs_mode`` is "start" or "reset": what the last
    transfer that returned sent (the open sets "start"), not a read-back. Nothing here stops a send while the bus
    is in RESET; the caller must not send then.

    Refused with nothing sent (:class:`BenchLayerError`): any bus other than a libusb gs_usb role, a ``start``
    that is not a bool, a bus already shut down, one its open never started, and a device with more than one
    channel. gs_usb 0.3.1 drives channel 0 only (its MODE and BITTIMING transfers send wValue 0, its frames carry
    channel 0), so the transfer sends wValue 0 and a device whose config reports more channels is refused
    (charge-interposer reviewer, 2026-12-02); the config is read once per bus, after the guard. The bench guard
    runs before anything is read from or sent to the device. A ``usb.core.USBError`` raises
    :class:`BenchLayerError`, chained, and ``bench_gs_mode`` keeps its old value."""
    res = getattr(bus, "bench_role", None)
    if res is None or getattr(res, "interface", None) != "gs_usb":
        raise BenchLayerError(f"gs_mode: not a libusb gs_usb bus opened by role "
                              f"({type(bus).__name__}, interface {getattr(res, 'interface', None)}); nothing sent")
    role = res.role.role
    if not isinstance(start, bool):
        raise BenchLayerError(f"gs_mode {role}: start={start!r}; True (START) or False (RESET); nothing sent")
    want = "start" if start else "reset"
    if getattr(bus, "_is_shutdown", False):
        raise BenchLayerError(f"gs_mode {role} {want}: the bus is shut down; nothing sent")
    dev = getattr(bus, "gs_usb", None)
    flags = getattr(dev, "device_flags", None)
    if flags is None:
        raise BenchLayerError(f"gs_mode {role} {want}: the bus has no device_flags (its open never started it); "
                              f"nothing sent")
    guard(f"gs_mode {role} {want}")
    import usb.core
    from gs_usb import gs_usb as G
    icount = getattr(bus, "_bench_gs_icount", None)
    if icount is None:
        try:
            icount = dev.device_info.icount
        except usb.core.USBError as e:
            raise BenchLayerError(f"gs_mode {role} {want}: reading the device config failed: {e}; nothing sent") \
                from e
        bus._bench_gs_icount = icount
    if icount != 0:
        raise BenchLayerError(f"gs_mode {role} {want}: the device has {icount + 1} channels; gs_usb drives channel 0 "
                              f"only, so gs_mode refuses a device with more than one; nothing sent")
    mode = G.DeviceMode(G.GS_CAN_MODE_START, flags) if start else G.DeviceMode(G.GS_CAN_MODE_RESET, 0)
    payload = mode.pack()
    t_before = perf()
    try:
        dev.gs_usb.ctrl_transfer(0x41, G._GS_USB_BREQ_MODE, 0, 0, payload)
    except usb.core.USBError as e:
        raise BenchLayerError(f"gs_mode {role} {want}: the MODE transfer failed: {e}") from e
    t_after = perf()
    bus.bench_gs_mode = want
    return t_before, t_after


def _is_socketcan(bus) -> bool:
    """Whether the bus's error frames are in the Linux layout: a SocketCAN netdev, or canbench's PCAN bus
    (open_role bus_states="report"), whose reports are Linux controller-state and protocol-error frames."""
    if any(c.__name__ == "CanbenchPcanBus" for c in type(bus).__mro__):
        return True
    res = getattr(bus, "bench_role", None)
    if res is not None:
        return res.interface == "socketcan"
    return type(bus).__name__ in ("SocketcanBus", "SocketcanHwBus")


def bus_error_class(bus, can_id: int) -> bool:
    """For an error frame read from ``bus`` with arbitration_id ``can_id``: does it count as a bus error? On
    SocketCAN, and on canbench's PCAN bus (bus_states="report"), only a bus-error class counts; on any other backend
    every error frame does."""
    if not _is_socketcan(bus):
        return True
    return bool(can_id & BUS_ERROR_CLASSES)


def bus_error(bus, msg) -> bool:
    """Whether ``msg``, read from ``bus``, is an error frame that counts as a bus error."""
    return bool(msg.is_error_frame) and bus_error_class(bus, msg.arbitration_id)
