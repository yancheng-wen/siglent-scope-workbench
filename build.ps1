param(
    [string] $Python = 'python',
    [string] $Output = (Join-Path $PSScriptRoot 'dist')
)

$ErrorActionPreference = 'Stop'
$name = 'ScopeWorkbench'
$build = Join-Path $PSScriptRoot 'build'
New-Item -ItemType Directory -Path $build,$Output -Force | Out-Null
$env:PYINSTALLER_CONFIG_DIR = Join-Path $build 'pyinstaller-cache'
$entry = Join-Path $PSScriptRoot 'scope_app.py'
& $Python -B -m PyInstaller --noconfirm --onedir --windowed --noupx --name $name --specpath $build --workpath $build --distpath $Output $entry
if ($LASTEXITCODE -ne 0) { throw 'Unable to build the Windows application.' }

$app = Join-Path $Output $name
Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'README.md'), (Join-Path $PSScriptRoot 'LICENSE'), (Join-Path $PSScriptRoot 'THIRD_PARTY.md') -Destination $app
$docs = Join-Path $app 'docs'
New-Item -ItemType Directory -Path $docs -Force | Out-Null
Copy-Item -Path (Join-Path $PSScriptRoot 'docs\*') -Destination $docs
$licenses = Join-Path $app 'licenses'
New-Item -ItemType Directory -Path $licenses -Force | Out-Null
Copy-Item -Path (Join-Path $PSScriptRoot 'licenses\*') -Destination $licenses

$zip = Join-Path $Output "$name-Windows-x64.zip"
@'
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile

app, destination = map(Path, sys.argv[1:])
qt = Path("_internal/PyQt5/Qt5")
qt_files = {
    "Qt5Core.dll", "Qt5Gui.dll", "Qt5Widgets.dll", "qwindows.dll",
    "qwindowsvistastyle.dll", "qoffscreen.dll", "MSVCP140.dll",
    "MSVCP140_1.dll", "VCRUNTIME140.dll", "VCRUNTIME140_1.dll",
}
with ZipFile(destination, "w", compression=ZIP_DEFLATED, compresslevel=6) as archive:
    for file in sorted(app.rglob("*")):
        relative = file.relative_to(app)
        if file.is_file() and (qt not in relative.parents or file.name in qt_files):
            archive.write(file, Path(app.name) / relative)
'@ | & $Python -B - $app $zip
if ($LASTEXITCODE -ne 0) { throw 'Unable to archive the Windows application.' }
Get-FileHash -LiteralPath $zip -Algorithm SHA256
