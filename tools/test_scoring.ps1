$ErrorActionPreference = 'Stop'
$project = 'rice-scoring-test-' + ([guid]::NewGuid().ToString('N').Substring(0,12))
$compose = @('compose','-p',$project,'--profile','scoring')
$env:SCORING_SUBNET = if ($env:SCORING_TEST_SUBNET) { $env:SCORING_TEST_SUBNET } else { '10.253.73.0/24' }
function Invoke-Step([string[]] $Arguments) {
    & docker @compose @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Помилка ($LASTEXITCODE): docker $($Arguments -join ' ')" }
}
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    Invoke-Step @('build','migrate')
    Invoke-Step @('up','-d','--wait','postgres','redis')
    Invoke-Step @('run','--rm','--no-deps','migrate')
    Invoke-Step @('run','--rm','--no-deps','migrate','python','tools/check_contracts.py')
    Invoke-Step @('run','--rm','--no-deps','migrate','python','-m','pytest','-q','tests/unit')
    Invoke-Step @('run','--rm','--no-deps','migrate','python','-m','pytest','-q','tests/integration')
} finally {
    # Видаляємо тільки згенерований цією командою одноразовий проєкт, не демонстраційну БД.
    & docker @compose down --volumes
    Pop-Location
}
