$ErrorActionPreference = 'Stop'
$envFile = Join-Path $PSScriptRoot '.env'
$composeFile = Join-Path $PSScriptRoot 'docker\docker-compose.public.yml'

if (Test-Path -LiteralPath $envFile) {
    docker compose --env-file $envFile -f $composeFile down
}
else {
    docker compose -f $composeFile down
}
if ($LASTEXITCODE -ne 0) {
    throw 'Docker Compose could not stop the app. Check that Docker Desktop is running.'
}
