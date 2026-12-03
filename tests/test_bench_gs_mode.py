"""canbench.bench_layer.gs_mode: START or RESET on an open libusb gs_usb bus by one MODE control transfer.

Synthetic: a fake bus around a fake gs_usb device that records every control transfer, USB reset, device-config
read and ``GsUsb.start()`` call, with a fake clock. The open's "start" mark is checked through open_bench on
test_bench_layer's fake canctl. No adapter is opened. Plan: reverse-it ``tools/plans/bench-gs-mode.md``.
Run standalone:
    python tests/test_bench_gs_mode.py              # the checks
    python tests/test_bench_gs_mode.py --can-fail   # the checks on the real modules (control), then on each mutant:
                                                    # every mutant must make a check fail
"""
import importlib.util
import struct
import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

import usb.core  # noqa: E402

from canbench import bench_layer as L  # noqa: E402
from canbench import bench_roles as R  # noqa: E402
import test_bench_layer as T  # noqa: E402

# gs_usb's wire values, written out so a mutant that swaps a constant cannot hide behind the library's names
REQ_OUT = 0x41
BREQ_MODE = 2
MODE_RESET, MODE_START = 0, 1
FLAGS = 0x11                     # LISTEN_ONLY | HW_TIMESTAMP: a value that is neither 0 nor the library default


class FakeUsb:
    def __init__(self, ev):
        self.ev = ev
        self.fail = None

    def ctrl_transfer(self, req_type, req, value, index, data=None):
        self.ev.append(("xfer", req_type, req, value, index, bytes(data) if data is not None else None))
        if self.fail:
            raise self.fail

    def reset(self):
        self.ev.append(("usb_reset",))


class FakeGs:
    def __init__(self, ev, icount=0, flags=FLAGS):
        self.ev = ev
        self.gs_usb = FakeUsb(ev)
        self.device_flags = flags
        self.icount = icount
        self.info_fail = None

    @property
    def device_info(self):
        self.ev.append(("info",))
        if self.info_fail:
            raise self.info_fail
        return SimpleNamespace(icount=self.icount)

    def start(self, flags=None):
        self.ev.append(("GsUsb.start", flags))


class FakeBus:
    def __init__(self, ev, interface="gs_usb", **gs):
        self.bench_role = SimpleNamespace(interface=interface, role=SimpleNamespace(role="canmain"))
        self.gs_usb = FakeGs(ev, **gs)
        self._is_shutdown = False
        self.bench_gs_mode = "start"


class Env:
    """A fake clock and guard, both logging into the same event list as the device."""

    def __init__(self, guard=True):
        self.ev = []
        self.t = 100.0
        self.guard = guard

    def __enter__(self):
        def perf():
            self.t += 1.0
            self.ev.append(("perf", self.t))
            return self.t
        self.saved_perf = L.perf
        L.perf = perf
        g = self.guard
        if g is True:
            g = lambda: self.ev.append(("guard",))  # noqa: E731
        self.saved_guard = L.set_guard(g)
        return self

    def __exit__(self, *a):
        L.perf = self.saved_perf
        L.set_guard(self.saved_guard)

    def bus(self, **kw):
        return FakeBus(self.ev, **kw)

    def kinds(self):
        return [e[0] for e in self.ev]

    def xfers(self):
        return [e[1:] for e in self.ev if e[0] == "xfer"]


def mode_payload(mode, flags):
    return struct.pack("<II", mode, flags)


def refused(fn, *words, cls=None):
    cls = cls or L.BenchLayerError
    try:
        fn()
    except cls as e:
        for w in words:
            assert w in str(e), (w, str(e))
        return e
    raise AssertionError("not refused")


# ------------------------------------------------------------------ checks

def test_start_sends_the_opens_flags_and_reset_sends_zero():
    with Env() as env:
        bus = env.bus()
        L.gs_mode(bus, False)
        L.gs_mode(bus, True)
        assert env.xfers() == [(REQ_OUT, BREQ_MODE, 0, 0, mode_payload(MODE_RESET, 0)),
                               (REQ_OUT, BREQ_MODE, 0, 0, mode_payload(MODE_START, FLAGS))], env.xfers()


def test_no_usb_reset_no_gsusb_start_no_bittiming():
    with Env() as env:
        bus = env.bus()
        L.gs_mode(bus, True)
        L.gs_mode(bus, False)
        L.gs_mode(bus, True)
        assert "usb_reset" not in env.kinds() and "GsUsb.start" not in env.kinds(), env.ev
        assert [x[1] for x in env.xfers()] == [BREQ_MODE] * 3, env.xfers()


def test_refusals_send_nothing():
    cases = [
        ("socketcan", lambda env: env.bus(interface="socketcan"), True, ["not a libusb gs_usb bus"]),
        ("pcan", lambda env: env.bus(interface="pcan"), True, ["interface pcan"]),
        ("kvaser", lambda env: env.bus(interface="kvaser"), True, ["interface kvaser"]),
        ("no bench_role", lambda env: SimpleNamespace(gs_usb=FakeGs(env.ev)), True, ["not a libusb gs_usb bus"]),
        ("shut down", lambda env: _shut(env.bus()), False, ["shut down"]),
        ("never started", lambda env: env.bus(flags=None), False, ["device_flags"]),
        ("start as text", lambda env: env.bus(), "reset", ["True (START) or False (RESET)"]),
        ("start as int", lambda env: env.bus(), 1, ["True (START) or False (RESET)"]),
    ]
    for name, make, start, words in cases:
        with Env() as env:
            bus = make(env)
            refused(lambda: L.gs_mode(bus, start), "nothing sent", *words)
            assert env.ev == [], (name, env.ev)


def _shut(bus):
    bus._is_shutdown = True
    return bus


def test_the_guard_runs_first():
    with Env() as env:
        L.gs_mode(env.bus(), True)
        assert env.kinds() == ["guard", "info", "perf", "xfer", "perf"], env.kinds()
    with Env(guard=None) as env:
        refused(lambda: L.gs_mode(env.bus(), True), cls=L.NoGuard)
        assert env.ev == [], env.ev

    def no():
        raise RuntimeError("bench not held")
    with Env(guard=no) as env:
        refused(lambda: L.gs_mode(env.bus(), False), "bench not held", cls=RuntimeError)
        assert env.ev == [], env.ev


def test_the_times_bracket_the_transfer():
    with Env() as env:
        t = L.gs_mode(env.bus(), False)
        perfs = [e[1] for e in env.ev if e[0] == "perf"]
        assert env.kinds()[-3:] == ["perf", "xfer", "perf"], env.kinds()
        assert t == (perfs[0], perfs[1]) and t[0] < t[1], (t, perfs)


def test_a_usb_error_is_a_bench_layer_error_and_keeps_the_mode():
    with Env() as env:
        bus = env.bus()
        bus.gs_usb.gs_usb.fail = usb.core.USBError("Entity not found", errno=19)
        e = refused(lambda: L.gs_mode(bus, False), "canmain reset", "MODE transfer failed")
        assert isinstance(e.__cause__, usb.core.USBError), repr(e.__cause__)
        assert bus.bench_gs_mode == "start", bus.bench_gs_mode
    with Env() as env:
        bus = env.bus()
        bus.gs_usb.info_fail = usb.core.USBError("Pipe error", errno=32)
        e = refused(lambda: L.gs_mode(bus, False), "device config", "nothing sent")
        assert isinstance(e.__cause__, usb.core.USBError), repr(e.__cause__)
        assert env.xfers() == [] and bus.bench_gs_mode == "start", (env.ev, bus.bench_gs_mode)


def test_bench_gs_mode_follows_each_transfer_and_the_open_sets_start():
    with Env() as env:
        bus = env.bus()
        L.gs_mode(bus, False)
        assert bus.bench_gs_mode == "reset", bus.bench_gs_mode
        L.gs_mode(bus, True)
        assert bus.bench_gs_mode == "start", bus.bench_gs_mode

    def body(b):
        bus = L.open_bench("canchg", 500000)
        try:
            assert bus.bench_role.interface == "gs_usb", bus.bench_role
            assert bus.bench_gs_mode == "start", getattr(bus, "bench_gs_mode", None)
        finally:
            bus.shutdown()
    T.bench(body)


def test_one_channel_only_and_the_config_read_once():
    with Env() as env:
        bus = env.bus()
        for start in (False, True, False):
            L.gs_mode(bus, start)
        assert env.kinds().count("info") == 1, env.kinds()
        assert all(x[2] == 0 for x in env.xfers()), env.xfers()
    with Env() as env:
        bus = env.bus(icount=1)
        refused(lambda: L.gs_mode(bus, True), "2 channels", "nothing sent")
        assert env.xfers() == [], env.ev


# ------------------------------------------------------------------ runner and can-fail

XFER = "        dev.gs_usb.ctrl_transfer(0x41, G._GS_USB_BREQ_MODE, 0, 0, payload)\n"
MUTANTS = [
    ("bench_layer", [('if res is None or getattr(res, "interface", None) != "gs_usb":', "if res is None:")]),
    ("bench_layer", [("    if not isinstance(start, bool):\n", "    if False:\n")]),
    ("bench_layer", [('    want = "start" if start else "reset"\n', '    want = "start"\n')]),
    ("bench_layer", [('    if getattr(bus, "_is_shutdown", False):\n', "    if False:\n")]),
    ("bench_layer", [("    if flags is None:\n        raise BenchLayerError(f\"gs_mode",
                      "    if False:\n        raise BenchLayerError(f\"gs_mode")]),
    ("bench_layer", [('    guard(f"gs_mode {role} {want}")\n', "    pass\n")]),
    ("bench_layer", [('    guard(f"gs_mode {role} {want}")\n', ""),
                     ("    t_before = perf()\n", '    guard(f"gs_mode {role} {want}")\n    t_before = perf()\n')]),
    ("bench_layer", [("    if icount is None:\n        try:\n", "    if True:\n        try:\n")]),
    ("bench_layer", [("        bus._bench_gs_icount = icount\n", "        pass\n")]),
    ("bench_layer", [("    if icount != 0:\n", "    if False:\n")]),
    ("bench_layer", [("    if icount != 0:\n", "    if icount > 1:\n")]),
    ("bench_layer", [(XFER, XFER.replace("_MODE, 0, 0,", "_MODE, 1, 0,"))]),
    ("bench_layer", [("G.DeviceMode(G.GS_CAN_MODE_START, flags)", "G.DeviceMode(G.GS_CAN_MODE_START, 0)")]),
    ("bench_layer", [("G.DeviceMode(G.GS_CAN_MODE_RESET, 0)", "G.DeviceMode(G.GS_CAN_MODE_RESET, flags)")]),
    ("bench_layer", [("flags) if start else G.DeviceMode", "flags) if not start else G.DeviceMode")]),
    ("bench_layer", [(XFER, "        dev.start(flags) if start else " + XFER.lstrip())]),
    ("bench_layer", [(XFER, "        dev.gs_usb.reset()\n" + XFER)]),
    ("bench_layer", [("    t_before = perf()\n    try:\n" + XFER, "    try:\n" + XFER + "        t_before = perf()\n")]),
    ("bench_layer", [("    return t_before, t_after\n", "    return t_after, t_before\n")]),
    ("bench_layer", [("    bus.bench_gs_mode = want\n", "")]),
    ("bench_layer", [("    bus.bench_gs_mode = want\n", ""),
                     ("    t_before = perf()\n", "    bus.bench_gs_mode = want\n    t_before = perf()\n")]),
    ("bench_layer", [("    except usb.core.USBError as e:\n        raise BenchLayerError(f\"gs_mode {role} {want}: the MODE",
                      "    except ImportError as e:\n        raise BenchLayerError(f\"gs_mode {role} {want}: the MODE")]),
    ("bench_layer", [("the MODE transfer failed: {e}\") from e\n", "the MODE transfer failed: {e}\")\n")]),
    ("bench_layer", [("        except usb.core.USBError as e:\n            raise BenchLayerError(f\"gs_mode {role} {want}: reading",
                      "        except ImportError as e:\n            raise BenchLayerError(f\"gs_mode {role} {want}: reading")]),
    ("bench_roles", [('        bus.bench_gs_mode = "start"', "        pass")]),
]


def run_all(verbose=True):
    failed = []
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                if verbose:
                    print(f"PASS {name}")
            except Exception as e:
                failed.append(name)
                if verbose:
                    print(f"FAIL {name}: {type(e).__name__}: {e}")
    return failed


def _load_mutant(modname, reps):
    src = (ROOT / "canbench" / f"{modname}.py").read_text()
    for old, new in reps:
        assert src.count(old) == 1, f"mutant anchor not unique in {modname}: {old!r} ({src.count(old)})"
        src = src.replace(old, new)
    spec = importlib.util.spec_from_loader(f"canbench.{modname}", loader=None)
    mod = importlib.util.module_from_spec(spec)
    exec(compile(src, f"<mutant {modname}>", "exec"), mod.__dict__)
    return mod


def can_fail():
    global L
    real_l, real_r = L, R
    control = run_all(verbose=False)
    print(f"control: {'PASS' if not control else 'FAIL ' + ', '.join(control)}")
    if control:
        return 1
    survived = 0
    for i, (modname, reps) in enumerate(MUTANTS, 1):
        mod = _load_mutant(modname, reps)
        if modname == "bench_layer":
            L = T.L = mod
        else:                                   # bench_roles: what bench_layer opens through
            real_l.bench_roles = mod
        try:
            failed = run_all(verbose=False)
        finally:
            L = T.L = real_l
            real_l.bench_roles = real_r
        print(f"mutant {i:2d} {modname}: {'caught by ' + failed[0] if failed else 'SURVIVED'}  "
              f"({reps[0][0].strip()[:60]!r})")
        survived += not failed
    print(f"{len(MUTANTS)} mutants, {survived} survived")
    return 1 if survived else 0


if __name__ == "__main__":
    if "--can-fail" in sys.argv:
        sys.exit(can_fail())
    sys.exit(1 if run_all() else 0)
