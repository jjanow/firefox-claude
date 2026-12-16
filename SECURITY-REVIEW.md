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
- **Reloading the add-on** (`reload-extension`, 2026-12-14): reloads the add-on from its folder, so Claude can pick
  up a version it rebuilt. It can only load what is on disk, which a local process could already change. Its own
  switch ("Reload the add-on", on by default); the reload is audit-logged, the `extension-info` polls that follow
  are not (they read no page).
- **Local trust boundary:** any process running as your user can connect to the unix socket and drive the browser
  within the limits above. Such a process can already read your Firefox profile directly, so this adds no new
  privilege, but don't run this on a shared account.
