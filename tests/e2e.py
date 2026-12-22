#!/usr/bin/env python3
"""End-to-end test: headless Firefox (temp profile) + temporary add-on + real MCP server."""
import getpass, json, os, pathlib, re, shutil, tempfile, socket, subprocess, sys, time, threading, http.server, functools

HERE = os.path.dirname(os.path.abspath(__file__))
S = tempfile.mkdtemp(prefix="firefox-claude-e2e-")
# Profile and logs live in S for the run only. On this machine scratch-mk/scratch-rm (the delete guard's
# sanctioned tools) mark the folder and remove it at the end; elsewhere it is left and its path printed.
SCRATCH_LABEL = "firefox-claude-e2e"
SCRATCH_TOOLS = all(shutil.which(t) for t in ("scratch-mk", "scratch-rm"))
if SCRATCH_TOOLS:
    SCRATCH_TOOLS = subprocess.run(["scratch-mk", S, SCRATCH_LABEL], capture_output=True).returncode == 0
REPO = os.path.dirname(HERE)
# Runs side by side need different E2E_LANE numbers (0-9): each gets its own ports and socket.
LANE = int(os.environ.get("E2E_LANE", "0"))
# E2E_PART=pdf runs the PDF steps, =pages the basics and frames, =dialogs the dialogs, =tools uploads,
# prompt and reload: four lanes side by side cover the whole test.
PART = os.environ.get("E2E_PART", "all")
assert PART in ("all", "pdf", "pages", "dialogs", "tools"), "E2E_PART is all, pdf, pages, dialogs or tools"
class PartDone(Exception): pass
# DEFAULT_SOCKET=1 exercises the real, environment-independent socket path (do not run while your own
# Firefox has the extension loaded: the test browser would then refuse to take over).
USE_DEFAULT = os.environ.get("DEFAULT_SOCKET") == "1"
WINDOWS = sys.platform == "win32"
if WINDOWS:
    SOCK = r"\\.\pipe\firefox-claude-" + (re.sub(r"[^A-Za-z0-9_.-]", "_", getpass.getuser()) if USE_DEFAULT else f"e2e{LANE or ''}")
else:
    SOCK = f"/run/user/{os.getuid()}/firefox-claude/browser.sock" if USE_DEFAULT else os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), f"firefox-claude-e2e{LANE or ''}", "test.sock")
ADDON_DIR = os.path.join(REPO, "firefox-extension")
FIREFOX = shutil.which("firefox") or r"C:\Program Files\Mozilla Firefox\firefox.exe"
OVERRIDE = {} if USE_DEFAULT else {"FIREFOX_CLAUDE_SOCKET": SOCK}

PROFILE = tempfile.mkdtemp(prefix="profile-", dir=S)
MPORT = 28291 + 10 * LANE
HPORT = 28292 + 10 * LANE

def serve(host="127.0.0.1"):
    h = functools.partial(SiteHandler, directory=os.path.join(HERE, "site"))
    http.server.ThreadingHTTPServer((host, HPORT), h).serve_forever()

def bridge_up():
    """Whether the native host listens. A Windows pipe is looked up by listing: stat() would connect to it."""
    if WINDOWS: return os.path.basename(SOCK) in os.listdir(r"\\.\pipe\\")
    return os.path.exists(SOCK)

class RawClient:
    """A bare connection to the native host (unix socket or Windows pipe)."""
    def __init__(self):
        if WINDOWS: self.f = open(SOCK, "r+b", buffering=0)
        else: self.s = socket.socket(socket.AF_UNIX); self.s.connect(SOCK)
    def send(self, data):
        if not WINDOWS: return self.s.sendall(data)
        for i in range(0, len(data), 65536): self.f.write(data[i:i + 65536])
    def close(self): (self.f if WINDOWS else self.s).close()

class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass

HELVETICA = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
# Text in this font is only readable with the character maps that come with pdf.js.
JAPANESE = ("<< /Type /Font /Subtype /Type0 /BaseFont /Test /Encoding /UniJIS-UTF16-H /DescendantFonts [<< /Type /Font /Subtype "
            "/CIDFontType0 /BaseFont /Test /CIDSystemInfo << /Registry (Adobe) /Ordering (Japan1) /Supplement 6 >> >>] >>")

def make_pdf(pages, encrypted=False, font=HELVETICA):
    """A small PDF, one text per page, which may have several lines (None: a page with only a drawn box, like a scan)."""
    kids = [4 + 2 * i for i in range(len(pages))]
    objs = ["<< /Type /Catalog /Pages 2 0 R >>",
            f"<< /Type /Pages /Count {len(pages)} /Kids [{' '.join(f'{k} 0 R' for k in kids)}] >>",
            font]
    for k, t in zip(kids, pages):
        c = "20 20 100 100 re f" if t is None else "BT /F1 9 Tf 20 280 Td " + " 0 -20 Td ".join((f"({l}) Tj" if font == HELVETICA else f"<{l.encode('utf-16-be').hex()}> Tj") for l in t.split("\n")) + " ET"
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 400 300] /Contents {k + 1} 0 R /Resources << /Font << /F1 3 0 R >> >> >>")
        objs.append(f"<< /Length {len(c)} >>\nstream\n{c}\nendstream")
    out, offsets = "%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offsets.append(len(out)); out += f"{i} 0 obj\n{o}\nendobj\n"
    # Made-up password hashes: no password opens it, so a reader has to ask for one.
    enc = f"/Encrypt << /Filter /Standard /V 1 /R 2 /P -4 /O <{'41' * 32}> /U <{'42' * 32}> >> /ID [<{'43' * 16}> <{'43' * 16}>]" if encrypted else ""
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n" + "".join(f"{o:010d} 00000 n \n" for o in offsets)
    return (out + f"trailer << /Size {len(objs) + 1} /Root 1 0 R {enc} >>\nstartxref\n{xref}\n%%EOF\n").encode()

class SiteHandler(http.server.SimpleHTTPRequestHandler):
    """The files in site/, plus generated PDFs under /pdf/. Some answer the tab's own load (a navigation) with a PDF
    and anything else, such as the add-on's download, differently."""
    fetches = []  # (host, path) of /pdf/ requests that were not navigations
    def do_GET(self):
        path = self.path.split("?")[0]
        if not path.startswith("/pdf/"): return super().do_GET()
        nav = self.headers.get("Sec-Fetch-Mode") == "navigate"
        cookie = self.headers.get("Cookie") or "nobody"
        if not nav: self.fetches.append((self.headers.get("Host"), path))
        report = make_pdf(["Report opening", "Second page body", None, "Closing words"])
        headers, status, kind, body = {}, 200, "application/pdf", report
        if path == "/pdf/login": headers, kind, body = {"Set-Cookie": f"user={self.path.split('?')[1]}; Path=/pdf; HttpOnly; SameSite=Strict"}, "text/html", b"signed in"
        elif path == "/pdf/whoami": body = make_pdf([f"Statement of {cookie}"])
        elif path == "/pdf/scan": body = make_pdf([None, None])
        elif path == "/pdf/locked": body = make_pdf(["secret"], encrypted=True)
        elif path == "/pdf/japanese": body = make_pdf(["\u65e5\u672c\u8a9e"], font=JAPANESE)
        elif path == "/pdf/long": body = make_pdf(["\n".join([f"Line for page {i}"] + ["long text " * 6] * 4) for i in range(1, 301)])
        elif path == "/pdf/data": kind, body = "application/json", b'{"a": 1}'
        elif path == "/pdf/memory": kind, body = "text/html", b"<script>fetch('/pdf/report').then(r => r.blob()).then(b => location = URL.createObjectURL(b))</script>"
        elif path == "/pdf/framed": kind, body = "text/html", b'<h1>Holder</h1><iframe src="/pdf/report" width="400" height="300"></iframe>'
        elif path == "/pdf/once" and not nav: kind, body = "text/html", b"<p>This link has expired SECRETPAGE"
        elif path == "/pdf/gone" and not nav: status, kind, body = 403, "text/html", b"no"
        elif path == "/pdf/big":  # 40 MB: a comment, then the end of the file again
            body = report + b"%" + b"x" * (40 * 1024 * 1024) + b"\n" + report[report.rindex(b"startxref"):]
        elif path == "/pdf/slow" and not nav: time.sleep(2.5)
        elif path == "/pdf/huge" and not nav: headers = {"Content-Length": str(60 * 1024 * 1024)}
        elif path.startswith("/pdf/to-") and not nav:  # /pdf/to-HOST redirects there
            status, headers, body = 302, {"Location": f"http://{path[8:]}:{HPORT}/pdf/report"}, b""
        self.send_response(status)
        for k, v in {"Content-Type": kind, "Content-Length": str(len(body)), **headers}.items(): self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

class Marionette:
    def __init__(self, port):
        for _ in range(100):
            try:
                self.s = socket.create_connection(("127.0.0.1", port)); break
            except OSError: time.sleep(0.2)
        self.buf = b""; self.mid = 0; self._read()
    def _recv(self):
        chunk = self.s.recv(65536)
        if not chunk: raise ConnectionError("Marionette closed the connection (Firefox quit)")
        return chunk
    def _read(self):
        while b":" not in self.buf: self.buf += self._recv()
        n, rest = self.buf.split(b":", 1); n = int(n)
        while len(rest) < n: rest += self._recv()
        self.buf = rest[n:]; return json.loads(rest[:n])
    def cmd(self, name, params=None):
        self.mid += 1
        data = json.dumps([0, self.mid, name, params or {}]).encode()
        self.s.sendall(str(len(data)).encode() + b":" + data)
        r = self._read()
        if r[2]: raise RuntimeError(r[2])
        return r[3]

class Mcp:
    def __init__(self, extra_env=None):
        # The stand-in helper is always set: no test may ever reach the real mouse (press-prompt.py).
        env = dict(os.environ, **OVERRIDE, **{"FIREFOX_CLAUDE_PROMPT_HELPER": os.path.join(HERE, "fake_press_helper.py"),
                   "E2E_PRESS_PORT": str(HPORT + 1), **(extra_env or {})})
        self.p = subprocess.Popen(["node", f"{REPO}/mcp-server/dist/server.js"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True, encoding="utf-8")
        self.i = 0
        self.req("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "e2e", "version": "1"}})
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n"); self.p.stdin.flush()
    def req(self, method, params):
        self.i += 1
        self.p.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.i, "method": method, "params": params}) + "\n"); self.p.stdin.flush()
        while True:
            m = json.loads(self.p.stdout.readline())
            if m.get("id") == self.i: return m
    def call(self, name, **args):
        r = self.req("tools/call", {"name": name, "arguments": args})["result"]
        txt = "\n".join(c.get("text", f"<{c['type']} {len(c.get('data',''))}b>") for c in r["content"])
        return r.get("isError", False), txt

def autoloaded_addon(m):
    """Where the firefox-claude add-on was loaded from, if it already is (None if not)."""
    m.cmd("Marionette:SetContext", {"value": "chrome"})
    try:
        for _ in range(20):
            r = m.cmd("WebDriver:ExecuteAsyncScript", {"args": [], "script": """const resolve = arguments[arguments.length - 1];
                const { AddonManager } = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
                AddonManager.getAddonByID("firefox-claude@local").then(a => resolve(a && a.isActive ? a.getResourceURI().spec : null), () => resolve(null));"""})["value"]
            if r: return r
            time.sleep(0.25)
        return None
    finally:
        m.cmd("Marionette:SetContext", {"value": "content"})

def remove_addon(m):
    """Uninstalls the temporary firefox-claude add-on from the test profile (only the test profile is touched)."""
    # Its welcome page may be the window's only tab; closing that would close the window and quit Firefox.
    m.cmd("WebDriver:SwitchToWindow", {"handle": m.cmd("WebDriver:NewWindow", {"type": "tab"})["handle"]})
    m.cmd("Marionette:SetContext", {"value": "chrome"})
    try:
        r = m.cmd("WebDriver:ExecuteAsyncScript", {"args": [], "script": """const resolve = arguments[arguments.length - 1];
            const { AddonManager } = ChromeUtils.importESModule("resource://gre/modules/AddonManager.sys.mjs");
            AddonManager.getAddonByID("firefox-claude@local").then(a => a ? a.uninstall().then(() => "removed") : "none")
              .then(resolve, e => resolve("error: " + e));"""})["value"]
        time.sleep(0.5)
        return r
    finally:
        m.cmd("Marionette:SetContext", {"value": "content"})

def dialog_steps(m, mcp, step, ui_click, results):
    """JavaScript dialogs: detection, refusal with the dialog text, per-call answers, arming, auto-dismiss."""
    durl = f"http://127.0.0.1:{HPORT}/dialogs.html?run={int(time.time())}"
    d = int(mcp.call("open-browser-tab", url=durl)[1].rsplit(" ", 1)[1]); time.sleep(1)
    # WebDriver handle of that tab, found now: with a dialog open, WebDriver can no longer read a tab's URL.
    dh = next(h for h in m.cmd("WebDriver:GetWindowHandles")
              if m.cmd("WebDriver:SwitchToWindow", {"handle": h}) is not None and durl in m.cmd("WebDriver:GetCurrentURL")["value"])

    def answer(accept=True):
        """The user clicks OK (or Cancel) on the dialog in that tab."""
        m.cmd("WebDriver:SwitchToWindow", {"handle": dh})
        for _ in range(20):  # the tool reports the dialog a moment before Firefox has drawn it
            try:
                text = m.cmd("WebDriver:GetAlertText")["value"]; break
            except RuntimeError as e:
                if "no such alert" not in str(e): raise
                time.sleep(0.1)
        else:
            raise RuntimeError("no dialog to answer")
        m.cmd("WebDriver:AcceptAlert" if accept else "WebDriver:DismissAlert")
        time.sleep(0.3)
        return text
    # A click that opens an alert answers at once with the dialog's text (it used to hang and time out).
    step("click-element", tabId=d, selector="#alert-btn", expect_ok=False, contains='dialog open: alert "Please enter a title"', max_s=5)
    for name, a in [("get-page-snapshot", {}), ("evaluate-javascript", {"code": "return 1"}), ("capture-tab-screenshot", {}),
                    ("press-key", {"key": "Escape"}), ("type-into-element", {"selector": "#dirty", "text": "x"}),
                    ("navigate-browser-tab", {"action": "reload"})]:
        step(name, tabId=d, expect_ok=False, contains='dialog open: alert "Please enter a title"', max_s=3, **a)
    step("handle-dialog", tabId=d, action="accept", expect_ok=False, contains="does not let extensions press")
    step("handle-dialog", tabId=d, action="status", contains="Open in tab")
    print("   user saw:", answer())
    step("handle-dialog", tabId=d, action="status", contains="No dialog is open")
    step("get-page-snapshot", tabId=d, contains="Submit guide")
    # A javascript: link that calls a page function which alerts. Closed here by reloading.
    step("click-element", tabId=d, selector="#js-link", expect_ok=False, contains='alert "Please enter a title"', max_s=5)
    step("handle-dialog", tabId=d, action="reload", contains="is gone")
    step("get-page-snapshot", tabId=d, contains="Submit guide", max_s=5)
    # Per-call answers.
    step("click-element", tabId=d, selector="#js-link", dialog="dismiss", contains='alert "Please enter a title": closed automatically')
    step("click-element", tabId=d, selector="#confirm-btn", dialog="accept", contains='confirm "Delete it?": accepted')
    step("get-tab-web-content", tabId=d, contains="confirm:true")
    step("click-element", tabId=d, selector="#confirm-btn", dialog="dismiss", contains="dismissed")
    step("get-tab-web-content", tabId=d, contains="confirm:false")
    step("click-element", tabId=d, selector="#prompt-btn", dialog="accept", dialogText="Bob", contains='with "Bob"')
    step("get-tab-web-content", tabId=d, contains="prompt:Bob")
    step("click-element", tabId=d, selector="#prompt-btn", dialog="accept", contains='with "Anon"')
    step("click-element", tabId=d, selector="#prompt-btn", dialog="dismiss")
    step("get-tab-web-content", tabId=d, contains="prompt:null")
    # Armed once with handle-dialog, then the action.
    step("handle-dialog", tabId=d, action="accept", contains="next alert, confirm or prompt")
    step("click-element", tabId=d, selector="#confirm-btn", contains="accepted automatically")
    step("click-element", tabId=d, selector="#confirm-btn", expect_ok=False, contains='dialog open: confirm "Delete it?"', max_s=5)
    answer(accept=False)
    step("get-tab-web-content", tabId=d, contains="confirm:false")
    # An alert raised just after the click returned.
    step("click-element", tabId=d, selector="#late-btn", expect_ok=False, contains='dialog open: alert "Late alert"')
    answer()
    # evaluate-javascript: a bare alert() (content-script world) and a page function, without and with an answer.
    step("evaluate-javascript", tabId=d, code="alert('from eval'); return 5", expect_ok=False, contains='dialog open: alert "from eval"', max_s=5)
    answer()
    step("evaluate-javascript", tabId=d, code="return typeof SubmitGuide + ' ' + typeof window.wrappedJSObject.SubmitGuide", contains="undefined function")
    step("evaluate-javascript", tabId=d, code="return confirm('Sure?')", dialog="dismiss", contains='confirm "Sure?": dismissed')
    step("evaluate-javascript", tabId=d, code="window.wrappedJSObject.SubmitGuide(); return 7", dialog="dismiss", contains="closed automatically")
    # "Leave page?": the user typed into the page (Firefox only asks after a real interaction). WebDriver accepts
    # such prompts by itself, so the test can check the report and the cleanup, not the "Stay on page" path.
    def user_types_draft():
        m.cmd("WebDriver:SwitchToWindow", {"handle": dh})
        el = m.cmd("WebDriver:FindElement", {"using": "css selector", "value": "#dirty"})["value"]
        m.cmd("WebDriver:ElementSendKeys", {"id": list(el.values())[0], "text": "draft"})
    user_types_draft()
    step("navigate-browser-tab", tabId=d, url=f"http://127.0.0.1:{HPORT}/page2.html", expect_ok=False, contains="dialog open: beforeunload", max_s=5)
    time.sleep(1.5)
    step("handle-dialog", tabId=d, action="status", contains="No dialog is open")
    step("navigate-browser-tab", tabId=d, action="back", contains="FC Dialogs")
    user_types_draft()
    step("navigate-browser-tab", tabId=d, url=f"http://127.0.0.1:{HPORT}/page2.html", dialog="accept", contains="Loaded: Page Two")
    step("navigate-browser-tab", tabId=d, action="back", contains="FC Dialogs")
    # Auto-dismiss option (off by default), switched on by the user in the options page.
    ui_click("options.html", "#auto-dismiss-alerts + .slider")
    time.sleep(0.5)
    step("click-element", tabId=d, selector="#alert-btn", contains="closed automatically")
    # An alert auto-dismissed after the click returned is reported by the next call, here a page read.
    step("click-element", tabId=d, selector="#later-btn")
    time.sleep(1.5)
    step("get-tab-web-content", tabId=d, contains='alert "Much later alert": closed automatically')
    step("click-element", tabId=d, selector="#confirm-btn", expect_ok=False, contains="dialog open: confirm")
    answer()
    ui_click("options.html", "#auto-dismiss-alerts + .slider")
    time.sleep(0.5)
    # Switched off again: alerts show and are reported as open.
    step("click-element", tabId=d, selector="#alert-btn", expect_ok=False, contains='dialog open: alert "Please enter a title"')
    step("handle-dialog", tabId=d, action="reload", contains="is gone")
    mcp.call("close-browser-tabs", tabIds=[d])
    # A page with a strict Content-Security-Policy (no inline scripts): the page-world hook must still work.
    curl = f"http://127.0.0.1:{HPORT}/dialogs-csp.html"
    c = int(mcp.call("open-browser-tab", url=curl)[1].rsplit(" ", 1)[1]); time.sleep(1)
    step("click-element", tabId=c, selector="#confirm-btn", dialog="accept", contains='confirm "Strict confirm?": accepted')
    step("get-tab-web-content", tabId=c, contains="confirm:true")
    time.sleep(1.2)  # past the short tail during which the confirm's per-call answer still applies
    step("click-element", tabId=c, selector="#alert-btn", expect_ok=False, contains='dialog open: alert "Strict page alert"', max_s=5)
    step("handle-dialog", tabId=c, action="reload", contains="is gone")
    step("handle-dialog", tabId=c, action="status", contains="No dialog is open")
    mcp.call("close-browser-tabs", tabIds=[c])

def prompt_steps(m, mcp, step, ui_click, results):
    """click-password-manager-prompt, with a stand-in password manager add-on (tests/prompt-addon) and WebDriver's
    pointer in place of the real mouse. The desktop half (press-prompt.py) is covered by press_kwin.py."""
    if not sys.platform.startswith("linux"):
        step("click-password-manager-prompt", tabId=1, expect_ok=False, contains="Not supported here")
        print("   skipped the other click-password-manager-prompt steps: the tool is Linux-only")
        return
    addon = m.cmd("Addon:Install", {"path": f"{HERE}/prompt-addon", "temporary": True})["value"]
    srv = socket.create_server(("127.0.0.1", HPORT + 1))
    state = {"mode": "ok", "ops": []}

    def pointer(*actions):
        m.cmd("WebDriver:PerformActions", {"actions": [{"type": "pointer", "id": "mouse", "parameters": {"pointerType": "mouse"}, "actions": list(actions)}]})
    def go(p, dx=0): return {"type": "pointerMove", "duration": 0, "origin": "viewport", "x": int(p[0]) + dx, "y": int(p[1])}

    def helper():
        """Plays the desktop: one connection per call of the tool."""
        while True:
            try: c, _ = srv.accept()
            except OSError: return
            with c, c.makefile("rw") as f:
                for line in f:
                    msg = json.loads(line); op = msg["op"]; mode = state["mode"]; state["ops"].append(op)
                    out = {"ok": True}
                    try:
                        if op == "prepare" and mode == "refuse": out = {"ok": False, "error": "another window became active"}
                        if op == "move":
                            state["at"] = msg["to"]
                            if mode != "no-pointer": pointer(go(msg["from"]), go(msg["to"], 60 if mode == "off-target" else 0))
                        if op == "check":
                            if mode != "no-second-arrival": pointer(go([state["at"][0], 300]), go(state["at"]))
                            if mode == "page-reacts": m.cmd("WebDriver:ExecuteScript", {"script": "window.wrappedJSObject ? wrappedJSObject.cover() : cover()", "args": []})
                            if mode == "pointer-leaves": pointer(go([5, 400]))
                        if op == "press": pointer({"type": "pointerDown", "button": 0}, {"type": "pointerUp", "button": 0})
                    except Exception as e: out = {"ok": False, "error": f"test helper: {e}"}
                    f.write(json.dumps(out) + "\n"); f.flush()
    threading.Thread(target=helper, daemon=True).start()

    base = f"http://127.0.0.1:{HPORT}/prompt.html"
    t = int(mcp.call("open-browser-tab", url=base)[1].rsplit(" ", 1)[1]); time.sleep(1)
    tool = "click-password-manager-prompt"
    step(tool, tabId=t, expect_ok=False, contains="turned off")
    ui_click("options.html", 'input[data-tool-id="press-password-prompt"] + .slider')
    for h in m.cmd("WebDriver:GetWindowHandles"):
        m.cmd("WebDriver:SwitchToWindow", {"handle": h})
        if "prompt.html" in m.cmd("WebDriver:GetCurrentURL")["value"]: break

    def case(kind, contains, mode="ok", ops=None, **kw):
        state.update(mode=mode, ops=[])
        mcp.call("navigate-browser-tab", tabId=t, url=f"{base}?prompt={kind}&tab={t}&n={time.time()}")
        time.sleep(0.3)
        step(tool, tabId=t, expect_ok=False, contains=contains, **kw)
        page = mcp.call("get-tab-web-content", tabId=t)[1]
        ok = "not pressed" in page and "press" not in state["ops"] and (ops is None or state["ops"] == ops)
        results.append((ok, f"prompt {kind}/{mode}: nothing pressed"))
        print("PASS" if ok else "FAIL", f"prompt {kind}/{mode}: steps {state['ops']}")
    # Not the password manager's prompt, or not in its usual state: refused before the desktop side even starts.
    case("none", "shows no sign-in prompt", ops=[])
    case("page-http", "not an add-on's frame", ops=[])
    case("page-made-up", "did not load", ops=[])
    case("page-open", "different structure", ops=[])
    case("other-tab", "made for another tab", ops=[])
    case("two", "more than one", ops=[])
    case("covered", "covers the sign-in prompt", ops=[])
    case("list-open", "list of logins is open", ops=[])
    # The desktop side refuses, or the pointer is not seen where it should be: refused before the press.
    case("top", "another window became active", mode="refuse", ops=["prepare"])
    case("top", "did not see the mouse pointer", mode="no-pointer", ops=["prepare", "move"])
    case("top", "not where it should be", mode="off-target", ops=["prepare", "move"])
    case("top", "Nothing was pressed", mode="page-reacts", ops=["prepare", "move", "check"])
    case("top", "Nothing was pressed", mode="pointer-leaves", ops=["prepare", "move", "check"])
    case("top", "did not see the mouse pointer", mode="no-second-arrival", ops=["prepare", "move", "check"])
    step(tool, tabId=t, x=10, expect_ok=False, contains="nrecognized")
    # A dry run stops before the press.
    state.update(mode="ok", ops=[])
    mcp.call("navigate-browser-tab", tabId=t, url=f"{base}?prompt=bottom")
    dry = Mcp({"FIREFOX_CLAUDE_PROMPT_DRY_RUN": "1"})
    err, txt = dry.call(tool, tabId=t); dry.p.kill()
    ok = not err and "nothing was pressed" in txt and state["ops"] == ["prepare", "move", "check"]
    results.append((ok, "prompt dry run")); print("PASS" if ok else "FAIL", "prompt dry run", txt)
    # The press itself, on both edges; the stand-in's button reports a trusted click.
    for kind in ("top", "bottom"):
        mcp.call("navigate-browser-tab", tabId=t, url=f"{base}?prompt={kind}"); time.sleep(0.3)
        step(tool, tabId=t, contains="The prompt has closed")
        step("get-tab-web-content", tabId=t, contains="sign-in trusted:true")
        if kind == "top":
            step(tool, tabId=t, expect_ok=False, contains="a moment ago")
            time.sleep(5)
    # The virtual mouse itself, checked against a stand-in for /dev/uinput: what it writes, never a real device.
    import importlib.util, struct, types
    spec = importlib.util.spec_from_file_location("press_prompt", f"{REPO}/mcp-server/press-prompt.py")
    pp = importlib.util.module_from_spec(spec); spec.loader.exec_module(pp)
    wrote = []
    pp.os = types.SimpleNamespace(O_WRONLY=0, O_NONBLOCK=0, open=lambda *a: -1, write=lambda fd, b: wrote.append(b), close=lambda fd: None)
    pp.fcntl = types.SimpleNamespace(ioctl=lambda *a: None)
    mouse = pp.Mouse([0, 0, 1600, 1000]); mouse.move(800, 100); mouse.click(800, 100); mouse.close()
    size = struct.calcsize("llHHi")
    events = [[struct.unpack("llHHi", w[i:i + size])[2:] for i in range(0, len(w), size)] for w in wrote[1:]]
    syn = (0, 0, 0)
    ok = len(wrote[0]) == 1116 and events == [[(3, 0, 6400), (3, 1, 800), syn], [(3, 0, 6401), (3, 1, 801), (1, 0x110, 1), syn], [(1, 0x110, 0), syn]]
    results.append((ok, "virtual mouse reports")); print("PASS" if ok else "FAIL", "virtual mouse reports", events)
    # The options page (where the user reads the activity log) can read the log: both ends of a press are in it.
    ui_click("options.html", 'input[data-tool-id="press-password-prompt"] + .slider')
    log = json.dumps(m.cmd("WebDriver:ExecuteAsyncScript", {"args": [], "script": "const r = arguments[0]; const b = window.browser || window.wrappedJSObject.browser; b.storage.local.get('auditLog').then(v => r(JSON.stringify(v)), e => r(String(e)))"})["value"])
    ok = "pressed (test helper)" in log and "Nothing was pressed: another window became active (test helper)" in log
    results.append((ok, "prompt presses are in the audit log")); print("PASS" if ok else "FAIL", "prompt audit log")
    step(tool, tabId=t, expect_ok=False, contains="turned off")
    mcp.call("close-browser-tabs", tabIds=[t])
    srv.close()
    m.cmd("Addon:Uninstall", {"id": addon})

def ref_of(snap, needle):
    """The ref ([e12] or [f1.e3]) on the first snapshot line containing needle."""
    line = next(l for l in snap.splitlines() if needle in l and "[" in l)
    return line[line.index("[") + 1:line.index("]")]

def frame_of(snap, needle):
    """The frame name ("f1") on the <iframe> line containing needle."""
    import re
    return re.search(r"\(frame (f\d+)", next(l for l in snap.splitlines() if needle in l)).group(1)

def frame_steps(m, mcp, step, ui_click, results):
    """Iframes (item 8), with only 127.0.0.1 granted: same-site, srcdoc and nested frames are listed and driven;
    a frame on another site is named but not read, and no grant tab opens until Claude acts on it."""
    f = int(mcp.call("open-browser-tab", url=f"http://127.0.0.1:{HPORT}/frames.html")[1].rsplit(" ", 1)[1]); time.sleep(1.5)
    snap = step("get-page-snapshot", tabId=f, contains="Frame f")
    comp, cross, inline = frame_of(snap, 'iframe "Composer"'), frame_of(snap, 'iframe "Cross site"'), frame_of(snap, 'iframe "Inline"')
    results.append(("listed below" in next(l for l in snap.splitlines() if 'iframe "Composer"' in l), "same-site frame listed"))
    results.append(("127.0.0.2:%d not granted" % HPORT in snap and "Frame %s <http://127.0.0.2:%d>" % (cross, HPORT) in snap, "cross-site frame named, not read"))
    results.append(("Hidden frame" not in snap and "Nested button" in snap and "Inline button" in snap, "hidden frame skipped; nested and srcdoc frames listed"))
    nested = next(l for l in snap.splitlines() if l.startswith("Frame ") and "inside [%s." % comp in l)
    print("   nested frame:", nested)
    e2e_tabs = mcp.call("get-list-of-open-tabs")[1]
    results.append(("127.0.0.2" not in e2e_tabs.replace("frames.html", ""), "no grant tab for a frame in a snapshot"))
    step("click-element", tabId=f, ref=ref_of(snap, 'button "Inner button"'), contains="(in frame %s)" % comp)
    step("get-tab-web-content", tabId=f, frame=comp, contains="inner clicked")
    step("click-element", tabId=f, ref=ref_of(snap, 'button "Inline button"'), contains="(in frame %s)" % inline)
    step("get-tab-web-content", tabId=f, frame=inline, contains="inline clicked")
    step("click-element", tabId=f, ref=ref_of(snap, 'button "Nested button"'))
    step("type-into-element", tabId=f, ref=ref_of(snap, 'textbox "Post body"'), text="Line one\nLine two", contains="in frame")
    step("get-tab-web-content", tabId=f, frame=comp, contains="Line two")
    step("type-into-element", tabId=f, ref=ref_of(snap, 'textbox "Post body"'), text="", contains="Typed 0")
    txt = step("get-tab-web-content", tabId=f, frame=comp)
    results.append(("Line" not in txt, "empty text clears a rich editor"))
    step("type-into-element", tabId=f, frame=comp, selector="#in-text", text="hello")
    step("press-key", tabId=f, key="Enter", contains="Inner field")
    step("get-tab-web-content", tabId=f, frame=comp, contains="enter in hello")
    step("click-element", tabId=f, frame=comp, selector="#later-btn")
    step("wait-for", tabId=f, frame=comp, selector="#late", timeoutMs=3000, contains="Found")
    step("get-page-snapshot", tabId=f, frame=comp, contains="Only frame")
    step("click-element", tabId=f, frame="f99", selector="#in-btn", expect_ok=False, contains="unknown")
    step("click-element", tabId=f, selector="#top-btn")
    step("get-tab-web-content", tabId=f, contains="top clicked")
    # Acting on the other site's frame asks the user, as for a page; after the grant it works.
    step("click-element", tabId=f, frame=cross, selector="#in-btn", expect_ok=False, contains="not granted access to http://127.0.0.2")
    ui_click("requestUrl=http%3A%2F%2F127.0.0.2", "#grant-btn")
    step("click-element", tabId=f, frame=cross, selector="#in-btn", contains="(in frame %s)" % cross)
    step("get-tab-web-content", tabId=f, frame=cross, contains="inner clicked ?cross")
    # Unknown arguments are errors now (item 9), and a snapshot can be scoped to one element.
    step("get-page-snapshot", tabId=f, bogus=1, expect_ok=False, contains="bogus")
    step("get-page-snapshot", tabId=f, selector="#same", contains="Composer")
    txt = step("get-page-snapshot", tabId=f, selector="h1", contains="Only inside")
    results.append(("Top button" not in txt, "scoped snapshot leaves the rest out"))
    # A visually hidden native select (item 12): marked in a full list, left out of a viewport list, still usable.
    step("get-page-snapshot", tabId=f, contains='combobox "Hidden choice" selected="Alpha"')
    txt = step("get-page-snapshot", tabId=f, viewportOnly=True, contains="Top button")
    results.append(("Hidden choice" not in txt and "(visually hidden)" in step("get-page-snapshot", tabId=f), "hidden select marked, not on screen"))
    step("select-option", tabId=f, selector="#hs", option="Beta")
    step("get-tab-web-content", tabId=f, contains="hidden select:b")
    return f

def frame_steps_after_allow_all(m, mcp, step, ui_set_deny, f, results):
    """With all sites granted, the deny list is the only barrier: a deny-listed frame stays unread and refused."""
    ui_set_deny("127.0.0.3")
    snap = step("get-page-snapshot", tabId=f, contains="deny-listed site, not read")
    deny = frame_of(snap, 'iframe "Denied site"')
    results.append(("127.0.0.3" not in snap, "deny-listed frame's address not shown"))
    step("click-element", tabId=f, frame=deny, selector="#in-btn", expect_ok=False, contains="deny list")
    step("evaluate-javascript", tabId=f, frame=deny, code="return 1", expect_ok=False, contains="deny list")
    step("evaluate-javascript", tabId=f, frame=frame_of(snap, 'iframe "Cross site"'), code="return location.host", contains="127.0.0.2")
    mcp.call("close-browser-tabs", tabIds=[f])

def open_pdf(mcp, path, host="127.0.0.1"):
    t = int(mcp.call("open-browser-tab", url=f"http://{host}:{HPORT}/pdf/{path}")[1].rsplit(" ", 1)[1]); time.sleep(1.2)
    return t

def in_chrome(m, script, *args):
    """Runs a script in Firefox's own window, with what the user's hands or eyes would do there."""
    m.cmd("Marionette:SetContext", {"value": "chrome"})
    try: return m.cmd("WebDriver:ExecuteScript", {"args": list(args), "script": """
        const w = Services.wm.getMostRecentWindow("navigator:browser");
        const helpers = () => [...w.gBrowser.tabs].filter(t => t.linkedBrowser.currentURI.spec.includes("/pdf-helper.html"));""" + script})["value"]
    finally: m.cmd("Marionette:SetContext", {"value": "content"})

def user_tab(m, mcp, url, container=0):
    """A tab the user opens, in a container or at an address the tools refuse to open."""
    in_chrome(m, "w.gBrowser.addTab(arguments[0], {userContextId: arguments[1], triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()});", url, container)
    time.sleep(1.5)
    line = next(l for l in mcp.call("get-list-of-open-tabs")[1].splitlines() if url in l)
    return int(re.search(r"\b(?:tab|id)\D{0,4}(\d+)", line, re.I).group(1))

def container_steps(m, mcp, step, check, site):
    """PDFs in container tabs: downloaded by a helper tab in that container, with its cookies (item 16)."""
    read = functools.partial(step, "get-tab-web-content")
    tabs = []
    def boxed(path, container=2): tabs.append(user_tab(m, mcp, site + path, container)); return tabs[-1]
    state = lambda: in_chrome(m, """return [w.gBrowser.selectedTab.linkedPanel, w.gBrowser.tabs.length, helpers().length,
        SessionStore.getClosedTabDataForWindow(w).filter(t => JSON.stringify(t).includes("pdf-helper")).length];""")
    boxed("login?grace")
    mine, other, once, gone, away, slow = boxed("whoami?boxed"), boxed("whoami?other", 1), boxed("once?boxed"), boxed("gone?boxed"), boxed("to-localhost?boxed"), boxed("slow?boxed")
    before = state()
    txt = read(tabId=mine, contains="Statement of user=grace")
    check("ada" not in txt, "container tab: its own sign-in, not the default one")
    read(tabId=mine, pages="1", contains="Statement of user=grace")
    check(SiteHandler.fetches.count((site.split("/")[2], "/pdf/whoami")) == 2, "container PDF kept open between reads")
    read(tabId=other, contains="Statement of nobody")
    txt = read(tabId=once, expect_ok=False, contains="did not give a PDF (text/html)")
    check("SECRETPAGE" not in txt, "what came instead of the container's PDF is not shown")
    read(tabId=gone, expect_ok=False, contains="answered 403")
    read(tabId=away, expect_ok=False, contains="redirected to a site the user has not granted")
    time.sleep(0.7)
    after = state()
    check(before == after and after[2:] == [0, 0], f"helper tabs gone, not in the recently closed list, same tab in front {before} {after}")
    read(tabId=boxed("big?boxed"), pages="1", contains="Report opening", max_s=12)
    n = in_chrome(m, """return Services.wm.getMostRecentWindow("navigator:browser").PlacesUtils.history.DBConnection ? (() => {
        const q = w.PlacesUtils.history.DBConnection.createStatement("SELECT COUNT(*) FROM moz_places WHERE url LIKE '%pdf-helper%'");
        try { q.executeStep(); return q.getInt64(0); } finally { q.finalize(); } })() : -1;""")
    check(n == 0, f"helper page not in the browsing history ({n})")
    # While the helper tab works, it is not in the tab list; and the user may close it.
    second, got = Mcp(), {}
    try:
        for close in (False, True):
            job = threading.Thread(target=lambda: got.__setitem__(close, second.call("get-tab-web-content", tabId=slow, pages="1")))
            job.start(); time.sleep(1.2)
            seen = in_chrome(m, "const h = helpers(); if (arguments[0]) h.forEach(t => w.gBrowser.removeTab(t)); return [h.length, h[0]?.userContextId, h[0]?.selected];", close)
            listed = "pdf-helper" in mcp.call("get-list-of-open-tabs")[1]
            job.join()
            check(seen == [1, 2, False] and not listed, f"helper tab in the container, in the background, not listed {seen}")
            if close: check(got[close][0] and "closed too early" in got[close][1], f"helper tab closed by the user: {got[close][1][:120]}")
            else: check(not got[close][0] and "Report opening" in got[close][1], "slow container PDF read")
            mcp.call("navigate-browser-tab", tabId=slow, url=site + "slow?again")  # forget the PDF read so far
    finally:
        second.p.stdin.close(); second.p.wait(10)
    # Such a page that nobody waits for (restored with a session) closes itself.
    in_chrome(m, """const base = WebExtensionPolicy.getByID("firefox-claude@local").getURL("pdf-helper.html");
        w.gBrowser.addTab(base + "#stale", {triggeringPrincipal: Services.scriptSecurityManager.getSystemPrincipal()});""")
    time.sleep(1.5)
    check(state()[2] == 0, "a leftover helper page closes itself")
    mcp.call("close-browser-tabs", tabIds=tabs)

def pdf_steps(m, mcp, step, results):
    """PDFs in Firefox's viewer, with only some sites granted (item 15)."""
    read = functools.partial(step, "get-tab-web-content")
    check = lambda ok, name: (results.append((ok, name)), print("PASS" if ok else "FAIL", name))
    tabs = []
    def tab(*a): tabs.append(open_pdf(mcp, *a)); return tabs[-1]
    t = tab("report")  # no .pdf in the address
    txt = read(tabId=t, contains="PDF, 4 pages in total; this is pages 1-4")
    check(all(s in txt for s in ("[Page 1 of 4]\nReport opening", "[Page 2 of 4]\nSecond page body", "[Page 3 of 4]\n(no text", "[Page 4 of 4]\nClosing words")), "all PDF pages, marked")
    txt = read(tabId=t, pages="2-3", contains="this is pages 2-3")
    check("Second page body" in txt and "Report opening" not in txt and "Closing words" not in txt, "only the pages asked for")
    read(tabId=t, pages="4-", contains="Closing words")
    read(tabId=t, pages="9", expect_ok=False, contains="there is no page 9")
    read(tabId=t, pages="3", expect_ok=False, contains="no text on page 3")
    read(tabId=t, pages="3-1", expect_ok=False, contains="pages must be a page or a range")
    check(SiteHandler.fetches.count((f"127.0.0.1:{HPORT}", "/pdf/report")) == 1, "one download for several reads")
    read(tabId=t, loadAll=True, contains="Closing words")
    for name, a in [("get-page-snapshot", {}), ("click-element", {"selector": "body"}), ("scroll-page", {})]:
        step(name, tabId=t, expect_ok=False, contains="get-tab-web-content reads a PDF's text", **a)
    # The same tab, gone on to an ordinary page: no leftovers of the PDF
    step("navigate-browser-tab", tabId=t, url=f"http://127.0.0.1:{HPORT}/page2.html", contains="Loaded")
    txt = read(tabId=t)
    check("Closing words" not in txt and "[PDF" not in txt, "ordinary page after a PDF")
    read(tabId=t, pages="1", expect_ok=False, contains="not a PDF")
    long = tab("long")
    txt = read(tabId=long, contains="of 300]")
    check("Characters 0-50000 of" in txt and "this is pages 1-300" in txt, "long PDF cut at 50,000 characters")
    read(tabId=long, offset=50000, contains="[Characters 50000-")
    read(tabId=long, pages="299-300", contains="Line for page 300")
    read(tabId=tab("japanese"), contains="\u65e5\u672c\u8a9e")
    read(tabId=tab("scan"), expect_ok=False, contains="no text on pages 1-2 (scanned images?)")
    read(tabId=tab("locked"), expect_ok=False, contains="needs a password")
    read(tabId=tab("data"), expect_ok=False, contains="did not give a PDF (application/json)")
    txt = read(tabId=tab("once"), expect_ok=False, contains="did not give a PDF (text/html)")
    check("SECRETPAGE" not in txt, "what came instead of the PDF is not shown")
    read(tabId=tab("gone"), expect_ok=False, contains="answered 403")
    read(tabId=tab("huge"), expect_ok=False, contains="larger than 50 MB")
    # The user's cookies come along (SameSite=Strict too).
    tab("login?ada")
    read(tabId=tab("whoami"), contains="Statement of user=ada")
    container_steps(m, mcp, step, check, f"http://127.0.0.1:{HPORT}/pdf/")
    local = os.path.join(S, "local.pdf")
    with open(local, "wb") as f: f.write(make_pdf(["On disk"]))
    tabs.append(user_tab(m, mcp, pathlib.Path(local).as_uri()))
    read(tabId=tabs[-1], expect_ok=False, contains="can be read from disk instead")
    read(tabId=tab("memory"), expect_ok=False, contains="made its content in memory")
    # Two sessions at once, on two PDFs: only one is kept open, and neither read may break the other.
    other, got = Mcp(), {}
    try:
        jobs = [threading.Thread(target=lambda c=c, t=t, p=p: got.__setitem__(p, c.call("get-tab-web-content", tabId=t, pages=p)[1]))
                for c, t, p in ((mcp, long, "1-250"), (other, tabs[0], "1"))]
        mcp.call("navigate-browser-tab", tabId=tabs[0], url=f"http://127.0.0.1:{HPORT}/pdf/report")
        for j in jobs: j.start()
        for j in jobs: j.join()
    finally:
        other.p.stdin.close(); other.p.wait(10)
    check("this is pages 1-250" in got["1-250"] and "Report opening" in got["1"], "two PDFs read at the same time")
    framed = tab("framed")
    snap = step("get-page-snapshot", tabId=framed, contains="most likely a PDF; to read it, open <http://127.0.0.1")
    key = re.search(r"frame (f\d+): closed", snap)
    read(tabId=framed, frame=key.group(1) if key else "f1", expect_ok=False, contains="open its own address in a tab")
    # A site without a grant: refused before anything is downloaded
    asked = lambda: sum(h.startswith("localhost") for h, _ in SiteHandler.fetches)  # a redirect there does arrive (SECURITY-REVIEW)
    n = asked()
    read(tabId=tab("report", "localhost"), expect_ok=False, contains=f"not granted access to http://localhost:{HPORT}")
    check(asked() == n, "nothing downloaded from the ungranted site")
    read(tabId=tab("to-localhost"), expect_ok=False, contains="redirected to a site the user has not granted")
    mcp.call("close-browser-tabs", tabIds=tabs)

def pdf_steps_after_allow_all(m, mcp, step, results):
    """With all sites granted (127.0.0.3 is on the deny list by now): redirects, and a screenshot of the viewer."""
    denied = open_pdf(mcp, "to-127.0.0.3")
    txt = step("get-tab-web-content", tabId=denied, expect_ok=False, contains="deny list")
    results.append(("Report opening" not in txt, "nothing of the deny-listed PDF"))
    boxed = user_tab(m, mcp, f"http://127.0.0.1:{HPORT}/pdf/to-127.0.0.3?boxed", container=2)
    txt = step("get-tab-web-content", tabId=boxed, expect_ok=False, contains="deny list")
    results.append(("Report opening" not in txt, "nothing of the deny-listed PDF in a container"))
    direct = open_pdf(mcp, "to-127.0.0.2")
    step("get-tab-web-content", tabId=direct, contains="Report opening")
    step("capture-tab-screenshot", tabId=direct, contains="<image")
    step("evaluate-javascript", tabId=direct, code="return 1", expect_ok=False, contains="get-tab-web-content reads a PDF's text")
    mcp.call("close-browser-tabs", tabIds=[denied, boxed, direct])

def more_steps(mcp, step, results):
    """loadAll with clickMore (item 7): "Show more" buttons get clicked; links, submits and "Show less" do not."""
    t = int(mcp.call("open-browser-tab", url=f"http://127.0.0.1:{HPORT}/more.html")[1].rsplit(" ", 1)[1]); time.sleep(1)
    txt = step("get-tab-web-content", tabId=t, loadAll=True, loadTimeoutMs=3000)
    results.append(("Item 6" not in txt, "loadAll alone does not click"))
    txt = step("get-tab-web-content", tabId=t, loadAll=True, clickMore=True, loadTimeoutMs=8000, contains="Item 20")
    results.append(('Clicked "Show more" 3x' in txt and "form submitted" not in txt and "less clicked" not in txt, "clickMore clicks only Show more"))
    step("get-list-of-open-tabs", contains="more.html")
    mcp.call("close-browser-tabs", tabIds=[t])

def upload_steps(mcp, results):
    """upload-file: a page script reads the files it was given; refused paths, sizes and targets.
    The fixture files live in S (under /tmp, outside the default allowed folder), removed with it at the end."""
    d = os.path.join(S, "uploads")
    hidden = os.path.join(d, ".hidden")
    os.makedirs(hidden)
    small, big, huge = os.path.join(d, "small.txt"), os.path.join(d, "big.bin"), os.path.join(d, "huge.bin")
    secret, link = os.path.join(hidden, "secret.txt"), os.path.join(d, "link.txt")
    big_data = bytes((i * 7 + i // 251) % 256 for i in range(1_500_000))  # 3 chunks of 576 KiB
    with open(small, "w") as f: f.write("hello upload from e2e")
    with open(big, "wb") as f: f.write(big_data)
    with open(huge, "wb") as f: f.write(b"x" * 2_500_000)
    with open(secret, "w") as f: f.write("do not send")
    os.symlink(secret, link)
    up = Mcp({"FIREFOX_CLAUDE_UPLOAD_ROOTS": d, "FIREFOX_CLAUDE_UPLOAD_MAX_BYTES": "2000000"})
    def ustep(client, name, expect_ok=True, contains=(), **a):
        t0 = time.time()
        err, txt = client.call(name, **a)
        ok = (not err) == expect_ok and all(c in txt for c in ([contains] if isinstance(contains, str) else contains))
        results.append((ok, name))
        print(("PASS" if ok else "FAIL"), name, a, f"({time.time() - t0:.1f}s)", "\n   ", txt[:700].replace("\n", "\n    "))
        return txt
    try:
        u = int(mcp.call("open-browser-tab", url=f"http://127.0.0.1:{HPORT}/upload.html")[1].rsplit(" ", 1)[1]); time.sleep(1)
        ustep(up, "upload-file", tabId=u, selector="#one", path=small, contains="Put 1 file")
        ustep(up, "get-tab-web-content", tabId=u, contains=["input-event:one",
              "change:one file:small.txt size:21 type:text/plain sum:%d text:hello upload from e2e" % sum(b"hello upload from e2e")])
        ustep(up, "upload-file", tabId=u, selector="#many", path=[small, big], contains="Put 2 files")
        ustep(up, "get-tab-web-content", tabId=u, contains=[
              "change:many file:small.txt size:21",
              "change:many file:big.bin size:1500000 type:application/octet-stream sum:%d" % (sum(big_data) % 2**32)])
        ustep(up, "upload-file", tabId=u, selector="#one", path=big, contains=["Put 1 file", "Warning: the input's accept"])
        ustep(up, "upload-file", tabId=u, selector="#one", path=[small, small], expect_ok=False, contains="takes one file")
        ustep(up, "upload-file", tabId=u, selector="#text", path=small, expect_ok=False, contains=["Not a file input", '"file-input"'])
        ustep(up, "upload-file", tabId=u, selector="#one", path="small.txt", expect_ok=False, contains="must be absolute")
        ustep(up, "upload-file", tabId=u, selector="#one", path=secret, expect_ok=False, contains="hidden (dot) directory")
        ustep(up, "upload-file", tabId=u, selector="#one", path=link, expect_ok=False, contains="hidden (dot) directory")
        ustep(up, "upload-file", tabId=u, selector="#many", path=huge, expect_ok=False, contains="more than 2000000 bytes")
        ustep(up, "upload-file", tabId=u, selector="#one", path=os.path.join(d, "missing.txt"), expect_ok=False, contains="No such file")
        # The default folder is the home folder. On Windows the temp folder is inside it, under AppData, which is refused too.
        ustep(mcp, "upload-file", tabId=u, selector="#one", path=small, expect_ok=False,
              contains="inside AppData" if WINDOWS else "outside the allowed upload folders")
        # Item 6: data staged for a refused upload is dropped at once. The extension holds at most 40 pending
        # uploads, so 45 refusals followed by a good upload only work if each refusal freed its data.
        refused = sum(up.call("upload-file", tabId=u, frame="f99", selector="#one", path=small)[0] for _ in range(45))
        results.append((refused == 45, "45 refused uploads")); print("refused uploads:", refused)
        ustep(up, "upload-file", tabId=u, selector="#one", path=small, contains="Put 1 file")
        mcp.call("close-browser-tabs", tabIds=[u])
    finally:
        up.p.stdin.close(); up.p.wait(10)

def main():
    http.server.SimpleHTTPRequestHandler.log_message = lambda *a: None
    # 127.0.0.2 and 127.0.0.3 serve the same pages as other sites (loopback only), for cross-site iframes.
    for host in ("127.0.0.1", "127.0.0.2", "127.0.0.3"):
        threading.Thread(target=serve, args=(host,), daemon=True).start()
    with open(os.path.join(PROFILE, "user.js"), "w") as f:
        f.write(f'user_pref("marionette.port", {MPORT});\nuser_pref("browser.shell.checkDefaultBrowser", false);\n'
                'user_pref("datareporting.policy.dataSubmissionEnabled", false);\nuser_pref("toolkit.telemetry.reportingpolicy.firstRun", false);\n'
                # auto-accept Firefox's own permission doorhanger after the user clicks Grant
                'user_pref("extensions.webextOptionalPermissionPrompts", false);\n'
                # automation turns "Leave page?" prompts off by default; the dialog test needs them
                'user_pref("dom.disable_beforeunload", false);\n')
    env = dict(os.environ, **OVERRIDE, MOZ_HEADLESS="1", MOZ_REMOTE_ALLOW_SYSTEM_ACCESS="1")
    ff = subprocess.Popen([FIREFOX, "--headless", "--marionette", "--no-remote", "-profile", PROFILE, "about:blank"],
                          env=env, stdout=subprocess.DEVNULL, stderr=open(os.path.join(S, "firefox.log"), "w"))
    results = []
    try:
        m = Marionette(MPORT)
        # "ignore": WebDriver must leave page dialogs alone (the test answers them itself, as the user would)
        m.cmd("WebDriver:NewSession", {"unhandledPromptBehavior": "ignore"})
        # The autoload setup (autoload/, installed into Firefox itself) loads this same folder as a temporary add-on in
        # every profile, this one included. Installing it again over that copy makes Firefox 162 shut down, so use it.
        loaded_from = autoloaded_addon(m)
        if loaded_from == f"file://{REPO}/firefox-extension/":
            print("addon: already loaded from this folder by the autoload setup")
        else:
            if loaded_from:  # autoloaded from another checkout (testing a worktree): swap in this one
                print("addon: autoload used", loaded_from, "- removing it from the test profile:", remove_addon(m))
            print("addon:", m.cmd("Addon:Install", {"path": ADDON_DIR, "temporary": True}))
        def ui_click(url_part, selector):
            """Trusted (WebDriver) click in the tab whose URL contains url_part, as a user would."""
            for _ in range(50):
                for h in m.cmd("WebDriver:GetWindowHandles"):
                    m.cmd("WebDriver:SwitchToWindow", {"handle": h})
                    if url_part in m.cmd("WebDriver:GetCurrentURL")["value"]:
                        try:
                            el = m.cmd("WebDriver:FindElement", {"using": "css selector", "value": selector})["value"]
                            m.cmd("WebDriver:ElementClick", {"id": list(el.values())[0]})
                        except RuntimeError as e:
                            if "not interactable" not in str(e) and "no such element" not in str(e): raise
                            continue  # the page is still building its UI; try again
                        time.sleep(0.5)
                        return True
                time.sleep(0.2)
            raise RuntimeError(f"no tab with {url_part}")

        def ui_set_deny(text):
            """The user types the deny list on the options page and saves it (trusted input)."""
            for h in m.cmd("WebDriver:GetWindowHandles"):
                m.cmd("WebDriver:SwitchToWindow", {"handle": h})
                if "options.html" in m.cmd("WebDriver:GetCurrentURL")["value"]: break
            else:
                raise RuntimeError("no options tab")
            find = lambda sel: list(m.cmd("WebDriver:FindElement", {"using": "css selector", "value": sel})["value"].values())[0]
            m.cmd("WebDriver:ElementClick", {"id": find("#domain-filtering-header")}); time.sleep(0.3)
            m.cmd("WebDriver:ElementClear", {"id": find("#domain-deny-list")})
            m.cmd("WebDriver:ElementSendKeys", {"id": find("#domain-deny-list"), "text": text})
            m.cmd("WebDriver:ElementClick", {"id": find("#save-domain-lists")}); time.sleep(0.5)

        for _ in range(50):
            if bridge_up(): break
            time.sleep(0.2)
        print("socket exists:", bridge_up(), oct(os.stat(SOCK).st_mode & 0o777) if not WINDOWS and bridge_up() else "")
        mcp = Mcp()
        tools = [t["name"] for t in mcp.req("tools/list", {})["result"]["tools"]]
        print("tools:", len(tools), tools)
        url = f"http://127.0.0.1:{HPORT}/index.html"

        def step(name, expect_ok=True, contains=None, max_s=None, **a):
            t0 = time.time()
            err, txt = mcp.call(name, **a)
            took = time.time() - t0
            ok = (not err) == expect_ok and (contains is None or contains in txt) and (max_s is None or took <= max_s)
            results.append((ok, name))
            print(("PASS" if ok else "FAIL"), name, a, f"({took:.1f}s)", "\n   ", txt[:900].replace("\n", "\n    "))
            return txt


        txt = step("open-browser-tab", url=url)
        tab = int(txt.rsplit(" ", 1)[1]); time.sleep(1.5)
        step("get-list-of-open-tabs", contains="FC Test Page")
        # first contact with the site: refused, and a permission tab opens; the user clicks Grant
        step("get-page-snapshot", tabId=tab, expect_ok=False, contains="not granted access")
        ui_click("requestUrl=", "#grant-btn")
        snap = step("get-page-snapshot", tabId=tab, contains="textbox")
        def last_steps():
            if PART != "tools": dialog_steps(m, mcp, step, ui_click, results)
            if PART == "dialogs": return
            upload_steps(mcp, results)
            prompt_steps(m, mcp, step, ui_click, results)
            # Reload the add-on itself (item 11): it comes back with its settings, and tabs opened before still work.
            step("reload-extension", contains="Settings kept", max_s=20)
            step("extension-settings", contains="on   evaluate-javascript")
            step("evaluate-javascript", tabId=tab, code="return 6*7", contains="42")
            step("get-page-snapshot", tabId=tab, contains="textbox")
            step("activate-browser-tab", tabId=tab)
            step("capture-tab-screenshot", tabId=tab, contains="<image")
            step("close-browser-tabs", tabIds=[tab])
        if PART in ("pdf", "dialogs", "tools"):
            if PART == "pdf": pdf_steps(m, mcp, step, results)
            ui_click("options.html", "#allow-all-sites")
            ui_set_deny("127.0.0.3")
            ui_click("options.html", 'input[data-tool-id="evaluate-javascript"] + .slider')
            if PART == "pdf": pdf_steps_after_allow_all(m, mcp, step, results)
            else: last_steps()
            raise PartDone
        refs = {}
        for line in snap.splitlines():
            if "] " in line and "[" in line:
                r = line[line.index("[")+1:line.index("]")]
                refs[line[line.index("]")+2:]] = r
        find = lambda s: next(v for k, v in refs.items() if s in k)
        step("type-into-element", tabId=tab, ref=find('"Your name"'), text="Ada", contains="Typed 3")
        step("select-option", tabId=tab, ref=find("Favourite colour"), option="Blue", contains="Blue")
        step("set-checkbox", tabId=tab, ref=find("I agree"), checked=True, contains="checked")
        step("click-element", tabId=tab, ref=find('button "Send"'))
        step("get-tab-web-content", tabId=tab, contains="submitted:Ada:b:true")
        snap2 = step("get-page-snapshot", tabId=tab, contains="value=<hidden>")
        assert "secret123" not in snap2
        step("click-element", tabId=tab, selector="#later")
        step("wait-for", tabId=tab, text="Late arrival", timeoutMs=3000, contains="is on the page")
        step("click-element", tabId=tab, ref=find("Fake button"))
        step("get-tab-web-content", tabId=tab, contains="div clicked")
        step("scroll-page", tabId=tab, direction="bottom", contains="now at y=")
        step("press-key", tabId=tab, ref=find('"Your name"'), key="Enter", contains="submitted the form")
        step("find-highlight-in-browser-tab", tabId=tab, queryPhrase="Bottom text", expect_ok=False, contains="'find' permission")
        ui_click("requestPermissions=", "#grant-btn")
        step("find-highlight-in-browser-tab", tabId=tab, queryPhrase="Bottom text", contains="1 result")
        step("evaluate-javascript", tabId=tab, code="return 1+1", expect_ok=False, contains="turned off")
        step("click-element", tabId=tab, ref="e9999", expect_ok=False, contains="stale")
        step("click-element", tabId=tab, ref=find("Go to page two"))
        step("wait-for", tabId=tab, urlIncludes="page2", timeoutMs=5000, contains="page2")
        step("get-page-snapshot", tabId=tab, contains="Second page")
        step("navigate-browser-tab", tabId=tab, action="back", contains="FC Test Page")
        step("navigate-browser-tab", tabId=tab, url="file:///etc/passwd", expect_ok=False, contains="Only http")
        step("open-browser-tab", url="javascript:alert(1)", expect_ok=False)
        step("capture-tab-screenshot", tabId=tab, expect_ok=False, contains="toolbar")
        step("hover-element", tabId=tab, selector="#later", contains="Hovering")
        step("get-recent-browser-history", searchQuery="127.0.0.1", contains="127.0.0.1")
        # second concurrent MCP session shares the browser
        mcp2 = Mcp(); e, t = mcp2.call("get-list-of-open-tabs"); results.append((not e and "FC Test" in t, "second session"))
        print("second session ok:", not e)
        # hostile local client: garbage on the socket must not take the host down
        g = RawClient()
        try: g.send(b"not json\n{\"id\":5}\n" + b"x" * 2_000_000)
        except OSError: print("host dropped the oversized client (expected)")
        g.close(); time.sleep(0.5)
        e, t = mcp.call("get-list-of-open-tabs"); results.append((not e, "host survives garbage")); print("host survives garbage:", not e)
        # framework-controlled input and a contenteditable editor
        rtab = int(mcp.call("open-browser-tab", url=f"http://127.0.0.1:{HPORT}/react.html")[1].rsplit(" ", 1)[1]); time.sleep(1)
        step("type-into-element", tabId=rtab, selector="#r", text="Grace")
        step("get-tab-web-content", tabId=rtab, contains="framework saw:Grace")
        step("type-into-element", tabId=rtab, selector="#ed", text="Hello editor")
        step("get-tab-web-content", tabId=rtab, contains="editor has:Hello editor")
        mcp.call("close-browser-tabs", tabIds=[rtab])
        # multi-line text in a rich editor, key-by-key typing, lazy-loaded content
        ttab = int(mcp.call("open-browser-tab", url=f"http://127.0.0.1:{HPORT}/typing.html")[1].rsplit(" ", 1)[1]); time.sleep(1)
        step("type-into-element", tabId=ttab, selector="#pm", text="First para\nSecond para\n\nFourth", contains="Typed")
        step("get-tab-web-content", tabId=ttab, contains="paras:4:First para|Second para||Fourth")
        step("type-into-element", tabId=ttab, selector="#combo", text="Py")
        step("get-tab-web-content", tabId=ttab, contains="value:Py closed")
        step("type-into-element", tabId=ttab, selector="#combo", text="Ty", typing="keys", keyDelayMs=20, contains="key by key")
        txt = step("get-tab-web-content", tabId=ttab, contains="combo keys:2 value:Ty open")
        results.append(("suggest:TypeScript" in txt, "keys typing opens suggestions"))
        step("type-into-element", tabId=ttab, selector="#combo", text="hon", append=True, typing="keys", contains="key by key")
        step("get-tab-web-content", tabId=ttab, contains="value:Tyhon")
        # the same in a background tab, where focus() fires no focus event (as in a window without OS focus)
        otab = int(mcp.call("open-browser-tab", url=f"http://127.0.0.1:{HPORT}/page2.html")[1].rsplit(" ", 1)[1]); time.sleep(1)
        step("type-into-element", tabId=ttab, selector="#fcombo", text="Tam", typing="keys", keyDelayMs=10, contains="key by key")
        txt = step("get-tab-web-content", tabId=ttab, contains="value:Tam open")
        print("   focus event came from:", "driver" if "focus:driver" in txt else "browser" if "focus:browser" in txt else "?")
        mcp.call("close-browser-tabs", tabIds=[otab])
        txt = step("get-tab-web-content", tabId=ttab)
        results.append(("Lazy item 11" not in txt and "Inner item 11" not in txt, "lazy content not loaded without loadAll"))
        print("   without loadAll, more items loaded:", "Lazy item 11" in txt)
        step("get-tab-web-content", tabId=ttab, loadAll=True, loadTimeoutMs=15000, contains="Lazy item 50")
        txt = step("get-page-snapshot", tabId=ttab, loadAll=True, contains="stopped changing")
        txt = step("get-tab-web-content", tabId=ttab, contains="Inner item 30")
        mcp.call("close-browser-tabs", tabIds=[ttab])
        ftab = frame_steps(m, mcp, step, ui_click, results)
        more_steps(mcp, step, results)
        if PART == "all": pdf_steps(m, mcp, step, results)
        # options page: user allows all sites and switches on Run JavaScript (trusted clicks)
        ui_click("options.html", "#allow-all-sites")
        ui_click("options.html", 'input[data-tool-id="evaluate-javascript"] + .slider')
        for _ in range(20):
            e, t = mcp.call("evaluate-javascript", tabId=tab, code="return 0")
            if "turned off" not in t: break
            time.sleep(0.3)
        print("evaluate enabled:", "turned off" not in t)
        step("evaluate-javascript", tabId=tab, code="return document.title + ' ' + (1+1)", contains="FC Test Page 2")
        # Claude may switch tools on and off itself (the user's choice), except the switch that allows it
        step("extension-settings", contains="on   evaluate-javascript")
        step("extension-settings", toolId="evaluate-javascript", enabled=False, contains="is now off")
        step("evaluate-javascript", tabId=tab, code="return 1", expect_ok=False, contains="turned off")
        step("extension-settings", toolId="evaluate-javascript", enabled=True, contains="is now on")
        step("evaluate-javascript", tabId=tab, code="return 40+2", contains="42")
        step("extension-settings", toolId="change-settings", enabled=False, expect_ok=False, contains="Only the user")
        step("extension-settings", toolId="no-such-tool", enabled=True, expect_ok=False, contains="No such tool switch")
        step("evaluate-javascript", tabId=tab, code="throw new Error('boom')", contains="boom")
        frame_steps_after_allow_all(m, mcp, step, ui_set_deny, ftab, results)
        if PART == "all": pdf_steps_after_allow_all(m, mcp, step, results)
        if PART == "all": last_steps()
    except PartDone:
        pass
    except Exception:
        import traceback; traceback.print_exc()
        results.append((False, "test aborted"))
    finally:
        try: m.s.settimeout(15); m.cmd("Marionette:Quit", {"flags": ["eForceQuit"]})
        except Exception: pass
        try: ff.wait(10)
        except Exception: ff.kill()
    if os.environ.get("KEEP_TMP") == "1" or not SCRATCH_TOOLS:
        print("test files left in", S)
    else:
        subprocess.run(["scratch-rm", S, SCRATCH_LABEL])
    print("\nSUMMARY:", sum(ok for ok, _ in results), "/", len(results), "passed")
    for ok, n in results:
        if not ok: print("  failed:", n)
    return 0 if results and all(ok for ok, _ in results) else 1

if __name__ == "__main__":
    sys.exit(main())
