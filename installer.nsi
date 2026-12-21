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
ComponentText "Leave all options unchecked for portable mode. For a normal installation, choose the Windows shortcuts you want. ColdPilot never changes the registry."
Page components
Page instfiles
Section "-Application"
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
SectionEnd

!macro AddLink destination
  IfFileExists "${destination}" skip
  ClearErrors
  CreateShortcut "${destination}" "$INSTDIR\ColdPilot.exe"
  IfErrors failed
  FileOpen $0 "$INSTDIR\windows-links.txt" a
  FileSeek $0 0 END
  FileWriteUTF16LE $0 "${destination}$\r$\n"
  FileClose $0
  Goto done
  skip:
  MessageBox MB_OK "Skipped existing shortcut at ${destination}." /SD IDOK
  Goto done
  failed:
  MessageBox MB_OK "Windows could not create ${destination}." /SD IDOK
  done:
!macroend

Section /o "Start menu shortcut"
  !insertmacro AddLink "$SMPROGRAMS\ColdPilot.lnk"
SectionEnd
Section /o "Desktop shortcut"
  !insertmacro AddLink "$DESKTOP\ColdPilot.lnk"
SectionEnd
Section /o "Run at login (Startup shortcut)"
  !insertmacro AddLink "$SMSTARTUP\ColdPilot.lnk"
SectionEnd
Section "-Launch"
  IfSilent done
  Exec '"$INSTDIR\ColdPilot.exe"'
  done:
SectionEnd

