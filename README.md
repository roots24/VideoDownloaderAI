# VideoDownloaderAI v1.12.0

![Piattaforma](https://img.shields.io/badge/piattaforma-Windows-blue) ![Python](https://img.shields.io/badge/Python-3.10%2B-blue) ![Licenza](https://img.shields.io/badge/licenza-MIT-green)

Programma desktop autonomo per Windows che scarica video e playlist con **yt-dlp**: coda con parallelismo, annullamento cooperativo, profili tipizzati, cookie dal browser e diagnosi degli errori in italiano. Nato come «Multi-Video Downloader» dentro Ultimate Video Translator AI, è oggi un **progetto indipendente**: non condivide codice né file di dati con altre app.

## 🚀 Installazione e avvio

```bash
pip install -r requirements.txt
python -m video_downloader [--url URL] [--folder CARTELLA] [--start]
```

La finestra si crea sotto una root Tk nascosta: chiudendola termina il processo. Con `--url` il video è precaricato in coda; con `--start` parte da solo. Per sviluppare: `pip install -e .[dev]` (versione e requisiti del pacchetto sono letti dagli stessi due file, quindi non c'è nulla da duplicare).

## 🐍 Bootstrap: dipendenze e Python

L'avvio da sorgente verifica le dipendenze **in background** (nessun blocco della finestra): ogni voce di `requirements.txt` è controllata per **importabilità e versione minima**, e se manca qualcosa parte `pip install -r requirements.txt` — esito nella riga "📦" dell'etichetta di stato (pip itself mancante viene riparato prima con `ensurepip`). Nella build `.exe` il bootstrap si salta: le dipendenze viaggiano nel bundle.

Per chi non ha Python, **`avvia.bat`** (launcher della distribuzione sorgente): cerca `py -3`/`python` e, senza interprete, installa Python 3.12 con winget (fallback: installer python.org in modalità silenziosa), poi verifica le dipendenze e avvia. Il minimo dichiarato è Python 3.10 (`requires-python`).

## 🗂 Struttura del progetto

| File / cartella | Descrizione |
|---|---|
| `video_downloader/app.py` | Interfaccia: coda, righe job, annullamento, interruttore DNS, diagnosi motore; tema e timeout di processo; `run_standalone()` è l'entry point (attiva il logging e attende i worker alla chiusura) |
| `video_downloader/config.py` | Configurazione autonoma: FFmpeg (risoluzione + auto-aggiornamento), logging, preferenze utente, costanti del motore — nessun side-effect all'import |
| `video_downloader/download/` | Core indipendente dalla GUI (`service`, `engine`, `profiles`, `errors`, `events`, `urls`) |
| `video_downloader/google_dns.py` | Risolutore DNS RFC-1035 (8.8.8.8/8.8.4.4), patch `getaddrinfo` refcounted, cache TTL, fallback di sistema |
| `video_downloader/bootstrap.py` | Verifica dipendenze/Python e autoinstallazione (pip + ensurepip, winget, installer python.org) |
| `avvia.bat` | Launcher per l'avvio da sorgente: installa Python (winget) e dipendenze se mancano, poi avvia |
| `bump_version.py` | Incremento di versione nel config e nel titolo del README |
| `pyproject.toml` | Pacchetto del programma: versione e dipendenze sono **dinamiche** (lette da `config.APP_VERSION` e `requirements.txt`, quindi nessuna duplicazione), più la configurazione di pytest |
| `.github/workflows/ci.yml` | CI: installa il pacchetto con `[dev]` e lancia la suite su `windows-latest` (Python 3.10, 3.12 e 3.13 — incluso il minimo dichiarato) a ogni push/PR |
| `BUGS--RISOLTI.md` | Storico dei bug dell'audit (B1→B14), tutti risolti: sintomo, causa con righe di codice, prova eseguita, fix applicato e test di regressione |

## 🧠 Architettura

Tre livelli con dipendenze rivolte verso l'interno: l'interfaccia conosce il core, il core non conosce l'interfaccia (né Tk).

```
GUI  →  service.DownloadService  →  engine.YtdlpBackend  →  yt-dlp
             │
             ├─ events.JobListener (progresso, stato, esito)
             ├─ profiles.Profile   (opzioni yt-dlp per profilo)
             └─ errors.DownloadError (tipo, messaggio, rimedio)
```

| Modulo | Contenuto |
|---|---|
| `service.py` | `Job`, `DownloadService`: thread pool con `max_parallel`, coda, annullamento cooperativo via `threading.Event`, riprovazioni con backoff solo sugli errori transitori, guardia sui duplicati, `from_config()`, `set_dns_scope_factory()`, `wait()` |
| `engine.py` | Unico punto che importa yt-dlp: `EngineSettings`, `detect_js_runtimes()`, `YtdlpBackend`, hook di progresso/annullamento e naming dell'output, `diagnose()` |
| `profiles.py` | `Profile` (dataclass immutabile), `PROFILES`, `categories()`, `labels()`, `get()`, `default_for()` — le etichette sono API pubblica salvata negli schemi, non vanno rinominate |
| `errors.py` | `DownloadError` con `code`, messaggio e rimedio in italiano; `classify()` è l'unico classificatore del testo di yt-dlp |
| `events.py` | `JobListener`, `JobState`, `ProgressSnapshot`, `ThrottledNotifier` (~7 aggiornamenti al secondo) |
| `urls.py` | Validazione URL: schema `http`/`https` esplicito e host obbligatorio |

### Requisiti anti-bot di YouTube

| Elemento | Perché |
|---|---|
| Runtime JavaScript (`js_runtimes`) | yt-dlp deve eseguire il JS del player per `nsig` e il Proof-of-Origin token; senza runtime i chunk rispondono 403 |
| `yt-dlp-ejs` | Fornisce gli script della challenge; se assenti e `YOUTUBE_ALLOW_REMOTE_EJS` è attivo, il motore li scarica da GitHub al primo download |
| `cookiesfrombrowser` (tupla) | La forma stringa da riga di comando viene ignorata in silenzio dall'API Python |
| Varianti cookie | Catena dichiarativa con/senza cookie: se il browser nega la lettura (Chrome su Windows usa App-Bound Encryption, yt-dlp#7271) il job riprova senza cookie invece di fallire |
| DNS Google | Spento di default: token e URL `googlevideo` sono legati alla sessione/IP dell'estrazione e un resolver diverso può provocare il 403 che voleva evitare |

> Lo scope DNS copre l'intero processo durante ogni tentativo (la patch sta su
> `socket.getaddrinfo`, non su un singolo socket): anche le chiamate di rete
> collaterali — check FFmpeg, componenti EJS remoti — passano dal resolver
> Google. È innocuo: tutte hanno il fallback di sistema, e il refcount tiene
> la patch finché l'ultimo job è attivo.

### Profili disponibili

| Categoria | Etichette |
|---|---|
| Compatibilità (H.264) | Android (MP4 H.264 - Compatibile), Apple/iOS (MP4 H.264 - Compatibile) |
| Alta Efficienza (HEVC) | Android High-Eff (H.265 / HEVC), iOS High-Eff (H.265 / HEVC) |
| Risoluzione | Qualità Massima (Originale 4K/8K), Professionale (MKV - Best Quality), 2K Alta Qualità (1440p MP4), Full HD (1080p MP4), HD (720p MP4), SD (480p MP4) |
| Audio | MP3 320 kbps, MP3 192 kbps |
| Legacy / Altri | AVI, MP4 universale |

## ⚙️ Costanti (`video_downloader/config.py`)

| Costante | Default | Effetto |
|---|---|---|
| `APP_VERSION` | `"1.11.0"` | Unica fonte della versione (titolo della finestra, README) |
| `DOWNLOADER_MAX_PARALLEL` | `3` | Download simultanei |
| `DOWNLOADER_RETRIES` | `10` | Retry di yt-dlp sul singolo chunk |
| `DOWNLOADER_RETRY_ATTEMPTS` | `3` | Riprovazioni dell'intero job (solo errori transitori) |
| `DOWNLOADER_SOCKET_TIMEOUT` | `30.0` | Timeout socket per singola operazione di rete del motore (diventa anche il default di processo) |
| `YOUTUBE_JS_RUNTIME` | `'auto'` | `auto`, un nome (`deno`, `node`, `bun`, `quickjs`) o `none` |
| `YOUTUBE_JS_RUNTIME_PATH` | `''` | Percorso del runtime: eseguibile o cartella |
| `YOUTUBE_ALLOW_REMOTE_EJS` | `True` | Consente il download dei componenti EJS mancanti |
| `DOWNLOAD_ARCHIVE_FILE` | `None` | Archivio yt-dlp per saltare i video già scaricati |
| `DOWNLOAD_NO_CHECK_CERTIFICATE` | `False` | Disattiva la verifica TLS (solo reti con SSL-inspection) |
| `DOWNLOAD_GOOGLE_DNS_ENABLED` | `False` | DNS Google durante i download; la GUI lo sovrascrive con la preferenza salvata |
| `DOWNLOAD_GOOGLE_DNS_SERVERS` | `('8.8.8.8', '8.8.4.4')` | Resolver dello scope |
| `DOWNLOAD_GOOGLE_DNS_TIMEOUT` | `3.0` s | Attesa per singolo server |
| `DOWNLOAD_GOOGLE_DNS_CACHE_TTL` | `300` s | TTL massimo della cache risoluzioni |

## 🗃 File locali generati

| File / cartella | Descrizione |
|---|---|
| `ffmpeg_persistent/` | L'unica installazione FFmpeg usata dal programma (build win64 scaricata da sola se manca/è vecchia): sta in `app_dir()/ffmpeg_persistent`, cioè **accanto all'.exe** nella build e alla root del progetto in sviluppo; è sostituibile a mano e persiste tra gli aggiornamenti |
| `ffmpeg_persistent/.vdai-managed` | Marker scritto dal programma dopo un download riuscito: certifica che il binario è gestito da lui e solo quello viene sostituito dal check automatico; un FFmpeg messo a mano (senza marker) non viene mai sovrascritto in silenzio |
| `ffmpeg_settings.txt` | Percorso FFmpeg scelto dall'utente; accanto all'eseguibile nella build, nella working directory in sviluppo |
| `user_settings.json` | Preferenze della GUI (oggi l'interruttore DNS Google); scrittura atomica `.tmp` + `os.replace` |
| `videodownloader.log` | Log rotante del programma (1 MB × 4 file max): accanto all'exe nella build, nella root del progetto in sviluppo; attivato da `config.setup_logging()` all'avvio di `run_standalone()` |

## 🧪 Test

```bash
python -m pytest tests/ -q
```

Suite headless (nessuna finestra, nessuna rete reale, yt-dlp simulato) su core (profili, opzioni, cookie, naming, classificazione errori), servizio (coda, parallelismo, annullamento, retry), DNS Google (pacchetti sintetici, cache TTL, refcount, scope), config (gerarchia di risoluzione di FFmpeg: exe → file di preferenza → cartella casa → PATH, check di obsolescenza, cartella sola lettura) e collante GUI/core. Il conteggio NON è duplicato qui (era un numero divergente tra README e CI: bug B9): `python -m pytest tests/ --collect-only -q` lo restituisce in tempo reale.

`addopts`, `testpaths` e `pythonpath` sono già in `pyproject.toml`, quindi anche un semplice `pytest` funziona da qualsiasi cartella. La stessa suite gira automaticamente su CI (`.github/workflows/ci.yml`): `windows-latest` con Python 3.10, 3.12 e 3.13 (il minimo dichiarato `requires-python` è testato davvero, B14) a ogni push/PR, installando il pacchetto con `pip install -e .[dev]` (così la build del pacchetto è verificata insieme ai test).

## 📦 Compilazione (.exe)

Build **onedir**: l'eseguibile resta piccolo e FFmpeg vive in una cartella accanto, sostituibile a mano.

```bash
pip install pyinstaller
python -m PyInstaller build.spec   # dist/VideoDownloaderAI/VideoDownloaderAI.exe
```

La specifica raccoglie il pacchetto, i file dati di `yt-dlp-ejs` (necessari alla challenge anche offline) e la cartella FFmpeg; se `yt-dlp-ejs` non è installato la build avvisa e l'exe scaricherà i componenti da GitHub al primo avvio.

## 🐞 Bug

Tutti i bug dell'audit (B1→B14) sono **risolti** e restano tracciati in
[`BUGS--RISOLTI.md`](BUGS--RISOLTI.md) come storico: una voce per bug con sintomo, causa,
prova eseguita, fix applicato e test di regressione ora presente nella suite — `pytest`
non è più verde sopra un bug vivo.

## 📚 Cronologia

Il programma nasce come seconda applicazione di Ultimate Video Translator AI (v1.8→v1.10: core riprogettato a pacchetto, processo separato, config autonoma). Con la separazione definitiva diventa progetto indipendente: un solo prodotto, una sola versione, zero dipendenze dall'app di traduzione.

## 📄 Licenza

MIT — vedi il file [`LICENSE`](LICENSE). Nota: le dipendenze restano di proprietà dei rispettivi autori e mantengono la propria licenza (`yt-dlp` è Unlicense/public domain, `customtkinter` è MIT, la build FFmpeg scaricata in `ffmpeg_persistent/` è GPL di terzi scaricata a runtime e non distribuita in questo repo).
