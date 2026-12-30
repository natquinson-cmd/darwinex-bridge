# Crée la tâche planifiée du pont sur le VPS.
# Garanties : démarrage à l'ouverture de session, UNE SEULE instance,
# sans fenêtre (pythonw), et une seconde tâche qui relance le pont s'il s'arrête.
# -Surveillance : installe seulement cette seconde tâche, sans toucher à celle du pont.
param([switch]$Surveillance)

$ErrorActionPreference = "Stop"
$dir = $PSScriptRoot

# pythonw.exe = Python sans console (invisible). Repli sur python.exe si absent.
$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) { $pythonw = (Get-Command python.exe).Source }

if (-not $Surveillance) {
$action  = New-ScheduledTaskAction -Execute $pythonw -Argument "bridge_ig_mt5.py" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet `
    -MultipleInstances IgnoreNew `
    -RestartCount 99 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable

Register-ScheduledTask -TaskName "PontDarwinex" `
    -Action $action -Trigger $trigger -Settings $settings `
    -Description "Pont IG -> Darwinex Zero (replication des trades)" -Force -ErrorAction Stop | Out-Null

Write-Host ""
Write-Host "Tache planifiee 'PontDarwinex' creee :" -ForegroundColor Green
Write-Host "  - demarre a chaque ouverture de session"
Write-Host "  - UNE seule instance (IgnoreNew)"
Write-Host "  - sans fenetre (pythonw)"
Write-Host ""
Write-Host "Pour la lancer maintenant sans attendre : start_pont.bat" -ForegroundColor Yellow
}

# Surveillance : toutes les 2 minutes, relance le pont s'il est mort ou fige.
# Meme compte et meme session que le pont, sinon elle ne verrait pas son verrou.
$veille = New-ScheduledTaskAction -Execute $pythonw -Argument "bridge_ig_mt5.py --surveille" -WorkingDirectory $dir
$cadence = New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 2)
$reglages = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
Register-ScheduledTask -TaskName "PontDarwinexVeille" `
    -Action $veille -Trigger $cadence -Settings $reglages `
    -Description "Relance le pont IG -> Darwinex s'il s'arrete" -Force -ErrorAction Stop | Out-Null
Write-Host "Surveillance 'PontDarwinexVeille' installee (toutes les 2 min)." -ForegroundColor Green

# L'ancien update.bat ne connait pas stop_pont.bat : on complete l'installation.
if (-not (Test-Path "$dir\stop_pont.bat")) {
    foreach ($f in 'stop_pont.bat', 'update.bat') {
        try {
            Invoke-WebRequest -Uri "https://raw.githubusercontent.com/natquinson-cmd/darwinex-bridge/main/$f" -OutFile "$dir\$f" -UseBasicParsing
            Write-Host "  OK   $f"
        } catch { Write-Host "  ECHEC $f : $($_.Exception.Message)" -ForegroundColor Red }
    }
}
