<#
.SYNOPSIS
Compatibility shim for Install-Relay.ps1; forwards only the supplied arguments.
#>
[CmdletBinding()]
param(
    [string]$DataDir,
    [string]$Python,
    [switch]$PrepareOnly
)
& (Join-Path $PSScriptRoot 'Install-Relay.ps1') @PSBoundParameters
