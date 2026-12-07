$ErrorActionPreference = 'Stop'

$repository = (Resolve-Path $PSScriptRoot).Path
$branch = (& git -C $repository branch --show-current).Trim()
if ($LASTEXITCODE -ne 0) {
    throw 'Unable to determine the current Git branch.'
}
if ($branch -ne 'main') {
    throw 'Switch to main before packaging the demo.'
}

$head = (& git -C $repository rev-parse HEAD).Trim()
if ($LASTEXITCODE -ne 0) {
    throw 'Unable to determine the current Git commit.'
}
$originMainOutput = & git -C $repository rev-parse origin/main 2>$null
if ($LASTEXITCODE -ne 0) {
    throw 'Unable to find origin/main. Fetch origin and try again.'
}
$originMain = $originMainOutput.Trim()
if ($head -ne $originMain) {
    throw 'Update local main from origin/main before packaging the demo.'
}

$commit = (& git -C $repository rev-parse --short HEAD).Trim()
$version = "database-monitoring-demo-$commit"
$outputDirectory = Join-Path $repository 'dist'
$archive = Join-Path $outputDirectory "$version.zip"
$checksumFile = "$archive.sha256"

$files = @(
    '.env.example',
    '.gitignore',
    'README.md',
    'SECURITY.md',
    'deployment_checklist.md',
    'build_demo_package.ps1',
    'mcp_dashboard_app.py',
    'mcp_dashboard_multi.py',
    'mcp_dashboard_web.py',
    'monitoring_environments.yaml',
    'monitoring_wondi.yaml',
    'requirements_monitoring.txt',
    'setup_monitoring_env.ps1',
    'snowflake_monitoring_schema.sql',
    'snowflake_production.example.yaml',
    'snowflake_production_monitor.py',
    'tests/test_dashboard_app.py',
    'tests/test_mcp_dashboard_multi.py',
    'tests/test_mcp_dashboard_web.py',
    'tests/test_snowflake_production_monitor.py'
)

New-Item -ItemType Directory -Path $outputDirectory -Force | Out-Null
if (Test-Path $archive) {
    Remove-Item -LiteralPath $archive -Force
}
if (Test-Path $checksumFile) {
    Remove-Item -LiteralPath $checksumFile -Force
}

$prefix = "$version/"
& git -C $repository archive --format=zip "--prefix=$prefix" "--output=$archive" HEAD -- $files
if ($LASTEXITCODE -ne 0) {
    throw 'Git could not create the demo package.'
}

$hash = (Get-FileHash -LiteralPath $archive -Algorithm SHA256).Hash.ToLowerInvariant()
"$hash  $(Split-Path -Leaf $archive)" |
    Set-Content -LiteralPath $checksumFile -Encoding ascii

Write-Output "Demo package: $archive"
Write-Output "SHA-256: $hash"
Write-Output 'The package is built from committed main files and excludes local .env secrets.'
