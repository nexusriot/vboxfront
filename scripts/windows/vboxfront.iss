; Inno Setup script for the vboxfront Windows installer.
;
; Built by `scripts/build-windows.sh installer` (or `make windows-installer`),
; which passes the version (APP_VERSION from vboxfront_app/version.py, or
; make's VERSION) and the repository folder:
;   ISCC /DAppVersion=X.Y.Z /DAppNumericVersion=X.Y.Z /DSourceDir=C:\src\vboxfront vboxfront.iss
; It packages dist\vboxfront.exe, the PyInstaller one-file build.
;
; Installs per user by default (no administrator prompt); the user can choose
; all users instead. VirtualBox is not bundled: the installer warns when it
; cannot find it, and the app's Settings let the user point at VBoxManage.

#ifndef AppVersion
  #error AppVersion is not defined: build with scripts/build-windows.sh installer
#endif
#ifndef AppNumericVersion
  #define AppNumericVersion AppVersion
#endif
#ifndef SourceDir
  #define SourceDir "..\.."
#endif

#define AppName "VBoxFront"
#define AppExe "vboxfront.exe"

[Setup]
; A fixed AppId keeps upgrades in place instead of installing side by side.
AppId={{6C1F8A52-3B7E-4D19-9A40-2E5B7C0D9F31}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
VersionInfoVersion={#AppNumericVersion}
AppPublisher=VBoxFront
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir={#SourceDir}\dist
OutputBaseFilename=vboxfront-{#AppNumericVersion}-setup
SetupIconFile={#SourceDir}\build\icon.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SourceDir}\dist\{#AppExe}"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{group}\{cm:UninstallProgram,{#AppName}}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#AppExe}"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent

[Code]
function VirtualBoxFound(): Boolean;
var
  Dir: String;
begin
  Result := FileExists(ExpandConstant('{commonpf64}\Oracle\VirtualBox\VBoxManage.exe'));
  if not Result and RegQueryStringValue(HKLM, 'SOFTWARE\Oracle\VirtualBox', 'InstallDir', Dir) then
    Result := FileExists(AddBackslash(Dir) + 'VBoxManage.exe');
end;

function InitializeSetup(): Boolean;
begin
  Result := True;
  if not VirtualBoxFound() and not WizardSilent() then
    MsgBox('VirtualBox does not seem to be installed.' + #13#10 + #13#10 +
           'VBoxFront manages VirtualBox media through VBoxManage, so it needs ' +
           'VirtualBox to do anything useful. You can install VirtualBox later, ' +
           'or point VBoxFront at VBoxManage.exe in Settings.',
           mbInformation, MB_OK);
end;
