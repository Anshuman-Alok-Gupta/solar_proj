"""Tests for touchd's event parsing, tap rules and coordinate mapping (stdlib only).

Build a host binary first, then run:
    sh kindle/touchd/build.sh host          # Linux/macOS (cc), or MinGW gcc on Windows
    python kindle/touchd/test_touchd.py [path/to/touchd-host]
"""

from __future__ import annotations

import ctypes
import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
BIN = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / ("touchd-host.exe" if os.name == "nt" else "touchd-host")

EV_SYN, EV_KEY, EV_ABS = 0, 1, 3
SYN_REPORT, SYN_MT_REPORT = 0, 2
BTN_TOUCH = 0x14A
ABS_X, ABS_Y = 0, 1
SLOT, MT_X, MT_Y, TRACKING = 0x2F, 0x35, 0x36, 0x39


class Rec:
    """Builds a recording of 32-bit struct input_event (16 bytes each)."""

    def __init__(self) -> None:
        self.data = bytearray()
        self.ms = 1_000_000

    def ev(self, type_: int, code: int, value: int) -> Rec:
        sec, ms = divmod(self.ms, 1000)
        self.data += struct.pack("<IIHHi", sec, ms * 1000, type_, code, value)
        return self

    def syn(self, after_ms: int = 10) -> Rec:
        self.ev(EV_SYN, SYN_REPORT, 0)
        self.ms += after_ms
        return self

    # protocol B ------------------------------------------------------------
    def down(self, x: int, y: int, slot: int = 0, tid: int = 1) -> Rec:
        return self.ev(EV_ABS, SLOT, slot).ev(EV_ABS, TRACKING, tid).ev(EV_ABS, MT_X, x).ev(EV_ABS, MT_Y, y)

    def move(self, x: int, y: int, slot: int = 0) -> Rec:
        return self.ev(EV_ABS, SLOT, slot).ev(EV_ABS, MT_X, x).ev(EV_ABS, MT_Y, y)

    def up(self, slot: int = 0) -> Rec:
        return self.ev(EV_ABS, SLOT, slot).ev(EV_ABS, TRACKING, -1)

    def tap_b(self, x: int, y: int, held_ms: int = 100) -> Rec:
        self.down(x, y).ev(EV_KEY, BTN_TOUCH, 1).syn(held_ms)
        return self.up().ev(EV_KEY, BTN_TOUCH, 0).syn(300)


def run(rec: Rec, *args: str) -> list[str]:
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "events.bin"
        path.write_bytes(bytes(rec.data))
        out = subprocess.run([str(BIN), "-f", str(path), *args], capture_output=True, text=True, timeout=10)
        assert out.returncode == 0, out.stderr
        return out.stdout.split()


def taps(rec: Rec, *args: str) -> list[tuple[int, int]]:
    words = run(rec, *args)
    return [(int(words[i + 1]), int(words[i + 2])) for i in range(0, len(words), 3) if words[i] == "tap"]


class TouchdTest(unittest.TestCase):
    def test_protocol_b_tap(self):
        self.assertEqual(taps(Rec().tap_b(100, 700)), [(100, 700)])
        self.assertEqual(taps(Rec().tap_b(10, 10).tap_b(1000, 1400)), [(10, 10), (1000, 1400)])

    def test_small_jitter_is_still_a_tap_at_the_first_point(self):
        r = Rec().down(500, 500).syn(30).move(512, 520).syn(30).move(520, 525).syn(30).up().syn()
        self.assertEqual(taps(r), [(500, 500)])

    def test_swipe_is_ignored(self):
        r = Rec().down(800, 700).syn(30)
        for x in range(780, 400, -40):
            r.move(x, 700).syn(15)
        r.up().syn()
        self.assertEqual(taps(r), [])
        self.assertEqual(taps(r, "-m", "1000"), [(800, 700)])  # with a huge threshold it counts

    def test_long_press_is_ignored(self):
        self.assertEqual(taps(Rec().tap_b(300, 300, held_ms=1000)), [])
        self.assertEqual(taps(Rec().tap_b(300, 300, held_ms=700)), [(300, 300)])
        self.assertEqual(taps(Rec().tap_b(300, 300, held_ms=1000), "-l", "1500"), [(300, 300)])

    def test_multi_touch_is_ignored(self):
        r = Rec().down(100, 100).syn(40).down(600, 600, slot=1, tid=2).syn(40)
        r.up(slot=1).syn(20).up().syn()
        self.assertEqual(taps(r), [])
        # and the next single tap works again
        self.assertEqual(taps(r.tap_b(50, 60)), [(50, 60)])

    def test_protocol_a(self):
        r = Rec()
        r.ev(EV_ABS, MT_X, 222).ev(EV_ABS, MT_Y, 333).ev(EV_SYN, SYN_MT_REPORT, 0).syn(50)
        r.ev(EV_ABS, MT_X, 224).ev(EV_ABS, MT_Y, 335).ev(EV_SYN, SYN_MT_REPORT, 0).syn(50)
        r.ev(EV_SYN, SYN_MT_REPORT, 0).syn()  # empty frame = lifted
        self.assertEqual(taps(r), [(222, 333)])
        two = Rec()
        two.ev(EV_ABS, MT_X, 10).ev(EV_ABS, MT_Y, 10).ev(EV_SYN, SYN_MT_REPORT, 0)
        two.ev(EV_ABS, MT_X, 900).ev(EV_ABS, MT_Y, 900).ev(EV_SYN, SYN_MT_REPORT, 0).syn(50)
        two.syn()
        self.assertEqual(taps(two), [])

    def test_single_touch_panel(self):
        r = Rec().ev(EV_ABS, ABS_X, 40).ev(EV_ABS, ABS_Y, 1300).ev(EV_KEY, BTN_TOUCH, 1).syn(80)
        r.ev(EV_KEY, BTN_TOUCH, 0).syn()
        self.assertEqual(taps(r), [(40, 1300)])

    def test_scaling_with_the_raw_range(self):
        r = Rec().tap_b(2048, 2048)
        self.assertEqual(taps(r, "-R", "0,4095,0,4095"), [(536, 724)])
        self.assertEqual(taps(Rec().tap_b(4095, 0), "-R", "0,4095,0,4095"), [(1071, 0)])

    def test_rotation_and_mirroring(self):
        rng = ("-R", "0,1000,0,1000")
        r = Rec().tap_b(250, 100)  # u = 0.25, v = 0.10
        self.assertEqual(taps(r, *rng), [(268, 145)])
        self.assertEqual(taps(r, *rng, "-r", "90"), [(964, 362)])  # x = 1 - v, y = u
        self.assertEqual(taps(r, *rng, "-r", "180"), [(803, 1302)])
        self.assertEqual(taps(r, *rng, "-r", "270"), [(107, 1085)])  # x = v, y = 1 - u
        self.assertEqual(taps(r, *rng, "-x"), [(803, 145)])
        self.assertEqual(taps(r, *rng, "-y"), [(268, 1302)])

    def test_finds_the_touchscreen_in_proc(self):
        bits = ctypes.sizeof(ctypes.c_long) * 8
        mt = (1 << SLOT) | (1 << MT_X) | (1 << MT_Y) | (1 << TRACKING) | 0b11
        words = []
        while mt:
            words.append(f"{mt & ((1 << bits) - 1):x}")
            mt >>= bits
        proc = (
            'I: Bus=0000 Vendor=0000 Product=0000 Version=0000\nN: Name="gpio-keys"\n'
            "H: Handlers=kbd event0\nB: EV=3\nB: KEY=100000 0 0 0\n\n"
            'I: Bus=0018 Vendor=0000 Product=0000 Version=0000\nN: Name="touch"\n'
            f"H: Handlers=event1\nB: EV=b\nB: KEY=400 0 0 0\nB: ABS={' '.join(reversed(words))}\n\n"
        )
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "devices"
            p.write_text(proc)
            out = subprocess.run([str(BIN), "-p", str(p)], capture_output=True, text=True, timeout=10)
            # the device itself does not exist here: the error names the one it picked
            self.assertEqual(out.returncode, 1)
            self.assertIn("/dev/input/event1", out.stderr)
            p.write_text(proc.replace("B: ABS=", "B: XYZ="))
            out = subprocess.run([str(BIN), "-p", str(p)], capture_output=True, text=True, timeout=10)
            self.assertIn("no touchscreen found", out.stderr)

    def test_bad_arguments(self):
        out = subprocess.run([str(BIN), "-r", "45", "-f", os.devnull], capture_output=True, text=True, timeout=10)
        self.assertEqual(out.returncode, 2)

    @unittest.skipUnless(hasattr(os, "mkfifo"), "needs a FIFO (POSIX)")
    def test_idle_line_after_the_last_tap(self):
        with tempfile.TemporaryDirectory() as d:
            fifo = Path(d) / "dev"
            os.mkfifo(fifo)
            proc = subprocess.Popen(
                [str(BIN), "-e", str(fifo), "-R", "0,1071,0,1447", "-i", "1", "-n"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            with open(fifo, "wb", buffering=0) as w:
                w.write(bytes(Rec().tap_b(70, 80).data))
                self.assertEqual(proc.stdout.readline().strip(), "tap 70 80")
                t = time.monotonic()
                self.assertEqual(proc.stdout.readline().strip(), "idle")
                self.assertGreater(time.monotonic() - t, 0.5)
            proc.wait(timeout=5)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=1)
