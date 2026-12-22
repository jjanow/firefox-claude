#!/usr/bin/env python3
"""mcp-server/press-prompt.py with its virtual mouse swapped for KWin's fake-input protocol, for press_kwin.py: input
goes only to the nested KWin whose socket is in the test's private runtime directory, never to the real desktop."""
import importlib.util
import os
import socket
import struct
import time

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("press_prompt", os.path.join(HERE, "..", "mcp-server", "press-prompt.py"))
press_prompt = importlib.util.module_from_spec(spec)
spec.loader.exec_module(press_prompt)


class FakeInput:
    """Just enough of a Wayland client to move the nested KWin's pointer and click."""

    def __init__(self, screen):
        run = os.environ["XDG_RUNTIME_DIR"]
        assert "firefox-claude-e2e-" in run, "only for press_kwin.py"
        self.s = socket.socket(socket.AF_UNIX)
        self.s.connect(os.path.join(run, os.environ["PRESS_KWIN_DISPLAY"]))
        self._send(1, 1, struct.pack("<I", 2))  # wl_display.get_registry -> 2
        self._send(1, 0, struct.pack("<I", 3))  # wl_display.sync -> 3
        name = None
        while True:
            obj, op, body = self._read()
            if obj == 3: break
            if obj == 2 and op == 0:
                n, ln = struct.unpack_from("<II", body)
                if body[8:8 + ln - 1] == b"org_kde_kwin_fake_input": name = n
        assert name is not None, "this KWin offers no fake input"
        self._send(2, 0, struct.pack("<I", name) + self._str("org_kde_kwin_fake_input") + struct.pack("<II", 4, 4))
        self._send(4, 0, self._str("test") + self._str("test"))

    @staticmethod
    def _str(s):
        b = s.encode() + b"\0"
        return struct.pack("<I", len(b)) + b + b"\0" * (-len(b) % 4)

    def _send(self, obj, op, body=b""):
        self.s.sendall(struct.pack("<II", obj, (8 + len(body)) << 16 | op) + body)

    def _exact(self, n):
        out = b""
        while len(out) < n: out += self.s.recv(n - len(out)) or exit("KWin closed the connection")
        return out

    def _read(self):
        obj, x = struct.unpack("<II", self._exact(8))
        return obj, x & 0xFFFF, self._exact((x >> 16) - 8)

    def move(self, x, y):
        self._send(4, 9, struct.pack("<ii", int(x * 256), int(y * 256)))

    def click(self, x, y):
        self.move(x, y)
        self._send(4, 2, struct.pack("<II", 0x110, 1)); time.sleep(0.05)
        self._send(4, 2, struct.pack("<II", 0x110, 0))

    def close(self):
        time.sleep(0.1)
        self.s.close()


class Press(press_prompt.Press):
    def check(self):
        """Lets the test do something between the first arrival and the check: it makes this file and removes it when done."""
        hold = os.path.join(os.environ["XDG_RUNTIME_DIR"], "hold")
        if os.path.exists(hold):
            os.rename(hold, hold + "ing")
            while os.path.exists(hold + "ing"): time.sleep(0.02)
        super().check()


if __name__ == "__main__":
    press_prompt.Press = Press
    press_prompt.main(FakeInput)
