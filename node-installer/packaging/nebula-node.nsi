; Windows installer for the Nebula Command contributor node (NSIS 3, Unicode).
; Build (from this installer's folder, after PyInstaller):  makensis /NOCD /DVERSION=0.2.0 /DSRC=dist\nebula-node /DOUT=dist\NebulaNodeSetup-0.2.0.exe packaging\nebula-node.nsi
;
; Interactive: installs the program, then offers to open the setup window (which asks what to install).
; Silent, programs only:     NebulaNodeSetup.exe /S
; Silent, full unattended:   NebulaNodeSetup.exe /S /CONFIG=C:\setup\node-config.json [/ACCEPT_PACKAGE_AGREEMENTS]
;   runs `nebula-node.exe setup --unattended --config <file>` and returns its exit code (0 done, 1 step failed, 2 bad config,
;   3 an answer is missing, nothing changed). Secrets come from NEBULA_ENROLL_CODE / NEBULA_SHARE_TOKEN / NEBULA_TS_AUTHKEY or the
;   files the config names, never from this command line (it is visible to other programs).
; Updates: a daily task checks the project's releases; by default it asks the signed-in user first (nebula-node-update.exe), and
;   `nebula-node.exe update settings --mode silent|prompt|off` changes that. See windows-node.md "Updates".
; Uninstall removes the share gate task and firewall rule, the update tasks and the program files. Settings in %ProgramData%\Nebula stay unless the
; uninstaller is run with /PURGE.

Unicode true
!include "MUI2.nsh"
!include "FileFunc.nsh"
!include "LogicLib.nsh"
!include "x64.nsh"

!ifndef VERSION
  !define VERSION "0.0.0"
!endif
!ifndef SRC
  !define SRC "dist\nebula-node"
!endif
!ifndef OUT
  !define OUT "dist\NebulaNodeSetup-${VERSION}.exe"
!endif

Name "Nebula Command node"
OutFile "${OUT}"
InstallDir "$PROGRAMFILES64\NebulaNode"
RequestExecutionLevel admin
SetCompressor /SOLID lzma
ManifestDPIAware true
BrandingText "Nebula Command node ${VERSION}"
VIProductVersion "${VERSION}.0"
VIAddVersionKey "ProductName" "Nebula Command node"
VIAddVersionKey "FileDescription" "Nebula Command node installer"
VIAddVersionKey "FileVersion" "${VERSION}"
VIAddVersionKey "ProductVersion" "${VERSION}"
VIAddVersionKey "CompanyName" "Nebula Command"
VIAddVersionKey "LegalCopyright" "Nebula Command"

Var ConfigFile
Var AcceptFlag

!define MUI_ABORTWARNING
!define MUI_FINISHPAGE_RUN "$INSTDIR\nebula-node-setup.exe"
!define MUI_FINISHPAGE_RUN_TEXT "Open Nebula node setup now (choose what to install)"
!insertmacro MUI_PAGE_WELCOME
!insertmacro MUI_PAGE_DIRECTORY
!insertmacro MUI_PAGE_INSTFILES
!insertmacro MUI_PAGE_FINISH
!insertmacro MUI_UNPAGE_CONFIRM
!insertmacro MUI_UNPAGE_INSTFILES
!insertmacro MUI_LANGUAGE "English"

Function .onInit
  ${IfNot} ${RunningX64}
    MessageBox MB_ICONSTOP "Nebula Command node needs 64-bit Windows 10 or 11." /SD IDOK
    Abort
  ${EndIf}
  SetRegView 64
  SetShellVarContext all  ; Start menu for all users, $APPDATA = ProgramData
  ${GetParameters} $R0
  ClearErrors
  ${GetOptions} $R0 "/CONFIG=" $ConfigFile
  ${If} ${Errors}
    StrCpy $ConfigFile ""
  ${EndIf}
  ClearErrors
  ${GetOptions} $R0 "/ACCEPT_PACKAGE_AGREEMENTS" $R1
  ${IfNot} ${Errors}
    StrCpy $AcceptFlag " --accept-package-agreements"
  ${EndIf}
FunctionEnd

Section "Nebula Command node" SecMain
  SectionIn RO
  ; Anything running from the install folder holds its files open (the share gate, the Link worker, the update notice, an open
  ; setup window), so a rerun or upgrade could not replace them ("Can't write ... VCRUNTIME140_1.dll"). Stop the tasks, then end
  ; any of this program's own processes that are left. Each is a no-op on a first install.
  nsExec::Exec '"$SYSDIR\schtasks.exe" /End /TN "\Nebula\ShareGate"'
  Pop $0
  nsExec::Exec '"$SYSDIR\schtasks.exe" /End /TN "\Nebula\LinkWorker"'
  Pop $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /IM nebula-node.exe'
  Pop $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /IM nebula-node-update.exe'
  Pop $0
  nsExec::Exec '"$SYSDIR\taskkill.exe" /F /IM nebula-node-setup.exe'
  Pop $0
  Sleep 2000  ; let Windows release the files
  SetOutPath "$INSTDIR"
  File /r "${SRC}\*.*"
  WriteUninstaller "$INSTDIR\uninstall.exe"
  CreateDirectory "$SMPROGRAMS\Nebula Command"
  CreateShortcut "$SMPROGRAMS\Nebula Command\Nebula node setup.lnk" "$INSTDIR\nebula-node-setup.exe"
  CreateShortcut "$SMPROGRAMS\Nebula Command\Uninstall Nebula node.lnk" "$INSTDIR\uninstall.exe"
  !define UNINST_KEY "Software\Microsoft\Windows\CurrentVersion\Uninstall\NebulaNode"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayName" "Nebula Command node"
  WriteRegStr HKLM "${UNINST_KEY}" "DisplayVersion" "${VERSION}"
  WriteRegStr HKLM "${UNINST_KEY}" "Publisher" "Nebula Command"
  WriteRegStr HKLM "${UNINST_KEY}" "InstallLocation" "$INSTDIR"
  WriteRegStr HKLM "${UNINST_KEY}" "UninstallString" '"$INSTDIR\uninstall.exe"'
  WriteRegStr HKLM "${UNINST_KEY}" "QuietUninstallString" '"$INSTDIR\uninstall.exe" /S'
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoModify" 1
  WriteRegDWORD HKLM "${UNINST_KEY}" "NoRepair" 1
  ${GetSize} "$INSTDIR" "/S=0K" $0 $1 $2
  WriteRegDWORD HKLM "${UNINST_KEY}" "EstimatedSize" $0
  ; Daily update check (SYSTEM) and the update notice for signed-in users. It asks before installing unless the owner chose silent
  ; updates (`nebula-node.exe update settings --mode silent`, or the box in the setup window). Re-registering on an upgrade is harmless.
  nsExec::Exec '"$INSTDIR\nebula-node.exe" step update-tasks-install'
  Pop $0
  ; A rerun or upgrade with sharing and Link already set up: start them again with the new files (no-ops otherwise).
  nsExec::Exec '"$SYSDIR\schtasks.exe" /Run /TN "\Nebula\ShareGate"'
  Pop $0
  nsExec::Exec '"$SYSDIR\schtasks.exe" /Run /TN "\Nebula\LinkWorker"'
  Pop $0

  ${If} $ConfigFile != ""
    DetailPrint "Running unattended setup with $ConfigFile"
    ExecWait '"$INSTDIR\nebula-node.exe" setup --unattended --config "$ConfigFile"$AcceptFlag' $0
    DetailPrint "setup finished with exit code $0"
    SetErrorLevel $0
  ${EndIf}
SectionEnd

Section "Uninstall"
  SetRegView 64
  SetShellVarContext all
  ; Remove the background task and firewall rule first (no-ops when sharing was never set up).
  nsExec::Exec '"$INSTDIR\nebula-node.exe" step share-gate-remove'
  Pop $0
  nsExec::Exec '"$INSTDIR\nebula-node.exe" step update-tasks-remove'
  Pop $0
  RMDir /r "$INSTDIR"
  RMDir /r "$INSTDIR.rollback"  ; the copy an update keeps of the version it replaced
  RMDir /r "$APPDATA\NebulaUpdates"
  RMDir /r "$SMPROGRAMS\Nebula Command"
  DeleteRegKey HKLM "Software\Microsoft\Windows\CurrentVersion\Uninstall\NebulaNode"
  ${un.GetParameters} $R0
  ClearErrors
  ${un.GetOptions} $R0 "/PURGE" $R1
  ${IfNot} ${Errors}
    RMDir /r "$APPDATA\Nebula"
  ${EndIf}
  ; NSIS runs the uninstaller from a copy in %TEMP%\~nsuN.tmp, and that copy stays behind after a silent run. Remove it once
  ; this process has exited: a hidden cmd waits a few seconds and deletes the folder, and the reboot entry is a backstop.
  ; Only a folder named ~nsu* that is not the install folder is touched.
  ${un.GetFileName} "$EXEDIR" $R2
  StrCpy $R3 $R2 4
  ${If} $R3 == "~nsu"
  ${AndIf} $EXEDIR != $INSTDIR
    Delete /REBOOTOK "$EXEPATH"
    RMDir /REBOOTOK "$EXEDIR"
    ExecShell "" "$SYSDIR\cmd.exe" '/d /c ping -n 4 127.0.0.1 >nul & rmdir /s /q "$EXEDIR"' SW_HIDE
  ${EndIf}
SectionEnd
