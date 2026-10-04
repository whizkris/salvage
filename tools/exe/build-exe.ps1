# Builds dist\salvage.exe: one file, no Python needed on the target machine.
#   powershell -File tools\exe\build-exe.ps1 [-Venv <path to a venv with pyinstaller + pillow>]
param([string]$Venv = "$env:LOCALAPPDATA\salvage-build\venv")
$ErrorActionPreference = "Stop"
$repo = Split-Path -Parent (Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path))
$py = Join-Path $Venv "Scripts\python.exe"
if (-not (Test-Path $py)) {
    Write-Host "Creating the build environment in $Venv"
    python -m venv $Venv
    & $py -m pip install --quiet pyinstaller pillow
}
Set-Location $repo
$build = Join-Path $repo "build\exe"
New-Item -ItemType Directory -Force $build | Out-Null

$version = (Select-String -Path src\salvage\__init__.py -Pattern '__version__ = "(.+)"').Matches[0].Groups[1].Value
$parts = ($version.Split(".") + @("0", "0", "0"))[0..3] -join ", "
& $py tools\exe\make_icon.py "$build\salvage.ico"
@"
VSVersionInfo(
  ffi=FixedFileInfo(filevers=($parts), prodvers=($parts), mask=0x3f, flags=0x0, OS=0x40004,
                    fileType=0x1, subtype=0x0, date=(0, 0)),
  kids=[
    StringFileInfo([StringTable('040904B0', [
      StringStruct('CompanyName', 'Mark Isidore Nicholas Alexander'),
      StringStruct('FileDescription', 'salvage - careful data recovery'),
      StringStruct('FileVersion', '$version'),
      StringStruct('InternalName', 'salvage'),
      StringStruct('LegalCopyright', 'Copyright (c) 2026 Mark Isidore Nicholas Alexander. MIT licence.'),
      StringStruct('OriginalFilename', 'salvage.exe'),
      StringStruct('ProductName', 'salvage'),
      StringStruct('ProductVersion', '$version')])]),
    VarFileInfo([VarStruct('Translation', [1033, 1200])])
  ]
)
"@ | Set-Content -Encoding utf8 "$build\version.txt"

& $py -m PyInstaller --noconfirm --clean --onefile --console --name salvage `
    --icon "$build\salvage.ico" --version-file "$build\version.txt" `
    --paths src --collect-submodules salvage `
    --add-data "$repo\src\salvage\gui.html;salvage" --add-data "$repo\src\salvage\data;salvage\data" `
    --distpath dist --workpath "$build\work" --specpath $build `
    tools\exe\salvage_entry.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller failed" }

$exe = Join-Path $repo "dist\salvage.exe"
$hash = (Get-FileHash $exe -Algorithm SHA256).Hash.ToLower()
# Unix line ending, so `sha256sum -c salvage.exe.sha256` works as well as Get-FileHash
[IO.File]::WriteAllText("$exe.sha256", "$hash  salvage.exe`n")
Write-Host ("built {0}  {1:N1} MB  sha256 {2}" -f $exe, ((Get-Item $exe).Length / 1MB), $hash)
