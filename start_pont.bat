@echo off
chcp 65001 >nul
title Demarrage du pont IG - Darwinex
cd /d "%~dp0"
echo ============================================================
echo   DEMARRAGE DU PONT IG -^> DARWINEX  (sans fenetre)
echo ============================================================
echo.
schtasks /Query /TN PontDarwinex >nul 2>&1
if errorlevel 1 goto absente

schtasks /Query /TN PontDarwinexVeille >nul 2>&1
if errorlevel 1 powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0setup_vps.ps1" -Surveillance

if exist "PONT_EN_PAUSE" del "PONT_EN_PAUSE"
schtasks /Run /TN PontDarwinex
echo.
echo Verification dans 10 secondes...
timeout /t 10 /nobreak >nul
powershell -NoProfile -Command "if (Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*bridge_ig_mt5.py*' -and $_.CommandLine -notlike '*--surveille*' }) { Write-Host '  OK : le pont tourne en arriere-plan.' -ForegroundColor Green } else { Write-Host '  ATTENTION : le pont ne tourne pas. Ouvrez voir_pont.bat.' -ForegroundColor Red }"
echo.
echo   Vous pouvez fermer cette fenetre, le pont continue.
echo   Pour l'arreter : stop_pont.bat
echo.
pause
exit /b 0

:absente
echo   La tache PontDarwinex n'existe pas sur cette machine.
echo   Sur le VPS : lancez setup_vps.bat une fois, puis relancez ce fichier.
echo   Sur le PC : ne rien faire, le pont ne doit tourner que sur le VPS.
echo.
pause
exit /b 1
