; PII Redactor Windows x64 Installer Script (Inno Setup 6)
; Supports per-user (no UAC) and per-machine (UAC) modes with cross-mode conflict guard,
; Restart Manager graceful close, Explorer context menus, and data-preserving uninstall.

#ifndef MyAppVersion
  #define MyAppVersion "1.3.0"
#endif

#define MyAppName "PII Redactor"
#define MyAppPublisher "PII Redactor Contributors"
#define MyAppURL "https://github.com/PTY-ghub/pii-redactor"
#define MyAppExeName "pii-redactor.exe"
#define MyAppIdGuid "{7E4B6C2A-9D1F-4B83-A52C-3F8E91C4D720}"

[Setup]
AppId={{7E4B6C2A-9D1F-4B83-A52C-3F8E91C4D720}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
LicenseFile=..\LICENSE
SetupIconFile=..\assets\pii-redactor.ico
UninstallDisplayName={#MyAppName}
UninstallDisplayIcon={app}\{#MyAppExeName}
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll
RestartApplications=no
OutputDir=..\dist\installer
OutputBaseFilename=PII-Redactor-Setup-{#MyAppVersion}-x64
Compression=lzma2/ultra64
LZMADictionarySize=131072
LZMAUseSeparateProcess=yes
SolidCompression=yes
WizardStyle=modern

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式"; GroupDescription: "附加任务："
Name: "contextmenu"; Description: "添加资源管理器右键菜单（支持文件与文件夹）"; GroupDescription: "附加任务："
Name: "autostart"; Description: "开机自动启动并常驻边缘悬浮岛（仅当前用户）"; GroupDescription: "附加任务："; Flags: unchecked; Check: not IsAdminInstallMode

[Files]
Source: "..\dist\pii-redactor\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"
Name: "{autoprograms}\{#MyAppName}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Registry]
; Explorer file context menu (64-bit HKA -> HKCU or HKLM according to install mode)
Root: HKA; Subkey: "Software\Classes\*\shell\PIIRedactor"; ValueType: string; ValueName: ""; ValueData: "使用 PII Redactor 脱敏"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\*\shell\PIIRedactor"; ValueType: string; ValueName: "Icon"; ValueData: """{app}\{#MyAppExeName}"",0"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\*\shell\PIIRedactor\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: contextmenu

; Explorer directory context menu (bypasses Windows 15-file classic multi-select limit)
Root: HKA; Subkey: "Software\Classes\Directory\shell\PIIRedactor"; ValueType: string; ValueName: ""; ValueData: "使用 PII Redactor 脱敏"; Flags: uninsdeletekey; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\PIIRedactor"; ValueType: string; ValueName: "Icon"; ValueData: """{app}\{#MyAppExeName}"",0"; Tasks: contextmenu
Root: HKA; Subkey: "Software\Classes\Directory\shell\PIIRedactor\command"; ValueType: string; ValueName: ""; ValueData: """{app}\{#MyAppExeName}"" ""%1"""; Tasks: contextmenu

; Per-user autostart (only offered when not IsAdminInstallMode)
Root: HKCU; Subkey: "Software\Microsoft\Windows\CurrentVersion\Run"; ValueType: string; ValueName: "PIIRedactorWorkbench"; ValueData: """{app}\{#MyAppExeName}"" --start-minimized"; Flags: uninsdeletevalue; Tasks: autostart; Check: not IsAdminInstallMode

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动 {#MyAppName}"; Flags: nowait postinstall skipifsilent

[Code]
const
  UninstallSubKey = 'Software\Microsoft\Windows\CurrentVersion\Uninstall\{#MyAppIdGuid}_is1';

function InitializeSetup(): Boolean;
var
  OppositeRoot: Integer;
  ExistingModeLabel: String;
begin
  Result := True;
  if IsAdminInstallMode then
  begin
    OppositeRoot := HKCU64;
    ExistingModeLabel := '“仅为当前用户安装”';
  end
  else
  begin
    OppositeRoot := HKLM64;
    ExistingModeLabel := '“为所有用户安装（全机器）”';
  end;

  if RegKeyExists(OppositeRoot, UninstallSubKey) then
  begin
    MsgBox(
      '检测到本机已存在 ' + ExistingModeLabel + ' 模式的 PII Redactor 安装。' + #13#10 +
      '为避免右键菜单与快捷方式冲突，请先在 Windows「应用和功能」中卸载现有版本，然后再以新模式安装。',
      mbError,
      MB_OK
    );
    Result := False;
  end;
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataDir: String;
  Answer: Integer;
begin
  if CurUninstallStep <> usPostUninstall then
    Exit;

  DataDir := ExpandConstant('{localappdata}\pii-redactor');
  if not DirExists(DataDir) then
    Exit;

  Answer := MsgBox(
    '是否同时清除当前用户的 PII Redactor 设置与 DPAPI 加密词库？' + #13#10 + #13#10 +
    '数据目录：' + DataDir + #13#10 +
    '• 选择「否」（默认）：完整保留全部设置、加密词库（vault.dpapi）与日志。' + #13#10 +
    '• 选择「是」：仅删除 settings.json、vault.dpapi、logs、failed、archive 与 config。' + #13#10 + #13#10 +
    '安全承诺：无论选择哪一项，脱敏输出文件夹（output）与 inbox 都将始终保留，不会被删除。',
    mbConfirmation,
    MB_YESNO or MB_DEFBUTTON2
  );

  if Answer = IDYES then
  begin
    DeleteFile(DataDir + '\settings.json');
    DeleteFile(DataDir + '\vault.dpapi');
    DelTree(DataDir + '\logs', True, True, True);
    DelTree(DataDir + '\failed', True, True, True);
    DelTree(DataDir + '\archive', True, True, True);
    DelTree(DataDir + '\config', True, True, True);
  end;
end;
