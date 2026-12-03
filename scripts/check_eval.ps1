# 本地回归:先跑离线单元测试,再跑 numeric + multiturn 分组。
# eval 需要 .env 中的 LLM 配置与可用的 Docker Desktop,因此不放进默认 CI。
$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

& .\.venv\Scripts\python.exe -m pytest -q
if ($LASTEXITCODE -ne 0) {
    exit $LASTEXITCODE
}

& .\.venv\Scripts\python.exe eval\run_eval.py --group numeric --group multiturn
exit $LASTEXITCODE
