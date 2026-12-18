. "$PSScriptRoot/env.ps1"
$env:ELECTRON_RUN_AS_NODE=$null
Start-Process -FilePath "$PWD\node_modules\electron\dist\electron.exe" -ArgumentList "ui-smoke.cjs" -WindowStyle Hidden -Wait -RedirectStandardError "$PWD\.cache\electron-errors.log"
