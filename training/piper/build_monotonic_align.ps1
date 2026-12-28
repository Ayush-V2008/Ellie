# Builds piper_tts.train.vits.monotonic_align.core for the Windows wheel, which
# ships without the compiled Cython extension. Uses MSYS2 UCRT64 gcc (no MSVC
# Build Tools on this machine). Run from the repo root after installing
# piper-tts[train] into .venv_piper.
$ErrorActionPreference = "Stop"
$py = ".\.venv_piper\Scripts\python.exe"
$pkg = ".venv_piper\Lib\site-packages\piper_tts\train\vits\monotonic_align"
$gcc = "C:\msys64\ucrt64\bin\gcc.exe"
$corePyx = "training\piper\core.pyx"

if (-not (Test-Path $corePyx)) {
    Invoke-WebRequest -Uri "https://raw.githubusercontent.com/OHF-Voice/piper1-gpl/main/src/piper_tts/train/vits/monotonic_align/core.pyx" -OutFile $corePyx
}
Copy-Item $corePyx "$pkg\core.pyx" -Force
& $py -m cython "$pkg\core.pyx" -3 -o "$pkg\core.c"
if ($LASTEXITCODE -ne 0) { throw "cython failed" }

$info = & $py -c "import sysconfig, numpy; print(sysconfig.get_paths()['include']); print(numpy.get_include()); print(sysconfig.get_config_var('LIBDIR'))"
$pyInc, $npInc, $libDir = $info
New-Item -ItemType Directory -Force -Path "$pkg\monotonic_align" | Out-Null
& $gcc -O3 -shared -DMS_WIN64 -I"$pyInc" -I"$npInc" "$pkg\core.c" -o "$pkg\monotonic_align\core.cp313-win_amd64.pyd" -L"$libDir" -lpython313
if ($LASTEXITCODE -ne 0) { throw "gcc failed" }
& $py -c "from piper_tts.train.vits.monotonic_align import maximum_path; print('monotonic_align ok')"
