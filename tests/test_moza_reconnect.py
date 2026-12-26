"""The wheelbase coming back after sleep or a USB reset."""
import os
import pty
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "py_modules"))

from pitwall.wheels import moza  # noqa: E402


class TestReconnect(unittest.TestCase):
    def test_dead_connection_is_dropped_not_reused(self):
        master, slave = pty.openpty()
        link = os.path.join(tempfile.mkdtemp(), "usb-Gudsen_MOZA_R3_Base")
        os.symlink(os.ttyname(slave), link)
        base = moza.MozaBase(path_override=link)
        self.assertTrue(base.connected())
        # The base re-enumerates as a new device under the same name.
        m2, s2 = pty.openpty()
        os.remove(link)
        os.symlink(os.ttyname(s2), link)
        self.assertTrue(base.connected())
        self.assertNotEqual(os.fstat(base._fd).st_rdev, os.fstat(slave).st_rdev)
        base.close()
        for fd in (master, slave, m2, s2):
            os.close(fd)

    def test_hangup_reports_failure_quickly(self):
        master, slave = pty.openpty()
        name = os.ttyname(slave)
        base = moza.MozaBase(path_override=name)
        self.assertTrue(base.connected())
        os.close(master)                         # the other end goes away, like a reset base
        t = time.monotonic()
        r = base._transact([b"\x7e\x00"], {(1, 2, (3,))}, timeout=2)
        self.assertLess(time.monotonic() - t, 1.0)   # no waiting out the timeout, no spinning
        self.assertIsNone(r)
        self.assertIsNone(base._fd)                  # reopened next time, not reused
        os.close(slave)


if __name__ == "__main__":
    unittest.main()
