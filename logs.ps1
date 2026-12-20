$ErrorActionPreference = 'Stop'
$envFile = Join-Path $PSScriptRoot '.env'
$composeFile = Join-Path $PSScriptRoot 'docker\docker-compose.public.yml'

if (Test-Path -LiteralPath $envFile) {
    docker compose --env-file $envFile -f $composeFile logs --tail 80 --follow
}
else {
    docker compose -f $composeFile logs --tail 80 --follow
}
if ($LASTEXITCODE -ne 0) {
    throw 'Could not read the app logs. Check that Docker Desktop is running.'
}
