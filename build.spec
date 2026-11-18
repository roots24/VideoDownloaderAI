# -*- mode: python ; coding: utf-8 -*-
# Configurazione PyInstaller di VideoDownloaderAI (versione: config.APP_VERSION).
# Build: python -m PyInstaller build.spec
# Output: dist/VideoDownloaderAI/  (modalita' ONEDIR)
#   - VideoDownloaderAI.exe        (eseguibile del programma)
#   - _internal/                   (moduli Python)
#   - ffmpeg/                      (binari FFmpeg separati, accanto all'exe)

import os
import shutil
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

# La cartella ffmpeg_persistent/ è gitignored: PyInstaller fallisce se un glob
# datas non corrisponde a nulla, quindi la includiamo solo se esiste.
datas = [('ffmpeg_settings.txt', '.')] if os.path.exists('ffmpeg_settings.txt') else []

hiddenimports = [
    'customtkinter',
    'yt_dlp',
    # Pacchetto video_downloader: PyInstaller segue gli import statici a partire
    # dallo script, ma i sottomoduli caricati dinamicamente vanno forzati.
    'video_downloader',
    'video_downloader.config',
    'video_downloader.google_dns',
    'video_downloader.download',
    'video_downloader.download.engine',
    'video_downloader.download.errors',
    'video_downloader.download.events',
    'video_downloader.download.profiles',
    'video_downloader.download.service',
    'video_downloader.download.urls',
]

# yt-dlp-ejs contiene i file JavaScript con cui yt-dlp risolve la challenge di
# YouTube (nsig + Proof-of-Origin token): vanno raccolti nei datas, NON solo nel
# modulo Python, altrimenti la build pacchettizzata risponde 403 a ogni download.
try:
    import yt_dlp_ejs  # noqa: F401
    datas += collect_data_files('yt_dlp_ejs')
    hiddenimports += collect_submodules('yt_dlp_ejs')
except ImportError:
    print('[spec] ATTENZIONE: yt-dlp-ejs non installato: l\'exe scarichera\' i '
          'componenti da GitHub al primo avvio (serve rete). '
          'pip install -r requirements-downloader.txt per un bundle offline.')

def _ffmpeg_datas(folder):
    """Lista file di una cartella ffmpeg (esclude residui di download)."""
    return [(os.path.join(folder, f), folder) for f in os.listdir(folder)
            if os.path.isfile(os.path.join(folder, f)) and f != '_temp_download']

if os.path.isdir('ffmpeg_persistent'):
    datas += _ffmpeg_datas('ffmpeg_persistent')
elif os.path.isdir('ffmpeg'):
    datas += _ffmpeg_datas('ffmpeg')

a = Analysis(
    # Entry point del pacchetto: `python -m video_downloader` in sviluppo.
    ['video_downloader/__main__.py'],
    pathex=['.'],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    # Il programma scarica e non traduce: moduli di apps esterne (edge_tts,
    # deep_translator, langdetect, pydub, tkinterdnd2) restano fuori dal bundle
    # (exe piu' piccolo e avvio piu' rapido). Sono nomi che qui non esistono:
    # excludes e' una rete di protezione, non una dipendenza.
    excludes=['edge_tts', 'deep_translator', 'langdetect', 'pydub',
              'tkinterdnd2', 'gui', 'logic'],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='VideoDownloaderAI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    # Applicazione GUI autonoma: nessun terminale. Per i log da console
    # (diagnosi 403) impostare console=True e rilanciare la build.
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='VideoDownloaderAI',
)

# Sposta FFmpeg da _internal/ alla cartella accanto all'eseguibile: e' visibile e
# aggiornabile manualmente (pulsante "Update FFmpeg Engine" e config.get_ffmpeg_path).
for folder in ('ffmpeg', 'ffmpeg_persistent'):
    src = os.path.join('dist', coll.name, '_internal', folder)
    dst = os.path.join('dist', coll.name, folder)
    if os.path.isdir(src):
        if os.path.isdir(dst):
            shutil.rmtree(dst)
        shutil.move(src, dst)
