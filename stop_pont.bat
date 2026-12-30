@echo off
chcp 65001 >nul
title Arret du pont IG - Darwinex
cd /d "%~dp0"
echo ============================================================
echo   ARRET DU PONT IG -^> DARWINEX
echo ============================================================
echo.
echo   Une fois arrete, vos trades IG ne sont plus copies, et une
echo   position Darwinex ouverte n'est plus fermee par le pont.
echo   Son stop de securite reste en place sur MT5.
echo.
choice /C ON /M "Arreter le pont ? O = oui, N = non"
if errorlevel 2 exit /b 0
echo pause demandee par stop_pont.bat> "PONT_EN_PAUSE"
schtasks /End /TN PontDarwinex
echo.
echo   La surveillance ne le relancera pas.
echo   Il repartira avec start_pont.bat, ou au prochain redemarrage du VPS.
echo.
pause
