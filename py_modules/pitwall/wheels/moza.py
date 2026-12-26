"""
Minimal MOZA Racing serial protocol driver.

Protocol and command table are taken from Boxflat by Tomasz Pakula
(https://github.com/Lawstorant/boxflat, GPL-3.0), which reverse engineered it.
This module has no third-party dependencies (no pyserial) so it runs on the
Python bundled with Decky Loader.

Frame layout (all values big-endian):

    0x7e | n | group | device | command id bytes... | payload... | checksum

where n = len(command id) + len(payload) and
checksum = (0x0d + sum(all previous bytes)) % 256.

A response mirrors the request with group | 0x80 and the device id's nibbles
swapped (0x13 -> 0x31).
"""

from __future__ import annotations

import glob
import os
import re
import select
import termios
import threading
import time
from dataclasses import dataclass
from typing import Callable

MSG_START = 0x7E
MAGIC = 0x0D

DEV_MAIN = 18
DEV_BASE = 19
DEV_WHEEL = 23   # Boxflat: "this ID can vary but most wheels are available at ID 23 now"

# Wheel rev lights (Boxflat data/serial.yml, "wheel" section)
WHEEL_TELEMETRY_MODE = dict(read=64, write=63, cmd_id=(28, 0), size=1)   # 0 off, 1 telemetry, 2 static
WHEEL_SEND_RPM = dict(write=63, cmd_id=(26, 0))                           # 2 bytes: LED bitmask, little-endian


@dataclass(frozen=True)
class Setting:
    key: str          # name used by the UI and in profiles
    cmd_id: tuple     # command id bytes
    size: int         # payload size in bytes
    to_dev: Callable[[float], int]
    from_dev: Callable[[int], float]
    lo: float
    hi: float
    read_group: int = 40
    write_group: int = 41
    device: int = DEV_BASE
    mirror_ids: tuple = ()  # extra command ids written with the same value


def _clamp(v, lo, hi):
    return max(lo, min(hi, v))


# UI value <-> device value conversions mirror Boxflat's base panel.
SETTINGS: dict[str, Setting] = {s.key: s for s in [
    # Rotation in degrees. Device stores half the lock-to-lock angle.
    # Boxflat writes both "limit" (id 1) and "max-angle" (id 23).
    Setting("rotation", (1,), 2, lambda v: round(v / 2), lambda d: d * 2, 90, 2700,
            mirror_ids=((23,),)),
    Setting("ffb_strength", (2,), 2, lambda v: round(v * 10), lambda d: round(d / 10), 0, 100),
    Setting("torque", (18,), 2, lambda v: round(v), lambda d: d, 50, 100),
    Setting("speed", (10,), 2, lambda v: round(v * 10), lambda d: round(d / 10), 0, 200),
    Setting("damper", (7,), 2, lambda v: round(v * 10), lambda d: round(d / 10), 0, 100),
    Setting("friction", (8,), 2, lambda v: round(v * 10), lambda d: round(d / 10), 0, 100),
    # Pit House "Natural Inertia", 100-500 %
    Setting("inertia", (4,), 2, lambda v: round(v * 10), lambda d: round(d / 10), 100, 500),
    Setting("spring", (9,), 2, lambda v: round(v * 10), lambda d: round(d / 10), 0, 100),
    # Pit House "Speed-dependent Damping" (%) and the speed it starts at (km/h); raw values
    Setting("speed_damping", (25,), 2, lambda v: round(v), lambda d: d, 0, 100),
    Setting("speed_damping_point", (26,), 2, lambda v: round(v), lambda d: d, 0, 400),
    # Boxflat: device = ui * 4 + 10
    Setting("road_sensitivity", (12,), 2, lambda v: round(v * 4 + 10),
            lambda d: _clamp(round((d - 10) / 4), 0, 10), 0, 10),
    # Device command is "ffb-disable": 1 = disabled. UI uses enabled = 1.
    Setting("ffb_enabled", (254,), 2, lambda v: 0 if v else 1, lambda d: 0 if d else 1, 0, 1),
]}

# FFB on/off is deliberately not stored in profiles, so a profile saved with
# FFB off can never silently disable it at game launch.
PROFILE_KEYS = [k for k in SETTINGS if k != "ffb_enabled"]

CALIBRATE = dict(group=42, cmd_id=(1,), size=2)

BASE_NAME_RE = re.compile(r"gudsen.*(r[0-9]{1,2}).*(base|racing_wheel)", re.I)


def checksum(data: bytes) -> int:
    return (MAGIC + sum(data)) % 256


def build_frame(group: int, device: int, cmd_id: tuple, payload: bytes) -> bytes:
    body = bytes([MSG_START, len(cmd_id) + len(payload), group, device, *cmd_id]) + payload
    return body + bytes([checksum(body)])


def swap_nibbles(b: int) -> int:
    return ((b & 0x0F) << 4) | ((b & 0xF0) >> 4)


def parse_frames(buf: bytearray) -> list[tuple[int, int, bytes]]:
    """Consume complete frames from buf. Returns (request_group, device, data)
    with the response bit cleared and the device id un-swapped."""
    out = []
    while True:
        start = buf.find(bytes([MSG_START]))
        if start < 0:
            buf.clear()
            return out
        if start:
            del buf[:start]
        if len(buf) < 2:
            return out
        n = buf[1]
        if not 1 <= n <= 64:
            del buf[:1]
            continue
        total = n + 5
        if len(buf) < total:
            return out
        frame = bytes(buf[:total])
        del buf[:total]
        group = frame[2] & 0x7F
        device = swap_nibbles(frame[3])
        out.append((group, device, frame[4:4 + n]))


def find_base() -> str | None:
    """Locate the wheelbase's serial node."""
    by_id = sorted(glob.glob("/dev/serial/by-id/*"))
    for p in by_id:
        if BASE_NAME_RE.search(os.path.basename(p)):
            return p
    # Fallback: any ttyACM whose USB vendor is 346e (Gudsen/MOZA).
    for tty in sorted(glob.glob("/sys/class/tty/ttyACM*")):
        dev = os.path.realpath(os.path.join(tty, "device"))
        for _ in range(4):
            vid = os.path.join(dev, "idVendor")
            if os.path.exists(vid):
                try:
                    with open(vid) as f:
                        if f.read().strip().lower() == "346e":
                            return "/dev/" + os.path.basename(tty)
                except OSError:
                    pass
                break
            dev = os.path.dirname(dev)
    return None


MOZA_VID = "346e"
# Xbox controllers (GIP) use vendor class 0xff, subclass 0x47, protocol 0xd0.
GIP_IFACE = ("ff", "47", "d0")
SWITCH_TO_PC = ("Switch it to PC mode: hold S1 and S2 on the wheel together for about 5 seconds until the base "
                "restarts. In PC mode the wheel's rev lights breathe red, yellow and green; in Xbox mode they run "
                "from the sides to the centre. The R3 comes in Xbox mode.")


def probe(sys_usb: str = "/sys/bus/usb/devices", sys_tty: str = "/sys/class/tty") -> dict:
    """Why a MOZA base can or can't be used, for a helpful message.

    Returns {"state": ..., "detail": ..., "devices": [...]}, state being one of
    ok, none (no MOZA USB device), xbox (connected in Xbox mode), no_serial
    (connected but no settings port).
    """
    devs = []
    for d in sorted(glob.glob(os.path.join(sys_usb, "*"))):
        try:
            with open(os.path.join(d, "idVendor")) as f:
                if f.read().strip().lower() != MOZA_VID:
                    continue
            with open(os.path.join(d, "idProduct")) as f:
                pid = f.read().strip().lower()
        except OSError:
            continue
        name = ""
        try:
            with open(os.path.join(d, "product")) as f:
                name = f.read().strip()
        except OSError:
            pass
        ifaces = []
        for i in glob.glob(d + ":*"):
            try:
                ifaces.append(tuple(open(os.path.join(i, k)).read().strip().lower()
                                    for k in ("bInterfaceClass", "bInterfaceSubClass", "bInterfaceProtocol")))
            except OSError:
                pass
        tty = any(os.path.realpath(os.path.join(t, "device")).startswith(os.path.realpath(d) + ":")
                  for t in glob.glob(os.path.join(sys_tty, "ttyACM*")))
        devs.append({"usb": os.path.basename(d), "pid": pid, "name": name, "serial": tty,
                     "xbox": GIP_IFACE in ifaces, "is_base": bool(re.search(r"\br[0-9]{1,2}\b|base|racing wheel", name, re.I))})
    bases = [x for x in devs if x["is_base"]] or devs
    if any(x["serial"] for x in bases):
        return {"state": "ok", "detail": "", "devices": devs}
    if not devs:
        return {"state": "none", "devices": devs,
                "detail": "No MOZA device on USB. Check the base is switched on (power adapter plugged in, power "
                          "button on the back pressed) and the USB cable goes to the Steam Machine; try another port."}
    if any(x["xbox"] for x in bases):
        return {"state": "xbox", "devices": devs,
                "detail": "Your MOZA base is connected in Xbox mode, which hides the settings port Pitwall uses "
                          "(and some buttons). " + SWITCH_TO_PC}
    return {"state": "no_serial", "devices": devs,
            "detail": "Your MOZA base is on USB but its settings port isn't showing up. If it's an R3, it may be in "
                      "Xbox mode: " + SWITCH_TO_PC + " Otherwise unplug it, wait a few seconds and plug it back in."}


def base_model(path: str | None) -> str | None:
    """'R3' etc. from the serial node name (e.g. usb-Gudsen_MOZA_R3_Base_...)."""
    if not path:
        return None
    name = os.path.basename(os.path.realpath(path)) if path.startswith("/dev/ttyACM") else os.path.basename(path)
    if name.startswith("ttyACM"):
        # Found through the vendor-id fallback: read the USB product string instead.
        dev = os.path.realpath(os.path.join("/sys/class/tty", name, "device"))
        for _ in range(4):
            prod = os.path.join(dev, "product")
            if os.path.exists(prod):
                try:
                    with open(prod) as f:
                        name = f.read().strip()
                except OSError:
                    pass
                break
            dev = os.path.dirname(dev)
    m = re.search(r"(?<![a-z0-9])(r[0-9]{1,2})(?![0-9])", name, re.I)
    return m.group(1).upper() if m else None


class MozaBase:
    def __init__(self, logger=None, path_override: str | None = None):
        self._fd: int | None = None
        self._path: str | None = None
        self._lock = threading.Lock()
        self._log = logger
        self._override = path_override
        self.last_error: str | None = None

    # ---- connection -------------------------------------------------------
    @property
    def path(self):
        return self._path

    def _info(self, msg):
        if self._log:
            self._log.info(msg)

    def close(self):
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
        self._fd = None
        self._path = None

    def _still_same_device(self) -> bool:
        """After sleep or a USB reset the base comes back as a new device, often
        under the same name, and the old connection is dead. Compare the open
        connection with what the name points at now."""
        try:
            return os.fstat(self._fd).st_rdev == os.stat(self._path).st_rdev
        except (OSError, TypeError):
            return False

    def _hung_up(self):
        self.last_error = "The wheelbase reconnected (sleep or USB reset); reopening"
        self.close()

    def _ensure_open(self) -> bool:
        if self._fd is not None:
            if self._path and os.path.exists(self._path) and self._still_same_device():
                return True
            self.close()
        path = self._override or find_base()
        if not path:
            self.last_error = "No MOZA wheelbase found"
            return False
        try:
            fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
            attrs = termios.tcgetattr(fd)
            # raw mode: cfmakeraw equivalent
            attrs[0] &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
                          | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON)
            attrs[1] &= ~termios.OPOST
            attrs[2] &= ~(termios.CSIZE | termios.PARENB)
            attrs[2] |= termios.CS8 | termios.CREAD | termios.CLOCAL
            attrs[3] &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
            attrs[4] = attrs[5] = termios.B115200
            termios.tcsetattr(fd, termios.TCSANOW, attrs)
            termios.tcflush(fd, termios.TCIOFLUSH)
        except OSError as e:
            self.last_error = f"Cannot open {path}: {e.strerror}"
            return False
        except termios.error:
            pass  # not a real tty (e.g. some test setups); carry on
        self._fd, self._path = fd, path
        self.last_error = None
        self._info(f"Opened wheelbase at {path}")
        return True

    def connected(self) -> bool:
        with self._lock:
            return self._ensure_open()

    # ---- I/O --------------------------------------------------------------
    def _transact(self, frames: list[bytes], expect: set, timeout=0.6):
        """Write frames, then collect responses until every key in expect
        (group, device, cmd_id) is seen or timeout. Returns {key: payload}."""
        if not self._ensure_open():
            return None
        fd = self._fd
        try:
            for f in frames:
                os.write(fd, f)
                time.sleep(0.003)  # gentle pacing, as Boxflat writes one at a time
            buf = bytearray()
            got: dict = {}
            deadline = time.monotonic() + timeout
            while expect - got.keys():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                r, _, _ = select.select([fd], [], [], left)
                if not r:
                    break
                chunk = os.read(fd, 512)
                if not chunk:
                    # A tty that reads as empty while "ready" has hung up: the
                    # base was reset. Reopen next time instead of reusing it.
                    self._hung_up()
                    return None
                buf.extend(chunk)
                for group, device, data in parse_frames(buf):
                    for key in expect:
                        g, d, cid = key
                        if g == group and d == device and tuple(data[:len(cid)]) == cid:
                            got[key] = data[len(cid):]
            return got
        except OSError as e:
            self.last_error = f"Serial error: {e.strerror}"
            self.close()
            return None

    def read_all(self) -> dict | None:
        with self._lock:
            frames, expect, keymap = [], set(), {}
            for s in SETTINGS.values():
                frames.append(build_frame(s.read_group, s.device, s.cmd_id, (1).to_bytes(s.size, "big")))
                k = (s.read_group, s.device, s.cmd_id)
                expect.add(k)
                keymap[k] = s
            got = self._transact(frames, expect)
            if got is None:
                return None
            out = {}
            for k, payload in got.items():
                s = keymap[k]
                if len(payload) >= s.size:
                    out[s.key] = s.from_dev(int.from_bytes(payload[:s.size], "big"))
            return out

    def write(self, values: dict) -> bool:
        frames, expect = [], set()
        for key, v in values.items():
            s = SETTINGS.get(key)
            if s is None or v is None:
                continue
            dev = int(s.to_dev(_clamp(float(v), s.lo, s.hi)))
            dev = _clamp(dev, 0, (1 << (8 * s.size)) - 1)
            payload = dev.to_bytes(s.size, "big")
            for cid in (s.cmd_id, *s.mirror_ids):
                frames.append(build_frame(s.write_group, s.device, cid, payload))
                expect.add((s.write_group, s.device, cid))
        if not frames:
            return True
        with self._lock:
            got = self._transact(frames, expect, timeout=0.4)
        return got is not None

    # ---- rev lights -------------------------------------------------------
    def _fire(self, frames: list[bytes]) -> bool:
        """Write without waiting for replies (used ~30x a second for LEDs).
        Pending replies are drained so the input buffer never fills."""
        with self._lock:
            if not self._ensure_open():
                return False
            try:
                while select.select([self._fd], [], [], 0)[0]:
                    if not os.read(self._fd, 4096):
                        self._hung_up()          # reset base: report failure so callers re-engage
                        return False
                for f in frames:
                    os.write(self._fd, f)
                return True
            except OSError as e:
                self.last_error = f"Serial error: {e.strerror}"
                self.close()
                return False

    def set_led_telemetry_mode(self, on: bool) -> bool:
        """Switch the wheel's rev lights to telemetry mode (Pitwall drives
        them) or back to the mode they were in before."""
        m = WHEEL_TELEMETRY_MODE
        if on:
            with self._lock:
                got = self._transact([build_frame(m["read"], DEV_WHEEL, m["cmd_id"], b"\x01")],
                                     {(m["read"], DEV_WHEEL, m["cmd_id"])}, timeout=0.4)
            prev = got.get((m["read"], DEV_WHEEL, m["cmd_id"])) if got else None
            self._led_prev_mode = prev[0] if prev else None
            value = 1
        else:
            value = getattr(self, "_led_prev_mode", None)
            if value is None or value == 1:
                value = 1   # unknown previous mode: leave telemetry mode on (the wheel's default)
        return self._fire([build_frame(m["write"], DEV_WHEEL, m["cmd_id"], bytes([value]))])

    def send_rpm_leds(self, mask: int) -> bool:
        mask &= 0x3FF
        return self._fire([build_frame(WHEEL_SEND_RPM["write"], DEV_WHEEL, WHEEL_SEND_RPM["cmd_id"],
                                       bytes([mask & 0xFF, mask >> 8]))])

    def calibrate_center(self) -> bool:
        c = CALIBRATE
        with self._lock:
            got = self._transact([build_frame(c["group"], DEV_BASE, c["cmd_id"], (1).to_bytes(c["size"], "big"))],
                                 {(c["group"], DEV_BASE, c["cmd_id"])}, timeout=0.4)
        return got is not None
