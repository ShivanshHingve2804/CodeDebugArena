$ErrorActionPreference = 'Stop'

$projectDir = $PSScriptRoot
$envFile = Join-Path $projectDir '.env'
$envExample = Join-Path $projectDir '.env.example'
$composeFile = Join-Path $projectDir 'docker\docker-compose.public.yml'
$url = 'http://127.0.0.1'

if (-not (Test-Path -LiteralPath $composeFile)) {
    throw "docker\docker-compose.public.yml was not found in $projectDir"
}

if (-not (Test-Path -LiteralPath $envFile)) {
    Copy-Item -LiteralPath $envExample -Destination $envFile
    Write-Host 'Created .env from .env.example. Add GEMINI_API_KEY / GROQ_API_KEY for live runs.'
}

$previousErrorActionPreference = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    $null = & docker info 2>&1
    $dockerInfoExitCode = $LASTEXITCODE
}
finally {
    $ErrorActionPreference = $previousErrorActionPreference
}
if ($dockerInfoExitCode -ne 0) {
    throw 'Docker is not available. Start Docker Desktop, wait until it says it is running, then run .\start.ps1 again.'
}

Write-Host 'Building hardened sandbox image...'
docker compose --env-file $envFile -f $composeFile --profile build build sandbox
if ($LASTEXITCODE -ne 0) {
    throw 'Failed to build sandbox image.'
}

Write-Host 'Starting CodeDebugArena public stack (api + caddy)...'
docker compose --env-file $envFile -f $composeFile up -d --build
if ($LASTEXITCODE -ne 0) {
    throw 'Docker Compose could not start the app. Run .\logs.ps1 to see the container logs.'
}

Write-Host "Dashboard ready: $url"
Start-Process $url
