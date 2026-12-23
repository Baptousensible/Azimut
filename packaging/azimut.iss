; Installeur Windows d'Azimut (Inno Setup 6.3+, gratuit).
; Compilation : ISCC.exe /DAppVersion=1.2.3 packaging\azimut.iss   (depuis la racine du dépôt)
;               ARM64 : ajouter /DAzimutArm64=1 (même script, exécutables ARM64)
; Prérequis : dist\Azimut\ (python packaging\build.py) et packaging\azimut.ico (python packaging\make_icons.py).
; Résultat : release\Azimut-<version>-windows-x64-setup.exe (ou -windows-arm64-setup.exe)

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

; Architecture : x64 par défaut ; /DAzimutArm64=1 produit l'installeur ARM64 (Windows 11 ARM64).
; L'installeur ARM64 embarque ExifTool (Perl x64, émulé) : arm64 et x64compatible (Windows 11).
#ifdef AzimutArm64
  #define ArchAllowed "arm64 and x64compatible"
  #define ArchInstallMode "arm64"
  #define ArchSuffix "windows-arm64"
#else
  #define ArchAllowed "x64compatible"
  #define ArchInstallMode "x64compatible"
  #define ArchSuffix "windows-x64"
#endif

[Setup]
; Identifiant stable de l'application : NE PAS le modifier d'une version à l'autre (mises à jour sur place).
AppId={{6E2B8C1A-4F37-4D59-A1C8-3B9E7D50F2A4}
AppName=Azimut
AppVersion={#AppVersion}
AppVerName=Azimut {#AppVersion}
AppPublisher=Azimut
; Page de licence : LICENSE est à la racine du dépôt (obligatoire).
LicenseFile=..\LICENSE
DefaultDirName={autopf}\Azimut
DefaultGroupName=Azimut
DisableProgramGroupPage=yes
OutputDir=..\release
OutputBaseFilename=Azimut-{#AppVersion}-{#ArchSuffix}-setup
SetupIconFile=azimut.ico
UninstallDisplayIcon={app}\Azimut.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed={#ArchAllowed}
ArchitecturesInstallIn64BitMode={#ArchInstallMode}
; Installation sans droits administrateur par défaut (dans le profil de l'utilisateur) ; la boîte de
; dialogue propose l'installation pour tous les utilisateurs si la personne le souhaite.
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
; Ferme proprement Azimut (Restart Manager) avant de remplacer les fichiers ; l'UI lance
; l'installeur puis quitte, ce qui laisse à Windows le temps de libérer l'exécutable.
CloseApplications=yes
; Signature Authenticode facultative :
;   ISCC.exe /DAppVersion=1.2.3 /DAppSignTool=1 /Sazimut="<outil> $f" packaging\azimut.iss
#ifdef AppSignTool
SignTool=azimut
SignedUninstaller=yes
#endif

[Languages]
Name: "french"; MessagesFile: "compiler:Languages\French.isl"
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "..\dist\Azimut\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\Azimut"; Filename: "{app}\Azimut.exe"
Name: "{autodesktop}\Azimut"; Filename: "{app}\Azimut.exe"; Tasks: desktopicon

[Run]
Filename: "{app}\Azimut.exe"; Description: "{cm:LaunchProgram,Azimut}"; Flags: nowait postinstall skipifsilent
