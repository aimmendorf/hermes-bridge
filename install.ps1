<#
.SYNOPSIS
  Portable installer for the Hermes Bridge plugin (Windows PowerShell).
.EXAMPLE
  .\install.ps1
  .\install.ps1 -ClaudeCode
  .\install.ps1 -All
  .\install.ps1 -ImportPath "$HOME\Downloads\hermes-backup.zip"
#>
param(
  [string]$Dest = (Join-Path $HOME ".gemini\config\plugins\hermes"),
  [string]$ImportPath = "",
  [switch]$NoSessions,
  [ValidateSet("replace", "merge")]
  [string]$Mode = "replace",
  [switch]$Codex,
  [switch]$ClaudeCode,
  [switch]$All
)

$ErrorActionPreference = "Stop"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$DestFull = [System.IO.Path]::GetFullPath($Dest)

Write-Host "==> Installing Hermes Agent Antigravity plugin to: $DestFull"
New-Item -ItemType Directory -Force -Path $DestFull | Out-Null

if ([System.IO.Path]::GetFullPath($ScriptDir) -ne $DestFull) {
  $items = @("plugin.json", "README.md", "requirements.txt", "install.sh", "install.ps1", "assets", "scripts", "server", "sidecars", "skills", "ui")
  foreach ($item in $items) {
    $src = Join-Path $ScriptDir $item
    if (Test-Path $src) {
      $dst = Join-Path $DestFull $item
      if (Test-Path $dst) { Remove-Item -Recurse -Force $dst }
      Copy-Item -Recurse -Force $src $dst
    }
  }
}

$VenvDir = Join-Path $DestFull ".venv"
$PythonBin = Join-Path $VenvDir "Scripts\python.exe"
$ReqFile = Join-Path $DestFull "requirements.txt"

if (Get-Command uv -ErrorAction SilentlyContinue) {
  Write-Host "==> Creating .venv with uv..."
  & uv venv $VenvDir
  & uv pip install --python $PythonBin -r $ReqFile
} else {
  $py = if (Get-Command py -ErrorAction SilentlyContinue) { "py" } else { "python" }
  Write-Host "==> Creating .venv with $py..."
  & $py -m venv $VenvDir
  & $PythonBin -m pip install --upgrade pip
  & $PythonBin -m pip install -r $ReqFile
}

$PythonSlash = $PythonBin.Replace("\", "/")
$mcpJson = @"
{
  "mcpServers": {
    "hub": {
      "command": "$PythonSlash",
      "args": ["`${PLUGIN_ROOT}/server/hermes_mcp.py"],
      "timeoutSeconds": 3600,
      "tools": {
        "hermes_wait_job": {
          "background": "always"
        }
      },
      "env": {
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
"@
Set-Content -Path (Join-Path $DestFull "mcp_config.json") -Value $mcpJson -Encoding UTF8

$hooksJson = @"
{
  "hermes-session-sync": {
    "SessionStart": [
      {
        "type": "command",
        "command": ".venv\\Scripts\\python.exe scripts\\session_start_hook.py",
        "timeout": 10
      }
    ]
  },
  "hermes-bridge-events": {
    "PreToolUse": [
      {
        "matcher": "call_mcp_tool|mcp_hermes_hub_hermes_dispatch|mcp_hermes_hub_hermes_reply|hermes_dispatch|hermes_reply",
        "hooks": [
          {
            "type": "command",
            "command": ".venv\\Scripts\\python.exe scripts\\bridge_hooks.py pre-tool-use",
            "timeout": 5
          }
        ]
      }
    ],
    "PreInvocation": [
      {
        "type": "command",
        "command": ".venv\\Scripts\\python.exe scripts\\bridge_hooks.py pre-invocation",
        "timeout": 5
      }
    ]
  }
}
"@
Set-Content -Path (Join-Path $DestFull "hooks.json") -Value $hooksJson -Encoding UTF8

$SidecarDir = Join-Path $DestFull "sidecars\hermes-events"
New-Item -ItemType Directory -Force -Path $SidecarDir | Out-Null
$sidecarJson = @"
{
  "display_name": "Hermes Bridge Events",
  "description": "Bidirectional event-driven push bridge between the local Hermes Gateway and Antigravity via agentapi.",
  "command": "$PythonSlash",
  "args": ["run_sidecar.py"],
  "restart_policy": "on-failure",
  "env": {
    "PYTHONIOENCODING": "utf-8"
  }
}
"@
Set-Content -Path (Join-Path $SidecarDir "sidecar.json") -Value $sidecarJson -Encoding UTF8

if ($ImportPath) {
  Write-Host "==> Importing Hermes backup from: $ImportPath"
  $incSess = if ($NoSessions) { "0" } else { "1" }
  $pyCode = @"
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
sys.path.insert(0, str(root / 'scripts'))
import hermes_backup
res = hermes_backup.import_backup(
    source_path=sys.argv[2],
    include_sessions=(sys.argv[3] == '1'),
    mode=sys.argv[4],
    activate=True,
    plugin_root=root,
)
print(json.dumps(res['import_record'], indent=2))
"@
  & $PythonBin -c $pyCode $DestFull $ImportPath $incSess $Mode
}

if ($Codex -or $All) {
  Write-Host "==> Configuring Codex (~/.codex/config.toml, hooks.json, skills, AGENTS.md)..."
  & $PythonBin (Join-Path $DestFull "scripts\codex_setup.py") --plugin-root $DestFull --python-bin $PythonBin
}

if ($ClaudeCode -or $All) {
  Write-Host "==> Configuring Claude Code (~/.claude.json, ~/.claude/settings.json, skills, CLAUDE.md)..."
  & $PythonBin (Join-Path $DestFull "scripts\claude_setup.py") --plugin-root $DestFull --python-bin $PythonBin
}

Write-Host ""
Write-Host "Done! Open Antigravity, enable 'Hermes Agent' in Customizations -> Plugins, and open the Hermes side pane."
if ($Codex -or $All) {
  Write-Host "For Codex: run `"$PythonBin`" `"$DestFull\scripts\hermes_web.py`" and open the printed localhost URL."
}
if ($ClaudeCode -or $All) {
  Write-Host "For Claude Code: start a new session to load mcpServers.hermes_hub, SessionStart hook, and ~/.claude/CLAUDE.md."
}
