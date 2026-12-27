; Splitch AI Orchestrator - Windows Inno Setup Installer Script
; Compiled in CI via:
;   iscc /DMyAppVersion=0.54.0 /DMyDistDir=dist\splitch /DMyOutputDir=release-out infra\windows\splitch.iss

#ifndef MyAppVersion
  #define MyAppVersion "0.78.0"
#endif
#ifndef MyDistDir
  #define MyDistDir "..\..\dist\splitch"
#endif
#ifndef MyOutputDir
  #define MyOutputDir "..\..\release-out"
#endif

[Setup]
AppId={{7E8B94B2-4F5D-4B1C-8A3A-6D9E2C1F5A01}
AppName=Splitch AI Orchestrator
AppVersion={#MyAppVersion}
AppVerName=Splitch AI Orchestrator v{#MyAppVersion}
AppPublisher=Splitch
AppPublisherURL=https://github.com/RaveAgainstTheMachine/splitch
AppSupportURL=https://github.com/RaveAgainstTheMachine/splitch/issues
AppUpdatesURL=https://github.com/RaveAgainstTheMachine/splitch/releases
DefaultDirName={localappdata}\splitch\bin-bundle
DefaultGroupName=Splitch AI Orchestrator
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
OutputDir={#MyOutputDir}
OutputBaseFilename=Splitch-Setup-v{#MyAppVersion}-win-x64
Compression=lzma2/ultra64
SolidCompression=yes
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
ChangesEnvironment=yes
UninstallDisplayName=Splitch AI Orchestrator
SetupIconFile={#MyDistDir}\_internal\splitch.ico
UninstallDisplayIcon={app}\_internal\splitch.ico

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "addtopath"; Description: "Add Splitch CLI (splitch) to your User PATH"; GroupDescription: "CLI & Environment:"
Name: "installengine"; Description: "Install hardware-matched llama.cpp inference engine automatically (CUDA / Vulkan / CPU)"; GroupDescription: "Inference Engine:"
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"
Name: "autostart"; Description: "Start Splitch system tray automatically on Windows login"; GroupDescription: "Startup:"
Name: "trustca"; Description: "Trust local Splitch HTTPS certificate in Windows user store (no browser warning)"; GroupDescription: "Security & HTTPS:"

[Files]
Source: "{#MyDistDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Splitch AI Orchestrator"; Filename: "{app}\splitchw.exe"; Parameters: "launch"; WorkingDir: "{localappdata}\splitch"; IconFilename: "{app}\_internal\splitch.ico"
Name: "{group}\Splitch System Tray"; Filename: "{app}\splitchw.exe"; Parameters: "tray"; WorkingDir: "{localappdata}\splitch"; IconFilename: "{app}\_internal\splitch.ico"
Name: "{group}\Splitch Doctor"; Filename: "cmd.exe"; Parameters: "/k ""{localappdata}\splitch\bin\splitch.cmd"" doctor --check-updates"; WorkingDir: "{localappdata}\splitch"; IconFilename: "{app}\_internal\splitch.ico"
Name: "{group}\Uninstall Splitch"; Filename: "{uninstallexe}"
Name: "{autodesktop}\Splitch AI Orchestrator"; Filename: "{app}\splitchw.exe"; Parameters: "launch"; WorkingDir: "{localappdata}\splitch"; IconFilename: "{app}\_internal\splitch.ico"; Tasks: desktopicon

[Run]
; Ensure Visual C++ 2015-2022 Redistributable is present on fresh Windows installs (non-fatal)
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -Command ""if (-not (Test-Path (Join-Path $env:SystemRoot 'System32\vcruntime140_1.dll')) -and (Get-Command winget -ErrorAction SilentlyContinue)) {{ winget install --id Microsoft.VCRedist.2015+.x64 -e --source winget --accept-source-agreements --accept-package-agreements --silent }"""; StatusMsg: "Checking Visual C++ Redistributable..."; Flags: runhidden waituntilterminated
; Initialize router API key, Ed25519 agent keys & HTTPS Cluster CA
Filename: "{app}\splitch.exe"; Parameters: "secret init-keys"; StatusMsg: "Initializing Splitch security keys..."; Flags: runhidden waituntilterminated
Filename: "{app}\splitch.exe"; Parameters: "tls init"; StatusMsg: "Initializing HTTPS certificates..."; Flags: runhidden waituntilterminated
Filename: "{app}\splitch.exe"; Parameters: "tls trust"; StatusMsg: "Trusting local Splitch HTTPS certificate..."; Tasks: trustca; Flags: runhidden waituntilterminated skipifsilent
; Install hardware-matched llama.cpp inference engine automatically
Filename: "{app}\splitch.exe"; Parameters: "engine install llama.cpp --backend auto --bin-dir ""{localappdata}\splitch\bin"""; StatusMsg: "Installing hardware-matched llama.cpp inference engine..."; Tasks: installengine; Flags: runhidden waituntilterminated
; Configure desktop icons & optional tray autostart
Filename: "{app}\splitch.exe"; Parameters: "desktop install --no-desktop-icon --autostart"; StatusMsg: "Configuring Splitch tray autostart..."; Tasks: autostart; Flags: runhidden waituntilterminated
Filename: "{app}\splitch.exe"; Parameters: "desktop install --no-desktop-icon"; StatusMsg: "Configuring Splitch desktop integration..."; Tasks: not autostart; Flags: runhidden waituntilterminated
; Optional windowless launch at finish (starts background router + agent + tray + app window)
Filename: "{app}\splitchw.exe"; Parameters: "launch"; WorkingDir: "{localappdata}\splitch"; Description: "Launch Splitch AI Orchestrator now (https://127.0.0.1:8080)"; Flags: nowait postinstall skipifsilent

[Code]
var
  UninstallMode: Integer; { 0 = keep_all, 1 = keep_models, 2 = purge }

function GetSplitchDataRoot(): String;
begin
  Result := ExpandConstant('{localappdata}\splitch');
end;

function GetSplitchBinDir(): String;
begin
  Result := GetSplitchDataRoot() + '\bin';
end;

procedure WriteSplitchShim();
var
  BinDir, ShimPath, ShimContent: String;
begin
  BinDir := GetSplitchBinDir();
  ForceDirectories(BinDir);
  ShimPath := BinDir + '\splitch.cmd';
  ShimContent := '@echo off' + #13#10 + '"' + ExpandConstant('{app}\splitch.exe') + '" %*' + #13#10;
  SaveStringToFile(ShimPath, ShimContent, False);
end;

procedure AddDirToUserPath(DirToAdd: String);
var
  OldPath, LowerOld, LowerDir: String;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OldPath) then
    OldPath := '';
  LowerOld := ';' + Lowercase(OldPath) + ';';
  LowerDir := ';' + Lowercase(DirToAdd) + ';';
  if Pos(LowerDir, LowerOld) = 0 then
  begin
    if OldPath <> '' then
      OldPath := DirToAdd + ';' + OldPath
    else
      OldPath := DirToAdd;
    RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OldPath);
  end;
end;

procedure RemoveDirFromUserPath(DirToRemove: String);
var
  OldPath, NewPath, Part, NormTarget: String;
  P: Integer;
begin
  if not RegQueryStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', OldPath) then
    Exit;
  NormTarget := Lowercase(RemoveBackslashUnlessRoot(DirToRemove));
  NewPath := '';
  while OldPath <> '' do
  begin
    P := Pos(';', OldPath);
    if P > 0 then
    begin
      Part := Trim(Copy(OldPath, 1, P - 1));
      Delete(OldPath, 1, P);
    end
    else
    begin
      Part := Trim(OldPath);
      OldPath := '';
    end;
    if (Part <> '') and (Lowercase(RemoveBackslashUnlessRoot(Part)) <> NormTarget) then
    begin
      if NewPath <> '' then
        NewPath := NewPath + ';' + Part
      else
        NewPath := Part;
    end;
  end;
  RegWriteExpandStringValue(HKEY_CURRENT_USER, 'Environment', 'Path', NewPath);
end;

procedure StopRunningSplitchProcesses();
var
  ResultCode: Integer;
begin
  Exec('taskkill.exe', '/F /IM splitch.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM splitchw.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM llama-server.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM sd-server.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM sd-cli.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM python.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
  Exec('taskkill.exe', '/F /IM pythonw.exe', '', SW_HIDE, ewWaitUntilTerminated, ResultCode);
end;

procedure CurStepChanged(CurStep: TSetupStep);
begin
  if CurStep = ssInstall then
  begin
    StopRunningSplitchProcesses();
  end
  else if CurStep = ssPostInstall then
  begin
    WriteSplitchShim();
    SaveStringToFile(
      GetSplitchDataRoot() + '\install_meta.json',
      '{"mode":"bundle","version":"{#MyAppVersion}","install_dir":"' + AddBackslash(ExpandConstant('{app}')) + '"}' + #13#10,
      False
    );
    if WizardIsTaskSelected('addtopath') then
      AddDirToUserPath(GetSplitchBinDir());
  end;
end;

function InitializeUninstall(): Boolean;
var
  I: Integer;
  Arg: String;
  Choice: Integer;
begin
  Result := True;
  UninstallMode := 0; { default: keep models & user data }

  for I := 1 to ParamCount do
  begin
    Arg := Uppercase(ParamStr(I));
    if Arg = '/PURGE' then
      UninstallMode := 2
    else if Arg = '/KEEPMODELS' then
      UninstallMode := 1
    else if Arg = '/KEEPALL' then
      UninstallMode := 0;
  end;

  if not UninstallSilent then
  begin
    Choice := MsgBox(
      'Do you want to keep your downloaded AI models and user data (configs, chats, skills)?' + #13#10 + #13#10 +
      'Click YES to keep models and user data.' + #13#10 +
      'Click NO to choose between keeping models only or purging EVERYTHING.',
      mbConfirmation, MB_YESNOCANCEL);
    if Choice = IDCANCEL then
    begin
      Result := False;
      Exit;
    end
    else if Choice = IDYES then
    begin
      UninstallMode := 0;
    end
    else
    begin
      Choice := MsgBox(
        'Keep your downloaded AI models (erase chats, configs, and app data only)?' + #13#10 + #13#10 +
        'Click YES to keep models only.' + #13#10 +
        'Click NO to PURGE EVERYTHING (models, engines, chats, configs, and Splitch folder).',
        mbConfirmation, MB_YESNOCANCEL);
      if Choice = IDCANCEL then
      begin
        Result := False;
        Exit;
      end
      else if Choice = IDYES then
        UninstallMode := 1
      else
        UninstallMode := 2;
    end;
  end;

  StopRunningSplitchProcesses();
end;

procedure CurUninstallStepChanged(CurUninstallStep: TUninstallStep);
var
  DataRoot, BinDir: String;
  FindRec: TFindRec;
begin
  if CurUninstallStep = usPostUninstall then
  begin
    DataRoot := GetSplitchDataRoot();
    BinDir := GetSplitchBinDir();

    RemoveDirFromUserPath(BinDir);
    DeleteFile(ExpandConstant('{userstartup}\Splitch Tray.lnk'));
    DeleteFile(ExpandConstant('{userprograms}\Splitch.lnk'));
    DeleteFile(BinDir + '\splitch.cmd');
    DeleteFile(BinDir + '\llama-server.cmd');
    DeleteFile(BinDir + '\sd-server.cmd');
    DeleteFile(BinDir + '\sd-cli.cmd');
    DeleteFile(BinDir + '\strata.cmd');
    DelTree(DataRoot + '\engines', True, True, True);
    DelTree(DataRoot + '\node', True, True, True);

    if UninstallMode = 1 then
    begin
      { Keep models\ directory only; wipe all other files/folders under DataRoot }
      if FindFirst(DataRoot + '\*', FindRec) then
      begin
        try
          repeat
            if (FindRec.Name <> '.') and (FindRec.Name <> '..') and (Lowercase(FindRec.Name) <> 'models') then
            begin
              if (FindRec.Attributes and FILE_ATTRIBUTE_DIRECTORY) <> 0 then
                DelTree(DataRoot + '\' + FindRec.Name, True, True, True)
              else
                DeleteFile(DataRoot + '\' + FindRec.Name);
            end;
          until not FindNext(FindRec);
        finally
          FindClose(FindRec);
        end;
      end;
    end
    else if UninstallMode = 2 then
    begin
      { Purge everything }
      DelTree(DataRoot, True, True, True);
    end;
  end;
end;
