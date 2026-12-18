Unicode true
RequestExecutionLevel user
Name "ColdPilot"
OutFile "release\ColdPilot-Setup-x64.exe"
InstallDir "$EXEDIR\ColdPilot"
SetCompressor zlib
SetDatablockOptimize off
ShowInstDetails show
DirText "Choose an empty, writable ColdPilot folder. Application files, data, models and caches stay together here. Portable installation creates no registry entries or shortcuts."
Page directory
Page instfiles
Section
  IfFileExists "$INSTDIR\*.*" 0 fresh
  MessageBox MB_OK "Choose an empty folder to keep existing files safe." /SD IDOK
  Abort
  fresh:
  SetOutPath "$INSTDIR"
  File "release\win-unpacked\ColdPilot.exe"
  SetCompress off
  File /r /x ColdPilot.exe "release\win-unpacked\*.*"
  File "README.md"
  SetOutPath "$INSTDIR\resources\pilot"
  File /r "build\pilot\*.*"
  SetOutPath "$INSTDIR\bin"
  SetOutPath "$INSTDIR\bin\llama-cpu"
  File /r "build\bin\llama-cpu\*.*"
  SetOutPath "$INSTDIR\bin\llama-cuda"
  SetCompress off
  File /r "build\bin\llama-cuda\*.*"
  SetOutPath "$INSTDIR"
  IfSilent done
  Exec '"$INSTDIR\ColdPilot.exe"'
  done:
SectionEnd

