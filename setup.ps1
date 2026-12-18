$ErrorActionPreference="Stop"
New-Item -ItemType Directory -Force .cache/tmp,.cache/win/AppData,.cache/win/LocalAppData,build,release | Out-Null
. "$PSScriptRoot/env.ps1"
if (!(Test-Path .venv/Scripts/python.exe)){py -3.12 -m venv .venv}
python -m pip install --disable-pip-version-check -r backend/requirements-lock.txt
if ($LASTEXITCODE){throw "Dependency installation failed"}
npm ci --ignore-scripts --no-audit --no-fund
if ($LASTEXITCODE){throw "npm ci failed"}
node node_modules/electron/install.js
if ($LASTEXITCODE){throw "Electron download failed"}
if (!(Test-Path .cache/nsis.7z)){
 Invoke-WebRequest https://github.com/electron-userland/electron-builder-binaries/releases/download/nsis-3.0.4.1/nsis-3.0.4.1.7z -OutFile .cache/nsis.7z
}
if ((Get-FileHash .cache/nsis.7z).Hash -ne "9877DF902530F96357D13A7A31AE2B9DF67F48B11FFC9A1700A7C961574EC5FA"){throw "NSIS checksum failed"}
& ./node_modules/7zip-bin/win/x64/7za.exe x .cache/nsis.7z '-o.cache/nsis' -y
if ($LASTEXITCODE){throw "NSIS extraction failed"}
python bundle.py
if ($LASTEXITCODE){throw "Runtime bundle failed"}
