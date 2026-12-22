import * as fs from "fs";
import * as os from "os";
import * as path from "path";

export const IS_WINDOWS = process.platform === "win32";

// Where the native host listens and the MCP servers connect. Derived from the user identity,
// not from environment variables, because Firefox and Claude Code are started by different
// parents and may not share an environment.
//
// Linux/macOS: a unix socket in a 0700 directory (sun_path is limited to ~104 bytes).
// Windows: a named pipe per user. The default pipe ACL gives full access only to the creator, SYSTEM and
// Administrators. Everyone else may open it for reading only: they can't send a request, and answers go only
// to the client that asked, so there is nothing for them to read.
export function socketPath(): string {
  if (process.env.FIREFOX_CLAUDE_SOCKET) return process.env.FIREFOX_CLAUDE_SOCKET;
  if (IS_WINDOWS) {
    const user = os.userInfo().username.replace(/[^A-Za-z0-9_.-]/g, "_");
    return `\\\\.\\pipe\\firefox-claude-${user}`;
  }
  return path.join(socketDir(), "browser.sock");
}

function socketDir(): string {
  const uid = process.getuid!();
  const run = `/run/user/${uid}`;
  if (fs.existsSync(run)) return path.join(run, "firefox-claude");
  // macOS and systems without /run/user: a private directory in the home dir.
  return path.join(os.homedir(), ".cache", "firefox-claude");
}

// Creates the socket's directory if needed and checks it is private. No-op for Windows pipes.
export function ensurePrivateDir(sock: string): void {
  if (IS_WINDOWS) return;
  const dir = path.dirname(sock);
  fs.mkdirSync(dir, { recursive: true, mode: 0o700 });
  const st = fs.statSync(dir);
  if (st.uid !== process.getuid!()) throw new Error(`${dir} is not owned by this user`);
  if ((st.mode & 0o077) !== 0) fs.chmodSync(dir, 0o700);
}
