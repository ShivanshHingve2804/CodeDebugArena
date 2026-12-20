$ErrorActionPreference = 'Stop'
$envFile = Join-Path $PSScriptRoot '.env'
$composeFile = Join-Path $PSScriptRoot 'docker\docker-compose.public.yml'

if (Test-Path -LiteralPath $envFile) {
    docker compose --env-file $envFile -f $composeFile ps
}
else {
    docker compose -f $composeFile ps
}
if ($LASTEXITCODE -ne 0) {
    throw 'Could not read the app status. Check that Docker Desktop is running.'
}
