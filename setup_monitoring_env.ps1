# Multi-Environment Monitoring Dashboard - Environment Setup
# Run this script before starting the dashboard
# Usage: .\setup_monitoring_env.ps1

Write-Host "========================================" -ForegroundColor Cyan
Write-Host "  Database Monitoring - Environment Setup" -ForegroundColor Cyan
Write-Host "========================================`n" -ForegroundColor Cyan

# SQL Server Credentials
Write-Host "SQL Server Credentials:" -ForegroundColor Yellow
$secure = Read-Host "Enter DEV SQL Server password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:SQL_DEV_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }
$secure = Read-Host "Enter QA SQL Server password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:SQL_QA_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }
$secure = Read-Host "Enter PROD SQL Server password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:SQL_PROD_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }

# Snowflake Credentials
Write-Host "`nSnowflake Credentials:" -ForegroundColor Yellow
$secure = Read-Host "Enter DEV Snowflake password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:SNOWFLAKE_DEV_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }
$secure = Read-Host "Enter QA Snowflake password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:SNOWFLAKE_QA_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }
$secure = Read-Host "Enter PROD Snowflake password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:SNOWFLAKE_PROD_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }

# PostgreSQL Credentials
Write-Host "`nPostgreSQL Credentials:" -ForegroundColor Yellow
$secure = Read-Host "Enter DEV PostgreSQL password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:POSTGRES_DEV_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }
$secure = Read-Host "Enter QA PostgreSQL password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:POSTGRES_QA_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }
$secure = Read-Host "Enter PROD PostgreSQL password (or press Enter to skip)" -AsSecureString
if ($secure.Length -gt 0) { $env:POSTGRES_PROD_PASSWORD = [System.Net.NetworkCredential]::new("", $secure).Password }

Write-Host "`n✓ Environment variables configured for current session" -ForegroundColor Green
Write-Host "`nNote: These variables are temporary and will be lost when you close PowerShell." -ForegroundColor Yellow
Write-Host "For production, prefer an approved secret store or workload identity." -ForegroundColor Yellow

Write-Host "`n========================================" -ForegroundColor Cyan
Write-Host "  Quick Start Commands" -ForegroundColor Cyan
Write-Host "========================================" -ForegroundColor Cyan

Write-Host "`n1. Monitor Development environment:" -ForegroundColor White
Write-Host "   python mcp_dashboard_multi.py --env dev" -ForegroundColor Gray

Write-Host "`n2. Monitor QA environment:" -ForegroundColor White
Write-Host "   python mcp_dashboard_multi.py --env qa" -ForegroundColor Gray

Write-Host "`n3. Monitor Production environment:" -ForegroundColor White
Write-Host "   python mcp_dashboard_multi.py --env prod" -ForegroundColor Gray

Write-Host "`n4. Monitor all enabled environments:" -ForegroundColor White
Write-Host "   python mcp_dashboard_multi.py --env all" -ForegroundColor Gray

Write-Host "`n5. Monitor multiple specific environments:" -ForegroundColor White
Write-Host "   python mcp_dashboard_multi.py --env dev,qa,prod" -ForegroundColor Gray

Write-Host "`n6. Debug mode with verbose logging:" -ForegroundColor White
Write-Host "   python mcp_dashboard_multi.py --env prod --debug" -ForegroundColor Gray

Write-Host "`n========================================`n" -ForegroundColor Cyan

Write-Host "`nCredentials remain in the current session only." -ForegroundColor Yellow

Write-Host "`n========================================" -ForegroundColor Cyan
Write-Host "  Installation Check" -ForegroundColor Cyan
Write-Host "========================================`n" -ForegroundColor Cyan

# Check Python
try {
    $pythonVersion = python --version 2>&1
    Write-Host "✓ Python: $pythonVersion" -ForegroundColor Green
} catch {
    Write-Host "✗ Python not found - Install from https://www.python.org/" -ForegroundColor Red
}

# Check required Python packages
$packages = @("pyodbc", "snowflake-connector-python", "psycopg2-binary", "pyyaml")

Write-Host "`nChecking Python packages:" -ForegroundColor Yellow
foreach ($package in $packages) {
    try {
        $result = python -m pip show $package 2>&1
        if ($LASTEXITCODE -eq 0) {
            Write-Host "  ✓ $package installed" -ForegroundColor Green
        } else {
            Write-Host "  ✗ $package not installed" -ForegroundColor Red
        }
    } catch {
        Write-Host "  ✗ $package not installed" -ForegroundColor Red
    }
}

Write-Host "`nTo install missing packages, run:" -ForegroundColor Yellow
Write-Host "  pip install -r requirements_monitoring.txt" -ForegroundColor Gray

Write-Host "`n========================================`n" -ForegroundColor Cyan
