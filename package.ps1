. "$PSScriptRoot/env.ps1"
$ErrorActionPreference="Stop"
npm run ui
if ($LASTEXITCODE) {throw "Frontend build failed"}
& ./node_modules/.bin/electron-builder.cmd --win --dir --x64
if ($LASTEXITCODE) {throw "Desktop build failed"}
$env:NSISDIR="$root\.cache\nsis"
& ./.cache/nsis/Bin/makensis.exe /V3 installer.nsi
if ($LASTEXITCODE) {throw "NSIS build failed"}
Get-FileHash release/ColdPilot-Setup-x64.exe | Format-List
