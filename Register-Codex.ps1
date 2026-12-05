[CmdletBinding()]
param([switch]$Demo, [string]$DataDir = (Join-Path $env:LOCALAPPDATA 'AgentRelay'), [string]$ClaudeBin, [string]$AgyBin)
$ErrorActionPreference='Stop'
# Register a direct Python executable, so MCP startup neither downloads packages nor invokes a shell wrapper.
$uv = (Get-Command uv -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
$codex = (Get-Command codex -ErrorAction Stop).Source
$DataDir = [IO.Path]::GetFullPath($DataDir)
$venv = Join-Path $DataDir 'runtime'
$before = $env:UV_PROJECT_ENVIRONMENT
try {
    $env:UV_PROJECT_ENVIRONMENT = $venv
    & $uv sync --locked --project $PSScriptRoot
    if ($LASTEXITCODE -ne 0) { throw "uv sync failed: $LASTEXITCODE" }
} finally { $env:UV_PROJECT_ENVIRONMENT = $before }
$name = if ($Demo) { 'agent-relay-demo' } else { 'agent-relay' }
$parameters = @('mcp','add',$name)
if ($ClaudeBin) { $parameters += @('--env', ('RELAY_CLAUDE_BIN=' + (Resolve-Path -LiteralPath $ClaudeBin).Path)) }
if ($AgyBin) { $parameters += @('--env', ('RELAY_AGY_BIN=' + (Resolve-Path -LiteralPath $AgyBin).Path)) }
$parameters += @('--',(Join-Path $venv 'Scripts\python.exe'),'-B','-u',(Join-Path $PSScriptRoot 'server.py'),'--data-dir',$DataDir)
if ($Demo) { $parameters += '--demo' }
& $codex @parameters
if ($LASTEXITCODE -ne 0) { throw "codex mcp add failed: $LASTEXITCODE" }
Write-Host "Registered $name. Open a new Codex chat and ask it to use $name."
