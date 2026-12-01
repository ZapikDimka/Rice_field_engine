$ErrorActionPreference = 'Stop'
# Профіль catalog: контракти, unit та integration у одноразовому проєкті зі свіжими PostgreSQL і MinIO.
$project = 'rice-catalog-test-' + ([guid]::NewGuid().ToString('N').Substring(0,12))
$compose = @('compose','-f','compose.catalog.yaml','-p',$project,'--profile','catalog')
$env:CATALOG_SUBNET = if ($env:CATALOG_TEST_SUBNET) { $env:CATALOG_TEST_SUBNET } else { '10.253.75.0/24' }
$env:CATALOG_FILES_PORT = if ($env:CATALOG_TEST_FILES_PORT) { $env:CATALOG_TEST_FILES_PORT } else { '18789' }
# Тести всередині мережі стенда звертаються до MinIO за внутрішньою адресою.
$inside = @('run','--rm','--no-deps','-e','S3_ENDPOINT_PUBLIC=http://files:9000','migrate')
function Invoke-Step([string[]] $Arguments) {
    & docker @compose @Arguments
    if ($LASTEXITCODE -ne 0) { throw "Помилка ($LASTEXITCODE): docker $($Arguments -join ' ')" }
}
Push-Location (Split-Path $PSScriptRoot -Parent)
try {
    Invoke-Step @('build','migrate')
    Invoke-Step @('up','-d','--wait','postgres','files')
    Invoke-Step @('run','--rm','--no-deps','migrate')
    Invoke-Step ($inside + @('python','tools/check_contracts.py'))
    Invoke-Step ($inside + @('python','-m','pytest','-q','tests/unit'))
    Invoke-Step ($inside + @('python','-m','pytest','-q','tests/integration/test_catalog_api.py','tests/integration/test_catalog_access.py'))
} finally {
    # Видаляємо лише згенерований цією командою проєкт разом з його томами.
    & docker @compose down --volumes
    Pop-Location
}
