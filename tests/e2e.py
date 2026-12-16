#!/usr/bin/env python3
"""End-to-end test: headless Firefox (temp profile) + temporary add-on + real MCP server."""
import json, os, tempfile, socket, subprocess, sys, time, threading, http.server, functools

HERE = os.path.dirname(os.path.abspath(__file__))
S = tempfile.mkdtemp(prefix="firefox-claude-e2e-")
# Profile and logs live in S for the run only. On this machine scratch-mk/scratch-rm (the delete guard's
# sanctioned tools) mark the folder and remove it at the end; elsewhere it is left and its path printed.
SCRATCH_LABEL = "firefox-claude-e2e"
SCRATCH_TOOLS = all(subprocess.run(["which", t], capture_output=True).returncode == 0 for t in ("scratch-mk", "scratch-rm"))
if SCRATCH_TOOLS:
    SCRATCH_TOOLS = subprocess.run(["scratch-mk", S, SCRATCH_LABEL], capture_output=True).returncode == 0
REPO = os.path.dirname(HERE)
# DEFAULT_SOCKET=1 exercises the real, environment-independent socket path (do not run while your own
# Firefox has the extension loaded: the test browser would then refuse to take over).
USE_DEFAULT = os.environ.get("DEFAULT_SOCKET") == "1"
SOCK = f"/run/user/{os.getuid()}/firefox-claude/browser.sock" if USE_DEFAULT else os.path.join(os.environ.get("XDG_RUNTIME_DIR", "/tmp"), "firefox-claude-e2e", "test.sock")
OVERRIDE = {} if USE_DEFAULT else {"FIREFOX_CLAUDE_SOCKET": SOCK}

PROFILE = tempfile.mkdtemp(prefix="profile-", dir=S)
MPORT = 28291
HPORT = 28292

def serve(host="127.0.0.1"):
    h = functools.partial(http.server.SimpleHTTPRequestHandler, directory=os.path.join(HERE, "site"))
    http.server.ThreadingHTTPServer((host, HPORT), h).serve_forever()

class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *a): pass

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
        env = dict(os.environ, **OVERRIDE, **(extra_env or {}))
        self.p = subprocess.Popen(["node", f"{REPO}/mcp-server/dist/server.js"], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, text=True)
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
        ustep(mcp, "upload-file", tabId=u, selector="#one", path=small, expect_ok=False, contains="outside the allowed upload folders")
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
    ff = subprocess.Popen(["firefox", "--headless", "--marionette", "--no-remote", "-profile", PROFILE, "about:blank"],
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
            print("addon:", m.cmd("Addon:Install", {"path": f"{REPO}/firefox-extension", "temporary": True}))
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
            if os.path.exists(SOCK): break
            time.sleep(0.2)
        print("socket exists:", os.path.exists(SOCK), oct(os.stat(SOCK).st_mode & 0o777) if os.path.exists(SOCK) else "")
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
        g = socket.socket(socket.AF_UNIX); g.connect(SOCK)
        try: g.sendall(b"not json\n{\"id\":5}\n" + b"x" * 2_000_000)
        except BrokenPipeError: print("host dropped the oversized client (expected)")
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
        dialog_steps(m, mcp, step, ui_click, results)
        upload_steps(mcp, results)
        # Reload the add-on itself (item 11): it comes back with its settings, and tabs opened before still work.
        step("reload-extension", contains="Settings kept", max_s=20)
        step("extension-settings", contains="on   evaluate-javascript")
        step("evaluate-javascript", tabId=tab, code="return 6*7", contains="42")
        step("get-page-snapshot", tabId=tab, contains="textbox")
        step("activate-browser-tab", tabId=tab)
        step("capture-tab-screenshot", tabId=tab, contains="<image")
        step("close-browser-tabs", tabIds=[tab])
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

if __name__ == "__main__":
    main()
