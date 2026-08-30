# WeMai 一键测试：Python 单测 + Node 入站层测试
# 用法：powershell -ExecutionPolicy Bypass -File scripts\run_tests.ps1

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
Set-Location $root

Write-Host "== Python 测试 ==" -ForegroundColor Cyan
& ".\.venv\Scripts\python.exe" -m pytest -q
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "== Node 入站层测试 ==" -ForegroundColor Cyan
& ".\local_inbound\runtime\node.exe" --test .\local_inbound\test\*.test.js
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "全部测试通过" -ForegroundColor Green
