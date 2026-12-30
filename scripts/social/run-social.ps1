param(
  [Parameter(Mandatory=$true)]
  [ValidateSet("select","review-list","approve","reject","publish-dry","publish-live","run-due","summary","check-credentials","auth-plan","check-auth","simulate","test")]
  [string]$Action,
  [string]$DbPath = "",
  [string]$EnvFile = "",
  [string]$Now = "",
  [string]$Platforms = "",
  [int]$RecentDays = 0,
  [string]$PostId = "",
  [string]$Reason = "",
  [switch]$DryRun,
  [switch]$Force,
  [switch]$Json,
  [switch]$AutoApprove,
  [switch]$AckLive,
  [switch]$VerifyMedia,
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

if ($InjectDoppler -and -not $env:NEON_DATABASE_URL) {
  try {
    $json = & doppler secrets download --project twmeme --config prd --format json --no-file 2>$null
    if ($LASTEXITCODE -eq 0 -and $json) {
      $obj = $json | ConvertFrom-Json
      foreach ($name in @("NEON_DATABASE_URL","R2_PUBLIC_URL","R2_ENDPOINT","R2_ACCESS_KEY_ID","R2_SECRET_ACCESS_KEY","R2_BUCKET")) {
        if ($obj.$name) { [Environment]::SetEnvironmentVariable($name, [string]$obj.$name, "Process") }
      }
    }
  } catch { }
}
if ($EnvFile) { Import-EnvFile $EnvFile }

$python = Resolve-Python
$pyArgs = @("-m", "social.cli")
$cliArgs = @()

switch ($Action) {
  "select" {
    $cliArgs += @("select")
    if ($DryRun) { $cliArgs += "--dry-run" }
    if ($VerifyMedia) { $cliArgs += "--verify-media" }
    if ($RecentDays -gt 0) { $cliArgs += @("--recent-days", "$RecentDays") }
  }
  "review-list" {
    $cliArgs += @("review", "list")
  }
  "approve" {
    if (-not $PostId) { throw "approve requires -PostId" }
    $cliArgs += @("review", "approve", $PostId)
  }
  "reject" {
    if (-not $PostId) { throw "reject requires -PostId" }
    $cliArgs += @("review", "reject", $PostId)
    if ($Reason) { $cliArgs += @("--reason", $Reason) }
  }
  "publish-dry" {
    $cliArgs += @("publish", "--dry-run")
    if ($VerifyMedia) { $cliArgs += "--verify-media" }
  }
  "publish-live" {
    if (-not $AckLive) { throw "publish-live requires -AckLive and SOCIAL_LIVE_PUBLISH_ACK=YES_POST_TO_SOCIAL" }
    $cliArgs += @("publish", "--live", "--ack-live")
  }
  "run-due" {
    $cliArgs += @("run-due")
    if ($Force) { $cliArgs += "--force" }
    if ($AutoApprove) { $cliArgs += "--auto-approve" }
    if ($VerifyMedia) { $cliArgs += "--verify-media" }
  }
  "summary" { $cliArgs += @("summary") }
  "check-credentials" { $cliArgs += @("check-credentials") }
  "auth-plan" { $cliArgs += @("auth-plan") }
  "check-auth" { $cliArgs += @("check-auth") }
  "simulate" {
    & $python -m social.simulate @(if ($Json) { "--json" } else { @() })
    exit $LASTEXITCODE
  }
  "test" {
    & $python -m compileall -q social tests/social
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
    & $python -m unittest discover -s tests/social -t .
    exit $LASTEXITCODE
  }
}

if ($DbPath) { $cliArgs += @("--db", $DbPath) }
if ($Now) { $cliArgs += @("--now", $Now) }
if ($Platforms) { $cliArgs += @("--platforms", $Platforms) }
if ($Json) { $cliArgs += "--json" }

Push-Location $RepoRoot
try {
  & $python @pyArgs @cliArgs
  exit $LASTEXITCODE
} finally {
  Pop-Location
}
