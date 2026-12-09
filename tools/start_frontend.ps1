param(
    [ValidateRange(1,65535)][int]$Port = 18780,
    [ValidateRange(1,65535)][int]$FilesPort = 18781,
    [string]$Subnet = '10.253.76.0/24'
)
$ErrorActionPreference = 'Stop'
if ($Port -eq $FilesPort) { throw 'Порти вебінтерфейсу та сховища мають відрізнятися.' }
Push-Location (Split-Path $PSScriptRoot -Parent)
$previousEncoding = [Console]::OutputEncoding
try {
    [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
    $dir = '.runtime/frontend'
    $file = "$dir/compose.env"
    New-Item -ItemType Directory -Force $dir | Out-Null
    if (!(Test-Path $file)) {
        $keys = 'INTEGRATED_DB_PASSWORD','INTEGRATED_S3_SECRET','FLAG_HMAC_KEY','REQUEST_HMAC_KEY','SESSION_SECRET','DEMO_PASSWORD'
        $keys | ForEach-Object { "$_=$([guid]::NewGuid().ToString('N'))" } | Set-Content -Encoding ascii $file
    }
    # Читаємо той самий локальний набір при кожному запуску: паролі наявних томів не змінюються.
    $previous = @{}
    $settings = Get-Content -Raw $file | ConvertFrom-StringData
    $settings['INTEGRATED_PORT'] = "$Port"
    $settings['INTEGRATED_FILES_PORT'] = "$FilesPort"
    $settings['INTEGRATED_FILES_URL'] = "http://127.0.0.1:$FilesPort"
    $settings['INTEGRATED_SUBNET'] = $Subnet
    $settings['COMPOSE_PROJECT_NAME'] = 'rice-frontend'
    foreach ($key in $settings.Keys) {
        $previous[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, $settings[$key], 'Process')
    }
    $compose = @('compose','--env-file',$file,'-p','rice-frontend','-f','compose.integrated.yaml','--profile','integrated')
    function Invoke-Step([string[]]$Arguments) {
        & docker @compose @Arguments
        if ($LASTEXITCODE -ne 0) { throw "Docker Compose: $($Arguments -join ' ') (код $LASTEXITCODE)" }
    }
    Invoke-Step @('build','migrate')
    Invoke-Step @('up','-d','--wait','gateway','worker','publisher')
    $event = 'demo-' + (Get-Date).ToUniversalTime().ToString('yyyyMMdd')
    Invoke-Step @('exec','-T','api-a','python','-m','tests.profile.catalog_demo','--event',$event,'--start-in-minutes','0')
    Write-Output "Каталог: http://127.0.0.1:$Port/ui"
    Write-Output "Демоподія: http://127.0.0.1:$Port/ui/events/$event"
    Write-Output "Організатор: org; учасники: u1–u4. Пароль: DEMO_PASSWORD у $file (не публікувати)."
} finally {
    if ($previous) {
        foreach ($key in $previous.Keys) { [Environment]::SetEnvironmentVariable($key, $previous[$key], 'Process') }
    }
    [Console]::OutputEncoding = $previousEncoding
    Pop-Location
}
