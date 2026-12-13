@echo off
rem ============================================================================
rem  Launcher VideoDownloaderAI — avvio da sorgente
rem    1. verifica l'interprete (py -3 o python); senza: winget (fallback: msg)
rem    2. verifica le dipendenze pip; se mancano: pip install -r requirements.txt
rem    3. avvia il programma (argomenti in chain: --url, --folder, --start)
rem
rem  La build .exe non ha bisogno di questo file: le dipendenze viaggiano nel
rem  bundle (PyInstaller onedir) e il bootstrap interno si salta.
rem ============================================================================
setlocal
cd /d "%~dp0"

set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY (
    python --version >nul 2>&1 && set "PY=python"
)

if not defined PY (
    echo [VideoDownloaderAI] Python non trovato nel PATH.
    where winget >nul 2>&1
    if errorlevel 1 (
        echo [VideoDownloaderAI] winget mancante: installa Python 3.10+ da
        echo   https://www.python.org/downloads/  ^(spunta "Add python.exe to PATH"^)
        echo e rilancia questo file.
        pause
        exit /b 1
    )
    echo [VideoDownloaderAI] Installazione di Python 3.12 con winget...
    winget install -e --id Python.Python.3.12 --scope user --silent --accept-package-agreements --accept-source-agreements
    py -3 --version >nul 2>&1 && set "PY=py -3"
    if not defined PY (
        echo [VideoDownloaderAI] Installato, ma "py -3" non e' raggiungibile:
        echo chiudi questo prompt e rilancia il file.
        pause
        exit /b 1
    )
)

echo [VideoDownloaderAI] Verifica dipendenze...
%PY% -c "import customtkinter, yt_dlp, yt_dlp_ejs" >nul 2>&1
if errorlevel 1 (
    echo [VideoDownloaderAI] Dipendenze mancanti: pip install...
    %PY% -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [VideoDownloaderAI] pip install fallito: riprova a mano con
        echo   %PY% -m pip install -r requirements.txt
        pause
        exit /b 1
    )
)

%PY% -m video_downloader %*
endlocal
