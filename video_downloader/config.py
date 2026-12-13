"""Configurazione autonoma del programma: Multi-Video Downloader.

Questo modulo contiene SOLO cio' che serve all'app (`app.py`, `google_dns.py`
e il core `video_downloader/download/`). Il programma e' autonomo: nessun
import verso altre applicazioni, nessun file di dati condiviso con esse.

Nessun side-effect all'import (il modulo viene importato anche dal core e dai
test, headless): il tema dell'interfaccia e il timeout socket di processo
stanno in `app.py`, dove nasce davvero il processo dell'app; il logging si
attiva con `setup_logging()` dall'entry point.
"""
import json
import logging
import logging.handlers
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request
import zipfile

# ==============================================================================
# VERSIONE (fonte unica di verita' del programma)
# ==============================================================================
# Mai hardcodare la versione altrove (titolo, spec, README): usare
# config.APP_VERSION. bump_version.py aggiorna questo file e il titolo README.
APP_VERSION = "1.12.0"
# ==============================================================================
# FFmpeg (risoluzione del binario + auto-aggiornamento)
# ==============================================================================
# Il binario vive in `ffmpeg_persistent/` nella cartella "casa" del programma:
# accanto all'eseguibile nella build .exe, alla root del progetto in sviluppo.
# E' la UNICA installazione usata dal programma ed e' un file sostituito a mano.
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def is_frozen() -> bool:
    """True quando il programma gira dall'exe PyInstaller (bundle onedir)."""
    return hasattr(sys, '_MEIPASS')


def app_dir() -> str:
    """Cartella casa del programma: quella dell'eseguibile congelato, la root del
    progetto in sviluppo. E' cio' che rende FFmpeg un file visibile e sostituibile
    a mano dopo la build (NON dentro `_internal/`, dove PyInstaller scarica tutto
    il resto: li' dentro nessuno cercherebbe FFmpeg per cambiarlo)."""
    if is_frozen():
        return os.path.dirname(os.path.abspath(sys.executable))
    return PROJECT_ROOT


def get_ffmpeg_path():
    """Risolve FFmpeg con priorita' gerarchica:
    1. directory salvata in `ffmpeg_settings.txt` (accanto all'exe, o la working
       directory in sviluppo);
    2. `ffmpeg_persistent/` nella cartella casa (`app_dir()`);
    3. `bin/` nella working directory;
    4. fallback al comando 'ffmpeg' nel PATH di sistema."""
    install_dir = get_ffmpeg_install_dir()
    ffmpeg_exe = os.path.join(install_dir, 'ffmpeg.exe')
    if os.path.exists(ffmpeg_exe):
        return ffmpeg_exe

    local_bin = os.path.join(os.getcwd(), 'bin', 'ffmpeg.exe')
    if os.path.exists(local_bin):
        return local_bin

    return 'ffmpeg'


def save_ffmpeg_path(path):
    """Salva il percorso dell'eseguibile aggiornando la directory di installazione."""
    save_ffmpeg_install_dir(os.path.dirname(path))


def _settings_path():
    """Percorso del file ffmpeg_settings.txt.
    Frozen (.exe): accanto all'eseguibile (scrivibile e persistente).
    Sviluppo: nella working directory corrente (comportamento storico)."""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(os.path.dirname(sys.executable), 'ffmpeg_settings.txt')
    return os.path.join(os.getcwd(), 'ffmpeg_settings.txt')


def get_ffmpeg_install_dir():
    """Recupera la directory di installazione preferita per FFmpeg: quella salvata
    in `ffmpeg_settings.txt` se esiste e punti a una cartella valida, altrimenti
    la `ffmpeg_persistent/` della cartella casa (`app_dir()`: accanto all'exe
    nella build, root del progetto in sviluppo)."""
    settings_file = _settings_path()
    try:
        if os.path.exists(settings_file):
            with open(settings_file, 'r') as f:
                path = f.read().strip()
                if path and os.path.isdir(path):
                    return path
    except OSError:
        pass  # file di preferenze illeggibile: si ripiega sulla cartella casa
    default_dir = os.path.join(app_dir(), 'ffmpeg_persistent')
    try:
        os.makedirs(default_dir, exist_ok=True)
    except OSError:
        # B4: cartella casa non scrivibile (exe in Program Files, checkout in
        # sola lettura, antivirus) — `import config` NON deve fallire: con
        # console=False l'utente vedrebbe solo un doppio click senza risposta.
        # Si ripiega su una cache temporanea; check_and_update_ffmpeg() la
        # ricreera' quando (e se) servira' un aggiornamento.
        fallback = os.path.join(tempfile.gettempdir(), 'ffmpeg_persistent')
        try:
            os.makedirs(fallback, exist_ok=True)
        except OSError:
            pass
        return fallback
    return default_dir


def save_ffmpeg_install_dir(path):
    """Salva la directory di installazione preferita per FFmpeg.

    Scrittura su file temporaneo + `os.replace` (la stessa delle preferenze
    utente): un processo morto a meta' scrittura non deve lasciare un file di
    preferenze troncato accanto a quello buono."""
    settings_file = _settings_path()
    cartella = os.path.dirname(settings_file)
    if cartella:
        os.makedirs(cartella, exist_ok=True)
    temporaneo = settings_file + '.tmp'
    try:
        with open(temporaneo, 'w', encoding='utf-8') as f:
            f.write(path)
        os.replace(temporaneo, settings_file)
    except OSError:
        try:
            os.remove(temporaneo)      # niente file parziale accanto a quello buono
        except OSError:
            pass
        raise


# Anno minimo di build accettato dal check di obsolescenza FFmpeg. L'anno va
# letto SOLO dalla riga della versione, prendendo il piu' recente: nella prima
# riga compare sempre anche l'inizio del copyright ("Copyright (c) 2000-2026
# the FFmpeg developers") e `re.search` sul primo anno dell'output restituiva
# sempre 2000, giudicando obsolete anche le build recentissime (bug B1).
FFMPEG_MIN_BUILD_YEAR = 2024
# Marker che certifica che il binario nella cartella di installazione e' stato
# messo li' dal programma dopo un download riuscito: solo quello viene
# sostituito dal check automatico. Un FFmpeg messo a mano (nessun marker) — il
# README promette "sostituibile a mano e persiste tra gli aggiornamenti" — non
# viene mai sovrascritto in silenzio (bug B1).
FFMPEG_MANAGED_MARKER = '.vdai-managed'


def _member_sicuro(nome: str) -> bool:
    """Un membro dell'archivio FFmpeg va estratto solo se resta dentro la
    cartella di destinazione: percorsi assoluti (anche root-relative come
    `/evil.exe`, che su Windows `isabs` non riconosce per mancanza di drive),
    drive letter e componenti `..` (zip-slip) vengono saltati. La sorgente e'
    fidata (release BtbN) ma l'archivio e' un file scaricato da rete: la
    verifica costa una riga."""
    normalizzato = os.path.normpath(nome.replace('/', os.sep))
    parti = normalizzato.split(os.sep)
    return (not os.path.isabs(normalizzato)
            and parti[0] not in ('', '..', ':'))


def _ffmpeg_build_is_old(stdout) -> bool:
    """True solo se la RIGA della versione dichiara una build meno recente
    dell'anno minimo. Con output senza anni (`ffmpeg version N-12345-gabc`)
    NON si forza il re-download: comportamento storico preservato."""
    prima_riga = (stdout or '').splitlines()[0] if stdout else ''
    anni = [int(a) for a in re.findall(r'(?:19|20)\d{2}', prima_riga)]
    # L'anno della build e' il piu' alto presente nella riga della versione
    # (git-YYYY-MM-DD, 7.1-YYYY-, il 2026 del copyright a fine riga), non il
    # primo dell'intervallo di copyright che apre a 2000.
    return bool(anni) and max(anni) < FFMPEG_MIN_BUILD_YEAR


def set_ffmpeg_bin(path):
    """Aggiorna il percorso FFmpeg a runtime e lo antepone al PATH di processo,
    cosi' i post-processori di yt-dlp (merge/mux) usano il binario aggiornato.
    Nessun pydub qui: il downloader non sintetizza voce."""
    global FFMPEG_BIN
    FFMPEG_BIN = path
    install_dir = os.path.dirname(path)
    if install_dir:
        current = os.environ.get('PATH', '')
        if install_dir not in current.split(os.pathsep):
            os.environ['PATH'] = install_dir + os.pathsep + current


def check_and_update_ffmpeg(custom_install_dir=None, *, force=False):
    """Auto-aggiornamento del motore FFmpeg: se il binario manca o e' vecchio,
    scarica l'ultima release win64-gpl-shared da GitHub, estrae in una temp
    folder e copia i binari nella directory di installazione.

    Ritorna la terna `(successo, messaggio, genere)` con `genere` uno di:
      'updated'  binario scaricato e installato;
      'uptodate' binario attuale ok, niente da fare;
      'skipped'  nessuna azione possibile (piattaforma non supportata, oppure
                 FFmpeg installato a mano e non gestito dal programma);
      'error'    fallimento del download/estrazione.
    Il chiamante non deve mai riconoscere l'esito dal testo del messaggio
    (euristica fragile, bug B7): usi il `genere`. Con `force=True` (pulsante
    "Update FFmpeg Engine") il binario viene sostituito anche se non porta il
    marker `.vdai-managed` di un FFmpeg installato a mano."""
    if sys.platform != 'win32':
        return False, ("Download automatico FFmpeg non supportato su questa piattaforma "
                       "(build disponibili solo per Windows): installa ffmpeg manualmente "
                       "(es. 'brew install ffmpeg' o 'sudo apt install ffmpeg')"), 'skipped'
    install_dir = custom_install_dir if custom_install_dir else get_ffmpeg_install_dir()
    local_ffmpeg_exe = os.path.join(install_dir, 'ffmpeg.exe')

    try:
        exists = os.path.exists(local_ffmpeg_exe)
        is_old = False
        if exists:
            res = subprocess.run([local_ffmpeg_exe, '-version'], capture_output=True, text=True,
                                 encoding='utf-8', errors='replace',
                                 creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            is_old = _ffmpeg_build_is_old(res.stdout)

        # B1: la sostituzione automatica riguarda solo il binario che il
        # programma ha messo li' lui (marker). Un FFmpeg piazzato a mano resta
        # dov'e', anche se meno recente dell'anno minimo.
        gestito = os.path.exists(os.path.join(install_dir, FFMPEG_MANAGED_MARKER))
        if exists and is_old and not gestito and not force:
            return False, ("FFmpeg installato a mano, meno recente dell'anno minimo: "
                           "non viene sostituito automaticamente (premi "
                           "\"Update FFmpeg Engine\" per forzare l'aggiornamento)."), 'skipped'

        if not exists or is_old:
            url = 'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-master-latest-win64-gpl-shared.zip'
            temp_folder = os.path.join(install_dir, '_temp_download')
            os.makedirs(temp_folder, exist_ok=True)
            filename = os.path.join(temp_folder, 'ffmpeg.zip')
            # urlopen con timeout: urlretrieve non lo supporta e resterebbe
            # appeso per sempre su connessioni bloccate
            with urllib.request.urlopen(url, timeout=120) as resp, open(filename, 'wb') as out:
                shutil.copyfileobj(resp, out)
            with zipfile.ZipFile(filename, 'r') as zip_ref:
                for membro in zip_ref.namelist():
                    if _member_sicuro(membro):
                        zip_ref.extract(membro, temp_folder)
            for root, dirs, files in os.walk(temp_folder):
                if 'ffmpeg.exe' in files:
                    for f in os.listdir(root):
                        shutil.copy2(os.path.join(root, f), install_dir)
                    break
            else:
                raise Exception("Binario ffmpeg.exe non trovato nell'archivio scaricato")

            shutil.rmtree(temp_folder, ignore_errors=True)
            # Il marker dichiara che da qui la cartella e' gestita dal
            # programma: il prossimo check potra' sostituirla.
            try:
                with open(os.path.join(install_dir, FFMPEG_MANAGED_MARKER), 'w',
                          encoding='utf-8') as f:
                    f.write(APP_VERSION)
            except OSError:
                pass  # niente marker: il prossimo check non sostituisca, accettabile
            try:
                save_ffmpeg_path(local_ffmpeg_exe)
            except OSError:
                pass  # file di preferenze non scrivibile: il percorso si risolve comunque
            set_ffmpeg_bin(local_ffmpeg_exe)
            return True, "FFmpeg aggiornato correttamente!", 'updated'
        return False, "FFmpeg è già aggiornato.", 'uptodate'
    except Exception as e:
        temp_folder = os.path.join(install_dir, '_temp_download')
        shutil.rmtree(temp_folder, ignore_errors=True)
        return False, f"Errore FFmpeg: {e}", 'error'


# Percorso globale per l'eseguibile FFmpeg usato dal core (yt-dlp lo usa come
# post-processore); la directory viene anteposta al PATH per i processi figli.
FFMPEG_BIN = get_ffmpeg_path()
if os.path.basename(str(FFMPEG_BIN)) == 'ffmpeg.exe' and os.path.exists(FFMPEG_BIN):
    os.environ['PATH'] = os.path.dirname(FFMPEG_BIN) + os.pathsep + os.environ.get('PATH', '')

# ==============================================================================
# LOG (file rotante nella cartella casa del programma)
# ==============================================================================
# Tutti i moduli usano logging.getLogger(...) ma nessuno configurava un handler:
# nell'exe windowed (console=False) i log non arrivavano da nessuna parte, e le
# diagnosi che `errors.py` produce (retry, cookie, fallimenti, DNS) erano
# visibili solo a chi apriva un terminale. `setup_logging()` va chiamata una
# volta dall'entry point (`app.run_standalone`), non all'import.

LOG_FILENAME = 'videodownloader.log'
LOG_MAX_BYTES = 1_000_000          # 1 MB per file
LOG_BACKUP_COUNT = 3               # .1 .2 .3: massimo 4 MB totali


def setup_logging(level=logging.INFO) -> str:
    """Attiva il logging su file rotante e restituisce il percorso del log.

    Idempotente: se il RotatingFileHandler del log del programma e' gia'
    installato (chiamata ripetuta) non viene duplicato. Se la cartella non e'
    scrivibile il logging resta disattivato senza far cadere l'avvio (stessa
    filosofia del fallback FFmpeg di B4)."""
    percorso = os.path.join(app_dir(), LOG_FILENAME)
    root = logging.getLogger()
    for handler in root.handlers:
        if (isinstance(handler, logging.handlers.RotatingFileHandler)
                and os.path.abspath(handler.baseFilename) == os.path.abspath(percorso)):
            return percorso
    try:
        handler = logging.handlers.RotatingFileHandler(
            percorso, maxBytes=LOG_MAX_BYTES, backupCount=LOG_BACKUP_COUNT,
            encoding='utf-8')
    except OSError:
        handler = None
    if handler is not None:
        handler.setFormatter(logging.Formatter(
            '%(asctime)s %(levelname)-7s %(name)s: %(message)s'))
        root.addHandler(handler)
    root.setLevel(level)
    return percorso

# ==============================================================================
# PREFERENZE UTENTE PERSISTENTI (JSON)
# ==============================================================================
# Preferenze della GUI in JSON: la chiave salvata oggi e' una sola,
# 'google_dns_enabled'. Lettura/scrittura con merge preservano eventuali altre
# chiavi aggiunte in futuro.

def user_settings_path():
    """Percorso del file delle preferenze utente."""
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(os.path.dirname(sys.executable), 'user_settings.json')
    return os.path.join(os.getcwd(), 'user_settings.json')


def load_user_settings():
    """Legge le preferenze salvate. File assente o illeggibile => nessuna
    preferenza: l'app resta sui default di questo file."""
    try:
        with open(user_settings_path(), 'r', encoding='utf-8') as f:
            dati = json.load(f)
    except (OSError, ValueError):
        return {}
    return dati if isinstance(dati, dict) else {}


def save_user_setting(chiave, valore):
    """Salva una preferenza conservando le altre. Scrittura su file temporaneo
    + `os.replace` per non lasciare un JSON troncato se il processo muore.
    Ritorna True se il salvataggio e' riuscito."""
    dati = load_user_settings()
    dati[chiave] = valore
    percorso = user_settings_path()
    temporaneo = percorso + '.tmp'
    try:
        cartella = os.path.dirname(percorso)
        if cartella:
            os.makedirs(cartella, exist_ok=True)
        with open(temporaneo, 'w', encoding='utf-8') as f:
            json.dump(dati, f, indent=2, sort_keys=True)
        os.replace(temporaneo, percorso)
        return True
    except OSError:
        try:
            os.remove(temporaneo)      # niente file parziale accanto a quello buono
        except OSError:
            pass
        return False


def set_google_dns_enabled(abilitato):
    """Attiva/disattiva il DNS Google per i download e salva la scelta.

    La costante viene aggiornata a runtime (i nuovi tentativi la leggono) e la
    preferenza e' persistita. Ritorna True se e' stata salvata su disco."""
    global DOWNLOAD_GOOGLE_DNS_ENABLED
    DOWNLOAD_GOOGLE_DNS_ENABLED = bool(abilitato)
    return save_user_setting('google_dns_enabled', DOWNLOAD_GOOGLE_DNS_ENABLED)


# ==============================================================================
# CONCORRENZA E MOTORE YOUTUBE (yt-dlp)
# ==============================================================================
# Guardia concorrenza downloader: max download simultanei (un thread per URL
# senza limite saturava banda e disco)
DOWNLOADER_MAX_PARALLEL = 3

# ------------------------------------------------------------------------------
# MOTORE YOUTUBE (yt-dlp) - challenge JavaScript e Proof-of-Origin token
# ------------------------------------------------------------------------------
# YouTube cifra la firma degli URL dei formati (nsig) e vincola un token PO
# all'ID del video: per ottenerli yt-dlp deve ESEGUIRE il JS del player, quindi
# serve un runtime JavaScript. Senza runtime gli URL restano non autorizzati e
# ogni chunk risponde "HTTP Error 403: Forbidden" (il classico "non scarica
# piu"). Rilevamento runtime, opzioni ed errori tipati: video_downloader/download/
# (in particolare download/engine.py).
#
#   'auto'    -> usa deno/node/bun/quickjs trovati nel PATH (priorita' yt-dlp)
#   'node'    -> forza uno specifico runtime  ('deno', 'bun', 'quickjs', ...)
#   'none'    -> nessun runtime: sconsigliato, YouTube risponde 403
YOUTUBE_JS_RUNTIME = 'auto'
# Percorso opzionale del binario (file o cartella che lo contiene). Usato solo
# quando YOUTUBE_JS_RUNTIME indica un runtime specifico, per chi ha Node/Deno
# installati ma non nel PATH di sistema.
YOUTUBE_JS_RUNTIME_PATH = ''
# Se il pacchetto pip `yt-dlp-ejs` (componenti locali della challenge) NON e'
# installato, consente a yt-dlp di scaricarli da GitHub al primo utilizzo.
# Metti False in ambienti offline: in quel caso installa il pacchetto, perche'
# senza componenti la challenge non e' risolvibile.
YOUTUBE_ALLOW_REMOTE_EJS = True
# Retry yt-dlp su un singolo chunk fallito (trasporto): e' il contatore interno di
# yt-dlp, non c'entra con le riprovazioni dell'intero job.
DOWNLOADER_RETRIES = 10
# Timeout socket di yt-dlp per singola operazione di rete (connessione, chunk).
# Lo stesso valore diventa il default di processo (socket.setdefaulttimeout) in
# app.py: nessuna chiamata di rete puo' restare appesa per sempre.
DOWNLOADER_SOCKET_TIMEOUT = 30.0
# Riprovazioni dell'INTERO job, solo per errori transitori (rete/DNS/429) con
# backoff esponenziale. Gli errori strutturali (formato inesistente, video privato,
# motore senza runtime JS) non vengono mai ritentati: prima il `retries=10` di
# yt-dlp insisteva anche su quelli, facendo perdere minuti all'utente.
DOWNLOADER_RETRY_ATTEMPTS = 3
# File "download archive" opzionale (percorso di un file di testo): se impostato,
# yt-dlp salta le gia' scaricate nelle playlist, cosi' rilanciare una playlist
# interrotta non riparte da zero. None = disattivato.
DOWNLOAD_ARCHIVE_FILE = None
# Verifica dei certificati TLS. False (default) = verifica ATTIVA: i token PO
# sono legati alla sessione e una connessione intercettata li invalida. Metti
# True solo in reti con SSL-inspection che impediscono la connessione.
DOWNLOAD_NO_CHECK_CERTIFICATE = False

# DNS Google per i download: yt-dlp risolve i nomi con il DNS dell'ISP, che in
# alcuni casi (poisoning / DNS filtering / smistamento CDN errato) causa
# "403 Forbidden" sui chunk video o pagine video irraggiungibili. Quando la
# costante e' attiva, DownloadService avvolge ogni esecuzione con lo scope che
# interroga direttamente i server qui sotto via UDP/:53 (vedi google_dns.py)
# con fallback automatico al resolver di sistema al primo fallimento/timeout/NXDOMAIN.
#
# Default DISATTIVATO (v1.8.6): gli URL googlevideo e i token PO sono vincolati
# all'IP/geografia della sessione di estrazione, quindi un resolver diverso da
# quello dell'ISP spesso porta su un edge CDN sbagliato e PROVOCA il 403 che
# vorrebbe evitare. Lascialo attivo solo se sai che il DNS del tuo provider
# filtra o avvelena le risoluzioni.
# Si attiva/disattiva anche dalla GUI del downloader (interruttore "DNS Google"):
# la scelta viene salvata e ha la precedenza su questo default al prossimo avvio.
DOWNLOAD_GOOGLE_DNS_ENABLED = False
_salvato_dns = load_user_settings().get('google_dns_enabled')
if isinstance(_salvato_dns, bool):
    DOWNLOAD_GOOGLE_DNS_ENABLED = _salvato_dns
DOWNLOAD_GOOGLE_DNS_SERVERS = ('8.8.8.8', '8.8.4.4')
DOWNLOAD_GOOGLE_DNS_TIMEOUT = 3.0     # secondi di attesa risposta PER server
DOWNLOAD_GOOGLE_DNS_CACHE_TTL = 300   # clamp TTL cache risoluzioni (rotazione CDN)
