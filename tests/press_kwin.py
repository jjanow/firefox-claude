#!/usr/bin/env python3
"""click-password-manager-prompt for real, in a virtual KDE desktop of its own: kwin_wayland --virtual, a Wayland
Firefox, the stand-in password manager and press-prompt.py, with only its virtual mouse replaced (kwin_press_helper.py).

    python3 -I tests/press_kwin.py [SCALE]      (E2E_LANE as for e2e.py)

Private D-Bus session, runtime and config directories: the desktop you are using is neither seen nor touched.
Needs kwin_wayland and dbus-run-session (Plasma 6)."""
import json, os, subprocess, sys, threading, time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
if not sys.platform.startswith("linux"): sys.exit("press_kwin.py needs Linux with KDE Plasma 6")
if "PRESS_KWIN_DISPLAY" not in os.environ:
    # Outer half: make the private directories, then run this file again on a bus of its own.
    import e2e
    conf = os.path.join(e2e.S, "bus.conf")
    with open(conf, "w") as f:  # no service directories: nothing gets started on this bus
        f.write('<busconfig><type>session</type><listen>unix:tmpdir=/tmp</listen><auth>EXTERNAL</auth><policy context="default">'
                '<allow send_destination="*" eavesdrop="true"/><allow eavesdrop="true"/><allow own="*"/></policy></busconfig>')
    env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY", "DBUS_SESSION_BUS_ADDRESS")}
    for var, name in (("XDG_RUNTIME_DIR", "run"), ("XDG_CONFIG_HOME", "config"), ("XDG_CACHE_HOME", "cache"), ("XDG_DATA_HOME", "data")):
        env[var] = os.path.join(e2e.S, name); os.mkdir(env[var], 0o700)
    env.update(PRESS_KWIN_DISPLAY="wl-press")
    code = 1
    try: code = subprocess.run(["timeout", "-k", "5", "150", "dbus-run-session", f"--config-file={conf}", "--", sys.executable, "-I", *sys.argv], env=env).returncode
    finally:
        if e2e.SCRATCH_TOOLS and os.environ.get("KEEP_TMP") != "1": subprocess.run(["scratch-rm", e2e.S, e2e.SCRATCH_LABEL])
        else: print("test files left in", e2e.S)
    sys.exit(code)

import e2e
import kwin_press_helper
SCALE = sys.argv[1] if len(sys.argv) > 1 else "1"
RUN, DISPLAY = os.environ["XDG_RUNTIME_DIR"], os.environ["PRESS_KWIN_DISPLAY"]
TOOL = "click-password-manager-prompt"
HELPER = os.path.join(e2e.HERE, "kwin_press_helper.py")

def main():
    results = []
    def check(name, ok, note=""):
        results.append(ok); print("PASS" if ok else "FAIL", f"[scale {SCALE}]", name, "\n   ", str(note).splitlines()[0][:200], flush=True)
    kwin = subprocess.Popen(["kwin_wayland", "--virtual", "--width", "1600", "--height", "1000", "--scale", SCALE, "--socket", DISPLAY,
                             "--no-lockscreen", "--no-global-shortcuts"], env=dict(os.environ, KWIN_WAYLAND_NO_PERMISSION_CHECKS="1", KWIN_COMPOSE="Q"),
                            stdout=subprocess.DEVNULL, stderr=open(os.path.join(RUN, "kwin.log"), "w"))
    for _ in range(100):
        if os.path.exists(os.path.join(RUN, DISPLAY)): break
        time.sleep(0.1)
    threading.Thread(target=e2e.serve, daemon=True).start()
    with open(os.path.join(e2e.PROFILE, "user.js"), "w") as f:
        f.write(f'user_pref("marionette.port", {e2e.MPORT});\nuser_pref("browser.shell.checkDefaultBrowser", false);\n'
                'user_pref("datareporting.policy.dataSubmissionEnabled", false);\nuser_pref("extensions.webextOptionalPermissionPrompts", false);\n')
    ff = subprocess.Popen([e2e.FIREFOX, "--marionette", "--no-remote", "-profile", e2e.PROFILE, "about:blank"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          env=dict(os.environ, **e2e.OVERRIDE, WAYLAND_DISPLAY=DISPLAY, MOZ_ENABLE_WAYLAND="1", GDK_BACKEND="wayland", MOZ_REMOTE_ALLOW_SYSTEM_ACCESS="1"))
    try:
        m = e2e.Marionette(e2e.MPORT)
        m.cmd("WebDriver:NewSession", {"unhandledPromptBehavior": "ignore"})
        if e2e.autoloaded_addon(m) not in (None, f"file://{e2e.REPO}/firefox-extension/"): e2e.remove_addon(m)
        if not e2e.autoloaded_addon(m): m.cmd("Addon:Install", {"path": f"{e2e.REPO}/firefox-extension", "temporary": True})
        m.cmd("Addon:Install", {"path": f"{e2e.HERE}/prompt-addon", "temporary": True})
        for _ in range(50):
            if os.path.exists(e2e.SOCK): break
            time.sleep(0.2)
        mcp = e2e.Mcp({"FIREFOX_CLAUDE_PROMPT_HELPER": HELPER})
        kw = kwin_press_helper.press_prompt.KWin()

        def chrome(script, *args):
            m.cmd("Marionette:SetContext", {"value": "chrome"})
            try: return m.cmd("WebDriver:ExecuteScript", {"script": script, "args": list(args)})["value"]
            finally: m.cmd("Marionette:SetContext", {"value": "content"})
        def switch(part):
            for h in m.cmd("WebDriver:GetWindowHandles"):
                m.cmd("WebDriver:SwitchToWindow", {"handle": h})
                if part in m.cmd("WebDriver:GetCurrentURL")["value"]: return h
            raise RuntimeError(f"no tab with {part}")
        base = f"http://127.0.0.1:{e2e.HPORT}/prompt.html"
        t = int(mcp.call("open-browser-tab", url=base)[1].rsplit(" ", 1)[1]); time.sleep(1.5)
        mcp.call("extension-settings", toolId="press-password-prompt", enabled=True)
        mcp.call("get-page-snapshot", tabId=t); time.sleep(1)
        switch("requestUrl=")
        el = m.cmd("WebDriver:FindElement", {"using": "css selector", "value": "#grant-btn"})["value"]
        m.cmd("WebDriver:ElementClick", {"id": list(el.values())[0]}); time.sleep(1)
        switch("prompt.html")
        last = [0.0]
        def press(kind, before=lambda: None):
            time.sleep(max(0, 5.2 - (time.time() - last[0])))
            mcp.call("navigate-browser-tab", tabId=t, url=f"{base}?prompt={kind}&n={time.time()}"); time.sleep(0.5)
            before(); t0 = time.time()
            err, txt = mcp.call(TOOL, tabId=t); last[0] = time.time()
            page = mcp.call("get-tab-web-content", tabId=t)[1]
            return err, "sign-in trusted:true" in page, "not pressed" in page, f"({last[0] - t0:.1f}s) {txt}"
        def pressed(name, *a):
            err, yes, _, note = press(*a); check(name, not err and yes, note)
        def refused(name, contains, *a):
            err, _, no, note = press(*a); check(name, err and no and contains in note, note)

        pressed("window at its normal size, prompt at the top", "top")
        chrome("window.maximize()"); time.sleep(1)
        pressed("maximized, prompt at the bottom", "bottom")
        for zoom in (1.5, 0.8):
            pressed(f"page zoom {zoom}", "top", lambda: (chrome("gBrowser.selectedBrowser.fullZoom = arguments[0]", zoom), time.sleep(0.5)))
        chrome("gBrowser.selectedBrowser.fullZoom = 1; window.restore()"); time.sleep(1)
        # A permission panel over the prompt: KWin does not report it, Firefox's own events do.
        panel = """PopupNotifications.show(gBrowser.selectedBrowser, "x-test", "Allow this?".repeat(20), "default-notification-icon",
            {label: "Allow", accessKey: "A", callback() {}}, [], {persistent: true})"""
        err, _, no, note = press("top", lambda: (chrome(panel), time.sleep(1.5)))
        box = chrome("const b = document.getElementById('notification-popup').getBoundingClientRect(); const c = gBrowser.selectedBrowser.getBoundingClientRect(); return [b.left, b.right, b.top, b.bottom, c.left + c.width / 2, c.top + 48]")
        check("the panel does cover the spot", box[0] < box[4] < box[1] and box[2] < box[5] < box[3], box)
        check("permission panel over the prompt", err and no and "did not see the mouse pointer" in note, note)
        chrome("PopupNotifications.getNotification('x-test', gBrowser.selectedBrowser)?.remove()"); time.sleep(0.5)
        # The same panel, opened after the pointer first arrived.
        hold = os.path.join(RUN, "hold")
        def open_late():
            while not os.path.exists(hold + "ing"): time.sleep(0.02)
            chrome(panel); time.sleep(1); os.rename(hold + "ing", hold + "-done")
        open(hold, "w").close(); late = threading.Thread(target=open_late, daemon=True)
        refused("permission panel that opens under the pointer", "did not see the mouse pointer", "top", late.start)
        chrome("PopupNotifications.getNotification('x-test', gBrowser.selectedBrowser)?.remove()"); time.sleep(0.5)
        # Firefox ignores a panel's buttons at first (the helper's ARRIVAL_MAX_AGE_S relies on it), then takes them.
        chrome("window.maximize()"); time.sleep(1)
        mouse = kwin_press_helper.FakeInput(None)
        chrome("""const p = document.getElementById("notification-popup"); window.fc = {};
            p.addEventListener("popupshowing", () => { fc.shown = Date.now(); });
            p.addEventListener("click", (e) => { fc.clicked = Date.now(); fc.on = e.target.localName + "." + e.target.className; }, true);""")
        # Firefox waits 500 ms unless the user changed it; WebDriver turns that off, so put it back.
        chrome("Services.prefs.setIntPref('security.notification_enable_delay', 500)")
        answers = []
        for wait in (0, 0.2, 2):
            chrome("window.fc.allowed = false; fc.clicked = 0;" + panel.replace("callback() {}", "callback() { window.fc.allowed = true; }").replace(".repeat(20)", ""))
            spot = None
            while not spot:
                spot = chrome("const n = document.querySelector('#notification-popup popupnotification'); const b = n && n.button; if (!b) return null; const r = b.getBoundingClientRect(); return r.width ? [r.left + r.width / 2, r.top + r.height / 2] : null")
            time.sleep(wait); mouse.click(*spot); time.sleep(0.6)
            r = chrome("return [fc.clicked ? fc.clicked - fc.shown : null, fc.allowed, fc.on, Services.prefs.getIntPref('security.notification_enable_delay')]"); print("   panel click:", r)
            answers.append(r)
            chrome("PopupNotifications.getNotification('x-test', gBrowser.selectedBrowser)?.remove()"); time.sleep(0.5)
        check("a panel's Allow button is dead at first, then works", any(a[0] and a[0] < 500 for a in answers) and all(a[1] == (a[0] >= 500) for a in answers if a[0]), answers)
        chrome("window.restore()"); time.sleep(1)
        # Another window in front: ours is brought forward. One that stays above: refused.
        m.cmd("WebDriver:NewWindow", {"type": "window", "focus": True}); time.sleep(2)
        switch("prompt.html")
        pressed("another window was in front", "top")
        mark = kwin_press_helper.press_prompt.KWIN_SCRIPT
        kwin_press_helper.press_prompt.KWIN_SCRIPT = mark.replace("const v =", "for (const w of all) if (String(w.caption).indexOf('FC Prompt') < 0) { w.keepAbove = true; w.frameGeometry = {x: 0, y: 0, width: v0.width, height: v0.height}; }\n  const v =").replace("const all =", "const v0 = workspace.virtualScreenGeometry;\n  const all =")
        kw.ask(); time.sleep(1)
        refused("a window that stays above covers the prompt", "another window covers the prompt", "top")
    except Exception:
        import traceback; traceback.print_exc(); results.append(False)
    finally:
        for p in (ff, kwin):
            p.terminate()
            try: p.wait(15)
            except subprocess.TimeoutExpired: p.kill()
    print(f"SUMMARY [scale {SCALE}]: {sum(results)} / {len(results)} passed")
    return 0 if all(results) else 1

if __name__ == "__main__":
    # The outer half made the temporary folder and removes it; this half's own (from importing e2e) goes here.
    try: code = main()
    finally:
        if e2e.SCRATCH_TOOLS: subprocess.run(["scratch-rm", e2e.S, e2e.SCRATCH_LABEL])
    sys.exit(code)
