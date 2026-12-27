param(
  [switch]$Neon,
  [string]$EnvFile = "",
  [string]$Now = "2026-12-27T20:00:00+08:00",
  [switch]$Json
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$env:PYTHONUTF8 = "1"

function Resolve-Python {
  if ($env:SOCIAL_PYTHON -and (Test-Path $env:SOCIAL_PYTHON)) { return $env:SOCIAL_PYTHON }
  $local = Join-Path $RepoRoot "scraper\.venv\Scripts\python.exe"
  if (Test-Path $local) { return $local }
  $shared = "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe"
  if (Test-Path $shared) { return $shared }
  return "python"
}

function Import-EnvFile([string]$Path) {
  if (-not $Path -or -not (Test-Path $Path)) { return }
  foreach ($raw in Get-Content -LiteralPath $Path -Encoding UTF8) {
    $line = $raw.Trim()
    if (-not $line -or $line.StartsWith("#") -or -not $line.Contains("=")) { continue }
    $idx = $line.IndexOf("=")
    $key = $line.Substring(0, $idx).Trim()
    $val = $line.Substring($idx + 1).Trim().Trim('"').Trim("'")
    if ($key -and -not [Environment]::GetEnvironmentVariable($key, "Process")) {
      [Environment]::SetEnvironmentVariable($key, $val, "Process")
    }
  }
}

if ($EnvFile) { Import-EnvFile $EnvFile }
$python = Resolve-Python
$tmpDir = Join-Path $env:TEMP "opencode"
New-Item -ItemType Directory -Force -Path $tmpDir | Out-Null
$runId = [Guid]::NewGuid().ToString("N").Substring(0, 10)
$tempDb = Join-Path $tmpDir "verify-social-$runId.db"
$formalQueue = Join-Path $RepoRoot "social_state.db"
$formalExisted = Test-Path $formalQueue
$env:SOCIAL_SQLITE_PATH = $tempDb
$failed = $false

function Step([string]$Name, [scriptblock]$Action) {
  Write-Output "== $Name =="
  & $Action
  if ($LASTEXITCODE -ne 0) {
    Write-Output "FAILED: $Name (exit $LASTEXITCODE)"
    exit $LASTEXITCODE
  }
}

try {
  Push-Location $RepoRoot
  Step "compileall" {
    & $python -m compileall -q social tests/social
  }
  Step "unit tests (isolated sqlite)" {
    & $python -m unittest discover -s tests/social -t . -v
  }
  Step "three-platform simulation (temp sqlite, no network)" {
    & $python -m social.simulate --json
  }
  if ($Neon) {
    if (-not $env:NEON_DATABASE_URL) {
      $fallback = Join-Path $RepoRoot "scraper\.env"
      if (Test-Path $fallback) { Import-EnvFile $fallback }
    }
    if (-not $env:NEON_DATABASE_URL) {
      throw "NEON_DATABASE_URL not set (pass -EnvFile or set env; values are never printed)"
    }
    Step "credentials names check" {
      & $python -m social.cli check-credentials --db $tempDb --json
    }
    Step "Neon read-only select with media verification (temp sqlite)" {
      $script:selectJson = & $python -m social.cli select --db $tempDb --verify-media --json --now $Now
      if ($LASTEXITCODE -ne 0) { $script:selectJson | Write-Output; return }
      $sel = $script:selectJson | ConvertFrom-Json
      Write-Output ("selected=" + $sel.selected.Count + " rows_returned=" + $sel.candidate_window.rows_returned)
      foreach ($item in $sel.selection) {
        Write-Output ("- " + $item.platform + " chosen=" + $item.chosen_meme_id + " score=" + $item.score + " media_ok=" + $(if ($item.media_verification) { $item.media_verification.ok } else { "n/a" }))
      }
      foreach ($chosen in $sel.selected) {
        & $python -m social.cli review approve $chosen.id --db $tempDb --now $Now | Out-Null
        if ($LASTEXITCODE -ne 0) { return }
      }
    }
    Step "publish dry-run with media verification (no network posting)" {
      & $python -m social.cli publish --db $tempDb --dry-run --verify-media --json --now $Now
    }
  }
  if (-not $formalExisted -and (Test-Path $formalQueue)) {
    throw "formal queue file was unexpectedly created: $formalQueue"
  }
  Write-Output "ALL VERIFICATION STEPS PASSED"
} finally {
  Pop-Location
  Remove-Item -Force -ErrorAction SilentlyContinue $tempDb, "$tempDb-wal", "$tempDb-shm"
}
