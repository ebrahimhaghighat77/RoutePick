$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
$version = (Select-String -Path "$root\src\app.py" -Pattern '^VERSION = "(.+)"').Matches[0].Groups[1].Value
$parts = ($version.Split('.') + @('0', '0', '0', '0'))[0..3] -join ', '

New-Item -ItemType Directory -Force "$root\build" | Out-Null
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($parts), prodvers=($parts)),
  kids=[StringFileInfo([StringTable('040904B0', [
    StringStruct('ProductName', 'RoutePick'),
    StringStruct('FileDescription', 'RoutePick'),
    StringStruct('FileVersion', '$version'),
    StringStruct('ProductVersion', '$version'),
    StringStruct('LegalCopyright', 'MIT License'),
    StringStruct('OriginalFilename', 'RoutePick.exe')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])]
)
"@ | Set-Content -Encoding utf8 "$root\build\version.txt"

if (-not (Test-Path "$root\assets\icon.ico")) { py "$root\scripts\make_icon.py" }

py -m PyInstaller --noconfirm --clean --windowed --name RoutePick `
  --icon "$root\assets\icon.ico" `
  --version-file "$root\build\version.txt" `
  --add-data "$root\src\ui.html;." `
  --add-data "$root\assets\logo.svg;assets" --add-data "$root\assets\scidev.png;assets" `
  --paths "$root\src" `
  --exclude-module PyQt5 --exclude-module PyQt6 --exclude-module PySide2 --exclude-module PySide6 `
  --exclude-module qtpy --exclude-module gi --exclude-module cefpython3 --exclude-module cryptography --exclude-module bcrypt `
  --distpath "$root\dist" --workpath "$root\build" --specpath "$root\build" `
  "$root\src\app.py"
if ($LASTEXITCODE) { throw "PyInstaller failed" }

$makensis = @(
  (Get-Command makensis -ErrorAction SilentlyContinue).Source,
  "${env:ProgramFiles(x86)}\NSIS\makensis.exe",
  "$env:ProgramFiles\NSIS\makensis.exe"
) + (Get-ChildItem "$env:LOCALAPPDATA\electron-builder\Cache" -Recurse -Filter makensis.exe -ErrorAction SilentlyContinue | Select-Object -ExpandProperty FullName) |
  Where-Object { $_ -and (Test-Path $_) } | Select-Object -First 1
if (-not $makensis) { throw "NSIS not found. Install it from https://nsis.sourceforge.io or with: winget install NSIS.NSIS" }

& $makensis /V2 "/DVERSION=$version" "$root\installer\RoutePick.nsi"
if ($LASTEXITCODE) { throw "makensis failed" }
Write-Host "Built $root\dist\RoutePick-Setup-$version.exe"
