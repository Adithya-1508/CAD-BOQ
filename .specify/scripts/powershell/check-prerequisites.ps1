# Read-only prerequisite checker for CAD-to-BOQ Spec Kit features (PowerShell 5.1).
param(
    [string]$Feature = ""
)

. (Join-Path $PSScriptRoot "common.ps1")

$root = Get-RepoRoot
$constPath = Get-ConstitutionPath
Write-Host "Repo Root     : $root"
Write-Host "Constitution  : $(Test-Path $constPath) ($constPath)"

$specsRoot = Join-Path $root "specs"
if (Test-Path $specsRoot) {
    $features = Get-ChildItem -Path $specsRoot -Directory | Sort-Object Name
    Write-Host "Features Found: $($features.Count)"
    foreach ($f in $features) {
        $required = @("spec.md", "plan.md", "data-model.md", "tasks.md")
        $missing = @($required | Where-Object { -not (Test-Path (Join-Path $f.FullName $_)) })
        $contractsOk = Test-Path (Join-Path $f.FullName "contracts")
        $status = if (($missing.Count -eq 0) -and $contractsOk) { "COMPLETE" } else { "MISSING: $($missing -join ', ') contracts=$contractsOk" }
        Write-Host "  - $($f.Name): $status"
    }
}

if ($Feature) {
    $fDir = Get-FeatureDir -FeatureIdOrSlug $Feature
    Write-Host "`nActive Feature: $fDir"
    Get-ChildItem -Path $fDir -Recurse -File | ForEach-Object {
        Write-Host "  $($_.FullName.Replace($root + '\', ''))"
    }
}

$venvPy = Join-Path $root ".venv\Scripts\python.exe"
if (Test-Path $venvPy) {
    $info = & $venvPy -c "import sqlite3, sys; opts=[r[0] for r in sqlite3.connect(':memory:').execute('PRAGMA compile_options')]; fts=any('FTS5' in o for o in opts); print('Python', sys.version.split()[0], '| SQLite', sqlite3.sqlite_version, '| FTS5=' + str(fts))"
    Write-Host "`nRuntime Check : $info"
}
