# Paced demo of the purchase invoice agent, for screen recording.
#   .\scripts\demo.ps1            # pauses between scenes (press Enter to continue)
#   .\scripts\demo.ps1 -NoPause   # runs straight through
# Uses its own runtime folder (var\demo), so it never touches your normal var\ databases.

param([switch]$NoPause)

$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent $PSScriptRoot
$pia = Join-Path $repo ".venv\Scripts\pia.exe"
$env:PIA_HOME = Join-Path $repo "var\demo"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
Set-Location $repo

function Scene($title, $note) {
    Write-Host ""
    Write-Host ("=" * 90) -ForegroundColor DarkCyan
    Write-Host "  $title" -ForegroundColor Cyan
    if ($note) { Write-Host "  $note" -ForegroundColor DarkGray }
    Write-Host ("=" * 90) -ForegroundColor DarkCyan
}

function Run([string]$cmd) {
    Write-Host ""
    Write-Host "PS> pia $cmd" -ForegroundColor Yellow
    $parts = @($cmd -split ' (?=(?:[^"]*"[^"]*")*[^"]*$)' | ForEach-Object { $_.Trim('"') })   # @() keeps one-word commands an array
    & $pia @parts
}

function Pause-Scene {
    if (-not $NoPause) { Read-Host "`n[Enter] next" | Out-Null }
}

Scene "1. Load 33 synthetic invoices and let the agent work" "pre-checks, three-way match, coding agent, guardrails, trust score"
Run "init --reset"
Run "ingest"
Run "process"
Pause-Scene

Run "queue"
Pause-Scene

Scene "2. Handled well: INV-0002, annual SaaS plan" "ERPNext baseline would say General Expenses; the agent finds last year's plan coded to Prepaid"
Run "show INV-0002"
Pause-Scene
Run "approve INV-0002 --user ravi"
Run "post INV-0002"
Pause-Scene

Scene "3. Escalated: INV-0004, laptops above the capex threshold" "conflicting precedent, so the agent asks finance instead of guessing"
Run "show INV-0004"
Pause-Scene
Run 'answer INV-0004 --ledger FA-IT-EQUIP --user priya --reason "new-joiner laptops, capitalize"'
Run "approve INV-0004 --user priya"
Run "approve INV-0004 --user ravi"
Pause-Scene

Scene "4. Posting retry: the ERP saves the invoice, then the call times out" "the retry looks up the idempotency key first, so there is never a second posting"
Run "post INV-0004 --simulate timeout_after_commit"
Run "post INV-0004"
Run "post INV-0004"
Run "erp"
Pause-Scene

Scene "5. Guardrails catching a misbehaving agent" "INV-0029 follows old precedent into a frozen account; INV-0011 cites a record no tool returned"
Run "show INV-0029"
Pause-Scene
Run "show INV-0011"
Pause-Scene

Scene "6. Approval limit: only a senior approver can approve above Rs 5,00,000" ""
Run "approve INV-0027 --user ravi"
Run "approve INV-0027 --user meera"
Pause-Scene

Scene "7. The audit trail: every step, hash-chained and verified" ""
Run "audit INV-0004"

Write-Host ""
Write-Host "Demo complete. Runtime data is in var\demo (safe to delete)." -ForegroundColor Green
