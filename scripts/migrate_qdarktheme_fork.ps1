$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

$VenvPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $VenvPython)) {
    throw 'Virtual environment .venv tidak ditemukan. Jalankan scripts\setup_python_windows.ps1 terlebih dahulu.'
}

$PythonMinor = & $VenvPython -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}')"
if ($LASTEXITCODE -ne 0 -or $PythonMinor.Trim() -ne '3.14') {
    throw "Virtual environment harus menggunakan Python 3.14, terdeteksi: $PythonMinor"
}

Write-Host 'Membersihkan distribusi PyQtDarkTheme original...' -ForegroundColor Cyan
& $VenvPython -m pip uninstall -y pyqtdarktheme
if ($LASTEXITCODE -ne 0) {
    throw 'Gagal menghapus distribusi pyqtdarktheme original.'
}

Write-Host 'Memasang PyQtDarkTheme Fork 2.3.6...' -ForegroundColor Cyan
& $VenvPython -m pip install --force-reinstall 'pyqtdarktheme-fork==2.3.6'
if ($LASTEXITCODE -ne 0) {
    throw 'Gagal memasang pyqtdarktheme-fork==2.3.6.'
}

Write-Host 'Memeriksa konflik dependensi...' -ForegroundColor Cyan
& $VenvPython -m pip check
if ($LASTEXITCODE -ne 0) {
    throw 'pip check menemukan konflik dependensi. Simpan output untuk diperiksa.'
}

$VerifyCode = @'
from importlib import metadata
import qdarktheme

fork_version = metadata.version("pyqtdarktheme-fork")
try:
    original_version = metadata.version("pyqtdarktheme")
except metadata.PackageNotFoundError:
    original_version = None

if fork_version != "2.3.6":
    raise SystemExit(f"Versi fork tidak sesuai: {fork_version}")
if original_version is not None:
    raise SystemExit(f"Distribusi original masih terpasang: {original_version}")

print(f"OK: pyqtdarktheme-fork {fork_version}")
print(f"qdarktheme import: {qdarktheme.__file__}")
'@

Write-Host 'Memverifikasi distribusi dan modul import...' -ForegroundColor Cyan
$VerifyScriptPath = Join-Path $env:TEMP ("kargo_verify_qdarktheme_{0}.py" -f ([guid]::NewGuid().ToString('N')))
$Utf8NoBom = New-Object System.Text.UTF8Encoding($false)
try {
    [System.IO.File]::WriteAllText($VerifyScriptPath, $VerifyCode, $Utf8NoBom)
    & $VenvPython $VerifyScriptPath
    $VerifyExitCode = $LASTEXITCODE
}
finally {
    if (Test-Path $VerifyScriptPath) {
        Remove-Item $VerifyScriptPath -Force -ErrorAction SilentlyContinue
    }
}
if ($VerifyExitCode -ne 0) {
    throw "Verifikasi PyQtDarkTheme Fork gagal (exit code $VerifyExitCode). Periksa error Python di atas."
}
Write-Host ''
Write-Host 'Migrasi tema selesai. Jalankan ulang Kargo untuk menguji tampilan.' -ForegroundColor Green
