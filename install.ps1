# Windows installer for Firefox Claude. Builds both parts and registers them with Firefox
# (native messaging host, per-user registry key) and Claude Code (user-scope MCP server).
# Run from a PowerShell prompt:  powershell -ExecutionPolicy Bypass -File .\install.ps1
# Set $env:SKIP_CLAUDE = "1" to skip the Claude Code registration. Safe to re-run.
$ErrorActionPreference = "Stop"

$Repo = Split-Path -Parent $MyInvocation.MyCommand.Path
$Node = (Get-Command node -ErrorAction Stop).Source
$HostName = "firefox_claude"
$ExtId = "firefox-claude@local"
$BinDir = Join-Path $Repo "mcp-server\bin"
$Launcher = Join-Path $BinDir "firefox-claude-host.bat"
$Manifest = Join-Path $BinDir "$HostName.json"

function Invoke-Checked([string]$Dir, [string[]]$Cmd) {
  Push-Location $Dir
  try {
    & $Cmd[0] $Cmd[1..($Cmd.Length - 1)]
    if ($LASTEXITCODE -ne 0) { throw "$($Cmd -join ' ') failed in $Dir" }
  } finally { Pop-Location }
}

Write-Host "Building..."
Invoke-Checked "$Repo\mcp-server" @("npm", "ci", "--ignore-scripts", "--silent")
Invoke-Checked "$Repo\mcp-server" @("npx", "tsc", "-p", ".")
Invoke-Checked "$Repo\firefox-extension" @("npm", "ci", "--ignore-scripts", "--silent")
Invoke-Checked "$Repo\firefox-extension" @("node", "node_modules\esbuild\install.js")
Invoke-Checked "$Repo\firefox-extension" @("npm", "run", "--silent", "build")

# Firefox starts the host through this launcher; node's absolute path is pinned in it.
New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
Set-Content -Path $Launcher -Encoding ASCII -Value @(
  "@echo off",
  "`"$Node`" `"%~dp0..\dist\native-host.js`" %*"   # relative to the .bat, so a non-ASCII user name can't break it
)

# Written without a byte order mark: Windows PowerShell 5.1's "-Encoding UTF8" adds one.
$ManifestJson = @{
  name = $HostName
  description = "Firefox Claude bridge"
  path = $Launcher
  type = "stdio"
  allowed_extensions = @($ExtId)
} | ConvertTo-Json
[System.IO.File]::WriteAllText($Manifest, $ManifestJson, (New-Object System.Text.UTF8Encoding($false)))

$Key = "HKCU:\Software\Mozilla\NativeMessagingHosts\$HostName"
New-Item -Path $Key -Force | Out-Null
Set-ItemProperty -Path $Key -Name "(default)" -Value $Manifest
Write-Host "Native messaging host registered: $Key -> $Manifest"

$ServerJs = Join-Path $Repo "mcp-server\dist\server.js"
if ($env:SKIP_CLAUDE -eq "1") {
  Write-Host "Skipping Claude Code registration (SKIP_CLAUDE=1)."
} elseif (Get-Command claude -ErrorAction SilentlyContinue) {
  # Only our own entry. It may not exist yet; Windows PowerShell 5.1 turns a native command's redirected stderr
  # into an error, which "Stop" would make fatal.
  $ErrorActionPreference = "Continue"
  & claude mcp remove --scope user firefox-claude 2>&1 | Out-Null
  $ErrorActionPreference = "Stop"
  & claude mcp add --scope user firefox-claude -- $Node $ServerJs
  if ($LASTEXITCODE -ne 0) { throw "claude mcp add failed" }
  Write-Host "Claude Code MCP server 'firefox-claude' registered (user scope). Restart Claude Code sessions."
} else {
  Write-Host "claude CLI not found; register manually: claude mcp add --scope user firefox-claude -- `"$Node`" `"$ServerJs`""
}

Write-Host ""
Write-Host "Load the extension: about:debugging#/runtime/this-firefox -> Load Temporary Add-on -> $Repo\firefox-extension\manifest.json"
