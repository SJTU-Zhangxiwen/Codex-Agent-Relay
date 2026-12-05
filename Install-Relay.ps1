<#
.SYNOPSIS
Install the Agent Relay stdio plugin and Gemini dispatch skill from a local marketplace.
.DESCRIPTION
Run this script for a fresh install or an in-place upgrade. Reuse the same DataDir
for existing work orders. Keep this source directory in place: the MCP launcher
references its server.py.
.PARAMETER PrepareOnly
Write local marketplace and plugin files without registering them in Codex.
.EXAMPLE
.\Install-Relay.ps1
.EXAMPLE
.\Install-Relay.ps1 -DataDir 'D:\Agent Relay' -PrepareOnly
#>
[CmdletBinding()]
param(
    [string]$DataDir = (Join-Path $env:LOCALAPPDATA 'AgentRelay'),
    [string]$Python,
    [switch]$PrepareOnly
)
$ErrorActionPreference = 'Stop'
$DataDir = [IO.Path]::GetFullPath($DataDir)
if (!$Python) {
    $runtime = Join-Path $DataDir 'runtime'
    $before = $env:UV_PROJECT_ENVIRONMENT
    try {
        $env:UV_PROJECT_ENVIRONMENT = $runtime
        & uv sync --locked --project $PSScriptRoot
        if ($LASTEXITCODE -ne 0) { throw "uv sync failed: $LASTEXITCODE" }
    } finally { $env:UV_PROJECT_ENVIRONMENT = $before }
    $Python = Join-Path $runtime 'Scripts/python.exe'
}
$Python = (Resolve-Path -LiteralPath $Python).Path
$version = & $Python -B -c "import mcp, sys, tomllib, win32job; print(tomllib.load(open(sys.argv[1], 'rb'))['project']['version'])" (Join-Path $PSScriptRoot 'pyproject.toml')
if ($LASTEXITCODE -ne 0) { throw 'Need Python 3.11+, the locked MCP dependencies, and a readable pyproject.toml.' }

# Codex caches the skill and launcher; the server, Python runtime and ledger keep stable paths.
$catalog = Join-Path $DataDir 'agent-relay-catalog'
$plugin = Join-Path $catalog 'plugins/agent-relay'
function Write-Manifest([string]$Path, [System.Collections.IDictionary]$Value) {
    [void][IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($Path))
    [IO.File]::WriteAllText($Path, (ConvertTo-Json $Value -Depth 10) + "`n", [Text.UTF8Encoding]::new($false))
}
Write-Manifest (Join-Path $catalog '.agents/plugins/marketplace.json') ([ordered]@{
    name='agent-relay-local'; interface=[ordered]@{displayName='Agent Relay · Local'}
    plugins=@([ordered]@{name='agent-relay'; source=[ordered]@{source='local';path='./plugins/agent-relay'};category='Productivity';policy=[ordered]@{installation='AVAILABLE';authentication='ON_INSTALL'}})
})
Write-Manifest (Join-Path $plugin '.codex-plugin/plugin.json') ([ordered]@{
    name='agent-relay'; version=$version; description='Dispatch Claude Code and Gemini (Antigravity CLI) over stdio and read local work-order transcripts.'
    skills='./skills/'; mcpServers='./.mcp.json'; interface=[ordered]@{displayName='子智能体'; shortDescription='直派 CLI 工单，查阅本地实录';developerName='Agent Relay';category='Productivity'}
})
Write-Manifest (Join-Path $plugin '.mcp.json') ([ordered]@{
    mcpServers=[ordered]@{'agent-relay'=[ordered]@{command=$Python; args=@('-B','-u',(Join-Path $PSScriptRoot 'server.py'),'--data-dir',$DataDir); env=[ordered]@{PYTHONUTF8='1'}}}
})
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'skills') -Destination $plugin -Recurse -Force
if ($PrepareOnly) { Write-Host "Prepared Agent Relay $version local marketplace: $catalog"; return }
# When launched from Codex, use that app's CLI rather than an older shim on PATH.
$codex = $env:CODEX_APP_RUNTIME_CLI_PATH
if (!$codex -or !(Test-Path -LiteralPath $codex -PathType Leaf)) {
    $command = Get-Command codex.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (!$command) { $command = Get-Command codex -ErrorAction Stop | Select-Object -First 1 }
    $codex = $command.Source
}
# Refresh both the catalog and the cached plugin on an in-place upgrade.
& $codex plugin marketplace add $catalog
if ($LASTEXITCODE -ne 0) { throw 'Could not register the local marketplace.' }
& $codex plugin add 'agent-relay@agent-relay-local'
if ($LASTEXITCODE -ne 0) { throw 'Could not enable the local plugin.' }
Write-Host "Installed agent-relay@agent-relay-local $version. Open a new Codex chat to use the skill."
