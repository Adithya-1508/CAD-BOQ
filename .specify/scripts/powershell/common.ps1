# Shared helpers for Spec Kit PowerShell workflows on Windows PowerShell 5.1.
Set-StrictMode -Version Latest

function Get-RepoRoot {
    return (Resolve-Path (Join-Path $PSScriptRoot "..\..\..")).Path
}

function Get-ConstitutionPath {
    return Join-Path (Get-RepoRoot) ".specify\memory\constitution.md"
}

function Get-FeatureDir {
    param([Parameter(Mandatory=$true)][string]$FeatureIdOrSlug)
    $specsRoot = Join-Path (Get-RepoRoot) "specs"
    $match = Get-ChildItem -Path $specsRoot -Directory | Where-Object {
        $_.Name -eq $FeatureIdOrSlug -or $_.Name -like "$FeatureIdOrSlug-*"
    } | Select-Object -First 1
    if (-not $match) {
        throw "Feature directory not found under '$specsRoot' for '$FeatureIdOrSlug'."
    }
    return $match.FullName
}
