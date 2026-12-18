. "$PSScriptRoot/env.ps1"
$ErrorActionPreference='Stop'
$destination="$root\.cache\installed-"+[guid]::NewGuid().ToString('N').Substring(0,6)
Write-Output $destination
$installer=Start-Process -FilePath "$root\release\ColdPilot-Setup-x64.exe" -WindowStyle Hidden -ArgumentList "/S","/D=$destination" -PassThru -Wait
if ($installer.ExitCode){throw "Installer failed with exit code $($installer.ExitCode)"}
python -u installed-test.py $destination
if ($LASTEXITCODE){throw "Installed API smoke check failed"}
