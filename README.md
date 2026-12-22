# Firefox Claude

Lets Claude Code sessions on this machine read and drive Firefox: tabs, history, page text, an element list with refs,
and clicking, typing, keys, select, scroll, wait and screenshots.

A personal, hardened fork of [eyalzh/browser-control-mcp](https://github.com/eyalzh/browser-control-mcp) (MIT), the
code behind the "Firefox Control" connector. See [SECURITY-REVIEW.md](SECURITY-REVIEW.md) for what changed and why.

A personal project, shared as is: tested on Linux and Windows, no support promised. Not affiliated with Mozilla or
Anthropic.

## How it fits together

```
Claude Code session ──stdio (MCP)──▶ mcp-server/dist/server.js       (one per session, started by Claude Code)
                                         │ Linux: unix socket /run/user/<uid>/firefox-claude/browser.sock (0600)
                                         │ Windows: named pipe \\.\pipe\firefox-claude-<user>
                                         ▼
                                     mcp-server/dist/native-host.js  (started by Firefox, exits with it)
                                         │ native messaging (stdin/stdout)
                                         ▼
                                     Firefox extension ── injects dist/driver.js into tabs on granted sites
```

Nothing listens on the network, and there is no secret to copy. There is no daemon to run either: each process is
started on demand by its parent and exits with it.

## Install

Needs Node 22+ and Firefox 128+.

```sh
./install.sh                                              # Linux
powershell -ExecutionPolicy Bypass -File .\install.ps1    # Windows
```

The script:
1. Builds the MCP server and the extension (`npm ci --ignore-scripts`).
2. Registers the native messaging host: `~/.mozilla/native-messaging-hosts/firefox_claude.json` on Linux,
   `HKCU\Software\Mozilla\NativeMessagingHosts\firefox_claude` on Windows.
3. Adds the user-scope MCP server `firefox-claude` to Claude Code, replacing only an earlier entry of that name.
   Set `SKIP_CLAUDE=1` to skip this step.

The Windows path is tested on Windows Server 2025 with Firefox 162 (installer under Windows PowerShell 5.1 and
PowerShell 7, then the whole end-to-end test over the named pipe).

Then load the extension in Firefox:

- **Temporary (until Firefox restarts):** open `about:debugging#/runtime/this-firefox`, click **Load Temporary
  Add-on…** and pick `firefox-extension/manifest.json`.
- **Permanent:** release Firefox only installs signed add-ons. Sign it as an *unlisted* add-on (signed for you, not
  published on AMO) with your AMO API keys:
  `npx web-ext sign --channel=unlisted --source-dir firefox-extension --api-key … --api-secret …`, then install the
  `.xpi` it produces.

Open the extension's options page to check the connection status, allow sites, switch tools on or off, keep a domain
deny list, and see the audit log. Claude can also switch tools on or off itself with `extension-settings` (for example
Run JavaScript after an add-on reload reset it); turn off **Change settings** on the options page to stop that.
Site access and the deny list stay yours.

## Using it

Restart Claude Code after installing. Typical flow:
`get-list-of-open-tabs` → `get-page-snapshot` (lists elements as `[e12] button "Sign in"`) → `click-element ref=e12`
/ `type-into-element` / `press-key` → snapshot again.

- Pages that load more as you scroll (profiles, feeds, long lists): pass `loadAll: true` to `get-tab-web-content` or
  `get-page-snapshot`. It scrolls the page and its scrollable panels until nothing new appears (capped by
  `loadTimeoutMs`, default 10 s), puts the scroll positions back, then reads. Add `clickMore: true` for lists that
  grow only when a "Show more" / "Load more" / "See all" button is clicked: it clicks such buttons (never links,
  form submits or "Show less"; at most 30 clicks) and says which.
- Iframes: the snapshot lists each visible iframe as a frame (`[e5] iframe "Composer" (frame f1, listed below)`),
  then that frame's elements with refs like `[f1.e3]`, frames inside frames too. Action tools take those refs as
  they are; with a `selector`, or for `get-tab-web-content`, `evaluate-javascript` and `wait-for`, pass
  `frame: "f1"`. Each frame needs its own site granted and off the deny list: frames on other sites are named but
  not read, and acting on one asks you for that site.
- PDFs open in Firefox's viewer: `get-tab-web-content` returns the text with `[Page 3 of 12]` markers and the page
  count. Read a long one in parts with `pages: "3-7"` (or `"3-"`), or with `offset`. The other page tools don't work
  there; `capture-tab-screenshot` does. See [PDFs](#pdfs) for what can't be read.
- `get-page-snapshot` with `ref` or `selector` lists only what is inside that element. Native `<select>`s a page
  hides behind a custom dropdown are marked "(visually hidden)" and left out of `viewportOnly` lists.
- Every tool refuses an argument it does not take, so a misspelt option is an error rather than ignored.
- After rebuilding the extension (`npm run build` in `firefox-extension/`), `reload-extension` reloads the add-on
  in Firefox and reports whether its settings survived; a changed MCP server still needs `/mcp` in Claude Code.
- `type-into-element` turns newlines into new paragraphs in rich editors (ProseMirror and the like) by sending Enter
  between lines. For autocomplete and combobox fields that ignore a value set all at once, pass `typing: "keys"`: one
  keydown/keypress/input/keyup per character, `keyDelayMs` apart (default 30, up to 2000 characters).

The first time Claude touches a site, a Firefox tab asks you to allow it. Screenshots need a click on the toolbar
button on that tab, unless you chose **Allow all sites**. **Run JavaScript** is off until you turn it on.

### JavaScript dialogs

`alert`, `confirm`, `prompt` and "Leave page?" dialogs are browser chrome, not page content: snapshots and
screenshots don't show them, and the page's scripts are paused until someone answers. On granted sites a small hook
(`dialog-main.ts` in the page's own world, `dialog-hook.ts` beside it) reports each dialog, so:

- Every tab tool (snapshot, screenshot, evaluate, click, type, keys, navigate, ...) refuses at once while one is
  open, with `dialog open: alert "Please enter a title" ...`, instead of timing out. An action that makes the page
  open one returns that error itself.
- Firefox gives extensions no way to press the buttons of a dialog that is showing. Claude asks you to click it, or
  calls `handle-dialog` with `action: "reload"` (reloads the page, losing anything typed).
- To answer dialogs itself, Claude arms the answer before the action that raises them: `dialog: "accept"|"dismiss"`
  (and `dialogText` for a prompt) on click, type, press-key, select, set-checkbox, evaluate and navigate, or
  `handle-dialog` with `action: "accept"|"dismiss"` for the next dialog in that tab. The dialog then never shows,
  and the result lists its text. With `accept`, navigate skips the page's "Leave page?" prompt.
- **Auto-dismiss alerts** (options page, off by default) closes `alert()` dialogs without showing them, only in tabs
  Claude has worked in, and reports their text with the next result.

It does not see dialogs on pages that loaded before their site was granted (until Claude next acts on the tab), or
`alert()` called from a script the page built in a fresh iframe before the hook ran there.

### PDFs

Firefox keeps add-ons out of its PDF viewer, so the add-on downloads the tab's address again, with your cookies, and
extracts the text itself with a bundled [pdf.js](https://github.com/mozilla/pdf.js) (Apache-2.0). The site needs your
grant like any page. The PDF stays in memory until the tab moves on or closes, or 3 minutes after the last read. What
can't be read, each with an error that says why:

- Scanned PDFs without text, PDFs that need a password, and PDFs over 50 MB.
- Addresses that don't give the PDF a second time: results of a form, one-time links, an expired sign-in.
- `file:` and `blob:` tabs, and private windows.
- PDFs inside a page (iframes): open the PDF's own address in a tab.

A tab in a container has its own sign-ins. For a PDF there, the add-on opens a tab of its own in the same container, in
the background, downloads the PDF from it and closes it again, so you may see a tab come and go. This takes the
`cookies` permission, which Firefox requires for opening a tab in a container; the add-on never reads cookies itself.

### Uploading files

`upload-file` puts local files into an `<input type="file">` (snapshot role `file-input`), as if the user had picked
them: `{tabId, ref | selector, path}`, where `path` is an absolute path, or a list of them for an input with
`multiple`. The page's scripts see ordinary `File` objects and get `input` and `change` events. A file that the
input's `accept` attribute does not cover is still uploaded, with a warning in the result.

The MCP server reads the file itself, so the limits are set in its environment (the `env` of the `firefox-claude`
entry in Claude Code's MCP config):

- `FIREFOX_CLAUDE_UPLOAD_ROOTS`: the folders files may come from, separated by `:` (`;` on Windows). Default: your
  home folder. Below a root, no part of the path may start with `.`, so `~/.ssh`, `~/.config`, `~/.mozilla`,
  `~/.claude` and dot files like `~/.netrc` are refused. Symlinks are resolved first, so a link to such a file is
  refused too. On Windows, anything inside `AppData` is refused as well.
  To allow something inside a dot-directory, list that folder itself as a root.
- `FIREFOX_CLAUDE_UPLOAD_MAX_BYTES`: the total size of the files in one call. Default 10 MB (10485760). The
  extension holds at most 64 MB of pending upload data, whatever this says.

Files travel to the extension in pieces of 576 KB (a native message to Firefox can be at most 1 MB), and the
extension puts them together before handing them to the page. The audit log lists the file names and sizes. The tool
has its own switch on the options page ("Upload files").

### Your password manager's sign-in prompt

Some password managers show a "Sign in" pill at the top or bottom of a page. It belongs to another add-on, so
snapshots don't list it and `click-element` can't reach it. `click-password-manager-prompt` (`{tabId}`) presses it for
you, with a real mouse click. It supports one prompt (the element `com-1password-uso`), on Linux with KDE Plasma 6 on
Wayland; anywhere else it refuses. It needs `python3` and an account that may write to `/dev/uinput`
(which also lets any other program of yours press keys and move the mouse; don't open it up just for this).

It is **off by default**: turn on "Press the password manager's sign-in prompt" on the options page. A press brings the
tab and window to the front, briefly marks the window title, and moves your mouse pointer. If anything is not as
expected (another window or a permission panel in front, the prompt moved, you moved the mouse), it presses nothing
and says why. It presses what is there: with several logins the first one, and while the password manager is locked
the pill asks you to unlock it. Claude sees neither the login nor which one it was.

`FIREFOX_CLAUDE_PROMPT_DRY_RUN=1` in the MCP server's environment does everything except the press: a good first try.

`evaluate-javascript` code runs in the extension's content-script world: it shares the DOM, but the page's own
functions and variables (say a `SubmitGuide()` that a `javascript:` link calls) are only reachable as
`window.wrappedJSObject.SubmitGuide()`.

Limits: events are script-generated (`isTrusted = false`), so a few sites ignore them. Firefox does not allow
scripting `about:` pages or addons.mozilla.org.

## Test

```sh
python3 -I tests/e2e.py                     # private test socket
DEFAULT_SOCKET=1 python3 -I tests/e2e.py    # the real socket path (only while your own Firefox doesn't have the add-on loaded)
```

To save time, run its four parts side by side, each with its own lane: `E2E_LANE=1 E2E_PART=pdf`, and likewise `pages`,
`dialogs` and `tools`.

Starts a headless Firefox with a throwaway profile and the add-on loaded temporarily, runs the real MCP server
against local test pages, and checks every tool, including the permission prompts and JavaScript dialogs (the test
answers dialogs through WebDriver, as the user would). Your running Firefox is not touched. The test is Linux-only.
When the autoload setup (`autoload/`) is installed into Firefox, it has already loaded the add-on from this folder in
the test profile too, and the test uses that copy; run from another checkout (a git worktree), the test removes
that copy from its own profile and loads its checkout's add-on instead. WebDriver accepts "Leave page?" prompts by itself, so the
"Stay on page" path is not covered. `KEEP_TMP=1` keeps the test's temporary profile and logs.

`python3 -I tests/press_kwin.py [SCALE]` tests `click-password-manager-prompt` with real clicks in a virtual KDE
desktop of its own (needs `kwin_wayland`); in the end-to-end test a stand-in plays the desktop. Neither uses your mouse.

## Layout

- `common/`: wire types shared by both sides
- `mcp-server/`: `server.ts` (MCP tools), `browser-bridge.ts` (socket client), `native-host.ts` (Firefox-side relay),
  `upload.ts` (path checks and chunking for upload-file), `press-prompt.ts` + `press-prompt.py` (the desktop side of
  click-password-manager-prompt)
- `firefox-extension/`: `background.ts`, `native-client.ts`, `message-handler.ts` (commands and permission checks),
  `driver.ts` (in-page actions), `uploads.ts` (upload staging), `prompt-press.ts` + `prompt-driver.ts` (finding and watching the
  password manager's prompt), `pdf-reader.ts` (text of PDF tabs), `container-fetch.ts` + `pdf-helper.ts` (downloading one in
  its container),
  `dialogs.ts` + `dialog-hook.ts` + `dialog-main.ts` (JavaScript dialogs), options page
