"""`video_downloader` — il programma completo, autonomo e indipendente.

Nato come «Multi-Video Downloader» di Ultimate Video Translator AI, dalla
separazione definitiva vive in questo repo da solo: nessun import verso altre
applicazioni, nessun file di dati condiviso.

    video_downloader/
    ├── app.py        interfaccia + run_standalone() (entry point)
    ├── config.py     configurazione autonoma del programma
    ├── google_dns.py resolver DNS 8.8.8.8 opzionale per i download
    └── download/     core di download indipendente dalla GUI (yt-dlp, eventi, errori)

Avvio: `python -m video_downloader [--url URL] [--folder CARTELLA]`
Build exe: `python -m PyInstaller build.spec` → `VideoDownloaderAI.exe`.
"""
