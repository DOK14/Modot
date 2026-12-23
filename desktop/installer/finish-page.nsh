!include "${PROJECT_DIR}\installer\driver-install.nsh"

!macro customFinishPage
  Function ModotStartApp
    ${If} ${isUpdated}
      StrCpy $1 "--updated"
    ${Else}
      StrCpy $1 ""
    ${EndIf}
    ${StdUtils.ExecShellAsUser} $0 "$launchLink" "open" "$1"
  FunctionEnd

  !define MUI_FINISHPAGE_RUN
  !define MUI_FINISHPAGE_RUN_FUNCTION ModotStartApp
  !insertmacro MUI_PAGE_FINISH
!macroend
