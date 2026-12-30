param(
  [switch]$Json
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$env:PYTHONUTF8 = "1"
$python = $env:SOCIAL_PYTHON
if (-not $python -or -not (Test-Path $python)) {
  $local = Join-Path $RepoRoot "scraper\.venv\Scripts\python.exe"
  $shared = "D:\aiproject\core\TWmeme\scraper\.venv\Scripts\python.exe"
  if (Test-Path $local) { $python = $local }
  elseif (Test-Path $shared) { $python = $shared }
  else { $python = "python" }
}
Push-Location $RepoRoot
try {
  if ($Json) { & $python -m social.simulate --json } else { & $python -m social.simulate }
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
