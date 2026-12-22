#!/usr/bin/env python3
"""Presses the password manager's sign-in prompt at a spot the browser extension measured (KDE Plasma on Wayland).

Started by the MCP server (press-prompt.ts) for one click-password-manager-prompt call, never by hand. Python
standard library only. Reads one JSON object per line on stdin and answers each with one on stdout:

  {"op": "prepare", "marker": M}   find the one Firefox window with M in its title, bring it to the front, create
                                   the virtual mouse
  {"op": "move", "from": P, "to": P, "view": V}   pointer to a spot beside the prompt, then onto it (P: CSS pixels
                                   in the page's viewport; V: where that viewport is in the window)
  {"op": "check"}                  same window, still in front, nothing over the spot, pointer still there;
                                   then the pointer leaves and arrives once more, for the extension to see
  {"op": "press"}                  one left click there; only just after a good check, and only once

Any doubt is a refusal, and nothing is pressed. KWin does not tell scripts about popups (menus, permission panels),
so the window checks here are not enough by themselves: after "move" and again after "check" the extension confirms that
Firefox saw the real pointer arrive on exactly that spot of the prompt. The virtual mouse has one button and there
is no keyboard.
"""
import fcntl
import json
import os
import re
import secrets
import signal
import socket
import struct
import sys
import tempfile
import time

LIFETIME_S = 40  # a stuck run ends by itself, taking the virtual mouse with it
SETTLE_S = 1.0  # the compositor needs a moment to pick up a new input device
# "press" must follow the pointer's last arrival within this time. Firefox ignores the buttons of a permission panel
# for its first 0.5 s, so one that opens under the pointer after that arrival cannot be answered by the press.
ARRIVAL_MAX_AGE_S = 0.35


class Refused(Exception):
    """Nothing was pressed; the message says why."""


# ---------- D-Bus: just enough to load a KWin script and get its answer ----------


class Bus:
    def __init__(self):
        addr = os.environ.get("DBUS_SESSION_BUS_ADDRESS") or f"unix:path=/run/user/{os.getuid()}/bus"
        m = re.search(r"unix:(path|abstract)=([^,;]+)", addr)
        if not m:
            raise Refused("no usable D-Bus session bus")
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(m[2] if m[1] == "path" else "\0" + m[2])
        self.sock.sendall(b"\0AUTH EXTERNAL " + str(os.getuid()).encode().hex().encode() + b"\r\n")
        if not self._line().startswith(b"OK"):
            raise Refused("the D-Bus session bus refused the connection")
        self.sock.sendall(b"BEGIN\r\n")
        self.serial = 0
        self.inbox = []
        self.name = self.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "Hello")[0]

    def _line(self):
        out = b""
        while not out.endswith(b"\r\n"):
            c = self.sock.recv(1)
            if not c:
                raise Refused("the D-Bus session bus closed the connection")
            out += c
        return out

    def _exact(self, n):
        out = b""
        while len(out) < n:
            c = self.sock.recv(n - len(out))
            if not c:
                raise Refused("the D-Bus session bus closed the connection")
            out += c
        return out

    @staticmethod
    def _str(buf, s):
        b = s.encode()
        buf += b"\0" * (-len(buf) % 4) + struct.pack("<I", len(b)) + b + b"\0"

    def call(self, dest, path, iface, member, *args):
        """Calls a method that takes only strings; returns its leading string and int32 results."""
        self.serial += 1
        serial = self.serial
        body = bytearray()
        for a in args:
            self._str(body, a)
        fields = bytearray()
        for code, sig, value in ((1, "o", path), (2, "s", iface), (3, "s", member), (6, "s", dest), (8, "g", "s" * len(args))):
            if code == 8 and not args:
                continue
            fields += b"\0" * (-len(fields) % 8) + bytes([code, 1]) + sig.encode() + b"\0"
            if sig == "g":
                fields += bytes([len(value)]) + value.encode() + b"\0"
            else:
                self._str(fields, value)
        head = struct.pack("<cBBBIII", b"l", 1, 0, 1, len(body), serial, len(fields)) + fields
        self.sock.sendall(head + b"\0" * (-len(head) % 8) + body)
        while True:
            msg = self._read()
            if msg["type"] in (2, 3) and msg.get("reply") == serial:
                if msg["type"] == 3:
                    raise Refused(f"{member} failed: {msg.get('error')}")
                return msg["args"]
            self.inbox.append(msg)

    def wait_call(self, member, sender):
        """The string argument of the next method call for us with this member name, from this sender only."""
        while True:
            msg = self.inbox.pop(0) if self.inbox else self._read()
            if msg["type"] == 1 and msg.get("member") == member and msg.get("sender") == sender and msg["args"]:
                return msg["args"][0]

    def _read(self):
        head = self._exact(16)
        e = "<" if head[:1] == b"l" else ">"
        mtype = head[1]
        blen, _, flen = struct.unpack(e + "III", head[4:16])
        if blen > 1 << 20 or flen > 1 << 16:
            raise Refused("an oversized D-Bus message arrived")
        fields = self._exact(flen + (-(16 + flen) % 8))[:flen]
        body = self._exact(blen)
        out = {"type": mtype, "args": []}
        names = {3: "member", 4: "error", 5: "reply", 7: "sender", 8: "sig"}
        i = 0
        while i < flen:
            i += -i % 8
            code, sig = fields[i], chr(fields[i + 2])
            i += 4
            if sig == "g":
                n = fields[i]
                val = fields[i + 1:i + 1 + n].decode()
                i += n + 2
            else:
                i += -i % 4
                n = struct.unpack_from(e + "I", fields, i)[0]
                i += 4
                if sig == "u":
                    val = n
                else:
                    val = fields[i:i + n].decode()
                    i += n + 1
            if code in names:
                out[names[code]] = val
        i = 0
        for t in out.get("sig", ""):
            i += -i % 4
            if t not in "si":
                break
            n = struct.unpack_from(e + ("I" if t == "s" else "i"), body, i)[0]
            i += 4
            if t == "s":
                out["args"].append(body[i:i + n].decode())
                i += n + 1
            else:
                out["args"].append(n)
        return out


# ---------- KWin: which window is where ----------

KWIN_SCRIPT = """
(function () {
  const q = %s;
  const all = workspace.stackingOrder; // bottom to top
  const info = function (w) {
    const b = w.bufferGeometry; // with the invisible shadow border, which is what Firefox measures from
    return { id: String(w.internalId), cls: String(w.resourceClass), title: String(w.caption), buffer: [b.x, b.y, b.width, b.height],
      scale: w.output ? w.output.devicePixelRatio : 0 };
  };
  if (q.activate) {
    for (const w of all) if (String(w.internalId) === q.activate) { w.minimized = false; workspace.activeWindow = w; }
  }
  const out = { windows: [], active: workspace.activeWindow ? String(workspace.activeWindow.internalId) : "" };
  for (const w of all) if (/firefox/i.test(String(w.resourceClass))) out.windows.push(info(w));
  // The topmost window at each spot asked about (panels and notifications count; popups are not listed here).
  out.top = (q.at || []).map(function (p) {
    for (let i = all.length - 1; i >= 0; i--) {
      const w = all[i];
      const g = w.frameGeometry;
      if (w.minimized || w.hidden || w.deleted) continue;
      if (w.desktops && w.desktops.length && w.desktops.indexOf(workspace.currentDesktop) < 0) continue;
      if (p[0] >= g.x && p[0] < g.x + g.width && p[1] >= g.y && p[1] < g.y + g.height) return String(w.internalId);
    }
    return "";
  });
  const v = workspace.virtualScreenGeometry;
  out.screen = [v.x, v.y, v.width, v.height];
  out.cursor = [workspace.cursorPos.x, workspace.cursorPos.y];
  callDBus(q.reply, "/", "local.firefoxclaude", q.member, JSON.stringify(out));
})();
"""


class KWin:
    def __init__(self):
        self.bus = Bus()
        try:
            self.owner = self.bus.call("org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "GetNameOwner", "org.kde.KWin")[0]
        except Refused:
            raise Refused("not supported on this desktop: it needs KDE Plasma (KWin)") from None

    def ask(self, **query):
        member = "R" + secrets.token_hex(8)
        code = KWIN_SCRIPT % json.dumps({**query, "reply": self.bus.name, "member": member})
        fd, path = tempfile.mkstemp(prefix="firefox-claude-", suffix=".js", dir=os.environ.get("XDG_RUNTIME_DIR"))
        try:
            with os.fdopen(fd, "w") as f:
                f.write(code)
            sid = self.bus.call(self.owner, "/Scripting", "org.kde.kwin.Scripting", "loadScript", path, member)[0]
            if sid < 0:
                raise Refused("KWin did not load the window check")
            try:
                self.bus.call(self.owner, f"/Scripting/Script{sid}", "org.kde.kwin.Script", "run")
                return json.loads(self.bus.wait_call(member, self.owner))
            finally:
                self.bus.call(self.owner, "/Scripting", "org.kde.kwin.Scripting", "unloadScript", member)
        except socket.timeout:
            raise Refused("KWin did not answer the window check") from None
        finally:
            os.unlink(path)


# ---------- the virtual mouse ----------


class Mouse:
    """An absolute-position mouse with one button, made with /dev/uinput. It exists for this one call."""

    STEPS = 8  # positions per pixel; "click" uses the spare ones so the kernel never drops its position as unchanged

    def __init__(self, screen):
        self.x0, self.y0, w, h = screen
        try:
            self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        except OSError as e:
            raise Refused(f"not supported here: this account cannot use /dev/uinput ({e.strerror})") from None
        ev_key, ev_abs, btn_left = 1, 3, 0x110
        for request, value in ((0x40045564, ev_key), (0x40045564, ev_abs), (0x40045565, btn_left), (0x40045567, 0), (0x40045567, 1)):
            fcntl.ioctl(self.fd, request, value)
        top = [0] * 64
        top[0], top[1] = round(w * self.STEPS) - 1, round(h * self.STEPS) - 1
        os.write(self.fd, struct.pack("80sHHHHi", b"firefox-claude-press", 3, 0x1209, 0xFC14, 1, 0) + struct.pack("64i", *top) + bytes(3 * 256))
        fcntl.ioctl(self.fd, 0x5501)
        time.sleep(SETTLE_S)

    def _report(self, *events):
        os.write(self.fd, b"".join(struct.pack("llHHi", 0, 0, *e) for e in (*events, (0, 0, 0))))

    def _at(self, x, y, extra=0):
        return (3, 0, int((x - self.x0) * self.STEPS) + extra), (3, 1, int((y - self.y0) * self.STEPS) + extra)

    def move(self, x, y):
        self._report(*self._at(x, y))

    def click(self, x, y):
        # Position and button in one report: a nudge of the real mouse just before cannot shift the click.
        self._report(*self._at(x, y, 1), (1, 0x110, 1))
        time.sleep(0.05)
        self._report((1, 0x110, 0))

    def close(self):
        time.sleep(0.2)
        os.close(self.fd)  # destroys the device


# ---------- one press ----------


class Press:
    def __init__(self, make_mouse=Mouse):
        self.make_mouse = make_mouse
        self.kwin = KWin()
        self.mouse = None
        self.window = None
        self.to = None
        self.arrived = 0.0
        self.done = False

    def prepare(self, marker):
        if not re.fullmatch(r"fc-[0-9a-f]{16}", str(marker)):
            raise Refused("bad marker")
        deadline = time.monotonic() + 3
        activate = None
        while True:
            state = self.kwin.ask(**({"activate": activate} if activate else {}))
            found = [w for w in state["windows"] if marker in w["title"]]
            if len(found) > 1:
                raise Refused("more than one Firefox window carries this call's mark")
            if found and state["active"] == found[0]["id"]:
                break
            if time.monotonic() > deadline:
                raise Refused("KWin did not bring the Firefox window to the front" if found else "KWin shows no Firefox window for this tab")
            activate = found[0]["id"] if found else None
            time.sleep(0.15)
        self.window = found[0]["id"]
        self.screen = state["screen"]
        self.mouse = self.make_mouse(self.screen)

    def _verify(self, *spots):
        """The window is active and topmost at every spot (functions of its geometry). Returns the state and the spots."""
        state = self.kwin.ask(at=list(spots))
        if state["active"] != self.window:
            raise Refused("another window became active")
        if any(t != self.window for t in state["top"]):
            raise Refused("another window covers the prompt")
        if state["screen"] != self.screen:
            raise Refused("the screen layout changed")
        return state

    def _geometry(self, state):
        w = next((w for w in state["windows"] if w["id"] == self.window), None)
        if not w or not w["scale"]:
            raise Refused("the Firefox window is gone")
        return w["buffer"], w["scale"]

    def _pointer_at(self, state, spot):
        return all(abs(a - b) <= 1.5 for a, b in zip(state["cursor"], spot))

    def _arrive(self):
        self.mouse.move(*self.beside)
        time.sleep(0.1)  # Firefox merges moves that come close together
        t = time.monotonic()
        self.mouse.move(*self.to)
        return t

    def move(self, start, to, view):
        self.geometry = self._geometry(self._verify())
        (bx, by, _, _), scale = self.geometry
        # CSS pixels (page zoom included) to KWin's logical pixels.
        k = float(view["dpr"]) / scale
        spot = lambda p: [bx + (float(view["x"]) + float(p[0])) * k, by + (float(view["y"]) + float(p[1])) * k]
        self.beside, self.to = spot(start), spot(to)
        self._verify(self.beside, self.to)
        self._arrive()
        time.sleep(0.1)
        if not self._pointer_at(self._verify(self.to), self.to):
            raise Refused("the pointer did not end up on the prompt")

    def check(self):
        self.arrived = 0.0
        if not self.to:
            raise Refused("nothing to check yet")
        state = self._verify(self.beside, self.to)
        if self._geometry(state) != self.geometry:
            raise Refused("the Firefox window moved")
        if not self._pointer_at(state, self.to):
            raise Refused("the mouse was moved")
        self.arrived = self._arrive()

    def press(self):
        if self.done or time.monotonic() - self.arrived > ARRIVAL_MAX_AGE_S:
            raise Refused("the last check is too old")
        self.done = True
        self.mouse.click(*self.to)

    def close(self):
        if self.mouse:
            self.mouse.close()


def main(make_mouse=Mouse):
    signal.signal(signal.SIGALRM, lambda *_: os._exit(3))  # ends the virtual mouse too
    signal.alarm(LIFETIME_S)
    press = None
    try:
        for line in sys.stdin:
            try:
                msg = json.loads(line)
                op = msg.get("op")
                press = press or Press(make_mouse)
                if op == "prepare":
                    press.prepare(msg["marker"])
                elif op == "move":
                    press.move(msg["from"], msg["to"], msg["view"])
                elif op == "check":
                    press.check()
                elif op == "press":
                    press.press()
                else:
                    raise Refused("unknown step")
                out = {"ok": True}
            except Refused as e:
                out = {"ok": False, "error": str(e)}
            except Exception as e:  # anything unexpected is a refusal too
                out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
            print(json.dumps(out), flush=True)
            if not out["ok"]:
                break
    finally:
        if press:
            press.close()


if __name__ == "__main__":
    main()
