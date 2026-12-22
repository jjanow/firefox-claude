// Settings for the Firefox Claude extension, kept in browser.storage.local.
// The audit log has its own storage key so frequent log writes cannot race with (and undo)
// a settings change made on the options page at the same moment.

export interface ToolInfo {
  id: string;
  name: string;
  description: string;
  defaultEnabled: boolean;
}

export const AVAILABLE_TOOLS: ToolInfo[] = [
  { id: "open-browser-tab", name: "Open tabs", description: "Open new tabs", defaultEnabled: true },
  { id: "close-browser-tabs", name: "Close tabs", description: "Close tabs", defaultEnabled: true },
  { id: "get-list-of-open-tabs", name: "List tabs", description: "See the titles and URLs of open tabs", defaultEnabled: true },
  { id: "get-recent-browser-history", name: "Browsing history", description: "Search your browsing history", defaultEnabled: true },
  { id: "reorder-browser-tabs", name: "Arrange tabs", description: "Reorder, group and switch tabs", defaultEnabled: true },
  { id: "navigate-browser-tab", name: "Navigate", description: "Load URLs, go back/forward, reload in existing tabs", defaultEnabled: true },
  { id: "get-tab-web-content", name: "Read pages", description: "Read page text, links and the element list (granted sites only)", defaultEnabled: true },
  { id: "find-highlight-in-browser-tab", name: "Find in page", description: "Search and highlight text in pages", defaultEnabled: true },
  { id: "interact-with-page", name: "Interact with pages", description: "Click, type, press keys, select, scroll and wait on pages (granted sites only)", defaultEnabled: true },
  { id: "upload-file", name: "Upload files", description: "Put local files into file inputs on pages (granted sites only). The MCP server reads them, only from allowed folders: by default your home folder, without hidden folders such as ~/.ssh", defaultEnabled: true },
  { id: "capture-tab-screenshot", name: "Screenshots", description: "Capture tabs (after you click the toolbar button on the tab, or on any page if all sites are granted)", defaultEnabled: true },
  { id: "evaluate-javascript", name: "Run JavaScript", description: "Run arbitrary scripts in pages. Powerful: can do anything the page can. Off by default.", defaultEnabled: false },
  { id: "press-password-prompt", name: "Press the password manager's sign-in prompt", description: "Let Claude click your password manager's own sign-in prompt on a page (granted sites only), as you would. It moves the real mouse pointer and brings the window to the front. Claude never sees the login. Linux with KDE Plasma only. Off by default.", defaultEnabled: false },
  { id: "reload-extension", name: "Reload the add-on", description: "Reload this add-on from its folder, so Claude can pick up a version it rebuilt (also closes this options page)", defaultEnabled: true },
  { id: "change-settings", name: "Change settings", description: "Let Claude switch the tools above on and off itself (not this switch, site access or the deny list). Every change is in the activity log. Turn this off to keep those switches yours alone.", defaultEnabled: true },
];

// Maps each bridge command to the tool switch that governs it.
export const COMMAND_TO_TOOL_ID: Record<string, string> = {
  "open-tab": "open-browser-tab",
  "close-tabs": "close-browser-tabs",
  "get-tab-list": "get-list-of-open-tabs",
  "get-browser-recent-history": "get-recent-browser-history",
  "reorder-tabs": "reorder-browser-tabs",
  "group-tabs": "reorder-browser-tabs",
  "activate-tab": "reorder-browser-tabs",
  "navigate-tab": "navigate-browser-tab",
  "get-tab-content": "get-tab-web-content",
  snapshot: "get-tab-web-content",
  "find-highlight": "find-highlight-in-browser-tab",
  click: "interact-with-page",
  type: "interact-with-page",
  "press-key": "interact-with-page",
  select: "interact-with-page",
  "set-checked": "interact-with-page",
  hover: "interact-with-page",
  scroll: "interact-with-page",
  "wait-for": "interact-with-page",
  "capture-screenshot": "capture-tab-screenshot",
  evaluate: "evaluate-javascript",
  "handle-dialog": "interact-with-page",
  "upload-file": "upload-file",
  "upload-chunk": "upload-file",
  "press-password-prompt": "press-password-prompt",
  "get-tool-settings": "change-settings",
  "set-tool-enabled": "change-settings",
  "extension-info": "reload-extension",
  "reload-extension": "reload-extension",
};

// The one switch Claude may never flip itself: the one that lets it flip the others.
export const SELF_SETTINGS_TOOL_ID = "change-settings";

const AUDIT_LOG_SIZE_LIMIT = 200;

export interface ToolSettings {
  [toolId: string]: boolean;
}

export interface AuditLogEntry {
  toolId: string;
  command: string;
  timestamp: number;
  url?: string;
  detail?: string; // e.g. upload-file: file names and sizes (never content)
}

export interface ExtensionConfig {
  toolSettings: ToolSettings;
  domainDenyList: string[];
}

export function getDefaultToolSettings(): ToolSettings {
  const s: ToolSettings = {};
  for (const t of AVAILABLE_TOOLS) s[t.id] = t.defaultEnabled;
  return s;
}

export async function getConfig(): Promise<ExtensionConfig> {
  const { config } = await browser.storage.local.get("config");
  const c = (config ?? {}) as Partial<ExtensionConfig>;
  return {
    toolSettings: { ...getDefaultToolSettings(), ...(c.toolSettings ?? {}) },
    domainDenyList: c.domainDenyList ?? [],
  };
}

async function saveConfig(config: ExtensionConfig): Promise<void> {
  await browser.storage.local.set({ config });
}

export async function isCommandAllowed(command: string): Promise<boolean> {
  const toolId = COMMAND_TO_TOOL_ID[command];
  if (!toolId) return false; // unknown commands are refused
  const config = await getConfig();
  return config.toolSettings[toolId] === true;
}

export async function getAllToolSettings(): Promise<ToolSettings> {
  return (await getConfig()).toolSettings;
}

export async function setToolEnabled(toolId: string, enabled: boolean): Promise<void> {
  const config = await getConfig();
  config.toolSettings[toolId] = enabled;
  await saveConfig(config);
}

export async function getDomainDenyList(): Promise<string[]> {
  return (await getConfig()).domainDenyList;
}

export async function setDomainDenyList(domains: string[]): Promise<void> {
  const config = await getConfig();
  config.domainDenyList = domains.map((d) => d.trim().toLowerCase().replace(/^\*\./, "")).filter(Boolean);
  await saveConfig(config);
}

export async function isDomainInDenyList(url: string): Promise<boolean> {
  let host: string;
  try {
    host = new URL(url).hostname.toLowerCase();
  } catch {
    return false;
  }
  const deny = await getDomainDenyList();
  return deny.some((d) => host === d || host.endsWith(`.${d}`));
}

// Audit log writes are serialised so two commands finishing together don't drop an entry.
let auditChain: Promise<void> = Promise.resolve();
export function addAuditLogEntry(entry: AuditLogEntry): Promise<void> {
  auditChain = auditChain
    .then(async () => {
      const log = await getAuditLog();
      log.unshift(entry);
      await browser.storage.local.set({ auditLog: log.slice(0, AUDIT_LOG_SIZE_LIMIT) });
    })
    .catch((e) => console.error("audit log write failed", e));
  return auditChain;
}

export async function getAuditLog(): Promise<AuditLogEntry[]> {
  const { auditLog } = await browser.storage.local.get("auditLog");
  return (auditLog as AuditLogEntry[] | undefined) ?? [];
}

export async function clearAuditLog(): Promise<void> {
  await browser.storage.local.set({ auditLog: [] });
}

export function getToolNameById(toolId: string): string {
  return AVAILABLE_TOOLS.find((t) => t.id === toolId)?.name ?? toolId;
}
