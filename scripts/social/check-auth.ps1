param(
  [switch]$ReadOnlyApiCheck,
  [switch]$Json,
  [string]$EnvFile = "",
  [switch]$InjectDoppler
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

if ($InjectDoppler) {
  try {
    $json = & doppler secrets download --project twmeme --config prd --format json --no-file 2>$null
    if ($LASTEXITCODE -eq 0 -and $json) {
      $obj = $json | ConvertFrom-Json
      foreach ($name in @("THREADS_USER_ID","THREADS_ACCESS_TOKEN","IG_USER_ID","IG_ACCESS_TOKEN","FB_PAGE_ID","FB_PAGE_ACCESS_TOKEN","NEON_DATABASE_URL")) {
        if ($obj.$name) { [Environment]::SetEnvironmentVariable($name, [string]$obj.$name, "Process") }
      }
    }
  } catch { }
}
if ($EnvFile -and (Test-Path $EnvFile)) {
  foreach ($raw in Get-Content -LiteralPath $EnvFile -Encoding UTF8) {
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

$python = Resolve-Python
Push-Location $RepoRoot
try {
  Write-Output "== credential presence (names only) =="
  if ($Json) {
    & $python -m social.cli check-credentials --json
  } else {
    & $python -m social.cli check-credentials
  }
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Output "== pre-login authorization plan =="
  if ($Json) {
    & $python -m social.cli auth-plan --json
  } else {
    & $python -m social.cli auth-plan
  }
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  if ($ReadOnlyApiCheck) {
    Write-Output "== read-only identity check (GET only; skips missing credentials) =="
    if ($Json) {
      & $python -m social.cli check-auth --json
    } else {
      & $python -m social.cli check-auth
    }
    exit $LASTEXITCODE
  }
} finally {
  Pop-Location
}
