; Video Cleanup Inno Setup Script
; Build the exe first (python build.py), then compile with: iscc video_cleanup.iss
; Requires Inno Setup 6+

#define MyAppName "Video Cleanup"
#ifndef MyAppVersion
  #define MyAppVersion "1.2.1"      ; normally passed in: ISCC /DMyAppVersion=<__version__>
#endif
#define MyAppPublisher "mythicalkingdom"
#define MyAppURL "https://github.com/mythicalkingdom/video-cleanup"
#define MyAppExeName "VideoCleanup.exe"

[Setup]
AppId={{9917AC93-F14A-4A1C-A845-BD17FF0ADAC4}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
AppUpdatesURL={#MyAppURL}
DefaultDirName={autopf}\{#MyAppName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
OutputDir=dist\installer
OutputBaseFilename=VideoCleanup_setup
SetupIconFile=video_cleanup.ico
UninstallDisplayIcon={app}\video_cleanup.ico
LicenseFile=LICENSE
Compression=lzma
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64os
ArchitecturesAllowed=x64os
PrivilegesRequired=admin
UsePreviousAppDir=no
DisableDirPage=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "dist\VideoCleanup.exe"; DestDir: "{app}"; Flags: ignoreversion
Source: "video_cleanup.ico"; DestDir: "{app}"; Flags: ignoreversion
; Optional: ship ffmpeg.exe and ffprobe.exe next to the app (it looks there if they are not on PATH)
; Source: "ffmpeg\ffmpeg.exe"; DestDir: "{app}"; Flags: ignoreversion
; Source: "ffmpeg\ffprobe.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\video_cleanup.ico"
Name: "{commondesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; IconFilename: "{app}\video_cleanup.ico"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "{cm:LaunchProgram,{#StringChange(MyAppName, '&', '&&')}}"; Flags: nowait postinstall skipifsilent

[UninstallDelete]
Type: filesandordirs; Name: "{app}"
