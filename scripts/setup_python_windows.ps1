$ErrorActionPreference = 'Stop'
$ProjectRoot = Split-Path -Parent $PSScriptRoot
Set-Location $ProjectRoot

Write-Host 'Menyiapkan environment Python Kargo...' -ForegroundColor Cyan

try {
    & py -3.14 --version
} catch {
    throw 'Python Launcher atau CPython 3.14 tidak ditemukan. Pasang CPython 3.14 64-bit terlebih dahulu.'
}
if ($LASTEXITCODE -ne 0) {
    throw 'CPython 3.14 tidak ditemukan. Pasang CPython 3.14 64-bit terlebih dahulu.'
}

$VenvPython = Join-Path $ProjectRoot '.venv\Scripts\python.exe'
if (-not (Test-Path $VenvPython)) {
    & py -3.14 -m venv (Join-Path $ProjectRoot '.venv')
    if ($LASTEXITCODE -ne 0) {
        throw 'Gagal membuat virtual environment .venv.'
    }
}

Write-Host 'Memperbarui pip...' -ForegroundColor Cyan
& $VenvPython -m pip install --upgrade pip
if ($LASTEXITCODE -ne 0) {
    throw 'Gagal memperbarui pip.'
}

# Original and fork share the same import namespace (`qdarktheme`).
# Remove the old distribution first so its files cannot shadow the fork.
Write-Host 'Membersihkan distribusi PyQtDarkTheme original jika masih terpasang...' -ForegroundColor Cyan
& $VenvPython -m pip uninstall -y pyqtdarktheme
if ($LASTEXITCODE -ne 0) {
    throw 'Gagal membersihkan distribusi pyqtdarktheme original.'
}

Write-Host 'Memasang dependensi dari requirements.txt...' -ForegroundColor Cyan
& $VenvPython -m pip install -r (Join-Path $ProjectRoot 'requirements.txt')
if ($LASTEXITCODE -ne 0) {
    throw 'Instalasi dependensi gagal. Simpan pesan error untuk diperiksa.'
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
$EnvFile = Join-Path $ProjectRoot '.env'
$EnvExample = Join-Path $ProjectRoot '.env.example'
if (-not (Test-Path $EnvFile) -and (Test-Path $EnvExample)) {
    Copy-Item $EnvExample $EnvFile
    Write-Host 'Template .env dibuat. Isi SUPABASE_URL dan SUPABASE_PUBLISHABLE_KEY sebelum menggunakan koneksi Supabase.' -ForegroundColor Yellow
}

Write-Host ''
Write-Host 'Setup Python selesai.' -ForegroundColor Green
Write-Host "Jalankan aplikasi dengan: $VenvPython main.py"
