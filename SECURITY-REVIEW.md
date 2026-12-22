# Security review of upstream browser-control-mcp 1.5.2

Reviewed: [eyalzh/browser-control-mcp](https://github.com/eyalzh/browser-control-mcp) at `e53f0e5` ("Bump to 1.5.2"),
the code behind the "Firefox Control" connector. All source files were read in full. Dependencies were checked with `npm audit`.

## Findings in upstream, and what this fork does about them

### 1. Any website can connect to the MCP server's WebSocket (high)

The MCP server listens on `ws://127.0.0.1:8089` and accepts every connection. It does not check `Origin` and has no
handshake. Any local process can connect. So can a web page you visit, unless the browser's local-network protections
block page-to-localhost connections (Firefox has been rolling these out; their coverage varies by version and
settings). Either one can:

- **Take over the channel.** Each new connection replaces `this.ws`, so the real extension is cut off.
- **Read every command Claude sends** (signed, not encrypted): URLs to open, history search terms, find phrases.
- **Inject text into Claude's context.** Error messages from the "extension" are accepted without a signature
  (`isErrorMessage` is checked before the HMAC), and their text is returned to Claude as the tool result. That is a
  direct prompt-injection path.
- **Crash the server** with one message: `JSON.parse` on malformed input, or an error for an unknown `correlationId`
  (non-null assertion on a missing map entry), throws inside the socket handler.

**Fix:** the WebSocket is gone. The extension talks to a native messaging host that Firefox starts (only for the
extension id listed in the host manifest). MCP servers reach that host over a unix socket in a 0700 directory, with
the socket itself at 0600. Nothing listens on the network. The host and the MCP server both parse defensively, cap
message sizes and in-flight requests, and drop unknown ids.

### 2. Weak message-authentication details (low)

The HMAC comparison is not constant-time, there is no replay protection, and correlation ids come from
`Math.random()`. Moot after fix 1: there is no shared secret any more. Ids are `crypto.randomUUID()`.

### 3. Secret handling (low)

The shared secret is shown on the options page and pasted into the MCP client config as `EXTENSION_SECRET`. Removed
with the WebSocket.

### 4. Vulnerable dependencies (high, 1 critical)

`npm audit` on the MCP server reported 11 vulnerabilities: `@modelcontextprotocol/sdk` <= 1.31, `hono`,
`@hono/node-server`, `ip-address`/`express-rate-limit`, `ws`, `zod` and others. The extension's dev tooling had
`axios`, `@babel/core` and `glob` advisories. Most of the server ones affect the SDK's HTTP transport, which stdio use
does not touch, but they were updated anyway.

**Fix:** SDK 1.32.2, zod 4.6.7, `ws` dropped, jest/nx dropped. `npm audit` reports 0 vulnerabilities in both packages.
Installs use `--ignore-scripts`.

### 5. Page content flows into the model unmarked (inherent)

Page text, link text and titles are written by the site, and a page can contain instructions aimed at the AI.
Upstream returns it unmarked. **Mitigation:** content-bearing tool results now start with a note that the content is
untrusted data. This is not a guarantee. The real limits are the per-site grants, the deny list and the per-tool switches.

### Kept from upstream (good)

- Page access needs a per-site optional host permission that the user grants in a Firefox prompt.
- Domain deny list, per-tool on/off switches, audit log.
- Screenshots need a toolbar click on that tab (activeTab), unless the user grants all sites.
- `executeScript` code strings only interpolate numbers (`Number(offset)`), so there is no injection there.
- The options page builds the DOM with `textContent` (no `innerHTML` with data), and its buttons check `event.isTrusted`.

## New surface added by this fork, and how it is limited

- **Page interaction** (click, type, keys, select, checkbox, hover, scroll, wait): runs only on sites the user has
  granted, and never on deny-listed sites. It is a separate tool switch ("Interact with pages"). A visible "Claude is
  using this tab" badge and an element outline appear while it acts.
- **Password fields:** snapshots never include their values.
- **JavaScript evaluation:** off by default. Granted sites only.
- **Navigation:** `http`/`https` only (no `javascript:`, `file:`, `data:` or `about:`). The deny list is checked
  before loading.
- **Option-page deep links** (`?requestUrl=`, `?requestPermissions=`): accept only http(s) origins and the `find`
  permission. Granting still needs the user's click in Firefox's own prompt.
- **Dialog hook** (`dialog-main.js` in the page's own world, `dialog-hook.js` in the content-script world): runs
  at `document_start` in every frame of every granted site, registered with `contentScripts.register` for exactly
  the granted origins (re-registered when grants change), plus on demand into tabs Claude acts on. It needs the
  `scripting` API permission (for injecting into the page's world in tabs that were already open), which gives no
  site access by itself. The page-world half has no privileges; it only wraps `alert`/`confirm`/`prompt` and talks
  to the content-script half through DOM events with fixed names. A page can see and fake those events, which only
  changes what Claude is told about that tab's dialogs, or what one of its own dialogs returns. Dialog text is page
  content: it is capped at 500 characters, marked as untrusted in results, hidden on deny-listed sites, and dialogs
  are only answered automatically when Claude asked for it in that call, armed it for that tab, or the user turned
  on **Auto-dismiss alerts** (alerts only, tabs Claude has worked in only).
- **File upload** (`upload-file`): the only tool that sends local data to websites. The risk is a page (or other
  untrusted content) talking Claude into uploading a private file to a site. Limits: the MCP server reads the file,
  not the extension, and only an absolute path that resolves (after symlinks) to a regular file under an allowed
  folder (default the home folder; `FIREFOX_CLAUDE_UPLOAD_ROOTS` changes it), with no path component below that
  folder starting with `.` (so `~/.ssh`, `~/.gnupg`, `~/.config`, `~/.mozilla`, `~/.claude`, `~/.agents` and dot
  files are out), up to a total size (10 MB by default, `FIREFOX_CLAUDE_UPLOAD_MAX_BYTES`). The size is checked on
  the opened file descriptor, so what is sent is what was checked. On the extension side it is a page command
  (site grant and deny list, like typing), has its own tool switch ("Upload files", on by default), and is
  audit-logged with file names and sizes (never content). Only the base name reaches the page. Data arrives first as
  `upload-chunk` commands that only stage bytes in the background page's memory (no page access; 64 MB total, 40
  uploads, 2-minute expiry) and are not audit-logged one by one; nothing reaches a page until `upload-file` passes
  the checks. Ordinary documents in the home folder (tax papers, ID scans) are still reachable: narrow
  `FIREFOX_CLAUDE_UPLOAD_ROOTS` to, say, `~/Uploads` if that matters, or switch the tool off.
- **Claude changes its own tool switches** (`extension-settings`, the author's choice, 2026-12-14): Claude can list the
  tool switches and turn any of them on or off, Run JavaScript included, without the user touching the options page.
  This removes a barrier: a page that talks Claude into it (prompt injection) can get a powerful tool switched on.
  Limits: it covers only the per-tool switches; site grants (which need the user's click in a permission tab), the
  deny list and the **Change settings** switch itself stay the user's. Each change is in the activity log with the
  switch name and new state. Turning **Change settings** off on the options page restores the old rule.
- **Iframes** (2026-12-14): snapshots and actions reach into iframes. Each frame is checked like a page, for its
  own site (about:blank and srcdoc frames as their parent's, blob: frames as their creator's): deny-listed frames
  are named without their address and refused, frames on sites that are not granted are named (origin only) but
  not read, and only an action aimed at such a frame opens a grant tab (a snapshot never does, so ad frames cannot
  flood the user with requests). The top page's own checks still apply first. This needs the `webNavigation`
  permission, used only to list a tab's frames and their URLs and to notice top-level navigations.
- **PDF tabs** (2026-12-22): Firefox runs its PDF viewer out of reach of add-ons, so for such a tab the background page
  downloads the tab's address again with the user's cookies and extracts the text. Only the tab's own address is ever
  requested, never one Claude supplies, and only after the usual checks (site grant, deny list) and after Firefox has
  refused the add-on access to the tab. The checks run again on the address the server finally answered from, before
  any of the answer is read; an answer that is not a PDF is refused, naming only its content type. Remaining gaps: the
  request also goes out for the other pages Firefox closes to add-ons (its JSON viewer, error pages), since only the
  answer tells them apart; and a
  redirect is followed before its target can be checked, so a deny-listed site or one without a grant can receive
  the request (its answer is never read), and only
  the last address of a chain is checked. Limits: 50 MB, 15 s for the download, 8 s to open, about 10 s of text per
  call. Private windows are refused. The PDF is
  parsed in a worker by pdf.js, which is packed into the add-on (nothing is loaded from the network, and the add-on's
  content security policy blocks `eval`). It is a parser of untrusted files: keep `pdfjs-dist` up to date.
- **PDFs in container tabs** (2026-12-22): the background page only has the cookies of tabs without a container, so it
  opens the add-on's own `pdf-helper.html` as a background tab in the PDF tab's container and has that page download
  the address. All checks and limits above stay in the background page, which passes the tab's own address and takes the
  answer piece by piece. The container is always the tab's own, never one Claude names, so one container's sign-ins
  are not used for another's tab. Web pages can't open or load the helper page, and it acts only for the background
  page, on a one-time id; left alone, it closes itself. This needs the `cookies` permission (Firefox demands it for
  opening a tab in a container). With it the add-on *could* read cookies of granted sites, `HttpOnly` ones included;
  its code never calls `browser.cookies`, and no tool offers it.
- **Reloading the add-on** (`reload-extension`, 2026-12-14): reloads the add-on from its folder, so Claude can pick
  up a version it rebuilt. It can only load what is on disk, which a local process could already change. Its own
  switch ("Reload the add-on", on by default); the reload is audit-logged, the `extension-info` polls that follow
  are not (they read no page).
- **Pressing the password manager's sign-in prompt** (`click-password-manager-prompt`): the only tool that sends real
  mouse input to the desktop. Off by default, with its own switch; site grant and deny list apply; the start and the
  outcome of each press are in the activity log. The caller passes a tab id and nothing else: no position, key or
  selector. It never reads a field or credential, has no keyboard, and presses at most once per call.
  - *What must hold before the press:* exactly one `com-1password-uso` element, with a closed shadow root holding one
    iframe at `moz-extension://<uuid>/inline/universal-sign-on/universal-sign-on.html`, made for this very tab, that
    really loaded (Firefox's own frame list), in its usual collapsed size, still, uncovered; the tab active and
    focused; KWin reporting that window (found by a random mark in its title) as active and topmost at the spot. Then
    the pointer moves there, and Firefox must report a genuine (`isTrusted`) mouse arrival on that iframe within 2 px
    of the button, with no button or modifier held. Everything is checked again with a second
    arrival, the extension last, right before the button goes down. KWin does not list popups, so a permission panel over the spot is caught by the arrival check.
  - *A page faking the prompt:* it can create the element, but needs an add-on frame that loads, so it must know that
    add-on's address (random per profile) and the tab's id. Even then it gains one real click on its own page or on
    that add-on's page: user activation, as when a user clicks a misleading button. It gains no credential; which
    login is offered for which site stays the password manager's decision.
  - *What remains:* the time between the last check and the press (normally milliseconds; the press is refused 0.35 s
    after the second arrival), in which the page could swap what is under the pointer. If the click lands on the top
    page itself, the result says so; a click in a frame swapped in at that moment is not noticed. A permission panel
    that opens in that gap is not answered: Firefox ignores its buttons for the first half second (tested; `security.notification_enable_delay`, so do not set that to 0). The tool cannot see what the pill offers, so it
    may start a sign-in with the first of several logins, or raise the password manager's unlock request.
  - *Prompt injection:* a page that talks Claude into using it can start a sign-in on a granted site. With **Change
    settings** on, Claude can also turn this switch on itself, like any other tool switch.
  - *Local:* the click goes through a virtual mouse (`/dev/uinput`) that exists only during the call. The account
    needs write access to `/dev/uinput`, which gives every program running as you the same power (keys included), past
    Wayland's usual isolation: a cost of its own where that access is not already open. The environment
    variable that swaps the helper program is for tests; whoever sets it can already run programs as you.
- **Local trust boundary:** any process running as your user can connect to the unix socket and drive the browser
  within the limits above. Such a process can already read your Firefox profile directly, so this adds no new
  privilege, but don't run this on a shared account.
- **Windows named pipe:** the default permissions (checked on Windows Server 2025) let other accounts open the pipe
  read-only. They can't send requests, and answers go only to the client that asked. Another account on the same PC
  could create a pipe of that name before Firefox starts and pose as the browser to Claude; don't share the PC with
  accounts you don't trust.
