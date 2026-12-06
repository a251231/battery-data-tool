param(
    [string]$Python = (Join-Path $PSScriptRoot '.build-venv\Scripts\python.exe')
)
$ErrorActionPreference = 'Stop'
$taskRoot = $PSScriptRoot
$version = & $Python -c "from neware_extract import EXTRACTOR_VERSION; print(EXTRACTOR_VERSION)"
if ($LASTEXITCODE -ne 0 -or $version -notmatch '^\d+\.\d+\.\d+$') { throw 'Invalid version' }
$binaryName = 'BatteryDataTool_' + $version.Replace('.','')
# Generate the shipped text from the same instructions displayed by the app.
$helpPath = Join-Path $taskRoot '使用说明.txt'
& $Python -c "from pathlib import Path; import sys; from app_help import HELP_TEXT; Path(sys.argv[1]).write_text(HELP_TEXT, encoding='utf-8', newline='\r\n')" $helpPath
if ($LASTEXITCODE -ne 0) { throw 'Failed to generate help' }
$pyInstallerArgs = @(
    '-m', 'PyInstaller',
    '--onefile', '--windowed', '--noupx',
    '--name', $binaryName,
    '--distpath', (Join-Path $taskRoot 'release_build'),
    '--workpath', (Join-Path $taskRoot 'build\pyinstaller'),
    '--specpath', (Join-Path $taskRoot 'build'),
    '--additional-hooks-dir', $taskRoot,
    '--hidden-import', 'PIL.ImageTk',
    '--hidden-import', 'matplotlib.backends.backend_agg',
    '--exclude-module', 'PySide6',
    '--exclude-module', 'PyQt5',
    '--exclude-module', 'PyQt6',
    '--exclude-module', 'scipy',
    '--exclude-module', 'pandas',
    '--exclude-module', 'IPython',
    '--exclude-module', 'pytest',
    '--exclude-module', 'matplotlib.tests',
    '--exclude-module', 'numpy.testing',
    '--add-data', ((Join-Path $taskRoot 'THIRD_PARTY_NOTICES.md') + ':.'),
    '--add-data', ((Join-Path $taskRoot '许可证') + ':许可证'),
    (Join-Path $taskRoot 'neware_app.py')
)
& $Python @pyInstallerArgs
if ($LASTEXITCODE -ne 0) { throw 'Build failed' }
Get-FileHash -LiteralPath (Join-Path $taskRoot ('release_build\' + $binaryName + '.exe')) -Algorithm SHA256
