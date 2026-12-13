<#
Import a saved live capture into PostgreSQL, run the rule checks, then optionally the
advisory LLM audit. Never publishes. Re-running resumes an interrupted import of the same
profile. Output is also written to <profile>\import.log.

  .\scripts\import_and_audit.ps1                                  # import + rule checks
  .\scripts\import_and_audit.ps1 -AuditModel <model-id>           # ... + LLM audit
#>
param(
    [string]$ProfileDir = 'data\raw\live-2500',
    [string]$AuditModel = ''
)

$ErrorActionPreference = 'Stop'
$repoRoot = Split-Path -Parent $PSScriptRoot
Push-Location -LiteralPath $repoRoot
Start-Transcript -Path (Join-Path $ProfileDir 'import.log') -Append | Out-Null
try {
    foreach ($name in 'DATABASE_URL', 'OPENAI_API_KEY') {
        if (-not [Environment]::GetEnvironmentVariable($name)) {
            $line = Get-Content -LiteralPath '.env' -ErrorAction SilentlyContinue |
                Where-Object { $_ -match "^\s*$name\s*=" } | Select-Object -First 1
            if ($line) {
                $value = ($line -replace "^\s*$name\s*=\s*", '').Trim().Trim('"', "'")
                [Environment]::SetEnvironmentVariable($name, $value)
            }
        }
    }
    if (-not $env:DATABASE_URL) { throw 'DATABASE_URL is not set and not found in .env' }
    $env:PYTHONUNBUFFERED = '1'

    Write-Host "=== import + rule checks: $ProfileDir ($(Get-Date -Format 'HH:mm:ss')) ==="
    $ErrorActionPreference = 'Continue'  # stderr lines (e.g. a refusal message) are output here
    $output = & uv run python scripts\import_live_profile.py --profile $ProfileDir 2>&1 |
        ForEach-Object { "$_" }
    $importCode = $LASTEXITCODE
    $ErrorActionPreference = 'Stop'
    $output | Write-Host
    $summary = $output | Where-Object { $_ -match '^\{.*"run_id"' } | Select-Object -Last 1
    if (-not $summary) {
        Write-Host "STOP: import failed (exit $importCode); see the message above."
        exit 1
    }
    $runId = ($summary | ConvertFrom-Json).run_id
    Write-Host "run $runId stored; rule gate exit $importCode (0 = passed). Not published."

    if (-not $AuditModel) {
        Write-Host 'LLM audit skipped (pass -AuditModel <model-id> to run it).'
    }
    elseif (-not $env:OPENAI_API_KEY) {
        Write-Host 'LLM audit skipped: OPENAI_API_KEY is not set (environment or .env).'
    }
    else {
        Write-Host "`n=== LLM audit, advisory ($(Get-Date -Format 'HH:mm:ss')) ==="
        & uv run bqscraper llm-audit --run $runId --model $AuditModel | Out-Host
        if ($LASTEXITCODE -ne 0) {
            Write-Host "LLM audit failed (exit $LASTEXITCODE); the stored run is unaffected."
        }
    }
    exit $importCode
}
finally {
    Stop-Transcript | Out-Null
    Pop-Location
}
