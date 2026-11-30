; fmdx-sdr Windows installer. Built with makensis (NSIS 3).
; Ships a self-built native stack (SoapySDR, RTL-SDR Blog driver, SoapyRTLSDR, redsea, nrsc5,
; opus, our own co-channel canceller) cross-compiled from the same upstream sources as the Linux
; installer, plus a portable embedded Python with numpy/scipy/aiohttp/tomli already unpacked.

!include "MUI2.nsh"

Name "fmdx-sdr"
OutFile "fmdx-sdr-installer.exe"
InstallDir "$PROGRAMFILES64\fmdx-sdr"
InstallDirRegKey HKLM "Software\fmdx-sdr" "InstallDir"
RequestExecutionLevel admin
SetCompressor /SOLID lzma

!define MUI_ABORTWARNING
!define MUI_ICON "${NSISDIR}\Contrib\Graphics\Icons\modern-install.ico"
!define MUI_UNICON "${NSISDIR}\Contrib\Graphics\Icons\modern-uninstall.ico"

!define MUI_FINISHPAGE_RUN "$INSTDIR\setup.bat"
!define MUI_FINISHPAGE_RUN_TEXT "Run first-time setup now (location, admin password, port)"
!define MUI_FINISHPAGE_RUN_NOTCHECKED

!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH

!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES

!insertmacro MUI_LANGUAGE "English"

Section "fmdx-sdr" SEC_MAIN
  SectionIn RO
  SetOutPath "$INSTDIR"

  File "winpkg\run-fmdx-sdr.bat"
  File "winpkg\setup.bat"
  File "winpkg\setup_config.py"

  SetOutPath "$INSTDIR\app"
  File /r "winpkg\app\*.*"

  SetOutPath "$INSTDIR\vendor"
  File /r "winpkg\vendor\*.*"

  SetOutPath "$INSTDIR\python"
  File /r "winpkg\python\*.*"

  SetOutPath "$INSTDIR"
  WriteUninstaller "$INSTDIR\uninstall.exe"

  CreateDirectory "$SMPROGRAMS\fmdx-sdr"
  CreateShortCut "$SMPROGRAMS\fmdx-sdr\Setup fmdx-sdr.lnk" "$INSTDIR\setup.bat"
  CreateShortCut "$SMPROGRAMS\fmdx-sdr\Run fmdx-sdr.lnk" "$INSTDIR\run-fmdx-sdr.bat"
  CreateShortCut "$SMPROGRAMS\fmdx-sdr\Uninstall fmdx-sdr.lnk" "$INSTDIR\uninstall.exe"

  WriteRegStr HKLM "Software\fmdx-sdr" "InstallDir" "$INSTDIR"

  ; Standard "Apps & features" registration, so it shows up and uninstalls the normal way
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "DisplayName" "fmdx-sdr"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "UninstallString" "$INSTDIR\uninstall.exe"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "QuietUninstallString" "$INSTDIR\uninstall.exe /S"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "Publisher" "fmdx-sdr"
  WriteRegDWORD HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "NoModify" 1
  WriteRegDWORD HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr" "NoRepair" 1
SectionEnd

Section "Uninstall"
  ; config.toml and the logged DX database live under $INSTDIR\app -- ask before wiping them
  IfFileExists "$INSTDIR\app\config.toml" ask_data skip_data
  ask_data:
    MessageBox MB_YESNO "Also delete your config.toml and logged DX database?" IDNO skip_data
    Delete "$INSTDIR\app\config.toml"
    RMDir /r "$INSTDIR\app\data"
  skip_data:

  RMDir /r "$INSTDIR\app"
  RMDir /r "$INSTDIR\vendor"
  RMDir /r "$INSTDIR\python"
  Delete "$INSTDIR\run-fmdx-sdr.bat"
  Delete "$INSTDIR\setup.bat"
  Delete "$INSTDIR\setup_config.py"
  Delete "$INSTDIR\uninstall.exe"
  RMDir "$INSTDIR"

  RMDir /r "$SMPROGRAMS\fmdx-sdr"

  DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\fmdx-sdr"
  DeleteRegKey HKLM "Software\fmdx-sdr"
SectionEnd
